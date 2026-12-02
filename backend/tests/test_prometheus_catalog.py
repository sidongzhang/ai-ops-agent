"""Isolated generic metric protocol tests. No production HTTP or model requests."""
import asyncio
import json
import time

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, Session, create_engine

from app import models  # noqa: F401
from app.core.security import decrypt_sensitive_fields
from app.models.collectors import Collector
from app.models.systems import MonitoredSystem, Service
from app.services import prometheus_catalog as platform
from app.services.collectors.exec import prepare_metric_command
from app.services.descriptors.builder import system_to_descriptor
from app.services.diagnostics import tool_providers
from app.agent.diagnostics.tools import AgentDeps
from app.agent.harness.evidence import evidence_available, outcome_for_text
from app.agent.harness.gateway import RunScope
from app.agent.harness.bridge import ToolBinding, invoke_bound
from prometheus_catalog import execute, prepare, endpoint_identity, _CACHE

TARGET = {'job': 'algp-local-resources', 'instance': 'host.docker.internal:9189'}
METRIC = 'algp_mysql_connections'


def descriptor():
    desc = {'id': 'org1-H1', 'local': False, 'infra': {}, 'services': [
        {'name': 'Prometheus', 'connector': 'http', 'health_url': 'http://127.0.0.1:9090/-/ready'}]}
    desc['infra']['prometheus_scope'] = {'endpoint_identity': endpoint_identity(desc), 'collector_id': 17,
        'targets': [TARGET], 'confirmed_at': 'fixture'}
    return desc


@pytest.fixture(autouse=True)
def clean_cache():
    _CACHE.clear()


