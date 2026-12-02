"""
平台 → 采集器下行命令接口。

用户或 AI Agent 调用此接口，通过已建立的 WebSocket 向指定系统的采集器下发命令。
采集器在客户内网执行后，结果实时回传并同步返回给调用方。

支持命令：
  fetch_logs   {"service": "web", "lines": 50}         → 返回日志文本
  search_logs  {"service": "web", "keyword": "ERROR"}  → 返回匹配行
  health_check {"service": "web"}                      → 返回健康状态列表（空 service = 全部）
  query_prometheus {"service": "Prometheus", "query": "up"} → 查询即时指标
  query_prometheus_range {"service": "Prometheus", "query": "...", "start": 0, "end": 1, "step": "5m"} → 查询时序范围
  业务SQL命令已停用；日报业务数据通过报告查询工具读取。
  run_redis_command {"service": "Redis", "command": "INFO"} → 只读 Redis 查询
  run_kafka_command {"service": "Kafka", "command": "topics --list"} → 只读 Kafka 查询
"""
from fastapi import APIRouter, Depends, HTTPException
from sqlmodel import Session

from ..core.database import get_session
from ..core.deps import get_current_org_id, require_operator
from ..schemas import CollectorExecRequest, CollectorExecResponse
from ..services.collectors.exec import execute_collector_command

router = APIRouter(prefix="/systems", tags=["collector-exec"])


@router.post("/{system_id}/collector/exec", response_model=CollectorExecResponse)
async def collector_exec(
    system_id: int,
    body: CollectorExecRequest,
    session: Session = Depends(get_session),
    org_id: int = Depends(get_current_org_id),
    user=Depends(require_operator),
):
    # 这个接口能把只读 SQL / Redis / Kafka 命令下发到客户内网，属于高权柄操作：
    # 仅登录不够，必须 owner/operator（viewer 只应看结果，不应能主动取证）。
    if body.cmd in ("restart_container", "restart_systemd"):
        raise HTTPException(403, "重启操作必须通过审批工作流执行")
    if body.cmd == 'run_readonly_query':
        raise HTTPException(403, '外部业务SQL通道已关闭，请查询已上传原始报告')
    if body.cmd == 'query_business_mysql':
        raise HTTPException(403, '请使用本系统的业务数据库查询入口，以核对固定采集器及配置版本')
    try:
        return await execute_collector_command(session, system_id, org_id, body)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    except RuntimeError as exc:
        raise HTTPException(503, str(exc))
