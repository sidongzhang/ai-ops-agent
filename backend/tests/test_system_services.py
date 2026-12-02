import tempfile
import unittest
import importlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from sqlmodel import Session, SQLModel, create_engine, select

from app.core.deps import require_operator
from app.models.auth import User
from app.models.messages import SystemMessage
from app.models.notifications import NotificationDelivery
from app.models.systems import MonitoredSystem, Service
from app.models.tokens import SystemToken
from app.models.workflows import ActionWorkflow
from app.models.audit import AuditLog
from app.models.diagnostics import DiagnosisReport
from app.models import Collector as CollectorExport
from app.schemas import (
    MonitoringConfig,
    NotifyConfig,
    RestartPolicyUpdate,
    ServiceIn,
    SystemCreate,
    WorkflowDecision,
    WorkflowStart,
)
from app.schemas.diagnostics import (
    DiagnosticTemplateSettingsUpdate,
    DiagnoseResponse,
)
from app.schemas.collectors import CollectorCreate, CollectorReport
from app.schemas.health import HealthItem
from app.schemas.tokens import SystemTokenCreate
from app.schemas.openapi import OpenAlertIn, OpenHealthIn, OpenMessageIn
from app.schemas.openapi import OpenProductionReportIn
from app.schemas import CollectorExecRequest
from app.services.collectors.exec import execute_collector_command, select_online_collector
from app.services.collectors.service import build_collector_bundle, create_collector, delete_collector, record_collector_report
from app.services.data_analysis import (
    analyze_system_data,
    is_data_analysis_question,
    run_readonly_query,
)
import app.services.data_analysis as data_analysis_service
from app.services.diagnostics.service import (
    diagnose_system,
    list_diagnostic_templates,
    update_diagnostic_templates,
)
from app.services.monitoring.health import get_system_health
from app.schemas.systems import SystemOut
from app.services.monitoring import metrics as monitoring_service
from app.services.notifications import webhook as feishu_webhook_service
from app.services.workflows import service as workflow_service
from app.services.workflows import execution as workflow_execution
from app.services.diagnostics import service as diagnose_service
from app.services.descriptors.builder import system_to_descriptor
from app.services.descriptors.prompt import build_prompt
from app.agent.diagnostics import models as diagnose_models
from app.agent.diagnostics.runner import DiagnosisRun
from app.services.monitoring.metrics import collect_http_services, find_prometheus_url
from app.services.notifications.config import merge_notify_config, send_test_notification
from app.services.notifications import alerts as alerts_service
from app.services.notifications.alerts import alert_if_needed, send_alert_channel_with_retry
from app.services.notifications.deliveries import list_message_deliveries
from app.services.messages import (
    ack_message,
    build_alert_suggestion,
    create_alert_message,
    resolve_message,
    retry_message_processing,
    retry_failed_notifications,
)
from app.services.systems import service as systems_service
from app.services.systems import lifecycle as systems_lifecycle
from app.services.systems.restart import annotate_restart_action, build_restart_capability
from app.services.systems.service import create_system, update_notify, update_restart_policy
from app.repositories.systems import list_enabled_services_for_system
from app.services.tokens import create_system_token, delete_system_token, list_system_tokens, revoke_system_token
from app.services.audit import list_audit_logs, record_audit_event
import app.services.openapi as openapi_service
import app.services.message_processing as message_processing_service

from app.services.openapi import (
    get_open_message_by_request_id,
    list_open_messages,
    submit_open_alert,
    submit_open_health,
    submit_open_message,
    submit_open_production_report,
    update_open_message_status,
)
from app.services.message_processing import process_message_by_id
from app.services.analytics import get_efficiency_analytics
from collector import ws_client as collector_ws_client
from shared.connectors import prometheus as prometheus_connector_module
from shared.connectors.prometheus import PrometheusConnector


class _FakeFeishuClient:
    sent = []

    def __init__(self, app_id: str, app_secret: str):
        self.app_id = app_id
        self.app_secret = app_secret

    def send_test(self, chat_id: str, system_name: str) -> None:
        self.__class__.sent.append((self.app_id, self.app_secret, chat_id, system_name))


class _FakeResponse:
    def __init__(self, status_code: int):
        self.status_code = status_code


class SystemServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        db_path = Path(tmpdir.name) / "test.db"
        self.engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
        SQLModel.metadata.create_all(self.engine)

    def test_viewer_cannot_pass_operator_write_guard(self) -> None:
        viewer = User(id=7, email="viewer@example.com", hashed_password="x", org_id=1, role="viewer")
        operator = User(id=8, email="operator@example.com", hashed_password="x", org_id=1, role="operator")

        from fastapi import HTTPException
        with self.assertRaises(HTTPException):
            require_operator(viewer)
        self.assertIs(require_operator(operator), operator)

    def test_create_system_masks_sensitive_fields(self) -> None:
        body = SystemCreate(
            key="prod-api",
            name="生产 API",
            infra={"api_key": "secret-token", "region": "cn"},
            services=[],
        )
        with Session(self.engine) as session:
            created = create_system(session, 1, body)

        self.assertEqual(created.key, "prod-api")
        self.assertEqual(created.infra["api_key"], "***")
        self.assertEqual(created.infra["region"], "cn")

    def test_update_notify_keeps_secret_when_placeholder_used(self) -> None:
        with Session(self.engine) as session:
            system = MonitoredSystem(
                org_id=1,
                key="prod-api",
                name="生产 API",
                notify={
                    "type": "feishu",
                    "app_id": "cli_123",
                    "app_secret": "real-secret",
                    "chat_id": "oc_old",
                },
            )
            session.add(system)
            session.commit()
            session.refresh(system)

            result = update_notify(
                session,
                system.id,
                1,
                NotifyConfig(
                    type="feishu",
                    app_id="cli_123",
                    app_secret="***",
                    chat_id="oc_new",
                ),
            )

            session.refresh(system)

        self.assertEqual(result["app_secret"], "***")
        self.assertEqual(result["chat_id"], "oc_new")
        # 落库值可能是密文（配置了 ENCRYPTION_KEY 时），契约是"能解回原文"而不是"必须是明文"
        from app.core.security import decrypt_sensitive_fields

        self.assertEqual(decrypt_sensitive_fields(system.notify)["app_secret"], "real-secret")

    def test_legacy_policy_cannot_restore_implicit_owner_authority(self) -> None:
        with Session(self.engine) as session:
            owner = User(email="owner@example.com", hashed_password="x", org_id=1, role="owner")
            system = MonitoredSystem(org_id=1,key="prod-api",name="生产 API",restart_policy={"operation_grants_version":1,"operation_grants":[]})
            session.add(owner); session.add(system); session.commit()
            with self.assertRaisesRegex(PermissionError,"旧重启名单入口已停用"):
                update_restart_policy(session,system.id,1,owner,RestartPolicyUpdate(authorized_user_ids=[owner.id]))
            from app.services.systems.restart import has_restart_permission
            self.assertFalse(has_restart_permission(owner,system))

    def test_service_draft_requires_probe_before_enable(self) -> None:
        class _FakeConnector:
            def __init__(self, service, descriptor):
                self.service = service
                self.descriptor = descriptor

            def health(self):
                return True, f"{self.service['name']} reachable"

        original_get_connector = systems_lifecycle.get_connector
        try:
            systems_lifecycle.get_connector = lambda service, descriptor: _FakeConnector(service, descriptor)
            with Session(self.engine) as session:
                system = MonitoredSystem(org_id=1, key="prod-api", name="生产 API", local=True)
                session.add(system)
                session.commit()
                session.refresh(system)

                draft = systems_service.add_service(
                    session,
                    system.id,
                    1,
                    ServiceIn(name="Redis", connector="tcp", config={"host": "127.0.0.1", "port": 6379}),
                )
                self.assertFalse(draft.enabled)
                self.assertEqual(list_enabled_services_for_system(session, system.id), [])

                with self.assertRaisesRegex(ValueError, "测试通过"):
                    systems_service.enable_service_draft(session, system.id, draft.id, 1)

                import asyncio
                result = asyncio.run(systems_service.test_service_draft(session, system.id, draft.id, 1))
                enabled = systems_service.enable_service_draft(session, system.id, draft.id, 1)
                stored_services = list_enabled_services_for_system(session, system.id)
                audit_events = list(session.exec(
                    select(AuditLog).where(AuditLog.target_id == str(draft.id))
                ))
        finally:
            systems_lifecycle.get_connector = original_get_connector

        self.assertTrue(result.ok)
        self.assertEqual(result.detail, "Redis reachable")
        self.assertTrue(enabled.enabled)
        self.assertEqual([service.name for service in stored_services], ["Redis"])
        self.assertEqual(
            [event.event_type for event in audit_events],
            ["service.draft_created", "service.probe_tested", "service.enabled"],
        )

    def test_updating_service_draft_invalidates_probe_result(self) -> None:
        class _FakeConnector:
            def health(self):
                return True, "reachable"

        original_get_connector = systems_lifecycle.get_connector
        try:
            systems_lifecycle.get_connector = lambda *args, **kwargs: _FakeConnector()
            with Session(self.engine) as session:
                system = MonitoredSystem(org_id=1, key="prod-api", name="生产 API", local=True)
                session.add(system)
                session.commit()
                session.refresh(system)
                draft = systems_service.add_service(
                    session,
                    system.id,
                    1,
                    ServiceIn(name="API", connector="http", config={"health_url": "http://old/health"}),
                )
                import asyncio
                asyncio.run(systems_service.test_service_draft(session, system.id, draft.id, 1))
                updated = systems_service.update_service_draft(
                    session,
                    system.id,
                    draft.id,
                    1,
                    ServiceIn(name="API", connector="http", config={"health_url": "http://new/health"}),
                )
                with self.assertRaisesRegex(ValueError, "测试通过"):
                    systems_service.enable_service_draft(session, system.id, draft.id, 1)
        finally:
            systems_lifecycle.get_connector = original_get_connector

        self.assertEqual(updated.probe_status, "draft")
        self.assertIsNone(updated.tested_at)

    def test_remote_service_draft_uses_collector_command(self) -> None:
        import asyncio

        collector = CollectorExport(
            id=9,
            org_id=1,
            system_id=1,
            name="remote-agent",
            token_hash="hash",
        )
        calls: list[tuple[int, str, dict]] = []
        original_primary = systems_lifecycle.get_primary_collector
        original_is_connected = systems_lifecycle.manager.is_connected
        original_send = systems_lifecycle.manager.send_command
        try:
            systems_lifecycle.get_primary_collector = lambda *args, **kwargs: collector
            systems_lifecycle.manager.is_connected = lambda collector_id: collector_id == collector.id

            async def _fake_send(collector_id, cmd, args=None, timeout=30.0):
                calls.append((collector_id, cmd, args or {}))
                return {
                    "ok": True,
                    "result": [{"name": "Remote API", "ok": True, "detail": "remote-ok"}],
                }

            systems_lifecycle.manager.send_command = _fake_send

            with Session(self.engine) as session:
                system = MonitoredSystem(org_id=1, key="remote-api", name="远程 API", local=False)
                session.add(system)
                session.commit()
                session.refresh(system)
                draft = systems_service.add_service(
                    session,
                    system.id,
                    1,
                    ServiceIn(name="Remote API", connector="http", config={"health_url": "http://127.0.0.1:8000/healthz"}),
                )
                result = asyncio.run(systems_service.test_service_draft(session, system.id, draft.id, 1))
        finally:
            systems_lifecycle.get_primary_collector = original_primary
            systems_lifecycle.manager.is_connected = original_is_connected
            systems_lifecycle.manager.send_command = original_send

        self.assertTrue(result.ok)
        self.assertEqual(result.detail, "remote-ok")
        self.assertEqual(calls, [(collector.id, "health_check", {"service": "Remote API"})])

    def test_create_system_rejects_service_that_fails_probe(self) -> None:
        class _FailedConnector:
            def health(self):
                return False, "connection refused"

        original_get_connector = systems_lifecycle.get_connector
        try:
            systems_lifecycle.get_connector = lambda *args, **kwargs: _FailedConnector()
            with Session(self.engine) as session:
                with self.assertRaisesRegex(ValueError, "测试未通过"):
                    create_system(
                        session,
                        1,
                        SystemCreate(
                            key="broken-system",
                            name="异常系统",
                            local=True,
                            services=[
                                ServiceIn(
                                    name="API",
                                    connector="http",
                                    config={"health_url": "http://127.0.0.1:1/health"},
                                )
                            ],
                        ),
                    )
                systems = session.exec(
                    select(MonitoredSystem).where(MonitoredSystem.key == "broken-system")
                ).all()
        finally:
            systems_lifecycle.get_connector = original_get_connector

        self.assertEqual(systems, [])

    def test_remote_system_can_register_services_before_collector_probe(self) -> None:
        with Session(self.engine) as session:
            created = create_system(
                session,
                1,
                SystemCreate(
                    key="remote-before-collector",
                    name="远程业务系统",
                    local=False,
                    services=[ServiceIn(name="Spring API", connector="http", config={"health_url": "http://private/health"})],
                ),
            )

        self.assertEqual(len(created.services), 1)
        self.assertFalse(created.services[0].enabled)
        self.assertEqual(created.services[0].probe_status, "waiting_collector")

    def test_monitoring_config_is_persisted_in_system(self) -> None:
        with Session(self.engine) as session:
            system = MonitoredSystem(org_id=1, key="monitoring", name="巡检系统")
            session.add(system)
            session.commit()
            session.refresh(system)
            updated = systems_service.update_monitoring_config(
                session,
                system.id,
                1,
                MonitoringConfig(enabled=False, interval_seconds=300),
            )
            session.refresh(system)

        self.assertFalse(updated.enabled)
        self.assertEqual(systems_service.get_monitoring_config(system).interval_seconds, 300)


