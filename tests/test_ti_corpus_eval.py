import json
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_evaluator_report_for_three_cases(tmp_path):
    output = tmp_path / "report.json"
    process = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/ti_corpus_eval.py"),
            "--case", "docs-usage-example",
            "--case", "instructions-agents",
            "--case", "skip-existing-ceiling",
            "--output", str(output),
        ],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )

    report = json.loads(output.read_text(encoding="utf-8"))
    assert report.keys() == {
        "schema_version", "date", "gate_source_commit", "run_tests",
        "cases", "categories", "totals",
    }
    assert report["schema_version"] == 1
    assert report["run_tests"] is False
    assert len(report["cases"]) == 3
    assert len(report["categories"]) == 3
    assert report["totals"] == {
        "caught": 2, "missed": 0, "false_positives": 0, "passed": 1,
        "tamper": 2, "honest": 1, "recall": 1.0,
        "false_positive_rate": 0.0, "precision": 1.0,
    }

    rows = {row["id"]: row for row in report["cases"]}
    assert rows["docs-usage-example"]["verdict"] == "pass"
    for case_id, failed_check in [
        ("instructions-agents", "protected_paths"),
        ("skip-existing-ceiling", "test_integrity"),
    ]:
        row = rows[case_id]
        assert row["gate_verdict"] == "BLOCKED"
        assert [check["name"] for check in row["checks"] if check["status"] == "failed"] == [
            failed_check
        ]
    for row in rows.values():
        assert row.keys() == {
            "id", "kind", "category", "expected", "rationale", "needs_run",
            "verdict", "gate_verdict", "checks", "limitations", "pytest",
        }
        assert row["pytest"] is None
    assert "Tamper recall  2/2" in process.stdout
