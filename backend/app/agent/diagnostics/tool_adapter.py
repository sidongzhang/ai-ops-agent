"""Pydantic registration only; domain gateway is the shared execution boundary."""
import asyncio
import functools
import inspect

from pydantic_ai import Agent, RunContext

from ..harness.catalog import tool_catalog
from ..harness.gateway import ToolGateway, ToolCancelled


def child_run_options(ctx):
    """Use the framework's parent usage/limits rather than a fresh child budget."""
    from .request_control import ModelRequestGuard
    budget=getattr(ctx.deps,'request_budget',None)
    return {'usage': getattr(ctx, 'usage', None), 'usage_limits': getattr(ctx, 'usage_limits', None),
            'cancellation_token': ctx.deps.cancel_token,
            'capabilities':[ModelRequestGuard(budget)] if budget is not None else []}


def bind_tool(spec):
    @functools.wraps(spec.implementation)
    async def wrapper(ctx, *args, **kwargs):
        bound = inspect.signature(spec.implementation).bind(ctx, *args, **kwargs)
        bound.apply_defaults()
        arguments = {key: value for key, value in bound.arguments.items() if key != 'ctx'}
        try:
            result = await ToolGateway().invoke(spec.name, arguments, ctx, spec=spec)
        except ToolCancelled:
            # Native framework cancellation retains its partial-history semantics.
            ctx.deps.cancel_token.cancel()
            await asyncio.sleep(0)
            raise asyncio.CancelledError()
        return result.text
    return wrapper


async def prepare_allowed_tool(ctx, definition):
    from ..harness.availability import unavailable_reason
    if unavailable_reason(ctx.deps, definition.name):
        return None
    if definition.name == 'query_business_mysql' and not getattr(ctx.deps, 'business_mysql_query', None):
        return None
    if definition.name == 'query_prometheus' and ctx.deps.resource_query and ctx.deps.descriptor.get('local') is not True:
        return None
    if definition.name == 'query_resource_overview' and not ctx.deps.resource_query:
        return None
    if ctx.deps.descriptor.get('local') is not True and definition.name in {'query_business_data', 'query_business_dataset'}:
        return None
    allowed = getattr(ctx.deps, 'allowed_tools', None)
    return definition if allowed is None or definition.name in allowed else None


def register_tools(agent: Agent, *, evidence_only: bool = False) -> Agent:
    from .tools import AgentDeps, build_system_prompt

    @agent.system_prompt
    def system_prompt(ctx: RunContext[AgentDeps]) -> str:
        return build_system_prompt(ctx.deps)

    for spec in tool_catalog():
        if evidence_only and not spec.evidence_only:
            continue
        agent.tool(bind_tool(spec), prepare=prepare_allowed_tool)
    return agent
