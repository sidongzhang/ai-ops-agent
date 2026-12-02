"""Offline collector integrity helpers, stdlib only (usable before pip/venv)."""
import hashlib
import json
import re
from pathlib import Path

TARGET = 'windows-x64-cpython312'
DIRECT_REQUIREMENTS = {'requests', 'websockets', 'sqlalchemy', 'pymysql', 'psycopg2-binary', 'greenlet'}


class OfflineBundleError(ValueError):
    pass


def normalize(name):
    return re.sub(r'[-_.]+', '-', name).lower()


def lock_text(wheels):
    return ''.join(f'{item["name"]}=={item["version"]} --hash=sha256:{item["sha256"]}\n'
                   for item in sorted(wheels, key=lambda item: item['name']))


def verify_offline_assets(root):
    """Return verified wheel paths. Fail closed; never download or execute code."""
    root = Path(root)
    directory = root / 'collector' / 'offline' / TARGET
    try:
        manifest = json.loads((directory / 'manifest.json').read_text(encoding='utf-8'))
        if manifest.get('target') != TARGET or manifest.get('schema') != 1:
            raise OfflineBundleError('离线依赖目标或清单版本不匹配')
        wheels = manifest.get('wheels')
        if not isinstance(wheels, list) or not wheels:
            raise OfflineBundleError('离线依赖清单为空')
        names = set()
        paths = []
        files = set()
        for item in wheels:
            name = item['name']
            version = item['version']
            filename = item['filename']
            digest = item['sha256']
            if (not isinstance(name, str) or not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', name)
                    or not isinstance(version, str) or not re.fullmatch(r'[0-9][A-Za-z0-9.!+_-]*', version)
                    or not isinstance(filename, str) or Path(filename).name != filename
                    or not re.fullmatch(r'[A-Za-z0-9_.+-]+\.whl', filename)
                    or not re.fullmatch(r'[0-9a-f]{64}', digest)):
                raise OfflineBundleError('离线依赖清单格式错误')
            parts = filename[:-4].split('-')
            if len(parts) != 5 or normalize(parts[0]) != name or parts[1] != version:
                raise OfflineBundleError('依赖文件与版本清单不一致')
            python_tag, abi, platform_tag = parts[-3:]
            if not ((python_tag == 'cp312' and abi == 'cp312' and platform_tag == 'win_amd64')
                    or (python_tag in ('py3', 'py2.py3') and abi == 'none' and platform_tag == 'any')):
                raise OfflineBundleError('依赖文件不是 Windows x64 / CPython 3.12 兼容包')
            if name in names or filename in files:
                raise OfflineBundleError('离线依赖清单存在重复项')
            names.add(name)
            files.add(filename)
            path = directory / 'wheels' / filename
            if path.is_symlink() or not path.is_file():
                raise OfflineBundleError(f'缺少离线依赖：{name}；请重新下载完整采集包')
            if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise OfflineBundleError(f'离线依赖校验失败：{name}；请重新下载完整采集包')
            paths.append(path)
        if not DIRECT_REQUIREMENTS <= names:
            raise OfflineBundleError('离线依赖清单缺少必需模块')
        if {path.name for path in (directory / 'wheels').iterdir()} != files:
            raise OfflineBundleError('离线依赖目录与清单不一致')
        if (directory / 'requirements.lock').read_text(encoding='utf-8') != lock_text(wheels):
            raise OfflineBundleError('离线依赖锁文件与清单不一致')
        return manifest, paths
    except OfflineBundleError:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise OfflineBundleError('离线依赖未准备齐或清单损坏，请联系平台管理员') from None


def validate_windows_python(system, machine, version, bits, implementation='cpython'):
    if (system != 'Windows' or machine.upper() not in ('AMD64', 'X86_64')
            or tuple(version[:2]) != (3, 12) or bits != 64 or implementation != 'cpython'):
        raise OfflineBundleError('仅支持 Windows x64 + CPython 3.12（含兼容的 Anaconda Python）；请选用正确解释器')
