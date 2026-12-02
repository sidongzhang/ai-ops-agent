"""控制面 FastAPI 入口。"""
import logging
import asyncio
from contextlib import suppress
import signal
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .agent.workflows.runner import init_persistent_checkpointer, shutdown_checkpointer
from .api import ROUTERS
from .core.config import settings
from .core.database import init_db
from .core.report_limits import ReportSizeLimit

# uvicorn 会先配置自己的日志，root logger 上已有 handler 时 basicConfig 是空操作，
# 导致应用层 log.info（诊断耗时、token、缓存命中、工具链路）全部被吞掉。
# 这里直接给 app 命名空间挂 handler，不与 uvicorn 抢配置，也避免重复输出。
_LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s | %(message)s"
_LOG_LEVEL = getattr(logging, settings.log_level.upper(), logging.INFO)
log = logging.getLogger(__name__)


def _setup_app_logging() -> None:
    """给 `app.*` 命名空间挂 handler。

    必须在 **uvicorn 配置完日志之后** 也要再调用一次：uvicorn 用 `dictConfig` 且默认
    `disable_existing_loggers=True`，会把启动前就存在的 `app` logger 置为 disabled，
    导致应用侧日志（诊断耗时、token、缓存命中、工具链路、成本）全部消失。
    这里显式解除 disabled，幂等，不抢 uvicorn 的配置。
    """
    app_logger = logging.getLogger("app")
    app_logger.disabled = False
    app_logger.setLevel(_LOG_LEVEL)
    if app_logger.handlers:
        return
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter(_LOG_FORMAT))
    app_logger.addHandler(handler)
    app_logger.propagate = False


_setup_app_logging()


def _install_shutdown_signal_handlers() -> None:
    """在 uvicorn 之前挂上链式信号处理器：收到 SIGTERM/SIGINT 时**立刻**取消在跑诊断。

    为什么不能只靠 lifespan 的 finally：uvicorn 的关停顺序是"停止接收 → **等 BackgroundTask
    跑完** → 关闭 lifespan"。而我们要取消的正是它在等的那个 BackgroundTask —— 等它自己结束
    再取消就没意义了（实测：SIGTERM 后诊断还会继续跑 30s+ 才被处理）。

    做法：先调用 uvicorn 原有 handler，再同步触发取消与有界清理。
    """

    def _make_handler(previous):
        def _handler(signum, frame):
            # 先让 uvicorn 置退出标志（它自己的处理器），再同步做**有界**清理。
            # 不另开线程：守护线程会被解释器直接掐掉；非守护线程在 uvicorn 的退出路径上
            # 也不保证被等待（实测进程 1s 就退了，终态没写进去）。同步做最多阻塞 grace 秒，
            # 数据库不可用或进程被硬杀时仍依赖 reaper，不能承诺终态一定已写入。
            if callable(previous):
                previous(signum, frame)
            try:
                from .services.diagnostics import cancel_bus
                from .services.diagnostics.shutdown import shutdown_sync

                cancel_bus.mark_shutting_down()
                log.info("[shutdown] 收到信号 %s，同步取消在跑诊断（最多等待 5s 落库）", signum)
                shutdown_sync(grace_seconds=5.0)
            except Exception as exc:  # noqa: BLE001 - 信号处理器内绝不抛
                log.warning("[shutdown] 关停清理失败: %s", exc)

        return _handler

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            previous = signal.getsignal(sig)
            signal.signal(sig, _make_handler(previous))
        except Exception:  # noqa: BLE001 - 非主线程等场景忽略
            pass


@asynccontextmanager
def _housekeeping_once() -> None:
    """审计日志保留期 + 过期附件清理（启动时与每日一次）。"""
    from sqlmodel import Session

    from .core.database import engine
    from .services.audit import purge_old_audit_logs
    from .services.diagnostics.artifacts import purge_expired

    try:
        with Session(engine) as session:
            removed = purge_old_audit_logs(session, settings.audit_retention_days)
        if removed:
            log.info(
                "[housekeeping] 已清理 %s 条超过 %s 天的审计日志",
                removed,
                settings.audit_retention_days,
            )
    except Exception:  # noqa: BLE001 - 清理失败不能影响服务启动
        log.exception("[housekeeping] 审计日志清理失败")
    try:
        purge_expired()
    except Exception:  # noqa: BLE001
        log.exception("[housekeeping] 过期附件清理失败")


