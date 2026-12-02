import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, Session, create_engine, select

from app import models  # noqa: F401
from app.api import openapi, external_reports as reports_api
from app.core.database import get_session
from app.core.deps import get_current_org_id
from app.core.report_limits import ReportSizeLimit, MAX_REPORT_BYTES
from app.models.systems import MonitoredSystem
from app.models.tokens import SystemToken
from app.models.external_reports import ExternalReport
from app.models.messages import SystemMessage
from app.schemas.openapi import OpenProductionReportIn
from app.services import external_reports as reports
from app.services.openapi import submit_open_production_report


@pytest.fixture
def db():
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(MonitoredSystem(id=1, org_id=1, key='h1', name='H1', local=False))
        session.add(MonitoredSystem(id=2, org_id=2, key='h2', name='H2', local=False))
        session.add(SystemToken(id=1, org_id=1, system_id=1, name='sender', token_hash='fake', scopes=['report:submit']))
        session.commit()
        yield session
    engine.dispose()


def body(key='daily-1', **kwargs):
    return OpenProductionReportIn(request_id=key, title='原始日报', summary='由来源提供',
        data=kwargs.pop('data', {'trigger_count': 2, 'events': [{'id': 'a', 'time': '2026-10-28T12:00:00+08:00', 'ra': 123.4, 'dec': -20.1}]}),
        context=kwargs.pop('context', {'timezone': 'Asia/Shanghai', 'window_start': '2026-10-27T20:00:00',
            'window_end': '2026-10-28T20:00:00', 'generated_at': '2026-10-28T20:00:00', 'complete': True}), **kwargs)


def accept(db, source=None):
    return reports.accept(db, db.get(MonitoredSystem, 1), db.get(SystemToken, 1), source or body(), 'daily_report')


def test_immutable_receipt_does_not_invoke_model(db, monkeypatch):
    from app.services import message_processing
    monkeypatch.setattr(message_processing, 'enqueue_message_processing', lambda *_: pytest.fail('no model queue'))
    msg = submit_open_production_report(db, db.get(MonitoredSystem, 1), db.get(SystemToken, 1), body(), message_type='daily_report')
    duplicate = submit_open_production_report(db, db.get(MonitoredSystem, 1), db.get(SystemToken, 1), body(), message_type='daily_report')
    assert msg.id == duplicate.id
    assert msg.related['processing_status'] == 'not_required'
    assert len(db.exec(select(ExternalReport)).all()) == 1
    with pytest.raises(HTTPException) as conflict:
        accept(db, body(data={'trigger_count': 99}))
    assert conflict.value.status_code == 409


def test_revision_current_history_and_cross_system_rejection(db):
    first, _ = accept(db)
    second, _ = accept(db, body('daily-2', supersedes='daily-1', data={'trigger_count': 3}))
    assert second.supersedes_id == first.id
    assert [r['id'] for r in reports.query(db, 1, 1)['reports']] == [second.id]
    assert len(reports.query(db, 1, 1, include_history=True)['reports']) == 2
    with pytest.raises(LookupError):
        reports.query(db, 2, 2, report_id=first.id)
    with pytest.raises(LookupError):
        reports.query(db, 1, 2)
    with pytest.raises(HTTPException):
        reports.accept(db, db.get(MonitoredSystem, 2), None, body('foreign', supersedes='daily-1'), 'daily_report')
    with pytest.raises(HTTPException):
        accept(db, body('fork', supersedes='daily-1'))


def test_paging_unicode_and_large_row_never_silently_truncate(db):
    r, _ = accept(db, body(data={'events': [{'id': i, 'note': '中文' * 100} for i in range(110)]}))
    result = reports.query(db, 1, 1, report_id=r.id, data_path='/events', offset=50)
    rendered = reports.bounded(result)
    parsed = json.loads(rendered)
    assert len(rendered) <= 10000
    assert parsed['data'][0]['id'] == 50
    assert parsed['next_offset'] == 50 + len(parsed['data'])
    assert parsed['total_in_uploaded_array'] == 110
    giant, _ = accept(db, body('giant', data={'events': [{'id': 1, 'note': '中' * 15000}]}))
    parsed = json.loads(reports.bounded(reports.query(db, 1, 1, report_id=giant.id, data_path='/events')))
    assert parsed['content_omitted'] is True


