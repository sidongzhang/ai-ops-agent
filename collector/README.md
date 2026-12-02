# 采集器 (Collector)

装在**客户自己网络内**的轻量采集器。双通道出站连平台——
平台不需要入站访问客户内网；服务配置会保存必要的内网地址，凭据按现有加密配置管理。

```
客户内网  [collector/run.py]
   ├─ 上行（HTTP 轮询）─────出站 HTTPS──> 平台
   │   └ 探活结果每 30s 上报一次
   └─ 下行（WebSocket 持久连接）─出站 WSS──> 平台
       └ 平台可随时下发命令：拉日志 / 搜日志 / 实时探活，采集器立即执行回传
```

## 接入步骤

1. 在控制台为某套系统创建采集器，拿到一次性密钥：
   ```
   POST /systems/{id}/collectors  {"name": "客户A机房采集器"}
   → { "collector_key": "xxxx", ... }
   ```
2. 在客户网络里的一台机器上安装依赖并运行采集器：
   ```bash
   pip install requests websockets   # websockets 用于下行通道（可选）
   
   PLATFORM_URL=https://platform.example.com \
   COLLECTOR_KEY=xxxx \
   COLLECTOR_INTERVAL=30 \
   python collector/run.py
   ```
   也可以在仓库根目录构建 Docker 镜像后运行：
   ```bash
   docker build -f collector/Dockerfile -t aiops-collector:local .
   docker run -d --restart=unless-stopped \
     -v aiops-collector-state:/var/lib/aiops-executions \
     -e PLATFORM_URL=https://platform.example.com \
     -e COLLECTOR_KEY=xxxx \
     --name aiops-collector aiops-collector:local
   ```
   测试可加 `--once` 只跑一轮（跳过 WebSocket 启动）。

之后控制台对该系统的健康面板会显示「采集器上报」的快照（含上报时间）。

## 下行通道（WebSocket）

采集器启动后自动尝试连接 `wss://platform/ws/collector?key=KEY`，
平台可通过以下 API 向该采集器发送命令（同步等待结果，最长 30s）：

```
POST /systems/{id}/collector/exec
{
  "cmd": "fetch_logs",
  "args": {"service": "web", "lines": 50}
}
```

支持命令：

| cmd | args | 返回 |
|---|---|---|
| `fetch_logs` | `service`, `lines`（默认 50） | 日志文本（string） |
| `search_logs` | `service`, `keyword`, `lines`（默认 200） | 匹配行（string） |
| `health_check` | `service`（空=全部） | 健康状态列表（list） |
| `query_prometheus` | `service`, `query`（PromQL） | 在对方内网查询 Prometheus 即时指标 |
| `query_prometheus_range` | `service`, `query`, `start`, `end`, `step` | 查询 Prometheus 时序范围数据 |
| `prometheus_discover` | 已登记的 `service` | 只读发现抓取目标、支持的指标及标签；不执行业务 SQL |
| `run_redis_command` | `service`, `command` | 执行白名单 Redis 只读命令 |
| `run_kafka_command` | `service`, `command` | 执行白名单 Kafka topics/consumer-groups 查询 |
| `restart_systemd` | `service`, `unit` | 仅重启服务注册配置中的 systemd unit（需审批） |
| `restart_container` | `service`, `container` | 仅重启注册配置中完全匹配的容器；必须经过平台审批 |

**如果 `websockets` 包未安装**：下行通道跳过，上行轮询照常工作。
**`COLLECTOR_WS=false`**：手动禁用下行通道。

## 受审批的可靠重启（0.3.0）

所有平台重启入口先生成申请，再由有权限的 OPS 账号批准。通用命令
接口不再接受直接重启。旧采集器仍能只读监控，但须升级后才能执行重启。

执行记录使用本地 SQLite，执行前后持久落盘。Python 默认目录为
`~/.local/share/aiops/executions/`；可用 `AIOPS_EXECUTION_STATE_DIR` 指定持久目录。
同一密钥对应独立记录身份；升级必须复用原目录和原密钥，不要删除目录后
当作原执行方继续使用。Docker 必须复用同名数据卷，不可将记录仅放在容器可写层。
本机一键启动使用 `.dev-stack/executions/`；重新安装或迁移前备份该目录。

记录写入失败时拒绝新的重启，保留可用的只读能力。相同操作编号只查询
已有状态，不再次执行；断线重连核对结果，不重发重启。批准后须在2分钟
内开始发送，过期命令不执行。已结束记录保留90天，未知记录不自动删除。
本地记录丢失、执行中崩溃或无法核实时必须保留未知，不以服务探活正常
推定原命令执行成功。平台和采集器所在主机须保持时钟同步。

