"""Synthetic Git trees and graph shapes for the optional reviewer reading groups."""
import itertools
import subprocess

import pytest

from skilllayer import _change_parts as parts
from skilllayer import _code_links as code
from skilllayer import review_map


@pytest.fixture
def change(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    def tree(files):
        for name, body in files.items():
            path = tmp_path / name
            if body is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(body, encoding="utf-8")
        git("add", "-A")
        return git("write-tree")

    def build(base, head):
        git("init", "-q")
        old, new = tree(base), tree(head)
        return review_map.build(tmp_path, old, new)
    return build


def body(name, count):
    return "".join(f"# {name} {i}\n" for i in range(count))


def pair(name, lines=250):
    return {f"{name}/core.py": body(name, lines), f"{name}/test_use.py": "from . import core\n"}


def block(result, lang="en"):
    return "\n".join(parts.render(result.parts, lang)) if result.parts else ""


def test_two_parts_after_inventory_with_sizes_tests_and_start(change):
    result = change({}, {**pair("shipping"), **pair("ledger", 260)})
    assert [row[0].path for row in result.parts.groups] == ["ledger/core.py", "shipping/core.py"]
    for lang, heading, sizes, order in [("en", "Parts of the change", "Lines (+/−)", "Where to start"),
                                        ("ru", "Части изменения", "Строк (+/−)", "С чего начать")]:
        packet = "\n".join(review_map.render(result, lang))
        assert packet.index(sizes) < packet.index("### " + heading) < packet.index("### " + order)
        assert "| `ledger` | 2 | +261 / −0 | `ledger/test_use.py` | `ledger/core.py` |" in packet
    assert "Not in any part" not in block(result)


def test_deleted_imports_project_renamed_targets_to_the_current_path(change):
    result = change({"old.py": body("old", 251), "retired.py": "import old\n" + body("retired", 250)},
                    {"old.py": None, "retired.py": None, "moved.py": body("old", 251), **pair("new")})
    assert {f.path for g in result.parts.groups for f in g} == {"moved.py", "retired.py", *pair("new")}
    assert any(f.renamed_unchanged and f.path == "moved.py" for f in result.files)
    assert "| `.` | 2 | +0 / −251 | — | `retired.py` |" in block(result)


def test_surviving_importer_uses_only_head_and_unchanged_bridge_is_out_of_scope(change):
    base = {"common.py": "X=1\n", "a/main.py": "from b import main\n", "b/main.py": "X=1\n"}
    head = {f"{d}/main.py": "import common\n" + body(d, 250) for d in ("a", "b")}
    head.update({f"{d}/test_local.py": "from . import main\n" for d in ("a", "b")})
    result = change(base, head)
    assert result.parts.shared is None
    assert len(result.parts.groups) == 2
    assert "unchanged files" in block(result)


def test_left_out_files_have_reasons_and_cannot_supply_size_or_test_ownership(change):
    extra = {"README.md": "docs", "setup.py": "import solo", "big.go": "package main", "bad.py": "class :",
             "test_core.py": "import missing\n", "solo.py": "import solo\n", "out.min.js": "", "data.json": "{}"}
    result = change({}, {**pair("a"), **pair("b"), **extra})
    assert result.parts.excluded == {"config": 1, "docs": 1, "generated": 1, "data": 1,
                                     "unsupported": 1, "unread": 1, "unlinked": 2}
    assert "test_core.py" not in block(result)
    assert "без найденных связей" in block(result, "ru")


def test_one_changed_type_barrel_between_substantial_groups(change):
    result = change({}, {"shared.ts": "export type Id = string\n",
                         **{f"{d}/core.ts": "import type {Id} from '../shared'\n" + "// value\n" * 249
                            for d in ("a", "b")},
                         **{f"{d}/test_use.ts": "import './core'\n" for d in ("a", "b")}})
    assert result.parts.shared == "shared.ts"
    assert "Read `shared.ts` first" in block(result)
    assert "Сначала прочтите `shared.ts`" in block(result, "ru")
    assert all(len(g) == 2 for g in result.parts.groups)


def test_changed_test_importing_two_parts_is_a_shared_file(change):
    result = change({}, {"test_both.py": "import a, b\n", "a.py": body("a", 250), "b.py": body("b", 250)})
    assert result.parts.shared == "test_both.py"
    assert all(len(g) == 1 for g in result.parts.groups)


def test_two_cross_cutting_tests_prevent_a_split(change):
    result = change({}, {"a.py": body("a", 250), "b.py": body("b", 250),
                         "test_first.py": "import a, b\n", "test_second.py": "import b, a\n"})
    assert result.parts is None


@pytest.mark.parametrize("lines, offered", [(105, False), (125, True)])
def test_setting_a_file_aside_is_not_offered_for_a_crumb(change, lines, offered):
    result = change({}, {**pair("a", 1000), **pair("b", lines), "registry.py": "from a import core\nfrom b import core\n"})
    assert bool(result.parts) is offered


def test_small_disconnected_group_does_not_hide_the_one_file_cut(change):
    result = change({}, {**pair("a"), **pair("b"), **pair("c", 5),
                         "registry.py": "from a import core\nfrom b import core\n"})
    assert result.parts.shared == "registry.py"
    assert [len(g) for g in result.parts.groups] == [2, 2]
    assert "Other groups: 1 (2 files)." in block(result)


@pytest.mark.parametrize("files", [
    {**pair("a", 247), **pair("b", 250)},  # 499 linked lines
    {**pair("a", 400), **pair("b", 79), "manual.md": body("manual", 1000), "solo.py": body("solo", 500)},
    {**pair("a", 500), **pair("b", 79)},  # only one substantial side
    {"a.py": body("a", 500), "b.py": body("b", 500), "test_a.py": "pass"},
    {"a.rs": body("a", 500), "b.go": body("b", 500)},
    {"a.py": "import b\n" + body("a", 300), "b.py": "import a\n" + body("b", 300)},
    {"a.py": "import b, c\n" + body("a", 200), "b.py": "import c\n" + body("b", 200),
     "c.py": "import a\n" + body("c", 200)},  # needs two cuts
    {**pair("a", 500), "tests/test_one.py": "from . import helper\n", "tests/helper.py": body("t", 500)},
    {"core.py": body("core", 500), "test_a.py": "import core\n", "test_b.py": "import core\n"},
])
def test_silent_without_two_substantial_linked_code_parts(change, files):
    result = change({}, files)
    assert result.parts is None
    assert "### Части изменения" not in review_map.render(result)
    assert "### Parts of the change" not in review_map.render(result, "en")


def test_unparsed_bridge_never_connects_or_becomes_a_part(change):
    result = change({}, {"a.py": "import bad\n" + body("a", 300), "b.py": "import bad\n" + body("b", 300),
                         "bad.py": "x = (\n"})
    assert result.parts is None


def test_exact_size_boundary(change):
    result = change({}, {**pair("a", 80), **pair("b", 418)})
    assert len(result.parts.groups) == 2


def test_folded_rows_and_hostile_paths(change):
    files = {}
    for name in ["a`|\n#", "b", "c", "d", "e", "f", "g", "h"]:
        files.update(pair(name, 80))
    result = change({}, files)
    text = block(result)
    assert len(result.parts.groups) == 6
    assert "Other groups: 2 (4 files)." in text
    assert "a'¦�#/core.py" in text
    assert "|\n#" not in block(result, "ru")


def test_changed_tests_are_named_up_to_the_packet_limit(change):
    files = {**pair("a"), **pair("b")}
    files.update({f"a/test_{n}.py": "from . import core\n" for n in range(5)})
    text = block(change({}, files))
    assert "`a/test_0.py`, `a/test_1.py`, `a/test_2.py`, `a/test_3.py` and 2 more" in text


def test_edge_budget_is_silent(change, monkeypatch):
    monkeypatch.setattr(parts, "MAX_TARGETS", 1)
    assert change({}, {**pair("a"), **pair("b")}).parts is None


def test_tree_limit_does_not_emit_a_partial_split(change, monkeypatch):
    monkeypatch.setattr(code, "MAX_FILES", 3)
    result = change({}, {**pair("a"), **pair("b")})
    assert result.links_note == "too_large"
    assert result.parts is None


def test_single_cut_matches_removing_each_vertex_in_all_connected_four_file_shapes():
    nodes = ["a", "b", "c", "d"]
    edges = list(itertools.combinations(nodes, 2))
    weight = dict(zip(nodes, (100, 200, 0, 80)))
    for mask in range(1 << len(edges)):
        graph = {p: set() for p in nodes}
        for i, (a, b) in enumerate(edges):
            if mask & (1 << i):
                graph[a].add(b)
                graph[b].add(a)
        if len(parts._components(graph)) != 1:
            continue
        cuts = []
        for p in nodes:
            sizes = sorted((sum(weight[n] for n in g) for g in parts._components(graph, p)), reverse=True)
            real = [size for size in sizes if size >= parts.MIN_CODE_LINES]
            if len(real) >= 2:
                cuts.append((-real[1], -len(real), p))
        assert parts._separator(nodes, graph, weight) == (min(cuts)[2] if cuts else None)


def test_long_chain_uses_one_cut_without_recursion():
    count = 2001
    files = [review_map.Changed(f"m{i}.py", f"m{i}.py", 2, 0, "A") for i in range(count)]
    links = code.Links(all={f.path: {files[i-1].path} if i else set() for i, f in enumerate(files)})
    result = parts.find(files, code.Links(), links)
    assert result.shared == "m1000.py"
    assert [len(g) for g in result.groups] == [1000, 1000]


def test_cut_requires_at_least_one_tenth_including_fractional_lines(change):
    result = change({}, {**pair("a", 899), **pair("b", 100),
                         "registry.py": "from a import core\nfrom b import core\n"})
    assert result.parts is None  # 100 of 1001 changed code lines


def test_python_import_from_package_links_its_initializer(change):
    files = {"pkg/__init__.py": "import helper\n" + body("init", 250), "helper.py": "X=1\n",
             "pkg/sub.py": body("sub", 250), "caller.py": "from pkg import sub\n"}
    result = change({}, files)
    assert result.parts is None or result.parts.shared is not None


def test_folded_copy_also_applies_to_equal_sized_groups(change):
    files = {p: content for d in "abcdefg" for p, content in pair(d, 90).items()}
    result = change({}, files)
    assert result.parts.folded_groups == 1
    assert "Smaller" not in block(result) and "Мелких" not in block(result, "ru")


def test_reciprocal_typescript_baseurl_imports_join_the_same_group(change):
    files = {"tsconfig.json": '{"compilerOptions":{"baseUrl":"./src"}}'}
    for side, other in [("one", "two"), ("two", "one")]:
        files[f"src/{side}/core.ts"] = f"import '{other}/core'\n" + "// code\n" * 250
        files[f"src/{side}/entry.ts"] = "import './core'\n"
    result = change({}, files)
    assert result.parts is None


@pytest.mark.parametrize("use", ["import pkg\nclass S(pkg.web.Handler): pass\n", "import pkg as p\nclass S(p.web.Handler): pass\n"])
def test_a_module_used_through_its_package_joins_the_part(change, use):
    files = {"web.py": body("w", 250), "socket.py": use + body("s", 250)}
    files = {"pkg/" + name: text for name, text in files.items()} | {
        "test_web.py": "import pkg.web\n", "test_socket.py": "import pkg.socket\n"}
    assert change({"pkg/__init__.py": ""}, files).parts is None


def script(name, count):
    return "".join(f"// {name} {i}\n" for i in range(count))


@pytest.mark.parametrize("use, source, joined", [
    ("import S3 from '../lib/S3.js'\n", "S3.tsx", True),
    ("import S3 from '@shop/s3/es/lib/S3'\n", "lib/S3.ts", True),
    ("import S3 from '@shop/s3/dist/esm/S3.js'\n", "S3.ts", True),
    ("import S3 from '@shop/s3/lib/index.js'\n", "index.ts", True),
    ("import S3 from 'other/lib/S3.js'\n", "S3.ts", False),
    ("import S3 from '../lib/Other.js'\n", "S3.ts", False),
])
def test_an_import_of_build_output_joins_the_part_of_its_source(change, use, source, joined):
    result = change({}, {
        "packages/s3/package.json": '{"name": "@shop/s3"}',
        f"packages/s3/src/{source}": script("source", 250) + "export default 1\n",
        "packages/s3/src/helper.ts": f"import S3 from './{source.rsplit('.', 1)[0]}'\n",
        "packages/s3/test/S3.test.ts": use + script("test", 5),
        "apps/web/page.ts": "import '../../packages/s3/test/S3.test'\n" + script("page", 250)})
    assert (result.parts is None) if joined else (len(result.parts.groups) == 2)


def test_a_guessed_build_source_is_no_evidence(change):
    base = {"package.json": '{"name": "shop"}', "src/pay.ts": "export function pay(a: number) {}\n",
            "test/pay.test.ts": "import { pay } from '../lib/pay.js'\npay(1)\n"}
    result = change(base, {"src/pay.ts": "export function settle(a: number) {}\n"})
    assert not result.breaks and not result.lost


@pytest.mark.parametrize("use, joined", [
    ("use super::*;\nuse kernels::Depth;\n", True),
    ("use super::*;\nfn check() { kernels::run(); }\n", True),
    ("use crate::depth::*;\nfn check() { kernels::run(); }\n", True),
    ("use super::*;\nmod nested { use super::*; fn check() { kernels::run(); } }\n", True),
    ("use super::*;\nfn check() { other::run(); }\n", False),
    ("fn check() { kernels::run(); }\n", False),  # not a name of this module
])
def test_a_rust_name_that_comes_through_a_glob_joins_the_parts(change, use, joined):
    result = change({"Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',
                     "src/lib.rs": "pub mod depth;\n",
                     "src/depth/mod.rs": "pub(crate) mod kernels;\nmod tests;\n",
                     "src/depth/kernels.rs": "", "src/depth/tests.rs": ""},
                    {"src/depth/kernels.rs": "pub trait Depth {}\npub fn run() {}\n" + script("kernel", 250),
                     "src/depth/tests.rs": use + script("check", 250),
                     "src/depth/mod.rs": "pub(crate) mod kernels;\nmod tests;\n" + script("mod", 30)})
    names = [[f.path for f in g] for g in result.parts.groups] if result.parts else []
    together = not any("src/depth/kernels.rs" in g and "src/depth/tests.rs" not in g for g in names)
    assert together is joined
