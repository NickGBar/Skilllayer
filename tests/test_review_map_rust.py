"""Synthetic Rust snapshots. The only subprocess that reads them is Git."""
import pytest

from skilllayer import review_map
from skilllayer import _rust_links as rust
from test_review_map import change, places


PACKAGE = '[package]\nname = "sample-lib"\nedition = "2021"\n'
API = "src/api.rs"


def project(api, caller, root="pub mod api; mod client;"):
    return {"Cargo.toml": PACKAGE, "src/lib.rs": root, API: api, "src/client.rs": caller}


def test_calls_and_aliases_through_pub_use(change):
    before = project("pub fn send(x: i32) {}", "use crate::deliver as go;\nfn run(){ go(3); }",
                     "pub mod api; pub use self::api::send as deliver; mod client;")
    before["src/main.rs"] = "fn main() { sample_lib::api::send(1); }"
    result = change(before, {API: "pub fn send(x: i32, y: i32) {}"})
    assert places(result) == [("send", ["src/client.rs:2", "src/main.rs:1"])]
    assert not result.links_note


@pytest.mark.parametrize("decl,name", [
    ("pub(crate) fn f() {}", "f"), ("pub struct X;", "X"), ("pub enum E { A }", "E"),
    ("pub trait T {}", "T"), ("pub const N: i32 = 3;", "N"), ("pub static mut S: i32 = 1;", "S"),
    ("pub type A = i32;", "A"),
])
def test_removal_named_by_an_import(change, decl, name):
    result = change(project(decl, f"use crate::api::{{{name} as Imported}};"), {API: ""})
    assert places(result) == [(name, ["src/client.rs:1"])]


def test_macro_export_at_crate_root(change):
    result = change(project("#[macro_export] macro_rules! ping { () => {} }",
                            "fn run() { crate::ping!(); }"), {API: ""})
    # A macro defined inside a module is exported at the crate root.
    assert places(result) == [("ping", ["src/client.rs:1"])]


@pytest.mark.parametrize("replacement", [
    '#[cfg(feature="one")] pub fn f() {}', 'include!(concat!(env!("OUT_DIR"), "/api.rs"));',
    'generate_items!();', 'pub use third_party::*;', 'pub use crate::new::fresh as f;',
    'use crate::new::fresh as f;', "pub const f: fn() = || {};",
    '#[cfg_attr(feature="api", make_api)] pub struct Factory;',
])
def test_open_or_surviving_name(change, replacement):
    before = project("pub fn f() {}", "use crate::api::f; fn g(){ f(); }",
                     "pub mod api; mod client; mod new {pub fn fresh(){}}")
    assert not change(before, {API: replacement}).breaks


@pytest.mark.parametrize("caller", [
    "use crate::api::*; fn run(){ f(1); }",
    "use crate::api::f; fn run(f: fn(i32)){ f(1); }",
    "use crate::api::f; fn run(){ let f = |_: i32| {}; f(1); }",
    "use crate::api::f; fn run(){ let _ = |f: fn(i32)| f(1); }",
    "use crate::api::f; fn run(x: X){ x.f(1); }",
    "use crate::api::f; fn run(){ println!(\"{}\", f(1)); }",
    "/// crate::api::f(1);\n/* /* hi */ crate::api::f(1); */ fn run(){}",
    'fn run(){ let s = br###"crate::api::f(1)"###; let c = \'}\'; }',
    "trait T { fn f(x: i32); } fn run<X:T>() { X::f(1); }",
    "fn run(){ crate::api::f(1, 2, 3); }",
])
def test_no_proven_bad_call(change, caller):
    assert not change(project("pub fn f(x:i32) {}", caller), {API: "pub fn f(x:i32, y:i32) {}"}).breaks


def test_turbofish_closure_struct_and_lifetime(change):
    caller = """fn run<'a>(s: &'a str) {
        crate::api::r#try::<Result<i32, E>, _>(|x, y| (x,y), S { a: 1, b: 2 }, g::<A,B>());
    }"""
    result = change(project("pub fn r#try<A,B>(x:A, y:B, z:Z) {}", caller),
                    {API: "pub fn r#try<A,B>(x:A, y:B) {}"})
    assert places(result) == [("try", ["src/client.rs:2"])]


def test_cfg_arity_alternatives(change):
    result = change(project("pub fn f(x:i32) {}", "fn run(){ crate::api::f(1); }"),
                    {API: '#[cfg(a)] pub fn f() {} #[cfg(not(a))] pub fn f(x:i32) {}'})
    assert not result.breaks


def test_proven_inherent_method(change):
    caller = "use crate::api::Client; fn g(){ Client::open(1); }"
    decl = "pub struct Client; impl Client { pub fn open(x:i32) {} }"
    result = change(project(decl, caller), {API: decl.replace("x:i32", "")})
    assert places(result) == [("Client::open", ["src/client.rs:1"])]


def test_module_files_tests_directories_but_no_cycle(change):
    before = {
        "Cargo.toml": PACKAGE, "src/lib.rs": 'pub mod left; pub mod right;',
        "src/left/mod.rs": 'pub mod part;', "src/left/part.rs": 'pub fn first(){}',
        "src/right.rs": '#[path="right/entry.rs"] pub mod inner;',
        "src/right/entry.rs": 'pub fn second(){}',
        "tests/cases.rs": 'use sample_lib::left::part::first;',
    }
    result = change(before, {"src/left/part.rs": 'use super::super::right::inner::second; pub fn first(){}',
                             "src/right/entry.rs": 'use crate::left::part::first; pub fn second(){}',
                             "tests/cases.rs": before["tests/cases.rs"] + '\n#[test] fn case(){ first(); }'})
    assert not result.cycles
    assert {row[:2] for row in result.new_links} >= {("src/left", "src/right"), ("src/right", "src/left")}
    row = next(r for r in result.order if r[0].path == "src/left/part.rs")
    assert row[1:3] == (2, ["tests/cases.rs"])


def test_same_file_test_is_counted_once(change):
    before = project("pub fn f(){}", "")
    result = change(before, {API: before[API] + '\n#[cfg(test)] mod tests {use super::*; #[test] fn test_f(){ f(); }}'})
    assert result.order[0][1:3] == (1, [API])


@pytest.mark.parametrize("target", ["tests/case.rs", "examples/demo.rs", "benches/speed.rs", "src/bin/tool/main.rs"])
def test_path_dependencies_from_cargo_targets(change, target):
    before = {
        "Cargo.toml": '[workspace]\nmembers=["tool","wire"]\n[workspace.dependencies]\n'
                      'alias={package="wire-kit",path="wire"}',
        "wire/Cargo.toml": '[package]\nname="wire-kit"\nedition="2018"\n[lib]\nname="transport"\npath="lib/base.rs"',
        "wire/lib/base.rs": 'pub mod inner;', "wire/lib/inner.rs": "pub fn send(x:i32){}",
        "tool/Cargo.toml": PACKAGE+'[dependencies]\nalias.workspace=true',
        "tool/"+target: 'use alias::inner::send;\nfn run(){send(3);}',
    }
    result = change(before, {"wire/lib/inner.rs": "pub fn send(){}"})
    assert places(result) == [("send", ["tool/"+target+":2"])]