@pytest.fixture
def db():
    engine = create_engine('sqlite://', poolclass=StaticPool, connect_args={'check_same_thread': False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(MonitoredSystem(id=1, org_id=1, name='H1', key='h1-catalog', local=False))
        session.add(Service(id=1, system_id=1, name='Prometheus', connector='http', config={'health_url': 'http://127.0.0.1:9090/-/ready'}))
        session.add(Collector(id=17, system_id=1, org_id=1, name='H1', token_hash='fixture-only'))
        session.commit()
        yield session
    engine.dispose()


class Response:
    def __init__(self, data, status=200, raw=None, warnings=None):
        self.status_code = status
        self.body = raw if raw is not None else json.dumps({'status': 'success', 'data': data, 'warnings': warnings or []}).encode()
    def __enter__(self):
        return self
    def __exit__(self, *_):
        return False
    def iter_content(self, size):
        for start in range(0, len(self.body), size):
            yield self.body[start:start + size]


def network(monkeypatch, *, names=None, rows=None, kind='gauge', unit='', metadata_status=200, warnings=None):
    calls = []
    def get(url, **kwargs):
        calls.append((url, kwargs))
        assert url.startswith('http://127.0.0.1:9090/api/v1/')
        assert kwargs['allow_redirects'] is False and kwargs['stream'] is True
        if url.endswith('/targets'):
            return Response({'activeTargets': [{'labels': {**TARGET, 'secret': 'hidden'}, 'health': 'up'}]})
        if url.endswith('/values'):
            return Response(names if names is not None else [METRIC, 'algp_host_disk_bytes'])
        if url.endswith('/metadata'):
            return Response([{'target': TARGET, 'type': kind, 'help': 'Synthetic fixture only', 'unit': unit}], metadata_status)
        result = rows if rows is not None else [{'metric': {**TARGET, '__name__': METRIC}, 'value': [time.time(), '0']}]
        return Response({'resultType': 'matrix' if url.endswith('/query_range') else 'vector', 'result': result}, warnings=warnings)
    monkeypatch.setattr('prometheus_catalog.requests.get', get)
    return calls


def test_custom_metric_directory_exact_scope_and_paging(monkeypatch):
    calls = network(monkeypatch, names=[f'algp_metric_{i:03}' for i in range(63)])
    result = execute(descriptor(), {'action': 'search', 'search': 'algp'})
    assert len(result['metrics']) == 50 and result['next_offset'] == 50 and result['total_matches'] == 63
    assert execute(descriptor(), {'action': 'search', 'offset': 50})['metrics'] == [f'algp_metric_{i:03}' for i in range(50, 63)]
    assert len(calls) == 1  # bounded cache, no metadata/sample burst
    params = dict(calls[0][1]['params'])
    assert 'job="algp-local-resources"' in params['match[]'] and 'host.docker.internal:9189' in params['match[]']
    assert 'start' in params and 'end' in params


def test_only_target_discovery_before_confirmation(monkeypatch):
    calls = network(monkeypatch)
    desc = descriptor(); desc['infra'] = {}
    result = execute(desc, {'action': 'targets'})
    assert result['targets'][0]['labels'] == TARGET and 'hidden' not in str(result)
    with pytest.raises(ValueError, match='确认'):
        execute(desc, {'action': 'search'})
    assert len(calls) == 1


@pytest.mark.parametrize('args', [
    {'metric': 'up{job=~".*"}'}, {'metric': METRIC, 'query': 'up'},
    {'metric': METRIC, 'target': {'job': 'other', 'instance': TARGET['instance']}},
    {'metric': METRIC, 'labels': {'instance': 'other'}}, {'metric': METRIC, 'labels': {'__name__': 'up'}},
    {'metric': METRIC, 'labels': {'password': 'secret'}}, {'metric': METRIC, 'url': 'http://other'},
    {'metric': METRIC, 'operation': 'sum'}, {'metric': METRIC, 'operation': 'rate', 'window_seconds': 1},
    {'metric': METRIC, 'operation': 'range', 'start': 0, 'end': 90000, 'step_seconds': 300},
    {'metric': METRIC, 'operation': 'range', 'start': 0, 'end': 7200, 'step_seconds': 15},
])
def test_unsafe_or_expensive_queries_fail_before_network(monkeypatch, args):
    monkeypatch.setattr('prometheus_catalog.requests.get', lambda *_a, **_k: pytest.fail('must reject before network'))
    with pytest.raises(ValueError):
        execute(descriptor(), {'action': 'read', **args})


def test_real_zero_unknown_unit_and_scoped_metadata(monkeypatch):
    calls = network(monkeypatch)
    result = execute(descriptor(), {'action': 'read', 'metric': METRIC})
    assert result['rows'][0]['samples'][0]['value'] == 0
    assert result['result_unit'] is None and result['metadata']['type'] == 'gauge'
    assert result['rows'][0]['samples'][0]['status'] == 'current'
    assert 'match_target' in calls[1][1]['params']
    assert calls[2][1]['params']['query'] == METRIC + '{instance="host.docker.internal:9189",job="algp-local-resources"}'
    assert calls[2][1]['params']['lookback_delta'] == '5m'
    assert result['timestamp_basis'] == 'prometheus_evaluation_time_not_original_scrape_time'


@pytest.mark.parametrize('value', ['NaN', '+Inf', '-Inf', 'invalid'])
def test_non_finite_samples_are_not_zero(monkeypatch, value):
    network(monkeypatch, rows=[{'metric': TARGET, 'value': [time.time(), value]}])
    with pytest.raises(ValueError, match='不能当作0'):
        execute(descriptor(), {'action': 'read', 'metric': METRIC})


@pytest.mark.parametrize('age,status', [(400, 'stale'), (-120, 'clock_skew')])
def test_stale_or_future_sample_not_current(monkeypatch, age, status):
    network(monkeypatch, rows=[{'metric': TARGET, 'value': [time.time() - age, '42']}])
    result = execute(descriptor(), {'action': 'read', 'metric': METRIC})
    assert result['rows'][0]['samples'][0]['status'] == status
    assert not evidence_available([{'tool': 'query_prometheus_metrics', 'status': 'success', 'output': json.dumps(result)}])


def test_metadata_absence_preserves_instant_but_forbids_rate(monkeypatch):
    network(monkeypatch, metadata_status=404)
    result = execute(descriptor(), {'action': 'read', 'metric': METRIC})
    assert result['metadata']['type'] == 'unknown' and result['result_unit'] is None
    with pytest.raises(ValueError, match='counter'):
        execute(descriptor(), {'action': 'read', 'metric': METRIC, 'operation': 'rate'})


def test_counter_rate_constructed_with_scope_and_units(monkeypatch):
    calls = network(monkeypatch, kind='counter', unit='queries')
    result = execute(descriptor(), {'action': 'read', 'metric': METRIC, 'operation': 'rate', 'window_seconds': 300})
    assert calls[-1][1]['params']['query'].startswith('rate(') and '[300s]' in calls[-1][1]['params']['query']
    assert result['result_unit'] == 'queries/s'


def test_range_names_use_requested_window_and_points(monkeypatch):
    end = time.time() - 3600; start = end - 600
    calls = network(monkeypatch, rows=[{'metric': TARGET, 'values': [[start, '0'], [end, '1']]}])
    result = execute(descriptor(), {'action': 'read', 'metric': METRIC, 'operation': 'range', 'start': start, 'end': end})
    assert dict(calls[0][1]['params'])['start'] == start
    assert len(result['rows'][0]['samples']) == 2 and result['rows'][0]['samples'][0]['status'] == 'historical'


def test_cross_target_response_refused(monkeypatch):
    network(monkeypatch, rows=[{'metric': {**TARGET, 'instance': 'other'}, 'value': [time.time(), '9']}])
    with pytest.raises(ValueError, match='拒绝交叉'):
        execute(descriptor(), {'action': 'read', 'metric': METRIC})


@pytest.mark.parametrize('response', [Response(None, status=302), Response(None, raw=b'x' * (2 * 1024 * 1024 + 1)), Response(None, raw=b'[]')])
def test_bad_or_oversize_http_is_not_a_catalog(monkeypatch, response):
    monkeypatch.setattr('prometheus_catalog.requests.get', lambda *_a, **_k: response)
    with pytest.raises(ValueError):
        execute(descriptor(), {'action': 'search'})


def test_truncation_and_context_size_explicit(monkeypatch):
    network(monkeypatch, rows=[{'metric': {**TARGET, 'volume': str(i)}, 'value': [time.time(), '1']} for i in range(51)])
    result = execute(descriptor(), {'action': 'read', 'metric': METRIC})
    assert result['has_more'] and len(result['rows']) == 50
    bounded = json.loads(platform.bounded(result))
    assert len(json.dumps(bounded, ensure_ascii=False)) <= 10000 and bounded['has_more']
    giant = {'status': 'samples_available', 'rows': [{'samples': ['x' * 12000]}]}
    assert json.loads(platform.bounded(giant))['status'] == 'response_too_large'


def install(db, monkeypatch):
    monkeypatch.setattr(tool_providers, '_remote_command', lambda *_: lambda *_: {'ok': True, 'collector_id': 17,
        'result': {'version': 2, 'status': 'targets_discovered', 'targets': [{'labels': TARGET, 'health': 'up'}]}})
    platform.discover(db, 1, 1, 'owner')
    return platform.confirm_scope(db, 1, 1, [TARGET], 'owner')


def test_saved_scope_identity_and_changes(db, monkeypatch):
    scope = install(db, monkeypatch)
    assert scope['collector_id'] == 17
    desc = system_to_descriptor(db.get(MonitoredSystem, 1), [db.get(Service, 1)])
    assert prepare(desc, {'action': 'read', 'metric': METRIC})['target'] == TARGET
    with pytest.raises(LookupError):
        platform.status(db, 1, 99)
    with pytest.raises(ValueError):
        platform.confirm_scope(db, 1, 1, [{'job': 'unknown', 'instance': 'other'}], 'owner')
    svc = db.get(Service, 1); svc.config = {'health_url': 'http://other:9090/-/ready'}; db.add(svc); db.commit()
    with pytest.raises(ValueError, match='确认'):
        prepare_metric_command(db, db.get(MonitoredSystem, 1), 'prometheus_catalog', {'action': 'search'})


def test_service_binding_requires_current_sample_and_stays_in_scope(db, monkeypatch):
    install(db, monkeypatch)
    result = {'status': 'samples_available', 'rows': [{'samples': [{'status': 'stale'}]}]}

    def read_sample(_db, _system_id, _org_id, **args):
        assert args == {'metric': 'algp_resource_running', 'target': TARGET, 'labels': {'target_id': 'service-1'}}
        return result

    monkeypatch.setattr(platform, 'query', read_sample)
    with pytest.raises(ValueError, match='未能确认'):
        platform.bind_service(db, 1, 1, 'mysql', TARGET, 'service-1', 'owner')
    result['rows'][0]['samples'][0]['status'] = 'current'
    saved = platform.bind_service(db, 1, 1, 'mysql', TARGET, 'service-1', 'owner')
    assert platform.service_bindings(db, 1, 1) == {'mysql': saved}
    with pytest.raises(ValueError, match='另一项服务'):
        platform.bind_service(db, 1, 1, 'mq', TARGET, 'service-1', 'owner')
    with pytest.raises(LookupError):
        platform.service_bindings(db, 1, 99)
    svc = db.get(Service, 1)
    svc.config = {'health_url': 'http://other:9090/-/ready'}
    db.add(svc)
    db.commit()
    assert platform.service_bindings(db, 1, 1) == {}


def test_scope_pins_original_collector_even_when_other_is_online(db, monkeypatch):
    install(db, monkeypatch)
    monkeypatch.undo()
    db.add(Collector(id=18, system_id=1, org_id=1, name='other', token_hash='other')); db.commit()
    monkeypatch.setattr(tool_providers, 'select_online_collector', lambda *_: db.get(Collector, 18))
    monkeypatch.setattr(tool_providers.manager, 'is_connected', lambda *_: True)
    calls = []
    def send(ident, *_):
        calls.append(ident)
        return {'ok': False, 'result': 'original collector offline'}
    monkeypatch.setattr(tool_providers.manager, 'send_command_sync', send)
    response = tool_providers._remote_command(db, db.get(MonitoredSystem, 1))('prometheus_catalog', {'action': 'search'})
    assert response['collector_id'] == 17 and calls == [17] and not response['ok']


def test_old_collector_reports_upgrade_no_fallback(db, monkeypatch):
    monkeypatch.setattr(tool_providers, '_remote_command', lambda *_: lambda *_: {'ok': False, 'result': '未知命令: prometheus_catalog'})
    assert platform.discover(db, 1, 1, 'owner')['status'] == 'collector_upgrade_required'
    assert not decrypt_sensitive_fields(db.get(MonitoredSystem, 1).infra or {}).get('prometheus_scope')


def test_directory_does_not_establish_numeric_evidence():
    assert not evidence_available([{'tool': 'query_prometheus_metrics', 'status': 'success', 'output': '{"status":"catalog_available","metrics":["x"]}'}])
    assert outcome_for_text('指标查询不可用：no data')[0] == 'error'


def test_wrapped_current_measurement_is_available_but_truncated_is_unknown():
    from app.agent.harness.context_data import external_text
    result = json.dumps({'status': 'samples_available', 'rows': [{'samples': [{'status': 'current', 'value': 0}]}]})
    wrapped = external_text(result) + '\n（本次查询缓存）'
    assert evidence_available([{'tool': 'query_prometheus_metrics', 'status': 'success', 'output': wrapped}])
    assert not evidence_available([{'tool': 'query_prometheus_metrics', 'status': 'success', 'output': wrapped[:80]}])


def test_api_roles_org_isolation_and_cannot_inject_scope(db, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.prometheus_access import router
    from app.core.database import get_session
    from app.core.deps import get_current_user
    from app.models.auth import User
    from app.schemas.systems import SystemCreate
    from pydantic import ValidationError
    current = User(id=1, org_id=1, role='viewer', email='fixture@example.com', hashed_password='unused')
    app = FastAPI(); app.include_router(router)
    app.dependency_overrides[get_session] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: current
    monkeypatch.setattr(tool_providers, '_remote_command', lambda *_: lambda *_: {'ok': True, 'collector_id': 17,
        'result': {'version': 2, 'status': 'targets_discovered', 'targets': [{'labels': TARGET, 'health': 'up'}]}})
    prefix = '/systems/1/prometheus-access/catalog'
    with TestClient(app) as client:
        assert client.post(prefix + '/discover').status_code == 403
        assert client.put(prefix + '/scope', json={'targets': [TARGET]}).status_code == 403
        current.role = 'operator'
        assert client.post(prefix + '/discover').status_code == 200
        assert client.put(prefix + '/scope', json={'targets': [TARGET]}).status_code == 403
        current.role = 'owner'
        assert client.put(prefix + '/scope', json={'targets': [TARGET]}).status_code == 200
        current.role = 'viewer'
        assert client.get(prefix + '/status').status_code == 200
        assert client.post(prefix + '/query', json={'metric': METRIC, 'query': 'up'}).status_code == 422
        current.org_id = 99
        assert client.get(prefix + '/status').status_code == 404
        assert client.post(prefix + '/query', json={'metric': METRIC}).status_code == 404
    with pytest.raises(ValidationError):
        SystemCreate(key='fake', name='fake', infra={'prometheus_scope': {'targets': [TARGET]}})


def test_scope_change_does_not_reuse_cached_catalog(monkeypatch):
    calls = network(monkeypatch)
    first = descriptor(); second = descriptor(); second['id'] = 'org2-H2'
    execute(first, {'action': 'search'})
    execute(second, {'action': 'search'})
    assert len(calls) == 2
    first['infra']['prometheus_scope']['confirmed_at'] = 'changed'
    execute(first, {'action': 'search'})
    assert len(calls) == 3


def test_pi_scope_replay_and_sql_boundary():
    calls = []
    scope = RunScope(org_id=1, system_id=1, run_id='catalog-fixture')
    deps = AgentDeps(descriptor=descriptor(), scope=scope, prometheus_metrics_query=lambda **k: calls.append(k) or json.dumps({'status': 'catalog_available', 'metrics': [METRIC]}))
    binding = ToolBinding(scope, deps)
    async def run():
        first = await invoke_bound(binding, 'search-1', 'query_prometheus_metrics', {'action': 'search', 'search': 'mysql'})
        again = await invoke_bound(binding, 'search-1', 'query_prometheus_metrics', {'action': 'search', 'search': 'mysql'})
        assert first == again and first[0] == 200 and len(calls) == 1
        assert (await invoke_bound(binding, 'bad', 'run_readonly_query', {}))[0] == 403
        mismatched = ToolBinding(RunScope(org_id=99), deps)
        assert (await invoke_bound(mismatched, 'wrong', 'query_prometheus_metrics', {'action': 'search'}))[1]['status'] == 'denied'
    asyncio.run(run())


def test_pydantic_function_model_search_then_read():
    from pydantic_ai import Agent
    from pydantic_ai.models.function import FunctionModel
    from pydantic_ai.messages import ModelResponse, ToolCallPart, TextPart
    from app.agent.diagnostics.tool_adapter import register_tools
    calls = []
    def provider(**args):
        calls.append(args['action'])
        return json.dumps({'status': 'catalog_available', 'metrics': [METRIC]} if args['action'] == 'search' else {
            'status': 'samples_available', 'rows': [{'samples': [{'status': 'current', 'value': 2}]}]})
    def model(messages, info):
        if not calls:
            return ModelResponse(parts=[ToolCallPart('query_prometheus_metrics', {'action': 'search', 'search': 'mysql'}, tool_call_id='find')])
        if calls == ['search']:
            return ModelResponse(parts=[ToolCallPart('query_prometheus_metrics', {'action': 'read', 'metric': METRIC}, tool_call_id='read')])
        return ModelResponse(parts=[TextPart('已按指定系统读取连接样本。')])
    deps = AgentDeps(descriptor=descriptor(), prometheus_metrics_query=provider, allowed_tools={'query_prometheus_metrics'})
    agent = register_tools(Agent(deps_type=AgentDeps))
    result = agent.run_sync('查看连接数', model=FunctionModel(model), deps=deps)
    assert calls == ['search', 'read'] and '连接' in result.output
    assert evidence_available(deps.gateway_records)
