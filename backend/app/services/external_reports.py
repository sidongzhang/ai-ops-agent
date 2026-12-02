"""Authenticated source reports: immutable ingestion, migration and bounded retrieval."""
import hashlib
import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import exists
from sqlalchemy.orm import aliased
from sqlmodel import select

from app.models.external_reports import ExternalReport
from app.models.messages import SystemMessage
from app.core.production_reports import adapt_envelope, V2_FIELDS
from app.services.systems.service import require_system

MAX_BYTES = 10 * 1024 * 1024
MAX_TEXT = 10000
MAX_ROWS = 50
REPORT_TYPES = {'daily_report', 'weekly_report', 'monthly_report'}


def stamp(value, zone=''):
    if not value:
        return None
    parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        if not zone:
            raise ValueError('无时区的时间不能确定统计范围')
        parsed = parsed.replace(tzinfo=ZoneInfo(zone))
    return parsed.astimezone(timezone.utc).replace(tzinfo=None)


def normalize(body):
    raw = body.model_dump(mode='json', exclude_none=True) if hasattr(body, 'model_dump') else dict(body)
    try:
        raw = adapt_envelope(raw, check_size=not hasattr(body, 'model_dump'))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if not str(raw.get('request_id', '')).strip() or len(raw['request_id']) > 255:
        raise HTTPException(422, '报告编号不能为空且不能超过255字符')
    canonical = {key: raw.get(key, default) for key, default in (
        ('title', ''), ('summary', ''), ('period', ''), ('data', {}), ('context', {}),
        ('body', ''), ('supersedes', ''))}
    if raw.get('schema_version'):
        canonical.update({key: raw[key] for key in V2_FIELDS})
    if not isinstance(canonical['data'], (dict, list)) or not isinstance(canonical['context'], dict) or any(
        not isinstance(canonical[key], str) for key in ('title', 'summary', 'period', 'body', 'supersedes')):
        raise HTTPException(422, '报告data须为JSON对象/数组、context须为对象、正文须为字符串')
    if len(canonical['title']) > 256 or len(canonical['summary']) > 2000 or len(canonical['period']) > 1024:
        raise HTTPException(422, '报告标题/摘要/周期过长，请将明细放入data或正文')
    try:
        encoded = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    except (ValueError, TypeError):
        raise HTTPException(422, '报告包含无效JSON数值或类型') from None
    if not raw.get('schema_version') and len(encoded.encode()) > MAX_BYTES:
        raise HTTPException(413, '报告超过10MiB，不接收截断报告')
    return raw['request_id'], canonical, hashlib.sha256(encoded.encode()).hexdigest()


def metadata(payload):
    context = payload.get('context') or {}
    zone = str(context.get('timezone') or '')
    warnings = []
    values = {}
    for field in ('window_start', 'window_end', 'generated_at'):
        value = context.get(field)
        try:
            values[field] = stamp(value, zone)
        except (ValueError, KeyError, TypeError):
            values[field] = None
            warnings.append(f'{field}无法解析或缺少时区')
        if not value:
            warnings.append(f'未提供{field}')
    if values['window_start'] and values['window_end'] and values['window_start'] >= values['window_end']:
        raise HTTPException(422, '报告统计窗口必须开始早于结束')
    if 'complete' not in context:
        warnings.append('未声明明细是否完整，不能据缺失断言不存在')
    elif context['complete'] is not True:
        warnings.append('来源声明明细不完整')
    quality = (payload.get('data') or {}).get('data_quality') if isinstance(payload.get('data'), dict) else None
    if isinstance(quality, dict):
        if quality.get('truncated') is True:
            warnings.append('来源报告已截断，不能按全量明细作答')
        if quality.get('issues'):
            warnings.append('来源报告包含数据质量问题，须读取data_quality.issues后限定结论')
        if quality.get('example_only') is True:
            warnings.append('来源标记example_only=true，仅为示例，不是实际生产数据')
    if context.get('status_basis') == 'AT_SNAPSHOT':
        warnings.append('状态为snapshot_at快照，不代表window.end时的历史状态')
    return {**values, 'timezone': zone, 'warnings': warnings}


