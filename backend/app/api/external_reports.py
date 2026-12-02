"""Authenticated tenant/system-scoped report browsing."""
import json

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlmodel import Session

from app.core.database import get_session
from app.core.deps import get_current_org_id
from app.services import external_reports

router = APIRouter(prefix='/systems', tags=['external-reports'])


@router.get('/{system_id}/reports')
def reports(system_id: int, report_id: str = '', date_from: str = '', date_to: str = '',
            report_type: str = '', offset: int = Query(default=0, ge=0), data_path: str = '',
            text_offset: int = Query(default=0, ge=0), include_history: bool = False,
            session: Session = Depends(get_session), org_id: int = Depends(get_current_org_id)):
    try:
        result = external_reports.query(session, system_id, org_id, report_id=report_id,
            date_from=date_from, date_to=date_to, report_type=report_type, offset=offset,
            data_path=data_path, text_offset=text_offset, include_history=include_history)
        return json.loads(external_reports.bounded(result))
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
