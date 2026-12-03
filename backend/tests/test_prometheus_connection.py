"""Platform API connection contracts; fixtures do not claim customer connectivity."""
import json
import socket
import time
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, Session, create_engine

from app import models  # noqa: F401
from app.api import prometheus_connection as api
from app.core.config import settings
from app.core.database import get_session
from app.core.deps import get_current_user
from app.models.systems import MonitoredSystem
from app.services import prometheus_connection as direct, prometheus_catalog as catalog
from app.services import prometheus_http as http
from app.services.descriptors.builder import system_to_descriptor
from prometheus_catalog import metric_scope

TARGET = {'job': 'mysql', 'instance': 'db:9104'}
OTHER = {'job': 'node', 'instance': 'host:9100'}


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr(settings, 'encryption_key', Fernet.generate_key().decode())
    engine = create_engine('sqlite://', poolclass=StaticPool, connect_args={'check_same_thread': False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(MonitoredSystem(id=1, org_id=1, key='direct', name='direct', local=False))
        session.add(MonitoredSystem(id=2, org_id=2, key='other', name='other', local=False))
        session.commit()
        yield session
    engine.dispose()


@pytest.fixture
def network(monkeypatch):
    calls = []

    def read(self, url, path, params=None):
        calls.append((url, path, params))
        if path == 'targets':
            return {'activeTargets': [{'labels': t, 'health': 'up'} for t in (TARGET, OTHER)]}, []
        if path == 'label/__name__/values':
            return ['mysql_up', 'mysql_global_status_threads_connected', 'node_memory_MemAvailable_bytes', 'up'], []
        if path == 'targets/metadata':
            return [{'target': TARGET, 'type': 'gauge', 'unit': '', 'help': 'fixture only'}], []
        if path == 'query':
            if params['query'] == 'vector(1)':
                return {'resultType': 'vector', 'result': [{'metric': {}, 'value': [time.time(), '1']}]}, []
            name = params['query'].split('{')[0]
            return {'resultType': 'vector', 'result': [{'metric': {**TARGET, '__name__': name}, 'value': [time.time(), '0']}]}, []
        if path == 'query_range':
            name = params['query'].split('{')[0]
            return {'resultType': 'matrix', 'result': [{'metric': {**TARGET, '__name__': name},
                'values': [[params['start'], '2'], [params['end'], '3']]}]}, []
        raise AssertionError(path)
    monkeypatch.setattr(http.Transport, 'get', read)
    return calls


def configure(db, **changes):
    values = {'base_url': 'https://prom.example.test/prom', 'auth_type': 'basic',
              'username': 'fixture', 'password': 'fixture-secret-only'}
    return direct.configure(db, 1, 1, direct.ConnectionIn(**{**values, **changes}), 'owner')


def connected(db, network):
    configure(db)
    assert direct.test_connection(db, 1, 1, 'owner')['ok']
    return direct.confirm(db, 1, 1, [TARGET], 'owner')


def test_encrypted_credentials_never_enter_status_or_descriptors(db):
    result = configure(db)
    system = db.get(MonitoredSystem, 1)
    assert system.infra['prometheus_connection']['password'].startswith('enc:')
    assert 'fixture-secret-only' not in json.dumps(system.infra)
    assert 'password' not in result and result['has_password']
    descriptor = system_to_descriptor(system, [])
    assert 'prometheus_connection' not in descriptor['infra']
    assert 'fixture-secret-only' not in json.dumps(descriptor)


def test_no_collector_or_service_registration_is_required(db, network):
    result = connected(db, network)
    assert result['ready'] and result['selected_targets'] == [TARGET]
    assert not result.get('collector_id')
    values = catalog.query(db, 1, 1, action='read', metric='mysql_up', target=TARGET)
    assert values['status'] == 'samples_available'
    assert values['rows'][0]['samples'][0]['value'] == 0
    assert values['source']['mode'] == 'platform'
    assert not values['source']['collector_id']


def test_range_and_recommended_metrics_use_confirmed_targets(db, network):
    connected(db, network)
    end = int(time.time())
    values = catalog.query(db, 1, 1, action='read', metric='mysql_up', target=TARGET,
                           operation='range', start=end - 3600, end=end, step_seconds=60)
    assert values['rows'][0]['samples'][0]['status'] == 'historical'
    recommended = direct.available_metrics(db, 1, 1, **TARGET)
    assert any(row['metric'] == 'mysql_up' and 'MySQL' in row['label'] for row in recommended['metrics'])
    with pytest.raises(ValueError, match='未接入'):
        direct.available_metrics(db, 1, 1, **OTHER)
    rejected = catalog.query(db, 1, 1, action='read', metric='mysql_up', target=OTHER)
    assert rejected['status'] == 'scope_or_arguments_required'


def test_connection_changes_invalidate_test_scope_and_cached_source(db, network):
    old = connected(db, network)
    configure(db, password=None)
    result = direct.status(db, 1, 1)
    assert result['revision'] != old['revision'] and not result['ready'] and not result['tested']
    assert not (db.get(MonitoredSystem, 1).infra or {}).get('prometheus_scope')
    assert catalog.query(db, 1, 1, action='read', metric='mysql_up', target=TARGET)['status'] == 'scope_or_arguments_required'


def test_changing_destination_never_reuses_stored_password(db):
    configure(db)
    with pytest.raises(ValueError, match='重新填写密码'):
        configure(db, base_url='https://other.example.test/prom', password=None)
    assert direct.status(db, 1, 1)['base_url'] == 'https://prom.example.test/prom'


def test_forged_targets_and_untested_configuration_are_refused(db, network):
    configure(db)
    with pytest.raises(ValueError, match='先测试'):
        direct.confirm(db, 1, 1, [TARGET], 'owner')
    direct.test_connection(db, 1, 1, 'owner')
    with pytest.raises(ValueError, match='实际发现'):
        direct.confirm(db, 1, 1, [{'job': 'other', 'instance': 'other'}], 'owner')


def test_failed_connection_is_actionable_and_does_not_enable_queries(db, monkeypatch):
    configure(db)
    def fail(*args, **kwargs):
        raise http.ConnectionFailure('authentication_failed', '认证未通过，请检查密码')
    monkeypatch.setattr(http.Transport, 'get', fail)
    result = direct.test_connection(db, 1, 1, 'owner')
    assert not result['ok'] and not result['ready'] and result['code'] == 'authentication_failed'
    assert 'fixture-secret-only' not in json.dumps(result)


def test_inflight_results_are_discarded_after_configuration_changes(db, network, monkeypatch):
    connected(db, network)
    from app.services.prometheus_access import setup
    _, _, _, command = setup(db, 1, 1)
    original = http.Transport.get
    def changed(self, url, path, params=None):
        if path == 'query':
            configure(db)
        return original(self, url, path, params)
    monkeypatch.setattr(http.Transport, 'get', changed)
    result = command('prometheus_catalog', {'action': 'read', 'metric': 'mysql_up', 'target': TARGET})
    assert not result['ok'] and result['code'] == 'configuration_changed'


def test_disconnect_does_not_fall_back_to_collector(db, network):
    connected(db, network)
    direct.remove(db, 1, 1, 'owner')
    assert direct.is_platform(db.get(MonitoredSystem, 1))
    assert not direct.status(db, 1, 1)['configured']
    assert catalog.query(db, 1, 1, action='read', metric='mysql_up', target=TARGET)['status'] == 'scope_or_arguments_required'


def test_platform_scope_cannot_be_used_with_a_collector_descriptor(db, network):
    connected(db, network)
    system = db.get(MonitoredSystem, 1)
    descriptor = direct.descriptor_for(system, [])
    assert metric_scope(descriptor) == [TARGET]
    descriptor['services'][0].pop('platform_revision')
    with pytest.raises(ValueError):
        metric_scope(descriptor)


def test_api_role_and_organization_boundaries(db):
    app = FastAPI()
    app.include_router(api.router)
    user = SimpleNamespace(id=1, org_id=1, role='owner')
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_session] = lambda: db
    with TestClient(app) as client:
        assert client.get('/systems/2/prometheus-connection').status_code == 404
        user.role = 'operator'
        assert client.put('/systems/1/prometheus-connection', json={'base_url': 'https://example.test'}).status_code == 403
        assert client.post('/systems/1/prometheus-connection/test').status_code == 403
        user.role = 'viewer'
        assert client.get('/systems/1/prometheus-connection').status_code == 200
        assert client.delete('/systems/1/prometheus-connection').status_code == 403


@pytest.mark.parametrize('value', ['file:///etc/passwd', 'https://user:password@example.com',
                                 'http://example.com/?query=secret', 'http://example.com/a/../b',
                                 'http://example.com/a%2f..', 'http://example.com:99999'])
def test_invalid_addresses_fail_before_network(value):
    with pytest.raises(ValueError):
        http.normalize_url(value)


def test_prefix_normalization():
    assert http.normalize_url('https://example.com/monitor/api/v1/query/') == 'https://example.com/monitor'


@pytest.mark.parametrize('address', ['127.0.0.1', '169.254.169.254', '0.0.0.0', '::1', '::ffff:127.0.0.1'])
def test_dns_results_cannot_rebind_to_loopback_or_metadata(monkeypatch, address):
    monkeypatch.setattr(socket, 'getaddrinfo', lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (address, 80))])
    with pytest.raises(http.ConnectionFailure, match='回环'):
        http.resolve_endpoint('http://prom.example.test')


