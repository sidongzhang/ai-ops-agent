"""
WebSocket 连接管理器（单例）。

维护「collector_id → WebSocket」的活跃连接表。
平台通过 send_command() 向指定采集器下发命令，等待结果（asyncio.Future + 超时）。
采集器返回结果时调用 resolve()，唤醒等待的协程。
"""
import asyncio
import uuid
from typing import Optional

from fastapi import WebSocket


class ConnectionManager:
    def __init__(self) -> None:
        self._conns: dict[int, WebSocket] = {}           # collector_id → ws
        self._pending: dict[str, asyncio.Future] = {}    # request_id → future
        self._loop: asyncio.AbstractEventLoop | None = None
        self.restart_capabilities = {}
        self._command_collectors = {}
        self._prometheus_only: set[int] = set()

    async def connect(self, collector_id: int, ws: WebSocket, *, prometheus_only: bool = False) -> None:
        await ws.accept()
        self._loop = asyncio.get_running_loop()
        self._conns[collector_id] = ws
        self._prometheus_only.discard(collector_id)
        if prometheus_only:
            self._prometheus_only.add(collector_id)
        self.restart_capabilities.pop(collector_id,None)

    def disconnect(self, collector_id: int, ws=None) -> None:
        if ws is not None and self._conns.get(collector_id) is not ws:return
        self._conns.pop(collector_id, None)
        self._prometheus_only.discard(collector_id)
        self.restart_capabilities.pop(collector_id,None)

    def is_connected(self, collector_id: int) -> bool:
        return collector_id in self._conns

    async def send_command(
        self,
        collector_id: int,
        cmd: str,
        args: Optional[dict] = None,
        timeout: float = 30.0,
    ) -> dict:
        loop = asyncio.get_running_loop()
        if cmd in ('restart_container','restart_systemd'):
            raise RuntimeError('重启必须先生成申请，不能通过通用命令接口执行')
        self._loop = loop
        ws = self._conns.get(collector_id)
        if not ws:
            raise RuntimeError("采集器未连接（WebSocket 未建立，采集器可能离线）")
        if collector_id in self._prometheus_only and cmd not in {
            'prometheus_catalog', 'prometheus_discover', 'query_prometheus', 'query_prometheus_range',
        }:
            raise RuntimeError('该系统仅通过 Prometheus 读取监控数据')
        request_id = str(uuid.uuid4())
        future: asyncio.Future = loop.create_future()
        self._pending[request_id] = future
        self._command_collectors[request_id]=collector_id
        try:
            try:
                await ws.send_json({"cmd": cmd, "args": args or {}, "request_id": request_id})
            except Exception:
                from app.agent.harness.execution import mark_current_execution_unconfirmed
                mark_current_execution_unconfirmed()
                raise
            return await asyncio.wait_for(asyncio.shield(future), timeout=timeout)
        except asyncio.TimeoutError:
            from app.agent.harness.execution import mark_current_execution_unconfirmed
            mark_current_execution_unconfirmed()
            raise RuntimeError(f"采集器 {collector_id} 命令超时（{timeout}s）")
        finally:
            self._pending.pop(request_id, None)
            self._command_collectors.pop(request_id,None)

    def _require_active_loop(self) -> asyncio.AbstractEventLoop:
        loop = self._loop
        if loop is None or loop.is_closed():
            raise RuntimeError("WebSocket 事件循环未就绪，请等待采集器重新连接后再试")
        return loop

    def send_command_sync(
        self,
        collector_id: int,
        cmd: str,
        args: Optional[dict] = None,
        timeout: float = 30.0,
    ) -> dict:
        loop = self._require_active_loop()
        future = asyncio.run_coroutine_threadsafe(
            self.send_command(collector_id, cmd, args, timeout=timeout),
            loop,
        )
        try:
            return future.result(timeout=timeout + 1)
        except TimeoutError:
            from app.agent.harness.execution import mark_current_execution_unconfirmed
            mark_current_execution_unconfirmed()
            raise
        except RuntimeError as exc:
            if "Event loop is closed" in str(exc):
                raise RuntimeError("平台事件循环已重启，请等待采集器 WebSocket 重新连接后再试") from exc
            raise

    def resolve(self, data: dict, collector_id=None) -> None:
        """由 WS 接收循环调用，解析采集器返回的结果并唤醒等待的协程。"""
        rid = data.get("request_id")
        if rid and rid in self._pending and collector_id == self._command_collectors.get(rid):
            future = self._pending[rid]
            if not future.done():
                future.set_result(data)


# 全局单例
manager = ConnectionManager()
