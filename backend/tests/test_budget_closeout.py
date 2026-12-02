"""Official Pydantic hooks: early closeout, shared budgets, stream and history."""
import json
from types import SimpleNamespace

import pytest
from pydantic_ai import UsageLimits
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel, DeltaToolCall
from pydantic_ai.usage import RunUsage

from app.agent.harness.budget import RequestBudget, ToolBudget
from app.agent.harness.closeout import CloseoutPolicy, NOTICE
from app.agent.runtime.contracts import RuntimeRequest, RuntimeCheckpoint
from app.agent.runtime.pydantic_runtime import PydanticRuntime


def test_closeout_is_shared_and_does_not_reset_cumulative_budget():
    tools = ToolBudget(40, 32)
    budget = RequestBudget(16, 10, tool_budget=tools, closeout=CloseoutPolicy(200000))
    assert budget.closeout.update(budget, RunUsage(input_tokens=100))
    assert budget.used == 10 and tools.used == 32
    assert budget.closeout.snapshot()['reasons'] == ['tool_requests_near_limit']
    tools.used = 0
    assert budget.closeout.update(budget, RunUsage())  # Once closing, cannot reopen tools.
    assert budget.closeout.snapshot()['guaranteed_completion'] is False


@pytest.mark.parametrize('streaming', [False, True])
def test_runtime_finishes_loop_within_existing_limits(monkeypatch, streaming):
    from app.agent.diagnostics import runner
    from app.core.config import settings
    from pydantic_ai import models
    monkeypatch.setattr(models, 'ALLOW_MODEL_REQUESTS', False)
    monkeypatch.setattr(settings, 'diagnosis_budget_closeout', True)
    monkeypatch.setattr(settings, 'diagnosis_auto_runbook', False)
    monkeypatch.setattr(runner, 'get_langfuse', lambda: None)
    monkeypatch.setattr(runner, '_usage_limits', lambda: UsageLimits(request_limit=6, tool_calls_limit=10, total_tokens_limit=100000))
    received = []
    def record(info):
        received.append({'tools': [t.name for t in info.function_tools], 'instructions': info.instructions or '', 'settings': info.model_settings})
        return len(received)
    def respond(messages, info):
        n = record(info)
        if info.function_tools:
            return ModelResponse(parts=[ToolCallPart('list_services', {}, f'call-{n}')])
        return ModelResponse(parts=[TextPart('已有服务探活结果；业务链路尚未核实。')])
    async def stream(messages, info):
        n = record(info)
        if info.function_tools:
            yield {0: DeltaToolCall('list_services', '{}', tool_call_id=f'call-{n}')}
        else:
            yield '已有服务探活结果；'
            yield '业务链路尚未核实。'
    model = FunctionModel(respond, stream_function=stream)
    monkeypatch.setattr(runner, 'pick_model', lambda *a, **kw: model)
    events = []
    native = PydanticRuntime()
    req = RuntimeRequest({'id': 'isolated', 'name': 'Isolated', 'services': [{'name': 'API'}]}, '只读诊断', org_id=1, system_id=3,
        options={'remote_command': lambda action, args: {'ok': True, 'result': [{'name': 'API', 'detail': 'HTTP 200', 'ok': True}]}},
        on_event=events.append if streaming else None)
    result = native.execute(req)
    usage = json.loads(result.usage_json)
    assert len(received) == 4 and usage['requests'] == 4
    assert usage['tool_calls'] == 3
    assert received[-1]['tools'] == [] and '进入收尾' in received[-1]['instructions']
    assert received[-1]['settings']['max_tokens'] <= 2048
    assert result.answer.endswith(NOTICE)
    assert usage['budget_closeout']['active'] is True
    assert result.messages_json and result.cancelled is False
    if streaming:
        assert any(e.kind == 'answer_delta' for e in events)
        assert events[-1].kind == 'runtime_settled' and events[-1].payload['status'] == 'success'
        assert [e.sequence for e in events] == list(range(1, len(events)+1))
    # Runtime checkpoint continuation keeps the consumed request/tool baseline;
    # this does not bypass product rules on which report states may resume.
    resumed = native.execute(RuntimeRequest(req.descriptor, '继续', org_id=1, system_id=3,
        checkpoint=RuntimeCheckpoint(result.messages_json, result.usage_json, engine_version=result.engine_version)))
    resumed_usage = json.loads(resumed.usage_json)
    assert resumed_usage['requests'] == 5 and resumed_usage['tool_calls'] == 3
    assert resumed_usage['budget_closeout']['active'] is True
    assert received[-1]['tools'] == []


def test_child_cannot_widen_authority_and_inherits_business_bindings():
    from app.agent.diagnostics.tools import AgentDeps
    from app.agent.harness.delegation import child_context
    from app.agent.harness.catalog import EVIDENCE_TOOLS
    callback = lambda *a: 'bound read'
    budget = RequestBudget(16, tool_budget=ToolBudget(40), closeout=CloseoutPolicy(200000))
    parent = AgentDeps(descriptor={'id': '3'}, business_dataset_query=callback,
                       allowed_tools=frozenset({'query_business_dataset'}), request_budget=budget, tool_budget=budget.tool_budget)
    child = child_context(parent, '查业务', EVIDENCE_TOOLS)
    assert child.allowed_tools == frozenset({'query_business_dataset'})
    assert child.business_dataset_query is callback
    assert child.request_budget is budget and child.request_budget.closeout is budget.closeout
    assert child.tool_budget is budget.tool_budget
    assert 'investigate' not in EVIDENCE_TOOLS and 'run_python_analysis' not in EVIDENCE_TOOLS


