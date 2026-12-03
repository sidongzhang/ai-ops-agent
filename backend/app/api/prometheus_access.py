"""Discovery writes metadata only. Execution privilege does not imply target identity."""
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
import json
from typing import Literal
from pydantic import BaseModel, Field, ConfigDict
from sqlmodel import Session

from app.core.database import get_session
from app.core.deps import get_current_org_id, require_operator, get_current_user
from app.services import prometheus_access as service
from app.services import prometheus_catalog as catalog

router = APIRouter(prefix='/systems', tags=['prometheus-access'])


class BindingIn(BaseModel):
    service: str
    mysql_labels: dict[str, str]
    storage: dict = Field(default_factory=dict)


@router.get('/{system_id}/prometheus-access')
def status(system_id: int, session: Session = Depends(get_session), org_id: int = Depends(get_current_org_id)):
    try:
        return service.status(session, system_id, org_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post('/{system_id}/prometheus-access/discover')
def discover(system_id: int, session: Session = Depends(get_session), user=Depends(require_operator)):
    try:
        return service.discover(session, system_id, user.org_id, str(user.id))
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def require_binding_admin(user=Depends(get_current_user)):
    if user.role != 'owner':
        raise HTTPException(403, '只有组织owner可以确认指标实例与存储绑定')
    return user


@router.put('/{system_id}/prometheus-access/binding')
def bind(system_id: int, body: BindingIn, session: Session = Depends(get_session), user=Depends(require_binding_admin)):
    try:
        return service.bind(session, system_id, user.org_id, body.model_dump(), str(user.id))
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get('/{system_id}/prometheus-access/mysql')
def read(system_id: int, metric: str = 'overview', session: Session = Depends(get_session), org_id: int = Depends(get_current_org_id)):
    return service.read_mysql(session, system_id, org_id, metric)


class CatalogScopeIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    targets: list[dict[str, str]] = Field(min_length=1, max_length=10)


class CatalogQueryIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: Literal['search', 'read'] = 'read'
    metric: str = ''
    target: dict[str, str] | None = None
    labels: dict[str, str] = Field(default_factory=dict)
    operation: Literal['instant', 'rate', 'increase', 'range'] = 'instant'
    window_seconds: int = 60
    start: float | None = None
    end: float | None = None
    step_seconds: int = 60


def catalog_call(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get('/{system_id}/prometheus-access/targets')
def live_targets(system_id: int, session: Session = Depends(get_session), user=Depends(require_operator)):
    return catalog_call(catalog.live_targets, session, system_id, user.org_id)


@router.get('/{system_id}/prometheus-access/catalog/status')
def catalog_status(system_id: int, session: Session = Depends(get_session), org_id: int = Depends(get_current_org_id)):
    return catalog_call(catalog.status, session, system_id, org_id)


class ServiceMetricBindingIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    target: dict[str, str]
    target_id: str = Field(min_length=1, max_length=256)


@router.get('/{system_id}/prometheus-access/service-bindings')
def service_bindings(system_id: int, session: Session = Depends(get_session), org_id: int = Depends(get_current_org_id)):
    return catalog_call(catalog.service_bindings, session, system_id, org_id)


@router.put('/{system_id}/prometheus-access/service-bindings/{name}')
def bind_service(system_id: int, name: str, body: ServiceMetricBindingIn, session: Session = Depends(get_session), user=Depends(require_binding_admin)):
    return catalog_call(catalog.bind_service, session, system_id, user.org_id, name, body.target, body.target_id, str(user.id))


@router.post('/{system_id}/prometheus-access/catalog/discover')
def catalog_discover(system_id: int, session: Session = Depends(get_session), user=Depends(require_operator)):
    from app.services.prometheus_connection import is_platform
    from app.services.systems.access import require_system
    system = catalog_call(require_system, session, system_id, user.org_id)
    if is_platform(system) and user.role != 'owner':
        raise HTTPException(403, '只有本组织管理员可以重新发现直连监控目标')
    return catalog_call(catalog.discover, session, system_id, user.org_id, str(user.id))


@router.put('/{system_id}/prometheus-access/catalog/scope')
def catalog_scope(system_id: int, body: CatalogScopeIn, session: Session = Depends(get_session), user=Depends(require_binding_admin)):
    return catalog_call(catalog.confirm_scope, session, system_id, user.org_id, body.targets, str(user.id))


@router.get('/{system_id}/prometheus-access/catalog')
def catalog_search(system_id: int, search: str = '', offset: int = 0, session: Session = Depends(get_session), org_id: int = Depends(get_current_org_id)):
    return catalog_call(catalog.query, session, system_id, org_id, action='search', search=search, offset=offset)


@router.post('/{system_id}/prometheus-access/catalog/query')
def catalog_query(system_id: int, body: CatalogQueryIn, session: Session = Depends(get_session), org_id: int = Depends(get_current_org_id)):
    return catalog_call(catalog.query, session, system_id, org_id, **body.model_dump(exclude_none=True))


class ResourceReadIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    service: str = Field(default='', max_length=128)
    metric: Literal['overview', 'cpu', 'memory', 'disk', 'status'] = 'overview'
    hours: Literal[0, 1, 6, 24] = 0
    refresh: bool = False


class ResourceMappingIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    target: dict[str, str]
    target_id: str = Field(min_length=1, max_length=128)
    service_id: int
    basis: str = Field(min_length=1, max_length=1000)


@router.post('/{system_id}/resource-overview/stream')
def resources_stream(system_id: int, body: ResourceReadIn, session: Session = Depends(get_session), org_id: int = Depends(get_current_org_id)):
    from app.services import resource_overview
    ctx = catalog_call(resource_overview.context, session, system_id, org_id)
    def events():
        for snapshot in resource_overview.stream(ctx, **body.model_dump()):
            yield 'data: ' + json.dumps(snapshot, ensure_ascii=False, default=str) + '\n\n'
    return StreamingResponse(events(), media_type='text/event-stream', headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})


@router.put('/{system_id}/resource-overview/mapping')
def resource_mapping(system_id: int, body: ResourceMappingIn, session: Session = Depends(get_session), user=Depends(require_binding_admin)):
    from app.services import resource_overview
    return catalog_call(resource_overview.confirm_mapping, session, system_id, user.org_id, body.model_dump(), str(user.id))
