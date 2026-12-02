"""Resource orchestration contracts; isolated DB/Redis/Collector, no LLM/network."""
import asyncio
import json
import threading
import time
from types import SimpleNamespace

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, Session, create_engine

from app import models  # noqa: F401
from app.core.security import decrypt_sensitive_fields
from app.models.collectors import Collector
from app.models.systems import MonitoredSystem, Service
from app.services import resource_overview as resources
from app.services.resource_rules import identify, resource_key
from app.services.descriptors.builder import system_to_descriptor
from app.agent.diagnostics.tools import AgentDeps
from app.agent.harness.gateway import RunScope, ToolGateway
from app.agent.harness.bridge import ToolBinding, invoke_bound
from app.agent.harness.evidence import evidence_available
from connectors.prometheus import endpoint_identity

TARGET = {'job': 'algp-local-resources', 'instance': 'h1:9189'}


class RedisFake:
    def __init__(self):
        self.data = {}; self.lock = threading.Lock()
    def get(self, key):
        with self.lock:
            found = self.data.get(key)
            return found[0] if found and found[1] > time.monotonic() else None
    def set(self, key, value, nx=False, ex=15):
        with self.lock:
            old = self.data.get(key)
            if nx and old and old[1] > time.monotonic(): return False
            self.data[key] = (value, time.monotonic() + ex); return True
    def eval(self, _script, _num, key, token):
        with self.lock:
            if self.data.get(key, [None])[0] == token: self.data.pop(key, None); return 1
            return 0


