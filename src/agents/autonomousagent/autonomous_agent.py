"""Autonomous Agent — one self-sustaining ReAct worker for complex tasks.

Entry point: ``run_autonomous_agent(task)`` — called from the workflow behind
the chat agent's ``delegate_to_planner``. The agent:

  1. gathers context (reads/greps/lists before deciding anything),
  2. for multi-step work, keeps a todo list (``write_todos``) and revises it,
  3. acts with a real terminal (``agent_bash``) plus structured file tools,
  4. verifies each step (runs it, checks the artifact) before moving on.

No supervisor, no cross-agent handoffs — everything lives in one context, so
results never get lost between steps.
"""

from __future__ import annotations

import uuid

from langchain.agents import create_agent
from langchain.agents.middleware import (
    ClearToolUsesEdit,
    ContextEditingMiddleware,
    SummarizationMiddleware,
    TodoListMiddleware,
    after_model,
    before_model,
)
from langchain_core.messages import AIMessageChunk, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from src.agents.autonomousagent.permissions import PermissionMiddleware
from src.agents.task_runner import NO_USER_ANSWER, AskUser, TaskContext, run_task

from src.config.context import environment_context
from src.config.event_bus import EVENT_BUS, PlannerStep
from src.config.logger import get_logger
from src.config.workflow_context import get_workflow_status
from src.llms import llm_factory
from src.observability import Metric, Stopwatch, latency_tracker
from src.prompts import load_prompt
from src.skills import skill_index
from src.states.main_state import ChatState

# Structured tools (better than bash: predictable, size-capped output).
from src.tools.file_tools import (
    read_file,
    write_file,
    edit_file,
    list_directory,
    search_files,
    search_content,
    get_file_info,
)

# One terminal replaces move/copy/delete/mkdir/git/install/process/env wrappers.
from src.tools.system_tools.agent_bash import agent_bash

# Skills: list, load, create, update, archive.
from src.tools.skill_tools.skill_tool import SKILL_TOOLS

# Web research: quick lookups here, bigger web jobs go to the web agent.
from src.tools.search_tools import regular_search, advanced_search, extract_text
from src.agents.webagent import web_task
from src.agents.webagent.web_agent import search_errors_as_results

# Asking the user mid-task (pauses the run until they answer).
from src.tools.user_tools import ask_user

logger = get_logger("agents.autonomous")

# ReAct loops need headroom: context → plan → many act/verify steps.
_RECURSION_LIMIT = 100

# Context management. Old tool outputs (file reads, command output) are the
# bulk of a long task's context: past _CLEAR_TOOLS_AT tokens, all but the
# latest _KEEP_TOOL_RESULTS are replaced by a placeholder for the model call
# (state keeps them). Past _SUMMARIZE_AT the older history is summarised.
_CLEAR_TOOLS_AT = 60_000
_KEEP_TOOL_RESULTS = 5
_SUMMARIZE_AT = 150_000
_KEEP_MESSAGES = 20


AUTONOMOUS_TOOLS = [
    # Context gathering (structured)
    read_file,
    list_directory,
    get_file_info,
    search_files,
    search_content,
    # Acting
    agent_bash,
    edit_file,
    write_file,
    # Shared context
    get_workflow_status,
    # Skills
    *SKILL_TOOLS,
    # Research
    regular_search,
    advanced_search,
    extract_text,
    web_task,
    # User
    ask_user,
]

@before_model
def _publish_tool_results(state, runtime) -> None:
    """Planner tab: the tool results the model is about to read."""
    results = []
    for msg in reversed(state["messages"]):
        if not isinstance(msg, ToolMessage):
            break
        results.append(msg)
    for msg in reversed(results):
        EVENT_BUS.publish(PlannerStep("result", f"{msg.name}: {msg.text}"))


@after_model
def _publish_model_step(state, runtime) -> None:
    """Planner tab: the model's thoughts, text and tool calls."""
    msg = state["messages"][-1]
    for block in msg.content if isinstance(msg.content, list) else []:
        if isinstance(block, dict) and block.get("type") == "thinking" and block.get("thinking"):
            EVENT_BUS.publish(PlannerStep("thought", block["thinking"]))
    if msg.text:
        EVENT_BUS.publish(PlannerStep("text", msg.text))
    for call in msg.tool_calls:
        args = ", ".join(f"{k}={v!r}" for k, v in call["args"].items())
        EVENT_BUS.publish(PlannerStep("tool", f"{call['name']}({args})"))


