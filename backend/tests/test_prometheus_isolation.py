"""Remote metrics must never resolve loopback addresses on the control plane."""
import asyncio
from types import SimpleNamespace

import pytest

from app.agent.diagnostics import tools
from app.services.monitoring import metrics
from collector import ws_client
from connectors.prometheus import find_prometheus_service, prometheus_service_url, endpoint_identity


def descriptor(system_id="h1", *, local=False):
    desc = {"id": system_id, "local": local, "infra": {}, "services": [
        {"name": "Prometheus", "connector": "http",
         "health_url": "http://127.0.0.1:9090/-/ready"},
    ]}
    desc['infra']['prometheus_binding'] = {'endpoint_identity': endpoint_identity(desc), 'mysql_labels': {'instance': system_id}}
    return desc


@pytest.fixture
def forbid_local(monkeypatch):
    def reject(*args, **kwargs):
        pytest.fail("remote operation accessed the control-plane network")
    monkeypatch.setattr(tools.httpx, "get", reject)
    monkeypatch.setattr(metrics.socket, "create_connection", reject)


def context(desc, remote=None):
    return SimpleNamespace(deps=tools.AgentDeps(descriptor=desc, remote_command=remote))


def test_agent_http_prometheus_uses_collector(forbid_local):
    calls = []
    def remote(command, args):
        calls.append((command, args))
        return {"ok": True, "result": [{"metric": {"instance": "H1"}, "value": [0, "7"]}]}
    answer = tools.query_prometheus(context(descriptor(), remote), "mysql_up")
    assert "H1" in answer
    assert calls == [("query_prometheus", {"service": "Prometheus", "query": 'mysql_up{instance="h1"}'})]


@pytest.mark.parametrize("failure", ["missing", "offline", "timeout"])
def test_agent_unavailable_collector_never_falls_back(forbid_local, failure):
    def remote(*args):
        if failure == "timeout":
            raise TimeoutError("collector timeout")
        return {"ok": False, "result": "collector offline"}
    answer = tools.query_prometheus(context(descriptor(), None if failure == "missing" else remote), "mysql_up")
    assert "采集器" in answer or "远程" in answer


def test_two_systems_with_identical_loopback_urls_have_separate_results(forbid_local):
    def execute(label):
        return lambda *_: {"ok": True, "result": [{"metric": {"source": label}, "value": [0, "1"]}]}
    first = context(descriptor("h1"), execute("only-H1"))
    second = context(descriptor("h2"), execute("only-H2"))
    assert "only-H1" in tools.query_prometheus(first, "mysql_up")
    assert "only-H2" in tools.query_prometheus(second, "mysql_up")
    assert "only-H2" not in tools.query_prometheus(first, "mysql_up")


@pytest.mark.parametrize("online", [False, True])
def test_dashboard_and_history_never_fall_back(forbid_local, monkeypatch, online):
    system = SimpleNamespace(id=4, local=False)
    desc = descriptor()
    desc["services"].extend([
        {"name": "MySQL", "connector": "tcp", "config": {"host": "127.0.0.1", "port": 3306}},
        {"name": "Redis", "connector": "tcp", "config": {"host": "127.0.0.1", "port": 6379}},
    ])
    monkeypatch.setattr(metrics, "require_system", lambda *_: system)
    monkeypatch.setattr(metrics, "list_enabled_services_for_system", lambda *_: [])
    monkeypatch.setattr(metrics, "system_to_descriptor", lambda *_: desc)
    monkeypatch.setattr(metrics, "select_online_collector", lambda *_: SimpleNamespace(id=18))
    monkeypatch.setattr(metrics.manager, "is_connected", lambda *_: online)
    monkeypatch.setattr(metrics.manager, "send_command_sync", lambda *_: {"ok": False, "result": "offline"})
    result = metrics.get_metrics(None, 4, 1)
    assert not result.prometheus.available
    assert not result.mysql.available
    assert not result.mysql.reachable
    assert not result.redis.available
    assert not metrics.get_metrics_history(None, 4, 1).available


def test_local_prometheus_still_queries_directly(monkeypatch):
    calls = []
    def get(url, **kwargs):
        calls.append(url)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
            "status": "success", "data": {"result": [{"metric": {}, "value": [0, "1"]}]},
        })
    monkeypatch.setattr(tools.httpx, "get", get)
    assert "1" in tools.query_prometheus(context(descriptor(local=True)), "mysql_up")
    assert calls == ["http://127.0.0.1:9090/api/v1/query"]


@pytest.mark.parametrize("command", ['query_prometheus', 'query_prometheus_range'])
def test_collector_http_readiness_configuration_supports_queries(monkeypatch, command):
    requests = []
    def get(url, **kwargs):
        requests.append((url, kwargs))
        return SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: {
            'status': 'success', 'data': {'result': [{'metric': {'source': 'H1'}}]},
        })
    monkeypatch.setattr(ws_client.requests, 'get', get)
    result = ws_client._handle_command(command, {
        'service': 'Prometheus', 'query': 'mysql_up', 'start': 0, 'end': 60,
        # Caller cannot substitute an endpoint from another system.
        'url': 'http://other-system:9090',
    }, descriptor())
    assert result['ok']
    endpoint = 'query_range' if command.endswith('range') else 'query'
    assert requests[0][0] == f'http://127.0.0.1:9090/api/v1/{endpoint}'
    assert requests[0][1]['allow_redirects'] is False


