"""Real HTTP fixtures and detached collector bundle acceptance; no live platform/model."""
import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from zipfile import ZipFile

import pytest
import requests
from pydantic import ValidationError
from sqlmodel import SQLModel, Session, create_engine

from app.core.shared_path import ensure_shared_path
from app.models.systems import MonitoredSystem, Service
from app.models.collectors import Collector
from app.core.security import hash_collector_key
from app.schemas.systems import ServiceIn, HttpHealthConfigIn
from app.services.collectors.service import build_collector_bundle
from app.services.systems.lifecycle import configure_http_health

ensure_shared_path()
from connectors.http import HttpConnector
from collector.run import probe
from collector.ws_client import _handle_command


@pytest.fixture
def http_server():
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            code = int(self.path[1:]) if self.path[1:].isdigit() else 200
            if self.path == '/redirect':
                code = 302
            self.send_response(code)
            if code == 302:
                self.send_header('Location', '/login')
            self.end_headers()
            values = {'/down': {'status': 'DOWN'}, '/missing': {}, '/nested': {'components': {'db': {'status': 'UP'}}}, '/bool': {'status': True}}
            data = b'<html>login</html>' if self.path in ('/html', '/login') else json.dumps(values.get(self.path, {'status': 'UP'})).encode()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f'http://127.0.0.1:{server.server_port}', hits
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.mark.parametrize('status, expected', [(200, True), (204, True), (299, True), (401, False), (403, False), (404, False), (500, False)])
def test_default_status_codes(http_server, status, expected):
    url, _ = http_server
    assert HttpConnector({'health_url': f'{url}/{status}'}, {}).health()[0] is expected


def test_redirect_is_not_followed_even_to_healthy_login(http_server):
    url, hits = http_server
    ok, detail = HttpConnector({'health_url': url + '/redirect'}, {}).health()
    assert not ok and '重定向' in detail
    assert hits == ['/redirect']


@pytest.mark.parametrize('path,field,expected,text', [
    ('/200', 'status', True, '匹配'), ('/down', 'status', False, '不符'),
    ('/missing', 'status', False, '缺少字段'), ('/html', 'status', False, '不是有效 JSON'),
    ('/nested', 'components.db.status', True, '匹配'), ('/bool', 'status', False, '不符'),
])
def test_json_checks(http_server, path, field, expected, text):
    url, _ = http_server
    config = {'health_url': url + path, 'json_check': {'field': field, 'equals': 'UP'}}
    ok, detail = HttpConnector({'config': config}, {}).health()
    assert ok is expected and text in detail


def test_configured_code_and_platform_collector_parity(http_server):
    url, _ = http_server
    service = {'name': 'API', 'connector': 'http', 'health_url': url + '/401', 'expected_status_codes': [401]}
    assert HttpConnector(service, {}).health()[0] is True
    service.update(health_url=url + '/down', expected_status_codes=[200], json_check={'field': 'status', 'equals': 'UP'})
    descriptor = {'services': [service]}
    assert probe(descriptor)[0]['ok'] is False
    assert _handle_command('health_check', {'service': 'API'}, descriptor)['result'][0]['ok'] is False


@pytest.mark.parametrize('rule', [
    {'expected_status_codes': []}, {'expected_status_codes': ['200']},
    {'expected_status_codes': [True]}, {'expected_status_codes': [302]},
    {'expected_status_codes': [600]}, {'expected_status_codes': '200'},
    {'json_check': {}}, {'json_check': {'field': 'status'}},
    {'json_check': {'field': 'x[0]', 'equals': 'UP'}},
    {'json_check': {'field': 'status', 'equals': []}},
    {'json_check': {'field': 'status', 'equals': float('nan')}},
])
def test_invalid_rules_never_issue_requests(rule, monkeypatch):
    monkeypatch.setattr(requests, 'get', lambda *a, **k: pytest.fail('invalid configuration must not issue HTTP'))
    config = {'health_url': 'http://127.0.0.1/health', **rule}
    with pytest.raises(ValidationError):
        ServiceIn(name='API', config=config)
    assert HttpConnector(config, {}).health()[0] is False


@pytest.mark.parametrize('error,text', [(requests.Timeout(), '超时'), (requests.ConnectionError(), '连接失败'), (requests.RequestException(), '请求失败')])
def test_network_failures(error, text, monkeypatch):
    def fail(*args, **kwargs):
        assert kwargs == {'timeout': 5, 'allow_redirects': False}
        raise error
    monkeypatch.setattr(requests, 'get', fail)
    assert text in HttpConnector({'health_url': 'http://example.test/health'}, {}).health()[1]