def test_plain_dependency_uses_lib_name(change):
    before = {"a/Cargo.toml": PACKAGE, "a/src/lib.rs": 'pub fn run(){}',
              "b/Cargo.toml": PACKAGE.replace("sample-lib", "b")+'[dependencies]\nsample-lib={path="../a"}',
              "b/src/main.rs": 'fn main(){ sample_lib::run(); }'}
    assert places(change(before, {"a/src/lib.rs": ""})) == [("run", ["b/src/main.rs:1"])]


def test_moved_file_decl_and_import_and_replacement(change):
    before = project("pub fn f() {}", "use crate::api::f;")
    result = change(before, {API: None, "src/relocated.rs": before[API]})
    assert result.lost == [(API, ["src/client.rs", "src/lib.rs"])]


def test_moved_file_replacement_mod_rs(change):
    before = project("pub fn f() {}", "use crate::api::f;")
    result = change(before, {API: None, "src/api/mod.rs": before[API]})
    assert not result.lost


def test_rust_2015_use_paths_begin_at_root(change):
    before = project("pub fn f() {}", "use api::f; fn g(){ f(); }")
    before["Cargo.toml"] = PACKAGE.replace("2021", "2015")
    assert places(change(before, {API: "pub fn f(x:i32) {}"})) == [("f", ["src/client.rs:1"])]


def test_malformed_source_unknown(change):
    result = change(project("pub fn f() {}", "use crate::api::f;"), {API: '/* unterminated'})
    assert not result.breaks and result.unreadable == [API]


def test_token_budget(monkeypatch, change):
    monkeypatch.setattr(rust, "MAX_TOKENS", 4)
    result = change(project("pub fn f() {}", ""), {API: ""})
    assert result.links_note == "too_large"


def test_local_import_and_module_alias_calls(change):
    caller = """use crate::api as backend;
fn first(){ use crate::api::f as inner; inner(0); }
fn second(){ backend::f(0); }"""
    result = change(project("pub fn f(x:i32) {}", caller), {API: "pub fn f() {}"})
    assert places(result) == [("f", ["src/client.rs:2"])]


def test_shadowed_block_or_glob_cannot_claim_alias_calls(change):
    caller = """use crate::api::f;
fn first(){ {use crate::alt::*; f(0);} }
fn second(){ {use crate::alt::f;} let f = |_:i32| {}; f(0); }"""
    before = project("pub fn f(x:i32) {}", caller, "mod api; mod client; mod alt {pub fn f(x:i32){}}")
    assert not change(before, {API: "pub fn f() {}"}).breaks


@pytest.mark.parametrize("caller", [
    "fn run(){ macro_rules! sample { () => {crate::api::f(1)} } }",
    "fn run(){ mod nested {mod api {pub fn f(x:i32){}} pub fn g(){self::api::f(1);} } }",
    "fn g<T>(){crate::api::f(<T as Trait<A,B>>::value());}",
])
def test_ignore_generated_tokens_and_unknown_argument_counts(change, caller):
    arity = "x:i32, y:i32" if "<T as Trait" in caller else "x:i32"
    before = project(f"pub fn f({arity}) {{}}", caller)
    assert not change(before, {API: "pub fn f() {}"}).breaks


@pytest.mark.parametrize("new", [
    "#[derive(CreateApi)] pub struct Output;",
    "pub enum E { f } pub use self::E::f;",
    "pub struct f {} pub fn f(){}",
])
def test_derive_variant_and_overlapping_namespaces(change, new):
    before = project("pub fn f(){}", "use crate::api::f;")
    assert not change(before, {API: new}).breaks


def test_same_name_in_both_namespaces_and_cfg_impl(change):
    decl = "pub struct F { pub x:i32 } pub fn F(x:i32){}"
    before = project(decl, "use crate::api::F; type Local = F;")
    assert not change(before, {API: "pub struct F { pub x:i32 }"}).breaks


def test_renamed_declaration_still_has_old_use(change):
    before = project("pub fn f() {}", "use crate::api::f;")
    result = change(before, {API: None, "src/moved.rs": before[API], "src/lib.rs": "mod moved; mod client;"})
    assert result.lost == [(API, ["src/client.rs"])]


def test_reexport_now_points_at_another_module(change):
    before = project("pub fn f(x:i32){}", "use crate::f; fn g(){ f(0); }",
                     "mod api; pub use crate::api::f; mod client; mod alt {pub fn f(x:i32){}}")
    result = change(before, {API: "", "src/lib.rs": before["src/lib.rs"].replace("crate::api", "crate::alt")})
    assert not result.breaks


def test_cfg_modules_cannot_pick_a_file(change):
    before = project("pub fn f(x:i32){}", "use crate::api::f; fn g(){ f(0); }",
                     '#[cfg(a)] mod api; #[cfg(not(a))] #[path="other.rs"] mod api; mod client;')
    before["src/other.rs"] = before[API]
    assert not change(before, {API: "pub fn f(){}"}).breaks


def test_path_from_a_non_mod_rs_and_nested_inline_module(change):
    before = project("pub mod inner { #[path = r#\"source.rs\"#] pub mod data; }",
                     "use crate::api::inner::data::N;")
    target = "src/api/inner/source.rs"
    before[target] = "pub const N:i32 = 8;"
    result = change(before, {target: ""})
    assert places(result) == [("N", ["src/client.rs:1"])]


def test_changed_cargo_manifest_can_create_directory_link(change):
    before = {"a/Cargo.toml": PACKAGE+'[lib]\nname="wire"', "a/src/lib.rs": "pub fn run(){}",
              "b/Cargo.toml": PACKAGE.replace("sample-lib", "b"), "b/src/lib.rs": "use wire::run;"}
    result = change(before, {"b/Cargo.toml": before["b/Cargo.toml"]+'[dependencies]\nsample-lib={path="../a"}'})
    assert [link[:2] for link in result.new_links] == [("b/src", "a/src")]


def test_edition_2015_external_alias_needs_extern_crate(change):
    before = {"a/Cargo.toml": PACKAGE, "a/src/lib.rs": "pub fn f(x:i32){}",
              "b/Cargo.toml": '[package]\nname="b"\n[dependencies]\nsample-lib={path="../a"}',
              "b/src/lib.rs": "extern crate sample_lib as kit; mod client;",
              "b/src/client.rs": "use kit::f; fn run(){ f(0); }",
              "b/src/main.rs": "fn main(){ sample_lib::f(0); }"}
    result = change(before, {"a/src/lib.rs": "pub fn f(){}"})
    assert places(result) == [("f", ["b/src/client.rs:1"])]


def test_unexpanded_macro_inside_externally_sourced_module(change):
    before = project("pub struct X;", "use crate::api::X;")
    result = change(before, {API: 'include!(concat!(env!("OUT_DIR"), "/types.rs"));',
                             "build.rs": 'fn main(){ panic!("must never execute"); }'})
    assert not result.breaks


def test_crate_root_without_a_manifest(change):
    result = change({"lib.rs": "mod api; mod user;", "api.rs": "pub fn f(){}",
                     "user.rs": "use crate::api::f;"}, {"api.rs": ""})
    assert places(result) == [("f", ["user.rs:1"])]


def test_named_parameters_and_paths_stay_inside_markdown_cells(change):
    path = "src/a|`x.rs"
    result = change({"Cargo.toml": PACKAGE, "src/lib.rs": '#[path="a|`x.rs"] mod api; mod client;',
                     path: "pub fn f(){}", "src/client.rs": "use crate::api::f;"},
                    {path: "pub fn new_name(){}"})
    row = next(row for row in review_map.render(result, "en") if "still the old way" in row)
    assert "a¦'x.rs" in row and "|" not in row


