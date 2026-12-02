"""
采集器 WebSocket 下行通道。

采集器连接此端点后，平台可主动下发命令（fetch_logs / search_logs / health_check /
query_prometheus / run_readonly_query / run_redis_command / run_kafka_command /
restart_container / restart_systemd）。
Auth：采集器将 X-Collector-Key 作为 query 参数 key 传入（WebSocket 握手阶段无法传 Header）。
"""
import logging

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect
from sqlmodel import Session, select

from ..core.database import engine
from ..models.collectors import Collector
from ..models.systems import MonitoredSystem
from ..core.security import hash_collector_key
from ..services.realtime.websocket import manager

router = APIRouter(tags=["ws"])
log = logging.getLogger(__name__)


@router.websocket("/ws/collector")
async def collector_ws(
    websocket: WebSocket,
    key: str = Query(..., description="X-Collector-Key（采集器密钥明文）"),
):
    # 鉴权：按 key hash 查询采集器
    with Session(engine) as session:
        collector = session.exec(
            select(Collector).where(Collector.token_hash == hash_collector_key(key))
        ).first()
        system = session.get(MonitoredSystem, collector.system_id) if collector else None
        prometheus_only = bool(system and not system.local and (system.infra or {}).get('prometheus_only') is True)

    if not collector:
        await websocket.close(code=4001, reason="无效的采集器密钥")
        return

    collector_id = collector.id
    await manager.connect(collector_id, websocket, prometheus_only=prometheus_only)
    log.info(f"[ws] 采集器 {collector_id} 已连接（system_id={collector.system_id}）")

    try:
        while True:
            data = await websocket.receive_json()
            if manager._conns.get(collector_id) is not websocket:
                break
            if data.get('kind')=='restart_hello' and not prometheus_only:
                identity=data.get('journal_id','')
                if data.get('version')==2 and isinstance(identity,str) and len(identity)==32:
                    manager.restart_capabilities[collector_id]=identity
                    log.info('[restart] collector=%s durable protocol v1 ready',collector_id)
                else:manager.restart_capabilities.pop(collector_id,None)
            elif data.get('kind')=='restart_progress':
                from ..services.workflows.reliable import observe_progress
                try:observe_progress(collector_id,data)
                except Exception:log.warning('重启进度暂未落库，等待后续只读核实')
            manager.resolve(data,collector_id)
    except WebSocketDisconnect:
        log.info(f"[ws] 采集器 {collector_id} 断开连接")
    except Exception as e:
        log.warning(f"[ws] 采集器 {collector_id} 异常: {e}")
    finally:
        manager.disconnect(collector_id,websocket)
