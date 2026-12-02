"""Windows offline packaging contracts. Host-side tests, not Windows machine acceptance."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from app.core.shared_path import ensure_shared_path

ensure_shared_path()
from collector_offline import TARGET, OfflineBundleError, validate_windows_python, verify_offline_assets

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def assets(tmp_path):
    shutil.copytree(REPO / 'collector/offline', tmp_path / 'collector/offline')
    return tmp_path


def test_prepared_assets_are_locked_and_windows_compatible():
    manifest, paths = verify_offline_assets(REPO)
    assert len(paths) == 11
    assert manifest['windows_machine_acceptance'] == 'pending'
    assert {'greenlet', 'certifi', 'typing-extensions'} <= {x['name'] for x in manifest['wheels']}


@pytest.mark.parametrize('system,machine,version,bits,implementation', [
    ('Darwin', 'arm64', (3, 12), 64, 'cpython'),
    ('Windows', 'AMD64', (3, 11), 64, 'cpython'),
    ('Windows', 'AMD64', (3, 13), 64, 'cpython'),
    ('Windows', 'ARM64', (3, 12), 64, 'cpython'),
    ('Windows', 'x86', (3, 12), 32, 'cpython'),
    ('Windows', 'AMD64', (3, 12), 64, 'pypy'),
])
def test_reject_unsupported_interpreter(system, machine, version, bits, implementation):
    with pytest.raises(OfflineBundleError, match='仅支持'):
        validate_windows_python(system, machine, version, bits, implementation)


def test_accept_python312_windows_amd64():
    validate_windows_python('Windows', 'AMD64', (3, 12, 7), 64)


@pytest.mark.parametrize('failure', ['missing', 'corrupt', 'lock', 'extra', 'target', 'traversal'])
def test_assets_fail_closed(assets, failure):
    directory = assets / 'collector/offline' / TARGET
    wheel = next((directory / 'wheels').iterdir())
    if failure == 'missing':
        wheel.unlink()
    elif failure == 'corrupt':
        wheel.write_bytes(b'bad')
    elif failure == 'lock':
        (directory / 'requirements.lock').write_text('requests\n')
    elif failure == 'extra':
        (directory / 'wheels/extra.whl').write_bytes(b'bad')
    else:
        path = directory / 'manifest.json'
        value = json.loads(path.read_text())
        if failure == 'target':
            value['target'] = 'linux'
        else:
            value['wheels'][0]['filename'] = '../secret.whl'
        path.write_text(json.dumps(value))
    with pytest.raises(OfflineBundleError):
        verify_offline_assets(assets)


@pytest.fixture
def launcher(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location('windows_launcher_test', REPO / 'collector/windows_launcher.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, 'ROOT', tmp_path)
    return module


def test_offline_pip_command_cannot_inherit_online_or_global_target(launcher, monkeypatch):
    monkeypatch.setenv('PIP_INDEX_URL', 'https://sensitive-user:secret@untrusted.test')
    monkeypatch.setenv('PIP_TARGET', '/global-env')
    monkeypatch.setenv('PIP_CONFIG_FILE', '/custom/pip.ini')
    monkeypatch.setenv('HTTPS_PROXY', 'http://proxy.example.test:8080')
    calls = []
    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return SimpleNamespace(returncode=1, stdout=b'secret', stderr=b'secret')
    monkeypatch.setattr(launcher.subprocess, 'run', run)
    with pytest.raises(OfflineBundleError, match='不会转为联网'):
        launcher.install_dependencies('venv-python')
    assert len(calls) == 1
    cmd, args = calls[0]
    assert '--no-index' in cmd and '--require-hashes' in cmd and '--only-binary=:all:' in cmd
    assert '--index-url' not in cmd and '--extra-index-url' not in cmd
    assert 'PIP_INDEX_URL' not in args['env'] and 'PIP_TARGET' not in args['env']
    assert args['env']['PIP_CONFIG_FILE'] == os.devnull
    assert args['env']['HTTPS_PROXY'] == 'http://proxy.example.test:8080'
    assert os.environ['PIP_TARGET'] == '/global-env'


def test_unsupported_platform_never_creates_venv_or_connects(launcher, monkeypatch):
    monkeypatch.setattr(launcher.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(launcher.subprocess, 'run', lambda *a, **k: pytest.fail('must reject before subprocess'))
    monkeypatch.setattr(launcher.subprocess, 'call', lambda *a, **k: pytest.fail('must not start collector'))
    assert launcher.main(['--install']) == 1
    assert not (launcher.ROOT / '.venv').exists()


def test_missing_assets_never_create_venv(launcher, monkeypatch):
    monkeypatch.setattr(launcher, 'validate_windows_python', lambda *a: None)
    monkeypatch.setattr(launcher.subprocess, 'run', lambda *a, **k: pytest.fail('must verify assets first'))
    assert launcher.main(['--install']) == 1
    assert not (launcher.ROOT / '.venv').exists()


def test_install_and_check_contract_without_windows_execution(launcher, monkeypatch):
    """Subprocess simulation verifies orchestration only, not actual Windows installation."""
    monkeypatch.setattr(launcher.platform, 'system', lambda: 'Windows')
    monkeypatch.setattr(launcher.platform, 'machine', lambda: 'AMD64')
    runtime = SimpleNamespace(**vars(sys))
    runtime.version_info = (3, 12, 0)
    monkeypatch.setattr(launcher, 'sys', runtime)
    monkeypatch.setattr(launcher, 'verify_offline_assets', lambda *a: ({}, []))
    released = []
    monkeypatch.setattr(launcher, 'acquire_run_lock', lambda: SimpleNamespace(close=lambda: released.append(True)))
    venv = launcher.ROOT / '.venv'
    (venv / 'Scripts').mkdir(parents=True)
    (venv / 'Scripts/python.exe').touch()
    (venv / 'pyvenv.cfg').write_text('include-system-site-packages = false\n')
    calls = []
    def run(cmd, **kwargs):
        calls.append(cmd)
        if '-c' in cmd and 'base_prefix' in cmd[-1]:
            return SimpleNamespace(returncode=0, stdout=json.dumps({
                'runtime': ['Windows', 'AMD64', [3, 12], 64, 'cpython'],
                'prefix': str(venv), 'base_prefix': '/original-python',
            }).encode())
        return SimpleNamespace(returncode=0, stdout=b'')
    monkeypatch.setattr(launcher.subprocess, 'run', run)
    monkeypatch.setattr(launcher.subprocess, 'call', lambda *a, **k: pytest.fail('check mode must not connect'))
    assert launcher.main(['--install', '--check']) == 0
    assert len(calls) == 3
    assert '--no-index' in calls[1]
    assert released == [True]


def test_already_running_refuses_installation(launcher, monkeypatch):
    monkeypatch.setattr(launcher, 'validate_windows_python', lambda *a: None)
    monkeypatch.setattr(launcher, 'verify_offline_assets', lambda *a: ({}, []))
    def busy():
        raise OfflineBundleError('已运行')
    monkeypatch.setattr(launcher, 'acquire_run_lock', busy)
    monkeypatch.setattr(launcher.subprocess, 'run', lambda *a, **k: pytest.fail('must not modify running venv'))
    assert launcher.main(['--install']) == 1


def test_runtime_keeps_existing_identity_and_journal_override(launcher, monkeypatch):
    monkeypatch.setattr(launcher, 'validate_windows_python', lambda *a: None)
    monkeypatch.setattr(launcher, 'verify_offline_assets', lambda *a: ({}, []))
    monkeypatch.setattr(launcher, 'acquire_run_lock', lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(launcher, 'smoke_check', lambda *a: None)
    (launcher.ROOT / '.venv/Scripts').mkdir(parents=True)
    (launcher.ROOT / '.venv/Scripts/python.exe').touch()
    (launcher.ROOT / 'collector-config.json').write_text(json.dumps({'platform_url': 'https://example.test', 'collector_key': 'original-private-key'}))
    monkeypatch.setenv('AIOPS_EXECUTION_STATE_DIR', '/existing-journal')
    calls = []
    monkeypatch.setattr(launcher.subprocess, 'call', lambda cmd, **k: calls.append((cmd, k)) or 0)
    assert launcher.main([]) == 0
    cmd, kwargs = calls[0]
    assert 'original-private-key' not in str(cmd)
    assert kwargs['env']['COLLECTOR_KEY'] == 'original-private-key'
    assert kwargs['env']['AIOPS_EXECUTION_STATE_DIR'] == '/existing-journal'


def test_runtime_log_redacts_credential(monkeypatch):
    import logging
    from collector import run
    monkeypatch.setattr(run, 'COLLECTOR_KEY', 'private-key')
    record = logging.LogRecord('collector', logging.WARNING, '', 0, 'failed URL %s', ('wss://example.test/?key=private-key',), None)
    run._CredentialRedaction().filter(record)
    assert 'private-key' not in record.getMessage()
    assert '[REDACTED]' in record.getMessage()


def test_failure_log_never_records_sensitive_pip_output(launcher, monkeypatch, capsys):
    monkeypatch.setattr(launcher, 'validate_windows_python', lambda *a: None)
    monkeypatch.setattr(launcher, 'verify_offline_assets', lambda *a: (_ for _ in ()).throw(RuntimeError('collector-key-SECRET')))
    assert launcher.main(['--install']) == 1
    log = (launcher.ROOT / 'offline-install.log').read_text()
    captured = capsys.readouterr()
    assert 'SECRET' not in log + captured.out + captured.err
    assert 'LOCAL_SETUP_FAILED' in log


def test_scripts_use_local_venv_and_have_no_install_or_key_interpolation():
    run = (REPO / 'collector/windows/run_collector.bat').read_text()
    install = (REPO / 'collector/windows/install_and_run_windows.bat').read_text()
    assert '.venv\\Scripts\\python.exe' in run
    assert '--install' in install and 'py -3.12' in install
    assert 'pip install' not in run + install
    assert 'COLLECTOR_KEY=' not in run + install


def test_no_network_launcher_entry_from_detached_root(tmp_path):
    root = tmp_path / 'unpacked'
    (root / 'collector').mkdir(parents=True)
    (root / 'shared').mkdir()
    shutil.copy2(REPO / 'collector/windows_launcher.py', root / 'collector')
    shutil.copy2(REPO / 'shared/collector_offline.py', root / 'shared')
    code = f'''import socket,runpy,sys
def deny(*a,**k):raise AssertionError('network forbidden')
socket.socket.connect=deny
sys.argv=['windows_launcher.py','--install']
runpy.run_path({str(root / 'collector/windows_launcher.py')!r},run_name='__main__')
'''
    result = subprocess.run([sys.executable, '-I', '-c', code], cwd=tmp_path, capture_output=True, text=True, timeout=15)
    assert result.returncode == 1
    assert 'Windows x64' in result.stderr


def test_bundle_endpoint_auth_binding_integrity_and_no_network(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlmodel import SQLModel, Session, create_engine
    from app.api.collectors import router
    from app.core.database import get_session
    from app.core.deps import get_current_user
    from app.core.security import hash_collector_key
    from app.models.auth import User
    from app.models.collectors import Collector
    from app.models.systems import MonitoredSystem
    from app.services.collectors import service as bundle_service
    import socket
    from io import BytesIO
    from zipfile import ZipFile

    engine = create_engine(f'sqlite:///{tmp_path}/route.db', connect_args={'check_same_thread': False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        system = MonitoredSystem(id=1, org_id=1, key='offline-route', name='isolated', local=False)
        collector = Collector(id=1, org_id=1, system_id=1, name='isolated', token_hash=hash_collector_key('fake-original-key'))
        session.add(system)
        session.add(collector)
        session.commit()
        current = User(id=1, org_id=1, role='owner', email='test@example.com', hashed_password='unused')
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_current_user] = lambda: current
        app.dependency_overrides[get_session] = lambda: session
        monkeypatch.setattr(socket.socket, 'connect', lambda *a, **k: pytest.fail('bundle request must not use network'))
        monkeypatch.setattr(subprocess, 'run', lambda *a, **k: pytest.fail('bundle request must not run pip'))
        with TestClient(app) as client:
            endpoint = '/systems/1/collectors/1/bundle'
            body = {'collector_key': 'fake-original-key'}
            assert client.post(endpoint, json={'collector_key': 'wrong'}).status_code == 403
            current.role = 'viewer'
            assert client.post(endpoint, json=body).status_code == 403
            current.role = 'owner'
            current.org_id = 999
            assert client.post(endpoint, json=body).status_code == 404
            current.org_id = 1
            response = client.post(endpoint, json=body)
            assert response.status_code == 200
            assert response.headers['cache-control'] == 'no-store'
            assert 'windows-x64-py312' in response.headers['content-disposition']
            with ZipFile(BytesIO(response.content)) as zip_file:
                assert zip_file.testzip() is None
                assert 'shared/prometheus_catalog.py' in zip_file.namelist()
                zip_file.extractall(tmp_path / 'unpacked')
                config = json.loads(zip_file.read('collector-config.json'))
                assert config['collector_key'] == 'fake-original-key'
                assert 'fake-original-key' not in zip_file.read('install_and_run_windows.bat').decode()
                assert 'Windows 真机待验收' in zip_file.read('BUNDLE_README.txt').decode()
            verify_offline_assets(tmp_path / 'unpacked')
            # Missing build resources yield a useful error rather than an incomplete ZIP or online repair.
            monkeypatch.setattr(bundle_service.settings, 'repo_root', str(tmp_path / 'missing'))
            assert client.post(endpoint, json=body).status_code == 500
    engine.dispose()
