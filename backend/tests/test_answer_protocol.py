import json

import pytest
from pydantic_ai import UsageLimits
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel, DeltaToolCall

from app.agent.harness.answer_protocol import contains_tool_protocol, display_answer, display_draft, INCOMPLETE
from app.agent.runtime.contracts import RuntimeExecutionError, RuntimeRequest
from app.agent.runtime.pydantic_runtime import PydanticRuntime

PROTOCOL = '<｜｜DSML｜｜ calls>\n<｜｜DSML｜｜ invoke name="query_business_mysql">SELECT 1</｜｜DSML｜｜ invoke>'


def test_display_guards_do_not_reinterpret_or_mutate_raw_audit_data():
    assert contains_tool_protocol(PROTOCOL)
    assert contains_tool_protocol('<|DSML|function_calls>payload')
    assert display_answer(PROTOCOL) == INCOMPLETE
    draft = {'messages': [{'text': PROTOCOL, 'state': 'generated'}]}
    projected = display_draft(draft)
    assert 'DSML' not in projected['messages'][0]['text']
    assert draft['messages'][0]['text'] == PROTOCOL
    for ordinary in ['最近一周共 0 条。', 'DSML 是一种标记', '```sql\nSELECT 1\n```', '<calls>XML</calls>']:
        assert display_answer(ordinary) == ordinary


def test_historical_report_read_is_safe_and_leaves_stored_answer_unchanged():
    from app.models.diagnostics import DiagnosisReport
    from app.services.diagnostics.reports import _report_out
    row = DiagnosisReport(id=380, org_id=4, system_id=5, question='最近10条爆发记录', answer=PROTOCOL,
                          answer_draft={'messages': [{'text': PROTOCOL}]})
    output = _report_out(row)
    assert output.answer == INCOMPLETE
    assert 'DSML' not in json.dumps(output.business_context['answer_stream'])
    assert row.answer == PROTOCOL and row.answer_draft['messages'][0]['text'] == PROTOCOL


@pytest.mark.parametrize('streaming', [False, True])
def test_closeout_protocol_is_failed_without_retry_or_extra_tool_execution(monkeypatch, streaming):
    from app.agent.diagnostics import runner
    from app.core.config import settings
    from pydantic_ai import models
    monkeypatch.setattr(models, 'ALLOW_MODEL_REQUESTS', False)
    monkeypatch.setattr(settings, 'diagnosis_budget_closeout', True)
    monkeypatch.setattr(settings, 'diagnosis_auto_runbook', False)
    monkeypatch.setattr(runner, 'get_langfuse', lambda: None)
    monkeypatch.setattr(runner, '_usage_limits', lambda: UsageLimits(request_limit=6, tool_calls_limit=10, total_tokens_limit=100000))
    received, queries = [], []
    def answer(info):
        received.append(bool(info.function_tools))
        if info.function_tools:
            return ToolCallPart('query_business_mysql', {'operation': 'query', 'sql': 'SELECT 1'}, f'call-{len(received)}')
        return TextPart(PROTOCOL)
    def respond(messages, info):
        return ModelResponse(parts=[answer(info)])
    async def stream(messages, info):
        part = answer(info)
        if isinstance(part, ToolCallPart):
            yield {0: DeltaToolCall(part.tool_name, part.args_as_json_str(), tool_call_id=part.tool_call_id)}
        else:
            yield PROTOCOL[:30]
            yield PROTOCOL[30:]
    monkeypatch.setattr(runner, 'pick_model', lambda *a, **k: FunctionModel(respond, stream_function=stream))
    monkeypatch.setattr(runner, 'decide_fallback', lambda **k: (_ for _ in ()).throw(AssertionError('invalid final answer must not start fallback')))
    def query(**args):
        queries.append(args)
        return '{"operation":"query","rows":[{"n":1}]}'
    with pytest.raises(RuntimeExecutionError, match='未生成有效答案') as error:
        PydanticRuntime().execute(RuntimeRequest(
            {'id': 'isolated', 'name': 'isolated', 'services': [], 'infra': {'collector_enabled': False}},
            '只读查询', options={'business_mysql_query': query}, on_event=(lambda e: None) if streaming else None))
    assert received == [True, True, True, False]
    assert len(queries) == 3
    partial = error.value.partial_result
    assert partial.resume_safe is False and len(partial.tool_calls) == 3
    assert 'DSML' not in partial.answer
    assert 'DSML' in partial.messages_json  # Native audit preserved; not displayed or executed.
    usage = json.loads(partial.usage_json)
    assert usage['requests'] == 4 and usage['tool_calls'] == 3
