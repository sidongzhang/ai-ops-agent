"""System-scoped resource reads. Reuses Collector 0.3.5; no new remote command.

An SSE read has a 30s wait budget. A native command may still finish later;
its system lock and process slot remain held until that actual future settles.
"""
import json
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import datetime, timezone
from uuid import uuid4

from redis import Redis

from app.core.config import settings
from app.core.security import decrypt_sensitive_fields, encrypt_sensitive_fields
from app.models.collectors import Collector
from app.repositories.systems import list_enabled_services_for_system
from app.services.audit import record_audit_event
from app.services.descriptors.builder import system_to_descriptor
from app.services.diagnostics.session import session as db_session
from app.services.systems.service import require_system
from app.services import prometheus_catalog as catalog
from app.services.resource_rules import VERSION, METRICS, ALL_METRICS, digest, identify, render, normalized
from prometheus_catalog import metric_scope, endpoint_identity, target_labels

DEADLINE = 30
CACHE_SECONDS = 15
_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix='resource-read')
_SLOTS = threading.BoundedSemaphore(2)


def redis_client():
    return Redis.from_url(settings.celery_broker_url, socket_timeout=.5, socket_connect_timeout=.5, decode_responses=True)


def stamp():
    return datetime.now(timezone.utc).isoformat()


def context(db, system_id, org_id):
    system = require_system(db, system_id, org_id)
    from app.services import prometheus_connection as direct
    platform = direct.is_platform(system)
    if system.local and not platform:
        raise ValueError('本资源适配面向外部采集器，本机监控保持原流程')
    services = list_enabled_services_for_system(db, system_id)
    desc = direct.descriptor_for(system, services) if platform else system_to_descriptor(system, services)
    targets = metric_scope(desc)
    scope = desc['infra']['prometheus_scope']
    collector = db.get(Collector, scope['collector_id']) if scope.get('collector_id') else None
    if not platform and (not collector or collector.org_id != org_id or collector.system_id != system_id):
        raise ValueError('原采集器身份失效，不切换到其他机器')
    source = digest([org_id, system_id, scope, endpoint_identity(desc)])
    rows = [{'id': s.id, 'name': s.name, 'identity': digest([s.name, s.connector, s.config])} for s in services]
    mappings = decrypt_sensitive_fields(system.infra or {}).get('resource_mappings') or {}
    return {'system_id': system_id, 'org_id': org_id, 'collector_id': collector.id if collector else None, 'mode': 'platform' if platform else 'collector', 'targets': targets,
        'source_identity': source, 'services': rows, 'mappings': mappings,
        'fingerprint': digest([source, VERSION, rows, mappings])}


def load_context(system_id, org_id):
    with db_session() as db:
        return context(db, system_id, org_id)


def remote_query(ctx, args):
    with db_session() as db:
        fresh = context(db, ctx['system_id'], ctx['org_id'])
        if fresh['fingerprint'] != ctx['fingerprint']:
            return {'status': 'configuration_changed', 'detail': '范围或资源配置已变化，请重新读取'}
        return catalog.query(db, ctx['system_id'], ctx['org_id'], **args)


def validate_options(service='', metric='overview', hours=0):
    if not isinstance(service, str) or len(service) > 128 or metric not in {*METRICS, 'overview'} or type(hours) is not int or hours not in (0, 1, 6, 24):
        raise ValueError('资源查询参数无效；趋势仅支持1/6/24小时')


def plan(ctx, service, metric):
    # Known label profile only. An unknown exporter stays in the raw directory;
    # arbitrary similarity never establishes a resource-to-service mapping.
    targets = [t for t in ctx['targets'] if t['job'] == 'algp-local-resources']
    requested = ALL_METRICS if metric == 'overview' else METRICS[metric]
    if not service:
        return [(t, name, {}) for t in targets for name in requested], None
    candidates = []
    from app.services.resource_rules import ALIASES
    for target in targets:
        ids = {'local-resource-host', *ALIASES, *(m.get('target_id') for m in ctx['mappings'].values() if m.get('target') == target)}
        for rid in ids:
            if not rid:
                continue
            identity = identify(ctx, target, rid)
            if identity['mapping_status'] in {'host', 'matched', 'confirmed'} and (
                normalized(service) == normalized(identity['name']) or (service in ('主机', 'host') and identity['mapping_status'] == 'host')):
                candidates.append((target, rid, identity))
    if len(candidates) != 1:
        return [], {'status': 'mapping_required', 'detail': '服务不存在、对应关系未确认或多个实例匹配；请指定并确认资源，不进行全面猜查'}
    target, rid, _ = candidates[0]
    return [(target, name, {'target_id': rid}) for name in requested], None


