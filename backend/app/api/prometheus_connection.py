"""Owner-managed Prometheus API connections; same-organization reads only."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import Session

from app.core.database import get_session
from app.core.deps import get_current_org_id, get_current_user
from app.services import prometheus_connection as service

router = APIRouter(prefix='/systems', tags=['prometheus-connection'])


def owner(user=Depends(get_current_user)):
    if user.role != 'owner':
        raise HTTPException(403, '只有本组织管理员可以配置或测试监控连接')
    return user


def call(function, *args):
    try:
        return function(*args)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get('/{system_id}/prometheus-connection')
def status(system_id: int, session: Session = Depends(get_session), org_id: int = Depends(get_current_org_id)):
    return call(service.status, session, system_id, org_id)


@router.put('/{system_id}/prometheus-connection')
def configure(system_id: int, body: service.ConnectionIn, session: Session = Depends(get_session), user=Depends(owner)):
    return call(service.configure, session, system_id, user.org_id, body, str(user.id))


@router.post('/{system_id}/prometheus-connection/test')
def test(system_id: int, session: Session = Depends(get_session), user=Depends(owner)):
    return call(service.test_connection, session, system_id, user.org_id, str(user.id))


class TargetsIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    targets: list[dict[str, str]] = Field(min_length=1, max_length=50)


@router.post('/{system_id}/prometheus-connection/connect')
def connect(system_id: int, body: TargetsIn, session: Session = Depends(get_session), user=Depends(owner)):
    return call(service.confirm, session, system_id, user.org_id, body.targets, str(user.id))


@router.delete('/{system_id}/prometheus-connection')
def disconnect(system_id: int, session: Session = Depends(get_session), user=Depends(owner)):
    return call(service.remove, session, system_id, user.org_id, str(user.id))


@router.get('/{system_id}/prometheus-connection/metrics')
def metrics(system_id: int, job: str, instance: str, session: Session = Depends(get_session), org_id: int = Depends(get_current_org_id)):
    return call(service.available_metrics, session, system_id, org_id, job, instance)
