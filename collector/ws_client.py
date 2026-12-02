"""
采集器 WebSocket 下行通道客户端。

在独立线程+asyncio事件循环中持续连接平台的 /ws/collector 端点。
平台可通过此通道主动下发命令（fetch_logs / search_logs / health_check）。
断线后使用指数退避自动重连（最长 60s）。

命令格式（平台发送）：
  {"cmd": "fetch_logs", "args": {"service": "web", "lines": 50}, "request_id": "uuid"}

结果格式（采集器回传）：
  {"ok": true, "result": "日志内容...", "request_id": "uuid"}
"""
import asyncio
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import socket
import threading
import time
from typing import Callable

import requests

log = logging.getLogger(__name__)

_DANGEROUS_SQL = re.compile(
    r"\b(insert|update|delete|drop|alter|truncate|create|replace|grant|revoke|vacuum|attach|detach|copy)\b",
    re.IGNORECASE,
)

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SHARED = os.path.join(_ROOT, 'shared')
if _SHARED not in sys.path:
    sys.path.insert(0, _SHARED)
from connectors import get_connector  # noqa: E402
from connectors.prometheus import prometheus_service_url, bind_promql  # noqa: E402
from ops_policy import kafka_command_denied, redis_command_denied  # noqa: E402


def _handle_command(cmd: str, args: dict, descriptor: dict, *, authorized_restart=False) -> dict:
    if cmd in ('restart_container','restart_systemd') and not authorized_restart:
        return {'ok':False,'result':'重启只能通过持久化审批执行协议下发'}
    """在本地执行平台下发的命令，返回结果 dict。"""
    try:
        if cmd == "fetch_logs":
            svc_name = args.get("service", "")
            lines = int(args.get("lines", 50))
            svc = _find_service(descriptor, svc_name)
            if not svc:
                return {"ok": False, "result": f"服务「{svc_name}」未注册"}
            text = get_connector(svc, descriptor).read_logs(lines)
            return {"ok": True, "result": text}

        elif cmd == "search_logs":
            svc_name = args.get("service", "")
            keyword = args.get("keyword", "ERROR")
            lines = int(args.get("lines", 200))
            svc = _find_service(descriptor, svc_name)
            if not svc:
                return {"ok": False, "result": f"服务「{svc_name}」未注册"}
            text = get_connector(svc, descriptor).search_logs(keyword, lines)
            return {"ok": True, "result": text}

        elif cmd == "health_check":
            svc_name = args.get("service", "")
            results = []
            for svc in descriptor.get("services", []):
                if svc_name and svc.get("name") != svc_name:
                    continue
                try:
                    ok, detail = get_connector(svc, descriptor).health()
                except Exception as e:
                    ok, detail = False, str(e)
                results.append({"name": svc.get("name", ""), "ok": ok, "detail": detail})
            return {"ok": True, "result": results}

        elif cmd == 'prometheus_catalog':
            from prometheus_catalog import execute
            return {'ok': True, 'result': execute(descriptor, args)}

        elif cmd == 'prometheus_discover':
            svc = _find_service(descriptor, args.get('service', ''))
            url = prometheus_service_url(svc) if svc else ''
            if not url:
                return {'ok': False, 'result': '未登记可发现的Prometheus服务'}
            def get(path, params=None):
                response = requests.get(url + '/api/v1/' + path, params=params, timeout=5, allow_redirects=False)
                response.raise_for_status()
                if response.status_code != 200:
                    raise ValueError(f'Prometheus HTTP {response.status_code}，不跟随重定向')
                payload = response.json()
                if payload.get('status') != 'success':
                    raise ValueError('Prometheus发现接口返回失败')
                return payload.get('data')
            targets = (get('targets', {'state': 'active'}) or {}).get('activeTargets', [])
            names = get('label/__name__/values') or []
            supported = ['mysql_up', 'mysql_global_status_threads_connected', 'mysql_global_status_queries',
                'mysql_global_status_uptime', 'mysql_info_schema_table_size',
                'node_filesystem_size_bytes', 'node_filesystem_avail_bytes', 'node_filesystem_free_bytes',
                'windows_logical_disk_size_bytes', 'windows_logical_disk_free_bytes']
            def safe_labels(labels):
                return {str(k): str(v)[:256] for k, v in labels.items()
                    if not any(word in k.lower() for word in ('password', 'secret', 'token', 'credential')) and k != '__name__'}
            series = {}
            warnings = []
            present = [metric for metric in supported if metric in names]
            if present:
                rows = get('query', {'query': '{__name__=~"' + '|'.join(present) + '"}'}) or {}
                values = rows.get('result', [])
                for metric in present:
                    matches = [row for row in values if (row.get('metric') or {}).get('__name__', present[0] if len(present) == 1 else '') == metric]
                    series[metric] = [safe_labels(row.get('metric') or {}) for row in matches[:100]]
                    if len(matches) > 100:
                        warnings.append(metric + '候选超过100条，发现结果不完整，需缩小采集范围后重试')
            return {'ok': True, 'result': {
                'targets': [{'labels': safe_labels(t.get('labels') or {}), 'health': t.get('health'),
                    'last_scrape': t.get('lastScrape')} for t in targets[:100]],
                'metrics': [name for name in supported if name in names], 'series': series,
                'warnings': warnings + (['抓取目标超过100个，结果不完整'] if len(targets) > 100 else [])}}

        elif cmd == "query_prometheus":
            svc_name = args.get("service", "")
            promql = str(args.get("query", "up") or "up")[:500]
            if descriptor.get('local') is not True:
                promql = bind_promql(descriptor, promql)
            svc = _find_service(descriptor, svc_name)
            if not svc or not prometheus_service_url(svc):
                return {"ok": False, "result": f"Prometheus 服务「{svc_name}」未注册"}
            url = prometheus_service_url(svc)
            if not url:
                return {"ok": False, "result": "Prometheus 未配置地址"}
            response = requests.get(f"{url}/api/v1/query", params={"query": promql}, timeout=10, allow_redirects=False)
            response.raise_for_status()
            if response.status_code != 200:
                return {"ok": False, "result": f'Prometheus HTTP {response.status_code}，未跟随重定向'}
            payload = response.json()
            if payload.get("status") != "success":
                return {"ok": False, "result": payload.get("error", "Prometheus 查询失败")}
            rows = payload.get('data', {}).get('result', [])
            return {'ok': True, 'result': rows[:50], 'returned_count': min(len(rows), 50),
                    'total_count': len(rows), 'truncated': len(rows) > 50}

        elif cmd == "query_prometheus_range":
            svc_name = args.get("service", "")
            promql = str(args.get("query", "up") or "up")[:500]
            if descriptor.get('local') is not True:
                promql = bind_promql(descriptor, promql)
            start = args.get("start")
            end = args.get("end")
            step = str(args.get("step", "5m") or "5m")[:20]
            svc = _find_service(descriptor, svc_name)
            if not svc or not prometheus_service_url(svc):
                return {"ok": False, "result": f"Prometheus 服务「{svc_name}」未注册"}
            url = prometheus_service_url(svc)
            if not url:
                return {"ok": False, "result": "Prometheus 未配置地址"}
            try:
                start_val = float(start)
                end_val = float(end)
            except (TypeError, ValueError):
                return {"ok": False, "result": "start/end 参数无效"}
            response = requests.get(
                f"{url}/api/v1/query_range",
                params={"query": promql, "start": start_val, "end": end_val, "step": step},
                timeout=15,
                allow_redirects=False,
            )
            response.raise_for_status()
            if response.status_code != 200:
                return {"ok": False, "result": f'Prometheus HTTP {response.status_code}，未跟随重定向'}
            payload = response.json()
            if payload.get("status") != "success":
                return {"ok": False, "result": payload.get("error", "Prometheus 范围查询失败")}
            return {"ok": True, "result": payload.get("data", {}).get("result", [])[:20]}

        elif cmd == "run_readonly_query":
            return {'ok': False, 'result': '外部业务SQL通道已关闭，请使用已上传报告'}

        elif cmd == 'query_business_mysql':
            return {'ok': False, 'result': '业务数据库查询已移到平台，请在系统配置页添加并测试数据库连接'}

        elif cmd == "run_redis_command":
            command = str(args.get("command", "")).strip()
            denied = redis_command_denied(command)
            if denied:
                return {"ok": False, "result": denied}
            parts = command.split()
            svc = _find_service(descriptor, str(args.get("service", "")))
            if not svc:
                svc = next(
                    (item for item in descriptor.get("services", [])
                     if item.get("connector") == "tcp"
                     and int(item.get("config", {}).get("port", item.get("port", 0)) or 0) == 6379),
                    None,
                )
            if not svc:
                return {"ok": False, "result": "未找到已注册 Redis 服务"}
            config = svc.get("config", {})
            host = svc.get("host") or config.get("host", "127.0.0.1")
            port = int(svc.get("port") or config.get("port", 6379))
            payload = f"*{len(parts)}\r\n" + "".join(
                f"${len(part)}\r\n{part}\r\n" for part in parts
            )
            with socket.create_connection((host, port), timeout=5) as conn:
                conn.sendall(payload.encode())
                raw = conn.recv(65536).decode("utf-8", errors="replace")
            return {"ok": True, "result": raw[:5000] or "(无响应)"}

        elif cmd == "run_kafka_command":
            denied = kafka_command_denied(str(args.get("command", "")))
            if denied:
                return {"ok": False, "result": denied}
            parts = shlex.split(str(args.get("command", "")))
            svc = _find_service(descriptor, str(args.get("service", "")))
            if not svc:
                svc = next((item for item in descriptor.get("services", []) if "kafka" in item.get("name", "").lower()), None)
            container = str((svc or {}).get("runtime", {}).get("container") or (svc or {}).get("config", {}).get("container", "")).strip()
            if not container:
                return {"ok": False, "result": "Kafka 服务未配置可执行的 Docker 容器"}
            script = f"kafka-{parts[0]}.sh"
            command = ["docker", "exec", container, f"/opt/kafka/bin/{script}", "--bootstrap-server", "localhost:9092"] + parts[1:]
            result = subprocess.run(command, capture_output=True, text=True, timeout=30)
            output = (result.stdout + result.stderr).strip()
            return {"ok": result.returncode == 0, "result": output[:5000] or "(无输出)"}

        elif cmd == "restart_container":
            from operation_boundaries import assert_business_target, control_plane_host
            container_id = assert_business_target('container', args.get('container', ''), platform_host=control_plane_host(), runtime=True)
            svc_name = args.get("service", "")
            container = str(args.get("container", "") or "").strip()
            svc = _find_service(descriptor, svc_name)
            if not svc:
                return {"ok": False, "result": {"error": f"服务「{svc_name}」未注册"}}
            expected = str(
                svc.get("runtime", {}).get("container")
                or svc.get("container")
                or svc.get("config", {}).get("container", "")
            ).strip()
            if not expected:
                return {"ok": False, "result": {"error": f"服务「{svc_name}」未配置可重启容器"}}
            if container != expected:
                return {"ok": False, "result": {"error": f"容器「{container}」与系统注册配置不一致"}}
            started_at = time.monotonic()
            result = subprocess.run(
                ["docker", "restart", container_id],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if result.returncode != 0:
                error = result.stderr.strip() or f"docker restart 失败，退出码 {result.returncode}"
                return {"ok": False, "result": {"error": error, "target": expected}}
            return {
                "ok": True,
                "result": {
                    "target": expected,
                    "duration_ms": int((time.monotonic() - started_at) * 1000),
                },
            }

        elif cmd == "restart_systemd":
            from operation_boundaries import assert_business_target, control_plane_host
            assert_business_target('systemd', args.get('unit', ''), platform_host=control_plane_host(), runtime=True)
            svc_name = str(args.get("service", "") or "").strip()
            unit = str(args.get("unit", "") or "").strip()
            svc = _find_service(descriptor, svc_name)
            if not svc:
                return {"ok": False, "result": {"error": f"服务「{svc_name}」未注册"}}
            expected = str(
                svc.get("runtime", {}).get("systemd_unit")
                or svc.get("systemd_unit")
                or svc.get("config", {}).get("systemd_unit", "")
            ).strip()
            if not expected:
                return {"ok": False, "result": {"error": f"服务「{svc_name}」未配置 systemd_unit"}}
            if unit != expected:
                return {"ok": False, "result": {"error": "systemd 服务名与系统注册配置不一致"}}
            started_at = time.monotonic()
            if svc.get("connector") == "ssh":
                raise PermissionError("无法在 SSH 转发链路核实目标归属，请使用目标主机采集器")
                ok, detail = get_connector(svc, descriptor).restart_systemd()
                return {"ok": ok, "result": {"target": expected, "detail": detail}}
            safe_unit = shlex.quote(expected)
            result = subprocess.run(
                ["sh", "-c", f"systemctl restart {safe_unit} && systemctl is-active {safe_unit}"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            detail = (result.stdout or result.stderr).strip()
            return {
                "ok": result.returncode == 0 and detail.splitlines()[-1:] == ["active"],
                "result": {
                    "target": expected,
                    "detail": detail or "重启失败",
                    "duration_ms": int((time.monotonic() - started_at) * 1000),
                },
            }

        elif cmd == "archive_list":
            return _archive_list(args)

        elif cmd == "archive_read":
            return _archive_read(args)

        elif cmd == "archive_fetch":
            return _archive_fetch(args)

        else:
            return {"ok": False, "result": f"未知命令: {cmd}"}

    except PermissionError as e:
        return {"ok": False, "denied": True, "result": str(e)}
    except Exception as e:
        return {"ok": False, "result": f"执行出错: {e}"}


def _find_service(descriptor: dict, name: str):
    return next(
        (s for s in descriptor.get("services", []) if s.get("name") == name),
        None,
    )


def _database_connect_args(url: str, config: dict) -> dict:
    if str(url).startswith("sqlite"):
        return {"timeout": float(config.get("timeout_seconds", 5) or 5)}
    return {}


def _json_value(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


# ── 归档文件只读访问（白名单根目录内）────────────────────────────

_ARCHIVE_FITS_HEADER_BYTES = 2880 * 6


def _archive_dir(base_path: str, tcat_id: str):
    """按 <base>/<YYYY>/<MM>/<tcatId> 解析归档目录；越界或非法返回 None。"""
    base = os.path.realpath(os.path.expanduser(str(base_path or "")))
    tcat = re.sub(r"[^\w\-]", "", str(tcat_id or ""))  # 去掉 / \ .. 等，防路径穿越
    if not base or not os.path.isdir(base) or not tcat:
        return None
    digits = re.sub(r"\D", "", tcat)
    if len(digits) < 6:
        return None
    yyyy, mm = "20" + digits[0:2], digits[2:4]
    target = os.path.realpath(os.path.join(base, yyyy, mm, tcat))
    if target != base and not target.startswith(base + os.sep):
        return None
    return target


def _archive_kind(file_name: str) -> str:
    name = (file_name or "").lower()
    if name.endswith(".tcat"):
        return "tcat"
    if name.endswith(".pdf"):
        return "pdf"
    if name.endswith(".json"):
        return "json"
    if name.endswith("_loc.fits"):
        return "loc"
    if name.endswith("_joint.fits"):
        return "joint"
    if name.endswith(".fits"):
        return "fits"
    return "other"


def _fits_header_text(raw: bytes) -> str:
    lines = []
    for i in range(0, len(raw), 80):
        rec = raw[i:i + 80]
        if len(rec) < 80:
            break
        text = rec.decode("ascii", "replace").rstrip()
        lines.append(text)
        if text.strip().startswith("END"):
            break
    return "\n".join(lines)


def _archive_list(args: dict) -> dict:
    directory = _archive_dir(args.get("base_path"), args.get("tcat_id"))
    if not directory or not os.path.isdir(directory):
        return {"ok": True, "result": {"archive_dir": directory or "", "files": [], "total": 0}}
    files = []
    for name in sorted(os.listdir(directory)):
        full = os.path.join(directory, name)
        if not os.path.isfile(full):
            continue
        st = os.stat(full)
        files.append({
            "name": name,
            "size": st.st_size,
            "mtime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)),
            "kind": _archive_kind(name),
        })
    return {"ok": True, "result": {"archive_dir": directory, "files": files, "total": len(files)}}


def _archive_read(args: dict) -> dict:
    directory = _archive_dir(args.get("base_path"), args.get("tcat_id"))
    file_name = os.path.basename(str(args.get("file_name") or ""))
    if not directory or not file_name:
        return {"ok": False, "result": "归档目录不可用或缺少文件名"}
    path = os.path.realpath(os.path.join(directory, file_name))
    if not path.startswith(os.path.realpath(directory) + os.sep) or not os.path.isfile(path):
        return {"ok": False, "result": "文件不存在或不在归档目录内"}
    try:
        max_bytes = max(1, min(int(args.get("max_bytes") or 65536), 262144))
    except (TypeError, ValueError):
        max_bytes = 65536
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        raw = fh.read(max_bytes)
    kind = _archive_kind(file_name)
    if kind in ("loc", "joint", "fits"):
        return {"ok": True, "result": {
            "name": file_name, "size": size, "kind": kind, "format": "fits",
            "header": _fits_header_text(raw[: _ARCHIVE_FITS_HEADER_BYTES]),
            "truncated": size > max_bytes,
        }}
    return {"ok": True, "result": {
        "name": file_name, "size": size, "kind": kind, "format": "text",
        "text": raw.decode("utf-8", "replace"),
        "truncated": size > max_bytes,
    }}


def _archive_fetch(args: dict) -> dict:
    """取回归档文件（base64），用于回传给用户下载。限制单文件大小。"""
    import base64

    directory = _archive_dir(args.get("base_path"), args.get("tcat_id"))
    file_name = os.path.basename(str(args.get("file_name") or ""))
    if not directory or not file_name:
        return {"ok": False, "result": "归档目录不可用或缺少文件名"}
    path = os.path.realpath(os.path.join(directory, file_name))
    if not path.startswith(os.path.realpath(directory) + os.sep) or not os.path.isfile(path):
        return {"ok": False, "result": "文件不存在或不在归档目录内"}
    try:
        limit = max(1, min(int(args.get("max_bytes") or 2097152), 5242880))
    except (TypeError, ValueError):
        limit = 2097152
    size = os.path.getsize(path)
    if size > limit:
        return {"ok": False, "result": f"文件过大（{size} 字节，上限 {limit}），不予回传"}
    with open(path, "rb") as fh:
        raw = fh.read(limit)
    return {"ok": True, "result": {
        "name": file_name, "size": size, "kind": _archive_kind(file_name),
        "encoding": "base64", "content": base64.b64encode(raw).decode("ascii"),
    }}


async def _ws_loop(ws_url: str, collector_key: str, get_descriptor: Callable[[], dict]) -> None:
    """持续 WebSocket 连接，接收命令并回传结果。"""
    import websockets  # 运行时导入，采集器可选安装

    retry_delay = 5
    from reliable_restart import RestartProtocol
    protocol=RestartProtocol(collector_key)
    url = f"{ws_url}?key={collector_key}"

    while True:
        try:
            async with websockets.connect(url, ping_interval=30, ping_timeout=10) as ws:
                log.info(f"[ws] 已连接平台 {ws_url}")
                retry_delay = 5  # 连接成功后重置退避
                await ws.send(json.dumps(protocol.hello()))
                async for raw in ws:
                    try:
                        data = json.loads(raw)
                    except json.JSONDecodeError:
                        continue

                    cmd = data.get("cmd", "")
                    args = data.get("args", {})
                    request_id = data.get("request_id", "")
                    log.debug(f"[ws] 收到命令 cmd={cmd} args={args}")

                    if await protocol.handle(data,ws,get_descriptor,_handle_command):
                        continue
                    result = await asyncio.to_thread(_handle_command,cmd,args,get_descriptor())
                    await ws.send(json.dumps({**result, "request_id": request_id}))

        except Exception as e:
            log.warning(f"[ws] 连接断开，{retry_delay}s 后重连: {e}")
            await asyncio.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 60)


def start(platform_url: str, collector_key: str, get_descriptor: Callable[[], dict]) -> threading.Thread:
    """
    在后台 daemon 线程中启动 WebSocket 客户端。

    platform_url   : 平台 HTTP 地址（http:// 或 https://），内部自动转为 ws:// 或 wss://
    collector_key  : COLLECTOR_KEY 明文
    get_descriptor : 无参可调用，返回当前系统描述符（每次调用前刷新）
    """
    ws_url = (
        platform_url
        .replace("https://", "wss://")
        .replace("http://", "ws://")
        .rstrip("/") + "/ws/collector"
    )

    def _run() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(_ws_loop(ws_url, collector_key, get_descriptor))
        finally:
            loop.close()

    t = threading.Thread(target=_run, daemon=True, name="collector-ws")
    t.start()
    log.info(f"[ws] 客户端线程已启动 → {ws_url}")
    return t