def stream(ctx, *, service='', metric='overview', hours=0, refresh=False, cancelled=None):
    validate_options(service, metric, hours)
    request_id = uuid4().hex
    began = time.monotonic()
    jobs, error = plan(ctx, service, metric)
    state = {'request_id': request_id, 'status': 'reading', 'source': {'system_id': ctx['system_id'], 'collector_id': ctx['collector_id'],
        'adapter_version': VERSION}, 'resources': [], 'checks': [], 'pending': len(jobs), 'started_at': stamp(),
        'services': [{'id': s['id'], 'name': s['name']} for s in ctx['services']], 'window_hours': hours,
        'note': '资源观测不是完整业务健康结论。磁盘为主机卷观测，不等于MySQL数据目录；来源未声明口径时不猜单位。'}
    if error or not jobs:
        yield {**state, **(error or {'status': 'unsupported_profile', 'detail': '当前授权目标没有首版已适配的资源标签来源；仍可使用高级指标目录'}), 'pending': 0}
        return
    if not _SLOTS.acquire(blocking=False):
        yield {**state, 'status': 'busy', 'detail': '资源查询正在收尾，请稍后手动刷新；未排队或重复执行'}
        return
    client = None; token = uuid4().hex; future = None; locked = False
    lock = f'aiops:resources:lock:{ctx["org_id"]}:{ctx["system_id"]}'
    def release(_=None):
        try:
            if locked:
                client.eval("if redis.call('get',KEYS[1]) == ARGV[1] then return redis.call('del',KEYS[1]) else return 0 end", 1, lock, token)
        except Exception:
            pass  # TTL expires; never delete a newer reader's lock.
        finally:
            _SLOTS.release()
    try:
        client = redis_client()
        locked = bool(client.set(lock, token, nx=True, ex=120))
        if not locked:
            yield {**state, 'status': 'busy', 'detail': '同一系统已有资源查询，请等待当前读取结束；不叠加请求'}
            return
        yield dict(state)
        results = []
        # Prometheus serializes evaluation times to milliseconds. Whole seconds
        # avoid a first point rounding below the requested fractional boundary
        # in the existing 0.3.5 collector's strict range validation.
        end = int(time.time()); start = end - hours * 3600
        step = max(60, math.ceil((hours * 3600) / 299)) if hours else None
        state['step_seconds'] = step
        if hours: state['window'] = {'start': start, 'end': end}
        for index, (target, name, labels) in enumerate(jobs):
            if cancelled and cancelled():
                state.update(status='cancelled', detail='已停止等待；底层只读请求仍受原超时约束')
                break
            remaining = DEADLINE - (time.monotonic() - began)
            if remaining <= 0:
                state.update(status='partial', detail='30秒等待已结束，未完成项本次未取得；不补零、不自动重试')
                break
            if load_context(ctx['system_id'], ctx['org_id'])['fingerprint'] != ctx['fingerprint']:
                state.update(status='partial', detail='配置已变化，停止使用旧范围的数据，请重新读取')
                break
            args = {'action': 'read', 'metric': name, 'target': target, 'labels': labels, 'operation': 'range' if hours else 'instant'}
            if hours: args.update(start=start, end=end, step_seconds=step)
            cache_key = 'aiops:resources:value:' + digest([ctx['fingerprint'], args])
            cached = None if refresh or hours else client.get(cache_key)
            entry = json.loads(cached) if cached else None
            if entry and time.time() - entry['read_unix'] >= CACHE_SECONDS: entry = None
            if entry:
                entry['cached'] = True
            else:
                future = _POOL.submit(remote_query, ctx, args)
                try:
                    result = future.result(timeout=remaining)
                except FutureTimeout:
                    state.update(status='partial', detail='30秒等待已结束，底层请求可能仍在收尾；不重试、不采用迟到结果')
                    break
                entry = {'metric': name, 'target': target, 'result': result, 'read_at': stamp(), 'read_unix': time.time(), 'cached': False}
                if load_context(ctx['system_id'], ctx['org_id'])['fingerprint'] != ctx['fingerprint']:
                    state.update(status='partial', detail='配置已变化，迟到结果未采用，请重新读取')
                    break
                valid = result.get('status') == 'samples_available' and all(
                    x.get('status') == 'current' for row in result.get('rows', []) for x in row.get('samples', []))
                if valid and not hours and result.get('rows'):
                    client.set(cache_key, json.dumps(entry, ensure_ascii=False), ex=CACHE_SECONDS)
            results.append(entry)
            state['resources'], state['checks'] = render(results, ctx)
            state['pending'] = len(jobs) - index - 1
            yield dict(state)
            if entry['result'].get('status') in {'collector_offline', 'configuration_changed', 'collector_upgrade_required', 'query_failed'}:
                state.update(status='partial', detail='连接或配置异常，停止新增查询；已取得部分保留，不自动重试')
                break
        else:
            state['status'] = 'complete'
            if not state['resources']:
                state.update(status='no_samples', detail='本次范围没有返回可用的适配资源序列；不代表资源值为0或业务正常，可查看取数明细')
        if state['status'] == 'reading': state['status'] = 'partial'
        state['finished_at'] = stamp()
        yield dict(state)
    except Exception:
        yield {**state, 'status': 'unavailable', 'detail': '资源查询或缓存服务不可用，未回退到本机或其他采集器；已有项保留'}
    finally:
        if future is not None and not future.done(): future.add_done_callback(release)
        else: release()