def accept(session, system, token, body, kind, *, migrated_message=None):
    """One transaction for immutable report + message; concurrent duplicates share a row."""
    if token is not None and (token.org_id != system.org_id or token.system_id != system.id):
        raise HTTPException(403, '上报凭据不属于当前系统')
    request_id, payload, digest = normalize(body)
    if payload.get('schema_version'):
        if payload['system_code'] != system.key:
            raise HTTPException(403, '正文system_code与认证系统不一致，不能跨系统上报')
        expected_kind = {'DAILY': 'daily_report', 'WEEKLY': 'weekly_report'}[payload['report_type']]
        if expected_kind != kind:
            raise HTTPException(422, 'v2报告类型与上报接口不一致')
    ident = hashlib.sha256(f'{system.org_id}:{system.id}:{request_id}'.encode()).hexdigest()
    existing = session.get(ExternalReport, ident)
    if existing:
        if existing.fingerprint != digest or existing.report_type != kind:
            raise HTTPException(409, '同一报告编号不能覆盖不同内容或类型')
        message = session.get(SystemMessage, existing.message_id) if existing.message_id else None
        if not message:
            raise HTTPException(409, '报告已存在但关联消息不可用，不重新受理')
        return existing, message
    meta = metadata(payload)
    parent_id = None
    if payload['supersedes']:
        parent_id = hashlib.sha256(f'{system.org_id}:{system.id}:{payload["supersedes"]}'.encode()).hexdigest()
        parent = session.get(ExternalReport, parent_id)
        if not parent or parent.org_id != system.org_id or parent.system_id != system.id or parent.report_type != kind:
            raise HTTPException(409, '被更正的报告不存在或不属于当前系统和报告类型')
        if not meta['window_start'] or not meta['window_end'] or (parent.window_start, parent.window_end) != (meta['window_start'], meta['window_end']):
            raise HTTPException(409, '更正报告必须明确保持同一统计窗口')
        if session.exec(select(ExternalReport.id).where(ExternalReport.supersedes_id == parent_id)).first():
            raise HTTPException(409, '该版本已有更正，请基于最新版本更正')
    title = payload['title'] or {'daily_report': '外部生产日报', 'weekly_report': '外部生产周报'}.get(kind, '外部报告')
    values = dict(id=ident, org_id=system.org_id, system_id=system.id, request_id=request_id,
                  report_type=kind, title=title, summary=payload['summary'], fingerprint=digest,
                  payload=payload, supersedes_id=parent_id, migrated=migrated_message is not None,
                  received_at=migrated_message.created_at if migrated_message else datetime.now(timezone.utc).replace(tzinfo=None), **meta)
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert
    insert = sqlite_insert if session.get_bind().dialect.name == 'sqlite' else pg_insert
    won = session.execute(insert(ExternalReport).values(**values).on_conflict_do_nothing()).rowcount == 1
    if not won:
        session.expire_all()
        old = session.get(ExternalReport, ident)
        if old and old.fingerprint == digest and old.report_type == kind and old.message_id:
            return old, session.get(SystemMessage, old.message_id)
        raise HTTPException(409, '报告编号或更正版本冲突，请重新查询有效版本')
    report = session.get(ExternalReport, ident)
    message = migrated_message or SystemMessage(org_id=system.org_id, system_id=system.id,
        message_type=kind, severity='info', title=title, summary=payload['summary'],
        content=json.dumps({k: v for k, v in payload.items() if k != 'supersedes'}, ensure_ascii=False),
        diagnosis='外部报告已接收；按来源原始数据保存，未作独立业务核验。', source='openapi')
    message.related = {**(message.related or {}), 'request_id': request_id,
        'external_report_id': ident, 'context': payload['context'], 'period': payload['period'],
        'need_llm_process': False, 'processing_status': 'not_required',
        'report_warnings': meta['warnings']}
    session.add(message)
    session.flush()
    report.message_id = message.id
    message.related = {**message.related, 'receipt': receipt(report)}
    session.add(message)
    session.add(report)
    if token is not None:
        token.last_used_at = datetime.now(timezone.utc)
        session.add(token)
        from app.services.audit import record_audit_event
        record_audit_event(session, org_id=system.org_id, system_id=system.id,
            actor_type='system_token', actor_id=str(token.id), event_type=f'openapi.{kind}.created',
            target_type='external_report', target_id=ident,
            input={'request_id': request_id, 'supersedes': payload['supersedes']},
            output={'report_id': ident, 'message_id': message.id})
    session.commit()
    session.refresh(report)
    session.refresh(message)
    if token is not None and (system.notify or {}).get('channels'):
        from app.services.notifications.alerts import deliver_message_notifications
        deliver_message_notifications(session, system, message, actor_id=str(token.id))
    return report, message