class Response:
    def __init__(self, code=200, payload=None):
        self.status_code = code
        self.payload = payload or {'status': 'success', 'data': {'fixture': True}}
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return False
    def iter_content(self, size):
        yield json.dumps(self.payload).encode()


def test_actual_transport_pins_ip_and_keeps_hostname_auth_prefix(monkeypatch):
    monkeypatch.setattr(http, 'resolve_endpoint', lambda url: '192.168.20.5')
    with http.Transport({'base_url': 'https://prom.example.test/prefix', 'auth_type': 'basic',
                         'username': 'fixture', 'password': 'fixture-secret-only'}) as transport:
        calls = []
        def get(url, **kwargs):
            calls.append((url, kwargs))
            return Response()
        monkeypatch.setattr(transport.session, 'get', get)
        transport.get('https://prom.example.test/prefix', 'targets')
        url, options = calls[0]
        assert url == 'https://192.168.20.5/prefix/api/v1/targets'
        assert options['headers']['Host'] == 'prom.example.test'
        assert options['verify'] is True and options['allow_redirects'] is False
        assert transport.session.trust_env is False
        import base64
        assert transport.session.headers['Authorization'] == 'Basic ' + base64.b64encode(b'fixture:fixture-secret-only').decode()
        assert transport.session.adapters['https://'].poolmanager.connection_pool_kw['assert_hostname'] == 'prom.example.test'