class NotifyServiceTests(unittest.TestCase):
    def test_merge_notify_config_supports_multiple_channels(self) -> None:
        merged = merge_notify_config(
            NotifyConfig(
                type="none",
                channels=["email", "feishu"],
                app_id="cli_123",
                app_secret="sec",
                chat_id="oc_1",
                email_to="ops@example.com",
                smtp_host="smtp.example.com",
                smtp_username="ops@example.com",
                smtp_password="mail-secret",
                smtp_from="ops@example.com",
            ),
            {},
        )
        self.assertEqual(merged["channels"], ["feishu", "email"])
        self.assertEqual(merged["type"], "feishu")

    def test_merge_notify_config_preserves_existing_secret(self) -> None:
        merged = merge_notify_config(
            NotifyConfig(type="feishu", app_id="cli_123", app_secret="***", chat_id="oc_new"),
            {"type": "feishu", "app_id": "cli_123", "app_secret": "enc:stored", "chat_id": "oc_old"},
        )
        self.assertEqual(merged["app_secret"], "enc:stored")
        self.assertEqual(merged["chat_id"], "oc_new")

    def test_merge_notify_config_preserves_existing_smtp_password(self) -> None:
        merged = merge_notify_config(
            NotifyConfig(
                type="email",
                email_to="ops@example.com",
                smtp_host="smtp.example.com",
                smtp_username="ops@example.com",
                smtp_password="***",
                smtp_from="ops@example.com",
            ),
            {
                "type": "email",
                "email_to": "old@example.com",
                "smtp_host": "smtp.example.com",
                "smtp_username": "ops@example.com",
                "smtp_password": "enc:stored-password",
                "smtp_from": "ops@example.com",
            },
        )
        self.assertEqual(merged["smtp_password"], "enc:stored-password")
        self.assertEqual(merged["email_to"], "ops@example.com")

    def test_notify_config_rejects_invalid_email(self) -> None:
        with self.assertRaisesRegex(ValueError, "收件邮箱格式"):
            NotifyConfig(
                type="email",
                channels=["email"],
                email_to="not-an-email",
                smtp_host="smtp.example.com",
                smtp_username="ops@example.com",
                smtp_password="mail-secret",
                smtp_from="ops@example.com",
            )

    def test_notify_config_rejects_invalid_webhook_url(self) -> None:
        with self.assertRaisesRegex(ValueError, "Webhook URL"):
            NotifyConfig(
                type="webhook",
                channels=["webhook"],
                webhook_url="ftp://example.com/hook",
            )

    def test_send_test_notification_dispatches_feishu(self) -> None:
        _FakeFeishuClient.sent.clear()
        send_test_notification(
            "订单系统",
            {"type": "feishu", "app_id": "cli_123", "app_secret": "sec", "chat_id": "oc_1"},
            feishu_client_cls=_FakeFeishuClient,
        )
        self.assertEqual(_FakeFeishuClient.sent, [("cli_123", "sec", "oc_1", "订单系统")])

    def test_alert_channel_retries_transient_failure(self) -> None:
        original_send = alerts_service.send_alert_channel
        attempts = []
        try:
            def fake_send(channel, cfg, system_name, failed_services):
                attempts.append(channel)
                if len(attempts) < 3:
                    return {"type": channel, "status": "failed", "detail": "temporary timeout"}
                return {"type": channel, "status": "success"}

            alerts_service.send_alert_channel = fake_send
            result = send_alert_channel_with_retry("email", {}, "订单系统", ["API"])
        finally:
            alerts_service.send_alert_channel = original_send

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["attempts"], 3)

    def test_alert_channel_does_not_retry_permanent_failure(self) -> None:
        original_send = alerts_service.send_alert_channel
        attempts = []
        try:
            def fake_send(channel, cfg, system_name, failed_services):
                attempts.append(channel)
                return {
                    "type": channel,
                    "status": "failed",
                    "detail": "配置不完整",
                    "retryable": False,
                }

            alerts_service.send_alert_channel = fake_send
            result = send_alert_channel_with_retry("email", {}, "订单系统", ["API"])
        finally:
            alerts_service.send_alert_channel = original_send

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["attempts"], 1)

    def test_send_test_notification_rejects_empty_webhook(self) -> None:
        with self.assertRaisesRegex(ValueError, "webhook_url"):
            send_test_notification("订单系统", {"type": "webhook"})

    def test_send_test_notification_checks_webhook_status(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "Webhook 返回 500"):
            send_test_notification(
                "订单系统",
                {"type": "webhook", "webhook_url": "https://example.test/hook"},
                webhook_post=lambda *args, **kwargs: _FakeResponse(500),
            )

    def test_send_test_notification_dispatches_email(self) -> None:
        sent = []
        send_test_notification(
            "订单系统",
            {"type": "email", "email_to": "ops@example.com", "smtp_host": "smtp.example.com", "smtp_from": "ops@example.com"},
            email_sender=lambda cfg, subject, body: sent.append((cfg, subject, body)),
        )
        self.assertEqual(sent[0][0]["email_to"], "ops@example.com")
        self.assertIn("订单系统", sent[0][1])


class MessageServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        db_path = Path(tmpdir.name) / "messages.db"
        self.engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
        SQLModel.metadata.create_all(self.engine)

    def test_create_alert_message_records_failed_services(self) -> None:
        with Session(self.engine) as session:
            system = MonitoredSystem(org_id=1, key="prod-api", name="生产 API")
            session.add(system)
            session.commit()
            session.refresh(system)

            message = create_alert_message(session, system, ["Redis", "MySQL"])
            session.commit()
            session.refresh(message)

        self.assertEqual(message.message_type, "alert")
        self.assertEqual(message.status, "unread")
        self.assertIn("Redis", message.summary)
        self.assertIn("MySQL", message.summary)
        self.assertTrue(message.suggestion)

    def test_alert_suggestions_include_service_specific_recovery_steps(self) -> None:
        suggestions = build_alert_suggestion(["Redis", "Kafka", "Spring API"])

        self.assertTrue(any("内存占用" in item for item in suggestions))
        self.assertTrue(any("消费者组积压" in item for item in suggestions))
        self.assertTrue(any("ERROR/Exception" in item for item in suggestions))

    def test_message_ack_and_resolve_update_status(self) -> None:
        with Session(self.engine) as session:
            system = MonitoredSystem(org_id=1, key="prod-api", name="生产 API")
            session.add(system)
            session.commit()
            session.refresh(system)
            message = create_alert_message(session, system, ["Redis"])
            session.commit()
            message_id = message.id

            acknowledged = ack_message(session, message_id, 1, actor_id="7")
            self.assertEqual(acknowledged.status, "acknowledged")
            self.assertIsNotNone(acknowledged.ack_at)

            resolved = resolve_message(session, message_id, 1, actor_id="7")
            self.assertEqual(resolved.status, "resolved")
            self.assertIsNotNone(resolved.resolved_at)
            audit_events = list(session.exec(
                select(AuditLog).where(AuditLog.target_id == str(message_id))
            ))

        self.assertEqual([event.event_type for event in audit_events], ["message.acknowledged", "message.resolved"])
        self.assertEqual(audit_events[0].actor_id, "7")
    def test_alert_if_needed_creates_system_message(self) -> None:
        with Session(self.engine) as session:
            system = MonitoredSystem(
                org_id=1,
                key="prod-api",
                name="生产 API",
                last_health={"services": [{"name": "Redis", "ok": True}]},
                notify={"type": "none"},
            )
            session.add(system)
            session.commit()
            session.refresh(system)

            alert_if_needed(
                system,
                [{"name": "Redis", "ok": False, "detail": "connection refused"}],
                session,
            )
            session.commit()

            messages = list(session.exec(
                select(SystemMessage).where(SystemMessage.system_id == system.id)
            ))

        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].message_type, "alert")
        self.assertIn("Redis", messages[0].summary)

    def test_alert_if_needed_auto_resolves_after_all_failed_services_recover(self) -> None:
        with Session(self.engine) as session:
            system = MonitoredSystem(
                org_id=1,
                key="prod-api",
                name="生产 API",
                last_health={
                    "services": [
                        {"name": "Redis", "ok": True},
                        {"name": "MySQL", "ok": True},
                    ]
                },
                notify={"type": "none"},
            )
            session.add(system)
            session.commit()
            session.refresh(system)
            alert_if_needed(
                system,
                [
                    {"name": "Redis", "ok": False, "detail": "down"},
                    {"name": "MySQL", "ok": False, "detail": "down"},
                ],
                session,
            )
            system.last_health = {
                "services": [
                    {"name": "Redis", "ok": False},
                    {"name": "MySQL", "ok": False},
                ]
            }
            session.add(system)
            session.commit()
            alert_if_needed(
                system,
                [
                    {"name": "Redis", "ok": True, "detail": "ok"},
                    {"name": "MySQL", "ok": True, "detail": "ok"},
                ],
                session,
            )
            session.commit()
            message = session.exec(
                select(SystemMessage).where(SystemMessage.system_id == system.id)
            ).one()

        self.assertEqual(message.status, "resolved")
        self.assertIsNotNone(message.resolved_at)
        self.assertIn("已恢复", message.summary)

    def test_alert_if_needed_records_webhook_channel_status(self) -> None:
        original_post = alerts_service.httpx.post
        try:
            alerts_service.httpx.post = lambda *args, **kwargs: _FakeResponse(200)
            with Session(self.engine) as session:
                system = MonitoredSystem(
                    org_id=1,
                    key="prod-api",
                    name="生产 API",
                    last_health={"services": [{"name": "API", "ok": True}]},
                    notify={"type": "webhook", "webhook_url": "https://example.test/hook"},
                )
                session.add(system)
                session.commit()
                session.refresh(system)

                alert_if_needed(
                    system,
                    [{"name": "API", "ok": False, "detail": "HTTP 500"}],
                    session,
                )
                session.commit()

                stored = session.exec(
                    select(SystemMessage).where(SystemMessage.system_id == system.id)
                ).one()
                delivery_audit = session.exec(
                    select(AuditLog).where(AuditLog.event_type == "notification.delivered")
                ).one()
                deliveries = session.exec(
                    select(NotificationDelivery).where(NotificationDelivery.message_id == stored.id)
                ).all()
        finally:
            alerts_service.httpx.post = original_post

        self.assertEqual([channel["type"] for channel in stored.channels], ["web", "webhook"])
        self.assertTrue(all(channel["status"] == "success" for channel in stored.channels))
        self.assertEqual(stored.channels[1]["attempts"], 1)
        self.assertEqual([item.channel for item in deliveries], ["web", "webhook"])
        self.assertEqual(deliveries[1].recipient, "https://example.test/hook")
        self.assertIn("API", deliveries[1].body)
        self.assertEqual(deliveries[1].status, "success")
        self.assertEqual(delivery_audit.status, "success")
        self.assertEqual(delivery_audit.output["failed_channels"], [])

    def test_notification_delivery_history_is_org_scoped(self) -> None:
        with Session(self.engine) as session:
            own_message = SystemMessage(org_id=1, system_id=1, title="自己的告警")
            other_message = SystemMessage(org_id=2, system_id=2, title="其他组织告警")
            session.add(own_message)
            session.add(other_message)
            session.commit()
            session.refresh(own_message)
            session.refresh(other_message)
            session.add(NotificationDelivery(
                org_id=1,
                system_id=1,
                message_id=own_message.id,
                channel="email",
                recipient="ops@example.com",
                subject="告警",
                body="自己的通知内容",
                status="success",
                attempts=1,
            ))
            session.add(NotificationDelivery(
                org_id=2,
                system_id=2,
                message_id=other_message.id,
                channel="email",
                recipient="other@example.com",
                subject="告警",
                body="其他组织通知内容",
                status="success",
                attempts=1,
            ))
            session.commit()

            own_deliveries = list_message_deliveries(session, message_id=own_message.id, org_id=1)
            cross_org_deliveries = list_message_deliveries(session, message_id=other_message.id, org_id=1)

        self.assertEqual([item.recipient for item in own_deliveries], ["ops@example.com"])
        self.assertEqual(cross_org_deliveries, [])

    def test_failed_notification_can_be_retried_and_audited(self) -> None:
        original_retry = alerts_service.send_alert_channel_with_retry
        try:
            alerts_service.send_alert_channel_with_retry = lambda channel, *args, **kwargs: {
                "type": channel,
                "status": "success",
                "attempts": 1,
                "last_attempt_at": "2026-07-10T00:00:00+00:00",
            }
            with Session(self.engine) as session:
                system = MonitoredSystem(
                    org_id=1,
                    key="prod-api",
                    name="生产 API",
                    notify={"type": "email", "channels": ["email"]},
                )
                session.add(system)
                session.commit()
                session.refresh(system)
                alert_message = create_alert_message(session, system, ["API"])
                alert_message.channels = [
                    {"type": "web", "status": "success", "attempts": 1},
                    {"type": "email", "status": "failed", "attempts": 3, "detail": "timeout"},
                ]
                session.add(alert_message)
                session.commit()
                session.refresh(alert_message)

                retried = retry_failed_notifications(
                    session,
                    alert_message.id,
                    1,
                    actor_id="7",
                )
                audit = session.exec(
                    select(AuditLog).where(AuditLog.event_type == "notification.retried")
                ).one()
                retry_delivery = session.exec(
                    select(NotificationDelivery).where(
                        NotificationDelivery.message_id == alert_message.id,
                        NotificationDelivery.channel == "email",
                    )
                ).one()
        finally:
            alerts_service.send_alert_channel_with_retry = original_retry

        email_result = next(channel for channel in retried.channels if channel["type"] == "email")
        self.assertEqual(email_result["status"], "success")
        self.assertEqual(email_result["attempts"], 4)
        self.assertEqual(retry_delivery.status, "success")
        self.assertTrue(retry_delivery.payload["retry"])
        self.assertEqual(audit.actor_id, "7")
        self.assertEqual(audit.status, "success")

    def test_retry_failed_message_processing_requeues_openapi_message(self) -> None:
        queued: list[int] = []
        original_enqueue = message_processing_service.enqueue_message_processing
        try:
            message_processing_service.enqueue_message_processing = lambda message_id: queued.append(message_id)
            with Session(self.engine) as session:
                message = SystemMessage(
                    org_id=1,
                    system_id=1,
                    message_type="daily_report",
                    title="运行日报",
                    source="openapi",
                    related={
                        "request_id": "daily-failed",
                        "need_llm_process": True,
                        "processing_status": "failed",
                        "processing_error": "model timeout",
                    },
                )
                session.add(message)
                session.commit()
                session.refresh(message)

                retried = retry_message_processing(session, message.id, 1, actor_id="7")
                retried_id = retried.id
                retried_status = retried.related["processing_status"]
                audit = session.exec(
                    select(AuditLog).where(AuditLog.event_type == "message.processing_retried")
                ).one()
        finally:
            message_processing_service.enqueue_message_processing = original_enqueue

        self.assertEqual(retried_status, "queued")
        self.assertEqual(queued, [retried_id])
        self.assertEqual(audit.status, "success")
        self.assertEqual(audit.actor_id, "7")

    def test_retry_log_analysis_processing_requires_reupload(self) -> None:
        with Session(self.engine) as session:
            message = SystemMessage(
                org_id=1,
                system_id=1,
                message_type="log_analysis",
                title="日志分析",
                source="openapi",
                related={
                    "request_id": "log-failed",
                    "need_llm_process": True,
                    "processing_status": "failed",
                    "processing_error": "model timeout",
                },
            )
            session.add(message)
            session.commit()
            session.refresh(message)

            with self.assertRaisesRegex(ValueError, "重新上传日志"):
                retry_message_processing(session, message.id, 1, actor_id="7")


class SystemTokenServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        db_path = Path(tmpdir.name) / "tokens.db"
        self.engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
        SQLModel.metadata.create_all(self.engine)

    def test_create_list_and_revoke_system_token(self) -> None:
        with Session(self.engine) as session:
            system = MonitoredSystem(org_id=1, key="prod-api", name="生产 API")
            session.add(system)
            session.commit()
            session.refresh(system)

            created = create_system_token(
                session,
                system.id,
                1,
                SystemTokenCreate(
                    name="prod-token",
                    scopes=["alert:create", "health:push", "message:read", "message:send", "report:submit"],
                ),
            )

            listed = list_system_tokens(session, system.id, 1)
            revoked = revoke_system_token(session, system.id, created.id, 1)

        self.assertTrue(created.token.startswith("sys_"))
        self.assertEqual(
            created.scopes,
            ["alert:create", "health:push", "message:read", "message:send", "report:submit"],
        )
        self.assertEqual(len(listed), 1)
        self.assertFalse(hasattr(listed[0], "token"))
        self.assertEqual(revoked.status, "revoked")

    def test_delete_system_token_requires_revoke_then_removes_it(self) -> None:
        with Session(self.engine) as session:
            system = MonitoredSystem(org_id=1, key="delete-token", name="待删除系统")
            session.add(system)
            session.commit()
            session.refresh(system)
            created = create_system_token(session, system.id, 1, SystemTokenCreate(name="temporary"))

            with self.assertRaisesRegex(ValueError, "先禁用"):
                delete_system_token(session, system.id, created.id, 1)

            revoke_system_token(session, system.id, created.id, 1)
            delete_system_token(session, system.id, created.id, 1)
            self.assertEqual(list_system_tokens(session, system.id, 1), [])

    def test_submit_open_alert_is_idempotent_by_request_id(self) -> None:
        with Session(self.engine) as session:
            system = MonitoredSystem(org_id=1, key="prod-api", name="生产 API")
            session.add(system)
            session.commit()
            session.refresh(system)
            created = create_system_token(
                session,
                system.id,
                1,
                SystemTokenCreate(name="prod-token", scopes=["alert:create"]),
            )
            token_record = session.exec(
                select(SystemToken).where(SystemToken.id == created.id)
            ).one()

            body = OpenAlertIn(
                request_id="req-1",
                title="文件接收异常",
                summary="30 分钟没有新文件",
                need_llm_process=True,
                context={"service": "file-receiver"},
            )
            queued: list[int] = []
            original_enqueue = openapi_service.enqueue_message_processing
            try:
                openapi_service.enqueue_message_processing = lambda message_id: queued.append(message_id)
                first = submit_open_alert(session, system, token_record, body)
                second = submit_open_alert(session, system, token_record, body)
            finally:
                openapi_service.enqueue_message_processing = original_enqueue
            messages = list(session.exec(
                select(SystemMessage).where(SystemMessage.system_id == system.id)
            ))
            session.refresh(token_record)

        self.assertEqual(first.id, second.id)
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].source, "openapi")
        self.assertEqual(messages[0].related["request_id"], "req-1")
        self.assertEqual(messages[0].related["processing_status"], "queued")
        self.assertEqual(queued, [first.id])
        self.assertIsNotNone(token_record.last_used_at)
        with Session(self.engine) as session:
            audit_events = list(session.exec(
                select(AuditLog).where(AuditLog.system_id == system.id)
            ))
        self.assertIn("openapi.alert.created", [event.event_type for event in audit_events])
        self.assertNotIn("message.processed", [event.event_type for event in audit_events])

    def test_submit_open_health_updates_system_snapshot(self) -> None:
        with Session(self.engine) as session:
            system = MonitoredSystem(org_id=1, key="prod-api", name="生产 API")
            session.add(system)
            session.commit()
            session.refresh(system)
            created = create_system_token(
                session,
                system.id,
                1,
                SystemTokenCreate(name="prod-token", scopes=["health:push"]),
            )
            token_record = session.exec(select(SystemToken).where(SystemToken.id == created.id)).one()

            result = submit_open_health(
                session,
                system,
                token_record,
                OpenHealthIn(
                    request_id="health-1",
                    services=[HealthItem(name="API", ok=True, detail="ok", connector="http")],
                ),
            )
            session.refresh(system)

        self.assertTrue(result["ok"])
        self.assertTrue(result["healthy"])
        self.assertEqual(system.last_health["services"][0]["name"], "API")
        self.assertIsNotNone(system.last_report_at)
        with Session(self.engine) as session:
            audit = session.exec(
                select(AuditLog).where(AuditLog.event_type == "openapi.health.pushed")
            ).one()
        self.assertEqual(audit.output["healthy"], True)

    def test_open_message_query_is_limited_to_system(self) -> None:
        with Session(self.engine) as session:
            system = MonitoredSystem(org_id=1, key="prod-api", name="生产 API")
            other = MonitoredSystem(org_id=1, key="other", name="其他系统")
            session.add(system)
            session.add(other)
            session.commit()
            session.refresh(system)
            session.refresh(other)
            created = create_system_token(
                session,
                system.id,
                1,
                SystemTokenCreate(name="prod-token", scopes=["alert:create", "message:read"]),
            )
            token_record = session.exec(select(SystemToken).where(SystemToken.id == created.id)).one()

            own = submit_open_alert(
                session,
                system,
                token_record,
                OpenAlertIn(request_id="req-own", title="自己的告警"),
            )
            session.add(SystemMessage(
                org_id=1,
                system_id=other.id,
                message_type="alert",
                title="其他系统告警",
                source="openapi",
                related={"request_id": "req-other"},
            ))
            session.commit()

            listed = list_open_messages(session, system, limit=20)
            fetched = get_open_message_by_request_id(session, system, "req-own")

        self.assertEqual([item.id for item in listed.items], [own.id])
        self.assertEqual(listed.total, 1)
        self.assertEqual(fetched.id, own.id)

    def test_submit_open_message_and_report_use_message_center(self) -> None:
        with Session(self.engine) as session:
            system = MonitoredSystem(org_id=1, key="prod-api", name="生产 API")
            session.add(system)
            session.commit()
            session.refresh(system)
            created = create_system_token(
                session,
                system.id,
                1,
                SystemTokenCreate(name="prod-token", scopes=["message:send", "report:submit"]),
            )
            token_record = session.exec(select(SystemToken).where(SystemToken.id == created.id)).one()

            queued: list[int] = []
            original_enqueue = openapi_service.enqueue_message_processing
            try:
                openapi_service.enqueue_message_processing = lambda message_id: queued.append(message_id)
                message = submit_open_message(
                    session,
                    system,
                    token_record,
                    OpenMessageIn(request_id="msg-1", title="文件接收恢复", content="文件接收已恢复。"),
                    message_type="message",
                )
                daily = submit_open_message(
                    session,
                    system,
                    token_record,
                    OpenMessageIn(
                        request_id="daily-1",
                        title="运行日报",
                        summary="今日任务正常",
                        need_llm_process=True,
                    ),
                    message_type="daily_report",
                )
            finally:
                openapi_service.enqueue_message_processing = original_enqueue
            weekly = submit_open_message(
                session,
                system,
                token_record,
                OpenMessageIn(
                    request_id="weekly-1",
                    title="运行周报",
                    summary="本周稳定",
                ),
                message_type="weekly_report",
            )
            duplicate = submit_open_message(
                session,
                system,
                token_record,
                OpenMessageIn(request_id="daily-1", title="运行日报", summary="今日任务正常", need_llm_process=True),
                message_type="daily_report",
            )
            message_type = message.message_type
            daily_type = daily.message_type
            duplicate_id = duplicate.id
            daily_id = daily.id
            daily_request_id = daily.related["request_id"]
            daily_processing_status = daily.related["processing_status"]
            daily_diagnosis = daily.diagnosis
            weekly_page = list_open_messages(session, system, message_type="weekly_report")
            processed = process_message_by_id(daily.id, self.engine)
            session.refresh(daily)
            processed_status = daily.related["processing_status"]
            processed_mode = daily.related.get("processing_mode", "source")
            processed_diagnosis = daily.diagnosis

        self.assertEqual(message_type, "message")
        self.assertEqual(daily_type, "daily_report")
        self.assertEqual(weekly.message_type, "weekly_report")
        self.assertEqual([item.id for item in weekly_page.items], [weekly.id])
        self.assertEqual(weekly_page.total, 1)
        self.assertEqual(duplicate_id, daily_id)
        self.assertEqual(daily_request_id, "daily-1")
        self.assertEqual(daily_processing_status, "not_required")
        self.assertEqual(queued, [])
        self.assertIn("已接收", daily_diagnosis)
        self.assertTrue(processed["ok"])
        self.assertEqual(processed_status, "not_required")
        self.assertEqual(processed_mode, "source")
        self.assertIn("原始数据", processed_diagnosis)

    def test_external_system_can_update_message_status_by_request_id(self) -> None:
        with Session(self.engine) as session:
            system = MonitoredSystem(org_id=1, key="prod-api", name="生产 API")
            session.add(system)
            session.commit()
            session.refresh(system)
            created = create_system_token(
                session,
                system.id,
                1,
                SystemTokenCreate(name="prod-token", scopes=["message:send", "message:write"]),
            )
            token_record = session.exec(select(SystemToken).where(SystemToken.id == created.id)).one()
            created_message = submit_open_message(
                session,
                system,
                token_record,
                OpenMessageIn(request_id="msg-status-1", title="待确认消息"),
                message_type="message",
            )

            read_message = update_open_message_status(session, system, token_record, "msg-status-1", "read")
            read_status = read_message.status
            acked_message = update_open_message_status(session, system, token_record, "msg-status-1", "acknowledged")
            acked_status = acked_message.status
            resolved_message = update_open_message_status(session, system, token_record, "msg-status-1", "resolved")
            resolved_status = resolved_message.status

        self.assertEqual(created_message.id, resolved_message.id)
        self.assertEqual(read_status, "read")
        self.assertEqual(acked_status, "acknowledged")
        self.assertEqual(resolved_status, "resolved")

    def test_production_report_is_queued_for_ai_processing_and_notification(self) -> None:
        queued: list[int] = []
        original_enqueue = openapi_service.enqueue_message_processing
        try:
            openapi_service.enqueue_message_processing = lambda message_id: queued.append(message_id)
            with Session(self.engine) as session:
                system = MonitoredSystem(org_id=1, key="prod-api", name="生产 API")
                session.add(system)
                session.commit()
                session.refresh(system)
                created = create_system_token(
                    session,
                    system.id,
                    1,
                    SystemTokenCreate(name="prod-token", scopes=["report:submit"]),
                )
                token_record = session.exec(select(SystemToken).where(SystemToken.id == created.id)).one()

                report = submit_open_production_report(
                    session,
                    system,
                    token_record,
                    OpenProductionReportIn(
                        request_id="prod-daily-1",
                        title="订单生产日报",
                        period="2026-07-15",
                        summary="订单处理 1000 笔，失败 3 笔",
                        data={"total": 1000, "failed": 3},
                        context={"biz": "order"},
                    ),
                    message_type="daily_report",
                )
        finally:
            openapi_service.enqueue_message_processing = original_enqueue

        self.assertEqual(report.message_type, "daily_report")
        self.assertTrue(report.related["external_report_id"])
        self.assertFalse(report.related["need_llm_process"])
        self.assertEqual(report.related["processing_status"], "not_required")
        self.assertEqual(queued, [])


