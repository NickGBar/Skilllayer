import os
import subprocess

import pytest

from skilllayer import diff_coverage as coverage
from skilllayer.review_map import changed_files


class Repo:
    def __init__(self, path):
        self.path = path
        path.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "core.autocrlf", "false")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.path), *args], text=True).strip()

    def write(self, path, content):
        target = self.path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode() if isinstance(content, str) else content)

    def commit(self):
        self.git("add", ".")
        self.git("commit", "-qm", "synthetic", "--allow-empty")
        return self.git("rev-parse", "HEAD")

    def measure(self, base, head, *reports):
        return coverage.measure(self.path, base, head, list(reports), changed_files(self.path, base, head))


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path / "repo")


@pytest.fixture
def reports(tmp_path):
    def write(content, name="report.unknown"):
        path = tmp_path / name
        path.write_bytes(content.encode() if isinstance(content, str) else content)
        return path
    return write


@pytest.mark.parametrize("extension", [".xml", ".info"])
def test_formats_bridging_blank_unlisted_and_positive_lines(repo, reports, extension):
    base = repo.commit()
    repo.write("src/price.py", "a = 1\n\t \nb = 1\nc = 1\nd = 1\ne = 1\nf = 1\n\ng = 1\n")
    head = repo.commit()
    xml = """<?xml version="1.0"?>
<!DOCTYPE coverage SYSTEM "https://example.invalid/cobertura.dtd">
<coverage>
  <sources><source>.</source></sources>
  <packages><package><classes><class filename="src/price.py"><lines>
    <line number="1" hits="0"/><line number="2" hits="0"/>
    <line number="4" hits="0"/><line number="5" hits="2"/>
    <line number="6" hits="0"/><line number="7" hits="0"/>
    <line number="8" hits="1"/><line number="9" hits="0"/>
  </lines></class></classes></package></packages>
</coverage>
"""
    lcov = """TN:fixture
SF:src/price.py
DA:1,0
DA:2,0
DA:4,0,checksum
DA:5,2
DA:6,0
DA:7,0
DA:8,1
DA:9,0
end_of_record
"""
    report = reports(xml if extension == ".xml" else lcov, "swapped.info" if extension == ".xml" else "swapped.xml")
    result = repo.measure(base, head, report)
    assert result.problems == result.no_data == []
    assert result.files == [coverage.FileGaps("src/price.py", 6, [(1, 4), (6, 7), (9, 9)])]
    assert result.files[0].missed_count == 5
    section = "\n".join(coverage.render(result, "en", limit=10))
    assert "Of 6 changed lines the report can measure, tests ran 1." in section
    assert "`src/price.py`: 1–4, 6–7, 9 (5 lines)" in section


def test_repeated_classes_and_matrix_any_job_can_run_a_line(repo, reports):
    base = repo.commit()
    repo.write("src/math.go", "package math\nvar n = 1\nvar m = 2\nvar k = 3\n")
    head = repo.commit()
    one = reports("""<coverage><packages><package><classes>
      <class filename="src/math.go"><lines><line number="2" hits="0"/><line number="3" hits="1"/></lines></class>
      <class filename="src/math.go"><lines><line number="3" hits="0"/><line number="4" hits="0"/></lines></class>
    </classes></package></packages></coverage>""")
    two = reports("SF:src/math.go\nDA:2,5\nDA:3,0\nDA:4,0\nend_of_record\n", "job-two")
    assert repo.measure(base, head, one).files[0].missed == [(2, 2), (4, 4)]
    for matrix in [(one, two), (two, one)]:
        assert repo.measure(base, head, *matrix).files == [coverage.FileGaps("src/math.go", 3, [(4, 4)])]


