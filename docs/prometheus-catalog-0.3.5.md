# Prometheus 通用指标接入与查询（采集器 0.3.5）

本次解决“Prometheus 已经连通，但只能识别一小组固定 MySQL／磁盘指标”的问题。对方已有的自定义指标也可以按名称搜索和读取，不要求对方先逐个整理指标、不重新登记同一个 Prometheus，不连接业务数据库。

## 用户怎么用

1. 将 `AIOps采集器_H1_Windows完整离线包_0.3.5.zip` 交给 H1 的部署负责人。它沿用系统 4、原采集器 10 的身份，包含配置及完整离线依赖，不需要重新创建采集器。
2. 对方关闭旧采集器窗口，解压整个包，双击 `双击这里-安装并启动.bat`，保持窗口开启。要求 Windows x64＋已有的 CPython／Anaconda Python 3.12。升级沿用原 Windows 账号和执行记录目录，不删除原记录。
3. 平台打开“监控系统 → SVOM Windows H1（测试）→ 监控 → Prometheus 指标目录与查询”，点击“发现抓取目标”。只读发现由 owner／operator 使用，确认目标范围只允许 owner。
4. 展开“目标范围”，确认哪些 job／instance 属于本系统，再点击确认。已有历史发现记录中有 `prometheus / localhost:9090` 及 `algp-local-resources / host.docker.internal:9189`；升级后应以新的实际发现为准。不要因名称相似就选择其他业务的目标，也不要把 Prometheus 自身指标当作 MySQL 指标。
5. 搜索 `cpu`、`内存`、`磁盘`、`mysql` 或指标名称，选择一个指标和已确认目标，点击“读取样本”。必要时添加精确标签，如 `{"volume":"D:"}`。页面呈现来源说明、单位、标签、样本时间、过期和部分结果，不把空数据当 0。
6. Agent 使用共享工具 `query_prometheus_metrics`，先 search 再 read。Pydantic 和 Pi 工具协议都已适配；Pydantic 仍为主引擎，Pi 开关不变。正常问答不需要用户手工填写 PromQL。

