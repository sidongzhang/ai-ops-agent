"""Control-plane ownership wins over registration, permissions and confirmation."""
import pytest
from app.core.shared_path import ensure_shared_path
ensure_shared_path()
import operation_boundaries as boundary
from tests.test_conversation_repair import repair_db,submit
from sqlmodel import Session,select
from app.models.systems import Service
from app.models.workflows import ActionWorkflow

@pytest.mark.parametrize('name',['deploy-platform-db-1','ai-ops-agent-redis-1','deploy-platform-api-1','ai-ops-agent-prometheus-1'])
def test_platform_names_denied(name):
    with pytest.raises(PermissionError,match='运维平台'):boundary.assert_business_target('container',name)

@pytest.mark.parametrize('target',['ab1234567890','renamed-database'])
def test_container_aliases_and_ids_cannot_bypass_labels(monkeypatch,target):
    monkeypatch.setattr(boundary,'inspect_container',lambda name:{'Name':'/renamed-database','Config':{'Labels':{'com.docker.compose.project':'deploy','com.docker.compose.service':'platform-db'}}})
    with pytest.raises(PermissionError,match='运维平台'):boundary.assert_business_target('container',target,runtime=True)

def test_managed_service_permitted(monkeypatch):
    monkeypatch.setattr(boundary,'inspect_container',lambda name:{'Id':'1'*64,'Name':'/algp-mysql','Config':{'Labels':{'com.docker.compose.project':'customer','com.docker.compose.service':'mysql'}}})
    assert boundary.assert_business_target('container','algp-mysql',runtime=True) == '1'*64

@pytest.mark.parametrize('unit',['aiops-api.service','platform-worker.service','redis.service','postgresql.service'])
def test_platform_host_units_denied(unit):
    with pytest.raises(PermissionError):boundary.assert_business_target('systemd',unit,platform_host=True)

def test_systemd_aliases_are_resolved(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(boundary.subprocess,'run',lambda *a,**kw:SimpleNamespace(stdout='Id=aiops-api.service\nExecStart=/srv/ai-ops-agent/backend/.venv/bin/uvicorn app.main:app'))
    with pytest.raises(PermissionError):boundary.assert_business_target('systemd','benign-alias.service',runtime=True)

def test_misregistered_platform_resource_cannot_create_proposal(repair_db):
    with Session(repair_db) as db:
        service=db.exec(select(Service)).first();service.config={'container':'deploy-platform-db-1'};db.add(service);db.commit()
        result=submit(db)
        assert result.business_context['repair_request']['kind']=='blocked'
        assert '不能控制' in result.answer
        assert not db.exec(select(ActionWorkflow)).all()

def test_storage_or_runtime_inspection_failure_fails_closed(monkeypatch):
    def fail(*args,**kwargs):raise OSError('daemon unavailable')
    monkeypatch.setattr(boundary.subprocess,'run',fail)
    with pytest.raises(PermissionError,match='无法核实'):boundary.assert_business_target('container','customer-db',runtime=True)