def read(system_id, org_id, **options):
    ctx = load_context(system_id, org_id)
    last = None
    for item in stream(ctx, **options): last = item
    return last


def confirm_mapping(db, system_id, org_id, body, actor_id):
    ctx = context(db, system_id, org_id)
    target = target_labels(body['target'])
    if target not in ctx['targets']:
        raise ValueError('目标不属于已确认范围')
    rid = body['target_id']
    if rid == 'local-resource-host':
        raise ValueError('主机资源不能映射成业务服务或MySQL数据目录')
    service = next((s for s in ctx['services'] if s['id'] == body['service_id']), None)
    if not service or not rid or len(rid) > 128 or not body['basis'].strip():
        raise ValueError('请选择本系统服务并填写资源对应依据')
    observation = catalog.query(db, system_id, org_id, action='read', metric='algp_resource_running', target=target, labels={'target_id': rid})
    if observation.get('status') != 'samples_available' or len(observation.get('rows', [])) != 1:
        raise ValueError('当前来源不能唯一确认该资源，请重新读取')
    from app.services.resource_rules import resource_key
    system = require_system(db, system_id, org_id)
    infra = decrypt_sensitive_fields(system.infra or {})
    records = dict(infra.get('resource_mappings') or {})
    records[resource_key(target, rid)] = {'target': target, 'target_id': rid, 'service_id': service['id'],
        'service_identity': service['identity'], 'source_identity': ctx['source_identity'], 'basis': body['basis'].strip()[:1000],
        'confirmed_by': actor_id, 'confirmed_at': stamp(), 'version': VERSION}
    infra['resource_mappings'] = records; system.infra = encrypt_sensitive_fields(infra); db.add(system)
    record_audit_event(db, org_id=org_id, system_id=system_id, actor_type='user', actor_id=actor_id,
        event_type='resources.mapping_confirmed', target_type='system', target_id=system_id,
        output={'target': target, 'target_id': rid, 'service_id': service['id']})
    db.commit()
    return {'status': 'saved', 'detail': '映射已保存；旧缓存自动失效，不授予任何重启权限'}