@pytest.fixture
def db(monkeypatch):
    engine = create_engine('sqlite://', poolclass=StaticPool, connect_args={'check_same_thread': False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        system = MonitoredSystem(id=1, org_id=1, name='H1', key='resource-test', local=False)
        prom = Service(id=1, system_id=1, name='Prometheus', connector='http', config={'health_url': 'http://h1:9090/-/ready'})
        session.add(system); session.add(prom)
        session.add(Service(id=2, system_id=1, name='MySQL', connector='tcp', config={'host': 'h1', 'port': 3306}))
        session.add(Collector(id=17, system_id=1, org_id=1, name='H1', token_hash='fixture-only'))
        session.commit()
        desc = system_to_descriptor(system, [prom])
        system.infra = {'prometheus_scope': {'targets': [TARGET], 'collector_id': 17,
            'endpoint_identity': endpoint_identity(desc), 'confirmed_at': 'fixture'}}
        session.add(system); session.commit()
        monkeypatch.setattr(resources, 'load_context', lambda sid, org: resources.context(session, sid, org))
        yield session
    engine.dispose()


@pytest.fixture
def rig(db, monkeypatch):
    client = RedisFake(); calls = []
    monkeypatch.setattr(resources, 'redis_client', lambda: client)
    def query(ctx, args):
        calls.append(args)
        ids = [args['labels']['target_id']] if args.get('labels', {}).get('target_id') else ['local-resource-host', 'local-resource-mysql']
        samples = [{'timestamp': args.get('start', time.time()), 'value': 0, 'status': 'historical' if args['operation'] == 'range' else 'current'}]
        return {'status': 'samples_available', 'rows': [{'labels': {**TARGET, 'target_id': rid}, 'samples': samples} for rid in ids],
            'metadata': {'type': 'unknown', 'unit': None, 'source': 'unavailable_or_ambiguous', 'help': ''}, 'result_unit': None}
    monkeypatch.setattr(resources, 'remote_query', query)
    return client, calls, resources.context(db, 1, 1)


def test_existing_scope_exact_object_and_no_unit_guess(rig):
    _, calls, ctx = rig
    result = list(resources.stream(ctx, service='MySQL', metric='cpu'))[-1]
    assert result['status'] == 'complete'
    assert len(calls) == 2 and all(c['labels'] == {'target_id': 'local-resource-mysql'} for c in calls)
    row = result['resources'][0]
    assert row['name'] == 'MySQL' and row['service_id'] == 2
    assert row['observations'][0]['samples'][0]['value'] == 0
    assert row['observations'][0]['unit'] is None and row['observations'][0]['semantics'] == 'unconfirmed'
    assert 'percent' in row['observations'][0]['metric']  # name alone still cannot establish percent units
    assert evidence_available([{'tool': 'query_resource_overview', 'status': 'success', 'output': json.dumps(result)}])


def test_ambiguous_or_substring_does_not_guess(db, rig):
    _, calls, ctx = rig
    assert list(resources.stream(ctx, service='SQL', metric='cpu'))[-1]['status'] == 'mapping_required'
    db.add(Service(id=3, system_id=1, name='mysql', connector='tcp', config={'host': 'other', 'port': 3306})); db.commit()
    ctx = resources.context(db, 1, 1)
    assert identify(ctx, TARGET, 'local-resource-mysql')['mapping_status'] == 'ambiguous'
    assert list(resources.stream(ctx, service='MySQL', metric='cpu'))[-1]['status'] == 'mapping_required'
    assert not calls


def test_host_disk_is_not_mysql_datadir(rig):
    _, calls, ctx = rig
    result = list(resources.stream(ctx, service='主机', metric='disk'))[-1]
    assert calls[0]['labels']['target_id'] == 'local-resource-host'
    assert result['resources'][0]['mapping_status'] == 'host'
    assert 'MySQL数据目录' in result['note']


def test_cache_refresh_scope_and_configuration_invalidation(db, rig):
    _, calls, ctx = rig
    list(resources.stream(ctx, service='MySQL', metric='cpu'))
    cached = list(resources.stream(ctx, service='MySQL', metric='cpu'))[-1]
    assert len(calls) == 2 and all(o['cached'] for o in cached['resources'][0]['observations'])
    list(resources.stream(ctx, service='MySQL', metric='cpu', refresh=True))
    assert len(calls) == 4
    service = db.get(Service, 2); service.config = {'host': 'changed', 'port': 3306}; db.add(service); db.commit()
    newer = resources.context(db, 1, 1)
    assert newer['fingerprint'] != ctx['fingerprint']
    list(resources.stream(newer, service='MySQL', metric='cpu'))
    assert len(calls) == 6


def test_expired_values_and_failures_not_fresh_cached(rig, monkeypatch):
    client, calls, ctx = rig
    list(resources.stream(ctx, service='MySQL', metric='cpu'))
    for key, (text, until) in list(client.data.items()):
        if ':value:' in key:
            entry = json.loads(text); entry['read_unix'] -= 16; client.data[key] = (json.dumps(entry), until)
    list(resources.stream(ctx, service='MySQL', metric='cpu'))
    assert len(calls) == 4
    monkeypatch.setattr(resources, 'remote_query', lambda *_: {'status': 'collector_offline', 'detail': 'original offline'})
    broken = list(resources.stream(ctx, service='MySQL', metric='memory'))[-1]
    assert broken['status'] == 'partial' and broken['pending'] == 1
    assert broken['resources'] == []


@pytest.mark.parametrize('hours', [1, 6, 24])
def test_history_step_and_missing_points_remain_missing(rig, hours):
    _, calls, ctx = rig
    result = list(resources.stream(ctx, service='MySQL', metric='memory', hours=hours))[-1]
    assert result['status'] == 'complete'
    for args in calls:
        assert args['operation'] == 'range'
        assert type(args['start']) is int and type(args['end']) is int
        assert (args['end'] - args['start']) / args['step_seconds'] + 1 <= 300
    assert all(len(o['samples']) == 1 for r in result['resources'] for o in r['observations'])


def test_deadline_retains_lock_until_actual_work_finishes(rig, monkeypatch):
    client, _, ctx = rig; entered = threading.Event(); finish = threading.Event()
    monkeypatch.setattr(resources, 'DEADLINE', .04)
    def slow(*_):
        entered.set(); finish.wait(.8)
        return {'status': 'no_current_samples', 'rows': []}
    monkeypatch.setattr(resources, 'remote_query', slow)
    snapshots = list(resources.stream(ctx, service='MySQL', metric='cpu'))
    assert entered.is_set() and snapshots[-1]['status'] == 'partial' and not snapshots[-1]['resources']
    assert list(resources.stream(ctx, service='MySQL', metric='cpu'))[-1]['status'] == 'busy'
    assert any(':lock:' in key for key in client.data)
    finish.set()
    for _ in range(50):
        if not any(':lock:' in key for key in client.data): break
        time.sleep(.01)
    assert not any(':lock:' in key for key in client.data)
    assert snapshots[-1]['resources'] == []  # late data never mutates the returned snapshot


def test_configuration_change_during_read_discards_result(rig, monkeypatch):
    _, _, ctx = rig
    def changing(*_):
        monkeypatch.setattr(resources, 'load_context', lambda *_: {**ctx, 'fingerprint': 'new'})
        return {'status': 'samples_available', 'rows': []}
    monkeypatch.setattr(resources, 'remote_query', changing)
    result = list(resources.stream(ctx, service='MySQL', metric='cpu'))[-1]
    assert result['status'] == 'partial' and result['resources'] == [] and '迟到' in result['detail']


def test_redis_unavailable_no_fallback_queries(rig, monkeypatch):
    _, calls, ctx = rig
    monkeypatch.setattr(resources, 'redis_client', lambda: (_ for _ in ()).throw(ConnectionError('redis offline')))
    assert list(resources.stream(ctx))[-1]['status'] == 'unavailable'
    assert not calls


def test_mapping_owner_route_and_org_scope(db, rig, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.prometheus_access import router
    from app.core.database import get_session
    from app.core.deps import get_current_user
    from app.models.auth import User
    current = User(id=1, org_id=1, role='viewer', email='fixture@example.test', hashed_password='unused')
    app = FastAPI(); app.include_router(router)
    app.dependency_overrides[get_session] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: current
    monkeypatch.setattr(resources.catalog, 'query', lambda *_a, **_k: {'status': 'samples_available', 'rows': [{'labels': {'target_id': 'local-resource-mysql'}}]})
    body = {'target': TARGET, 'target_id': 'local-resource-mysql', 'service_id': 2, 'basis': 'fixture declaration'}
    with TestClient(app) as client:
        url = '/systems/1/resource-overview'
        assert client.put(url + '/mapping', json=body).status_code == 403
        current.role = 'operator'
        assert client.put(url + '/mapping', json=body).status_code == 403
        current.role = 'owner'
        assert client.put(url + '/mapping', json=body).status_code == 200
        current.org_id = 99
        assert client.post(url + '/stream', json={}).status_code == 404
        assert client.put(url + '/mapping', json=body).status_code == 404
        current.org_id = 1
        assert client.post(url + '/stream', json={'query': 'up'}).status_code == 422
        assert client.put(url + '/mapping', json={**body, 'target': {**TARGET, 'instance': 'other'}}).status_code == 422
        assert client.put(url + '/mapping', json={**body, 'target_id': 'local-resource-host'}).status_code == 422
    record = decrypt_sensitive_fields(db.get(MonitoredSystem, 1).infra)['resource_mappings'][resource_key(TARGET, 'local-resource-mysql')]
    assert record['confirmed_by'] == '1'


def test_invalid_or_injected_options_rejected(rig):
    from app.schemas.systems import SystemCreate
    from pydantic import ValidationError
    _, _, ctx = rig
    with pytest.raises(ValueError): list(resources.stream(ctx, hours=48))
    with pytest.raises(ValueError): list(resources.stream(ctx, metric='sum(up)'))
    with pytest.raises(ValidationError): SystemCreate(key='fake', name='fake', infra={'resource_mappings': {}})


def test_ops_tool_is_denied_without_server_injected_callback():
    from app.agent.diagnostics.tool_adapter import prepare_allowed_tool
    ctx = SimpleNamespace(deps=AgentDeps(descriptor={'local': False}), tool_call_id='test')
    async def run():
        assert await prepare_allowed_tool(ctx, SimpleNamespace(name='query_resource_overview')) is None
        result = await ToolGateway().invoke('query_resource_overview', {'service': 'MySQL'}, ctx)
        assert result.status == 'denied'
        binding = ToolBinding(RunScope(), ctx.deps)
        assert (await invoke_bound(binding, 'external', 'query_resource_overview', {}))[1]['status'] == 'denied'
    asyncio.run(run())


def test_pydantic_and_pi_use_resource_callback_deterministically():
    from pydantic_ai import Agent
    from pydantic_ai.models.function import FunctionModel
    from pydantic_ai.messages import ModelResponse, ToolCallPart, TextPart
    from app.agent.diagnostics.tool_adapter import register_tools
    calls = []
    payload = {'status': 'complete', 'resources': [{'observations': [{'status': 'available', 'samples': [{'value': 0}]}]}]}
    def callback(**args): calls.append(args); return json.dumps(payload)
    def model(_messages, _info):
        return ModelResponse(parts=[TextPart('原值0，单位尚未确认。')]) if calls else ModelResponse(parts=[ToolCallPart('query_resource_overview', {'service': 'MySQL', 'metric': 'cpu'}, tool_call_id='read')])
    deps = AgentDeps(descriptor={'local': False, 'services': [{'name': 'MySQL'}]}, resource_query=callback, allowed_tools={'query_resource_overview'})
    result = register_tools(Agent(deps_type=AgentDeps)).run_sync('MySQL CPU', deps=deps, model=FunctionModel(model))
    assert len(calls) == 1 and '尚未确认' in result.output
    binding = ToolBinding(RunScope(), deps)
    async def pi():
        first = await invoke_bound(binding, 'pi1', 'query_resource_overview', {'service': 'MySQL', 'metric': 'cpu'})
        assert first == await invoke_bound(binding, 'pi1', 'query_resource_overview', {'service': 'MySQL', 'metric': 'cpu'})
        assert first[1]['status'] == 'success'
    asyncio.run(pi())


def test_ops_admission_injects_capability_server_side(db, monkeypatch):
    from app.api import diagnose as api
    from app.schemas import DiagnoseRequest
    from app.agent import llm
    from app.services.diagnostics import routing, cancel_bus
    captured = []
    monkeypatch.setattr(llm, 'ensure_model_ready', lambda *_: None)
    monkeypatch.setattr(cancel_bus, 'is_shutting_down', lambda: False)
    monkeypatch.setattr(routing, 'decision', lambda *_a, **_k: {'resolved': 'diagnosis'})
    def start(*_a, **kw):
        captured.append(kw); return SimpleNamespace(id=42)
    monkeypatch.setattr(api, 'start_diagnosis', start)
    api.diagnose_system(1, DiagnoseRequest(question='MySQL CPU'), db, 1, SimpleNamespace(id=1))
    assert captured[0]['job_options']['ops_resources'] is True


@pytest.mark.parametrize('resume', [False, True])
def test_external_resource_admission_uses_authenticated_system(db, monkeypatch, resume):
    """Real bearer/system-code validation; no enqueue or model calls."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api import openapi as api
    from app.core.database import get_session
    from app.core.security import hash_system_token
    from app.models.tokens import SystemToken
    from app.models.diagnostics import DiagnosisReport
    from app.agent import llm
    from app.services.diagnostics import routing, cancel_bus, submissions, service

    token = SystemToken(id=91, org_id=1, system_id=1, name='isolated',
        token_hash=hash_system_token('resource-fixture-token'), scopes=['diagnosis:run'])
    db.add(token); db.commit()
    app = FastAPI(); app.include_router(api.router)
    app.dependency_overrides[get_session] = lambda: db
    monkeypatch.setattr(llm, 'ensure_model_ready', lambda *_: None)
    monkeypatch.setattr(cancel_bus, 'is_shutting_down', lambda: False)
    monkeypatch.setattr(routing, 'decision', lambda *_a, **_k: {'resolved': 'diagnosis'})
    monkeypatch.setattr(submissions, 'claim', lambda *_a, **_k: (99, True))
    captured = []
    report = DiagnosisReport(id=42, org_id=1, system_id=1, question='MySQL CPU', status='queued')
    def start(*args, **kwargs):
        captured.append((args, kwargs))
        return (report, None) if resume else report
    monkeypatch.setattr(service, 'start_resume', start)
    monkeypatch.setattr(api, 'start_diagnosis', start)
    headers = {'Authorization': 'Bearer resource-fixture-token', 'X-System-Code': 'resource-test'}
    url = '/openapi/v1/diagnoses/42/resume' if resume else '/openapi/v1/diagnoses'
    body = {} if resume else {'question': 'MySQL CPU', 'actor_id': 'svom-user-7',
        'chat_id': 'svom-chat', 'business_context': {'system_id': 999, 'org_id': 999, 'ops_resources': False}}
    with TestClient(app) as client:
        assert client.post(url, headers={**headers, 'X-System-Code': 'other-system'}, json=body).status_code == 403
        token.scopes = []; db.add(token); db.commit()
        assert client.post(url, headers=headers, json=body).status_code == 403
        assert not captured
        token.scopes = ['diagnosis:run']; db.add(token); db.commit()
        response = client.post(url, headers=headers, json=body)
        assert response.status_code == 202, response.text
    args, options = captured[0]
    assert (args[2:4] if resume else args[1:3]) == (1, 1)
    assert options['job_options']['ops_resources'] is True
    if not resume:
        assert options['chat_id'] == 'svom-chat'
        assert options['actor_id'] == 'openapi:91:svom-user-7'


def test_remote_legacy_prometheus_hidden_and_execution_denied():
    from app.agent.diagnostics.tool_adapter import prepare_allowed_tool
    deps = AgentDeps(descriptor={'local': False}, resource_query=lambda **_: '{}')
    ctx = SimpleNamespace(deps=deps, tool_call_id='legacy')
    async def check():
        assert await prepare_allowed_tool(ctx, SimpleNamespace(name='query_prometheus')) is None
        result = await ToolGateway().invoke('query_prometheus', {'promql': 'up'}, ctx)
        assert result.status == 'denied'
        deps.descriptor['local'] = True
        assert await prepare_allowed_tool(ctx, SimpleNamespace(name='query_prometheus')) is not None
    asyncio.run(check())


def test_model_projection_keeps_all_resource_classes(rig, monkeypatch):
    from app.services.diagnostics.tool_providers import _resource_provider
    _, _, ctx = rig
    raw = list(resources.stream(ctx))[-1]
    # The real source has seven resources; repeat isolated observations with
    # distinct identities to catch truncation that used to leave CPU alone.
    source = raw['resources'][-1]
    service_metrics = {'algp_resource_cpu_percent', 'algp_resource_memory_used_bytes',
        'algp_resource_collection_ok', 'algp_resource_running', 'algp_resource_healthy'}
    raw['resources'] = [raw['resources'][0], *[{**source, 'key': str(i), 'name': f'service-{i}',
        'observations': [o for o in source['observations'] if o['metric'] in service_metrics]} for i in range(6)]]
    raw = json.loads(json.dumps(raw))
    expected = [[o['metric'] for o in row['observations']] for row in raw['resources']]
    monkeypatch.setattr(resources, 'read', lambda *_a, **_kw: raw)
    result = json.loads(_resource_provider(1, 1)())
    assert [[o['metric'] for o in row['observations']] for row in result['resources']] == expected
    assert not result.get('has_more')
    assert evidence_available([{'tool': 'query_resource_overview', 'status': 'success', 'output': json.dumps(result)}])
    for row in result['resources']:
        defaults = row.get('observation_defaults', result.get('observation_defaults', {}))
        assert defaults['unit'] is None
        assert defaults['semantics'] == 'unconfirmed'
        assert row['target'] == TARGET