def backfill(session):
    """Idempotent raw-only migration. Never invoke an agent or notification."""
    from app.models.systems import MonitoredSystem
    count = 0
    messages = session.exec(select(SystemMessage).where(SystemMessage.source == 'openapi',
        SystemMessage.message_type.in_(REPORT_TYPES))).all()
    for message in messages:
        if (message.related or {}).get('external_report_id'):
            continue
        system = session.get(MonitoredSystem, message.system_id)
        if not system or system.org_id != message.org_id:
            continue
        try:
            raw = json.loads(message.content)
        except (ValueError, TypeError):
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        related = message.related or {}
        body = {'request_id': related.get('request_id') or f'legacy-message-{message.id}',
            'title': message.title, 'summary': message.summary, 'period': raw.get('period', related.get('period', '')),
            'data': raw.get('data', {}), 'context': raw.get('context', related.get('context', {})),
            'body': raw.get('body', '') if 'data' in raw else message.content}
        try:
            accept(session, system, None, body, message.message_type, migrated_message=message)
            count += 1
        except (HTTPException, ValueError, TypeError):
            session.rollback()  # Unrecognizable records remain intact in message history.
    return count


def scoped(session, system_id, org_id, *, kind='', start='', end='', include_history=False):
    require_system(session, system_id, org_id)
    query = select(ExternalReport).where(ExternalReport.org_id == org_id, ExternalReport.system_id == system_id)
    if kind:
        if kind not in REPORT_TYPES:
            raise ValueError('报告类型须为daily_report或weekly_report或monthly_report')
        query = query.where(ExternalReport.report_type == kind)
    parsed_start, parsed_end = stamp(start), stamp(end)
    if parsed_start and parsed_end and parsed_start >= parsed_end:
        raise ValueError('查询范围须开始早于结束')
    if parsed_start:
        query = query.where(ExternalReport.window_end > parsed_start)
    if parsed_end:
        query = query.where(ExternalReport.window_start < parsed_end)
    if not include_history:
        replacement = aliased(ExternalReport)
        query = query.where(~exists(select(replacement.id).where(replacement.supersedes_id == ExternalReport.id)))
    return query.order_by(ExternalReport.window_end.desc().nullslast(), ExternalReport.received_at.desc())


def describe(report):
    result = {key: getattr(report, key) for key in ('id', 'request_id', 'report_type', 'title', 'summary',
        'window_start', 'window_end', 'generated_at', 'received_at', 'timezone', 'warnings', 'supersedes_id', 'message_id', 'migrated')} | {
        'source': '对方上报，未作独立业务核验',
        'citation': f'报告 {report.request_id}（消息#{report.message_id}）',
    }
    for field in ('window_start', 'window_end', 'generated_at', 'received_at'):
        if isinstance(result[field], datetime):
            result[field] = result[field].replace(tzinfo=timezone.utc).isoformat().replace('+00:00', 'Z')
    result['timestamps_timezone'] = 'UTC；timezone字段表示来源原始时区'
    context = report.payload.get('context') or {}
    result.update({key: context.get(key) for key in ('schema_version', 'environment', 'status_basis', 'snapshot_at', 'complete', 'truncated')})
    return result


def receipt(report):
    metadata = describe(report)
    return {'status': 'accepted', 'request_id': report.request_id, 'message_id': report.message_id,
        'external_report_id': report.id, 'system_id': report.system_id, 'report_type': report.report_type,
        'window_start': metadata['window_start'], 'window_end': metadata['window_end'],
        'generated_at': metadata['generated_at'], 'received_at': metadata['received_at'],
        'schema_version': metadata['schema_version'], 'environment': metadata['environment'],
        'status_basis': metadata['status_basis'], 'snapshot_at': metadata['snapshot_at'],
        'fingerprint_sha256': report.fingerprint, 'fingerprint_basis': 'platform-normalized-json-v1',
        'automatic_analysis': False, 'business_data_verified': False, 'warnings': report.warnings}


def get_receipt(session, system_id, org_id, request_id):
    require_system(session, system_id, org_id)
    report = session.exec(select(ExternalReport).where(ExternalReport.system_id == system_id,
        ExternalReport.org_id == org_id, ExternalReport.request_id == request_id)).first()
    if not report:
        raise LookupError('未找到此系统已受理的原始报告')
    return receipt(report)