def test_imports_link_the_facade_and_the_definition(change):
    before = project("pub struct Data;", "use crate::facade::Data;",
                     "mod api; mod client; pub mod facade;")
    before["src/facade.rs"] = "pub use crate::api::Data;"
    result = change(before, {"src/facade.rs": "pub use crate::api::Data;\n// docs"})
    assert result.order[0][1] == 2


def test_unknown_variant_still_links_its_module(change):
    before = project("pub enum E { A }", "use crate::api::E::A;")
    result = change(before, {API: "pub enum E { A, B }"})
    assert result.order[0][1] == 2
    assert not result.breaks


def test_cfg_impl_in_a_second_file_can_still_fit(change):
    first = "pub struct X; #[cfg(a)] impl X { pub fn f(x:i32){} }"
    before = project(first, "use crate::api::X; fn main(){ X::f(0); }",
                     "mod api; mod client; mod alt;")
    before["src/alt.rs"] = "use crate::api::X; #[cfg(not(a))] impl X {pub fn f(x:i32){}}"
    assert not change(before, {API: first.replace("x:i32", "")}).breaks


def test_trait_default_and_implementation_as_callers(change):
    caller = """trait Run { fn default_run() {crate::api::f(1);} }
impl Run for Local { fn default_run(){ crate::api::f(1); } }"""
    before = project("pub fn f(x:i32){}", caller)
    result = change(before, {API: "pub fn f(){}"})
    assert places(result) == [("f", ["src/client.rs:1"])]


def test_unrelated_trait_impl_preserves_proven_inherent_method(change):
    decl = "pub struct X; impl X {pub fn new(x:i32){} } impl Default for X {fn default()->Self{X}}"
    before = project(decl, "use crate::api::X; fn g(){ X::new(1); }")
    assert places(change(before, {API: decl.replace("x:i32", "")})) == [("X::new", ["src/client.rs:1"])]


def test_development_dependency_in_an_inline_test_module(change):
    before = {"a/Cargo.toml": PACKAGE, "a/src/lib.rs": "pub fn helper(){}",
              "b/Cargo.toml": PACKAGE.replace("sample-lib", "b")+'[dev-dependencies]\nsample-lib={path="../a"}',
              "b/src/lib.rs": "#[cfg(test)] mod tests { use sample_lib::helper; #[test] fn t(){helper();} }"}
    assert places(change(before, {"a/src/lib.rs": "pub fn helper(x:i32){}"})) == [("helper", ["b/src/lib.rs:1"])]


def test_disabled_target_does_not_supply_a_caller(change):
    before = project("pub fn f() {}", "")
    before["Cargo.toml"] = PACKAGE+"autoexamples=false\n"
    before["examples/unused.rs"] = "use sample_lib::api::f;"
    assert not change(before, {API: ""}).breaks


def test_same_file_in_two_packages_is_not_given_one_dependency_environment(change):
    before = project("pub fn f() {}", "")
    before["nested/Cargo.toml"] = PACKAGE.replace("sample-lib", "other")+'[lib]\npath="../src/lib.rs"'
    before["src/lib.rs"] += "\nfn g(){crate::api::f();}"
    assert not change(before, {API: ""}).breaks


def test_reads_rust_and_cargo_only_from_git(change):
    before = project("pub fn f() {}", "use crate::api::f;")
    change(before, {API: ""})
    (change.repo / API).write_text(before[API])
    (change.repo / "Cargo.toml").write_text("invalid")
    assert places(review_map.build(change.repo, change.base, change.head)) == [("f", ["src/client.rs:1"])]


def test_opaque_alternative_does_not_prove_module_loss(change):
    import subprocess

    before = project("pub fn f() {}", "use crate::api::f;")
    change(before, {API: None, "src/new.rs": before[API]})
    (change.repo / API).symlink_to("new.rs")
    subprocess.run(["git", "-C", str(change.repo), "add", API], check=True)
    tree = subprocess.check_output(["git", "-C", str(change.repo), "write-tree"], text=True).strip()
    assert not review_map.build(change.repo, change.base, tree).lost


def test_private_import_is_not_a_reexport(change):
    before = project("pub fn f(x:i32){}", "use crate::facade::f; fn run(){f(0);}",
                     "pub mod api; mod client; mod facade {use crate::api::f;}")
    assert not change(before, {API: "pub fn f(){}"}).breaks


def test_crate_visibility_stops_at_package_boundary(change):
    before = project("pub(crate) fn f(x:i32){}", "use crate::api::f; fn run(){f(0);}")
    before["src/main.rs"] = "use sample_lib::api::f; fn main(){ f(0); }"
    assert places(change(before, {API: "pub(crate) fn f(){}"})) == [("f", ["src/client.rs:1"])]


def test_inline_names_in_the_same_file_remain_distinct(change):
    defs = "pub mod a {pub fn f(){}} pub mod b {pub fn f(){}}"
    before = project(defs, "use crate::api::{a,b}; fn run(){a::f(); b::f();}")
    result = change(before, {API: "pub mod a {} pub mod b {}"})
    assert places(result) == [("a::f", ["src/client.rs:1"]), ("b::f", ["src/client.rs:1"])]


@pytest.mark.parametrize("around", [
    "#[macro_use] extern crate core; #![cfg_attr(x, feature(y))]",
    "use outside::prelude::*;",
    "#[derive(Debug, Tool)] pub struct Row;",
    "#[pyclass(frozen)] pub struct Row; #[pymethods] impl Row { #[new] fn make() -> Self { Row } }",
    "register!(Row);",
])
def test_attributes_private_globs_and_untouched_macros_do_not_hide_a_removal(change, around):
    if "#![" in around:
        around = "extern crate core;"
    before = project(f"{around} pub fn f(x:i32) {{}}", "use crate::api::f; #[pyfunction] fn run(){ println!(\"\"); f(1); }",
                     "#![cfg_attr(x, feature(y))] #[macro_use] mod api; mod client;")
    assert places(change(before, {API: around})) == [("f", ["src/client.rs:1"])]


@pytest.mark.parametrize("after", [
    "register!(Row, f);",
    "register!(Row); #[makes_f] pub struct Row;",
    "register!(Row); pub use outside::*;",
])
def test_a_new_macro_glob_or_attribute_may_supply_the_removed_name(change, after):
    before = project("register!(Row); pub fn f(x:i32) {}", "use crate::api::f; fn run(){ f(1); }")
    assert change(before, {API: after}).breaks == []


def test_an_attribute_macro_hides_only_the_arguments_of_its_own_function(change):
    before = project("#[wrap] pub fn f(x:i32) {} pub fn g(x:i32) {}", "use crate::api::{f, g}; fn run(){ f(1); g(1); }")
    assert places(change(before, {API: "#[wrap] pub fn f() {} pub fn g() {}"})) == [("g", ["src/client.rs:1"])]


def test_conditional_module_path_can_select_a_different_file(change):
    before = project("pub fn f(x:i32) {}", "fn g(){ crate::api::f(1); }",
                     '#[cfg_attr(all(), path="other.rs")] pub mod api; mod client;')
    before["src/other.rs"] = before[API]
    assert not change(before, {API: "pub fn f() {}"}).breaks