class EfficiencyAnalyticsTests(unittest.TestCase):
    def setUp(self) -> None:
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        db_path = Path(tmpdir.name) / "analytics.db"
        self.engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
        SQLModel.metadata.create_all(self.engine)

    def test_efficiency_analytics_uses_org_scoped_product_events(self) -> None:
        now = datetime.now(timezone.utc)
        with Session(self.engine) as session:
            system = MonitoredSystem(org_id=1, key="orders", name="订单系统")
            other_system = MonitoredSystem(org_id=2, key="other", name="其他组织")
            session.add(system)
            session.add(other_system)
            session.commit()
            session.refresh(system)
            session.refresh(other_system)

            resolved_alert = SystemMessage(
                org_id=1,
                system_id=system.id,
                message_type="alert",
                title="API 异常",
                created_at=now - timedelta(hours=2),
                ack_at=now - timedelta(hours=1, minutes=50),
                resolved_at=now - timedelta(hours=1),
                status="resolved",
                channels=[
                    {"type": "web", "status": "success", "attempts": 1},
                    {"type": "email", "status": "success", "attempts": 2},
                ],
            )
            open_alert = SystemMessage(
                org_id=1,
                system_id=system.id,
                message_type="alert",
                title="Redis 异常",
                created_at=now - timedelta(minutes=30),
                channels=[{"type": "email", "status": "failed", "attempts": 3}],
            )
            foreign_alert = SystemMessage(
                org_id=2,
                system_id=other_system.id,
                message_type="alert",
                title="不应计入",
            )
            session.add(resolved_alert)
            session.add(open_alert)
            session.add(foreign_alert)
            session.add(AuditLog(
                org_id=1,
                system_id=system.id,
                event_type="diagnosis.completed",
                status="success",
                output={"duration_ms": 2500, "evidence_sources": ["Prometheus 指标"]},
                created_at=now - timedelta(minutes=20),
            ))
            session.add(AuditLog(
                org_id=1,
                system_id=system.id,
                event_type="diagnosis.failed",
                status="failed",
                output={"duration_ms": 1000},
                created_at=now - timedelta(minutes=10),
            ))
            session.add(AuditLog(
                org_id=1,
                system_id=system.id,
                event_type="openapi.alert.duplicate",
                status="success",
                created_at=now - timedelta(minutes=5),
            ))
            session.add(AuditLog(
                org_id=1,
                system_id=system.id,
                event_type="service.probe_tested",
                status="failed",
                created_at=now - timedelta(minutes=4),
            ))
            session.add(AuditLog(
                org_id=1,
                system_id=system.id,
                event_type="workflow.executed",
                status="done",
                created_at=now - timedelta(minutes=3),
            ))
            session.commit()

            result = get_efficiency_analytics(session, 1, days=7)

        self.assertEqual(result.alerts_total, 2)
        self.assertEqual(result.alerts_resolved, 1)
        self.assertEqual(result.alert_resolution_rate_pct, 50)
        self.assertEqual(result.avg_ack_minutes, 10)
        self.assertEqual(result.avg_resolution_minutes, 60)
        self.assertEqual(result.diagnoses_total, 2)
        self.assertEqual(result.diagnosis_success_rate_pct, 50)
        self.assertEqual(result.avg_diagnosis_seconds, 2.5)
        self.assertEqual(result.diagnosis_evidence_rate_pct, 100)
        self.assertEqual(result.notification_deliveries, 2)
        self.assertEqual(result.notification_failures, 1)
        self.assertEqual(result.notification_retries, 3)
        self.assertEqual(result.duplicate_requests_blocked, 1)
        self.assertEqual(result.invalid_configs_blocked, 1)
        self.assertEqual(result.workflow_success_rate_pct, 100)
        self.assertEqual(result.systems[0].system_name, "订单系统")


class MonitoringServiceTests(unittest.TestCase):
    def test_find_prometheus_url_prefers_registered_service(self) -> None:
        descriptor = {
            "infra": {"prometheus_url": "http://fallback:9090"},
            "services": [
                {"name": "Prometheus", "health_url": "http://prometheus.internal:9090/-/healthy"},
            ],
        }
        self.assertEqual(find_prometheus_url(descriptor), "http://prometheus.internal:9090")

    def test_find_prometheus_url_supports_prometheus_connector_url(self) -> None:
        descriptor = {
            "infra": {},
            "services": [
                {
                    "name": "Metrics",
                    "connector": "prometheus",
                    "config": {"url": "http://metrics.internal:9091"},
                },
            ],
        }
        self.assertEqual(find_prometheus_url(descriptor), "http://metrics.internal:9091")

    def test_prometheus_probe_rejects_missing_metric(self) -> None:
        class _Response:
            status_code = 200

            @staticmethod
            def json():
                return {"status": "success", "data": {"result": []}}

        original_get = prometheus_connector_module.requests.get
        try:
            prometheus_connector_module.requests.get = lambda *args, **kwargs: _Response()
            ok, detail = PrometheusConnector(
                {"url": "http://metrics:9090", "up_query": "missing_metric"},
                {},
            ).health()
        finally:
            prometheus_connector_module.requests.get = original_get

        self.assertFalse(ok)
        self.assertIn("无结果", detail)
        self.assertIn("指标名", detail)

    def test_collect_http_services_skips_prometheus_ports_and_marks_failures(self) -> None:
        original_get = monitoring_service.httpx.get
        original_monotonic = monitoring_service.time.monotonic
        try:
            ticks = iter([10.0, 10.05])

            class _OkResponse:
                status_code = 200

            def fake_get(url, **kwargs):
                if "api.example.com" in url:
                    return _OkResponse()
                raise RuntimeError("boom")

            monitoring_service.httpx.get = fake_get
            monitoring_service.time.monotonic = lambda: next(ticks)

            services = collect_http_services(
                {
                    "services": [
                        {"name": "Prometheus", "connector": "http", "health_url": "http://prom:9090/-/healthy"},
                        {"name": "API", "connector": "http", "health_url": "https://api.example.com/health"},
                        {"name": "Broken", "connector": "http", "health_url": "https://bad.example.com/health"},
                    ]
                }
            )
        finally:
            monitoring_service.httpx.get = original_get
            monitoring_service.time.monotonic = original_monotonic

        self.assertEqual([item.name for item in services], ["API", "Broken"])
        self.assertTrue(services[0].ok)
        self.assertEqual(services[0].latency_ms, 50)
        self.assertFalse(services[1].ok)

    def test_prometheus_metrics_can_use_remote_query_reader(self) -> None:
        queries = []

        def remote_query(promql: str):
            queries.append(promql)
            if promql == "up":
                return [{"value": ["0", "1"]}]
            if "MemTotal" in promql:
                return [{"value": ["0", "104857600"]}]
            if "MemAvailable" in promql:
                return [{"value": ["0", "52428800"]}]
            return [{"value": ["0", "10"]}]

        metrics = monitoring_service.collect_prometheus_metrics("", remote_query)

        self.assertTrue(metrics.available)
        self.assertEqual(metrics.targets_up, 1)
        self.assertEqual(metrics.targets_total, 1)
        self.assertGreater(metrics.mem_used_pct, 0)
        self.assertIn("up", queries)

    def test_mysql_metrics_are_available_when_remote_prometheus_is_used(self) -> None:
        def remote_query(promql: str):
            if promql.startswith("mysql_") or promql.startswith("rate(mysql_"):
                return [{"value": ["0", "12"]}]
            return []

        metrics = monitoring_service.collect_mysql_metrics(
            {
                "services": [{"name": "MySQL", "connector": "tcp", "config": {"host": "db.internal", "port": 3306}}]
            },
            "",
            remote_query,
        )

        self.assertTrue(metrics.available)
        self.assertFalse(metrics.reachable)  # Exporter data is not a fresh connection check.
        self.assertEqual(metrics.connections, 12)


class WorkflowServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        db_path = Path(tmpdir.name) / "workflow.db"
        self.engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
        SQLModel.metadata.create_all(self.engine)
        with Session(self.engine) as session:
            owner = User(email="owner@example.com", hashed_password="x", org_id=1, role="owner")
            viewer = User(email="viewer@example.com", hashed_password="x", org_id=1, role="viewer")
            system = MonitoredSystem(
                org_id=1,
                key="wf",
                name="工作流系统",
                local=False,
                restart_policy={"authorized_user_ids": []},
            )
            session.add(owner)
            session.add(viewer)
            session.add(system)
            session.commit()
            session.refresh(owner)
            session.refresh(viewer)
            session.refresh(system)
            self.owner = User(id=owner.id, email=owner.email, hashed_password="x", org_id=1, role="owner")
            self.viewer = User(id=viewer.id, email=viewer.email, hashed_password="x", org_id=1, role="viewer")
            self.system = MonitoredSystem(id=system.id, org_id=1, key=system.key, name=system.name, local=system.local, restart_policy=system.restart_policy)

    def test_decide_workflow_rejects_pending_record(self) -> None:
        with Session(self.engine) as session:
            workflow = ActionWorkflow(
                org_id=1,
                system_id=self.system.id,
                thread_id="thread-1",
                question="发生了什么",
                status="pending",
            )
            session.add(workflow)
            session.commit()
            session.refresh(workflow)

            result = self._run_async(
                workflow_service.decide_workflow(
                    session,
                    self.system.id,
                    workflow.id,
                    1,
                    WorkflowDecision(approved=False, reason="先观察"),
                    self.owner,
                )
            )

            session.refresh(workflow)
            audit = session.exec(select(AuditLog).where(AuditLog.event_type == "workflow.rejected")).one()

        self.assertEqual(result.status, "rejected")
        self.assertEqual(workflow.status, "rejected")
        self.assertEqual(workflow.execution_result, "先观察")
        self.assertEqual(audit.actor_id, str(self.owner.id))
        self.assertEqual(audit.target_id, str(workflow.id))

    def test_create_workflow_receives_sanitized_stuck_task_context(self) -> None:
        captured = {}

        async def fake_start_workflow(**kwargs):
            captured.update(kwargs)
            return (
                "thread-stuck",
                "Task-Worker 不可达",
                {"type": "manual", "description": "检查 Worker", "manual_steps": ["查看日志"]},
            )

        original_start = workflow_service.start_workflow
        try:
            workflow_service.start_workflow = fake_start_workflow
            with Session(self.engine) as session:
                result = self._run_async(
                    workflow_service.create_workflow(
                        session,
                        self.system.id,
                        1,
                        WorkflowStart(
                            question="为什么任务一直处理中",
                            context={
                                "analysis_type": "stuck_tasks",
                                "stuck_count": 12,
                                "stuck_threshold_minutes": 30,
                                "worker_health": [
                                    {"name": "Task-Worker", "ok": False, "detail": "connection refused"}
                                ],
                                "sample_rows": [{"owner_email": "secret@example.com"}],
                            },
                        ),
                        self.owner,
                    )
                )
        finally:
            workflow_service.start_workflow = original_start

        self.assertEqual(result.question, "为什么任务一直处理中")
        self.assertIn('"stuck_count": 12', captured["question"])
        self.assertIn("Task-Worker", captured["question"])
        self.assertNotIn("secret@example.com", captured["question"])

    def test_decide_workflow_blocks_repeat_decision(self) -> None:
        with Session(self.engine) as session:
            workflow = ActionWorkflow(
                org_id=1,
                system_id=self.system.id,
                thread_id="thread-2",
                question="发生了什么",
                status="done",
            )
            session.add(workflow)
            session.commit()
            session.refresh(workflow)

            result = self._run_async(
                workflow_service.decide_workflow(session, self.system.id, workflow.id, 1,
                    WorkflowDecision(approved=False), self.owner)
            )
            self.assertEqual(result.status, "done")  # replay reports existing outcome; no execution


    def test_decide_workflow_blocks_restart_without_permission(self) -> None:
        with Session(self.engine) as session:
            workflow = ActionWorkflow(
                org_id=1,
                system_id=self.system.id,
                thread_id="thread-3",
                question="重启 Redis",
                status="pending",
                proposed_action={
                    "type": "restart_container",
                    "service": "Redis",
                    "args": {"container": "redis-main"},
                },
            )
            session.add(workflow)
            session.commit()
            session.refresh(workflow)

            with self.assertRaisesRegex(PermissionError, "审批权限|重启权限|明确授权"):
                self._run_async(
                    workflow_service.decide_workflow(
                        session,
                        self.system.id,
                        workflow.id,
                        1,
                        WorkflowDecision(approved=True),
                        self.viewer,
                    )
                )

    @staticmethod
    def _run_async(coro):
        import asyncio

        return asyncio.run(coro)


class CollectorAndHealthServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        db_path = Path(tmpdir.name) / "collector.db"
        self.engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
        SQLModel.metadata.create_all(self.engine)

    def test_create_collector_and_record_report_updates_system_snapshot(self) -> None:
        with Session(self.engine) as session:
            system = MonitoredSystem(org_id=1, key="edge", name="边缘系统", local=False)
            session.add(system)
            session.commit()
            session.refresh(system)

            created = create_collector(session, system.id, 1, CollectorCreate(name="agent-1"))
            collector = session.get(CollectorExport, created.id)
            result = record_collector_report(
                session,
                collector,
                CollectorReport(services=[HealthItem(name="API", ok=True, detail="ok")]),
            )
            session.refresh(system)
            session.refresh(collector)

        self.assertTrue(created.collector_key)
        self.assertEqual(result["received"], 1)
        self.assertEqual(system.last_health["services"][0]["name"], "API")
        self.assertIsNotNone(system.last_report_at)
        self.assertIsNotNone(collector.last_seen)

    def test_paused_remote_monitoring_does_not_create_alert_from_report(self) -> None:
        import app.services.collectors.service as collector_service

        original_alert = collector_service.alert_if_needed
        calls = []
        try:
            collector_service.alert_if_needed = lambda *args, **kwargs: calls.append(True)
            with Session(self.engine) as session:
                system = MonitoredSystem(
                    org_id=1,
                    key="paused-remote",
                    name="暂停巡检系统",
                    local=False,
                    infra={"monitoring": {"enabled": False, "interval_seconds": 60}},
                )
                session.add(system)
                session.commit()
                session.refresh(system)
                created = create_collector(session, system.id, 1, CollectorCreate(name="agent"))
                collector = session.get(CollectorExport, created.id)
                record_collector_report(
                    session,
                    collector,
                    CollectorReport(services=[HealthItem(name="API", ok=False, detail="down")]),
                )
        finally:
            collector_service.alert_if_needed = original_alert

        self.assertEqual(calls, [])

    def test_delete_collector_removes_collector_and_rejects_wrong_org(self) -> None:
        with Session(self.engine) as session:
            system = MonitoredSystem(org_id=1, key="delete-test", name="删除测试系统", local=False)
            session.add(system)
            session.commit()
            session.refresh(system)

            created = create_collector(session, system.id, 1, CollectorCreate(name="agent"))
            collector_id = created.id
            self.assertIsNotNone(session.get(CollectorExport, collector_id))

            delete_collector(session, collector_id, 1)
            self.assertIsNone(session.get(CollectorExport, collector_id))

            from fastapi import HTTPException
            with self.assertRaises(HTTPException):
                delete_collector(session, 99999, 1)

            created2 = create_collector(session, system.id, 1, CollectorCreate(name="agent2"))
            with self.assertRaises(HTTPException):
                delete_collector(session, created2.id, 999)

            other_system = MonitoredSystem(org_id=1, key="other", name="另一套系统", local=False)
            session.add(other_system)
            session.commit()
            session.refresh(other_system)
            with self.assertRaises(HTTPException):
                delete_collector(session, created2.id, 1, system_id=other_system.id)

    def test_collector_bundle_requires_key_and_contains_runtime_files(self) -> None:
        with Session(self.engine) as session:
            system = MonitoredSystem(org_id=1, key="bundle", name="采集包系统", local=False)
            session.add(system)
            session.commit()
            session.refresh(system)
            created = create_collector(session, system.id, 1, CollectorCreate(name="bundle-agent"))

            with self.assertRaisesRegex(ValueError, "密钥不正确"):
                build_collector_bundle(session, system.id, created.id, 1, "wrong", "http://localhost:8000")
            bundle = build_collector_bundle(
                session, system.id, created.id, 1, created.collector_key, "http://localhost:8000"
            )

        from io import BytesIO
        from zipfile import ZipFile

        with ZipFile(BytesIO(bundle)) as archive:
            names = set(archive.namelist())
            self.assertIn("collector/run.py", names)
            self.assertIn("shared/connectors/docker_logs.py", names)
            self.assertIn("shared/connectors/prometheus.py", names)
            import json
            self.assertEqual(created.collector_key, json.loads(archive.read('collector-config.json'))['collector_key'])
            self.assertNotIn(created.collector_key, archive.read('run_collector.bat').decode())

    def test_get_system_health_prefers_collector_snapshot(self) -> None:
        with Session(self.engine) as session:
            system = MonitoredSystem(
                org_id=1,
                key="edge",
                name="边缘系统",
                local=False,
                last_health={"services": [{"name": "API", "ok": False, "detail": "down", "connector": "http"}]},
            )
            session.add(system)
            session.commit()
            session.refresh(system)
            create_collector(session, system.id, 1, CollectorCreate(name="agent-1"))
            system.last_report_at = datetime.now(timezone.utc)
            session.add(system)
            session.commit()

            health = get_system_health(session, system.id, 1)

        self.assertEqual(health.source, "collector")
        self.assertFalse(health.healthy)
        self.assertEqual(health.services[0].name, "API")

    def test_multiple_collectors_choose_online_recent_collector(self) -> None:
        original_is_connected = workflow_execution.manager.is_connected
        try:
            with Session(self.engine) as session:
                system = MonitoredSystem(org_id=1, key="multi", name="多采集器系统", local=False)
                session.add(system)
                session.commit()
                session.refresh(system)
                first = create_collector(session, system.id, 1, CollectorCreate(name="旧采集器"))
                second = create_collector(session, system.id, 1, CollectorCreate(name="在线采集器"))
                old = session.get(CollectorExport, first.id)
                fresh = session.get(CollectorExport, second.id)
                old.last_seen = datetime.now(timezone.utc) - timedelta(minutes=20)
                fresh.last_seen = datetime.now(timezone.utc) - timedelta(seconds=5)
                session.add(old)
                session.add(fresh)
                session.commit()

                workflow_execution.manager.is_connected = lambda collector_id: collector_id == fresh.id
                selected = select_online_collector(session, system.id)
                self.assertEqual(selected.id, fresh.id)
        finally:
            workflow_execution.manager.is_connected = original_is_connected

    def test_collector_restart_command_restarts_registered_container_only(self) -> None:
        original_run = collector_ws_client.subprocess.run
        try:
            def run(command, **kwargs):
                if command[:2] == ['docker', 'inspect']:
                    return SimpleNamespace(returncode=0,stdout='[{"Id":"'+'1'*64+'","Name":"/redis-main","Config":{"Labels":{"com.docker.compose.project":"customer","com.docker.compose.service":"redis"}}}]',stderr='')
                return SimpleNamespace(returncode=0,stdout='',stderr='')
            collector_ws_client.subprocess.run = run
            result = collector_ws_client._handle_command(
                "restart_container",
                {"service": "Redis", "container": "redis-main"},
                {
                    "services": [
                        {
                            "name": "Redis",
                            "config": {"container": "redis-main"},
                            "runtime": {"container": "redis-main"},
                        }
                    ]
                },
                authorized_restart=True,
            )
        finally:
            collector_ws_client.subprocess.run = original_run

        self.assertTrue(result["ok"])
        self.assertEqual(result["result"]["target"], "redis-main")

    def test_collector_restarts_only_registered_systemd_unit(self) -> None:
        original_run = collector_ws_client.subprocess.run
        try:
            def run(command, **kwargs):
                if command[:2] == ['systemctl', 'show']:
                    return SimpleNamespace(returncode=0,stdout='Id=spring-api.service\nExecStart=/srv/customer/api',stderr='')
                return SimpleNamespace(returncode=0,stdout='active\n',stderr='')
            collector_ws_client.subprocess.run = run
            descriptor = {
                "services": [{
                    "name": "Spring API",
                    "connector": "local",
                    "config": {"systemd_unit": "spring-api.service"},
                    "runtime": {"systemd_unit": "spring-api.service"},
                }]
            }
            result = collector_ws_client._handle_command(
                "restart_systemd",
                {"service": "Spring API", "unit": "spring-api.service"},
                descriptor,
                authorized_restart=True,
            )
            blocked = collector_ws_client._handle_command(
                "restart_systemd",
                {"service": "Spring API", "unit": "other.service"},
                descriptor,
                authorized_restart=True,
            )
        finally:
            collector_ws_client.subprocess.run = original_run

        self.assertTrue(result["ok"])
        self.assertEqual(result["result"]["target"], "spring-api.service")
        self.assertFalse(blocked["ok"])

    def test_collector_reads_registered_redis_without_allowing_write_commands(self) -> None:
        class _FakeSocket:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def sendall(self, payload):
                self.payload = payload

            def recv(self, _size):
                return b"$2\r\nOK\r\n"

        original_connect = collector_ws_client.socket.create_connection
        collector_ws_client.socket.create_connection = lambda *args, **kwargs: _FakeSocket()
        try:
            descriptor = {
                "services": [{
                    "name": "Redis",
                    "connector": "tcp",
                    "config": {"host": "redis.internal", "port": 6379},
                }]
            }
            result = collector_ws_client._handle_command(
                "run_redis_command", {"service": "Redis", "command": "INFO memory"}, descriptor
            )
            blocked = collector_ws_client._handle_command(
                "run_redis_command", {"service": "Redis", "command": "FLUSHALL"}, descriptor
            )
            blocked_config = collector_ws_client._handle_command(
                "run_redis_command", {"service": "Redis", "command": "CONFIG SET maxmemory 1mb"}, descriptor
            )
        finally:
            collector_ws_client.socket.create_connection = original_connect

        self.assertTrue(result["ok"])
        self.assertIn("OK", result["result"])
        self.assertFalse(blocked["ok"])
        self.assertFalse(blocked_config["ok"])

    def test_collector_rejects_kafka_write_command(self) -> None:
        result = collector_ws_client._handle_command(
            "run_kafka_command",
            {"service": "Kafka", "command": "topics --delete --topic demo"},
            {"services": [{"name": "Kafka", "config": {"container": "kafka"}}]},
        )
        self.assertFalse(result["ok"])
        self.assertIn("安全限制", result["result"])

    def test_collector_runs_readonly_sql_against_registered_database(self) -> None:
        db_path = Path(self.engine.url.database).with_name("remote-business.db")
        business = create_engine(f"sqlite:///{db_path}")
        with business.begin() as connection:
            connection.exec_driver_sql("CREATE TABLE arrivals (id INTEGER, status TEXT)")
            connection.exec_driver_sql("INSERT INTO arrivals VALUES (1, 'received'), (2, 'received')")
        business.dispose()

        descriptor = {
            "infra": {
                "readonly_database": {
                    "database_url": f"sqlite:///{db_path}",
                }
            },
            "services": [],
        }
        result = collector_ws_client._handle_command(
            "run_readonly_query",
            {"sql": "SELECT COUNT(*) AS total FROM arrivals", "max_rows": 1},
            descriptor,
        )
        blocked = collector_ws_client._handle_command(
            "run_readonly_query",
            {"sql": "UPDATE arrivals SET status='bad'"},
            descriptor,
        )

        self.assertFalse(result["ok"])
        self.assertIn("已关闭", result["result"])
        self.assertFalse(blocked["ok"])


