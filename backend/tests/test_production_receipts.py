"""No model or broker calls: receipt identity and message commit semantics."""
import pytest
from fastapi import HTTPException
from sqlmodel import SQLModel, Session, create_engine, select
from app.models.messages import SystemMessage
from app.models.systems import MonitoredSystem
from app.models.tokens import SystemToken
from app.models.external_reports import ExternalReport as ProductionReportReceipt
from app.schemas.openapi import OpenProductionReportIn
from app.services import openapi


@pytest.fixture
def intake(tmp_path, monkeypatch):
    engine=create_engine('sqlite:///'+str(tmp_path/'reports.db'))
    SQLModel.metadata.create_all(engine)
    queued=[]
    monkeypatch.setattr(openapi,'enqueue_message_processing',queued.append)
    with Session(engine) as db:
        system=MonitoredSystem(org_id=1,key='fixture',name='fixture')
        token=SystemToken(org_id=1,system_id=1,name='fixture',token_hash='fixture')
        db.add(system);db.flush();token.system_id=system.id;db.add(token);db.commit()
        yield db,system,token,queued
    engine.dispose()


def body(**changes):
    return OpenProductionReportIn(**dict(request_id='algp-report-v2-daily-20261021200000',period='2026-10-20T20:00/2026-10-21T20:00',data={'count':3},**changes))


def test_same_report_returns_one_message_and_one_enqueue(intake):
    db,system,token,queued=intake
    first=openapi.submit_open_production_report(db,system,token,body(),message_type='daily_report')
    second=openapi.submit_open_production_report(db,system,token,body(),message_type='daily_report')
    assert first.id==second.id and queued==[]
    receipt=db.exec(select(ProductionReportReceipt)).one()
    assert receipt.message_id==first.id


def test_same_id_changed_data_or_type_is_conflict(intake):
    db,system,token,queued=intake
    openapi.submit_open_production_report(db,system,token,body(),message_type='daily_report')
    changed=body();changed.data={'count':4}
    with pytest.raises(HTTPException) as error:
        openapi.submit_open_production_report(db,system,token,changed,message_type='daily_report')
    assert error.value.status_code==409 and len(queued)==0
    with pytest.raises(HTTPException):
        openapi.submit_open_production_report(db,system,token,body(),message_type='weekly_report')


def test_no_requeue_after_enqueue_failure(intake,monkeypatch):
    db,system,token,queued=intake
    def failed(_):raise ConnectionError('isolated broker unavailable')
    monkeypatch.setattr(openapi,'enqueue_message_processing',failed)
    first=openapi.submit_open_production_report(db,system,token,body(),message_type='daily_report')
    assert first.related['processing_status']=='not_required'
    monkeypatch.setattr(openapi,'enqueue_message_processing',queued.append)
    second=openapi.submit_open_production_report(db,system,token,body(),message_type='daily_report')
    assert second.id==first.id and queued==[]


def test_failure_before_commit_rolls_back_receipt_and_message(intake,monkeypatch):
    db,system,token,queued=intake
    real=db.commit
    def broken(*args):
        raise RuntimeError('simulated crash before commit')
    monkeypatch.setattr(db,'commit',broken)
    with pytest.raises(RuntimeError):
        openapi.submit_open_production_report(db,system,token,body(),message_type='daily_report')
    db.rollback()
    assert not db.exec(select(ProductionReportReceipt)).all()
    assert not db.exec(select(SystemMessage)).all() and queued==[]
    monkeypatch.setattr(db,'commit',real)
    openapi.submit_open_production_report(db,system,token,body(),message_type='daily_report')
    assert len(queued)==0


def test_deleted_message_does_not_generate_another_report(intake):
    db,system,token,queued=intake
    original=openapi.submit_open_production_report(db,system,token,body(),message_type='daily_report')
    receipt=db.exec(select(ProductionReportReceipt)).one()
    receipt.message_id=None;db.add(receipt);db.delete(original);db.commit()
    with pytest.raises(HTTPException):
        openapi.submit_open_production_report(db,system,token,body(),message_type='daily_report')
    assert len(queued)==0


def test_scope_separates_identical_external_ids(intake):
    db,system,token,queued=intake
    one=openapi.submit_open_production_report(db,system,token,body(),message_type='daily_report')
    other=MonitoredSystem(org_id=2,key='another',name='another');db.add(other);db.commit()
    other_token=SystemToken(org_id=2,system_id=other.id,name='other',token_hash='other');db.add(other_token);db.commit()
    two=openapi.submit_open_production_report(db,other,other_token,body(),message_type='daily_report')
    assert one.id!=two.id and len(queued)==0


def test_real_report_http_routes_return_original_message_and_conflict(intake):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.openapi import router,require_openapi_identity,OpenApiIdentity
    from app.core.database import get_session
    db,system,token,queued=intake
    token.scopes=['report:submit','message:read']
    app=FastAPI();app.include_router(router)
    app.dependency_overrides[get_session]=lambda:db
    app.dependency_overrides[require_openapi_identity]=lambda:OpenApiIdentity(system,token)
    # Router in a test-only app, no application lifespan, broker, or real credentials.
    client=TestClient(app)
    data=body().model_dump(mode='json')
    first=client.post('/openapi/v1/production/daily',json=data)
    assert first.status_code==201,first.text
    duplicate=client.post('/openapi/v1/production/daily',json=data)
    assert duplicate.status_code==201 and duplicate.json()['id']==first.json()['id']
    assert len(queued)==0
    data['data']={'count':999}
    assert client.post('/openapi/v1/production/daily',json=data).status_code==409
    assert client.get('/openapi/v1/messages/not-a-real-request').status_code==404
    data['request_id']='separate-weekly-id'
    weekly=client.post('/openapi/v1/production/weekly',json=data)
    assert weekly.status_code==201 and weekly.json()['message_type']=='weekly_report'
    assert len(queued)==0
