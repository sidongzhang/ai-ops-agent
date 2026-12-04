"""Conservative normalization of explicit tool failures, not a factual verifier.

A successful invocation does not prove that a model's conclusion is correct. We
preserve the existing evidence UI and do not enable unbounded model rechecks.
"""
import re
import json


# A tool attempt alone does not establish evidence or verify a factual claim.
REPORT_EVIDENCE_TOOLS = frozenset({
    'query_resource_overview',
    'query_uploaded_reports', 'query_mysql_metrics', 'query_prometheus_metrics',
    'query_business_dataset', 'query_business_data', 'query_business_mysql',
    'query_prometheus', 'query_prometheus_range',
    'list_services', 'check_service', 'check_container_state',
    'read_logs', 'search_logs', 'read_service_logs', 'search_service_logs',
    'run_kafka_command', 'run_redis_command', 'run_readonly_query',
    'list_archive_files', 'read_archive_file', 'fetch_archive_file', 'run_python_analysis',
    'search_knowledge_base', 'load_runbook', 'mcp_call',
})
# 可用性工具：只能证明"服务是否活着"，不能证明业务计数（探活成功 ≠ 计数为真）。
AVAILABILITY_TOOLS = frozenset({'list_services', 'check_service', 'check_container_state'})
# 数据类证据：返回值里能承载可核对的事实/数值（数据集/指标/日志/中间件/归档/分析）。
DATA_EVIDENCE_TOOLS = REPORT_EVIDENCE_TOOLS - AVAILABILITY_TOOLS

_QUANT = re.compile(r'\d[\d,\.]*\s*(?:次|条|个|项|份|台|家|起|%|％|字节|GB|MB|KB|TB|B|ms|s|秒|分钟|小时|天)')
CAVEAT = (
    '\n\n> ⚠️ 本回答包含具体数字，但本轮诊断中**未发现对应的取证工具调用**'
    '（业务数据集 / 指标 / 日志 / 健康检查 / 归档文件等）。请以工具取到的实际数据为准。'
)
UNAVAILABLE_CAVEAT = (
    '\n\n> ⚠️ 本回答包含具体数字，但本轮诊断中**未获得成功的取证工具结果**'
    '（工具失败、被拒绝、超时、中断、结果为空或状态缺失）。这些数字尚未核实，请以实际查询结果为准。'
)


def has_quantitative_claims(answer: str) -> bool:
    return bool(_QUANT.search(answer or ''))


def evidence_tools_used(tool_calls, *, tools=None) -> bool:
    """Whether an evidence tool was attempted, including failed attempts."""
    allowed = tools if tools is not None else REPORT_EVIDENCE_TOOLS
    return any(call.get('tool') in allowed for call in tool_calls or [] if isinstance(call, dict))


def evidence_available(tool_calls, *, tools=None) -> bool:
    """Successful evidence exists; relevance and factual correctness are not checked.

    `tools` 可收窄证据范围：量化结论应传 DATA_EVIDENCE_TOOLS——探活/容器状态这类
    可用性检查不能证明一个无关的业务计数。
    """
    allowed = tools if tools is not None else REPORT_EVIDENCE_TOOLS
    return any(
        call.get('tool') in allowed
        and call.get('status') == 'success'
        and bool(str(call.get('output') or '').strip())
        and outcome_for_text(str(call['output']))[0] == 'success'
        and _contains_observation(call)
        for call in tool_calls or [] if isinstance(call, dict)
    )


def _contains_observation(call):
    """A successful empty metric lookup or missing log source is not a measurement.

    An explicitly empty scoped business query remains a valid observation of
    that query's empty result; it still cannot establish an unbounded conclusion.
    """
    text = str(call.get('output') or '')
    if call.get('tool') == 'query_resource_overview':
        body = text.split('\n', 1)[1] if text.startswith('【外部数据·') and '\n' in text else text
        try:
            result = json.JSONDecoder().raw_decode(body.lstrip())[0]
            return any(o.get('status') == 'available' and o.get('samples')
                for r in result.get('resources', []) for o in r.get('observations', []))
        except (ValueError, TypeError, AttributeError):
            return False
    if call.get('tool') == 'query_prometheus_metrics':
        body = text.split('\n', 1)[1] if text.startswith('【外部数据·') and '\n' in text else text
        try:
            # Tool output has an untrusted-data closing marker and may have a
            # cache trailer. Decode the leading object, never interpret trailers.
            result = json.JSONDecoder().raw_decode(body.lstrip())[0]
            return result.get('status') == 'samples_available' and any(
                sample.get('status') in {'current', 'historical'}
                for row in result.get('rows', []) for sample in row.get('samples', []))
        except (ValueError, TypeError, AttributeError):
            return False
    if call.get('tool') in ('query_prometheus', 'query_prometheus_range') and re.search(r'查询[^\n]*无数据|无可用指标|未返回任何指标', text):
        return False
    if call.get('tool') in ('read_logs', 'search_logs', 'read_service_logs', 'search_service_logs') and re.search(r'未配置日志来源|未找到日志|日志来源未配置', text):
        return False
    if call.get('tool') == 'search_knowledge_base' and '知识库中暂无相关记录' in text:
        return False
    return True