def test_git_paths_and_line_endings(repo, reports):
    original = [f"value_{i} = {i}" for i in range(1, 12)]
    repo.write("src/old.py", "\n".join(original) + "\n")
    repo.write("src/deleted.py", "removed = 1\n")
    repo.write("src/binary.py", b"\x00old\n")
    repo.write("src/crlf.py", b"a = 1\r\nb = 1\r\n")
    repo.write("src/only_removal.py", "a = 1\nb = 1\n")
    repo.write("src/pure_rename.py", "x = 2\n")
    base = repo.commit()
    (repo.path / "src/old.py").rename(repo.path / "src/moved.py")
    original[4] = "value_5 = 100"
    repo.write("src/moved.py", "\n".join(original) + "\n")
    (repo.path / "src/deleted.py").unlink()
    (repo.path / "src/pure_rename.py").rename(repo.path / "src/unchanged.py")
    repo.write("src/binary.py", b"\x00new\n")
    repo.write("src/crlf.py", b"a = 1\r\n \r\nb = 2\r\n")
    repo.write("src/only_removal.py", "a = 1\n")
    repo.write("src/цена.py", "new = 1")  # No final newline.
    for path in ["tests/test_demo.py", "setup.py", "package-lock.json", "src/gen.pb.go", "README.md"]:
        repo.write(path, "ignored\n")
    head = repo.commit()
    names = {row.path: row.status for row in changed_files(repo.path, base, head)}
    assert names["src/moved.py"] == "R"
    report = reports("""SF:src/moved.py
DA:1,0
DA:5,0
end_of_record
SF:src/deleted.py
DA:1,0
end_of_record
SF:src/binary.py
DA:1,0
end_of_record
SF:src/crlf.py
DA:2,0
DA:3,0
end_of_record
SF:src/цена.py
DA:1,0
end_of_record
SF:src/unchanged.py
DA:1,0
end_of_record
SF:src/only_removal.py
DA:1,0
end_of_record
SF:tests/test_demo.py
DA:1,0
end_of_record
SF:setup.py
DA:1,0
end_of_record
SF:package-lock.json
DA:1,0
end_of_record
SF:src/gen.pb.go
DA:1,0
end_of_record
""")
    result = repo.measure(base, head, report)
    assert result.no_data == result.problems == []
    assert result.files == [
        coverage.FileGaps("src/crlf.py", 1, [(3, 3)]),
        coverage.FileGaps("src/moved.py", 1, [(5, 5)]),
        coverage.FileGaps("src/цена.py", 1, [(1, 1)]),
    ]


def test_missing_file_and_missing_line_are_different(repo, reports):
    repo.write("listed.py", "a = 1\nb = 1\n")
    base = repo.commit()
    repo.write("listed.py", "a = 1\nb = 2\n")
    repo.write("empty.java", "class Empty {}\n")
    repo.write("missing.py", "missing = 1\n")
    head = repo.commit()
    report = reports("SF:listed.py\nDA:1,0\nend_of_record\nSF:empty.java\nend_of_record\n")
    result = repo.measure(base, head, report)
    assert result.files == result.problems == []
    assert result.no_data == ["missing.py"]
    rendered = "\n".join(coverage.render(result, "en", limit=10))
    assert "There are no measured changed lines." in rendered
    assert "No data: `missing.py`." in rendered and "--cov=<package>" in rendered


def test_ranges_stop_at_hunk_boundaries_and_worktree_is_ignored(repo, reports):
    repo.write("script.js", "let a = 0\nlet b = 0\nlet c = 0\n")
    base = repo.commit()
    repo.write("script.js", "let a = 1\nlet b = 0\nlet c = 1\n")
    head = repo.commit()
    repo.write("script.js", "\n")
    report = reports("SF:script.js\nDA:1,0\nDA:3,0\nend_of_record\n")
    assert repo.measure(base, head, report).files == [coverage.FileGaps("script.js", 2, [(1, 1), (3, 3)])]


def test_merge_base_excludes_changes_only_on_the_base_side(repo, reports):
    repo.write("file.py", "a = 0\nb = 0\n")
    ancestor = repo.commit()
    repo.write("file.py", "a = 1\nb = 0\n")
    base = repo.commit()
    repo.git("checkout", "--detach", ancestor)
    repo.write("file.py", "a = 0\nb = 1\n")
    head = repo.commit()
    report = reports("SF:file.py\nDA:1,0\nDA:2,0\nend_of_record\n")
    assert repo.measure(base, head, report).files == [coverage.FileGaps("file.py", 1, [(2, 2)])]


