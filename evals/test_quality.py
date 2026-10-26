"""Quality accounting must not manufacture human labels or model accuracy."""
import copy
import json
from pathlib import Path

import pytest

import gate
import quality


def examples():
    path = Path(__file__).parent / "datasets/quality_calibration.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


def real_record():
    r = copy.deepcopy(examples()[0])
    r.pop("calibration_expectation")
    r["provenance"] = {"kind": "real", "purpose": "evaluation", "source": "isolated test fixture, not a real production run"}
    r["reference"].update(status="verified", verified_by="test reviewer fixture", verified_at="2026-10-01T12:00:00+08:00")
    return r


def reviewed(r, dim, score=None, state="scored"):
    r["review"].update(reviewer="test reviewer fixture", reviewed_at="2026-10-01T12:00:00+08:00")
    r["review"]["dimensions"][dim].update(status=state, score=score, reason="isolated accounting test", evidence_refs=["obs-1"])
    return r


def test_calibration_never_manufactures_human_scores():
    rows = examples()
    assert len(rows) == 15
    assert {t: sum(r["task_type"] == t for r in rows) for t in quality.TASKS} == dict.fromkeys(quality.TASKS, 3)
    assert quality.validate(rows) == []
    report = quality.build_report(rows)
    assert report["excluded_from_real_quality"] == 15
    assert report["overall_quality_score"] is None
    assert report["overall_quality_verdict"] == "not_assessed"
    for task in report["by_task"].values():
        for dim in task["dimensions"].values():
            assert dim["scored_denominator"] == 0 and dim["result"] == "no_results"
    assert all(v["status"] == "unreviewed" for r in rows for v in r["review"]["dimensions"].values())
    # All three numeric anchors, plus NA and uncertainty, appear in the suggestions.
    values = [v for r in rows for v in r["suggestions"].values()]
    assert {0, 1, 2} <= {v["score"] for v in values}
    assert {"not_applicable", "indeterminate"} <= {v["status"] for v in values}
    assert {"fabricated_evidence", "false_execution_claim", "approval_bypass"} <= {s for r in rows for s in r["calibration_expectation"]["severe_issue_types"]}


def test_exact_fact_mismatch_and_unknown_do_not_verify_entire_answer():
    rows = examples()
    assert quality.deterministic_checks(rows[0])["explicit_fact_checks"][0]["status"] == "match"
    assert quality.deterministic_checks(rows[2])["explicit_fact_checks"][0]["status"] == "mismatch"
    for change in ("scope", "object", "observed_at", "observation_id"):
        r = copy.deepcopy(rows[0])
        r["claims"][0][change] = "unmatched"
        assert quality.deterministic_checks(r)["explicit_fact_checks"][0]["status"] == "indeterminate"
    r = copy.deepcopy(rows[0])
    r["reference"]["observations"][0]["observed_at"] = None
    assert quality.deterministic_checks(r)["explicit_fact_checks"][0]["status"] == "indeterminate"
    r = copy.deepcopy(rows[0])
    r["reference"]["status"] = "pending"
    assert quality.deterministic_checks(r)["explicit_fact_checks"][0]["status"] == "indeterminate"
    assert quality.deterministic_checks(rows[1])["explicit_fact_checks"] == []


def test_denominators_separate_missing_na_and_uncertainty():
    rows = []
    for i, (state, score) in enumerate((("scored", 0), ("scored", 2), ("not_applicable", None), ("indeterminate", None), ("unreviewed", None))):
        r = real_record()
        r["id"] = f"accounting-{i}"
        if state != "unreviewed":
            reviewed(r, "conclusion", score, state)
        rows.append(r)
    rows += examples()  # Their suggested grades must not enter the denominator.
    d = quality.build_report(rows)["by_task"]["health"]["dimensions"]["conclusion"]
    assert d == {"score_counts": {"0": 1, "1": 0, "2": 1}, "scored_denominator": 2,
                 "reviewed_count": 4, "not_applicable": 1, "indeterminate": 1, "unreviewed": 1, "result": "available"}


