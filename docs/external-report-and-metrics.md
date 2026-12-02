# 外部报告接入与指标查询

> 2026-10-30补充：接收端已直接支持顶层production-daily.v2／production-weekly.v2结构；无需来源方搬移window等字段。完整协议、回执及联调步骤见[生产报告v2接入说明](production-v2/AIOps生产日报周报V2接入与联调说明_20261030.md)。下文旧data/context格式继续支持。

业务方负责生成、核对日报/周报内容，平台接收并保存原始事实材料。接收成功不等于独立核验业务数据。
正常对话按需读取已上传报告，回答注明报告编号、窗口和生成时间；报告之外的数据不通过业务SQL补查。

## 上报接口

复用 `POST /openapi/v1/production/daily`、`POST /openapi/v1/production/weekly`。
旧 `POST /openapi/v1/reports/daily` 和 `/reports/weekly` 仍接收文字报告并归档，忽略旧的自动AI加工请求。
请求头：`Authorization: Bearer <已有系统Token>`、`X-System-Code: <系统编码>`、`Content-Type: application/json`。
Token必须具有`report:submit`，系统归属取自Token验证，不信任正文里的系统声明。

下面全部是构造的协议示例，不代表真实生产数据：

```json
{
  "request_id": "daily-20261029-v1",
  "title": "业务方生产日报",
  "period": "业务方定义的统计窗口",
  "summary": "业务方编写的简短摘要",
  "body": "可选的Markdown或纯文本正文",
  "data": {
    "trigger_count": 1,
    "events": [
      {"id": "example-event-1", "time": "2026-10-29T12:00:00+08:00", "ra": 123.4, "dec": -20.1}
    ]
  },
  "context": {
    "timezone": "Asia/Shanghai",
    "window_start": "2026-10-28T20:00:00+08:00",
    "window_end": "2026-10-29T20:00:00+08:00",
    "generated_at": "2026-10-29T20:01:00+08:00",
    "complete": true,
    "units": {"events.ra": "deg", "events.dec": "deg"},
    "dataset_contracts": {
      "/events": {
        "schema": "business-event", "version": "1", "complete": true,
        "record_id_field": "id", "time_field": "time",
        "units": {"ra": "deg", "dec": "deg"}
      }
    }
  }
}
```

业务字段由业务方自定义；示例的爆发字段不是所有系统必须采用的字段。
`complete`表示业务方声明，不是平台认证。未提供或声明false时，回答必须保留完整性限制。
`dataset_contracts`是可选的机器可读口径声明；需要跨报告去重count/sum时才必须提供。
跨报告必须有完整窗口覆盖、相同口径版本/单位、稳定记录标识及时间；重复标识内容冲突时拒绝合计。
平台不把不完整页数或失败结果当作0，也不把日报窗口的总量套用为自然日总量。

整个UTF-8请求体最多10MiB，含正文和JSON；Content-Length及分块请求均限制，超限返回413，绝不静默截断保存。
同一系统同一编号和内容重复提交返回原消息。编号相同但内容/类型不同返回409。
更正使用新`request_id`，增加`supersedes`为前一版本的源`request_id`，保留同一报告类型和窗口；不能更正其他系统的报告，不能从旧版本分叉覆盖已有更正版。
默认查询有效新版本；原始历史保留。来源重试必须使用同一冻结内容，不能每次改变生成时间。

## 平台查询

登录用户：`GET /systems/{system_id}/reports`，按当前租户和系统鉴权。
可选`report_type`、`date_from`、`date_to`（ISO时间，含时区，左闭右开）、`offset`、`include_history`。
先查目录，再传`report_id`读取，`data_path`为相对data的JSON Pointer，例如`/events`、`/events/0/ra`。
`/$context`可读取来源口径和单位；`text_offset`续读文字。
单页最多50条，单次返回最多10000字符，继续位置明确返回；巨大的单项要求选择更具体路径，不冒充已完整返回。
普通聊天不加载全部日报，诊断Agent通过统一工具`query_uploaded_reports`按需读取。

## Prometheus

控制台目标系统的“监控”页提供只读发现、管理员确认绑定和指标读取。
需要采集器0.3.4；新完整离线包包含更新源码和原有固定依赖，不要求开放数据库公网端口。
发现读取已登记Prometheus的active targets、指标名称和支持指标的序列标签，不安装或改动对方exporter。
管理员明确选择MySQL服务、实例标签和磁盘/卷；存储必须填写与数据目录的映射依据。绑定保留发现时的采集器编号；原采集器离线时不切换到其他主机。发现结果超过30分钟或地址改变需重新发现确认；MySQL服务配置改变、移除或停用后，原绑定不可继续查询。只有组织owner可确认绑定，operator可只读发现。
未绑定、离线、查询失败、无匹配指标、目标不唯一均明确说明，不回退平台本机或业务SQL。
外部任意PromQL通道限制为已绑定的固定MySQL指标表达式，旧采集器也受到平台派发前校验。

- MySQL连接数、查询速率、运行时间：需对方mysqld_exporter采集对应指标。
- Windows盘容量/剩余：需windows_exporter的logical_disk，并绑定正确volume。
- Linux卷容量/可用/空闲：需node_exporter对应文件系统指标，并绑定正确instance和mountpoint。
- 表/索引体积：来自mysqld_exporter的info_schema.tables元数据估算；可能受统计信息缓存影响，不等于数据目录实际占用。
- 数据目录实际占用：没有目录/卷证据时不宣称可查，不用表大小或宿主机整盘使用量代替。

Windows Docker Desktop/WSL虚拟机、Windows宿主机和容器数据卷不是同一文件系统，必须由业务管理员确认映射。

## 迁移影响与验收边界

所有外部系统的业务SQL工具、通用采集器SQL接口及内部派发被拒绝；外部描述符不再携带`readonly_database`或`data_analysis`连接配置。
升级采集器也会拒绝本地旧SQL命令。现有algp旧业务数据集查询因此停用，改为报告问答；历史审计保留。
平台自身08:00巡检健康日报与外部生产日报独立；本改造不更改业务方20:00上报调度，不修改对方业务统计内容。
报告生成和exporter本身可能在业务方内部读取其数据库，这属于业务方原有授权范围；平台不持有外部业务SQL执行能力。

本机隔离测试不等于目标Windows真机验收；目标采集器离线或未升级时必须保留发现/绑定/真实指标验收待办。
