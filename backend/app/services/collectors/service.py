"""Application services for collector CRUD and agent reporting."""
import json
from urllib.parse import urlsplit
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from sqlmodel import Session

from app.core.config import settings
from app.core.security import generate_collector_key, hash_collector_key
from app.models.collectors import Collector
from app.repositories.collectors import list_collectors_for_system
from app.repositories.systems import list_services_for_system
from app.schemas import CollectorConfig, CollectorCreate, CollectorCreated, CollectorOut, CollectorReport
from app.services.descriptors.builder import system_to_descriptor
from app.services.notifications.alerts import alert_if_needed
from app.services.systems.service import get_monitoring_config
from app.services.systems.service import require_system


def create_collector(session: Session, system_id: int, org_id: int, body: CollectorCreate) -> CollectorCreated:
    system = require_system(session, system_id, org_id)
    key = generate_collector_key()
    collector = Collector(
        org_id=org_id,
        system_id=system.id,
        name=body.name,
        token_hash=hash_collector_key(key),
    )
    session.add(collector)
    session.commit()
    session.refresh(collector)
    return CollectorCreated(
        id=collector.id,
        name=collector.name,
        system_id=system.id,
        collector_key=key,
    )


def list_collectors(session: Session, system_id: int, org_id: int) -> list[CollectorOut]:
    system = require_system(session, system_id, org_id)
    stale_after = get_monitoring_config(system).interval_seconds * 2
    now = datetime.now(timezone.utc)
    return [
        CollectorOut(
            id=collector.id,
            name=collector.name,
            system_id=collector.system_id,
            last_seen=collector.last_seen.isoformat() if collector.last_seen else None,
            online=bool(collector.last_seen and (now - collector.last_seen.replace(tzinfo=timezone.utc)).total_seconds() < stale_after),
        )
        for collector in list_collectors_for_system(session, system.id)
    ]


def get_collector_config(session: Session, collector: Collector) -> CollectorConfig:
    system = require_system(session, collector.system_id, collector.org_id)
    # 远程系统的草稿服务也要下发，采集器连接后才能替平台完成首次测试。
    services = list_services_for_system(session, system.id)
    descriptor = system_to_descriptor(system, services)
    if not system.local and descriptor['infra'].get('prometheus_only') is True:
        from app.services.descriptors.prometheus import find_prometheus_service
        source = find_prometheus_service(descriptor)
        descriptor['services'] = [source] if source else []
    return CollectorConfig(
        system_id=system.id,
        name=system.name,
        local=system.local,
        infra=descriptor.get("infra", {}),
        services=descriptor["services"],
    )


def record_collector_report(session: Session, collector: Collector, body: CollectorReport) -> dict:
    now = datetime.now(timezone.utc)
    system = require_system(session, collector.system_id, collector.org_id)
    registered_services = list_services_for_system(session, system.id)
    if registered_services:
        enabled_names = {service.name for service in registered_services if service.enabled}
        results = [service.model_dump() for service in body.services if service.name in enabled_names]
    else:
        # 兼容早期只创建采集器、尚未登记服务的远程系统。
        results = [service.model_dump() for service in body.services]
    if not system.local and (system.infra or {}).get('prometheus_only') is True:
        names = {service['name'] for service in get_collector_config(session, collector).services}
        results = [item for item in results if item['name'] in names]
    # Remote collectors report more frequently than the scheduler. Respect
    # the same per-system switch so pausing monitoring behaves identically
    # for local and remote systems.
    if get_monitoring_config(system).enabled:
        alert_if_needed(system, results, session)
    system.last_health = {"services": results}
    system.last_report_at = now
    collector.last_seen = now
    session.add(system)
    session.add(collector)
    session.commit()
    return {"ok": True, "received": len(body.services)}


def delete_collector(
    session: Session,
    collector_id: int,
    org_id: int,
    *,
    system_id: int | None = None,
) -> None:
    collector = session.get(Collector, collector_id)
    if (
        not collector
        or collector.org_id != org_id
        or (system_id is not None and collector.system_id != system_id)
    ):
        from fastapi import HTTPException, status
        raise HTTPException(status.HTTP_404_NOT_FOUND, "采集器不存在")
    session.delete(collector)
    session.commit()


def build_collector_bundle(
    session: Session,
    system_id: int,
    collector_id: int,
    org_id: int,
    collector_key: str,
    platform_url: str,
) -> bytes:
    system = require_system(session, system_id, org_id)
    collector = session.get(Collector, collector_id)
    if not collector or collector.system_id != system.id or collector.org_id != org_id:
        raise LookupError("采集器不存在")
    if not collector_key or hash_collector_key(collector_key) != collector.token_hash:
        raise ValueError("采集器密钥不正确，请使用刚创建时显示的明文密钥")

    parsed = urlsplit(platform_url)
    if (parsed.scheme not in ('http', 'https') or not parsed.hostname
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or any(ord(char) <= 32 or char in '\"<>^|%' for char in platform_url)):
        raise ValueError('平台地址须为不含凭据、查询参数或脚本特殊字符的 HTTP/HTTPS 地址')

    root = Path(settings.repo_root)
    files = (
        "collector/windows_launcher.py",
        "shared/collector_offline.py",
        "shared/prometheus_catalog.py",
        "collector/run.py",
        "collector/ws_client.py",
        "collector/reliable_restart.py",
        "shared/restart_journal.py",
        "shared/operation_boundaries.py",
        "shared/ops_policy.py",
        "collector/requirements.txt",
        "collector/README.md",
        "shared/connectors/__init__.py",
        "shared/connectors/base.py",
        "shared/connectors/camunda.py",
        "shared/connectors/docker_logs.py",
        "shared/connectors/http.py",
        "shared/connectors/k8s.py",
        "shared/connectors/local.py",
        "shared/connectors/prometheus.py",
        "shared/connectors/ssh.py",
        "shared/connectors/tcp.py",
    )
    missing = [path for path in files if not (root / path).is_file()]
    missing += [f'collector/windows/{name}' for name in (
        'install_and_run_windows.bat', 'run_collector.bat', 'run_collector.ps1', 'BUNDLE_README.txt'
    ) if not (root / 'collector' / 'windows' / name).is_file()]
    if missing:
        raise RuntimeError(f"采集器文件缺失：{', '.join(missing)}")

    from app.core.shared_path import ensure_shared_path
    ensure_shared_path()
    from collector_offline import TARGET, verify_offline_assets
    try:
        _, wheels = verify_offline_assets(root)
    except ValueError as exc:
        raise RuntimeError(f"Windows 离线包不可用：{exc}。请管理员运行 prepare-collector-offline.py") from None
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as bundle:
        for relative in files:
            bundle.write(root / relative, relative)
        directory = root / 'collector' / 'offline' / TARGET
        for path in [directory / 'manifest.json', directory / 'requirements.lock', *wheels]:
            bundle.write(path, path.relative_to(root))
        for filename in ('install_and_run_windows.bat', 'run_collector.bat', 'run_collector.ps1', 'BUNDLE_README.txt'):
            source = (root / 'collector' / 'windows' / filename).read_text(encoding='utf-8')
            bundle.writestr(filename, source.replace('\n', '\r\n').encode('utf-8'))
        bundle.writestr('collector-config.json', json.dumps({
            'platform_url': platform_url.rstrip('/'), 'collector_key': collector_key,
        }, ensure_ascii=False, indent=2).encode('utf-8'))
    return output.getvalue()
