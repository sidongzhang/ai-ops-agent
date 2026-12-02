"""Non-overridable Agent boundary: never control the control plane itself.

Names are an early check; Docker inspect resolves names, aliases and IDs to
immutable container labels before OS execution. Requests cannot disable this.
"""
import json
import os
import re
import subprocess
from pathlib import Path

_PROTECTED_NAMES = {
    'deploy-platform-db-1', 'deploy-platform-redis-1', 'deploy-platform-api-1',
    'deploy-platform-worker-1', 'deploy-platform-beat-1', 'deploy-platform-diagnosis-worker-1',
    'ai-ops-agent-redis-1', 'ai-ops-agent-prometheus-1', 'ai-ops-agent-node-exporter-1',
    'ai-ops-agent-mysqld-exporter-1', 'ai-ops-agent-ollama-1',
}
_PROJECTS = {'deploy', 'ai-ops-agent', 'aiops'}
_SERVICES = {'platform-db', 'platform-redis', 'platform-api', 'platform-worker',
    'platform-beat', 'diagnosis-worker', 'platform-diagnosis-worker', 'api', 'backend',
    'frontend', 'worker', 'beat', 'redis', 'prometheus', 'node-exporter', 'mysqld-exporter',
    'ollama', 'pi-runtime', 'pi-node', 'caddy', 'collector'}
_UNIT = re.compile(r'^(?:ai[-_]?ops|platform[-_]|pi[-_]runtime|pi[-_]node|ops[-_]collector)', re.I)
_DENIED = '运维平台自身的服务仅允许只读监控，Agent 不得控制；请由平台维护人员处理'


def control_plane_host():
    return os.environ.get('AIOPS_CONTROL_PLANE_HOST', '').lower() in {'1', 'true', 'yes'} or (Path.home()/'.config/aiops/control-plane-host').exists()


def inspect_container(target):
    try:
        result = subprocess.run(['docker', 'inspect', '--type', 'container', target],
            capture_output=True, text=True, timeout=5, check=True)
        rows = json.loads(result.stdout)
        if len(rows) != 1:
            raise ValueError()
        return rows[0]
    except Exception:
        raise PermissionError('无法核实执行目标归属，未执行操作') from None


def assert_business_target(kind, target, *, platform_host=False, runtime=False):
    name = str(target).strip().lstrip('/')
    if not name:
        raise PermissionError('缺少明确执行目标')
    if kind == 'container':
        if name in _PROTECTED_NAMES or re.match(r'^(?:deploy-)?platform-(?:api|db|redis|worker|beat|diagnosis-worker)-\d+$', name):
            raise PermissionError(_DENIED)
        if runtime:
            container = inspect_container(name)
            actual = str(container.get('Name', '')).lstrip('/')
            labels = (container.get('Config') or {}).get('Labels') or {}
            project = labels.get('com.docker.compose.project', '')
            service = labels.get('com.docker.compose.service', '')
            assert_business_target('container', actual, platform_host=platform_host, runtime=False)
            if (actual in _PROTECTED_NAMES or labels.get('aiops.role') == 'control-plane'
                or (project in _PROJECTS and service in _SERVICES)):
                raise PermissionError(_DENIED)
            identity = container.get('Id')
            if not isinstance(identity, str) or not re.fullmatch('[a-f0-9]{64}', identity):
                raise PermissionError('无法核实容器身份，未执行操作')
            return identity
        return name
    elif kind == 'systemd':
        if _UNIT.match(name) or ((platform_host or control_plane_host()) and name.split('@')[0] in {
            'postgresql.service', 'postgres.service', 'redis.service', 'redis-server.service',
            'prometheus.service', 'caddy.service', 'node_exporter.service', 'celery.service', 'ollama.service'}):
            raise PermissionError(_DENIED)
        if runtime:
            try:
                result = subprocess.run(['systemctl', 'show', name, '-p', 'Id', '-p', 'ExecStart', '-p', 'FragmentPath'],
                    capture_output=True, text=True, timeout=5, check=True)
                text = result.stdout.lower()
                resolved = next((line[3:] for line in result.stdout.splitlines() if line.startswith('Id=')), '')
                if not resolved:
                    raise ValueError()
                assert_business_target('systemd', resolved, platform_host=platform_host, runtime=False)
                if 'ai-ops-agent' in text or 'app.main:app' in text or 'app.workers.celery' in text:
                    raise PermissionError(_DENIED)
            except PermissionError:
                raise
            except Exception:
                raise PermissionError('无法核实 systemd 服务归属，未执行操作') from None
    else:
        raise PermissionError('不支持的控制目标')