def test_legacy_migration_keeps_raw_data_not_ai_and_is_idempotent(db):
    message = SystemMessage(org_id=1, system_id=1, source='openapi', message_type='weekly_report', title='旧周报',
        summary='旧摘要', content=json.dumps({'data': {'events': [{'ra': 42}]}}), diagnosis='AI编写的42万条', related={'request_id': 'legacy'})
    db.add(message); db.commit()
    assert reports.backfill(db) == 1
    assert reports.backfill(db) == 0
    stored = db.exec(select(ExternalReport)).first()
    assert stored.payload['data']['events'][0]['ra'] == 42
    assert stored.window_end is None
    assert stored.warnings
    assert '42万' not in json.dumps(stored.payload)
    assert db.get(SystemMessage, message.id).diagnosis == 'AI编写的42万条'


def test_unknown_complete_and_missing_window_not_zero(db):
    r, _ = accept(db, body(context={}, data={}))
    result = reports.query(db, 1, 1, report_id=r.id)
    assert result['report']['warnings']
    assert result['report']['window_end'] is None
    assert result['data'] == {}
    assert '实时' in result['coverage']


def test_deterministic_aggregate_requires_coverage_contract_and_ids(db):
    context = body().context
    context['dataset_contracts'] = {'/events': {'complete': True, 'schema': 'events', 'version': '1',
        'record_id_field': 'id', 'time_field': 'time', 'units': {'ra': 'deg'}}}
    accept(db, body(context=context))
    result = reports.aggregate(db, 1, 1, date_from='2026-10-27T20:00:00+08:00',
        date_to='2026-10-28T20:00:00+08:00', kind='daily_report', path='/events', operation='count')
    assert result['value'] == 1
    with pytest.raises(ValueError, match='覆盖'):
        reports.aggregate(db, 1, 1, date_from='2026-10-27T20:00:00+08:00',
            date_to='2026-10-29T20:00:00+08:00', kind='daily_report', path='/events', operation='count')


def client(db):
    app = FastAPI()
    app.add_middleware(ReportSizeLimit)
    app.include_router(openapi.router)
    app.include_router(reports_api.router)
    app.dependency_overrides[get_session] = lambda: db
    app.dependency_overrides[get_current_org_id] = lambda: 1
    app.dependency_overrides[openapi.require_openapi_identity] = lambda: openapi.OpenApiIdentity(db.get(MonitoredSystem, 1), db.get(SystemToken, 1))
    return TestClient(app)


def test_http_receive_and_read_report(db):
    c = client(db)
    response = c.post('/openapi/v1/production/daily', json=body().model_dump())
    assert response.status_code == 201
    report_id = response.json()['related']['external_report_id']
    raw = c.get('/systems/1/reports', params={'report_id': report_id, 'data_path': '/events'}).json()
    assert raw['data'][0]['ra'] == 123.4
    assert c.get('/systems/2/reports').status_code == 404