@pytest.mark.parametrize("source, filename, target", [
    (None, "{repo}/src/a.py", "src/a.py"),
    (None, "/builds/group/project/src/a.py", "src/a.py"),
    (None, r"C:\builds\group\project\src\a.py", "src/a.py"),
    (None, "./src/a.py", "src/a.py"),
    ("/app/src", "pkg/a.py", "src/pkg/a.py"),
    ("{repo}/src", "pkg/a.py", "src/pkg/a.py"),
    ("src", "pkg/a.py", "src/pkg/a.py"),
    ("missing", "src/a.py", "src/a.py"),
    ("{repo}/src", "pkg/local.py", "src/pkg/local.py"),
    (None, "{repo}/pkg/local.py", "pkg/local.py"),
    (None, "src/utils.py", "src/utils.py"),
    (None, "/container/src/only.java", "src/only.java"),
    (None, "/not-a-checkout/hiddensrc/a.py", None),
    (None, "utils.py", None),
    (None, "/container/tests/utils.py", "tests/utils.py"),
    (None, "/container/src/pkg/local.py", None),
    (None, "../src/a.py", None),
    ("../", "src/a.py", "src/a.py"),
    ("{repo}/../repo/src", "pkg/local.py", "pkg/local.py"),
])
def test_path_precedence_tail_ambiguity_and_traversal(repo, reports, source, filename, target):
    # Ambiguity is tested against the whole head, even unchanged files and tests.
    repo.write("tests/utils.py", "unchanged utility\n")
    repo.write("pkg/local.py", "a = 0\n")
    base = repo.commit()
    paths = ["src/a.py", "src/pkg/a.py", "src/pkg/local.py", "pkg/local.py", "src/utils.py", "src/only.java"]
    for path in paths:
        repo.write(path, "line = 1\n")
    head = repo.commit()
    sources = f"<sources><source>{source.format(repo=repo.path)}</source></sources>" if source else ""
    # Sources can come after the classes.
    report = reports(f"""<coverage><packages><package><classes>
    <class filename="{filename.format(repo=repo.path)}"><lines><line number="1" hits="0"/></lines></class>
    </classes></package></packages>{sources}</coverage>""")
    result = repo.measure(base, head, report)
    if target is None:
        assert result.files == []
        assert result.no_data == sorted(paths)
        assert result.problems == ["no_paths_match"]
    elif target == "tests/utils.py":
        assert result.files == result.problems == []
        assert result.no_data == sorted(paths)
    else:
        assert result.files == [coverage.FileGaps(target, 1, [(1, 1)])]
        assert result.no_data == sorted(set(paths) - {target})
        assert result.problems == []


def test_first_matching_source_root_wins(repo, reports):
    base = repo.commit()
    repo.write("src/a.py", "a = 1\n")
    repo.write("lib/a.py", "a = 2\n")
    head = repo.commit()
    report = reports("""<coverage>
    <sources><source>absent</source><source>lib</source><source>src</source></sources>
    <class filename="a.py"><lines><line number="1" hits="0"/></lines></class>
    </coverage>""")
    result = repo.measure(base, head, report)
    assert result.files == [coverage.FileGaps("lib/a.py", 1, [(1, 1)])]
    assert result.no_data == ["src/a.py"] and result.problems == []


@pytest.mark.parametrize("bad, reason", [
    (None, "unreadable"),
    ("", "unknown_format"),
    ('{"coverage": []}', "unknown_format"),
    ("<other/>", "unknown_format"),
    ('<coverage><class filename="main.py"><line number="1" hits="1"/></class>', "unknown_format"),
    ('<!DOCTYPE coverage [<!ENTITY a "synthetic"><!ENTITY b "&a;&a;">]><coverage>&b;</coverage>', "unknown_format"),
    (b" " * 16380 + b'<!DOCTYPE coverage [<!ENTITY a "synthetic">]><coverage/>', "unknown_format"),
    ('<coverage><class filename="main.py"><line number="1" hits="-1"/></class></coverage>', "unknown_format"),
    ("SF:main.py\nDA:1,1\nDA:1,broken\nend_of_record\n", "unknown_format"),
    ("SF:main.py\nDA:1,-1\nend_of_record\n", "unknown_format"),
    ("SF:main.py\nDA:0,1\nend_of_record\n", "unknown_format"),
    ("SF:main.py\nDA:1,1\n", "unknown_format"),
    ("SF:other.py\nDA:1,1\nend_of_record\n", "no_paths_match"),
    ("SF:main.py\nDA:1,1\nDA:2,0\nend_of_record\n", "other_version"),
    ("SF:main.py\nDA:1,1\nend_of_record\nSF:unchanged.java\nDA:2,0\nend_of_record\n", "other_version"),
])
def test_bad_report_never_contributes_partial_results(repo, reports, bad, reason):
    repo.write("unchanged.java", "class Example {}")
    base = repo.commit()
    repo.write("main.py", "value = 1")
    head = repo.commit()
    valid = reports("SF:main.py\nDA:1,0\nend_of_record\n", "valid")
    invalid = valid.with_name("bad") if bad is None else reports(bad, "bad")
    result = repo.measure(base, head, invalid, valid)
    assert result.files == [coverage.FileGaps("main.py", 1, [(1, 1)])]
    assert result.no_data == []
    assert result.problems == [reason]
    assert result.problem_reports == ["bad"]
    text = "\n".join(coverage.render(result, "en", limit=10))
    assert "`bad`:" in text and reason not in text and str(invalid.parent) not in text