@pytest.mark.parametrize('service', ['not-registered', 'API'])
def test_collector_cannot_query_unregistered_or_unrelated_service(monkeypatch, service):
    monkeypatch.setattr(ws_client.requests, 'get', lambda *a, **k: pytest.fail('unregistered query'))
    desc = descriptor()
    desc['services'].append({'name': 'API', 'connector': 'http', 'health_url': 'http://127.0.0.1:9037/health'})
    assert not ws_client._handle_command('query_prometheus', {'service': service}, desc)['ok']


def test_collector_keeps_reverse_proxy_prefix_and_rejects_redirect(monkeypatch):
    desc = descriptor()
    desc['services'][0]['health_url'] = 'https://example.test/prom/-/ready'
    desc['infra']['prometheus_binding']['endpoint_identity'] = endpoint_identity(desc)
    assert prometheus_service_url(desc['services'][0]) == 'https://example.test/prom'
    monkeypatch.setattr(ws_client.requests, 'get', lambda *a, **k: SimpleNamespace(
        status_code=302, raise_for_status=lambda: None))
    result = ws_client._handle_command('query_prometheus', {'service': 'Prometheus', 'query': 'mysql_up'}, desc)
    assert not result['ok'] and '302' in result['result']


def test_multiple_targets_fail_instead_of_guessing(forbid_local):
    desc = descriptor()
    desc['services'].append({'name': 'Prometheus2', 'connector': 'prometheus', 'url': 'http://another:9090'})
    # An explicitly configured metrics connector takes precedence over an HTTP readiness check.
    assert find_prometheus_service(desc)['name'] == 'Prometheus2'
    desc['services'][0]['connector'] = 'prometheus'
    answer = tools.query_prometheus(context(desc, lambda *_: pytest.fail('ambiguous target')), 'mysql_up')
    assert '多个' in answer


def test_missing_remote_service_never_uses_infra_url(forbid_local):
    desc = descriptor()
    desc['services'] = []
    desc['infra'] = {'prometheus_url': 'http://127.0.0.1:9090'}
    answer = tools.query_prometheus(context(desc, lambda *_: pytest.fail('unregistered query')), 'mysql_up')
    assert '未登记' in answer


def test_local_metrics_still_use_direct_queries(monkeypatch):
    calls = []
    def get(url, **kwargs):
        calls.append(url)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
            'status': 'success', 'data': {'result': [{'value': [0, '1']}]},
        })
    monkeypatch.setattr(metrics.httpx, 'get', get)
    assert metrics.prom_query('http://local-prom:9090', 'mysql_up')
    assert calls == ['http://local-prom:9090/api/v1/query']


def test_cancellation_is_not_converted_to_query_error(forbid_local):
    def cancel(*_):
        raise tools.RuntimeBudgetExceeded('stop budget')
    with pytest.raises(tools.RuntimeBudgetExceeded):
        tools.query_prometheus(context(descriptor(), cancel), 'mysql_up')


def test_internal_bridge_selects_only_the_requested_system_collector(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api import internal_collector
    from app.core.config import settings
    app = FastAPI()
    app.include_router(internal_collector.router)
    monkeypatch.setattr(settings, 'internal_rpc_secret', 'isolated-test-secret')
    class Session:
        def __init__(self, *_):
            pass
        def get(self, model, ident):
            return SimpleNamespace(id=ident, local=True)
        def __enter__(self):
            return self
        def __exit__(self, *_):
            pass
    monkeypatch.setattr(internal_collector, 'Session', Session)
    monkeypatch.setattr(internal_collector, 'select_online_collector',
                        lambda _session, system_id: SimpleNamespace(id={4: 104, 5: 105}[system_id]))
    monkeypatch.setattr(internal_collector.manager, 'is_connected', lambda *_: True)
    calls = []
    def send(collector_id, command, args, **kwargs):
        calls.append((collector_id, command, args))
        return {'ok': True, 'result': [{'metric': {'collector': collector_id}, 'value': [0, '1']}]}
    monkeypatch.setattr(internal_collector.manager, 'send_command_sync', send)
    client = TestClient(app)
    for system_id, collector_id in [(4, 104), (5, 105)]:
        response = client.post('/internal/collector/command', headers={'X-Internal-Secret': 'isolated-test-secret'},
            json={'system_id': system_id, 'cmd': 'query_prometheus_range',
                  'args': {'service': 'Prometheus', 'query': 'mysql_up', 'start': 0, 'end': 60}})
        assert response.status_code == 200
        assert response.json()['result'][0]['metric']['collector'] == collector_id
    assert [call[0] for call in calls] == [104, 105]


def test_websocket_reply_from_another_collector_cannot_complete_request():
    from app.services.realtime.websocket import ConnectionManager
    manager = ConnectionManager()
    class WebSocket:
        async def send_json(self, data):
            wrong = {'request_id': data['request_id'], 'ok': True, 'result': 'other-system'}
            manager.resolve(wrong, collector_id=105)
            assert not manager._pending[data['request_id']].done()
            correct = dict(wrong, result='requested-system')
            manager.resolve(correct, collector_id=104)
    async def run():
        manager._conns[104] = WebSocket()
        result = await manager.send_command(104, 'query_prometheus', {'service': 'Prometheus', 'query': 'mysql_up'})
        assert result['result'] == 'requested-system'
        assert not manager._pending
    asyncio.run(run())