def apply_evidence_guard(answer: str, tool_calls, *, enabled: bool = True, now=None):
    """Annotate quantitative answers without evidence, without re-running the model.

    Unknown legacy result status stays unknown. Availability is not a claim-level
    verifier: a successful health check cannot establish an unrelated task count.
    """
    text = answer or ''
    meta = {'has_claims': False, 'evidence_tool_used': False, 'flagged': False,
            'evidence_available': False, 'verification': 'not_performed'}
    if not enabled:
        return text, meta
    meta['has_claims'] = has_quantitative_claims(text)
    meta['evidence_tool_used'] = evidence_tools_used(tool_calls)
    # 量化结论只认数据类证据；可用性工具（探活/容器状态）不足以支撑无关的业务计数
    required_tools = DATA_EVIDENCE_TOOLS if meta['has_claims'] else REPORT_EVIDENCE_TOOLS
    meta['evidence_scope'] = 'data' if meta['has_claims'] else 'any'
    meta['evidence_available'] = evidence_available(tool_calls, tools=required_tools)
    from .claims import check_claims
    try:
        meta['claim_consistency'] = check_claims(text, tool_calls, now=now) if now is not None else check_claims(text, tool_calls)
    except Exception:
        # Verification is an observer; failure must not retry the model or fail a completed run.
        meta['flagged'] = True
        meta['reason'] = 'validation_unavailable'
        meta['claim_consistency'] = {'checks': [], 'complete_answer_verified': False, 'error': 'validation_unavailable'}
        return text, meta
    meta['verification'] = 'bounded_checks_performed' if meta['claim_consistency']['checks'] else 'no_supported_claims'
    unresolved = [check for check in meta['claim_consistency']['checks'] if check['status'] != 'matches_tool_text']
    # Probe counts/latency are quantitative too. Match those narrowly against
    # their own fresh probe records instead of demanding an unrelated data tool.
    if meta['has_claims'] and not meta['evidence_available']:
        from .health_quantities import health_quantities_supported
        if health_quantities_supported(text, tool_calls, meta['claim_consistency']['checks'], _QUANT, now=now):
            meta['evidence_available'] = True
            meta['evidence_scope'] = 'matched_health_quantities'
    if meta['has_claims'] and not meta['evidence_available']:
        meta['flagged'] = True
        availability_only = evidence_tools_used(tool_calls, tools=AVAILABILITY_TOOLS) and not any(
            call.get('tool') in DATA_EVIDENCE_TOOLS
            for call in tool_calls or [] if isinstance(call, dict)
        )
        if meta['evidence_tool_used']:
            # 只做了探活/容器检查，却给出了业务计数 → 证据类型不对
            meta['reason'] = 'evidence_not_data_bearing' if availability_only else 'evidence_unavailable'
        else:
            meta['reason'] = 'no_evidence_tool'
    elif unresolved:
        meta['flagged'] = True
        meta['reason'] = 'claim_evidence_unresolved'

    return text, meta


def outcome_for_result(text: str, *, outcome: str = 'success') -> tuple[str, str]:
    """Keep engine interruption/failure, then normalize explicit connector errors."""
    if outcome != 'success':
        return str(outcome), ''
    return outcome_for_text(text)


def outcome_for_text(text: str) -> tuple[str, str]:
    if text.startswith('【外部数据·') and '\n' in text:
        text = text.split('\n', 1)[1]
    if any(marker in text for marker in ('工具访问被拒绝：', '提示注入防护：')):
        return 'denied', 'connector_denied'
    if 'MCP 工具返回错误：' in text:
        return 'error', 'connector_error'
    if text.startswith(('工具参数无效：', '工具执行失败：', '未找到 MCP server')):
        return 'error', 'connector_error'
    if text.startswith('工具超时：'):
        return 'timeout', 'deadline_exceeded'
    body = text.split('\n', 1)[1] if text.startswith('【外部数据·') and '\n' in text else text
    if body.startswith(('Prometheus 查询失败:', '远程 Prometheus 查询失败:', '远程 Kafka 查询失败:',
                        '远程 Redis 查询失败:', 'Redis 命令执行失败:', '执行失败:',
                        '连接 MCP server', '调用 MCP 工具失败', 'arguments_json 不是合法 JSON',
                        'arguments_json 必须是 JSON 对象', '系统中无服务', '当前系统登记的 Kafka 服务没有',
                        '未找到 Kafka 容器', '未找到 Prometheus 地址', '未找到 Redis 服务',
                        '当前系统未启用', '当前系统未配置', 'docker inspect ')):
        return 'error', 'connector_unavailable'
    if body.startswith(('业务数据库查询失败：', '报告查询无法确认：', '报告查询尚未配置', '尚未完成Prometheus指标绑定', 'MySQL指标不可用：', '指标查询不可用：', '资源查询不可用：')):
        return 'error', 'connector_unavailable'
    if body.startswith('外部业务SQL通道已关闭'):
        return 'denied', 'external_sql_disabled'
    if body.startswith('命令超时'):
        return 'timeout', 'connector_timeout'
    return 'success', ''