def test_permanently_disabled_caller_is_not_a_witness(change):
    before = project("pub fn f(x:i32) {}", "#[cfg(any())] fn dead(){ crate::api::f(1); }\n"
                     "fn live(){ crate::api::f(2); }")
    assert places(change(before, {API: "pub fn f() {}"})) == [("f", ["src/client.rs:2"])]


def test_textually_scoped_macro_shadows_export_in_same_crate(change):
    before = project("#[macro_export] macro_rules! ping { () => {} }", "",
                     "mod api; fn run() { macro_rules! ping { () => {} } ping!(); }")
    assert not change(before, {API: ""}).breaks


def test_changed_macro_definition_supplies_item_at_unchanged_invocation(change):
    before = project("macro_rules! install { () => {} } install!(); pub fn f() {}",
                     "use crate::api::f; fn run(){ f(); }")
    assert not change(before, {API: "macro_rules! install { () => { pub fn f() {} } } install!();"}).breaks


@pytest.mark.parametrize("export", ["pub use self::child::*;", "pub use self::child::f;"])
def test_move_to_child_with_reexport_preserves_caller(change, export):
    before = project("pub fn f(x:i32) {}", "fn run(){ crate::api::f(1); }")
    assert not change(before, {API: "mod child; " + export, "src/api/child.rs": before[API]}).breaks


def test_visibility_function_values_and_receiver_syntax(change):
    before = project("pub(in crate::api) fn inner(x:i32) {} pub fn f(x:i32) {}",
                     "use crate::api::f; struct X; impl X { fn f(&self, x:i32) {} }\n"
                     "fn run(){ let _callback = f; X.f(1); }")
    assert not change(before, {API: "pub fn f() {}"}).breaks


def test_changed_macro_in_parent_module_supplies_item(change):
    decl = "macro_rules! install { () => {} }"
    before = project("install!(); pub fn f() {}", "use crate::api::f;", decl + " mod api; mod client;")
    assert not change(before, {
        API: "install!();",
        "src/lib.rs": "macro_rules! install { () => { pub fn f() {} } } mod api; mod client;",
    }).breaks


def test_large_attribute_list_and_deep_inline_modules(change):
    before = project("pub fn f() {}", "use crate::api::f;")
    attrs = "#[cold]" * 100_000
    result = change(before, {API: attrs + " pub fn f() {}", "src/deep.rs": "mod m {" * 5000 + "}" * 5000,
                             "src/lib.rs": before["src/lib.rs"] + " mod deep;"})
    assert result.unreadable == ["src/deep.rs"]
    assert not result.links_note and not result.breaks


def test_conditional_item_and_glob_in_different_configurations(change):
    api = ("mod fallback { pub fn f(x:i32) {} } pub use self::fallback::*;\n"
           "#[cfg(unix)] pub fn f(x:i32) {}")
    before = project(api, "#[cfg(not(unix))] fn g(){ crate::api::f(1); }")
    assert not change(before, {API: api.replace("#[cfg(unix)] pub fn f(x:i32)", "#[cfg(unix)] pub fn f()")}).breaks


def test_disabled_statement_is_not_a_caller(change):
    before = project("pub fn f(x:i32) {}", "fn g(){ #[cfg(any())] crate::api::f(1);\n crate::api::f(2); }")
    assert places(change(before, {API: "pub fn f() {}"})) == [("f", ["src/client.rs:2"])]


def test_item_moved_to_unchanged_include(change):
    before = project('include!("generated.rs"); pub fn f() {}', "use crate::api::f;")
    before["src/generated.rs"] = "pub fn existing() {}"
    result = change(before, {API: 'include!("generated.rs");', "src/generated.rs": "pub fn existing() {} pub fn f() {}"})
    assert not result.breaks


def test_trait_parameter_shadows_struct_in_nested_test_module(change):
    before = project("pub struct X; impl X { pub fn open(x:i32) {} }",
                     "#[cfg(test)] mod tests { mod inner { use crate::api::X; trait T { fn open(x:i32); }\n"
                     "fn via_trait<X:T>() { X::open(1); }\n"
                     "fn via_struct() { crate::api::X::open(1); } } }")
    result = change(before, {API: before[API].replace("x:i32", "")})
    assert places(result) == [("X::open", ["src/client.rs:3"])]


def test_visibility_restriction_inside_an_ancestor(change):
    before = project("mod service; mod sibling;", "")
    home = "src/api/service.rs"
    before[home] = "pub(in crate::api) fn f(x:i32) {}"
    before["src/api/sibling.rs"] = "fn run(){ super::service::f(1); }"
    result = change(before, {home: before[home].replace("{}", "{ let _ = x; }")})
    assert not result.breaks


def test_imported_constant_keeps_the_same_named_type(change):
    before = project("pub struct V {} pub const V: i32 = 1;", "use crate::api::V; type Local = V;")
    assert not change(before, {API: "pub struct V {} mod values { pub const V:i32 = 1; } pub use self::values::V;"}).breaks


def test_second_invocation_of_existing_attribute_can_supply_name(change):
    # The local attribute adds a factory only for an item named Factory.
    api = "#[tools::build] pub struct Existing; pub fn create() {}"
    before = project(api, "use crate::api::create;")
    before.update({
        "Cargo.toml": PACKAGE + '[dependencies]\ntools = {path="tools"}\n',
        "tools/Cargo.toml": '[package]\nname="tools"\nversion="0.1.0"\nedition="2021"\n[lib]\nproc-macro=true\n',
        "tools/src/lib.rs": """use proc_macro::TokenStream;
#[proc_macro_attribute] pub fn build(_: TokenStream, item: TokenStream) -> TokenStream {
    let mut out = item.clone();
    if item.into_iter().any(|t| t.to_string() == "Factory") {
        out.extend("pub fn create() {}".parse::<TokenStream>().unwrap());
    }
    out
}""",
    })
    assert not change(before, {API: "#[tools::build] pub struct Existing; #[tools::build] pub struct Factory;"}).breaks


def test_private_glob_cannot_reexport_a_removed_conditional_enum(change):
    prefix = "mod details { pub enum E { B } } use self::details::*; "
    before = project(prefix + "#[cfg(unix)] pub enum E { A }",
                     "#[cfg(unix)] use crate::api::E;")
    assert places(change(before, {API: prefix})) == [("E", ["src/client.rs:1"])]


@pytest.mark.parametrize("attribute, found", [
    ("cfg_attr(not(windows), allow(unused_variables))", [("f", ["src/client.rs:1"])]),
    ("cfg_attr(windows, cfg(unix))", []),
])
def test_only_a_condition_on_the_item_itself_leaves_room_for_a_fallback(change, attribute, found):
    api = f"use outside::prelude::*; #[{attribute}] pub fn f(x:i32) {{}}"
    before = project(api, "fn g(){ crate::api::f(1); }")
    assert places(change(before, {API: api.replace("x:i32", "")})) == found


FORWARD = 'macro_rules! gate { ($($i:item)*) => { $( #[cfg(feature="a")] $i )* } }'
IDENTITY = 'macro_rules! plain { ($($i:item)*) => { $($i)* } }'
META = 'macro_rules! selected { (#![$m:meta] $($i:item)*) => { $( #[$m] $i )* } }'


