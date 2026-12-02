"""Windows offline install/start entrypoint. No credentials in command strings."""
import argparse
import json
import os
from pathlib import Path
import platform
import struct
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'shared'))
from collector_offline import TARGET, OfflineBundleError, validate_windows_python, verify_offline_assets  # noqa: E402


def write_error(code):
    # Never log exception text, pip output, environment or config: they can contain secrets.
    try:
        from datetime import datetime, timezone
        with (ROOT / 'offline-install.log').open('a', encoding='utf-8') as log:
            log.write(f'{datetime.now(timezone.utc).isoformat()} {code}\n')
    except OSError:
        pass


def pip_environment():
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(('PIP_', 'PYTHON'))}
    # Disable inherited pip installation destinations/config only for this subprocess.
    # Do not change proxy settings or certificate verification.
    env['PIP_CONFIG_FILE'] = os.devnull
    return env


def install_dependencies(python):
    directory = ROOT / 'collector' / 'offline' / TARGET
    command = [str(python), '-I', '-m', 'pip', '--disable-pip-version-check', '--no-input',
               'install', '--no-index', '--find-links', (directory / 'wheels').as_uri(),
               '--only-binary=:all:', '--require-hashes', '--no-cache-dir',
               '-r', str(directory / 'requirements.lock')]
    # Validated local lock contains no URLs; inherited pip settings cannot add indexes.
    result = subprocess.run(command, cwd=ROOT, env=pip_environment(), capture_output=True, timeout=180)
    if result.returncode:
        raise OfflineBundleError('离线安装失败。请重新解压完整包，并检查目录写权限；不会转为联网安装')


def smoke_check(python):
    code = (
        'import sys;sys.path[:0]=["collector","shared"];'
        'import requests,websockets,sqlalchemy,pymysql,psycopg2,greenlet;'
        'import run,ws_client,reliable_restart,ops_policy,operation_boundaries,restart_journal;'
        'from connectors.camunda import CamundaEmbeddedConnector;'
        'from connectors.http import HttpConnector'
    )
    result = subprocess.run([str(python), '-I', '-c', code], cwd=ROOT,
                            env=pip_environment(), capture_output=True, timeout=30)
    if result.returncode:
        raise OfflineBundleError('依赖导入检查未通过，采集器未启动；请重新解压安装')


def acquire_run_lock():
    import msvcrt
    stream = (ROOT / '.collector-running.lock').open('a+b')
    try:
        if stream.tell() == 0:
            stream.write(b'0')
            stream.flush()
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        return stream
    except OSError:
        stream.close()
        raise OfflineBundleError('此目录的采集器或安装程序已运行，请先关闭原窗口再操作') from None


def main(argv=None):
    parser = argparse.ArgumentParser(description='Windows x64 / Python 3.12 offline collector')
    parser.add_argument('--install', action='store_true')
    parser.add_argument('--check', action='store_true', help='validate platform, integrity and imports without networking')
    args = parser.parse_args(argv)
    lock = None
    try:
        validate_windows_python(platform.system(), platform.machine(), sys.version_info, struct.calcsize('P') * 8,
                                sys.implementation.name)
        verify_offline_assets(ROOT)
        lock = acquire_run_lock()
        python = ROOT / '.venv' / 'Scripts' / 'python.exe'
        if args.install:
            print('正在准备独立 Python 环境；不会联网下载依赖。', flush=True)
            if not python.is_file():
                result = subprocess.run([sys.executable, '-I', '-m', 'venv', str(ROOT / '.venv')],
                                        cwd=ROOT, env=pip_environment(), capture_output=True, timeout=120)
                if result.returncode:
                    raise OfflineBundleError('无法创建 .venv，请检查 Python venv 支持及采集器目录写权限')
            # Validate an existing venv before installing into it (upgrades preserve execution records).
            code = ('import sys,struct,platform,json;'
                    'print(json.dumps({"runtime":[platform.system(),platform.machine(),list(sys.version_info[:2]),'
                    'struct.calcsize("P")*8,sys.implementation.name],"prefix":sys.prefix,"base_prefix":sys.base_prefix}))')
            result = subprocess.run([str(python), '-I', '-c', code], env=pip_environment(), capture_output=True, timeout=15)
            if result.returncode:
                raise OfflineBundleError('现有 .venv 不可用；请在新目录解压并重新安装，保留原执行记录')
            info = json.loads(result.stdout)
            validate_windows_python(*info['runtime'])
            cfg = (ROOT / '.venv' / 'pyvenv.cfg').read_text(encoding='utf-8').lower()
            if (Path(info['prefix']).resolve() != (ROOT / '.venv').resolve()
                    or info['prefix'] == info['base_prefix']
                    or 'include-system-site-packages = false' not in cfg):
                raise OfflineBundleError('现有 .venv 未隔离原环境；请在新目录解压安装')
            install_dependencies(python)
        if not python.is_file():
            raise OfflineBundleError('尚未离线安装，请先双击 install_and_run_windows.bat')
        smoke_check(python)
        if args.check:
            print('离线校验与依赖检查通过；未连接平台。')
            return 0
        config = json.loads((ROOT / 'collector-config.json').read_text(encoding='utf-8'))
        if not isinstance(config.get('collector_key'), str) or not config['collector_key']:
            raise OfflineBundleError('采集器配置缺少身份信息，请重新下载配置包')
        env = pip_environment()
        env.update(PLATFORM_URL=config['platform_url'], COLLECTOR_KEY=config['collector_key'],
                   COLLECTOR_INTERVAL='30', PYTHONUNBUFFERED='1', PYTHONIOENCODING='utf-8')
        print('采集器启动中；运行需要联网。请保留窗口，关闭窗口即停止。', flush=True)
        # Same process retains identity/journal directory overrides. No autostart or background service.
        return subprocess.call([str(python), str(ROOT / 'collector' / 'run.py')], cwd=ROOT, env=env)
    except KeyboardInterrupt:
        print('采集器已停止。')
        return 0
    except OfflineBundleError as exc:
        write_error('OFFLINE_CHECK_FAILED')
        print(f'错误：{exc}', file=sys.stderr)
    except subprocess.TimeoutExpired:
        write_error('LOCAL_SETUP_TIMEOUT')
        print('错误：本地安装或检查超时，未转为联网安装。', file=sys.stderr)
    except Exception:
        write_error('LOCAL_SETUP_FAILED')
        print('错误：本地目录、Python 环境或配置异常，请重新下载完整包。', file=sys.stderr)
    finally:
        if lock:
            lock.close()
    return 1


if __name__ == '__main__':
    sys.exit(main())
