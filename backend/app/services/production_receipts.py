"""Claim inside the message creation transaction; duplicates never enqueue AI."""
import hashlib
import json
from fastapi import HTTPException
from sqlalchemy import update
from app.models.production_receipts import ProductionReportReceipt
from app.models.messages import SystemMessage


def claim(session, system, body, message_type):
    if not body.request_id or len(body.request_id)>255:
        raise HTTPException(422, '报告编号不能为空且不能超过255字符')
    identity = hashlib.sha256(f'{system.org_id}:{system.id}:{body.request_id}'.encode()).hexdigest()
    fingerprint = hashlib.sha256(json.dumps([message_type, body.model_dump(mode='json')],
        sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert
    insert = sqlite_insert if session.get_bind().dialect.name == 'sqlite' else pg_insert
    won = session.execute(insert(ProductionReportReceipt).values(id=identity, org_id=system.org_id,
        system_id=system.id, request_id=body.request_id, fingerprint=fingerprint)
        .on_conflict_do_nothing(index_elements=['id'])).rowcount == 1
    if won:
        return identity, None
    receipt = session.get(ProductionReportReceipt, identity)
    if receipt is None or receipt.fingerprint != fingerprint:
        raise HTTPException(409, '同一报告编号不能用于不同类型、窗口或内容')
    message = session.get(SystemMessage, receipt.message_id) if receipt.message_id else None
    if message is None or message.org_id != system.org_id or message.system_id != system.id:
        raise HTTPException(409, '该报告曾受理但消息现已不可用，不自动重新生成或启动分析')
    return identity, message


def bind(session, identity, message):
    session.flush()
    session.execute(update(ProductionReportReceipt).where(ProductionReportReceipt.id == identity)
        .values(message_id=message.id))