class AutonomousAgent:
    def __init__(self, config: dict):
        self.config = config
        self.checkpointer = InMemorySaver()
        self.llm = llm_factory.create(
            "GEMINI_3_5_FLASH_LITE",
            temperature=1,
            max_tokens=1024 * 16,
            thinking_level="high",
            include_thoughts=True,  # shown in the Planner tab
            timeout=None,   # long steps (e.g. writing a file) can take minutes
        )

        self.summary_llm = llm_factory.create(
            "GEMINI_3_5_FLASH_LITE", temperature=0, max_tokens=4096, timeout=None
        )
        self.agent = self._build_agent(self.llm)

    def _build_agent(self, llm):
        return create_agent(
            model=llm,
            tools=AUTONOMOUS_TOOLS,
            system_prompt=f"{load_prompt('autonomous_agent')}\n\n{environment_context()}",
            checkpointer=self.checkpointer,
            state_schema=ChatState,
            context_schema=TaskContext,
            middleware=[
                _publish_tool_results,
                _publish_model_step,
                TodoListMiddleware(),
                PermissionMiddleware(),
                search_errors_as_results(),
                ContextEditingMiddleware(edits=[ClearToolUsesEdit(
                    trigger=_CLEAR_TOOLS_AT,
                    keep=_KEEP_TOOL_RESULTS,
                    exclude_tools=("write_todos", "ask_user"),
                )]),
                SummarizationMiddleware(
                    model=self.summary_llm,
                    trigger=("tokens", _SUMMARIZE_AT),
                    keep=("messages", _KEEP_MESSAGES),
                ),
            ],
        )

    def change_llm(self, new_llm):
        self.agent = self._build_agent(new_llm)

    def format_input(self, user_msg: str) -> dict:
        return {"messages": [HumanMessage(content=user_msg)]}

    def format_task(self, task: str) -> dict:
        # Skills are listed per task — new ones can be created at runtime.
        return self.format_input(f"## Available skills\n{skill_index()}\n\n{task}")

    async def arun(self, task: str, task_id: str, ask: AskUser) -> str:
        """Run one task to completion on its own thread and return the final answer.

        Whenever the run pauses on a question (``ask_user`` or a permission
        check), ``ask`` gets it to the user and the run resumes with the answer.
        """
        config = {
            "configurable": {"thread_id": task_id},
            "recursion_limit": _RECURSION_LIMIT,
        }
        # The brief only; the attached conversation and memory are long.
        EVENT_BUS.publish(PlannerStep("task", task.split("\n## ")[0]))
        try:
            final = await run_task(self.agent, self.format_task(task), config, ask)
        except BaseException as exc:  # incl. cancellation
            EVENT_BUS.publish(PlannerStep("error", f"{type(exc).__name__}: {exc}"))
            raise
        EVENT_BUS.publish(PlannerStep("done", f"Task {task_id} finished"))
        return final

    async def async_stream(self, user_msg: str):
        result = self.agent.astream(
            input=self.format_input(user_msg),
            config=self.config,
            stream_mode="messages",
            version="v2",
        )
        stopwatch = Stopwatch()
        first_token_seen = False
        try:
            async for chunk in result:
                if chunk.get("type", None) == "messages":
                    token, metadata = chunk.get("data", None)
                    # .text, not .content: Gemini 3 streams content as a list of blocks.
                    if isinstance(token, AIMessageChunk) and (text := token.text):
                        if not first_token_seen:
                            first_token_seen = True
                            latency_tracker.record(
                                Metric.LLM_FIRST_TOKEN, stopwatch.elapsed_ms()
                            )
                        yield text

        except Exception:
            logger.exception("chat stream failed")
            yield "LLM is facing some issues."
        finally:
            latency_tracker.record(Metric.LLM_STREAM, stopwatch.elapsed_ms())

    def stream(self, user_msg: str):
        result = self.agent.stream(
            input=self.format_input(user_msg),
            config=self.config,
            stream_mode="messages",
            version="v2",
        )
        stopwatch = Stopwatch()
        first_token_seen = False
        try:
            for chunk in result:
                if chunk.get("type", None) == "messages":
                    token, metadata = chunk.get("data", None)
                    # .text, not .content: Gemini 3 streams content as a list of blocks.
                    if isinstance(token, AIMessageChunk) and (text := token.text):
                        if not first_token_seen:
                            first_token_seen = True
                            latency_tracker.record(
                                Metric.LLM_FIRST_TOKEN, stopwatch.elapsed_ms()
                            )
                        yield text

        except Exception:
            logger.exception("chat stream failed")
            yield "LLM is facing some issues."
        finally:
            latency_tracker.record(Metric.LLM_STREAM, stopwatch.elapsed_ms())


def run_autonomous_agent(task: str) -> str:
    """Sync entry point for Pipeline_V2's workflow (via run_main_graph)."""
    agent = AutonomousAgent(config={"configurable": {"thread_id": str(uuid.uuid4())}})
    config = {**agent.config, "recursion_limit": _RECURSION_LIMIT}
    result = agent.agent.invoke(agent.format_task(task), config=config)
    # No user channel on this path: every question gets a "not available".
    while interrupts := result.get("__interrupt__"):
        answers = {i.id: NO_USER_ANSWER for i in interrupts}
        result = agent.agent.invoke(Command(resume=answers), config=config)
    return result["messages"][-1].text
