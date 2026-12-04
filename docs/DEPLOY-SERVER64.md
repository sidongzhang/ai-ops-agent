# 64 服务器维护

正式开发目录：`/data/zhangsidong/ai-ops-agent/repo`。后续在 64 上修改、验证、提交并推送 GitHub；Mac 的旧目录作为迁移回退副本，不再作为发布源。

所有内容位于 `/data/zhangsidong/ai-ops-agent/`：

| 目录 | 内容 |
| --- | --- |
| repo | 前后端、采集器和离线包工具的 Git 源码 |
| config | 私有环境变量、口令、隧道凭据、网关和服务配置，不提交 Git |
| data | PostgreSQL、Redis、知识库、附件、嵌入模型和静态发布版本 |
| runtime | Python、PostgreSQL + pgvector、Redis、uv、Caddy、cloudflared、Ollama |
| logs | 平台各进程日志 |
| backups | 迁移快照及数据库备份，不提交 Git |
| run | 本地 socket 等运行文件 |

systemd 用户服务的实际单元在 `config/units/`，注册链接位于 `~/.config/systemd/user/`。已启用用户 linger，可在退出 SSH 或服务器重启后运行。

## 常用命令

```bash
cd /data/zhangsidong/ai-ops-agent/repo
python3 scripts/server64.py status
python3 scripts/server64.py backup
python3 scripts/server64.py deploy
python3 scripts/server64.py stop
python3 scripts/server64.py start
```

部署先备份数据库，按锁文件安装依赖、检查并构建前端，保留前一代静态资源，切换发布版本；停止 worker/beat 后重启 API，API 通过健康检查后恢复任务。不会自动拉取代码或覆盖未提交修改。数据库版本变化时，仅回滚代码不等于回滚数据库；先备份当前数据库，再按迁移版本恢复。

验证完成后提交并推送当前功能分支，不直接覆盖 master：

```bash
git status
git add <本次修改文件>
git commit -m "说明实际修改"
git push origin HEAD
```

## 部署边界

仅运行 AIOps，不启动 ALGP、SVOM、HXMT 被监控业务。PostgreSQL 15432、Redis 16379、API 18000、Web 18080、嵌入服务 11464 仅监听回环。公网通过独立 aiops-server64 隧道接入，保留原域名，避免影响同一旧隧道承载的其他业务。

API 运行单进程，以兼容当前采集器 WebSocket 桥；普通任务和诊断任务分别由独立 Celery worker 消费。用户、系统、采集器身份和凭据加密密钥从原库迁移。原来的本地测试系统自动巡检暂停，必须确认目标地址后再启用，防止把旧 localhost 当成 64 的服务。

代码沙箱保留容器模式的限制，当前用户无 Docker 权限时该工具明确失败，不会降级为读取平台配置的本机执行。其他功能不依赖该沙箱。Prometheus 接入仍按当前已实现的通道运行；数据库直连能力已迁移，仍需从 64 实际验证远端网络和 TLS。

## 私有配置与恢复

环境变量在 `config/app.env`，`repo/.env` 为其链接。不要将配置、数据库备份、GitHub 部署私钥或隧道凭据推送到 GitHub。`config/source.env` 和 `backups/migration-20261202/controlplane.dump` 保留迁移前配置与数据。GitHub 采用仅本仓库的独立部署密钥，不复制 Mac 的私人密钥。

依赖版本以 `runtime/services/conda-meta/` 和项目 Python/npm 锁文件为准。基础环境由 conda-forge 的 Python 3.12、PostgreSQL 16、pgvector、redis-server、uv 构建，无需管理员权限。修改服务配置后运行 `systemctl --user daemon-reload`；查看 `logs/` 和 `journalctl --user -u aiops-api` 排错。

公网隧道的启动预检误判连通性；实际 IPv6 HTTP/2 四路连接验证成功，因此配置跳过预检。运行时仍以连接日志及公网健康检查判断可用性。DeepSeek API 已从 64 验证直连认证和模型请求；私有 app.env 的 NO_PROXY 与 no_proxy 均包含 api.deepseek.com，避免模型请求依赖 Mac 代理。其他目的地址（包括 GitHub）继续按原有代理配置运行，其持续可用性仍是外部依赖。

非敏感服务配置快照在 deploy/server64；真实配置仍在专属目录 config。修改后同步这两处并提交配置快照，切勿提交 app.env。

## 数据库会话时区

应用连接 PostgreSQL 时固定会话 timezone=UTC，不修改共享服务器的全局时区。现有模型使用 timestamp without time zone 列，调度器按 UTC 解读；若会话沿用 +08 时区，带时区参数会在写入时偏移八小时，使诊断 outbox 的派发时间落在未来。API、worker、beat 需一起更新连接配置。

真实 PostgreSQL 的回归测试只执行 SELECT 和事务内会话设置，不写应用数据：设置 AIOPS_TEST_POSTGRES_URL 后运行 backend/tests/test_database_timezone.py。完整单元测试显式使用 ENVIRONMENT=dev 和独立 SQLite 测试库；生产沙箱限制保持启用。

## 当前数据源模式

64 的私有配置设置 `COLLECTOR_ENABLED=false`。本次发布不挂载采集器注册、下载、配置拉取、上报、命令桥和 WebSocket 路由，不再通过采集器执行远程巡检、日志读取或重启。旧记录保留，页面隐藏相关入口。需要恢复兼容模式时须由维护者显式修改开关并重启，不会因查询失败自动恢复。

Agent 使用统一能力过滤：模型工具目录和实际执行网关同时屏蔽旧入口，Pydantic 与 Pi 采用相同规则。知识库、平台 Prometheus 目录与样本、业务 MySQL、已配置授权工具继续使用；空服务登记列表不是未接入的证据。数据库 `connection` 是固定只读连接/版本检查，业务 SELECT 仍限定已授权业务库，不开放系统变量或全库管理查询。

新回归覆盖开关关闭后的路由、工具隐藏与网关拒绝、RAG/自定义工具保留、固定数据库连接检查、失败查询不计成功证据。兼容模式的完整测试使用 `COLLECTOR_ENABLED=true`，关闭模式由专项测试及实际部署验证。

### 数据库运行状态查询

`business-mysql/query` 的 `operation=status` 使用现有连接执行固定白名单的 `SHOW GLOBAL STATUS` 和 `SHOW GLOBAL VARIABLES`，读取连接数、连接上限、运行秒数、累计查询/慢查询次数和慢日志开关。用户提交的 SQL 不会进入这些固定语句；普通 `operation=query` 仍拒绝任意 SHOW、变量和跨库查询。状态查询沿用连接修订校验、租户鉴权、只读事务、超时和审计。累计计数不是当前 QPS；QPS 必须比较两个有效快照并核对计数重置。慢日志关闭与累计慢查询非零可以同时成立。此功能不读取日志正文或自动修改日志配置。

### 模型输出与查询收尾

模型返回 DSML 工具调用文本时，不将其当作答案或解析后执行。运行按未完成处理，保留实际工具轨迹和用量，且不绕过预算自动重跑。历史报告和流式预览仅投影为未完成提示，原始审计记录不改写。业务表目录支持 `operation=tables, table=关键词` 的绑定参数筛选；已有业务资料定位的表可直接核对字段，避免为最近若干条记录翻完多页全库目录。
