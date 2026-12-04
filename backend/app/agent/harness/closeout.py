"""Shared early-close signal, within existing hard limits and cumulative usage.

This is a best-effort opportunity to finish, not a guarantee that a provider's
last in-flight request cannot cross a token cap. Admission limits remain binding.
"""
import threading
from dataclasses import replace

from pydantic_ai.messages import InstructionPart

NOTICE = '本轮接近用量上限，已停止新增查询；结论仅基于已取得的资料，未检查项仍需确认。'
INSTRUCTION = (
    '本轮已接近请求、工具或累计Token上限，进入收尾。不要再调用工具、委派或尝试执行操作。'
    '仅依据本轮已取得的证据直接回答，先给简短结论，再给必要下一步；明确未确认和未完成项。'
    '没有足够证据时直说无法确认，不猜测根因，不把未检查写成正常，不复述整个工具过程。'
    '子代理只返回现有证据及缺口，主代理形成最终回答。只输出普通中文，不手写工具调用XML、DSML或工具调用JSON。不得宣称已经修复。'
)


class CloseoutPolicy:
    def __init__(self, token_limit):
        self.token_limit = token_limit
        self._lock = threading.Lock()
        self.reasons = []

    def update(self, request_budget, usage):
        reasons = []
        # Keep a little space for a child summary followed by its parent answer.
        if request_budget.limit is not None and request_budget.used >= max(1, request_budget.limit - 2):
            reasons.append('model_requests_near_limit')
        tools = request_budget.tool_budget
        if tools is not None and tools.limit is not None and tools.used >= max(1, tools.limit - max(2, tools.limit // 5)):
            reasons.append('tool_requests_near_limit')
        total = getattr(usage, 'total_tokens', 0) or 0
        if self.token_limit is not None and total >= self.token_limit * .8:
            reasons.append('tokens_near_limit')
        with self._lock:
            self.reasons = list(dict.fromkeys([*self.reasons, *reasons]))
            return bool(self.reasons)

    def snapshot(self):
        with self._lock:
            return {'active': bool(self.reasons), 'reasons': list(self.reasons),
                    'hard_limits_unchanged': True, 'guaranteed_completion': False}

    def prepare(self, request_context):
        parameters = request_context.model_request_parameters
        return replace(request_context,
            model_request_parameters=replace(parameters, function_tools=[], native_tools=[],
                tool_visibility={}, revealed_tool_names=set(),
                instruction_parts=[*(parameters.instruction_parts or []), InstructionPart(INSTRUCTION, dynamic=True)]),
            model_settings={**(request_context.model_settings or {}),
                            'max_tokens': min((request_context.model_settings or {}).get('max_tokens') or 2048, 2048)})
