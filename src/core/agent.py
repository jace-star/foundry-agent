"""Agent 运行时：结构化决策循环，只有对用户说的话才流式输出。

每一步模型返回 Decision（tool 或 speak）。
tool 执行 load_skill 或 MCP，结果写回对话后再决定。
speak 用无工具的流式调用产出正文；done=true 时结束。
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from typing import Any, Literal, Protocol

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool
from loguru import logger
from pydantic import BaseModel, Field

from src.ext.llm import get_llm
from src.models.skill import SkillConfig
from src.utils.prompt import build_context_prompt
from src.utils.tool_schema import describe_tool

_LLM_MAX_RETRIES = 3
_LLM_RETRY_BASE_DELAY = 1.0
_MAX_STEPS = 8
_LOAD_SKILL = "load_skill"

_DECIDE_INSTRUCTION = "只决定下一步，不要写给用户的正文。技能与当前问题相符才调用 load_skill。"


class Decision(BaseModel):
    """模型每一步的控制信号，不含给用户看的正文。"""

    kind: Literal["tool", "speak"] = Field(description="tool=调用工具，speak=对用户说话")
    name: str = Field(default="", description="工具名，仅 kind=tool")
    args: dict[str, Any] = Field(default_factory=dict, description="工具参数，仅 kind=tool")
    done: bool = Field(default=False, description="最终答复为 true，中途说明为 false")


class AgentModel(Protocol):
    async def decide(self, messages: list[BaseMessage]) -> Decision: ...

    def stream_speak(
        self, messages: list[BaseMessage], *, done: bool,
    ) -> AsyncIterator[str]: ...


def _is_retryable(exc: Exception) -> bool:
    """4xx（除 429）不重试。"""
    status = getattr(exc, "status_code", None) or getattr(exc, "http_status", None)
    if isinstance(status, int) and 400 <= status < 500 and status != 429:
        return False
    return True


async def _retry(call: Callable[[], Awaitable[Any]]) -> Any:
    last_exc: Exception | None = None
    for attempt in range(1, _LLM_MAX_RETRIES + 1):
        try:
            return await call()
        except Exception as exc:
            if not _is_retryable(exc):
                raise
            last_exc = exc
            if attempt >= _LLM_MAX_RETRIES:
                logger.error("LLM 调用失败，已达最大重试次数 {}: {}", _LLM_MAX_RETRIES, exc)
                break
            delay = _LLM_RETRY_BASE_DELAY * (2 ** (attempt - 1))
            logger.warning(
                "LLM 调用失败 (第 {}/{} 次)，{} 秒后重试: {}",
                attempt, _LLM_MAX_RETRIES, delay, exc,
            )
            await asyncio.sleep(delay)
    raise last_exc  # type: ignore[misc]


def _extract_text(content: str | list[dict] | None) -> str:
    """从消息 content 中取出纯文本。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
        return "".join(parts)
    return str(content)


def _skill_catalog(skills: Sequence[SkillConfig]) -> str:
    if not skills:
        return ""
    lines = [f"- {skill.name}: {skill.description or '无描述'}" for skill in skills]
    return "技能目录:\n" + "\n".join(lines)


def _allowed_mcp_tools(
    all_tools: Sequence[BaseTool],
    skills: Sequence[SkillConfig],
    loaded_names: Sequence[str],
) -> list[BaseTool]:
    """按已加载技能的 allowed_tools 收窄 MCP。未加载任何技能时不放开。"""
    if not loaded_names:
        return []

    skills_map = {skill.name: skill for skill in skills}
    allowed: set[str] | None = None
    for name in loaded_names:
        skill = skills_map.get(name)
        if skill is None:
            continue
        spec = (skill.allowed_tools or "*").strip()
        if spec == "*":
            return list(all_tools)
        names = {item.strip() for item in spec.split(",") if item.strip()}
        allowed = names if allowed is None else allowed | names

    if not allowed:
        return []
    return [tool for tool in all_tools if tool.name in allowed]


