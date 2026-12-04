from . import (
    business_mysql,
    external_reports,
    prometheus_access,
    prometheus_connection,
    operation_confirmations,
    analytics,
    audit,
    auth,
    changes,
    collector_exec,
    collector_gateway,
    collectors,
    diagnose,
    diagnosis_chats,
    feishu_webhook,
    health,
    improvements,
    incidents,
    internal_agent_tools,
    internal_collector,
    knowledge_base,
    messages,
    metrics,
    openapi,
    ops_metrics,
    systems,
    tokens,
    websocket,
    workflow,
    workflow_pending,
)

from app.core.config import settings

COLLECTOR_ROUTERS = (collectors.router, collector_gateway.router, collector_exec.router,
                     internal_collector.router, websocket.router)

BASE_ROUTERS = (
    business_mysql.router,
    external_reports.router,
    prometheus_access.router,
    prometheus_connection.router,
    operation_confirmations.router,
    analytics.router,
    audit.router,
    auth.router,
    systems.router,
    health.router,
    improvements.router,
    changes.router,
    knowledge_base.router,
    diagnose.router,
    diagnosis_chats.router,
    incidents.router,
    internal_agent_tools.router,
    messages.router,
    metrics.router,
    ops_metrics.router,
    openapi.router,
    tokens.router,
    workflow.router,
    workflow_pending.router,
    feishu_webhook.router,
)

def enabled_routers():
    return BASE_ROUTERS + (COLLECTOR_ROUTERS if settings.collector_enabled else ())


ROUTERS = enabled_routers()


__all__ = [
    "ROUTERS",
    "analytics",
    "audit",
    "auth",
    "systems",
    "health",
    "improvements",
    "diagnose",
    "collectors",
    "collector_gateway",
    "collector_exec",
    "messages",
    "metrics",
    "openapi",
    "ops_metrics",
    "tokens",
    "workflow",
    "websocket",
    "feishu_webhook",
]