@pytest.mark.parametrize("declarations", [
    FORWARD + " gate! { pub(crate) mod api; }",
    FORWARD + " gate! { gate! { mod api; } }",
    META + ' selected! { #![cfg(feature="a")] pub(crate) mod api; }',
    META + ' macro_rules! gate { ($($i:item)*) => { selected! { #![cfg(unix)] $($i)* } } } gate! { mod api; }',
    IDENTITY + " plain! {" + FORWARD + "} gate! { mod api; }",
    IDENTITY + " macro_rules! gate { ($($i:item)*) => { $(plain! { $i })* } } gate! { mod api; }",
    FORWARD + " gate! { mod api; } #[cfg(windows)] mod api;",
])
def test_forwarded_module_has_an_external_witness(change, declarations):
    before = project("pub struct Entry;", "use crate::api::Entry;", declarations + " mod client;")
    assert places(change(before, {API: "pub struct Renamed;"})) == [("Entry", ["src/client.rs:1"])]
    assert not change(before, {API: "// docs\n" + before[API]}).breaks


def test_forwarded_items_and_reexport_keep_the_import_line(change):
    before = project(META + '\nselected! { #![cfg(unix)] mod inner; pub use self::inner::Entry; }',
                     "use crate::api::Entry;")
    target = "src/api/inner.rs"
    before[target] = "pub struct Entry;"
    assert places(change(before, {target: ""})) == [("Entry", [API + ":2", "src/client.rs:1"])]


def test_forwarded_function_keeps_conditional_arity_rules(change):
    before = project(FORWARD + " gate! { pub fn f(x:u8) {} }", "fn run(){crate::api::f(1);}")
    assert places(change(before, {API: before[API].replace("x:u8", "")})) == [("f", ["src/client.rs:1"])]
    before[API] += " use external::*;"
    assert not change(before, {API: before[API].replace("x:u8", "")}).breaks


@pytest.mark.parametrize("definition", [
    "macro_rules! gate { ($($i:item)*) => { mod renamed; } }",
    "macro_rules! gate { ($($i:item)*) => {} }",
    "macro_rules! gate { ($($i:item)*) => { $($i)* $($i)* } }",
    "macro_rules! gate { ($($i:item)*) => { $($i)* }; (x) => { mod extra; } }",
    "macro_rules! gate { ($($i:tt)*) => { $($i)* } }",
    "macro_rules! gate { ($($i:item)*) => { $( #[rewrite] $i )* } }",
    "macro_rules! gate { ($($i:item)*) => { $( #[cfg_attr(x, path=\"other.rs\")] $i )* } }",
    "macro_rules! gate { ($($i:item)*) => { gate! { $($i)* } } }",
    "macro_rules! gate { ($($i:item)*) => { outside! { $($i)* } } }",
    "macro_rules! gate { ($($i:item)*) => { $( #[cfg(any())] $i )* } }",
])
def test_unproved_macro_does_not_supply_a_module(change, definition):
    before = project("pub struct Entry;", "use crate::api::Entry;",
                     definition + " gate! { mod api; } mod client;")
    assert not change(before, {API: ""}).breaks


@pytest.mark.parametrize("call", [
    'selected! { #![rewrite] mod api; }',
    'selected! { #![path="elsewhere.rs"] mod api; }',
    'selected! { #![cfg(any())] mod api; }',
    'selected! { mod api; }',
])
def test_inner_attribute_cannot_rewrite_or_disable_witness(change, call):
    before = project("pub fn f(){}", "use crate::api::f;", META + call + "mod client;")
    assert not change(before, {API: ""}).breaks


def test_bad_item_list_is_local_to_one_invocation(change):
    before = project("pub struct Entry;", "use crate::api::Entry; use crate::other::Kept;",
                     FORWARD + "gate! { mod api; flag => value } gate! { mod other; } mod client;")
    before["src/other.rs"] = "pub struct Kept;"
    assert places(change(before, {API: "", "src/other.rs": ""})) == [("Kept", ["src/client.rs:1"])]


@pytest.mark.parametrize("root,found", [
    ("#[macro_use] mod defs; mod feature; mod client;", True),
    ("mod feature; #[macro_use] mod defs; mod client;", False),
    ("mod defs; mod feature; mod client;", False),
    ("#[macro_use] mod defs; macro_rules! gate { ($($i:item)*) => {} } mod feature; mod client;", False),
    ("#[macro_use] mod defs; #[cfg(x)] macro_rules! gate { ($($i:item)*) => {} } mod feature; mod client;", False),
])
def test_macro_use_follows_module_order_and_shadowing(change, root, found):
    before = {"Cargo.toml": PACKAGE, "src/lib.rs": root, "src/defs.rs": FORWARD,
              "src/feature.rs": "gate! { pub struct Entry; }", "src/client.rs": "use crate::feature::Entry;"}
    expected = [("Entry", ["src/client.rs:1"])] if found else []
    assert places(change(before, {"src/feature.rs": ""})) == expected


def test_delegate_is_shadowed_at_the_call(change):
    root = IDENTITY + " macro_rules! gate { ($($i:item)*) => { plain! { $($i)* } } }"
    root += "macro_rules! plain { ($($i:item)*) => {} } gate! { mod api; } mod client;"
    assert not change(project("pub fn f(){}", "use crate::api::f;", root), {API: ""}).breaks


def test_changed_wrapper_proof_is_local_to_its_module(change):
    before = project("pub struct Entry;", "use crate::api::Entry; use crate::direct::Other;",
                     "#[macro_use] mod defs; gate! { mod api; } mod direct; mod client;")
    before.update({"src/defs.rs": FORWARD, "src/direct.rs": "pub struct Other;"})
    result = change(before, {API: "", "src/direct.rs": "", "src/defs.rs": FORWARD.replace('"a"', '"b"')})
    assert places(result) == [("Other", ["src/client.rs:1"])]


@pytest.mark.parametrize("target", ["src/bin/tool/main.rs", "tests/tool.rs", "examples/tool.rs", "benches/tool.rs"])
def test_package_target_and_glob_do_not_split_linked_files(change, target):
    before = {"Cargo.toml": PACKAGE + '[lib]\nname="kit"\n', "src/lib.rs": "pub mod prelude; pub mod theme;",
              "src/prelude.rs": "pub struct Other;", "src/theme.rs": "pub struct Theme;",
              target: "use kit::prelude::*; use kit::theme::Theme;"}
    result = change(before, {"src/theme.rs": "pub struct Theme; // docs"})
    tree = review_map.code.Tree(change.repo, change.head)
    links = review_map.code.read_links(tree)
    assert "src/theme.rs" in links.rust.group_imports({target}, set(links.all))[target] | links.all[target]
    assert not result.breaks
    # A local module takes precedence over the external crate.
    change(before, {target: "mod kit { pub mod theme { pub struct Theme; } } " + before[target]})
    links = review_map.code.read_links(review_map.code.Tree(change.repo, change.head))
    assert "src/theme.rs" not in links.rust.group_imports({target}, set(links.all))[target] | links.all[target]


