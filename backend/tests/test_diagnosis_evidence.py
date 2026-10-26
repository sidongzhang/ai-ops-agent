import unittest

from app.services.diagnostics.evidence import (
    build_evidence_from_data_analysis,
    build_evidence_from_tool_calls,
    build_evidence_steps,
    build_knowledge_refs,
)


class DiagnosisEvidenceTests(unittest.TestCase):
    def test_build_evidence_from_tool_calls(self) -> None:
        items = build_evidence_from_tool_calls([
            {
                "tool": "query_prometheus",
                "status": "success",
                "input": {"query": "up"},
                "output": "metric ok",
                "duration_ms": 120,
            }
        ])
        self.assertEqual(items[0]["label"], "Prometheus 指标")
        self.assertEqual(items[0]["detail"], "metric ok")
        steps = build_evidence_steps([
            {"tool": "query_prometheus", "status": "success", "output": "metric ok"},
        ])
        self.assertIn("Prometheus 指标", steps[0])

    def test_build_knowledge_refs(self) -> None:
        # build_knowledge_refs 现在是纯适配器：只整理"已经交给模型"的材料，不再检索
        refs = build_knowledge_refs(
            1,
            [{"tool": "search_knowledge_base", "status": "success",
              "knowledge_refs": [{"name": "runbook.md", "snippet": "Redis 内存高", "score": 0.9}]}],
        )
        self.assertEqual(refs[0]["name"], "runbook.md")
        self.assertEqual(refs[0]["content"], "Redis 内存高")

    def test_build_knowledge_refs_only_uses_material_delivered_to_model(self) -> None:
        # 没有工具返回、也没有 prepared_hits 时，不得凭问题重新检索出内容
        self.assertEqual(build_knowledge_refs(2, [], question="蓝鲸 COLLECTOR-OFFLINE-77"), [])
        refs = build_knowledge_refs(
            2, [], question="蓝鲸 COLLECTOR-OFFLINE-77",
            prepared_hits=[{"name": "actual.md", "snippet": "实际交给模型的片段", "score": 1}],
        )
        self.assertEqual(refs[0]["name"], "actual.md")
        self.assertEqual(refs[0]["content"], "实际交给模型的片段")

    def test_build_evidence_from_data_analysis(self) -> None:
        items, steps = build_evidence_from_data_analysis({
            "data_source": "orders",
            "table": "orders",
            "today_only": True,
            "total": 12,
            "count_sql": "SELECT COUNT(*) AS total FROM orders",
        })
        self.assertGreaterEqual(len(items), 2)
        self.assertGreaterEqual(len(steps), 2)


if __name__ == "__main__":
    unittest.main()