def pointer(value, path):
    if not path:
        return value
    if not path.startswith('/') or len(path) > 500 or len(path.split('/')) > 32:
        raise ValueError('使用JSON Pointer路径，例如 /events 或 /events/0/ra')
    for part in path[1:].split('/'):
        key = part.replace('~1', '/').replace('~0', '~')
        if isinstance(value, list):
            if not key.isdigit() or int(key) >= len(value):
                raise ValueError('报告路径不存在')
            value = value[int(key)]
        elif isinstance(value, dict) and key in value:
            value = value[key]
        else:
            raise ValueError('报告路径不存在')
    return value


def query(session, system_id, org_id, *, report_id='', date_from='', date_to='', report_type='',
          offset=0, data_path='', text_offset=0, include_history=False):
    if offset < 0 or text_offset < 0:
        raise ValueError('分页偏移不能为负数')
    if not report_id:
        rows = session.exec(scoped(session, system_id, org_id, kind=report_type, start=date_from,
            end=date_to, include_history=include_history).offset(offset).limit(MAX_ROWS + 1)).all()
        latest = session.exec(scoped(session, system_id, org_id, kind=report_type).limit(1)).first()
        return {'page_offset': offset, 'reports': [describe(row) for row in rows[:MAX_ROWS]],
            'latest_coverage': describe(latest) if latest and not rows else None,
            'next_offset': offset + MAX_ROWS if len(rows) > MAX_ROWS else None,
            'note': '仅列报告目录；用report_id读取原始data。未覆盖时间不能视为没有业务记录。'}
    require_system(session, system_id, org_id)
    report = session.get(ExternalReport, report_id)
    if not report or report.org_id != org_id or report.system_id != system_id:
        raise LookupError('报告不存在')
    result = {'report': describe(report), 'data_path': data_path, 'page_offset': offset, 'text_offset': text_offset}
    replacement = session.exec(select(ExternalReport.id).where(ExternalReport.supersedes_id == report.id)).first()
    if replacement:
        result['superseded_by'] = replacement
        result['warning'] = '这是旧版本，请以有效更正版为准，不能重复合计'
    payload = report.payload
    context = payload.get('context') or {}
    result['source_context'] = context if len(json.dumps(context, ensure_ascii=False)) <= 2000 else {
        'context_keys': list(context)[:50], 'read_path': '/$context', 'note': '上下文较长，按路径读取，未完整展示'}
    if data_path == '/$context' or data_path.startswith('/$context/'):
        value = pointer(context, data_path[len('/$context'):])
    else:
        value = pointer(payload.get('data', {}), data_path)
    if isinstance(value, list):
        result.update(data=value[offset:offset + MAX_ROWS], total_in_uploaded_array=len(value),
            next_offset=offset + MAX_ROWS if len(value) > offset + MAX_ROWS else None)
    elif isinstance(value, dict):
        keys = list(value)
        result['data'] = {}
        for key in keys[offset:offset + MAX_ROWS]:
            item = value[key]
            path = data_path + '/' + key.replace('~', '~0').replace('/', '~1')
            result['data'][key] = {'type': type(item).__name__, 'path': path, 'length': len(item)} if isinstance(item, (dict, list)) else item
        result['next_offset'] = offset + MAX_ROWS if len(keys) > offset + MAX_ROWS else None
    else:
        result['data'] = value
    body = payload.get('body') or ''
    result['body'] = body[text_offset:text_offset + 7000]
    result['next_text_offset'] = text_offset + 7000 if len(body) > text_offset + 7000 else None
    result['coverage'] = '只表示本报告已上传内容；完整性和截至时间见report，不代表当前实时状态'
    return result