def test_size_limit_counts_utf8_and_chunked_bytes_before_json(db):
    c = client(db)
    assert c.post('/openapi/v1/production/daily', content=b'x' * (MAX_REPORT_BYTES + 1)).status_code == 413
    response = c.post('/openapi/v1/production/daily', content=iter([b'x' * (MAX_REPORT_BYTES // 2), b'y' * (MAX_REPORT_BYTES // 2 + 1)]))
    assert response.status_code == 413
    value = body('near-limit').model_dump()
    overhead = len(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode())
    value['body'] = 'x' * (MAX_REPORT_BYTES - overhead)
    raw = json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()
    assert len(raw) == MAX_REPORT_BYTES
    assert c.post('/openapi/v1/production/daily', content=raw, headers={'Content-Type': 'application/json'}).status_code == 201


def test_external_sql_rejected_at_tools_and_collector_without_credentials(db, monkeypatch):
    from app.agent.diagnostics import tools
    from app.services.data_analysis import _remote_query_executor
    from app.services.collectors.exec import ALLOWED_COLLECTOR_COMMANDS
    from app.services.descriptors.builder import system_to_descriptor
    from collector.ws_client import _handle_command
    system = db.get(MonitoredSystem, 1)
    system.infra = {'readonly_database': {'url': 'mysql://private-secret'}, 'data_analysis': {'url': 'mysql://other-secret'}}
    descriptor = system_to_descriptor(system, [])
    assert 'readonly_database' not in descriptor['infra'] and 'data_analysis' not in descriptor['infra']
    ctx = SimpleNamespace(deps=tools.AgentDeps(descriptor=descriptor, business_data_query=lambda *_: pytest.fail('SQL called')))
    assert '已关闭' in tools.query_business_data(ctx, '查数据库')
    assert 'run_readonly_query' not in ALLOWED_COLLECTOR_COMMANDS
    assert not _handle_command('run_readonly_query', {'sql': 'select 1'}, descriptor)['ok']
    with pytest.raises(PermissionError):
        _remote_query_executor(db, system)


def test_token_identity_scope_and_payload_system_cannot_override(db):
    from app.core.security import hash_system_token
    token = db.get(SystemToken, 1)
    token.token_hash = hash_system_token('isolated-reporter')
    db.add(token); db.commit()
    app = FastAPI(); app.include_router(openapi.router)
    app.dependency_overrides[get_session] = lambda: db
    c = TestClient(app)
    headers = {'Authorization': 'Bearer isolated-reporter', 'X-System-Code': 'h1'}
    value = body('auth').model_dump()
    value['system_id'] = 2
    value['context']['system'] = 'h2'
    response = c.post('/openapi/v1/production/daily', json=value, headers=headers)
    assert response.status_code == 201 and response.json()['system_id'] == 1
    assert c.post('/openapi/v1/production/daily', json=value,
        headers={**headers, 'X-System-Code': 'h2'}).status_code == 403
    token.scopes = []; db.add(token); db.commit()
    assert c.post('/openapi/v1/production/daily', json=value, headers=headers).status_code == 403


def test_queued_external_report_job_cannot_invoke_ai(db, monkeypatch):
    from app.services import message_processing
    message = SystemMessage(org_id=1, system_id=1, source='openapi', message_type='daily_report',
        title='旧排队报告', related={'processing_kind': 'production_report', 'need_llm_process': True})
    db.add(message); db.commit()
    monkeypatch.setattr(message_processing, '_production_report_with_ai', lambda *_: pytest.fail('AI must not run'))
    result = message_processing.enrich_message(db, message)
    assert result.related['processing_status'] == 'not_required'


def test_aggregate_rejects_unconfirmed_contract_and_conflicting_ids(db):
    accept(db)
    with pytest.raises(ValueError, match='口径'):
        reports.aggregate(db, 1, 1, date_from='2026-10-27T20:00:00+08:00',
            date_to='2026-10-28T20:00:00+08:00', kind='daily_report', path='/events', operation='count')


def test_report_datetimes_are_unambiguous(db):
    report, _ = accept(db)
    assert reports.describe(report)['window_end'] == '2026-10-28T12:00:00Z'


def test_pi_bridge_reuses_report_and_metric_evidence_without_sql(db):
    import asyncio
    from app.agent.diagnostics.tools import AgentDeps
    from app.agent.harness.bridge import ToolBinding, invoke_bound, pi_tool_directory
    from app.agent.harness.gateway import RunScope
    report, _ = accept(db)
    calls = []
    def uploaded(**kwargs):
        calls.append(kwargs)
        return reports.bounded(reports.query(db, 1, 1, report_id=report.id, data_path=kwargs.get('data_path', '')))
    scope = RunScope(1, 1, 'isolated-pi-report')
    deps = AgentDeps(descriptor={'local': False, 'services': []}, scope=scope,
        uploaded_report_query=uploaded,
        mysql_metrics_query=lambda metric: 'MySQL指标不可用：尚未确认绑定')
    binding = ToolBinding(scope, deps)
    directory = {item['name'] for item in pi_tool_directory()}
    assert {'query_uploaded_reports', 'query_mysql_metrics'} <= directory
    async def run():
        code, result = await invoke_bound(binding, 'report-call', 'query_uploaded_reports', {'report_id': report.id})
        assert code == 200 and 'trigger_count' in result['text'] and '123.4' not in result['text']
        code, detail = await invoke_bound(binding, 'detail-call', 'query_uploaded_reports', {'report_id': report.id, 'data_path': '/events'})
        assert code == 200 and '123.4' in detail['text']
        code, replay = await invoke_bound(binding, 'report-call', 'query_uploaded_reports', {'report_id': report.id})
        assert code == 200 and replay == result
        code, metric = await invoke_bound(binding, 'metric-call', 'query_mysql_metrics', {'metric': 'storage'})
        assert code == 200 and '尚未确认绑定' in metric['text']
        code, _ = await invoke_bound(binding, 'sql-call', 'query_business_data', {'question': 'select 1'})
        assert code == 403
    asyncio.run(run())
    assert len(calls) == 2  # replay never re-executes the evidence provider


def test_report_query_does_not_guess_timezone_or_reverse_window(db):
    accept(db)
    with pytest.raises(ValueError, match='时区'):
        reports.query(db, 1, 1, date_from='2026-10-28T00:00:00')
    with pytest.raises(ValueError, match='开始早于结束'):
        reports.query(db, 1, 1, date_from='2026-10-29T00:00:00+08:00', date_to='2026-10-28T00:00:00+08:00')