def test_no_new_request_after_hard_limit_even_with_closeout():
    from app.agent.runtime.contracts import RuntimeBudgetExceeded
    budget = RequestBudget(2, 2, closeout=CloseoutPolicy(1000))
    with pytest.raises(RuntimeBudgetExceeded):
        budget.admit()
    assert budget.used == 2


def test_native_stop_during_closeout_does_not_fallback(monkeypatch):
    import asyncio
    from pydantic_ai import models
    from app.agent.diagnostics import runner
    from app.core.config import settings
    monkeypatch.setattr(models, 'ALLOW_MODEL_REQUESTS', False)
    monkeypatch.setattr(settings, 'diagnosis_auto_runbook', False)
    monkeypatch.setattr(runner, 'get_langfuse', lambda: None)
    monkeypatch.setattr(runner, '_usage_limits', lambda: UsageLimits(request_limit=2, tool_calls_limit=4, total_tokens_limit=10000))
    monkeypatch.setattr(runner, 'decide_fallback', lambda **kw: (_ for _ in ()).throw(AssertionError('stop must not fallback')))
    runtime = PydanticRuntime()
    token = runtime.create_cancellation()
    seen = []
    async def stream(messages, info):
        seen.append(info)
        assert not info.function_tools
        yield '正在整理已有证据。'
        token.cancel()
        await asyncio.sleep(.1)
    monkeypatch.setattr(runner, 'pick_model', lambda *a, **kw: FunctionModel(stream_function=stream))
    result = runtime.execute(RuntimeRequest({'id':'isolated','name':'isolated','services':[]}, '诊断',
        options={'cancel_token':token}, on_event=lambda e:None))
    assert result.cancelled is True and len(seen) == 1
    assert not result.answer.endswith(NOTICE)


def test_closeout_denies_provider_hallucinated_tool_without_execution():
    import asyncio
    from pydantic import create_model
    from app.agent.diagnostics.tools import AgentDeps
    from app.agent.harness.gateway import ToolGateway, RunScope
    from app.agent.harness.catalog import ToolSpec
    budget = RequestBudget(16, 14, tool_budget=ToolBudget(40), closeout=CloseoutPolicy(200000))
    budget.closeout.update(budget, RunUsage())
    def forbidden(ctx):
        raise AssertionError('tool must not execute after closeout')
    spec = ToolSpec('test_read', forbidden, create_model('NoArguments'), 'read', 1, 'static', 'stop_waiting_only')
    deps = AgentDeps(descriptor={}, request_budget=budget, tool_budget=budget.tool_budget, scope=RunScope(1, 3))
    result = asyncio.run(ToolGateway().invoke('test_read', {}, SimpleNamespace(deps=deps, tool_call_id='blocked'), spec=spec))
    assert result.status == 'denied' and result.error_code == 'budget_closeout'
    assert budget.tool_budget.used == 1


def test_native_delegation_can_query_bound_uploaded_reports(monkeypatch):
    from pydantic_ai import models
    from pydantic_ai.messages import ToolReturnPart
    from app.agent.diagnostics import runner
    from app.core.config import settings
    monkeypatch.setattr(models, 'ALLOW_MODEL_REQUESTS', False)
    monkeypatch.setattr(runner, 'get_langfuse', lambda: None)
    monkeypatch.setattr(settings, 'diagnosis_auto_runbook', False)
    monkeypatch.setattr(runner, '_usage_limits', lambda: UsageLimits(request_limit=8, tool_calls_limit=10, total_tokens_limit=100000))
    queries = []
    child_tools = []
    def model_fn(messages, info):
        is_child = '你是取证子代理' in (info.instructions or '')
        returned = {p.tool_name for m in messages for p in m.parts if isinstance(p, ToolReturnPart)}
        if is_child:
            child_tools.extend(t.name for t in info.function_tools)
            if 'query_uploaded_reports' not in returned:
                return ModelResponse(parts=[ToolCallPart('query_uploaded_reports', {'report_id': 'report-1'}, 'business')])
            return ModelResponse(parts=[TextPart('指定数据集无匹配记录，业务原因尚未确认。')])
        if 'investigate' not in returned:
            return ModelResponse(parts=[ToolCallPart('investigate', {'task': '查询本轮上传日报report-1'}, 'delegate')])
        return ModelResponse(parts=[TextPart('指定范围未查到记录，不能据此判断业务停摆。')])
    async def stream_fn(messages, info):
        response = model_fn(messages, info)
        for i, part in enumerate(response.parts):
            if isinstance(part, ToolCallPart):
                yield {i: DeltaToolCall(part.tool_name, part.args_as_json_str(), tool_call_id=part.tool_call_id)}
            elif isinstance(part, TextPart):
                yield part.content
    monkeypatch.setattr(runner, 'pick_model', lambda *a, **kw: FunctionModel(model_fn, stream_function=stream_fn))
    def query(*args, **kwargs):
        queries.append((args, kwargs))
        return '报告report-1未包含任务明细；不能据此判断没有任务。'
    result = PydanticRuntime().execute(RuntimeRequest(
        {'id': 'isolated', 'name': 'isolated', 'services': []}, '只读查询上传日报', org_id=1, system_id=3,
        options={'uploaded_report_query': query}))
    assert len(queries) == 1
    assert 'query_uploaded_reports' in child_tools and 'investigate' not in child_tools
    assert 'run_python_analysis' not in child_tools
    assert 'query_business_dataset' not in child_tools and 'query_business_data' not in child_tools
    assert any(c['tool'] == 'query_uploaded_reports' and c['call_id'].startswith('child_') for c in result.tool_calls)
    assert json.loads(result.usage_json)['tool_calls'] == 2
