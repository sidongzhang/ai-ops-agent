"""Direct platform contracts with a fake driver; no server65 connection is claimed."""
import io
import json
import ssl
from types import SimpleNamespace
from zipfile import ZipFile

import pymysql
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, Session, create_engine, select

from app import models  # noqa: F401
from app.api import business_mysql as api
from app.core.config import settings
from app.core.deps import get_current_user
from app.core.database import get_session
from app.core.security import hash_collector_key
from app.models.audit import AuditLog
from app.models.collectors import Collector
from app.models.systems import MonitoredSystem
from app.schemas.systems import SystemCreate
from app.services import business_mysql as service, mysql_readonly as reader
from app.services.collectors import docker_bundle
from app.services.collectors.exec import ALLOWED_COLLECTOR_COMMANDS
from app.services.descriptors.builder import system_to_descriptor
from app.services.diagnostics.tool_providers import _business_mysql_provider
from collector import ws_client
from mysql_source import parse_address
from mysql_sql import validate_sql

ADDRESS = 'jdbc:mysql://db.example.test:3306/algp'
CONNECTION = dict(jdbc_url=ADDRESS, username='fixture_ro', password='fixture-db-secret', tls_enabled=False)


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr(settings, 'encryption_key', Fernet.generate_key().decode())
    engine = create_engine('sqlite://', poolclass=StaticPool, connect_args={'check_same_thread': False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(MonitoredSystem(id=1, org_id=1, name='server65', key='server65', local=False))
        session.add(MonitoredSystem(id=2, org_id=1, name='local', key='local', local=True))
        session.add(MonitoredSystem(id=3, org_id=2, name='other org', key='other'))
        session.commit()
        yield session
    engine.dispose()


@pytest.fixture
def driver(monkeypatch):
    calls, opened = [], []
    class Cursor:
        description = [('value',)]
        sql = ''
        def execute(self, sql, params=None):
            calls.append((sql, params)); self.sql = sql
        def fetchmany(self, n):
            if self.sql.startswith('SHOW GLOBAL STATUS'):
                return [{'Variable_name': 'Threads_connected', 'Value': '14'},
                        {'Variable_name': 'Slow_queries', 'Value': '4'}]
            if self.sql.startswith('SHOW GLOBAL VARIABLES'):
                return [{'Variable_name': 'max_connections', 'Value': '151'},
                        {'Variable_name': 'slow_query_log', 'Value': 'OFF'}]
            if 'connection_ok' in self.sql:
                return [{'connection_ok': 1, 'database_name': 'algp', 'server_version': '8.0.fixture'}]
            if 'information_schema.TABLES' in self.sql:
                return [{'table_name': 't_trigger', 'table_type': 'BASE TABLE', 'comment': '触发事件'}]
            if 'information_schema.COLUMNS' in self.sql:
                return [{'column_name': 'trig_id', 'column_type': 'bigint', 'comment': '事件编号'}]
            return [{'n': 12}]
        def close(self): pass
    class Conn:
        closed = False
        def cursor(self): return Cursor()
        def close(self): self.closed = True
    def connect(config):
        conn = Conn(); opened.append((dict(config), conn)); return conn
    monkeypatch.setattr(reader, 'connect', connect)
    return SimpleNamespace(calls=calls, opened=opened)


def configure(db, **changes):
    return service.configure(db, 1, 1, service.Binding(**{**CONNECTION, **changes}), 'owner')


def ready(db, driver):
    configure(db)
    assert service.test_connection(db, 1, 1, 'owner')['ok']
    return db.get(MonitoredSystem, 1)


@pytest.mark.parametrize('sql', [
    'UPDATE t_trigger SET ra=0', 'DELETE FROM t_trigger', 'DROP TABLE t_trigger',
    'CALL do_work()', 'SELECT 1; SELECT 2', 'SELECT SLEEP(10)', 'SELECT BENCHMARK(9999, 1)',
    "SELECT LOAD_FILE('/etc/passwd')", "SELECT * FROM t_trigger INTO OUTFILE '/tmp/a'",
    'SELECT * FROM t_trigger FOR UPDATE', 'SELECT * FROM mysql.user',
    'SELECT * FROM t_trigger WHERE id=1 AND SLEEP(10)=0',
    "SELECT * FROM t_trigger WHERE id=1 OR LOAD_FILE('/etc/passwd') IS NOT NULL",
    'SELECT * FROM information_schema.TABLES', 'SELECT @@version',
    'SELECT /*!50000 SLEEP(10) */ 1', 'SELECT algp.abs(1)',
    'WITH x AS (DELETE FROM t_trigger) SELECT * FROM x',
    'WITH RECURSIVE x AS (SELECT 1) SELECT * FROM x',
    'SELECT * FROM t_trigger LIMIT -1', 'SELECT * FROM t_trigger LIMIT 1 OFFSET 10001',
])
def test_guard_denies_writes_cross_database_and_side_effects(sql):
    with pytest.raises(ValueError): validate_sql(sql, 'algp', 100)


def test_guard_accepts_joins_counts_dates_and_caps():
    sql = validate_sql('SELECT COUNT(*) AS n FROM algp.general_run_tcat r JOIN algp.t_trigger t ON r.t_cat_id=t.trig_id', 'algp', 100)
    assert 'COUNT(*)' in sql and sql.endswith('LIMIT 101')
    assert validate_sql('SELECT trig_id FROM t_trigger LIMIT 10', 'algp', 100).endswith('LIMIT 10')
    assert validate_sql('SELECT trig_id FROM t_trigger LIMIT 10000', 'algp', 100).endswith('LIMIT 101')
    assert 'DATE(' in validate_sql('SELECT DATE(trig_date), COUNT(*) FROM t_trigger GROUP BY DATE(trig_date)', 'algp', 100)


def test_save_encrypts_secrets_but_does_not_enable_query(db):
    result = configure(db)
    assert result['configured'] and not result['ready'] and result['has_password']
    stored = db.get(MonitoredSystem, 1).infra['database_connection']
    assert stored['password'].startswith('enc:')
    assert 'fixture-db-secret' not in json.dumps(result) and 'password' not in result
    with pytest.raises(ValueError, match='测试'): service.binding_for(db.get(MonitoredSystem, 1))
    assert 'fixture-db-secret' not in str([row.model_dump() for row in db.exec(select(AuditLog)).all()])


def test_preserve_password_and_require_encryption(db, monkeypatch):
    configure(db)
    service.configure(db, 1, 1, service.Binding(jdbc_url=ADDRESS, username='changed', tls_enabled=False), 'owner')
    assert service._config(db.get(MonitoredSystem, 1))['password'] == 'fixture-db-secret'
    monkeypatch.setattr(settings, 'encryption_key', '')
    with pytest.raises(ValueError, match='ENCRYPTION_KEY'): configure(db)


def test_direct_query_ignores_collector_and_is_system_scoped(db, driver, monkeypatch):
    ready(db, driver)
    from app.services.realtime.websocket import manager
    monkeypatch.setattr(manager, 'send_command_sync', lambda *_a, **_k: pytest.fail('collector called'))
    monkeypatch.setattr(manager, 'is_connected', lambda *_a: pytest.fail('collector consulted'))
    result = service.query(db, 1, 1, service.Query(operation='query', sql='SELECT COUNT(*) AS n FROM t_trigger'), 'user')
    assert result['rows'] == [{'n': 12}] and result['execution_location'] == 'platform'
    assert driver.opened[-1][0]['jdbc_url'] == ADDRESS and driver.opened[-1][1].closed
    with pytest.raises(LookupError): service.query(db, 1, 99, service.Query(), 'other-org')
    with pytest.raises(ValueError): service.query(db, 2, 1, service.Query(), 'other-system')
    assert 'query_business_mysql' not in ALLOWED_COLLECTOR_COMMANDS
    assert not ws_client._handle_command('query_business_mysql', {}, {})['ok']


def test_failed_test_invalidates_connection_without_leaking_driver_error(db, driver, monkeypatch):
    ready(db, driver)
    def fail(_): raise pymysql.OperationalError(1045, 'fixture-db-secret private details')
    monkeypatch.setattr(reader, 'connect', fail)
    result = service.test_connection(db, 1, 1, 'owner')
    assert not result['ok'] and '认证失败' in result['detail']
    assert 'fixture-db-secret' not in json.dumps(result)
    assert not service.status(db, 1, 1)['ready']
    assert _business_mysql_provider(db.get(MonitoredSystem, 1), 1, 'agent') is None
    with pytest.raises(ValueError, match='测试'): service.query(db, 1, 1, service.Query(), 'agent')


def test_configuration_change_discards_inflight_result(db, driver, monkeypatch):
    ready(db, driver)
    original = reader.execute
    def changed(config, body, **kwargs):
        result = original(config, body, **kwargs); configure(db, username='new_ro'); return result
    monkeypatch.setattr(reader, 'execute', changed)
    with pytest.raises(ValueError, match='旧连接结果'): service.query(db, 1, 1, service.Query(), 'user')
    assert not service.status(db, 1, 1)['ready']


def test_local_system_can_use_direct_database(db, driver):
    service.configure(db, 2, 1, service.Binding(**CONNECTION), 'owner')
    assert service.test_connection(db, 2, 1, 'owner')['ok']
    assert service.query(db, 2, 1, service.Query(), 'user')['system_id'] == 2


def test_private_keys_and_credentials_never_reach_descriptor(db):
    configure(db, client_cert_pem='public certificate', client_private_key='fixture-private-key')
    system = db.get(MonitoredSystem, 1)
    assert 'database_connection' not in system_to_descriptor(system, [])['infra']
    public = service.status(db, 1, 1)
    assert public['has_client_private_key']
    assert 'client_private_key' not in public and 'fixture-private-key' not in json.dumps(public)
    with pytest.raises(ValueError): SystemCreate(key='bad', name='bad', infra={'database_connection': {'last_test': {'ok': True}}})


def test_metadata_scope_readonly_transaction_and_sql_before_connect(db, driver):
    ready(db, driver)
    result = service.query(db, 1, 1, service.Query(operation='schema', table='t_trigger', offset=100), 'user')
    assert result['rows'][0]['column_name'] == 'trig_id'
    assert driver.calls[-1][1] == ('algp', 't_trigger', 101, 100)
    assert any(sql == 'START TRANSACTION READ ONLY' for sql, _ in driver.calls)
    assert any(sql == 'SET SESSION MAX_EXECUTION_TIME=5000' for sql, _ in driver.calls)
    assert all(conn.closed for _, conn in driver.opened)
    before = len(driver.opened)
    with pytest.raises(ValueError): service.query(db, 1, 1, service.Query(operation='query', sql='SELECT * FROM mysql.user'), 'user')
    assert len(driver.opened) == before


def test_result_bounds_and_slot_release(db, driver, monkeypatch):
    ready(db, driver)
    config = service._config(db.get(MonitoredSystem, 1)); conn = reader.connect(config); cursor = conn.cursor()
    cursor.fetchmany = lambda n: [{'blob': b'abc', 'text': 'x' * 4000}] * n
    conn.cursor = lambda: cursor
    monkeypatch.setattr(reader, 'connect', lambda _: conn)
    result = reader.execute(config, service.Query())
    assert result['truncated'] and result['returned_count'] < 100
    assert len(result['rows'][0]['text']) == 2000 and result['rows'][0]['blob']['omitted'] == 'binary'
    assert conn.closed and reader._SLOTS.acquire(blocking=False)
    reader._SLOTS.release()


def test_tls_verifies_certificate_without_fallback(monkeypatch):
    captured = {}; context = ssl.create_default_context()
    monkeypatch.setattr(reader.ssl, 'create_default_context', lambda **_: context)
    def connect(**kwargs):
        captured.update(kwargs); return SimpleNamespace(_sock=object(), close=lambda: None)
    monkeypatch.setattr(pymysql, 'connect', connect)
    with pytest.raises(ValueError, match='TLS'): reader.connect({**CONNECTION, 'tls_enabled': True})
    assert captured['ssl'].check_hostname and captured['ssl'].verify_mode == ssl.CERT_REQUIRED
    assert captured['ssl_disabled'] is False and captured['local_infile'] is False
    assert captured['password'] == CONNECTION['password']


def test_api_roles_and_complete_save_test_query_flow(db, driver):
    app = FastAPI(); app.include_router(api.router)
    app.dependency_overrides[get_session] = lambda: db
    def identity(role, org=1):
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(org_id=org, id=1, role=role)
    client = TestClient(app)
    identity('operator')
    assert client.put('/systems/1/business-mysql', json=CONNECTION).status_code == 403
    identity('owner')
    saved = client.put('/systems/1/business-mysql', json=CONNECTION)
    assert saved.status_code == 200 and not saved.json()['ready']
    assert client.post('/systems/1/business-mysql/query', json={}).status_code == 422
    assert client.post('/systems/1/business-mysql/test').json()['ok']
    identity('operator')
    assert client.post('/systems/1/business-mysql/query', json={}).status_code == 200
    identity('viewer')
    assert client.get('/systems/1/business-mysql').json()['has_password']
    assert client.post('/systems/1/business-mysql/query', json={}).status_code == 403
    assert client.post('/systems/1/business-mysql/test').status_code == 403
    identity('owner', 2)
    assert client.get('/systems/1/business-mysql').status_code == 404
    identity('owner')
    assert client.delete('/systems/1/business-mysql').status_code == 200
    assert not client.get('/systems/1/business-mysql').json()['configured']


def test_agent_provider_uses_platform_connection(db, driver, monkeypatch):
    ready(db, driver)
    import app.core.database
    monkeypatch.setattr(app.core.database, 'engine', db.get_bind())
    provider = _business_mysql_provider(db.get(MonitoredSystem, 1), 1, 'agent')
    output = provider(operation='tables')
    assert 't_trigger' in output and 'fixture-db-secret' not in output
    assert json.loads(output)['execution_location'] == 'platform'


def test_monitor_bundle_has_no_database_credentials(db):
    configure(db)
    db.add(Collector(id=17, system_id=1, org_id=1, name='monitor', token_hash=hash_collector_key('fixture-key'))); db.commit()
    with ZipFile(io.BytesIO(docker_bundle.build(db, 1, 17, 1, 'fixture-key', 'https://ops.example.org'))) as bundle:
        assert bundle.read('secrets/collector_key').decode().strip() == 'fixture-key'
        assert 'mysql-profile.json' not in bundle.namelist() and 'secrets/mysql_password' not in bundle.namelist()
        assert all(b'fixture-db-secret' not in bundle.read(name) for name in bundle.namelist())


@pytest.mark.parametrize('url', ['jdbc:mysql://user:pw@host/algp', 'jdbc:mysql://host/mysql?sslMode=DISABLED', 'http://host/algp', 'jdbc:mysql://host:99999/algp'])
def test_address_rejects_embedded_credentials_or_driver_overrides(url):
    with pytest.raises(ValueError): parse_address(url)


def test_live_connection_operation_is_fixed_readonly_and_contains_no_secrets(db, driver):
    ready(db, driver)
    result = service.query(db, 1, 1, service.Query(operation='connection'), 'owner')
    assert result['rows'][0]['connection_ok'] == 1
    assert result['rows'][0]['database_name'] == 'algp'
    assert result['execution_location'] == 'platform'
    assert result['operation'] == 'connection'
    assert 'fixture-db-secret' not in json.dumps(result)
    assert driver.calls[-1][0] == 'SELECT 1 AS connection_ok, DATABASE() AS database_name, VERSION() AS server_version'


@pytest.mark.parametrize('where', [
    "trig_date >= '2026-11-27 00:00:00' AND trig_date < '2026-12-04 00:00:00'",
    "(type='GBM' OR type='GECAM') AND trig_date >= '2026-11-27 00:00:00'",
])
def test_guard_accepts_bounded_event_counts_and_boolean_filters(where):
    sql = validate_sql('SELECT COUNT(*) AS count FROM t_trigger WHERE ' + where, 'algp', 100)
    assert 'WHERE' in sql and 'AND' in sql and sql.endswith('LIMIT 101')


def test_server_status_is_fixed_audited_readonly_and_ignores_arbitrary_sql(db, driver):
    ready(db, driver)
    before = len(driver.calls)
    result = service.query(db, 1, 1, service.Query(operation='status', sql='SHOW ALL SECRETS'), 'owner')
    assert result['operation'] == 'status'
    rows = {r['name']: r['value'] for r in result['rows']}
    assert rows['Threads_connected'] == '14'
    assert rows['max_connections'] == '151'
    assert rows['slow_query_log'] == 'OFF' and rows['Slow_queries'] == '4'
    calls = [sql for sql, _ in driver.calls[before:]]
    assert 'START TRANSACTION READ ONLY' in calls
    assert calls[-2:] == [reader._STATUS_SQL, reader._VARIABLES_SQL]
    assert not any('SECRETS' in sql for sql in calls)
    assert 'fixture-db-secret' not in json.dumps(result)
    assert '累计' in result['note'] and 'QPS' in result['note']
    assert driver.opened[-1][1].closed
    assert db.exec(select(AuditLog).where(AuditLog.event_type=='database_connection.queried')).all()


def test_status_permission_failure_is_not_an_empty_or_zero_result(db, driver, monkeypatch):
    ready(db, driver)
    def denied(cursor):
        raise pymysql.err.OperationalError(1142, 'permission denied')
    monkeypatch.setattr(reader, 'read_server_status', denied)
    with pytest.raises(ValueError, match='权限'):
        service.query(db, 1, 1, service.Query(operation='status'), 'owner')
    assert driver.opened[-1][1].closed
    entries = db.exec(select(AuditLog).where(AuditLog.event_type=='database_connection.queried')).all()
    assert entries[-1].status == 'failed'


def test_table_discovery_filters_names_with_bound_literal_keyword(db, driver):
    ready(db, driver)
    keyword = "trigger_!%' OR 1=1"
    result = service.query(db, 1, 1, service.Query(operation='tables', table=keyword), 'owner')
    sql, params = driver.calls[-1]
    assert "TABLE_SCHEMA=%s AND TABLE_NAME LIKE %s ESCAPE '!'" in sql
    assert keyword not in sql and params == ('algp', "%trigger!_!!!%' OR 1=1%", 101, 0)
    assert result['rows'][0]['table_name'] == 't_trigger'
