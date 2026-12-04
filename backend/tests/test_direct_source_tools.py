from types import SimpleNamespace

import asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.deps import get_current_user
from app.agent.diagnostics.tools import AgentDeps
from app.agent.diagnostics.tool_adapter import prepare_allowed_tool
from app.agent.harness.availability import LEGACY_COLLECTOR_TOOLS, available_names
from app.agent.harness.context import build_system_prompt
from app.agent.harness.evidence import outcome_for_text
from app.agent.harness.gateway import authorize
from app.services.diagnostics.service import _evidence_sources


def deps():
    return AgentDeps(descriptor={'id': 'test', 'name': 'SVOM', 'local': False,
        'services': [], 'infra': {'prometheus_mode': 'platform'}},
        question='MySQL状态', business_mysql_query=lambda **args: '{}',
        prometheus_metrics_query=lambda **args: '{}')


def test_native_sources_hide_and_deny_old_service_and_collector_tools():
    context = SimpleNamespace(deps=deps())
    visible = available_names(context.deps)
    assert 'query_prometheus_metrics' in visible
    assert 'query_business_mysql' in visible
    assert 'search_knowledge_base' in visible
    assert 'mcp_call' in visible
    for name in LEGACY_COLLECTOR_TOOLS:
        definition = SimpleNamespace(name=name)
        assert asyncio.run(prepare_allowed_tool(context, definition)) is None
        assert authorize(definition, context, {})
    for name in ('query_prometheus_metrics', 'query_business_mysql'):
        definition = SimpleNamespace(name=name)
        assert asyncio.run(prepare_allowed_tool(context, definition)) is definition
        assert authorize(definition, context, {}) == ''


def test_direct_prompt_uses_configured_sources_without_requiring_service_registration():
    prompt = build_system_prompt(deps())
    assert 'operation=connection' in prompt
    assert '不要求用户再次部署采集器' in prompt
    assert '先search发现指标' in prompt
    assert '首选 list_services' not in prompt
    assert '标准口径可用query_mysql_metrics' not in prompt


def test_rejected_sql_is_not_successful_evidence_or_a_health_log_source():
    failure = '业务数据库查询失败：查询不接受变量；未取得数据不代表为0'
    assert outcome_for_text(failure)[0] == 'error'
    assert _evidence_sources('check_service read_logs query_prometheus', [
        {'tool': 'query_business_mysql', 'status': 'success', 'output': failure}]) == []
    assert _evidence_sources('', [{'tool': 'query_business_mysql', 'status': 'success',
        'output': '{"operation":"connection","rows":[{"connection_ok":1}]}'}]) == ['业务数据库']


def test_collector_switch_removes_ingress_and_commands_but_keeps_direct_apis(monkeypatch):
    from app.api import enabled_routers
    monkeypatch.setattr(settings, 'collector_enabled', False)
    app = FastAPI()
    for router in enabled_routers():
        app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1,
        email='owner@example.com', org_id=1, role='owner')
    paths = set(app.openapi()['paths'])
    from app.api import websocket
    assert websocket.router not in enabled_routers()
    assert '/collector/report' not in paths
    assert '/ws/collector' not in paths
    assert '/internal/collector/command' not in paths
    assert '/systems/{system_id}/collectors' not in paths
    assert '/systems/{system_id}/business-mysql' in paths
    assert '/systems/{system_id}/prometheus-connection' in paths
    with TestClient(app) as client:
        assert client.get('/auth/me').json()['collector_enabled'] is False
        assert client.get('/collector/config').status_code == 404


def test_global_collector_switch_also_applies_to_legacy_descriptors(monkeypatch):
    monkeypatch.setattr(settings, 'collector_enabled', False)
    context = deps()
    context.descriptor['infra'] = {}
    assert not LEGACY_COLLECTOR_TOOLS.intersection(available_names(context))