入口：[H1 监控系统](https://aiops.tiancaizhaozhao.dpdns.org/#/systems/4)。刷新后选择“监控”。

## 实际执行流程

用户或 Agent 提出查询 → 当前组织／系统校验 → 读取已登记 Prometheus 及已确认目标 → 原采集器 WebSocket／内部桥 → 采集器检查结构化参数 → 调用对方 Prometheus HTTP API → 校验目标标签、时间、数值与返回范围 → 页面或 Agent 引用样本。

目标发现使用 `/api/v1/targets?state=active`。指标名称使用带 `match[]` 的 `/api/v1/label/__name__/values`，限定已确认的 job 和 instance；目录按需分页，默认近 5 分钟，历史区间读取按所请求窗口查名称。选择指标后用 `/api/v1/targets/metadata` 读取对应目标的 HELP／TYPE／UNIT，再用 `/api/v1/query` 或 `/api/v1/query_range` 取样本。

接口依据：[Prometheus 官方 HTTP API](https://prometheus.io/docs/prometheus/latest/querying/api/)。目标元数据接口是实验性接口，旧版或 remote-write 场景可能缺失；此时保留原始数值，明确类型／单位未知，不按名称臆造。

## 已实现的范围与边界

- 不再用固定 MySQL 白名单代表整个指标目录；支持目录内任意合法名称的数值序列，包括已有自定义指标。原有标准 MySQL／数据卷映射放在折叠的可选专用区。
- 精确选择 job／instance，最多确认 10 个目标。目标新增不会自动扩权；端点变化需重新发现并确认。原采集器离线不切到其他机器，不查平台本机。
- 支持当前值、历史区间、Counter 的 rate／increase。速率／增量仅在目标元数据明确声明 Counter 时计算，不对未知类型或 Gauge 猜算。
- 目录每页最多 50 个名称，总目录最多 5000；超过总量明确拒绝并提示缩小目标。采集器目录缓存 60 秒，缓存含系统、采集器、端点及范围确认身份，不串系统。
- 单次 HTTP 响应最多 2 MiB、连接／读取超时 3／7 秒、流读取检查总期限；Prometheus 计算 timeout 为 5 秒。不跟随重定向。只允许固定 API 路径与平台构造的表达式，不接收任意 URL 或 PromQL。
- 每次返回最多 50 条序列，多于此数标记部分结果，可增加标签缩小。历史区间最多 24 小时，步长 15～3600 秒，每条序列最多 300 点。Agent 工具内容最多 10000 字符；过大时缩减序列并明确标记，单条过大要求缩小查询，不悄悄截断单条时间线。
- NaN、Inf、无效时间及不属于指定标签的样本不作为测量返回。当前值超过 5 分钟标过期，明显超前标时钟异常。目录查询成功本身不作为具体数值的取证成功。
- 返回时间是 Prometheus 的求值时间，不保证等于原始采集时间；普通即时选择器固定 `lookback_delta=5m`，速率另注明窗口。不能仅凭求值时间新就断言 exporter 刚完成采集。口径见[官方 Staleness 说明](https://prometheus.io/docs/prometheus/latest/querying/basics/#staleness)。
- 指标来源声明的单位不等于平台独立核实；来源没有 UNIT 时显示未知，保留 HELP。表／索引体积、宿主磁盘／Docker 虚拟机空间与 MySQL 数据目录实际占用不能互相替代。
- 不支持任意 PromQL、多指标自由算式或原生直方图样本解码；本版针对数值时间序列。没有被对方采集或没有匹配标签的数据无法凭连接产生，届时才需对方补采集。
- 不自动安装 exporter，不修改对方 Prometheus 配置，不连接业务 SQL，不执行重启，不新增模型调用。

## 代码位置

- `shared/prometheus_catalog.py`：平台与采集器共用参数边界、HTTP 读取、目录、元数据和样本验证。
- `collector/ws_client.py`：`prometheus_catalog` 只读命令；`collector/run.py` 版本 0.3.5。
- `backend/app/services/prometheus_catalog.py`：目标发现、owner 确认、查询、来源和模型上下文边界。
- `backend/app/api/prometheus_access.py`：`catalog/status`、`catalog/discover`、`catalog/scope`、目录搜索、`catalog/query`。
- `backend/app/services/diagnostics/tool_providers.py`：按系统注入查询回调；`backend/app/agent/diagnostics/tools.py`：Agent 工具。
- `backend/app/services/collectors/exec.py`：派发前校验及固定原采集器；内部桥和通用命令入口共享边界。
- `frontend/src/features/system-detail/components/PrometheusCatalogCard.vue`：目标确认、搜索、分页和样本展示。
- `backend/tests/test_prometheus_catalog.py`：自定义指标、隔离、故障、权限及两引擎的确定性验收。

## 验收口径

已通过固定样本的 Pydantic FunctionModel 搜索后取样、Pi 工具桥重放与身份拒绝，均未调用真实模型。包内 11 个 Windows 兼容依赖已校验，解压后源码在脱离仓库且禁用网络的环境完成导入与语法检查；这些检查不等于 Windows 真机安装通过。

平台构建和隔离用例通过不代表 H1 已升级或已读到真实自定义样本。必须等 H1 使用 0.3.5 启动，实际发现目标、由管理员确认范围并读取实际样本后，才能确认该目标端到端通过。

### 2026-10-30 本次结果

- 后端全量：648 passed，168 条既有弃用警告；最后的时间口径说明及外部数据封装修正另通过 41 个相关用例。
- 后端／共享模块 ruff 与 `git diff --check` 通过。前端构建通过；新目录组件 ESLint 无错误或警告，项目全量 ESLint 有 18 条既有警告，无错误。构建仍有现有大 chunk 提示。
- 离线评测脚手架 64 项用例、quality-v2 格式检查及 legacy-v1 mock 门禁通过，不代表真实模型准确率。
- 控制台通过 Cloudflare 实际打开新版“监控”页，确认通用目录在前、专用 MySQL 区默认折叠。点击只读发现后，H1 返回不支持新目录命令，页面正确提示升级完整采集器 0.3.5；未写入新的目标授权。
- 平台 API 本机与 Cloudflare `/healthz` 均通过；确认无活跃诊断及重启操作后优雅刷新 worker，新前端已发布并保留旧 hash 资源。Pi 仍关闭；本机 SVOM／ALGP／HXMT 未启动。
- 完整 ZIP 共 43 项，11 个 Windows 依赖 SHA-256 校验通过；独立解压环境禁网导入通过。最终 ZIP SHA-256 为 `b5e03ccee1c1f179bb598452053d23f1aa03e743870e30ee00ae63e7fa632cb2`，沿用 H1 原采集器身份。
- 待验收：对方 Windows 真机安装／启动、升级后的真实目标目录、管理员确认范围后的真实样本、使用真实模型的指标问答。本次没有真实模型调用，没有重启业务容器、安装 exporter 或发送测试通知。
