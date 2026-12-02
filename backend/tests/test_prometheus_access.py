from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, Session, create_engine

from app import models  # noqa: F401
from app.models.systems import MonitoredSystem, Service
from app.models.collectors import Collector
from app.services import prometheus_access as prom
from app.services.diagnostics import tool_providers
from app.services.descriptors.builder import system_to_descriptor
from app.services.collectors.exec import prepare_metric_command
from app.core.security import decrypt_sensitive_fields
from connectors.prometheus import bind_promql
from collector import ws_client


@pytest.fixture
def db(monkeypatch):
    engine = create_engine('sqlite://', poolclass=StaticPool, connect_args={'check_same_thread': False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(MonitoredSystem(id=1, org_id=1, name='H1', key='h1', local=False))
        session.add(Service(id=1, system_id=1, name='Prometheus', connector='http', config={'health_url': 'http://127.0.0.1:9090/-/ready'}))
        session.add(Service(id=2, system_id=1, name='MySQL', connector='tcp', config={'host': '127.0.0.1', 'port': 3306}))
        session.add(Collector(id=17, system_id=1, org_id=1, name='H1 collector', token_hash='fixture-only'))
        session.commit()
        yield session
    engine.dispose()


def found():
    return {'targets': [{'labels': {'instance': 'mysql-exporter:9104', 'job': 'mysql'}, 'health': 'up'}],
        'metrics': ['mysql_up', 'mysql_global_status_threads_connected', 'mysql_global_status_queries',
                    'mysql_global_status_uptime', 'windows_logical_disk_size_bytes', 'windows_logical_disk_free_bytes'],
        'series': {'mysql_up': [{'instance': 'mysql-exporter:9104', 'job': 'mysql'}],
            'windows_logical_disk_size_bytes': [{'instance': 'h1:9182', 'volume': 'D:'}]}, 'warnings': []}


def install(db, monkeypatch):
    monkeypatch.setattr(tool_providers, '_remote_command', lambda *_: lambda *_: {'ok': True, 'collector_id': 17, 'result': found()})
    assert prom.discover(db, 1, 1, 'owner')['status'] == 'discovered'
    return prom.bind(db, 1, 1, {'service': 'MySQL', 'mysql_labels': {'instance': 'mysql-exporter:9104', 'job': 'mysql'},
        'storage': {'kind': 'windows', 'labels': {'instance': 'h1:9182', 'volume': 'D:'},
                    'mapping_basis': '业务管理员确认D盘挂载数据库数据目录'}}, 'owner')


def test_discovery_and_explicit_binding_are_scoped(db, monkeypatch):
    binding = install(db, monkeypatch)
    assert binding['storage']['labels']['volume'] == 'D:'
    system = db.get(MonitoredSystem, 1)
    descriptor = system_to_descriptor(system, [db.get(Service, 1), db.get(Service, 2)])
    query = bind_promql(descriptor, 'mysql_global_status_threads_connected')
    assert 'instance="mysql-exporter:9104"' in query and 'job="mysql"' in query
    with pytest.raises(ValueError, match='范围'):
        bind_promql(descriptor, 'mysql_global_status_threads_connected{instance="other"}')
    with pytest.raises(LookupError):
        prom.status(db, 1, 99)
    with pytest.raises(ValueError):
        prom.bind(db, 1, 1, {'service': 'OtherSystemMySQL', 'mysql_labels': {'instance': 'mysql-exporter:9104'}}, 'owner')


def test_ambiguous_or_unproven_storage_is_rejected(db, monkeypatch):
    install(db, monkeypatch)
    with pytest.raises(ValueError):
        prom.bind(db, 1, 1, {'service': 'MySQL', 'mysql_labels': {'job': 'mysql'}}, 'owner')
    with pytest.raises(ValueError, match='映射'):
        prom.bind(db, 1, 1, {'service': 'MySQL', 'mysql_labels': {'instance': 'mysql-exporter:9104'},
            'storage': {'kind': 'windows', 'labels': {'instance': 'h1:9182', 'volume': 'D:'}}}, 'owner')


def test_address_change_or_stale_discovery_requires_reconfirmation(db, monkeypatch):
    install(db, monkeypatch)
    system = db.get(MonitoredSystem, 1)
    infra = decrypt_sensitive_fields(system.infra)
    infra['prometheus_discovery']['discovered_at'] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    system.infra = infra; db.add(system); db.commit()
    with pytest.raises(ValueError, match='30分钟'):
        prom.bind(db, 1, 1, {'service': 'MySQL', 'mysql_labels': {'instance': 'mysql-exporter:9104'}}, 'owner')
    service = db.get(Service, 1); service.config = {'health_url': 'http://other:9090/-/ready'}; db.add(service); db.commit()
    descriptor = system_to_descriptor(system, [service])
    with pytest.raises(ValueError, match='变化'):
        bind_promql(descriptor, 'mysql_up')


@pytest.mark.parametrize('value', ['0', 'NaN', 'Inf'])
def test_samples_keep_zero_but_reject_non_finite(db, monkeypatch, value):
    install(db, monkeypatch)
    calls = []
    def remote(cmd, args):
        calls.append(args['query'])
        return {'ok': True, 'result': [{'metric': {'instance': 'mysql-exporter:9104'}, 'value': [datetime.now(timezone.utc).timestamp(), value]}]}
    monkeypatch.setattr(tool_providers, '_remote_command', lambda *_: remote)
    response = prom.read_mysql(db, 1, 1, 'connections')
    sample = response['metrics']['connections']['connections']
    if value == '0':
        assert sample['status'] == 'available' and sample['value'] == 0
    else:
        assert sample['status'] == 'query_failed'
    assert 'instance="mysql-exporter:9104"' in calls[0]


def test_no_data_offline_and_datadir_are_not_zero(db, monkeypatch):
    install(db, monkeypatch)
    monkeypatch.setattr(tool_providers, '_remote_command', lambda *_: lambda *_: {'ok': True, 'result': []})
    assert prom.read_mysql(db, 1, 1, 'connections')['metrics']['connections']['connections']['status'] == 'no_matching_series'
    monkeypatch.setattr(tool_providers, '_remote_command', lambda *_: lambda *_: {'ok': False, 'result': 'collector offline'})
    assert prom.read_mysql(db, 1, 1, 'storage')['metrics']['storage']['storage_total']['status'] == 'collector_offline'
    assert prom.read_mysql(db, 1, 1, 'directory_size')['metrics']['directory_size']['status'] == 'not_collected'


def test_dispatch_boundary_rejects_old_collectors_unbound_raw_queries(db):
    system = db.get(MonitoredSystem, 1)
    with pytest.raises(ValueError, match='绑定'):
        prepare_metric_command(db, system, 'query_prometheus', {'service': 'Prometheus', 'query': 'mysql_up'})


def test_binding_pins_original_collector_even_if_another_is_online(db, monkeypatch):
    install(db, monkeypatch)
    # Use the real factory instead of the discovery fixture's fake callback.
    monkeypatch.undo()
    system = db.get(MonitoredSystem, 1)
    db.add(Collector(id=18, system_id=1, org_id=1, name='different machine', token_hash='other'))
    db.commit()
    monkeypatch.setattr(tool_providers, 'select_online_collector', lambda *_: db.get(Collector, 18))
    monkeypatch.setattr(tool_providers.manager, 'is_connected', lambda *_: True)
    calls = []
    def send(ident, cmd, args):
        calls.append(ident)
        if ident == 17:
            return {'ok': False, 'result': 'original collector offline'}
        pytest.fail('must not change to the other machine')
    monkeypatch.setattr(tool_providers.manager, 'send_command_sync', send)
    command = tool_providers._remote_command(db, system)
    response = command('query_prometheus', {'service': 'Prometheus', 'query': 'mysql_up'})
    assert not response['ok'] and calls == [17]


def test_collector_discovery_read_only_and_redacts_credentials(monkeypatch):
    descriptor = {'local': False, 'services': [{'name': 'Prometheus', 'connector': 'http', 'health_url': 'http://127.0.0.1:9090/-/ready'}]}
    calls = []
    def get(url, **kwargs):
        calls.append((url, kwargs))
        if url.endswith('/targets'):
            data = {'activeTargets': [{'labels': {'instance': 'a', 'auth_token': 'never-return'}, 'health': 'up'}]}
        elif url.endswith('/values'):
            data = ['mysql_up']
        else:
            data = {'result': [{'metric': {'instance': 'a', 'password': 'never-return'}}]}
        from types import SimpleNamespace
        return SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: {'status': 'success', 'data': data})
    monkeypatch.setattr(ws_client.requests, 'get', get)
    result = ws_client._handle_command('prometheus_discover', {'service': 'Prometheus'}, descriptor)
    assert result['ok']
    assert 'never-return' not in str(result)
    assert all(kwargs['allow_redirects'] is False for _, kwargs in calls)
    assert len(calls) == 3


def test_only_owner_can_confirm_binding_and_creation_cannot_inject_binding():
    from app.api.prometheus_access import require_binding_admin
    from app.schemas.systems import SystemCreate
    from fastapi import HTTPException
    from pydantic import ValidationError
    from types import SimpleNamespace
    for role in ['viewer', 'operator']:
        with pytest.raises(HTTPException) as error:
            require_binding_admin(SimpleNamespace(role=role))
        assert error.value.status_code == 403
    assert require_binding_admin(SimpleNamespace(role='owner')).role == 'owner'
    with pytest.raises(ValidationError):
        SystemCreate(key='new', name='New', infra={'prometheus_binding': {'collector_id': 17}})


def test_mysql_retarget_requires_rebinding_before_any_query(db, monkeypatch):
    install(db, monkeypatch)
    mysql = db.get(Service, 2)
    mysql.config = {'host': 'other-mysql', 'port': 3306}
    db.add(mysql); db.commit()
    def remote(*_):
        pytest.fail('retargeted MySQL must not use previous metric binding')
    monkeypatch.setattr(tool_providers, '_remote_command', lambda *_: remote)
    result = prom.read_mysql(db, 1, 1, 'connections')
    assert result['status'] == 'binding_required' and '配置已变化' in result['detail']