def test_sparse_size_limit(repo, reports):
    base = repo.commit()
    repo.write("main.py", "value = 1\n")
    head = repo.commit()
    large = reports("")
    with large.open("r+b") as stream:
        stream.truncate(65 * 1024 * 1024)
    result = repo.measure(base, head, large)
    assert result.problems == ["too_large"]
    assert result.files == [] and result.no_data == ["main.py"]


def test_utf16_cobertura_rejects_declarations_in_either_byte_order(repo, reports):
    base = repo.commit()
    repo.write("main.py", "value = 1\n")
    head = repo.commit()
    body = '<coverage><class filename="main.py"><line number="1" hits="0"/></class></coverage>'
    for encoding, bom in [("utf-16-le", b"\xff\xfe"), ("utf-16-be", b"\xfe\xff")]:
        valid = reports(bom + body.encode(encoding), encoding)
        invalid = reports(bom + ('<!DOCTYPE coverage [<!ENTITY a "synthetic">]>' + body).encode(encoding))
        result = repo.measure(base, head, valid, invalid)
        assert result.files == [coverage.FileGaps("main.py", 1, [(1, 1)])]
        assert result.problems == ["unknown_format"]


def test_non_regular_report_is_unreadable(repo, reports):
    base = repo.commit()
    repo.write("main.py", "value = 1\n")
    head = repo.commit()
    source = reports("")
    assert repo.measure(base, head, source.parent).problems == ["unreadable"]
    if hasattr(os, "mkfifo"):
        fifo = source.with_name("pipe")
        os.mkfifo(fifo)
        assert repo.measure(base, head, fifo).problems == ["unreadable"]


def test_paths_are_rendered_only_inside_safe_code_spans(repo, reports):
    path = "src/my file`|<details>\n.py"
    base = repo.commit()
    repo.write(path, "private = 'not for the packet'\n")
    head = repo.commit()
    report = reports("""<coverage><class filename="src/my file`|&lt;details&gt;&#10;.py">
    <lines><line number="1" hits="0"/></lines></class></coverage>""")
    broken = reports("broken", "`|<details>\n.xml")
    result = repo.measure(base, head, report, broken)
    assert result.files == [coverage.FileGaps(path, 1, [(1, 1)])]
    text = "\n".join(coverage.render(result, "en", limit=10))
    assert "- `src/my file'¦<details>�.py`: 1 (1 line)" in text
    assert "- `'¦<details>�.xml`: " in text
    assert "not for the packet" not in text


def test_render_ranking_file_range_and_no_data_limits():
    result = coverage.DiffCoverage(
        [coverage.FileGaps(f"src/small{i:02}.py", 1, [(1, 1)]) for i in range(11)]
        + [coverage.FileGaps("src/large.py", 13, [(i, i) for i in range(1, 20, 2)])],
        [f"src/missing{i}.py" for i in range(7)], [],
    )
    rows = coverage.render(result, "en", limit=20)
    assert rows[2] == "Of 24 changed lines the report can measure, tests ran 3."
    assert rows[4] == "- `src/large.py`: 1, 3, 5, 7, 9, 11, 13, 15, …and 2 more (10 lines)"
    assert sum(row.startswith("- `src/") for row in rows) == 10
    assert "- …and 2 more" in rows
    assert any("missing4.py`, …and 2 more" in row for row in rows)
    assert "missing5.py" not in "\n".join(rows)
    assert sum(row.startswith("- `src/") for row in coverage.render(result, "en", limit=2)) == 2