def _tool_section(
    *,
    skills: Sequence[SkillConfig],
    mcp_tools: Sequence[BaseTool],
    offer_load_skill: bool,
) -> str:
    lines: list[str] = []
    if offer_load_skill:
        names = ", ".join(skill.name for skill in skills)
        lines.append(
            f"- {_LOAD_SKILL}: 加载技能全文，参数 name 为技能名。可选: {names}"
        )
    for tool in mcp_tools:
        lines.append(describe_tool(tool))
    if not lines:
        return "当前没有可调用工具。请使用 kind=speak 且 done=true。"
    return "当前可调用工具:\n" + "\n".join(lines)


def _compose_system(
    agent_prompt: str,
    skills: Sequence[SkillConfig],
    mcp_tools: Sequence[BaseTool],
    *,
    offer_load_skill: bool,
) -> str:
    parts = [
        agent_prompt,
        _skill_catalog(skills),
        build_context_prompt(),
        _tool_section(skills=skills, mcp_tools=mcp_tools, offer_load_skill=offer_load_skill),
    ]
    return "\n\n".join(part for part in parts if part)


def _decision_args(decision: Decision) -> dict[str, Any]:
    args = decision.args or {}
    if isinstance(args, dict):
        return args
    return {}


class LiveModel:
    """控制步骤走结构化输出，正文走无工具流式调用。"""

    async def decide(self, messages: list[BaseMessage]) -> Decision:
        return await _retry(lambda: self._decide_once(messages))

    async def _decide_once(self, messages: list[BaseMessage]) -> Decision:
        llm = get_llm().with_structured_output(Decision, method="function_calling")
        first = messages[0]
        base = first.content if isinstance(first, SystemMessage) else ""
        prompt: list[BaseMessage] = [
            SystemMessage(content=f"{base}\n\n{_DECIDE_INSTRUCTION}"),
            *messages[1:],
        ]
        result = await llm.ainvoke(prompt)
        if isinstance(result, Decision):
            return result
        return Decision.model_validate(result)

    async def stream_speak(
        self, messages: list[BaseMessage], *, done: bool,
    ) -> AsyncIterator[str]:
        note = "只输出给用户的最终正文，不要输出 JSON。" if done else (
            "只输出给用户的一句短说明，后面还会继续处理。不要输出 JSON。"
        )
        prompt: list[BaseMessage] = [*messages, SystemMessage(content=note)]
        started = False
        last_exc: Exception | None = None
        for attempt in range(1, _LLM_MAX_RETRIES + 1):
            try:
                async for chunk in get_llm().astream(prompt):
                    text = _extract_text(chunk.content)
                    if not text:
                        continue
                    started = True
                    yield text
                return
            except Exception as exc:
                if started or not _is_retryable(exc):
                    raise
                last_exc = exc
                if attempt >= _LLM_MAX_RETRIES:
                    break
                delay = _LLM_RETRY_BASE_DELAY * (2 ** (attempt - 1))
                logger.warning(
                    "流式回复失败 (第 {}/{} 次)，{} 秒后重试: {}",
                    attempt, _LLM_MAX_RETRIES, delay, exc,
                )
                await asyncio.sleep(delay)
        raise last_exc  # type: ignore[misc]


def _refresh_system(
    messages: list[BaseMessage],
    agent_prompt: str,
    skills: Sequence[SkillConfig],
    mcp_tools: Sequence[BaseTool],
    *,
    offer_load_skill: bool,
) -> None:
    messages[0] = SystemMessage(content=_compose_system(
        agent_prompt, skills, mcp_tools, offer_load_skill=offer_load_skill,
    ))