## 依赖

| 包 | 用途 | 必需 |
|---|---|---|
| `requests` | 上行 HTTP 轮询 | 是 |
| `websockets` | 下行 WS 通道 | 可选（不装则无下行） |
| `connectors/` | 探活能力（仓库根目录） | 是 |

可用 pyinstaller / Docker 打成单文件或镜像分发给客户。
# HTTP 健康检查规则（采集器 0.3.1 起）

默认只有 2xx 通过；不跟随重定向，3xx 提示配置实际健康入口。
401、403、404 不再默认通过。可在 OPS 的“HTTP规则”中指定预期状态码。
可选 JSON 校验示例：`"json_check": {"field": "status", "equals": "UP"}`。
字段为点分隔的对象路径，值严格匹配 JSON 类型（不执行表达式）。
缺字段、非 JSON、值不符均返回检查失败；未启用 JSON 校验时只看状态码。
这些检查仅说明指定接口的观测，不证明完整业务正常。
旧采集器必须升级后才会使用新规则；升级保留原密钥和执行记录目录。
# Prometheus 查询隔离（0.3.3 起）

远程指标查询始终绑定本系统的采集器；采集器离线、目标未配置或查询失败时，不回退查询平台本机。
支持已有 HTTP 类型的 Prometheus 就绪检查（例如 `http://127.0.0.1:9090/-/ready`），查询时在采集器端解析其 API 基址；HTTP 探活配置本身不变。
同样支持 Prometheus 专用连接器及反向代理路径前缀。命令只能选择已登记服务，不能通过参数传入其他地址。
旧采集器不识别 HTTP 类型的指标查询时需升级；在升级前，平台明确显示失败，不以平台本机数据替代。

# Windows 离线采集包（0.3.2 起）

控制台 ZIP 下载现为 Windows x64 / CPython 3.12 专用离线依赖包，包含固定版本、
SHA-256 清单及全部已锁定 wheels。完整解压后双击 `install_and_run_windows.bat`，
在采集器目录内创建独立 `.venv`，仅从包内安装；后续双击 `run_collector.bat`。
关闭窗口停止，不安装后台服务。离线安装仍要求已有 Python 3.12 x64；运行需要联网。
Windows 真机安装、启动和联网仍待目标机器验收，不能以 Mac 上的检查代替。

平台维护者在联网构建机预备依赖：

```sh
uv tool run --from pip python scripts/prepare-collector-offline.py
python scripts/prepare-collector-offline.py --check
```

下载接口不运行 pip，不临时下载依赖；wheelhouse 缺失或损坏直接拒绝打包。
`wheels/` 是可重建的发布资源，不提交 Git；部署镜像前须运行预备命令，Docker 构建会校验。
重新下载已有采集器包时使用原密钥，不需要删除或创建新采集器。
首次只读接入不配置控制目标；升级保留原密钥、运行账号与执行记录目录。
包内 `collector-config.json` 含密钥，不能公开分发；日志不记录这个密钥。
下文 Linux/macOS/Docker 命令针对项目源码，不是此 Windows 离线包的安装方式。

# 原始报告与绑定指标（0.3.4 起）

旧 `run_readonly_query` 请求仍直接拒绝。未单独启用业务数据库连接的系统，业务问答读取业务方上传的原始日报/周报。
Prometheus 先只读发现，再由管理员确认 MySQL 实例和磁盘/卷映射；之后仅执行绑定的固定指标查询。无匹配、离线或查询失败不回退到平台本机。
升级保留 `collector-config.json`、原密钥、`.venv` 和执行记录目录，退出旧采集器后覆盖升级文件再启动；不要同时启动同一密钥的两份采集器。
Windows 真机尚需目标方实际启动验证。详见 `docs/external-report-and-metrics.md`。

# 业务数据库连接（平台直接查询）

业务查询不再依赖采集器。在每个系统的“配置 → 数据库连接”填写 MySQL 地址、只读账号、
密码和 TLS 信息，保存并测试成功后，Agent 通过平台后端直接查询。密码加密保存，
不会下发给采集器或模型。旧采集器查库命令不再执行，也不会自动迁移或启用旧绑定。

连接地址支持 `jdbc:mysql://主机:端口/业务库` 格式，执行使用 Python MySQL 驱动，
无需 Java。平台必须实际能访问所填地址；Docker 内部名称不是跨服务器入口。

采集器仍用于远程 Prometheus 指标、探活及已授权的其他采集功能。
Docker 监控包仍可从控制台下载；其部署和身份流程与平台数据库连接独立。