async def lifespan(app: FastAPI):
    # uvicorn 已用 dictConfig 配置过日志，这里再挂一次确保 app.* 不被禁用（见函数注释）。
    _setup_app_logging()
    if not settings.encryption_key:
        # 明文凭据只允许出现在本机开发：生产缺失时 config 已拒绝启动，这里只兜住 dev。
        log.warning(
            "[security] ENCRYPTION_KEY 未配置：连接器凭据将以明文存库（仅限开发环境）"
        )
    _install_shutdown_signal_handlers()
    init_db()
    await asyncio.to_thread(_housekeeping_once)
    # 收尸：上次进程被硬杀/关停超时留下的 running 报告，启动时收成终态（可恢复性如实标注）
    from .services.diagnostics.reaper import reap_stale_diagnoses

    reap_stale_diagnoses(minutes=1)
    # 审批工作流 checkpointer：PG 环境下持久化（重启不丢挂起的审批），失败降级内存版
    await init_persistent_checkpointer()
    async def dispatch_diagnoses():
        from .services.diagnostics.jobs import dispatch_pending
        while True:
            try:
                await asyncio.to_thread(dispatch_pending)
            except Exception as exc:
                log.warning("[diagnosis-outbox] reconcile error: %s", type(exc).__name__)
            await asyncio.sleep(2)
    dispatcher = asyncio.create_task(dispatch_diagnoses())
    async def reconcile_restarts():
        from .services.workflows.reliable import reconcile
        while True:
            try:await reconcile()
            except Exception:log.warning('[restart] 执行记录暂不可用，暂停派发')
            await asyncio.sleep(2)
    restart_dispatcher=asyncio.create_task(reconcile_restarts())
    async def reap_periodically():
        while True:
            await asyncio.sleep(30)
            await asyncio.to_thread(reap_stale_diagnoses)
            from app.services.diagnostics.runtime_events import reconcile_accounting
            try:
                await asyncio.to_thread(reconcile_accounting)
            except Exception:
                log.exception("[ledger] 账本补记暂不可用，下轮重试")
    reaper_task=asyncio.create_task(reap_periodically())
    async def housekeeping_periodically():
        while True:
            await asyncio.sleep(24 * 3600)
            await asyncio.to_thread(_housekeeping_once)
    housekeeping_task = asyncio.create_task(housekeeping_periodically())
    try:
        yield
    finally:
        restart_dispatcher.cancel()
        with suppress(asyncio.CancelledError):await restart_dispatcher
        dispatcher.cancel()
        with suppress(asyncio.CancelledError):
            await dispatcher
        housekeeping_task.cancel()
        with suppress(asyncio.CancelledError):
            await housekeeping_task
        # 关停：先拒绝新诊断，再主动取消在跑诊断、有界等待它们把可恢复历史落库。
        # （硬杀 SIGKILL / 宽限期耗尽 → 由 reaper 标 failed 且 resumable=false，不谎称可恢复）
        from .services.diagnostics.shutdown import graceful_shutdown_diagnoses

        reaper_task.cancel()
        with suppress(asyncio.CancelledError):
            await reaper_task
        await graceful_shutdown_diagnoses()
        await shutdown_checkpointer()


app = FastAPI(
    title="智能运维平台 · 控制面",
    description="多租户 AIOps 控制面：注册系统 → 连接器探活 → AI 诊断",
    version="0.2.0",
    lifespan=lifespan,
)

# 鉴权走 Authorization Bearer，不依赖 Cookie：默认放开来源但不允许凭证。
# 配置了 CORS_ORIGINS（逗号分隔）后收敛到白名单，并允许 credentials。
_cors_origins = [item.strip() for item in (settings.cors_origins or "").split(",") if item.strip()]
app.add_middleware(ReportSizeLimit)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins or ["*"],
    allow_credentials=bool(_cors_origins),
    allow_methods=["*"],
    allow_headers=["*"],
)

for router in ROUTERS:
    app.include_router(router)


@app.get("/healthz", tags=["meta"])
def healthz():
    return {"status": "ok"}


# Validation errors must not echo password/proof inputs back to browsers or logs.
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
@app.exception_handler(RequestValidationError)
async def safe_validation_error(request, exc):
    errors = [{'loc': error.get('loc'), 'msg': error.get('msg'), 'type': error.get('type')} for error in exc.errors()]
    return JSONResponse(status_code=422, content={'detail': errors})