def bounded(result):
    """No broken JSON or silent truncation. Return continuations for oversized pages."""
    while True:
        rendered = json.dumps(result, ensure_ascii=False, default=str)
        if len(rendered) <= MAX_TEXT:
            return rendered
        if isinstance(result.get('data'), list) and len(result['data']) > 1:
            result['next_offset'] = result.get('page_offset', 0) + len(result['data']) - 1
            result['data'].pop()
        elif isinstance(result.get('reports'), list) and len(result['reports']) > 1:
            result['next_offset'] = result.get('page_offset', 0) + len(result['reports']) - 1
            result['reports'].pop()
        elif len(result.get('body', '')) > 500:
            result['body'] = result['body'][:len(result['body']) // 2]
            result['next_text_offset'] = result.get('text_offset', 0) + len(result['body'])
        else:
            # A single giant scalar/row needs a narrower pointer; never pretend it is complete.
            result = {'report': result.get('report', {}), 'data_path': result.get('data_path', ''),
                'content_omitted': True, 'reason': '单项内容超过10000字符，请选择更具体的data_path；未返回全量内容'}
            if len(json.dumps(result, ensure_ascii=False, default=str)) > MAX_TEXT:
                result = {'content_omitted': True, 'reason': '元数据过长，请缩小范围；未返回全量内容'}


def aggregate(session, system_id, org_id, *, date_from, date_to, kind, path, operation, field=''):
    """Only source-declared, complete and compatible datasets can be aggregated."""
    from decimal import Decimal, InvalidOperation
    if operation not in {'count', 'sum'} or not date_from or not date_to or not kind:
        raise ValueError('合计须明确count/sum、报告类型和起止时间')
    start, end = stamp(date_from), stamp(date_to)
    if start >= end:
        raise ValueError('合计范围须开始早于结束')
    reports = session.exec(scoped(session, system_id, org_id, kind=kind, start=date_from, end=date_to).limit(101)).all()
    if not reports or len(reports) > 100:
        raise ValueError('没有可用报告或超过100份，不能返回不完整合计')
    intervals = sorted((r.window_start, r.window_end) for r in reports if r.window_start and r.window_end)
    cursor = start
    for left, right in intervals:
        if left > cursor:
            raise ValueError('报告窗口有缺口，不能计算完整区间合计')
        cursor = max(cursor, right)
    if cursor < end:
        raise ValueError('报告尚未覆盖所问区间，不能计算完整合计')
    contract_key, records, sources = None, {}, []
    for report in reports:
        if report.payload.get('schema_version') and path.split('/')[1:2] in [['processes'], ['tcats'], ['incidents'], ['process_tcat_links']]:
            raise ValueError('v2快照集合跨期可能重复或状态变化，本版不支持其跨日报合计，不能直接相加')
        contract = (report.payload.get('context', {}).get('dataset_contracts') or {}).get(path, {})
        required = ('schema', 'version', 'record_id_field', 'time_field')
        if contract.get('complete') is not True or any(not contract.get(key) for key in required):
            raise ValueError('来源未声明数据集完整性、口径版本、记录标识和时间字段，不能可靠去重合计')
        if operation == 'sum' and (not field or not (contract.get('units') or {}).get(field)):
            raise ValueError('求和须明确数值字段和来源单位')
        key = tuple(contract.get(k) for k in required) + ((contract.get('units') or {}).get(field),)
        if contract_key is not None and key != contract_key:
            raise ValueError('报告口径、单位或版本不同，不能直接合计')
        contract_key = key
        rows = pointer(report.payload.get('data', {}), path)
        if not isinstance(rows, list):
            raise ValueError('合计路径不是记录数组')
        for row in rows:
            if not isinstance(row, dict) or row.get(contract['record_id_field']) is None or not row.get(contract['time_field']):
                raise ValueError('记录缺少标识或时间，不能可靠去重')
            when = stamp(row[contract['time_field']], report.timezone)
            if not start <= when < end:
                continue
            ident = str(row[contract['record_id_field']])
            encoded = json.dumps(row, sort_keys=True, ensure_ascii=False)
            if ident in records and records[ident][0] != encoded:
                raise ValueError('同一记录标识出现冲突内容，不能可靠合计')
            records[ident] = (encoded, row)
        sources.append(describe(report))
    value = len(records)
    if operation == 'sum':
        try:
            values = [Decimal(str(row[1][field])) for row in records.values()]
            if not all(v.is_finite() for v in values):
                raise ValueError('数值字段不是有限数')
            value = str(sum(values, Decimal(0)))
        except (KeyError, InvalidOperation):
            raise ValueError('数值字段缺失或类型不正确') from None
    return {'operation': operation, 'value': value, 'deduplicated_records': len(records),
        'data_path': path, 'date_from': date_from, 'date_to': date_to,
        'sources': [{'id': r['id'], 'citation': r['citation']} for r in sources],
        'note': '依据来源声明完整的原始上报记录进行确定性计算，不是独立业务核验'}
