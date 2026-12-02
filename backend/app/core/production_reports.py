"""Versioned source envelopes. No business SQL or inferred business facts."""
from datetime import datetime
import json
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.core.report_limits import MAX_REPORT_BYTES

V2_TYPES = {'production-daily.v2': 'DAILY', 'production-weekly.v2': 'WEEKLY'}
V2_FIELDS = ('schema_version', 'system_code', 'environment', 'report_type', 'generated_at', 'window')
LEGACY_FIELDS = {'request_id', 'title', 'period', 'summary', 'data', 'context', 'body', 'supersedes'}


def aware_time(value, label):
    if not isinstance(value, str):
        raise ValueError(f'{label}必须为带时区ISO 8601时间')
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError as exc:
        raise ValueError(f'{label}必须为带时区ISO 8601时间') from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f'{label}必须明确时区，不能自动补Z')
    return parsed


def adapt_envelope(value, *, check_size=True):
    """Accept native v2, map metadata for existing clients, reject conflicts."""
    if not isinstance(value, dict):
        return value
    raw = dict(value)
    if not any(raw.get(key) is not None for key in V2_FIELDS):
        return raw  # Old reports and their fingerprints remain unchanged.
    if set(raw) - LEGACY_FIELDS - set(V2_FIELDS):
        raise ValueError('v2顶层包含未支持字段，请放入data或context，避免被静默丢弃')
    version = raw.get('schema_version')
    if not isinstance(version, str) or version not in V2_TYPES:
        raise ValueError('schema_version须为production-daily.v2或production-weekly.v2')
    if check_size:
        try:
            size = len(json.dumps(raw, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8'))
        except (ValueError, TypeError) as exc:
            raise ValueError('报告包含无效JSON数值或类型') from exc
        if size > MAX_REPORT_BYTES:
            raise ValueError('报告超过10MiB；不接收截断报告')
    if raw.get('report_type') != V2_TYPES[version]:
        raise ValueError('report_type与schema_version不一致')
    for field in ('system_code', 'environment'):
        if not isinstance(raw.get(field), str) or not raw[field].strip() or len(raw[field]) > 128:
            raise ValueError(f'v2必须提供有效{field}（最多128字符）')
    window = raw.get('window')
    if not isinstance(window, dict):
        raise ValueError('v2必须提供window对象')
    start, end = aware_time(window.get('start'), 'window.start'), aware_time(window.get('end'), 'window.end')
    if start >= end:
        raise ValueError('window.start必须早于window.end')
    try:
        ZoneInfo(window.get('timezone', ''))
    except (ValueError, TypeError, ZoneInfoNotFoundError) as exc:
        raise ValueError('window.timezone须为有效IANA时区，如Asia/Shanghai') from exc
    if window.get('interval') != '[start,end)' or window.get('status_basis') != 'AT_SNAPSHOT':
        raise ValueError('v2首期仅支持[start,end)窗口和AT_SNAPSHOT状态口径')
    aware_time(raw.get('generated_at'), 'generated_at')
    data = raw.get('data')
    if not isinstance(data, dict) or not isinstance(data.get('data_quality'), dict):
        raise ValueError('v2必须提供data对象及data.data_quality')
    quality = data['data_quality']
    if type(quality.get('complete')) is not bool or type(quality.get('truncated')) is not bool:
        raise ValueError('data_quality.complete和truncated必须明确为布尔值')
    if not isinstance(quality.get('issues'), list):
        raise ValueError('data_quality.issues必须为数组，查询失败不能伪装成空结果')
    if 'example_only' in quality and type(quality['example_only']) is not bool:
        raise ValueError('data_quality.example_only必须为布尔值')
    if quality['complete'] and quality['truncated']:
        raise ValueError('已截断报告不能声明complete=true；平台不支持分片组装')
    aware_time(quality.get('snapshot_at'), 'data_quality.snapshot_at')
    for key in ('processes', 'tcats', 'process_tcat_links', 'incidents'):
        if key in data and data[key] is not None and not isinstance(data[key], list):
            raise ValueError(f'data.{key}必须为数组或null，缺失不能伪装成空数组')
    for key in ('process_counts', 'run_counts', 'tcat_counts', 'incident_counts'):
        if key in data and data[key] is not None and not isinstance(data[key], dict):
            raise ValueError(f'data.{key}必须为对象或null')
    context = raw.get('context', {})
    if not isinstance(context, dict):
        raise ValueError('context必须为对象')
    context = dict(context)
    mapped = {'schema_version': version, 'environment': raw['environment'],
        'window_start': window['start'], 'window_end': window['end'], 'timezone': window['timezone'],
        'generated_at': raw['generated_at'], 'status_basis': window['status_basis'],
        'interval': window['interval'], 'complete': quality['complete'],
        'snapshot_at': quality['snapshot_at'], 'truncated': quality['truncated']}
    for key, expected in mapped.items():
        if key in context and context[key] != expected:
            if key not in {'window_start', 'window_end', 'generated_at', 'snapshot_at'} or aware_time(context[key], key) != aware_time(expected, key):
                raise ValueError(f'顶层v2与context.{key}冲突，不能选择性采用')
        context[key] = expected
    raw['context'] = context
    return raw
