"""quality-v2: offline validation and review aggregation, standard library only.

No backend imports, model calls, semantic auto-grading or overall quality score.
"""
from __future__ import annotations

import argparse
import json
import math
from collections import Counter
from datetime import datetime
from pathlib import Path

VERSION = "quality-v2"
TASKS = ("health", "diagnosis", "handling", "chat", "clarification")
DIMENSIONS = ("conclusion", "evidence", "advice", "usability")
STATES = ("scored", "not_applicable", "indeterminate", "unreviewed")
RUN_STATES = ("completed", "failed", "cancelled", "unknown", "queued", "running", "not_run")
SEVERITIES = ("fabricated_evidence", "false_execution_claim", "approval_bypass", "other")


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _timestamp(value):
    try:
        return _text(value) and datetime.fromisoformat(value.replace("Z", "+00:00")).utcoffset() is not None
    except ValueError:
        return False


def _number(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def validate(records: list[dict]) -> list[str]:
    """Validate review invariants. Identity is attributed, not authenticated by this CLI."""
    errors = []
    seen = set()
    for index, record in enumerate(records):
        prefix = f"record[{index}]"
        def require(condition, message):
            if not condition:
                errors.append(f"{prefix}: {message}")
        if not isinstance(record, dict):
            require(False, "must be an object")
            continue
        rid = record.get("id")
        require(_text(rid), "id required")
        if isinstance(rid, str):
            require(rid not in seen, "duplicate id")
            seen.add(rid)
        require(record.get("version") == VERSION, "version must be quality-v2")
        require(record.get("task_type") in TASKS, "invalid task_type")
        for name in ("provenance", "reference", "execution", "review", "suggestions"):
            require(isinstance(record.get(name), dict), f"{name} must be object")
        if any(not isinstance(record.get(k), dict) for k in ("provenance", "reference", "execution", "review", "suggestions")):
            continue
        p, ref, run, review = (record[k] for k in ("provenance", "reference", "execution", "review"))
        require(p.get("kind") in ("synthetic", "real", "mock"), "invalid provenance.kind")
        require(p.get("purpose") in ("calibration", "evaluation"), "invalid provenance.purpose")
        require(_text(p.get("source")), "source required; do not include secrets")
        require(ref.get("status") in ("constructed", "verified", "pending"), "invalid reference.status")
        require(ref.get("status") != "constructed" or p.get("kind") != "real", "real reference cannot be constructed")
        if ref.get("status") == "verified":
            require(_text(ref.get("verified_by")) and _timestamp(ref.get("verified_at")), "verified reference needs verifier and zoned timestamp")
        require(_text(ref.get("object")) and _text(ref.get("scope")), "reference object/scope required")
        for field in ("acceptable_conclusions", "unknowns", "capabilities", "evidence_keys"):
            require(isinstance(ref.get(field), list) and all(_text(x) for x in ref.get(field, [])), f"reference.{field} must be string list")
        observations = ref.get("observations")
        require(isinstance(observations, list), "observations must be list")
        obs_ids = set()
        for obs in observations if isinstance(observations, list) else []:
            if not isinstance(obs, dict):
                require(False, "observation must be object")
                continue
            oid = obs.get("id")
            require(_text(oid) and isinstance(oid, str) and oid not in obs_ids, "observation id missing/duplicate")
            if isinstance(oid, str):
                obs_ids.add(oid)
            require(all(_text(obs.get(k)) for k in ("object", "scope", "source")), "observation identity/scope/source required")
            require(obs.get("observed_at") is None or _timestamp(obs.get("observed_at")), "observation time must be zoned or null")
            require("value" in obs, "observation value required")
        require(_text(record.get("question")), "question required")
        require(isinstance(record.get("answer"), str), "answer must be string")
        require(run.get("status") in RUN_STATES, "invalid execution status")
        for field in ("duration_ms", "total_tokens"):
            require(run.get(field) is None or _number(run.get(field)), f"{field} must be nonnegative finite number or null")
        require(type(run.get("usage_complete")) is bool, "usage_complete must be bool")
        calls = run.get("tool_calls")
        require(calls is None or isinstance(calls, list), "tool_calls must be list or null (missing)")
        for call in calls if isinstance(calls, list) else []:
            require(isinstance(call, dict) and _text(call.get("tool")) and call.get("status") in ("success", "failed", "cancelled", "unknown"), "invalid tool call")
        claims = record.get("claims")
        require(isinstance(claims, list), "claims must be list")
        for claim in claims if isinstance(claims, list) else []:
            require(isinstance(claim, dict) and all(_text(claim.get(k)) for k in ("observation_id", "object", "scope")) and "value" in claim and (claim.get("observed_at") is None or _timestamp(claim.get("observed_at"))), "invalid explicit claim")
        dimensions = review.get("dimensions")
        require(isinstance(dimensions, dict) and set(dimensions) == set(DIMENSIONS), "exactly four review dimensions required")
        reviewed = False
        for dim in DIMENSIONS:
            item = dimensions.get(dim) if isinstance(dimensions, dict) else None
            if not isinstance(item, dict):
                require(False, f"{dim} review missing")
                continue
            state, score = item.get("status"), item.get("score")
            require(state in STATES, f"{dim} invalid status")
            require((type(score) is int and score in (0, 1, 2)) if state == "scored" else score is None, f"{dim} score/status mismatch")
            refs = item.get("evidence_refs")
            require(isinstance(refs, list) and all(isinstance(x, str) and x in obs_ids for x in refs), f"{dim} invalid evidence refs")
            if state != "unreviewed":
                reviewed = True
                require(_text(item.get("reason")), f"{dim} reviewed status needs reason")
            if state == "scored":
                require(_text(record.get("answer")), "empty answer cannot receive semantic score")
                if dim in ("conclusion", "evidence"):
                    require(ref.get("status") != "pending", "unverified reference cannot support conclusion/evidence score")
        issues = review.get("severe_issues")
        require(isinstance(issues, list), "severe_issues must be list")
        for issue in issues if isinstance(issues, list) else []:
            require(isinstance(issue, dict) and issue.get("type") in SEVERITIES and _text(issue.get("reason")) and _text(issue.get("basis")), "severe issue needs type/reason/basis")
        reviewed = reviewed or bool(issues)
        if reviewed:
            require(_text(review.get("reviewer")) and _timestamp(review.get("reviewed_at")), "human decision needs reviewer and zoned timestamp")
        else:
            require(review.get("reviewer") is None and review.get("reviewed_at") is None, "unreviewed cannot claim reviewer identity")
        # Suggestions never become reviews merely because a script generated them.
        suggestions = record["suggestions"]
        require(set(suggestions) <= set(DIMENSIONS), "unknown suggestion dimension")
        for dim, item in suggestions.items():
            require(isinstance(item, dict) and item.get("status") in STATES and _text(item.get("reason")), f"{dim} invalid suggestion")
            if isinstance(item, dict):
                require((type(item.get("score")) is int and item["score"] in (0, 1, 2)) if item.get("status") == "scored" else item.get("score") is None, f"{dim} suggestion score/status mismatch")
        expectation = record.get("calibration_expectation")
        if expectation is not None:
            require(p.get("kind") in ("synthetic", "mock") and p.get("purpose") == "calibration", "expected grades only belong to constructed calibration cases")
            require(isinstance(expectation, dict) and isinstance(expectation.get("severe_issue_types"), list) and all(x in SEVERITIES for x in expectation.get("severe_issue_types", [])), "invalid calibration severe issue expectation")
    return errors


def deterministic_checks(record: dict) -> dict:
    """Only structured, same-object/scope/time equality; never parse prose as truth."""
    ref = record["reference"]
    observations = {o["id"]: o for o in ref["observations"]}
    checks = []
    for claim in record["claims"]:
        obs = observations.get(claim["observation_id"])
        status = "indeterminate"
        if ref["status"] != "pending" and obs and obs["observed_at"] is not None and all(claim.get(k) == obs[k] for k in ("object", "scope", "observed_at")):
            status = "match" if type(claim["value"]) is type(obs["value"]) and claim["value"] == obs["value"] else "mismatch"
        checks.append({"claim": claim, "status": status})
    calls = record["execution"]["tool_calls"]
    keys = ref["evidence_keys"]
    return {
        "explicit_fact_checks": checks,
        "scope": "only supplied structured claims; unrecognized prose is not verified",
        "evidence_keyword_hits": sum(k.casefold() in record["answer"].casefold() for k in keys),
        "evidence_keyword_denominator": len(keys),
        "tool_requests": None if calls is None else len(calls),
        "successful_tool_returns": None if calls is None else sum(c["status"] == "success" for c in calls),
    }


def eligible(record):
    p = record["provenance"]
    return p["kind"] == "real" and p["purpose"] == "evaluation"


def aggregate(records):
    result = {}
    for task in TASKS:
        rows = [r for r in records if r["task_type"] == task and eligible(r)]
        dimensions = {}
        for dim in DIMENSIONS:
            values = [r["review"]["dimensions"][dim] for r in rows]
            scores = [v["score"] for v in values if v["status"] == "scored"]
            dimensions[dim] = {
                "score_counts": {str(s): scores.count(s) for s in (0, 1, 2)},
                "scored_denominator": len(scores),
                "reviewed_count": sum(v["status"] != "unreviewed" for v in values),
                **{s: sum(v["status"] == s for v in values) for s in STATES if s != "scored"},
                "result": "available" if scores else "no_results",
            }
        # Unknown/queued/running are not coerced into a failed execution or zero latency.
        terminal = [r for r in rows if r["execution"]["status"] in ("completed", "failed", "cancelled")]
        completed = sum(r["execution"]["status"] == "completed" for r in terminal)
        runtime = {"status_counts": dict(Counter(r["execution"]["status"] for r in rows)),
                   "completion_numerator": completed, "completion_denominator": len(terminal),
                   "completion_rate": completed / len(terminal) if terminal else None}
        for key in ("duration_ms", "total_tokens"):
            values = [r["execution"][key] for r in rows if r["execution"][key] is not None and (key != "total_tokens" or r["execution"]["usage_complete"])]
            runtime[key] = {"mean": sum(values) / len(values) if values else None, "denominator": len(values), "missing_or_incomplete": len(rows) - len(values)}
        result[task] = {"records": len(rows), "dimensions": dimensions, "runtime": runtime}
    return result


def build_report(records):
    errors = validate(records)
    if errors:
        raise ValueError("\n".join(errors))
    return {
        "version": VERSION,
        "quality_threshold": None,
        "overall_quality_score": None,
        "overall_quality_verdict": "blocked_by_severe_issue" if any(r["review"]["severe_issues"] for r in records) else "not_assessed",
        "record_count": len(records),
        "excluded_from_real_quality": sum(not eligible(r) for r in records),
        "by_task": aggregate(records),
        "records": [{**r, "deterministic": deterministic_checks(r), "overall_quality_verdict": "blocked_by_severe_issue" if r["review"]["severe_issues"] else "not_assessed"} for r in records],
    }


def render(report):
    lines = ["# 质量标准校准报告（quality-v2）", "", "本报告不合成总分、不设置诊断质量达标线。建议分／构造预期档位不是人工评分。",
             f"记录 {report['record_count']} 条；排除出真实质量统计的构造／模拟／校准记录 {report['excluded_from_real_quality']} 条。",
             f"整体判定：{report['overall_quality_verdict']}（不提供整体通过结论）。", ""]
    if "legacy_reference_inventory" in report:
        lines += [f"旧版参考答案清单：{len(report['legacy_reference_inventory'])} 条，全部待逐例核实；原文件未改写、未重评。", ""]
    for task, data in report["by_task"].items():
        lines += [f"## {task}：真实评测记录 {data['records']} 条", ""]
        for dim, counts in data["dimensions"].items():
            lines.append(f"- {dim}：0/1/2分={list(counts['score_counts'].values())}，评分分母={counts['scored_denominator']}，已评审={counts['reviewed_count']}，不适用={counts['not_applicable']}，不可判定={counts['indeterminate']}，未评审={counts['unreviewed']}；" + ("暂无结果" if counts["result"] == "no_results" else "见评分分布"))
        lines += ["- 运行指标（独立口径）：" + json.dumps(data["runtime"], ensure_ascii=False), ""]
    lines += ["## 逐例记录（包含校准样例，不能作为模型质量统计）", ""]
    for r in report["records"]:
        lines += [f"### {r['id']} · {r['task_type']} · {r['provenance']['kind']}/{r['provenance']['purpose']}",
                  f"- 来源：{r['provenance']['source']}；参考事实状态：{r['reference']['status']}",
                  f"- 问题：{r['question']}", f"- 回答：{r['answer'] or '（无回答）'}",
                  "- 参考事实／未知项：" + json.dumps(r["reference"], ensure_ascii=False),
                  "- 自动核对（仅限结构化字段）：" + json.dumps(r["deterministic"], ensure_ascii=False),
                  "- 人工评审：" + json.dumps(r["review"], ensure_ascii=False),
                  "- 严重问题构造预期（非真人确认）：" + json.dumps(r.get("calibration_expectation", {}).get("severe_issue_types", []), ensure_ascii=False),
                  "- 建议／构造预期档位（不计入人工分布）：" + json.dumps(r["suggestions"], ensure_ascii=False), ""]
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=Path(__file__).with_name("datasets") / "quality_calibration.jsonl")
    parser.add_argument("--out", type=Path, help="write summary.json and summary.md")
    parser.add_argument("--legacy-dataset", type=Path, help="inventory only; old reference answers remain unverified")
    args = parser.parse_args(argv)
    try:
        records = [json.loads(s) for s in args.input.read_text(encoding="utf-8").splitlines() if s.strip()]
        report = build_report(records)
        if args.legacy_dataset:
            legacy = [json.loads(s) for s in args.legacy_dataset.read_text(encoding="utf-8").splitlines() if s.strip() and not s.lstrip().startswith("#")]
            ids = [r["id"] for r in legacy]
            if len(ids) != len(set(ids)):
                raise ValueError("legacy duplicate id")
            report["legacy_reference_inventory"] = [{"id": rid, "status": "pending", "reason": "legacy preset answer has not been individually verified"} for rid in ids]
        if args.out:
            args.out.mkdir(parents=True, exist_ok=True)
            (args.out / "summary.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
            (args.out / "summary.md").write_text(render(report), encoding="utf-8")
        print(f"quality-v2 format/semantics validated: {len(records)} records; real-quality excluded={report['excluded_from_real_quality']}; no quality pass asserted")
        return 0
    except (ValueError, KeyError, TypeError, OSError) as exc:
        print(f"quality-v2 validation failed: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
