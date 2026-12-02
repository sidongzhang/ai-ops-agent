"""Per-system direct database connection management, test and read-only queries."""
from fastapi import APIRouter, Depends, HTTPException
from sqlmodel import Session

from app.core.database import get_session
from app.core.deps import get_current_user, require_operator
from app.services import business_mysql as service

router = APIRouter(prefix='/systems', tags=['database-connection'])


def owner(user=Depends(get_current_user)):
    if user.role != 'owner':
        raise HTTPException(403, '只有组织 owner 可以管理数据库连接')
    return user


def call(function, *args):
    try:
        return function(*args)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get('/{system_id}/business-mysql')
def status(system_id: int, session: Session = Depends(get_session), user=Depends(get_current_user)):
    return call(service.status, session, system_id, user.org_id)


@router.put('/{system_id}/business-mysql')
def configure(system_id: int, body: service.Binding, session: Session = Depends(get_session), user=Depends(owner)):
    return call(service.configure, session, system_id, user.org_id, body, str(user.id))


@router.delete('/{system_id}/business-mysql')
def remove(system_id: int, session: Session = Depends(get_session), user=Depends(owner)):
    return call(service.remove, session, system_id, user.org_id, str(user.id))


@router.post('/{system_id}/business-mysql/test')
def test(system_id: int, session: Session = Depends(get_session), user=Depends(require_operator)):
    return call(service.test_connection, session, system_id, user.org_id, str(user.id))


@router.post('/{system_id}/business-mysql/query')
def query(system_id: int, body: service.Query, session: Session = Depends(get_session), user=Depends(require_operator)):
    return call(service.query, session, system_id, user.org_id, body, str(user.id))