def test_parts_retain_qualified_path_to_deleted_dependency(change):
    root = "src/main.rs"
    lib, inner = "dep/src/lib.rs", "dep/src/table.rs"
    before = {"Cargo.toml": PACKAGE + '[dependencies]\nlocal-index={path="dep",optional=true}\n',
              "dep/Cargo.toml": PACKAGE.replace("sample-lib", "local-index"),
              lib: "pub mod table; pub use table::Index;\n", inner: "pub struct Index;\n",
              root: "#[cfg(feature=\"index\")] fn read(_:local_index::Index) {}\nmod helper;\n",
              "src/helper.rs": "pub fn helper() {}\n"}
    for path in (lib, inner, root, "src/helper.rs"):
        before[path] += ("// " + path + "\n") * 150
    result = change(before, {lib: None, inner: None, root: "mod helper;", "src/helper.rs": "pub fn helper() {}"})
    base = review_map.code.read_links(review_map.code.Tree(change.repo, change.base))
    assert {lib, inner} <= base.all[root]
    assert result.parts and result.parts.shared == root
    assert not result.breaks and not result.lost


@pytest.mark.parametrize("prefix, proven", [("", False), ("::", True)])
def test_glob_shadowing_keeps_possible_library_imports_in_the_parts_graph(change, prefix, proven):
    binary, helper = "src/main.rs", "src/helper.rs"
    library, theme = "src/lib.rs", "src/theme.rs"
    before = {"Cargo.toml": PACKAGE, library: "pub mod theme;", theme: "pub struct Theme;",
              binary: f"mod helper; use external::*; use {prefix}sample_lib::theme::Theme;", helper: "fn run() {}",
              "other/Cargo.toml": PACKAGE.replace("sample-lib", "external"),
              "other/src/lib.rs": "pub mod sample_lib { pub mod theme { pub struct Theme; } }"}
    before["Cargo.toml"] += '[dependencies]\nexternal={path="other"}\n'
    changed = {p: before[p] + "\n" + ("// docs\n" * 150) for p in (binary, helper, library, theme)}
    result = change(before, changed)
    if proven:
        assert result.parts and result.parts.shared in {binary, theme}
    else:
        assert result.parts is None
    assert not result.breaks and not result.lost


@pytest.mark.parametrize("prefix", ["self::", "crate::", ""])
def test_module_and_reexported_function_share_a_spelling(change, prefix):
    root = "mod api; pub use " + prefix + "api::{api, Entry}; mod client;"
    before = project("pub fn api() {} pub struct Entry;", "use crate::Entry;", root)
    assert places(change(before, {API: "pub fn api() {}"})) == [("Entry", ["src/client.rs:1", "src/lib.rs:1"])]
    assert not change(before, {API: before[API] + " // doc"}).breaks


def test_calls_inside_assertion_macros_have_no_proven_arity(change):
    before = project("pub fn route(x:u8) {}", "use crate::api::route; fn run(){assert_eq!(route(1), ());}")
    assert not change(before, {API: "pub fn route(x:u8,y:u8) {}"}).breaks


@pytest.mark.parametrize("extra", [
    "use self::A => B;",
    "pub struct Row => renamed;",
    "pub const VALUE => renamed;",
    "type Row;",
    "fn extra() => other {}",
    "impl => {}",
    "let value = 1;",
    ";",
])
def test_unmatched_item_tail_discards_only_its_invocation(change, extra):
    root = IDENTITY + " plain! { mod api; " + extra + " } plain! { mod direct; } mod client;"
    before = project("pub struct Entry;", "use crate::api::Entry; use crate::direct::Kept;", root)
    before["src/direct.rs"] = "pub struct Kept;"
    assert places(change(before, {API: "", "src/direct.rs": ""})) == [("Kept", ["src/client.rs:1"])]


@pytest.mark.parametrize("attribute", ["#[rewrite]", "#[cfg_attr(unix, rewrite)]"])
def test_rewritten_macro_definition_cannot_certify_items(change, attribute):
    root = attribute + IDENTITY + " plain! { mod api; } mod client;"
    assert not change(project("pub struct Entry;", "use crate::api::Entry;", root), {API: ""}).breaks


def test_multiple_forwarding_arms_and_two_scopes(change):
    rules = ("macro_rules! choose { ($($i:item)*) => { $($i)* };"
             " (#![$a:meta] $($i:item)*) => { $( #[$a] $i )* }; }")
    root = (rules + " choose! { mod api; } mod client;"
            " mod hidden { macro_rules! choose { ($($i:item)*) => {} } choose! { pub mod unused; } }")
    before = project("pub struct Entry;", "use crate::api::Entry; use crate::hidden::unused::Other;", root)
    before["src/hidden/unused.rs"] = "pub struct Other;"
    assert places(change(before, {API: "", "src/hidden/unused.rs": ""})) == [("Entry", ["src/client.rs:1"])]


def test_conditional_macro_use_may_shadow_an_earlier_binding(change):
    root = IDENTITY + " #[cfg_attr(unix, macro_use)] mod defs; plain! { mod api; } mod client;"
    before = project("pub struct Entry;", "use crate::api::Entry;", root)
    before["src/defs.rs"] = "macro_rules! plain { ($($i:item)*) => {} }"
    assert not change(before, {API: ""}).breaks


def test_delegate_rebound_by_an_earlier_input_item(change):
    root = (IDENTITY + " macro_rules! relay { ($($i:item)*) => { $( plain! { $i } )* } }"
            " relay! { macro_rules! plain { ($($i:item)*) => {} } mod api; } mod client;")
    assert not change(project("pub struct Entry;", "use crate::api::Entry;", root), {API: ""}).breaks


def test_changed_wrapper_on_a_reexport_invalidates_its_consumers(change):
    root = "#[macro_use] mod defs; mod api; mod facade; mod client;"
    before = project("pub struct Entry;", "use crate::facade::Entry; use crate::api::Entry as Direct;", root)
    before["src/client.rs"] = before["src/client.rs"].replace("; use", ";\nuse")
    before.update({"src/defs.rs": FORWARD, "src/facade.rs": "gate! {pub use crate::api::Entry;}"})
    assert places(change(before, {API: "", "src/defs.rs": FORWARD.replace('"a"', '"b"')})) == [
        ("Entry", ["src/client.rs:2"])]


def test_changed_wrapper_on_a_missing_module_does_not_report_lost(change):
    before = project("pub struct Entry;", "use crate::api::Entry;",
                     "#[macro_use] mod defs; gate! { mod api; } mod client;")
    before["src/defs.rs"] = FORWARD
    assert not change(before, {API: None, "src/defs.rs": FORWARD.replace('"a"', '"b"')}).lost


def test_opaque_macro_can_supply_a_local_crate_name(change):
    target = "src/main.rs"
    before = {
        "Cargo.toml": PACKAGE, "src/lib.rs": "pub mod api;", API: "pub struct Entry;",
        target: "macro_rules! make { () => { mod sample_lib { pub mod api { pub struct Entry; } } } }"
                " make! {} use sample_lib::api::Entry;",
    }
    assert not change(before, {API: ""}).breaks
    links = review_map.code.read_links(review_map.code.Tree(change.repo, change.base))
    assert API in links.rust.group_imports({target}, set(links.all))[target] and API not in links.all[target]


def test_doc_wrapper_can_forward_a_macro_definition(change):
    outer = 'macro_rules! docs { ($($i:item)*) => { $( #[doc="entry"] $i )* } }'
    root = outer + " docs! {" + FORWARD + "} gate! { mod api; } mod client;"
    assert places(change(project("pub struct Entry;", "use crate::api::Entry;", root), {API: ""})) == [
        ("Entry", ["src/client.rs:1"])]