async def _run_named_tool(
    name: str,
    args: dict[str, Any],
    *,
    skills: Sequence[SkillConfig],
    mcp_tools: Sequence[BaseTool],
    loaded: list[str],
) -> str:
    if name == _LOAD_SKILL:
        skill_name = str(args.get("name") or args.get("skill") or "").strip()
        skill = next((item for item in skills if item.name == skill_name), None)
        if skill is None:
            return f"未知技能 {skill_name}"
        if skill_name not in loaded:
            loaded.append(skill_name)
        return skill.system_prompt or f"已加载技能 {skill_name}"

    tool = next((item for item in mcp_tools if item.name == name), None)
    if tool is None:
        available = sorted(item.name for item in mcp_tools)
        logger.warning("工具 '{}' 不在可用工具列表中（可用: {}）", name, available)
        return f"工具 {name} 不存在"
    try:
        output = await tool.ainvoke(args)
    except Exception as exc:
        logger.opt(exception=True).warning("工具 '{}' 执行失败, args={}: {}", name, args, exc)
        return f"工具执行失败: {exc}"
    return str(output)


async def _emit(event: dict, event_callback) -> dict:
    if event_callback:
        try:
            await event_callback(event)
        except Exception:
            logger.opt(exception=True).warning("event_callback 执行失败")
    return event


async def stream_agent(
    system_prompt: str,
    skills: list[SkillConfig],
    tools: list[BaseTool],
    user_message: str,
    agent_key: str = "",
    history_messages: list[BaseMessage] | None = None,
    event_callback=None,
    conversation_id: str | None = None,
    model: AgentModel | None = None,
):
    """流式运行 agent，yield SSE 事件。事件名与原接口一致。"""
    del agent_key
    runner = model or LiveModel()

    start: dict = {"event": "message_start"}
    if conversation_id:
        start["conversation_id"] = conversation_id
    yield await _emit(start, event_callback)

    messages: list[BaseMessage] = [SystemMessage(content="")]
    if history_messages:
        messages.extend(history_messages)
    messages.append(HumanMessage(content=user_message))

    loaded: list[str] = []
    mcp_tools = [] if skills else list(tools)
    finished = False

    for _step in range(_MAX_STEPS):
        _refresh_system(
            messages, system_prompt, skills, mcp_tools, offer_load_skill=bool(skills),
        )
        decision = await runner.decide(messages)
        if decision.kind != "tool":
            text = ""
            async for piece in runner.stream_speak(messages, done=decision.done):
                text += piece
                yield await _emit({"event": "message", "content": piece}, event_callback)
            messages.append(AIMessage(content=text))
            if decision.done:
                finished = True
                break
            continue

        name = decision.name.strip()
        args = _decision_args(decision)
        yield await _emit({"event": "tool_start", "name": name, "input": args}, event_callback)
        output = await _run_named_tool(
            name, args, skills=skills, mcp_tools=mcp_tools, loaded=loaded,
        )
        yield await _emit({"event": "tool_end", "name": name, "output": output}, event_callback)
        call_id = uuid.uuid4().hex
        messages.append(AIMessage(content="", tool_calls=[{
            "id": call_id, "name": name, "args": args,
        }]))
        messages.append(ToolMessage(content=output, tool_call_id=call_id, name=name))
        if skills:
            mcp_tools = _allowed_mcp_tools(tools, skills, loaded)

    if not finished:
        _refresh_system(
            messages, system_prompt, skills, mcp_tools, offer_load_skill=bool(skills),
        )
        async for piece in runner.stream_speak(messages, done=True):
            yield await _emit({"event": "message", "content": piece}, event_callback)

    yield await _emit({"event": "message_end"}, event_callback)


async def run_agent(
    system_prompt: str,
    skills: list[SkillConfig],
    tools: list[BaseTool],
    user_message: str,
    agent_key: str = "",
    history_messages: list[BaseMessage] | None = None,
    conversation_id: str | None = None,
    model: AgentModel | None = None,
) -> str:
    """运行 agent，返回最终回复文本。"""
    parts: list[str] = []
    async for event in stream_agent(
        system_prompt, skills, tools, user_message,
        agent_key=agent_key,
        history_messages=history_messages,
        conversation_id=conversation_id,
        model=model,
    ):
        if event.get("event") == "message" and event.get("content"):
            parts.append(event["content"])
    return "".join(parts)
