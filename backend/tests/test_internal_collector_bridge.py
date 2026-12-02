"""采集器命令桥与远程探活护栏。

背景：诊断任务在 Celery worker 里执行，采集器 WS 连接只在 API 进程；
worker 直接调用 manager 永远拿不到连接，会静默回退到平台本地 127.0.0.1 探活，
把远端正常服务判成不可达。
"""
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import internal_collector
from app.core.config import settings
from app.agent.diagnostics import tools
from app.services.diagnostics import tool_providers


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(internal_collector.router)
    return TestClient(app)


def test_internal_command_requires_secret(monkeypatch) -> None:
    monkeypatch.setattr(settings, "internal_rpc_secret", "s3cr3t")
    client = _client()
    payload = {"system_id": 4, "cmd": "health_check", "args": {}}

    assert client.post("/internal/collector/command", json=payload).status_code == 403
    assert (
        client.post(
            "/internal/collector/command",
            json=payload,
            headers={"X-Internal-Secret": "wrong"},
        ).status_code
        == 403
    )


def test_internal_command_rejects_restart_and_unknown(monkeypatch) -> None:
    monkeypatch.setattr(settings, "internal_rpc_secret", "s3cr3t")
    client = _client()
    headers = {"X-Internal-Secret": "s3cr3t"}

    restart = client.post(
        "/internal/collector/command",
        json={"system_id": 4, "cmd": "restart_container", "args": {}},
        headers=headers,
    )
    assert restart.status_code == 400

    unknown = client.post(
        "/internal/collector/command",
        json={"system_id": 4, "cmd": "rm_rf", "args": {}},
        headers=headers,
    )
    assert unknown.status_code == 400


def test_worker_uses_bridge_when_no_local_websocket(monkeypatch) -> None:
    monkeypatch.setattr(tool_providers, "select_online_collector", lambda *_a, **_k: None)
    monkeypatch.setattr(settings, "internal_rpc_secret", "s3cr3t")
    monkeypatch.setattr(settings, "internal_rpc_url", "http://api.local:8000")

    calls = {}

    class _Resp:
        status_code = 200

        def json(self):
            return {"ok": True, "result": [{"name": "ALGP 后端", "ok": True, "detail": "HTTP 200"}]}

    def fake_post(url, **kwargs):
        calls["url"] = url
        calls["headers"] = kwargs.get("headers")
        calls["json"] = kwargs.get("json")
        return _Resp()

    import httpx

    monkeypatch.setattr(httpx, "post", fake_post)
    system = SimpleNamespace(id=4, local=False)

    execute = tool_providers._remote_command(object(), system)
    assert execute is not None
    result = execute("health_check", {})

    assert result["ok"] is True
    assert calls["url"] == "http://api.local:8000/internal/collector/command"
    assert calls["headers"]["X-Internal-Secret"] == "s3cr3t"
    assert calls["json"]["system_id"] == 4


def test_remote_system_never_falls_back_to_platform_localhost(monkeypatch) -> None:
    def boom(_descriptor):
        raise AssertionError("远程系统不应在平台本地探活")

    monkeypatch.setattr(tools, "collect_health", boom)
    ctx = SimpleNamespace(
        deps=SimpleNamespace(remote_command=None, descriptor={"local": False, "services": []})
    )

    text = tools.list_services(ctx)

    assert "采集器不可达" in text
    assert "127.0.0.1" in text


def test_local_system_still_uses_local_probe(monkeypatch) -> None:
    monkeypatch.setattr(
        tools,
        "collect_health",
        lambda _descriptor: [{"name": "svc", "ok": True, "detail": "HTTP 200"}],
    )
    ctx = SimpleNamespace(
        deps=SimpleNamespace(remote_command=None, descriptor={"local": True, "services": []})
    )

    text = tools.list_services(ctx)

    assert "svc" in text and "HTTP 200" in text


def test_remote_health_filters_disabled_draft_services(monkeypatch) -> None:
    def fake_remote(cmd, args):
        return {
            "ok": True,
            "result": [
                {"name": "ALGP 后端", "ok": True, "detail": "HTTP 200"},
                {"name": "SVOM 前端", "ok": False, "detail": "HTTP 200；响应不是有效 JSON"},
            ],
        }

    ctx = SimpleNamespace(
        deps=SimpleNamespace(
            remote_command=fake_remote,
            descriptor={"local": False, "services": [{"name": "ALGP 后端"}]},
        )
    )

    text = tools.list_services(ctx)

    assert "ALGP 后端" in text
    assert "SVOM 前端" not in text