def test_reordering_two_definitions_changes_the_witness_condition(change):
    other = FORWARD.replace('"a"', '"b"')
    root = "#[macro_use] mod defs; mod api; mod client;"
    before = project("pub struct Entry;", "gate! { use crate::api::Entry; }", root)
    before["src/defs.rs"] = FORWARD + other
    assert not change(before, {API: "", "src/defs.rs": other + FORWARD}).breaks


def test_changed_rule_only_silences_its_own_items(change):
    before = project("gate! { pub struct Wrapped; } pub struct Direct;",
                     "use crate::api::{Wrapped, Direct};", "#[macro_use] mod defs; mod api; mod client;")
    before["src/defs.rs"] = FORWARD
    result = change(before, {API: "", "src/defs.rs": FORWARD.replace('"a"', '"b"')})
    assert places(result) == [("Direct", ["src/client.rs:1"])]


@pytest.mark.parametrize("shadow", [False, True])
def test_inner_macro_use_exports_in_textual_order(change, shadow):
    initial, imported = ("", FORWARD) if not shadow else (FORWARD, "macro_rules! gate { ($($i:item)*) => {} }")
    before = project("pub struct Entry;", "use crate::api::Entry;",
                     initial + "mod defs; gate! { mod api; } mod client;")
    before["src/defs.rs"] = "#![macro_use]\n" + imported
    assert places(change(before, {API: ""})) == ([] if shadow else [("Entry", ["src/client.rs:1"])])


def test_local_inner_macros_does_not_use_the_callers_delegate(change):
    root = ("#[macro_export] macro_rules! pass { ($($i:item)*) => {} }"
            "#[macro_export(local_inner_macros)] macro_rules! relay { ($($i:item)*) => { pass! { $($i)* } } }"
            "macro_rules! pass { ($($i:item)*) => { $($i)* } } relay! { mod api; } mod client;")
    assert not change(project("pub struct Entry;", "use crate::api::Entry;", root), {API: ""}).breaks


@pytest.mark.parametrize("condition,runtime", [("test", False), ("unix", True)])
def test_forwarded_cfg_test_sets_the_import_context(change, condition, runtime):
    root = META + ("macro_rules! gate { ($($i:item)*) => { selected! { #![cfg(" + condition
                   + ")] $($i)* } } } mod client; pub mod api;")
    before = project("pub struct Entry;", "gate! { use crate::api::Entry; }", root)
    change(before, {API: before[API] + " // docs"})
    links = review_map.code.read_links(review_map.code.Tree(change.repo, change.head))
    assert API in links.all["src/client.rs"]
    assert (API in links.runtime["src/client.rs"]) == runtime


@pytest.mark.parametrize("before_macro, found", [
    ('#[cfg(feature="x")] compile_error!("no");', True),
    ("thread_local! { static A: u8 = const { 1 }; }", True),
    ('unknown_item_macro!("no");', False),
    # The repository defines its own compile_error!, so its text can define anything.
    ("macro_rules! compile_error { ($($t:tt)*) => { $($t)* } } compile_error!(macro_rules! gate { () => {} });", False),
])
def test_standard_item_macro_keeps_earlier_definitions(change, before_macro, found):
    before = project("pub struct Entry;", "use crate::api::Entry;", "#[macro_use] mod defs; gate! { mod api; } mod client;")
    before["src/defs.rs"] = FORWARD + "\n" + before_macro
    assert places(change(before, {API: ""})) == ([("Entry", ["src/client.rs:1"])] if found else [])


DROP = "macro_rules! inner { ($($i:item)*) => {} }"
INNER = 'macro_rules! inner { ($($i:item)*) => { selected! { #![cfg(feature="b")] $($i)* } } }'


@pytest.mark.parametrize("definitions, found", [
    ('macro_rules! outer { ($($i:item)*) => { selected! { #![cfg(feature="a")] $($i)* } } } outer! { ' + INNER + " }", True),
    ('#[cfg(feature="a")] ' + INNER, True),
    ('#[cfg(feature="a")] ' + INNER + ' #[cfg(not(feature="a"))] ' + INNER.replace('"b"', '"c"'), True),
    ('#[cfg(feature="a")] ' + INNER + ' #[cfg(not(feature="a"))] ' + DROP, False),
    (DROP + ' #[cfg(feature="a")] ' + INNER, False),
    ('unknown_item_macro!(); #[cfg(feature="a")] ' + INNER, False),
    ("use other::inner; " + '#[cfg(feature="a")] ' + INNER, False),
    ("use other::*; " + '#[cfg(feature="a")] ' + INNER, False),
    ("#[macro_use] extern crate other; " + '#[cfg(feature="a")] ' + INNER, False),
])
def test_conditional_definition_is_certain_only_without_an_alternative(change, definitions, found):
    root = META + definitions + " inner! { mod api; } mod client;"
    result = change(project("pub struct Entry;", "use crate::api::Entry;", root), {API: ""})
    assert places(result) == ([("Entry", ["src/client.rs:1"])] if found else [])


@pytest.mark.parametrize("use, linked", [
    ("", False),
    ("use std::sync::Arc;", False),
    ("use other_crate::net::Socket;", False),
    ("use sample_lib::net::Socket;", True),              # supplied by an opaque macro, so not resolved to the end
    ("fn t() { sample_lib::net::connect(); }", True),    # no use item at all
    ("use sample_lib::net; type T = net::Socket;", True),
    ("fn t() { assert_eq!(sample_lib::net::connect(), 1); }", True),
])
def test_an_unresolved_path_into_the_repository_is_no_proof_of_independence(change, use, linked):
    caller = "tests/disk.rs"
    net = {"src/net/mod.rs", "src/net/socket.rs"}
    before = {"Cargo.toml": PACKAGE, "src/lib.rs": "pub mod net; pub mod store;",
              "src/net/mod.rs": "mod socket; tokens! { pub use self::socket::*; }",
              "src/net/socket.rs": "pub struct Socket; pub fn connect() {}",
              "src/store/mod.rs": "pub mod disk;", "src/store/disk.rs": "pub struct Disk;",
              caller: "use sample_lib::store::disk::Disk;\n" + use}
    result = change(before, {p: before[p] + f"\n// {p}" * 150 for p in (*net, "src/store/disk.rs", caller)})
    groups = [{f.path for f in g} for g in result.parts.groups] if result.parts else []
    if not linked:
        assert result.parts.shared is None and net in groups and {caller, "src/store/disk.rs"} in groups
    else:
        # The caller may tie the parts together, but the packet must not call it independent of net.
        assert not groups or result.parts.shared == caller or any(caller in g and net <= g for g in groups)


def test_crate_wide_glob_reexport_joins_the_parts(change):
    front, core, example = "src/lib.rs", "core/src/command.rs", "examples/find.rs"
    before = {"Cargo.toml": PACKAGE + '[dependencies]\nsample-core={path="core"}\n', front: "pub use sample_core::*;",
              "core/Cargo.toml": PACKAGE.replace("sample-lib", "sample-core"),
              "core/src/lib.rs": "mod command; mod parser; pub use command::Command;", core: "pub struct Command;",
              "core/src/parser.rs": "use crate::command::Command;", example: "mod shared; use sample_lib::Command;",
              "examples/shared/mod.rs": "pub fn text() {}"}
    touched = (core, "core/src/parser.rs", example, "examples/shared/mod.rs")
    result = change(before, {p: before[p] + f"\n// {p}" * 150 for p in touched})
    groups = [{f.path for f in g} for g in result.parts.groups] if result.parts else []
    assert not groups or result.parts.shared in {core, example}