class CompatibilitySurfaceTests(unittest.TestCase):
    def test_schema_compatibility_module_reexports(self) -> None:
        self.assertEqual(SystemOut.__name__, "SystemOut")

    def test_descriptor_compatibility_facade_builds_prompt(self) -> None:
        system = MonitoredSystem(org_id=7, key="ops", name="运维平台", local=False, infra={})
        descriptor = system_to_descriptor(system, [])
        prompt = build_prompt(descriptor)
        self.assertIn("运维平台", prompt)
        self.assertIn("接入模式", prompt)
        self.assertIn("知识库使用规则", prompt)

    def test_restart_annotation_and_capability_use_registered_container(self) -> None:
        system = MonitoredSystem(org_id=7, key="ops", name="运维平台", local=True, restart_policy={"operation_grants_version":1,"operation_grants":[{"user_id":9,"service":"Redis","resource":"redis-main","action_type":"restart_container"}]})
        services = [{"name": "Redis", "config": {"container": "redis-main"}}]
        action = annotate_restart_action(
            {
                "local": True,
                "services": [
                    {
                        "name": "Redis",
                        "config": {"container": "redis-main"},
                        "runtime": {"container": "redis-main"},
                    }
                ],
            },
            {"type": "restart_container", "service": "Redis", "args": {"container": "redis-main"}},
        )
        capability = build_restart_capability(
            system,
            services,
            collector=None,
            user=User(id=9, email="u@example.com", hashed_password="x", org_id=7, role="viewer"),
        )

        self.assertTrue(action["restart_ready"])
        self.assertEqual(action["execution_mode"], "local")
        self.assertTrue(capability["enabled"])
        self.assertTrue(capability["has_permission"])

        systemd_action = annotate_restart_action(
            {
                "local": False,
                "services": [{
                    "name": "Spring API",
                    "config": {"systemd_unit": "spring-api.service"},
                    "runtime": {"systemd_unit": "spring-api.service"},
                }],
            },
            {"type": "restart_systemd", "service": "Spring API", "args": {"unit": "spring-api.service"}},
        )
        self.assertTrue(systemd_action["restart_ready"])
        self.assertEqual(systemd_action["target_resource"], "spring-api.service")

    def test_restart_recovery_verification_reports_success_and_failure(self) -> None:
        original_collect_health = workflow_execution.collect_health
        state = {"descriptor": {"services": [{"name": "Redis"}]}}
        action = {"type": "restart_container", "service": "Redis"}
        try:
            workflow_execution.collect_health = lambda descriptor: [
                {"name": "Redis", "ok": True, "detail": "tcp 127.0.0.1:6379 ok"}
            ]
            ok, detail = workflow_execution.verify_action_recovery(state, action)

            workflow_execution.collect_health = lambda descriptor: [
                {"name": "Redis", "ok": False, "detail": "connection refused"}
            ]
            failed_ok, failed_detail = workflow_execution.verify_action_recovery(state, action)
        finally:
            workflow_execution.collect_health = original_collect_health

        self.assertTrue(ok)
        self.assertIn("回查通过", detail)
        self.assertFalse(failed_ok)
        self.assertIn("仍然异常", failed_detail)


class DataAnalysisServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.tmpdir = Path(tmpdir.name)
        db_path = self.tmpdir / "control.db"
        self.engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
        SQLModel.metadata.create_all(self.engine)

        self.business_db = self.tmpdir / "business.db"
        business_engine = create_engine(f"sqlite:///{self.business_db}", connect_args={"check_same_thread": False})
        with business_engine.begin() as conn:
            conn.exec_driver_sql(
                "CREATE TABLE tasks ("
                "id INTEGER PRIMARY KEY, status TEXT, owner_email TEXT, "
                "created_at TEXT, updated_at TEXT, worker_name TEXT)"
            )
            conn.exec_driver_sql(
                "INSERT INTO tasks (status, owner_email, created_at, updated_at, worker_name) VALUES "
                "('done', 'a@example.com', '2099-01-01 09:00:00', '2099-01-01 09:10:00', 'worker-a'),"
                "('pending', 'b@example.com', '2099-01-01 10:00:00', '2099-01-01 10:00:00', 'worker-a')"
            )
        business_engine.dispose()

    def test_analyze_system_data_counts_and_masks_recent_rows(self) -> None:
        with Session(self.engine) as session:
            system = MonitoredSystem(
                local=True,
                org_id=1,
                key="task-app",
                name="任务系统",
                infra={
                    "readonly_database": {
                        "name": "任务库",
                        "url": f"sqlite:///{self.business_db}",
                        "table": "tasks",
                        "timestamp_column": "created_at",
                        "sensitive_fields": ["owner_email"],
                        "max_rows": 5,
                    }
                },
            )
            session.add(system)
            session.commit()
            session.refresh(system)

            result = analyze_system_data(session, system.id, 1, "最近任务记录数量是多少")
            audit = session.exec(select(AuditLog).where(AuditLog.event_type == "data_analysis.queried")).one()

        self.assertIn("任务库", result.answer)
        self.assertIn("2 条", result.answer)
        self.assertEqual(result.evidence["total"], 2)
        self.assertEqual(result.evidence["sample_rows"][0]["owner_email"], "***")
        self.assertEqual(audit.status, "success")

    def test_run_readonly_query_rejects_write_sql(self) -> None:
        with self.assertRaisesRegex(ValueError, "只允许 SELECT"):
            run_readonly_query({"url": f"sqlite:///{self.business_db}"}, "DELETE FROM tasks")

        with self.assertRaisesRegex(ValueError, "写入或结构变更"):
            run_readonly_query({"url": f"sqlite:///{self.business_db}"}, "SELECT * FROM tasks WHERE status = 'drop'")

    def test_is_data_analysis_question_ignores_log_intent(self) -> None:
        self.assertFalse(
            is_data_analysis_question("请结合 MySQL 的最近日志分析问题，重点看错误和异常")
        )
        self.assertTrue(is_data_analysis_question("今天任务数量统计一下"))

    def test_diagnose_log_question_routes_to_agent(self) -> None:
        original_diagnose = diagnose_service.diagnose_with_details
        try:
            diagnose_service.diagnose_with_details = lambda descriptor, question, **kwargs: DiagnosisRun(
                answer="已在 MySQL 日志中发现 ERROR 与 Exception",
                model="test-model",
                duration_ms=8,
                total_tokens=10,
                tool_calls=[
                    {"tool": "search_logs", "status": "success", "input": {"service": "MySQL", "keyword": "error"}},
                ],
            )
            with Session(self.engine) as session:
                system = MonitoredSystem(org_id=1, key="ops", name="运维平台", local=True)
                session.add(system)
                session.commit()
                session.refresh(system)
                response = diagnose_system(
                    session,
                    system.id,
                    1,
                    "请结合 MySQL 的最近日志分析问题，重点看错误和异常",
                )
        finally:
            diagnose_service.diagnose_with_details = original_diagnose

        self.assertIn("MySQL 日志", response.answer)
        self.assertNotEqual(response.template_name, "readonly_data_analysis")
        self.assertEqual(response.evidence[0].type, "search_logs")

    def test_stuck_task_analysis_combines_database_worker_health_and_logs(self) -> None:
        business_engine = create_engine(f"sqlite:///{self.business_db}")
        with business_engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO tasks "
                "(status, owner_email, created_at, updated_at, worker_name) VALUES "
                "('processing', 'stuck@example.com', '2000-01-01 00:00:00', "
                "'2000-01-01 00:05:00', 'worker-a')"
            )
        business_engine.dispose()

        original_health = data_analysis_service.collect_health
        original_logs = data_analysis_service.read_service_logs
        try:
            data_analysis_service.collect_health = lambda descriptor: [
                {
                    "name": "Task-Worker",
                    "ok": False,
                    "detail": "connection refused",
                    "connector": "tcp",
                }
            ]
            data_analysis_service.read_service_logs = lambda *args, **kwargs: "ERROR downstream timeout"
            with Session(self.engine) as session:
                system = MonitoredSystem(
                local=True,
                    org_id=1,
                    key="task-app",
                    name="任务系统",
                    infra={
                        "readonly_database": {
                            "enabled": True,
                            "name": "任务库",
                            "url": f"sqlite:///{self.business_db}",
                            "table": "tasks",
                            "timestamp_column": "created_at",
                            "task_analysis_enabled": True,
                            "task_id_column": "id",
                            "status_column": "status",
                            "updated_at_column": "updated_at",
                            "worker_column": "worker_name",
                            "processing_values": ["processing"],
                            "stuck_threshold_minutes": 30,
                            "worker_service_names": ["Task-Worker"],
                        }
                    },
                )
                session.add(system)
                session.commit()
                session.refresh(system)
                session.add(Service(
                    system_id=system.id,
                    name="Task-Worker",
                    connector="tcp",
                    config={"host": "127.0.0.1", "port": 9000},
                    enabled=True,
                ))
                session.commit()

                result = analyze_system_data(session, system.id, 1, "为什么任务一直处理中")
                audit = session.exec(
                    select(AuditLog).where(AuditLog.event_type == "task_stuck.analyzed")
                ).one()
        finally:
            data_analysis_service.collect_health = original_health
            data_analysis_service.read_service_logs = original_logs

        self.assertEqual(result.evidence["analysis_type"], "stuck_tasks")
        self.assertEqual(result.evidence["stuck_count"], 1)
        self.assertEqual(result.evidence["sample_rows"][0]["worker_name"], "worker-a")
        self.assertEqual(result.evidence["worker_health"][0]["ok"], False)
        self.assertIn("downstream timeout", result.evidence["worker_logs"][0]["excerpt"])
        self.assertIn("先恢复异常 Worker", result.answer)
        self.assertEqual(audit.output["stuck_count"], 1)


class DiagnoseAndWebhookServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        db_path = Path(tmpdir.name) / "diag.db"
        self.engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
        SQLModel.metadata.create_all(self.engine)

    def test_diagnose_system_wraps_agent_answer(self) -> None:
        original_diagnose = diagnose_service.diagnose_with_details
        try:
            diagnose_service.diagnose_with_details = lambda descriptor, question, **kwargs: DiagnosisRun(
                answer=f"ANSWER:{question}:{descriptor['name']}",
                model="test-model",
                duration_ms=12,
                total_tokens=18,
                tool_calls=[{"tool": "query_prometheus", "status": "success"}],
            )
            with Session(self.engine) as session:
                system = MonitoredSystem(org_id=1, key="ops", name="运维平台", local=False)
                session.add(system)
                session.commit()
                session.refresh(system)
                response = diagnose_system(session, system.id, 1, "为什么慢")
                audit = session.exec(
                    select(AuditLog).where(AuditLog.event_type == "diagnosis.completed")
                ).one()
                report = session.exec(select(DiagnosisReport)).one()
        finally:
            diagnose_service.diagnose_with_details = original_diagnose

        self.assertIsInstance(response, DiagnoseResponse)
        self.assertEqual(response.system_id, system.id)
        self.assertIn("为什么慢", response.answer)
        self.assertEqual(response.template_name, "performance_analysis")
        # duration_ms 是端到端墙钟（含上下文构建/校验），具体数值取决于机器快慢；
        # 这里只断言已记录且非负，避免 CI（无 Postgres 检索开销）下出现 <12ms 的假失败
        self.assertIsInstance(response.duration_ms, int)
        self.assertGreaterEqual(response.duration_ms, 0)
        self.assertEqual(audit.input["template_name"], "performance_analysis")
        self.assertEqual(audit.output["tool_calls"][0]["tool"], "query_prometheus")
        self.assertEqual(report.question, "为什么慢")
        self.assertEqual(report.model, "test-model")
        self.assertEqual(report.tool_calls[0]["tool"], "query_prometheus")
        self.assertEqual(response.id, report.id)
        self.assertEqual(len(response.evidence), 1)
        self.assertEqual(response.evidence[0].type, "query_prometheus")

    def test_diagnostic_templates_can_be_disabled_per_system(self) -> None:
        with Session(self.engine) as session:
            system = MonitoredSystem(org_id=1, key="ops", name="运维平台", local=False)
            session.add(system)
            session.commit()
            session.refresh(system)

            templates = list_diagnostic_templates(session, system.id, 1)
            names = {item.name for item in templates}
            self.assertTrue({"service_unreachable", "redis_analysis", "kafka_analysis", "database_analysis", "http_health_failure"} <= names)

            updated = update_diagnostic_templates(
                session,
                system.id,
                1,
                DiagnosticTemplateSettingsUpdate(disabled_names=["redis_analysis"]),
                actor_id="7",
            )
            redis_template = next(item for item in updated if item.name == "redis_analysis")
            audit = session.exec(
                select(AuditLog).where(AuditLog.event_type == "diagnostic_templates.updated")
            ).one()

        self.assertFalse(redis_template.enabled)
        self.assertEqual(audit.actor_id, "7")

    def test_execute_collector_command_rejects_invalid_command(self) -> None:
        with Session(self.engine) as session:
            system = MonitoredSystem(org_id=1, key="ops", name="运维平台", local=False)
            session.add(system)
            session.commit()
            session.refresh(system)
            with self.assertRaisesRegex(ValueError, "不支持的命令"):
                self._run_async(
                    execute_collector_command(
                        session,
                        system.id,
                        1,
                        CollectorExecRequest(cmd="rm_all", args={}),
                )
            )

    def test_execute_collector_command_rejects_collector_from_another_system(self) -> None:
        with Session(self.engine) as session:
            system = MonitoredSystem(org_id=1, key="ops", name="运维平台", local=False)
            session.add(system)
            session.commit()
            session.refresh(system)
            with self.assertRaisesRegex(LookupError, "不属于当前系统"):
                self._run_async(
                    execute_collector_command(
                        session,
                        system.id,
                        1,
                        CollectorExecRequest(cmd="health_check", collector_id=99999),
                    )
                )

    def test_process_webhook_payload_handles_challenge_and_dedup(self) -> None:
        from unittest.mock import patch

        from app.core.config import settings

        class _Background:
            def __init__(self):
                self.calls = []

            def add_task(self, *args):
                self.calls.append(args)

        bg = _Background()
        # 验签已改为 fail-closed：这里显式配置 token，覆盖 challenge 与去重两条主链路
        with patch.object(settings, "feishu_verification_token", "vt-test"):
            result = self._run_async(
                feishu_webhook_service.process_webhook_payload(
                    {"challenge": "abc", "token": "vt-test"}, bg
                )
            )
            self.assertEqual(result, {"challenge": "abc"})

            payload = {"header": {"token": "vt-test", "event_type": "noop", "event_id": "evt-1"}}
            first = self._run_async(feishu_webhook_service.process_webhook_payload(payload, bg))
            second = self._run_async(feishu_webhook_service.process_webhook_payload(payload, bg))
        self.assertEqual(first, {"code": 0})
        self.assertEqual(second, {"code": 0})
        self.assertEqual(bg.calls, [])

    def test_diagnose_facade_exports_runner_and_model_picker(self) -> None:
        diagnose_facade = importlib.import_module("app.agent.diagnostics.runner")
        self.assertTrue(callable(diagnose_facade.diagnose))
        self.assertTrue(callable(diagnose_facade.pick_model))

    def test_workflow_facade_exports_runner_and_graph(self) -> None:
        workflow_facade = importlib.import_module("app.agent.workflows.runner")
        self.assertTrue(callable(workflow_facade.start_workflow))
        self.assertTrue(callable(workflow_facade.resume_workflow))
        self.assertIsNotNone(workflow_facade.approval_graph)

    def test_pick_model_uses_advanced_model_for_high_risk_question(self) -> None:
        model = diagnose_models.pick_model("P0 故障，帮我根因分析")
        self.assertEqual(model.model_name, diagnose_models.advanced_model().model_name)

    def test_pick_model_uses_default_model_for_normal_question(self) -> None:
        model = diagnose_models.pick_model("Redis 当前内存多少")
        self.assertEqual(model.model_name, diagnose_models.default_model().model_name)

    @staticmethod
    def _run_async(coro):
        import asyncio

        return asyncio.run(coro)



class AuditServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        db_path = Path(tmpdir.name) / "audit.db"
        self.engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
        SQLModel.metadata.create_all(self.engine)

    def test_record_and_list_audit_logs_with_filters(self) -> None:
        with Session(self.engine) as session:
            log1 = record_audit_event(
                session, org_id=1, event_type="test.event", system_id=1,
                actor_type="user", actor_id="1", target_type="system",
                target_id="1", status="success", input={"key": "val"},
            )
            log2 = record_audit_event(
                session, org_id=1, event_type="diagnosis.completed", system_id=2,
                actor_type="agent", actor_id="agent-1", status="success",
            )
            record_audit_event(
                session, org_id=2, event_type="test.event", system_id=3,
                actor_type="user", actor_id="2", status="failed",
            )
            session.commit()

            all_org1 = list_audit_logs(session, 1)
            self.assertEqual(len(all_org1.items), 2)

            sys1_logs = list_audit_logs(session, 1, system_id=1)
            self.assertEqual(len(sys1_logs.items), 1)
            self.assertEqual(sys1_logs.items[0].id, log1.id)

            diag_logs = list_audit_logs(session, 1, event_type="diagnosis.completed")
            self.assertEqual(len(diag_logs.items), 1)
            self.assertEqual(diag_logs.items[0].id, log2.id)

            org2_logs = list_audit_logs(session, 2)
            self.assertEqual(len(org2_logs.items), 1)

            log_out = all_org1.items[1]
            self.assertEqual(log_out.org_id, 1)
            self.assertEqual(log_out.event_type, "test.event")
            self.assertEqual(log_out.input, {"key": "val"})
            self.assertEqual(log_out.status, "success")


if __name__ == "__main__":
    unittest.main()