@pytest.mark.parametrize('status,code', [(302, 'redirected'), (401, 'authentication_failed'), (403, 'authentication_failed'), (404, 'endpoint_not_found')])
def test_transport_does_not_follow_redirects_or_echo_private_errors(monkeypatch, status, code):
    monkeypatch.setattr(http, 'resolve_endpoint', lambda url: '192.168.20.5')
    with http.Transport({'base_url': 'http://prom.example.test', 'auth_type': 'none'}) as transport:
        monkeypatch.setattr(transport.session, 'get', lambda *a, **k: Response(status))
        with pytest.raises(http.ConnectionFailure) as failure:
            transport.get('http://prom.example.test', 'targets')
        assert failure.value.code == code


def test_https_with_custom_ca_uses_real_tls_and_original_hostname(db, monkeypatch, tmp_path):
    """A real local HTTPS fixture verifies pinning, SNI, auth and path prefixes."""
    import base64
    import ssl
    import threading
    from datetime import datetime, timedelta, timezone
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs, urlsplit
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'prom.example.test')])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(datetime.now(timezone.utc) - timedelta(minutes=1))
            .not_valid_after(datetime.now(timezone.utc) + timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName('prom.example.test')]), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True).sign(key, hashes.SHA256()))
    certificate = cert.public_bytes(serialization.Encoding.PEM)
    (tmp_path / 'ca.pem').write_bytes(certificate)
    (tmp_path / 'key.pem').write_bytes(key.private_bytes(serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    observed = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_GET(self):
            observed.append((self.path, self.headers.get('Host'), self.headers.get('Authorization')))
            assert self.headers['Authorization'] == 'Basic ' + base64.b64encode('fixture:测试密码'.encode()).decode()
            path = urlsplit(self.path)
            assert path.path.startswith('/monitor/api/v1/')
            if path.path.endswith('/targets'):
                payload = {'activeTargets': [{'labels': TARGET, 'health': 'up'}]}
            else:
                assert parse_qs(path.query)['query'] == ['vector(1)']
                payload = {'resultType': 'vector', 'result': [{'metric': {}, 'value': [time.time(), '1']}]}
            body = json.dumps({'status': 'success', 'data': payload}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(tmp_path / 'ca.pem', tmp_path / 'key.pem')
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(http, 'resolve_endpoint', lambda url: '127.0.0.1')  # Only this synthetic TLS server.
    try:
        configure(db, base_url=f'https://prom.example.test:{server.server_port}/monitor',
                  password='测试密码', ca_pem=certificate.decode())
        assert direct.test_connection(db, 1, 1, 'owner')['ok']
        assert len(observed) == 2 and all('prom.example.test' in item[1] for item in observed)
        # The same destination without its CA must fail closed, not disable certificate validation.
        configure(db, base_url=f'https://prom.example.test:{server.server_port}/monitor',
                  password='测试密码', ca_pem='')
        result = direct.test_connection(db, 1, 1, 'owner')
        assert not result['ok'] and result['code'] == 'certificate_failed'
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