@pytest.fixture
def isolated_db(tmp_path):
    engine = create_engine(f'sqlite:///{tmp_path}/isolated.db')
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        system = MonitoredSystem(org_id=1, key='http-test', name='isolated', local=True)
        session.add(system)
        session.commit()
        session.refresh(system)
        yield session, system
    engine.dispose()


def test_config_edit_preserves_target_and_does_not_probe(isolated_db, monkeypatch):
    session, system = isolated_db
    svc = Service(system_id=system.id, name='api', connector='http', config={'health_url': 'http://example.test', 'container': 'business', 'password': 'keep'}, enabled=True)
    session.add(svc)
    session.commit()
    monkeypatch.setattr(requests, 'get', lambda *a, **k: pytest.fail('saving must not probe'))
    configure_http_health(session, system.id, svc.id, 1, {'health_url': 'http://example.test/health', 'json_check': {'field': 'status', 'equals': 'UP'}})
    session.refresh(svc)
    assert svc.config['container'] == 'business' and svc.config['password'] == 'keep'
    assert svc.config['json_check']['equals'] == 'UP' and svc.enabled
    assert svc.probe_status == 'draft' and svc.tested_at is None
    with pytest.raises(LookupError):
        configure_http_health(session, system.id, svc.id, 999, {'health_url': 'http://example.test'})
    with pytest.raises(ValidationError):
        HttpHealthConfigIn(config={'health_url': 'http://example.test', 'container': 'not-allowed'})


def test_http_rule_api_enforces_operator_and_tenant(isolated_db):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.systems import router
    from app.core.deps import get_current_user
    from app.core.database import get_session
    from app.models.auth import User
    session, system = isolated_db
    svc = Service(system_id=system.id, name='api', connector='http', config={'health_url': 'http://example.test'})
    session.add(svc)
    session.commit()
    app = FastAPI()
    app.include_router(router)
    current = User(id=1, org_id=1, role='viewer', email='test@example.test', hashed_password='unused')
    app.dependency_overrides[get_current_user] = lambda: current
    app.dependency_overrides[get_session] = lambda: session
    with TestClient(app) as client:
        endpoint = f'/systems/{system.id}/services/{svc.id}/http-health'
        body = {'config': {'health_url': 'http://example.test/health', 'expected_status_codes': [200]}}
        assert client.put(endpoint, json=body).status_code == 403
        current.role = 'owner'
        current.org_id = 999
        assert client.put(endpoint, json=body).status_code == 404
        current.org_id = 1
        assert client.put(endpoint, json=body).status_code == 200
        body['config']['expected_status_codes'] = [302]
        assert client.put(endpoint, json=body).status_code == 422


def test_generated_bundle_detached_import_and_no_network_startup(isolated_db, tmp_path):
    session, system = isolated_db
    key = 'isolated-fake-key'
    collector = Collector(org_id=1, system_id=system.id, name='bundle-test', token_hash=hash_collector_key(key))
    session.add(collector)
    session.commit()
    for bad_url in ('https://example.test/\ncmd', 'https://example.test/"&echo', 'https://example.test/%PATH%', 'ftp://example.test'):
        with pytest.raises(ValueError):
            build_collector_bundle(session, system.id, collector.id, 1, key, bad_url)
    data = build_collector_bundle(session, system.id, collector.id, 1, key, 'https://example.test')
    with ZipFile(BytesIO(data)) as archive:
        assert {'shared/ops_policy.py', 'shared/connectors/camunda.py'} <= set(archive.namelist())
        archive.extractall(tmp_path / 'unpacked')
        bat = archive.read('install_and_run_windows.bat').decode()
        assert 'collector\\windows_launcher.py --install' in bat
        assert 'pip install' not in bat
        assert key not in bat
        assert json.loads(archive.read('collector-config.json'))['collector_key'] == key
        assert 'Set-Location $PSScriptRoot' in archive.read('run_collector.ps1').decode()
    root = tmp_path / 'unpacked'
    # A fresh process with -I cannot import the checkout via cwd or PYTHONPATH.
    code = '''
import runpy, socket, sys
def deny(*args, **kwargs): raise AssertionError("unexpected networking")
socket.socket.connect = deny
runpy.run_path('collector/run.py', run_name='import_check')
runpy.run_path('collector/ws_client.py', run_name='import_check')
from connectors.http import HttpConnector
from connectors.camunda import CamundaEmbeddedConnector
import ops_policy, restart_journal, operation_boundaries
sys.argv=['collector/run.py','--version']
runpy.run_path('collector/run.py',run_name='__main__')
'''
    result = subprocess.run([sys.executable, '-I', '-c', code], cwd=root, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    result = subprocess.run([sys.executable, '-I', str(root / 'collector/windows_launcher.py'), '--check'],
                            cwd=tmp_path, capture_output=True, text=True, timeout=20)
    assert result.returncode == 1
    assert 'Windows x64' in result.stderr
