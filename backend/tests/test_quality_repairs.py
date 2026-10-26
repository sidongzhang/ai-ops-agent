"""Regressions from historical review; no provider or live connector calls."""
from datetime import datetime, timezone
from types import SimpleNamespace

from app.agent.harness.evidence import apply_evidence_guard


def probe():
    return {'tool': 'list_services', 'call_id': 'probe', 'status': 'success',
            'observed_at': datetime.now(timezone.utc).isoformat(),
            'scope': {'org_id': 1, 'system_id': 3},
            'output': '  Spring Boot: HTTP 200  1.26s ✅\n  Prometheus: 指标校验通过：up => [1.0, 1.0] ✅',
            'health_observation': {'version': 1, 'scope': 'registered_services', 'complete': True,
                'registered_services': ['Spring Boot', 'Prometheus'],
                'services': [{'service': 'Spring Boot', 'ok': True, 'http_status': 200},
                             {'service': 'Prometheus', 'ok': True, 'http_status': None}],
                'observed_at': datetime.now(timezone.utc).isoformat()}}


def test_health_numbers_do_not_require_unrelated_business_tool():
    text = '2 个已注册服务都正常。Spring Boot：返回 HTTP 200，耗时1.26s。Prometheus：2个target的up值全为1。'
    answer, meta = apply_evidence_guard(text, [probe()])
    assert answer == text and meta['flagged'] is False
    assert meta['evidence_scope'] == 'matched_health_quantities'
    assert meta['claim_consistency']['complete_answer_verified'] is False


def test_business_number_mixed_with_health_or_latency_still_requires_data():
    for text in ('2 个已注册服务正常；共93次切割。',
                 'Spring Boot：共93次切割，耗时1.26s。',
                 'Prometheus：2个target的up值全为1，今日99次报警。',
                 '2 个已注册服务正常。还有99个连接。'):
        _, meta = apply_evidence_guard(text, [probe()])
        assert meta['flagged'] is True
        assert meta['evidence_available'] is False


def test_unmatched_probe_values_or_stale_probe_not_exempted():
    for text in ('Spring Boot：返回 HTTP 200，耗时9.99s。', 'Prometheus：3个target的up值全为1。'):
        assert apply_evidence_guard(text, [probe()])[1]['flagged'] is True
    p = probe()
    p['health_observation']['observed_at'] = '2000-01-01T00:00:00+00:00'
    assert apply_evidence_guard('2 个已注册服务都正常。', [p])[1]['flagged'] is True


def test_scoped_memory_search_reaches_real_service_and_respects_budget(monkeypatch):
    from app.agent.diagnostics.knowledge import store
    from app.services.knowledge import memory
    document = {'name': 'reference.md', 'snippet': 'a' * 12, 'score': 1}
    monkeypatch.setattr(store, 'search_knowledge_hits', lambda *a, **kw: [document.copy()])
    seen = []
    def memories(**kwargs):
        seen.append(kwargs)
        return [{'symptom': 'symptom', 'root_cause': 'suspected cause', 'remedy': 'not yet verified',
                 'source': 'model', 'validity': 'unconfirmed', 'confidence': .5, 'score': .9}]
    monkeypatch.setattr(memory, 'search_memories', memories)
    hits = store.search_with_memories('query', '3', max_chars=30, org_id=7)
    assert seen == [{'org_id': 7, 'system_id': 3, 'query': 'query', 'max_results': 2}]
    assert sum(len(h['snippet']) for h in hits) <= 30
    assert hits[1]['memory'] is True and hits[1]['validity'] == 'unconfirmed'
    assert document['snippet'] == 'a' * 12


def test_unscoped_lookup_never_calls_memory_service(monkeypatch):
    from app.agent.diagnostics.knowledge import store
    from app.services.knowledge import memory
    monkeypatch.setattr(store, 'search_knowledge_hits', lambda *a, **kw: [])
    monkeypatch.setattr(memory, 'search_memories', lambda **kw: (_ for _ in ()).throw(AssertionError('unscoped memory query')))
    assert store.search_with_memories('q', '3') == []
    assert store.search_with_memories('q', '3', org_id=0) == []
    assert store.search_with_memories('q', 'non-numeric-fixture', org_id=1) == []


def test_first_oversized_chunk_and_zero_budget_do_not_escape_cap():
    from app.agent.diagnostics.knowledge import store
    original = {'name': 'x', 'snippet': 'a' * 100, 'score': 1}
    assert store._apply_budget([original], 0) == []
    hit = store._apply_budget([original], 4)[0]
    assert hit['snippet'] == 'aaaa' and hit['truncated'] is True
    assert len(original['snippet']) == 100


def test_empty_metrics_and_unconfigured_logs_do_not_support_numeric_claims():
    from app.agent.harness.evidence import evidence_available
    empty = [{'tool': 'query_prometheus', 'status': 'success',
              'output': '查询 `kafka_consumergroup_lag_sum` 无数据（指标可能不存在）'},
             {'tool': 'search_logs', 'status': 'success', 'output': '服务 API 未配置日志来源'}]
    assert evidence_available(empty) is False
    assert apply_evidence_guard('积压为0条。', empty)[1]['flagged'] is True
    assert evidence_available([{'tool': 'query_prometheus', 'status': 'success', 'output': 'lag{} = 0'}]) is True
    assert evidence_available([{'tool': 'query_business_dataset', 'status': 'success', 'output': '数据集 run_daily 在指定区间内没有任何记录。'}]) is True


def test_knowledge_tool_uses_scope_and_reference_boundaries(monkeypatch):
    from app.agent.diagnostics import tools
    captured = []
    def search(query, system_id, **kwargs):
        captured.append((system_id, kwargs))
        return [{'name': 'design.md', 'snippet': 'design only', 'score': 1}]
    monkeypatch.setattr(tools, 'search_with_memories', search)
    deps = tools.AgentDeps(descriptor={'id': 'untrusted-other-id'}, scope=SimpleNamespace(org_id=7, system_id=3))
    result = tools.search_knowledge_base(SimpleNamespace(deps=deps), 'q')
    assert captured == [('3', {'org_id': 7})]
    assert '必须作为本系统权威依据' not in result
    assert '设计稿不等于现网实现' in result and '不是执行授权' in result
