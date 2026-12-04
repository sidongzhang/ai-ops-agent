"""数据库引擎与会话。

统一使用 Postgres（deploy/docker-compose.yml 的 platform-db，含 pgvector），
启动时自动执行 alembic 迁移；未配置 DATABASE_URL 时回退 SQLite（无 Docker 兜底）。
"""
from pathlib import Path
from sqlalchemy import inspect
from sqlmodel import SQLModel, Session, create_engine

from .config import settings

def connection_options(url: str) -> dict:
    if url.startswith("sqlite"):
        return {"check_same_thread": False}
    # Models use UTC datetimes in timestamp-without-time-zone columns. PostgreSQL
    # otherwise casts aware inputs through its server timezone (+08 on server64),
    # making outbox jobs appear eight hours in the future to the UTC scheduler.
    return {"options": "-c timezone=UTC"}


_connect_args = connection_options(settings.database_url)
engine = create_engine(settings.database_url, echo=False, connect_args=_connect_args)

_SQLITE_REQUIRED_COLUMNS = {
    "diagnosis_chat": {"interaction_mode": "VARCHAR(16) DEFAULT 'auto' NOT NULL"},
    "diagnosis_run_state": {
        "engine": "VARCHAR DEFAULT 'pydantic' NOT NULL",
        "engine_version": "VARCHAR DEFAULT '' NOT NULL",
        "history_schema_version": "INTEGER DEFAULT 1 NOT NULL",
    },
    "systems": {
        "restart_policy": "JSON DEFAULT '{}'",
    },
    "action_workflows": {
        "requested_by_user_id": "INTEGER",
        "approved_by_user_id": "INTEGER",
        "target_service": "VARCHAR DEFAULT ''",
        "target_resource": "VARCHAR DEFAULT ''",
        "execution_mode": "VARCHAR DEFAULT ''",
        "approved_at": "DATETIME",
        "executed_at": "DATETIME",
    },
    "diagnosis_reports": {
        "answer_draft": "JSON",
        "knowledge_refs": "JSON DEFAULT '[]'",
        "feedback": "VARCHAR DEFAULT ''",
        "feedback_note": "VARCHAR DEFAULT ''",
        "feedback_at": "DATETIME",
        "runner_id": "VARCHAR DEFAULT ''",
        "runner_heartbeat_at": "DATETIME",
        "usage_complete": "BOOLEAN DEFAULT 1",
        "usage_gap_reason": "VARCHAR DEFAULT ''",
        "cost_usd_estimated": "NUMERIC",
        "price_table_version": "VARCHAR DEFAULT ''",
        "cancel_requested_at": "DATETIME",
        "cancelled_at": "DATETIME",
        "cancel_phase": "VARCHAR DEFAULT ''",
        "resumed_from_report_id": "INTEGER",
    },
    "diagnosis_usage_ledger": {"attempt_id": "VARCHAR(100)"},
    "system_messages": {
        "incident_id": "INTEGER",
    },
}


def _ensure_sqlite_schema() -> None:
    with engine.begin() as conn:
        inspector = inspect(conn)
        table_names = set(inspector.get_table_names())
        for table_name, columns in _SQLITE_REQUIRED_COLUMNS.items():
            if table_name not in table_names:
                continue
            existing_columns = {column["name"] for column in inspector.get_columns(table_name)}
            for column_name, ddl in columns.items():
                if column_name in existing_columns:
                    continue
                conn.exec_driver_sql(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {ddl}")
        if "diagnosis_reports" in table_names:
            conn.exec_driver_sql("CREATE UNIQUE INDEX IF NOT EXISTS uq_diagnosis_resumed_from ON diagnosis_reports (resumed_from_report_id)")
        if "diagnosis_usage_ledger" in table_names:
            conn.exec_driver_sql("CREATE UNIQUE INDEX IF NOT EXISTS ix_diagnosis_usage_ledger_attempt_id ON diagnosis_usage_ledger(attempt_id)")


def init_db():
    from app import models  # noqa: F401  # 注册所有模型到 metadata
    if settings.database_url.startswith("sqlite"):
        # SQLite 兜底（无 Docker 时的开发模式）：直接 create_all，无需 alembic
        SQLModel.metadata.create_all(engine)
        _ensure_sqlite_schema()
    else:
        # Postgres：启动时自动执行 alembic 迁移（幂等，已是 head 则无操作）
        _run_alembic_upgrade()
    from app.services.incidents.service import backfill_incidents

    with Session(engine) as session:
        from app.services.workflows.confirmation import migrate_explicit_grants, migrate_unsent_confirmations
        migrate_explicit_grants(session)
        migrate_unsent_confirmations(session)
        backfill_incidents(session)
        from app.services.external_reports import backfill
        backfill(session)


def _run_alembic_upgrade() -> None:
    from alembic import command
    from alembic.config import Config

    ini_path = Path(__file__).resolve().parents[2] / "alembic.ini"
    cfg = Config(str(ini_path))
    # alembic 默认会在 upgrade 时调用 fileConfig，而它以 disable_existing_loggers=True 行事，
    # 会把启动前已存在的 uvicorn / app.* logger **全部禁用** —— 表现为启动后应用日志（诊断耗时、
    # token、缓存命中、成本、工具链）与 uvicorn 访问日志一起消失。这里显式关闭日志重配。
    cfg.attributes["configure_logger"] = False
    command.upgrade(cfg, "head")


def get_session():
    with Session(engine) as session:
        yield session
