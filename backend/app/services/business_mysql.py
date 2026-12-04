"""One encrypted, tested platform MySQL connection per monitored system."""
import hashlib
import json
from datetime import datetime, timezone
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlmodel import Session

from app.core.config import settings
from app.core.security import decrypt_sensitive_fields, encrypt_sensitive_fields
from app.core.shared_path import ensure_shared_path
from app.services import mysql_readonly
from app.services.audit import record_audit_event
from app.services.systems.access import require_system

ensure_shared_path()
from mysql_source import parse_address  # noqa: E402

_KEY = 'database_connection'
_SECRET_FIELDS = ('password', 'client_private_key')


class Binding(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    enabled: bool = True
    jdbc_url: str = Field(min_length=1, max_length=512)
    username: str = Field(min_length=1, max_length=128)
    password: SecretStr | None = None
    tls_enabled: bool = True
    ca_pem: str = Field(default='', max_length=65536)
    client_cert_pem: str = Field(default='', max_length=65536)
    client_private_key: SecretStr | None = None
    clear_client_certificate: bool = False


class Query(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    operation: Literal['connection', 'status', 'tables', 'schema', 'query'] = 'tables'
    table: str = Field(default='', max_length=128)
    sql: str = Field(default='', max_length=12000)
    offset: int = Field(default=0, ge=0, le=10000)


def _config(system):
    raw = (getattr(system, 'infra', {}) or {}).get(_KEY) or {}
    if not raw or raw.get('mode') != 'platform':
        raise ValueError('请先在此系统的配置页添加数据库连接')
    try:
        return decrypt_sensitive_fields(raw)
    except Exception:
        raise ValueError('无法解密数据库连接，请检查平台凭据加密配置') from None


def binding_for(system):
    config = _config(system)
    if not config.get('enabled'):
        raise ValueError('此系统的数据库连接已停用')
    tested = config.get('last_test') or {}
    if not tested.get('ok') or tested.get('revision') != config.get('revision'):
        raise ValueError('请先在此系统的配置页测试数据库连接，测试成功后才能查询')
    return config


def status(session, system_id, org_id):
    system = require_system(session, system_id, org_id)
    raw = (system.infra or {}).get(_KEY) or {}
    if not raw or raw.get('mode') != 'platform':
        return {'configured': False, 'ready': False}
    result = {key: raw.get(key) for key in ('jdbc_url', 'username', 'enabled', 'tls_enabled',
                                          'ca_pem', 'client_cert_pem', 'revision', 'last_test')}
    tested = raw.get('last_test') or {}
    return {**result, 'configured': True, 'mode': 'platform', 'has_password': bool(raw.get('password')),
            'has_client_private_key': bool(raw.get('client_private_key')),
            'ready': bool(raw.get('enabled') and tested.get('ok') and tested.get('revision') == raw.get('revision'))}


def configure(session, system_id, org_id, body, actor_id):
    system = require_system(session, system_id, org_id)
    target = parse_address(body.jdbc_url)
    if target['database'].lower() in {'mysql', 'sys', 'information_schema', 'performance_schema'}:
        raise ValueError('请选择已授权的业务库，不使用MySQL系统库')
    if not settings.encryption_key:
        raise ValueError('平台尚未配置 ENCRYPTION_KEY，无法加密保存数据库凭据')
    session.refresh(system, with_for_update=True)
    old = _config(system) if (system.infra or {}).get(_KEY) else {}
    config = body.model_dump(exclude=set(_SECRET_FIELDS) | {'clear_client_certificate'})
    for name in _SECRET_FIELDS:
        incoming = getattr(body, name)
        config[name] = incoming.get_secret_value() if incoming is not None else old.get(name, '')
        if len(config[name]) > 65536:
            raise ValueError('凭据内容过长')
    if not config['password']:
        raise ValueError('首次配置请填写数据库只读账号的密码；修改时留空可保留已保存密码')
    if body.clear_client_certificate:
        config['client_cert_pem'] = ''
        config['client_private_key'] = ''
    if bool(config.get('client_cert_pem')) != bool(config.get('client_private_key')):
        raise ValueError('启用双向TLS时，客户端证书和私钥必须同时提供')
    config.update(mode='platform', revision=uuid4().hex, last_test=None)
    system.infra = {**(system.infra or {}), _KEY: encrypt_sensitive_fields(config)}
    session.add(system)
    record_audit_event(session, org_id=org_id, system_id=system_id, actor_type='user', actor_id=actor_id,
        event_type='database_connection.configured', target_type='system', target_id=system_id,
        input={'enabled': body.enabled, 'database': target['database'], 'tls_enabled': body.tls_enabled})
    session.commit()
    return status(session, system_id, org_id)


def remove(session, system_id, org_id, actor_id):
    system = require_system(session, system_id, org_id)
    session.refresh(system, with_for_update=True)
    system.infra = {key: value for key, value in (system.infra or {}).items() if key != _KEY}
    session.add(system)
    record_audit_event(session, org_id=org_id, system_id=system_id, actor_type='user', actor_id=actor_id,
        event_type='database_connection.removed', target_type='system', target_id=system_id)
    session.commit()
    return {'configured': False, 'ready': False}


def _fresh(session, system, revision):
    session.refresh(system, with_for_update=True)
    current = _config(system)
    if current.get('revision') != revision:
        raise ValueError('数据库连接已修改，请重新测试或查询；本次旧连接结果已丢弃')
    return current


def test_connection(session, system_id, org_id, actor_id):
    system = require_system(session, system_id, org_id)
    config = _config(system)
    try:
        result = mysql_readonly.execute(config, Query(), testing=True)
        row = (result.get('rows') or [{}])[0]
        if row.get('connection_ok') != 1 or row.get('database_name') != parse_address(config['jdbc_url'])['database']:
            raise ValueError('连接测试未确认预期业务库，请核对地址与库名')
        result = {'ok': True, 'database': result['database'],
                  'server_version': row.get('server_version'),
                  'tested_at': result['queried_at'], 'detail': '平台已成功连接数据库并执行只读查询'}
    except ValueError as exc:
        result = {'ok': False, 'tested_at': datetime.now(timezone.utc).isoformat(), 'detail': str(exc)}
    current = _fresh(session, system, config['revision'])
    current['last_test'] = {**result, 'revision': config['revision']}
    system.infra = {**system.infra, _KEY: encrypt_sensitive_fields(current)}
    session.add(system)
    record_audit_event(session, org_id=org_id, system_id=system_id, actor_type='user', actor_id=actor_id,
        event_type='database_connection.tested', target_type='system', target_id=system_id,
        status='success' if result['ok'] else 'failed', output={'ok': result['ok']})
    session.commit()
    return {**result, 'ready': bool(current.get('enabled') and result['ok'])}


def query(session, system_id, org_id, body, actor_id):
    system = require_system(session, system_id, org_id)
    config = binding_for(system)
    error = None
    try:
        result = mysql_readonly.execute(config, body)
    except ValueError as exc:
        error = str(exc)
        result = {}
    current = _fresh(session, system, config['revision'])
    if not current.get('enabled') or not (current.get('last_test') or {}).get('ok'):
        raise ValueError('数据库连接已停用或最近测试失败，本次结果已丢弃')
    record_audit_event(session, org_id=org_id, system_id=system_id, actor_type='user', actor_id=actor_id,
        event_type='database_connection.queried', target_type='system', target_id=system_id,
        status='failed' if error else 'success',
        input={'operation': body.operation, 'query_hash': hashlib.sha256(body.sql.encode()).hexdigest()},
        output={'returned_count': result.get('returned_count'), 'truncated': result.get('truncated')}, commit=True)
    if error:
        raise ValueError(error)
    return {**result, 'system_id': system_id, 'connection_revision': config['revision']}


def provider(system_id, org_id, actor_id):
    def execute(**kwargs):
        from app.core.database import engine
        try:
            with Session(engine) as session:
                result = query(session, system_id, org_id, Query(**kwargs), actor_id)
            return json.dumps(result, ensure_ascii=False, default=str)
        except (ValueError, LookupError) as exc:
            return f'业务数据库查询失败：{exc}；未取得数据不代表为0'
        except Exception:
            return '业务数据库查询失败：请检查平台数据库连接配置；未取得数据不代表为0'
    return execute