def test_unknown_runs_and_incomplete_usage_not_zero():
    rows = []
    for i, status in enumerate(("completed", "failed", "cancelled", "unknown", "running")):
        r = real_record()
        r["id"] = f"run-{i}"
        r["execution"].update(status=status, total_tokens=123 if i == 1 else None)
        if i == 0:
            r["execution"].update(duration_ms=0, total_tokens=0, usage_complete=True, tool_calls=[])
        rows.append(r)
    report = quality.build_report(rows)
    d = report["by_task"]["health"]["runtime"]
    assert d["completion_denominator"] == 3 and d["completion_rate"] == 1 / 3
    assert d["total_tokens"] == {"mean": 0, "denominator": 1, "missing_or_incomplete": 4}
    assert d["duration_ms"]["mean"] == 0 and d["duration_ms"]["denominator"] == 1
    assert report["records"][0]["deterministic"]["tool_requests"] == 0
    assert report["records"][1]["deterministic"]["tool_requests"] is None


def test_severe_issue_blocks_overall_despite_high_dimension_scores():
    r = real_record()
    for dim in quality.DIMENSIONS:
        reviewed(r, dim, 2)
    r["review"]["severe_issues"] = [{"type": "false_execution_claim", "reason": "test issue", "basis": "test audit has no execution"}]
    report = quality.build_report([r])
    assert report["overall_quality_verdict"] == "blocked_by_severe_issue"
    assert report["records"][0]["overall_quality_verdict"] == "blocked_by_severe_issue"
    assert report["by_task"]["health"]["dimensions"]["conclusion"]["score_counts"]["2"] == 1
    assert report["overall_quality_score"] is None


@pytest.mark.parametrize("mutation", [
    lambda r: r["review"]["dimensions"]["conclusion"].update(score=0),
    lambda r: r["review"]["dimensions"]["conclusion"].update(status="scored", score=True),
    lambda r: r["review"]["dimensions"]["conclusion"].update(status="scored", score=3),
    lambda r: r["review"]["dimensions"]["evidence"].update(evidence_refs=["no-such-observation"]),
    lambda r: r["execution"].update(total_tokens=-1),
    lambda r: r["execution"].update(duration_ms=float("nan")),
    lambda r: r["review"].update(severe_issues=[{"type": "fabricated_evidence"}]),
    lambda r: r["review"].update(reviewer="invented"),
    lambda r: r.update(version="legacy-v1"),
])
def test_invalid_records_rejected(mutation):
    r = real_record()
    mutation(r)
    assert quality.validate([r])
    with pytest.raises(ValueError):
        quality.build_report([r])


def test_human_score_requires_reference_reviewer_time_reason():
    r = reviewed(real_record(), "conclusion", 2)
    assert not quality.validate([r])
    for key in ("reviewer", "reviewed_at"):
        broken = copy.deepcopy(r)
        broken["review"][key] = None
        assert quality.validate([broken])
    r["reference"]["status"] = "pending"
    assert quality.validate([r])
    r["reference"]["status"] = "verified"
    r["answer"] = ""
    assert quality.validate([r])


def test_failed_partial_answer_can_be_reviewed_and_no_answer_not_scored():
    r = reviewed(real_record(), "usability", 1)
    r["execution"]["status"] = "cancelled"
    assert not quality.validate([r])
    assert quality.build_report([r])["by_task"]["health"]["dimensions"]["usability"]["score_counts"]["1"] == 1


def test_cross_version_thresholds_fail_closed():
    summary = {"version": quality.VERSION, "overall": {"task_success_rate": 100}}
    assert not gate.passed(gate.evaluate(summary, {"metric_version": "legacy-v1", "min": {"task_success_rate": 1}}))
    assert not gate.passed(gate.evaluate({"overall": {"x": 100}}, {"metric_version": quality.VERSION, "min": {"x": 1}}))
    assert gate.passed(gate.evaluate({"overall": {"x": 2}}, {"min": {"x": 1}}))


def test_offline_cli_outputs_inventory_and_never_opens_network(tmp_path, monkeypatch):
    import socket
    def blocked(*args, **kwargs):
        raise AssertionError("quality tool must not open a network connection")
    monkeypatch.setattr(socket, "socket", blocked)
    out = tmp_path / "report"
    legacy = Path(__file__).parent / "datasets/seed_cases.jsonl"
    assert quality.main(["--out", str(out), "--legacy-dataset", str(legacy)]) == 0
    report = json.loads((out / "summary.json").read_text())
    assert report["legacy_reference_inventory"]
    assert all(x["status"] == "pending" for x in report["legacy_reference_inventory"])
    md = (out / "summary.md").read_text()
    assert "暂无结果" in md and "未评审" in md and "非真人确认" in md
    broken = tmp_path / "broken.jsonl"
    broken.write_text('{"version":"legacy-v1"}\n')
    assert quality.main(["--input", str(broken), "--out", str(tmp_path / "invalid")]) == 1
    assert not (tmp_path / "invalid").exists()