def test_render_all_ran_is_not_a_claim_of_assertions():
    result = coverage.DiffCoverage([coverage.FileGaps("a.py", 1, [])], [], [])
    en = "\n".join(coverage.render(result, "en", limit=10))
    ru = "\n".join(coverage.render(result, "ru", limit=10))
    assert "Tests ran all measured changed lines." in en
    assert "does not prove a test checked it" in en
    assert "соответствие переданного пользователем отчёта этому коммиту не подтверждено" in ru
    assert coverage.render(None, "en", limit=10) == ["Coverage of changed lines was not measured."]


def _class(name, hits):
    return f'<class filename="{name}"><lines>' + "".join(
        f'<line number="{n}" hits="{hits}"/>' for n in (1, 2, 3)) + "</lines></class>"


def _xml(source, *classes):
    return (f"<coverage><sources><source>{source}</source></sources><packages><package><classes>"
            + "".join(_class(*c) for c in classes) + "</classes></package></packages></coverage>")


def _lcov(*files):
    return "".join(f"SF:{name}\n" + "".join(f"DA:{n},{hits}\n" for n in lines) + "end_of_record\n"
                   for name, hits, lines in files)


ALL = (1, 2, 3)


@pytest.mark.parametrize("tracked, report, missed", [
    # A file of the standard library shares only its name with ours.
    (["utils.py", "src/app/main.py"],
     _lcov(("/usr/lib/python3/utils.py", 0, ALL), ("/builds/p/src/app/main.py", 1, ALL)), {"src/app/main.py": 0}),
    # Its length must not discard the whole report as another version.
    (["utils.py", "src/app/main.py"],
     _lcov(("/usr/lib/python3/utils.py", 1, (900,)), ("/builds/p/src/app/main.py", 0, ALL)), {"src/app/main.py": 3}),
    # --cov=mypkg in a container: names are relative to the package, not to the repository.
    (["cli.py", "src/mypkg/cli.py", "src/mypkg/core.py"],
     _xml("/app/src/mypkg", ("cli.py", 0), ("core.py", 1)), {"src/mypkg/cli.py": 3, "src/mypkg/core.py": 0}),
    (["src/mypkg/__init__.py", "src/other/__init__.py"],
     _xml("/app/src/mypkg", ("__init__.py", 0)), {"src/mypkg/__init__.py": 3}),
    # A report of one package in a monorepo, and its negative twin made at the root.
    (["src/index.ts", "packages/a/src/index.ts", "packages/a/src/b.ts"],
     _lcov(("src/index.ts", 0, ALL), ("src/b.ts", 1, ALL)), {"packages/a/src/index.ts": 3, "packages/a/src/b.ts": 0}),
    (["src/index.ts", "packages/a/src/index.ts"], _lcov(("src/index.ts", 0, ALL)), {"src/index.ts": 3}),
    (["src/index.ts", "packages/a/src/index.ts", "packages/a/src/b.ts"],
     _xml(".", ("src/index.ts", 0), ("src/b.ts", 1)), {"packages/a/src/index.ts": 3, "packages/a/src/b.ts": 0}),
    # Two packages fit equally well.
    (["a/src/x.ts", "b/src/x.ts"], _lcov(("src/x.ts", 0, ALL)), {}),
    # A subdirectory copied to the container root.
    (["backend/pkg/a.py", "backend/pkg/b.py"],
     _xml("/app", ("pkg/a.py", 0), ("pkg/b.py", 1)), {"backend/pkg/a.py": 3, "backend/pkg/b.py": 0}),
    # Another package's sources.
    (["src/utils.py"], _xml("/usr/lib/python3/foo", ("utils.py", 0)), {}),
    (["src/core/utils.py"], _xml("{repo}/.venv/lib/foo", ("core/utils.py", 0)), {}),
])
def test_names_are_matched_by_one_shared_root(repo, reports, tracked, report, missed):
    base = repo.commit()
    for path in tracked:
        repo.write(path, "a = 1\nb = 2\nc = 3\n")
    head = repo.commit()
    result = repo.measure(base, head, reports(report.replace("{repo}", str(repo.path))))
    assert {f.path: f.missed_count for f in result.files} == missed
