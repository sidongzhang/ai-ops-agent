"""内部采集器命令桥（仅本机回环，不进 OpenAPI）。

背景：诊断任务在 Celery 诊断 worker 进程里执行，而采集器的 WebSocket 连接保存在
**API 进程**的 `ConnectionManager` 单例里。worker 直接调用 `manager` 永远拿不到连接，
会静默退化成"平台本地 127.0.0.1 探活"，把远端正常的服务判成不可达。

这里提供一个内部端点，让 worker 把命令转发到 API 进程执行；用共享密钥鉴权，
Caddy 不代理 `/internal/*`，且重启类命令不允许通过此通道下发。
"""
import secrets

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field
from sqlmodel import Session

from ..core.config import settings
from ..core.database import engine
from ..services.collectors.exec import ALLOWED_COLLECTOR_COMMANDS, select_online_collector, prepare_metric_command, metric_collector_id
from ..models.systems import MonitoredSystem
from ..models.collectors import Collector
from ..services.realtime.websocket import manager

router = APIRouter(prefix="/internal/collector", include_in_schema=False)


class CommandIn(BaseModel):
    system_id: int
    cmd: str = Field(min_length=1, max_length=64)
    args: dict = Field(default_factory=dict)
    timeout: float = Field(default=30.0, ge=1, le=120)


@router.post("/command")
def run_command(body: CommandIn, x_internal_secret: str = Header(default="")):
    expected = settings.internal_rpc_secret
    if not expected or not secrets.compare_digest(x_internal_secret, expected):
        raise HTTPException(403, "invalid internal secret")
    if body.cmd == 'run_readonly_query':
        raise HTTPException(403, 'external business SQL is disabled; use uploaded reports')
    if body.cmd not in ALLOWED_COLLECTOR_COMMANDS or body.cmd.startswith("restart"):
        raise HTTPException(400, "command not allowed")

    with Session(engine) as session:
        system = session.get(MonitoredSystem, body.system_id)
        if not system:
            raise HTTPException(404, 'system not found')
        try:
            args = prepare_metric_command(session, system, body.cmd, body.args)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        collector = select_online_collector(session, body.system_id)
        pinned = metric_collector_id(system, body.cmd)
        if pinned:
            collector = session.get(Collector, pinned)
            if not collector or collector.system_id != system.id or collector.org_id != system.org_id:
                raise HTTPException(409, 'bound collector does not belong to system')
    if not collector or not manager.is_connected(collector.id):
        raise HTTPException(409, "collector offline")

    try:
        return {**manager.send_command_sync(collector.id, body.cmd, args, timeout=body.timeout), 'collector_id': collector.id}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(504, str(exc)) from exc