@pytest.mark.parametrize("old, reported", [
    ("pub fn run() {}", True),
    ("type T = crate::client::Sender; pub fn run() {}", False),
    ("pub fn run() { let _ = vec![crate::client::Sender]; }", False),
])
def test_a_full_path_in_the_base_is_already_a_directory_link(change, old, reported):
    before = {"Cargo.toml": PACKAGE, "src/lib.rs": "mod client; mod proto;", "src/client/mod.rs": "pub struct Sender;",
              "src/proto/mod.rs": "mod dispatch;", "src/proto/dispatch.rs": old}
    result = change(before, {"src/proto/dispatch.rs": "use crate::client::Sender;\n" + old})
    assert [link[:2] for link in result.new_links] == ([("src/proto", "src/client")] if reported else [])


@pytest.mark.parametrize("value, shared", [("stringify!(crate::api::X)", None),
                                            ("crate::api::X", "src/bridge/mod.rs")])
def test_macro_input_alone_cannot_prove_a_shared_file(change, value, shared):
    before = {"Cargo.toml": PACKAGE, "src/lib.rs": "mod bridge; mod api;",
              "src/bridge/mod.rs": f"mod helper; fn run(){{ let _ = {value}; }}",
              "src/bridge/helper.rs": "pub struct Helper;", API: "pub struct X;"}
    touched = ("src/bridge/mod.rs", "src/bridge/helper.rs", API)
    result = change(before, {p: before[p] + ("\n// " + p) * 180 for p in touched})
    if shared:
        assert result.parts and result.parts.shared == shared
    else:
        assert result.parts is None


@pytest.mark.parametrize("edge", ["use x::beta::item::X;", ""])
def test_extern_crate_self_alias_keeps_a_direct_import_in_the_group(change, edge):
    before = {"Cargo.toml": PACKAGE, "src/lib.rs": "extern crate self as x; mod alpha; mod beta;",
              "src/alpha/mod.rs": "mod helper; " + edge, "src/alpha/helper.rs": "pub struct Helper;",
              "src/beta/mod.rs": "pub mod item;", "src/beta/item.rs": "pub struct X;"}
    result = change(before, {p: s + ("\n// " + p) * 150 for p, s in before.items()
                             if "/alpha/" in p or "/beta/" in p})
    if edge:
        assert result.parts is None or result.parts.shared in {"src/alpha/mod.rs", "src/beta/item.rs"}
    else:
        assert result.parts and result.parts.shared is None and len(result.parts.groups) == 2


@pytest.mark.parametrize("ambiguous", [True, False])
def test_grouping_handles_a_dependency_with_two_cargo_owners(change, ambiguous):
    before = {"p/Cargo.toml": PACKAGE + '[dependencies]\nkit={path="../b"}\n',
              "b/Cargo.toml": PACKAGE.replace("sample-lib", "kit"), "b/src/lib.rs": "pub struct X;",
              "p/src/lib.rs": "mod one; mod two;", "p/src/one.rs": "use kit; type T = kit::X;",
              "p/src/two.rs": "pub struct Y;"}
    if ambiguous:
        before["c/Cargo.toml"] = PACKAGE.replace("sample-lib", "other") + '[lib]\npath="../b/src/lib.rs"'
    result = change(before, {p: s + ("\n// " + p) * 200 for p, s in before.items() if p.endswith(".rs")})
    assert not result.links_note
    links = review_map.code.read_links(review_map.code.Tree(change.repo, change.head))
    possible = links.rust.group_imports({"p/src/one.rs"}, {"b/src/lib.rs"})
    assert ("b/src/lib.rs" in possible["p/src/one.rs"]) == (not ambiguous)


@pytest.mark.parametrize("previous", [True, False])
@pytest.mark.parametrize("same_dirs", [True, False])
def test_directory_history_includes_rust_macro_arguments_for_all_languages(change, previous, same_dirs):
    before = {"a/Cargo.toml": PACKAGE + '[dependencies]\nkit={path="../b"}\n',
              "b/Cargo.toml": PACKAGE.replace("sample-lib", "kit"),
              "a/src/lib.rs": "mod old; mod new;", "a/src/new/mod.rs": "",
              "a/src/old/mod.rs": "fn run(){let _ = vec![kit::old::X];}" if previous else "fn run(){}",
              "b/src/lib.rs": "pub mod old; pub mod new;", "b/src/new/mod.rs": "pub struct Y;",
              "b/src/old/mod.rs": "pub struct X;", "a/src/old/app.py": "", "b/src/old/api.py": "VALUE=1"}
    if same_dirs:
        result = change(before, {"a/src/old/app.py": "from b.src.old.api import VALUE"})
        assert [(a, b, first) for a, b, _, _, first in result.new_links] == (
            [] if previous else [("a/src/old", "b/src/old", True)])
    else:
        result = change(before, {"a/src/new/mod.rs": "use kit::new::Y;"})
        assert [(a, b, first) for a, b, _, _, first in result.new_links] == [
            ("a/src/new", "b/src/new", not previous)]


@pytest.mark.parametrize("body", ["use " * 1000, "use crate::helper::X;"])
def test_group_path_scanner_does_not_rescan_the_rest_of_a_macro_for_each_use(change, monkeypatch, body):
    before = {"Cargo.toml": PACKAGE, "src/lib.rs": "mod helper; fn run(){let _=stringify!(" + body + ");}",
              "src/helper.rs": "pub struct X;"}
    scanned = 0
    original = rust.Reader.end

    def measured(reader, start, end, stops, strict=False):
        nonlocal scanned
        stop = original(reader, start, end, stops, strict)
        scanned += stop - start
        return stop

    monkeypatch.setattr(rust.Reader, "end", measured)
    result = change(before, {p: s + ("\n// " + p) * 260 for p, s in before.items() if p.endswith(".rs")})
    assert not result.links_note and not result.breaks
    assert scanned < 10 * len(body)


@pytest.mark.parametrize("condition, found", [("not(all())", False), ("not(any())", True)])
def test_negated_constant_cfg_on_macro_call(change, condition, found):
    root = "macro_rules! pass { ($($i:item)*) => { $($i)* } } mod api; mod client;"
    caller = f"#[cfg({condition})] pass! {{ use crate::api::Entry; }}"
    result = change(project("pub struct Entry;", caller, root), {API: ""})
    assert places(result) == ([("Entry", ["src/client.rs:1"])] if found else [])


def test_rust_history_budget_preserves_links_between_python_only_trees(change, monkeypatch):
    def exhausted(*_):
        raise review_map.code.TooLarge()

    monkeypatch.setattr(rust.Index, "group_imports", exhausted)
    before = {"Cargo.toml": PACKAGE, "src/lib.rs": "mod left; mod right;",
              "src/left/mod.rs": "", "src/right/mod.rs": "pub struct X;", "web/app.py": "", "core/api.py": "Y = 1"}
    result = change(before, {"src/left/mod.rs": "use crate::right::X;", "web/app.py": "from core.api import Y"})
    assert [(a, b, first) for a, b, _, _, first in result.new_links] == [("web", "core", True)]
