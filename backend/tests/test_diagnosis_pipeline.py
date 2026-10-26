"""In-process worker integration: isolated DB/cache, no broker/provider traffic.

Admission, outbox claim, native runtime, draft, evidence, ledger and terminal
state run together. This is not real Celery/Redis crash recovery coverage.
"""
from datetime import timedelta

import pytest
from sqlmodel import Session, SQLModel, create_engine, select
from pydantic_ai.models.function import FunctionModel, DeltaToolCall
from pydantic_ai.messages import ToolReturnPart


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    from app.core import database
    from app.core.config import settings
    from app.models.auth import Org
    from app.models.systems import MonitoredSystem, Service
    from app.services.diagnostics import session as sessions, service, answer_stream, cancel_bus
    from app.agent.diagnostics import runner
    from pydantic_ai import models
    engine = create_engine(f'sqlite:///{tmp_path / "pipeline.db"}', connect_args={'check_same_thread': False})
    with engine.connect() as c:
        c.exec_driver_sql('PRAGMA journal_mode=WAL')
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(database, 'engine', engine)
    monkeypatch.setattr(sessions, '_session_factory', lambda: Session(engine))
    monkeypatch.setattr(models, 'ALLOW_MODEL_REQUESTS', False)
    monkeypatch.setattr(settings, 'diagnosis_memory_enabled', False)
    monkeypatch.setattr(settings, 'diagnosis_auto_runbook', False)
    monkeypatch.setattr(runner, 'get_langfuse', lambda: None)
    monkeypatch.setattr(cancel_bus, 'ensure_subscriber', lambda: None)
    monkeypatch.setattr(cancel_bus, '_shutting_down', False)
    monkeypatch.setattr(service, 'match_skill', lambda *a: {'name': 'health_check', 'description': 'isolated probe', 'steps': 'list_services'})
    health = [{'name': 'Spring Boot', 'detail': 'HTTP 200  0.01s', 'ok': True},
              {'name': 'Prometheus', 'detail': '指标校验通过：up => [1.0]', 'ok': True}]
    monkeypatch.setattr(service, '_remote_command', lambda *a: lambda action, args: {'ok': True, 'result': health})
    class Cache:
        def __init__(self): self.values = {}; self.notifications = []
        def pipeline(self): return self
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def set(self, key, value, **kw): self.values[key] = value; return self
        def publish(self, channel, value): self.notifications.append((channel, value)); return self
        def execute(self): return []
        def get(self, key): return self.values.get(key)
    cache = Cache()
    monkeypatch.setattr(answer_stream, 'redis_client', lambda: cache)
    with Session(engine) as db:
        db.add(Org(name='isolated')); db.commit()
        system = MonitoredSystem(org_id=1, key='isolated', name='ALGP isolated', local=False)
        db.add(system); db.commit(); db.refresh(system)
        sid = system.id
        db.add(Service(system_id=sid, name='Spring Boot', connector='http'))
        db.add(Service(system_id=sid, name='Prometheus', connector='prometheus'))
        db.commit()
    yield engine, sid, cache
    engine.dispose()


@pytest.mark.parametrize('chat', [False, True])
def test_admission_to_final_report_ledger_and_draft(pipeline, monkeypatch, chat):
    from app.services.diagnostics import service, jobs, answer_stream
    from app.agent.diagnostics import runner
    from app.models.diagnostics import DiagnosisReport
    from app.models.diagnosis_jobs import DiagnosisJob
    from app.models.run_state import DiagnosisRunState
    from app.models.usage import DiagnosisUsageLedger
    from app.models.audit import AuditLog
    from app.models.diagnosis_performance import DiagnosisPerformance
    engine, sid, cache = pipeline
    calls = []
    async def stream(messages, info):
        calls.append(1)
        returned = {p.tool_name for m in messages for p in m.parts if isinstance(p, ToolReturnPart)}
        if info.function_tools and 'list_services' not in returned:
            yield {0: DeltaToolCall('list_services', '{}', tool_call_id='health')}
        else:
            yield '你好。' if chat else '2个已注册服务都正常。'
            if not chat: yield '仅代表本次探活，业务链路尚未核实。'
    monkeypatch.setattr(runner, 'pick_model', lambda *a, **kw: FunctionModel(stream_function=stream))
    question = '你好' if chat else 'ALGP现在整体健康吗？'
    with Session(engine) as db:
        rid = service.start_diagnosis(db, sid, 1, question).id
        assert db.get(DiagnosisJob, rid).state == 'pending'
        assert db.get(DiagnosisReport, rid).status == 'running'
    jobs.execute_job(rid)
    before = len(calls)
    jobs.execute_job(rid)
    assert len(calls) == before == (1 if chat else 2)
    with Session(engine) as db:
        report = db.get(DiagnosisReport, rid)
        assert report.status == 'success', report.error_message
        assert report.business_context['interaction']['resolved'] == ('chat' if chat else 'diagnosis')
        assert report.answer_draft['sequence'] > 0
        assert any(m['text'] for m in report.answer_draft['messages'])
        assert db.get(DiagnosisJob, rid).state == 'done'
        assert db.get(DiagnosisJob, rid).payload == {}
        assert db.get(DiagnosisRunState, rid).messages_json
        assert len(db.exec(select(DiagnosisUsageLedger).where(DiagnosisUsageLedger.report_id == rid)).all()) == 1
        assert len(db.exec(select(AuditLog).where(AuditLog.target_id == str(rid), AuditLog.event_type == 'diagnosis.completed')).all()) == 1
        assert db.get(DiagnosisPerformance, rid).summary['state'] == 'complete'
        if not chat:
            assert len(report.tool_calls) == 1 and report.tool_calls[0]['health_observation']['complete'] is True
            assert report.business_context['preparation']['state'] == 'skipped'
            assert report.business_context['evidence_validation']['flagged'] is False
    assert answer_stream.read_cached(rid)['sequence'] > 0
    assert cache.notifications


@pytest.mark.parametrize('cancel', [False, True])
def test_unstarted_cancel_or_expiry_never_calls_model(pipeline, monkeypatch, cancel):
    from app.services.diagnostics import service, jobs
    from app.agent.diagnostics import runner
    from app.models.diagnosis_jobs import DiagnosisJob
    from app.models.diagnostics import DiagnosisReport
    engine, sid, _ = pipeline
    monkeypatch.setattr(runner, 'pick_model', lambda *a, **kw: (_ for _ in ()).throw(AssertionError('unstarted task must not call model')))
    with Session(engine) as db:
        rid = service.start_diagnosis(db, sid, 1, '你好').id
        if not cancel:
            job = db.get(DiagnosisJob, rid)
            job.expires_at = jobs.now() - timedelta(seconds=1)
            db.add(job); db.commit()
    if cancel: assert jobs.cancel_pending(rid)
    jobs.execute_job(rid)
    with Session(engine) as db:
        report = db.get(DiagnosisReport, rid)
        assert report.status == ('cancelled' if cancel else 'failed')
        assert report.usage_complete is True and report.cost_usd_estimated == 0
        assert db.get(DiagnosisJob, rid).state == 'done'
