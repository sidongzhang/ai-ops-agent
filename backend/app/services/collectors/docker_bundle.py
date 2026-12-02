"""Source-based Docker delivery; does not embed database passwords or certificates."""
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit
from zipfile import ZipFile, ZIP_DEFLATED, ZipInfo

from app.core.config import settings
from app.core.security import hash_collector_key
from app.models.collectors import Collector
from app.services.systems.access import require_system


def build(session, system_id, collector_id, org_id, collector_key, platform_url):
    system = require_system(session, system_id, org_id)
    collector = session.get(Collector, collector_id)
    if not collector or collector.system_id != system.id or collector.org_id != org_id:
        raise LookupError('采集器不存在')
    if not collector_key or hash_collector_key(collector_key) != collector.token_hash:
        raise ValueError('请使用此采集器的原密钥')
    url = urlsplit(platform_url)
    if (url.scheme not in {'https', 'http'} or not url.hostname or url.username or url.password
            or url.query or url.fragment or any(c.isspace() or c in '$`#\\\"\'' for c in platform_url)):
        raise ValueError('平台地址无效')
    root = Path(settings.repo_root)
    files = [*sorted((root / 'collector').glob('*.py')),
             *sorted((root / 'shared').glob('*.py')),
             *sorted((root / 'shared' / 'connectors').glob('*.py')),
             root / 'collector/Dockerfile', root / 'collector/requirements.txt']
    output = BytesIO()
    with ZipFile(output, 'w', ZIP_DEFLATED) as bundle:
        for file in files:
            bundle.write(file, file.relative_to(root))
        for name, source in [('compose.yaml', 'collector/docker/compose.yaml'), ('README.txt', 'collector/docker/README.txt')]:
            bundle.write(root / source, name)
        bundle.writestr('.env', f'PLATFORM_URL={platform_url.rstrip("/")}\nCOLLECTOR_ID={collector_id}\n'
                              'COLLECTOR_NETWORK=svom65-net\nCOLLECTOR_IP=192.168.249.230\n')
        key = ZipInfo('secrets/collector_key')
        key.create_system = 3
        key.external_attr = 0o100600 << 16
        bundle.writestr(key, collector_key + '\n')
        bundle.writestr('secrets/README.txt', '此目录仅保存采集器身份。业务数据库连接请在平台系统配置页管理。\n')
        bundle.writestr('.dockerignore', 'secrets/\n.env\n**/__pycache__/\n')
    return output.getvalue()
