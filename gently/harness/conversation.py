"""
ConversationManager - LLM conversation, tool execution, and token tracking.

Extracted from agent.py to separate conversation mechanics from
experiment orchestration and session persistence.
"""

import asyncio
import json
import logging
import time
from typing import Any

from ..settings import settings
from .subagents import current_tool_use_id
from .subagents import result_text as as_text

logger = logging.getLogger(__name__)


# The API retries a turn the model declined on another model, in the same
# call. anthropic 0.105 has no parameter for it, so it goes in the body.
_FALLBACK = {
    "extra_headers": {"anthropic-beta": "server-side-fallback-2026-07-01"},
    "extra_body": {"fallbacks": "default"},
}

DECLINED = "(The request was declined by the model's safety system. Try rephrasing.)"


def needs_data_retention(err) -> bool:
    """The one 400 that is about the organisation and not the request: the
    model wants 30-day data retention and the organisation keeps none. Every
    other 400 says the request is wrong, and must be seen."""
    from anthropic import BadRequestError

    return isinstance(err, BadRequestError) and "data retention" in str(err).lower()


def after_a_model_switch(content) -> list:
    """What of a reply is kept when the API changed models partway (a
    ``fallback`` block marks where): before the last switch, the first model's
    thinking and tool calls are neither sent back nor run. The block stays
    where it was; the API reads the thinking around it by its position."""
    kinds = [getattr(b, "type", None) for b in content]
    if "fallback" not in kinds:
        return list(content)
    last = len(kinds) - 1 - kinds[::-1].index("fallback")
    dropped = ("thinking", "redacted_thinking", "tool_use")
    return [b for i, b in enumerate(content) if i >= last or kinds[i] not in dropped]


class ConversationManager:
    """
    Manages Claude API conversations, tool execution, and token tracking.

    This class owns the conversation history and all LLM interaction logic:
    - The streaming API call, with retry
    - Tool execution via the tool registry
    - Token usage tracking
    - Quick response shortcuts (no API call needed)
    """

    def __init__(self, client, model, tool_registry):
        self.claude = client
        self.model = model
        self._tool_registry = tool_registry

        # Conversation state
        self.conversation_history: list[dict] = []

        # Token counters
        self.total_input_tokens: int = 0
        self.total_output_tokens: int = 0
        self.api_call_count: int = 0
        self.cache_creation_tokens: int = 0
        self.cache_read_tokens: int = 0

        # Set by agent after construction
        self.interaction_logger = None
        self.choice_handler = None
        self.context_store = None  # for tool_label
        self._tool_context: dict | None = None  # default execution context

        # Decision capture for orchestrator A/B testing. Set by the agent
        # alongside the EventCapture once the session folder is known. None
        # = no capture. Nothing calls _write_production_decision today: its
        # one caller was the non-streaming call, which nothing called
        # (docs/EVAL.md, step 4, is to call it from the streamed turn).
        self.decision_log = None

        # Asked before a tool the model called is run: the reason it may not
        # run now, or None. Set by the agent (a mode's tools).
        self.tool_gate = None

    # ===== Quick Response =====

    def try_quick_response(
        self, message: str, experiment, mode: str, enter_plan_fn, exit_plan_fn
    ) -> str | None:
        """
        Answer simple queries from state without LLM call.

        Parameters
        ----------
        message : str
            User message
        experiment : ExperimentState
            Current experiment state
        mode : str
            Current mode ("run" or "plan")
        enter_plan_fn : callable
            Callback to enter plan mode
        exit_plan_fn : callable
            Callback to exit plan mode

        Returns
        -------
        str or None
            Quick response if possible, None if Claude is needed
        """
        message_lower = message.lower()

        # Status query
        if "status" in message_lower and len(message.split()) < 5:
            return experiment.get_summary()

        # Plan mode switching via natural language
        plan_enter_phrases = (
            "plan mode",
            "enter plan",
            "switch to plan",
            "let's plan",
            "design an experiment",
        )
        plan_exit_phrases = ("exit plan", "leave plan", "back to run", "run mode")

        if mode != "plan" and any(p in message_lower for p in plan_enter_phrases):
            enter_plan_fn()
            if len(message.split()) <= 6:
                return "Switched to plan mode. I'm now your experimental design collaborator."
            return None

        if mode == "plan" and any(p in message_lower for p in plan_exit_phrases):
            exit_plan_fn()
            if len(message.split()) <= 6:
                return "Back to run mode."
            return None

        # Simple commands
        if message_lower in ["stop", "pause", "halt"]:
            # Note: run_engine is on agent, but this path is rarely used
            # and the experiment status update is the important part
            experiment.acquisition_status = "paused"
            return "Acquisition paused. What would you like to do next?"

        return None

    def _write_production_decision(
        self,
        *,
        user_message: str,
        tool_calls: list[dict[str, Any]],
        response_text: str,
        duration_ms: float,
        prompt_hash_value: str | None,
        error: str | None,
    ) -> None:
        """Persist one production Decision row (best-effort).

        Failures here are swallowed — decision capture must never break
        the live agent. The DecisionLog itself is also tolerant of
        serialisation errors.
        """
        if self.decision_log is None:
            return
        try:
            from datetime import datetime

            from gently.eval import Decision, DecisionTrigger

            self.decision_log.append(
                Decision(
                    timestamp=datetime.now(),
                    agent="production",
                    trigger=DecisionTrigger.USER_MESSAGE,
                    trigger_detail=(user_message or "")[:200],
                    tool_calls=tool_calls,
                    response_text=response_text,
                    prompt_hash=prompt_hash_value,
                    duration_ms=duration_ms,
                    error=error,
                )
            )
        except Exception:
            logger.exception("Failed to write production Decision")

    # ===== A Turn Begins =====

    def begin_turn(self, user_message: str, notes: dict[str, str]) -> None:
        """Append the user's message, then whatever of the app's state changed.

        The system prompt and the tool list are sent unchanged for a whole
        conversation: the prompt cache is keyed on them, and the current models
        reject a thinking block sent back after anything before it was edited.
        So the mode and the experiment's state reach the model as a ``system``
        message after the user's, appended and never rewritten. ``notes`` maps a
        heading to its text, and a note is sent when it differs from the last
        one sent under that heading.
        """
        history = self.conversation_history
        # A turn that died before its reply leaves a system message last, and
        # a user message may not follow one. Nothing comes after it, so
        # dropping it edits nothing a thinking block is bound to.
        while history and history[-1].get("role") == "system":
            history.pop()
        history.append({"role": "user", "content": user_message})

        sent: dict[str, str] = {}
        for msg in history:
            if msg.get("role") == "system":
                for block in msg["content"]:
                    sent[block["text"].partition("\n")[0]] = block["text"]
        changed = [
            {"type": "text", "text": f"{heading}\n{text}"}
            for heading, text in notes.items()
            if sent.get(heading) != f"{heading}\n{text}"
        ]
        if changed:
            history.append({"role": "system", "content": changed})

    # ===== Dry-Run Tool Call (Benchmarking) =====

    async def get_tool_call(
        self, user_message: str, system_prompt, tools, notes: dict[str, str] | None = None
    ) -> dict | None:
        """
        Get what tool Claude would call without executing it (dry-run mode).

        Used for benchmarking tool selection accuracy. The conversation is left
        as it was.

        Parameters
        ----------
        user_message : str
            User query to analyze
        system_prompt : list
            Cached system prompt
        tools : list
            Tool schemas
        notes : dict, optional
            The mode and live state, as ``begin_turn`` takes them

        Returns
        -------
        dict or None
            Tool call info: {name, input, input_tokens, output_tokens, latency_ms}
        """
        start_time = time.time()

        kept = list(self.conversation_history)
        self.begin_turn(user_message, notes or {})
        messages, self.conversation_history = self.conversation_history, kept

        try:
            api_kwargs = {
                "model": self.model,
                "system": system_prompt,
                "messages": messages,
                "tools": tools,
                "max_tokens": 4096,
                "output_config": {"effort": "medium"},
            }

            response = await self._call_api_with_retry(self.claude.messages.create, **api_kwargs)

            latency_ms = (time.time() - start_time) * 1000

            input_tokens = getattr(response.usage, "input_tokens", 0)
            output_tokens = getattr(response.usage, "output_tokens", 0)

            # A refusal returns empty content — treat as "no tool call".
            if response.stop_reason == "refusal" or not response.content:
                return None
            for block in response.content:
                if block.type == "tool_use":
                    return {
                        "name": block.name,
                        "input": block.input,
                        "input_tokens": input_tokens,
                        "output_tokens": output_tokens,
                        "latency_ms": latency_ms,
                    }

            return None

        except Exception as e:
            logger.error(f"Error in get_tool_call: {e}")
            raise

    # ===== Streaming API Call =====

    async def call_claude_stream(self, system_prompt, tools, tool_label_fn, auto_save_fn):
        """
        Call Claude API with streaming enabled.

        Parameters
        ----------
        system_prompt : list
            Cached system prompt blocks
        tools : list
            Tool schemas
        tool_label_fn : callable
            Function to generate human-readable tool labels
        auto_save_fn : callable
            Callback for auto-saving session

        Yields
        ------
        dict
            Chunks as they arrive from Claude
        """
        from anthropic import APIStatusError

        # Live streaming: a worker thread drains the SDK's (blocking) stream and
        # pushes each event onto an asyncio queue as it arrives, so this coroutine
        # can yield text/thinking deltas in real time instead of collecting the
        # whole turn first (which left the UI on a blank spinner for the entire
        # turn). thinking=summarized surfaces the model's reasoning during the
        # wait. The full assistant content (incl. thinking blocks) is replayed from
        # final_message below, so the tool-loop continuation stays valid.
        _DONE = object()

        async def _stream_live(model, sink):
            """Stream one attempt live: yield delta dicts as they arrive; record
            events / final_message / error / full_text into `sink`."""
            loop = asyncio.get_running_loop()
            queue: asyncio.Queue = asyncio.Queue()
            state: dict = {}

            def worker():
                try:
                    with self.claude.messages.stream(
                        model=model,
                        system=system_prompt,
                        messages=self.conversation_history,
                        tools=tools,
                        max_tokens=16000,
                        # Thinking is always on; "summarized" returns a readable
                        # summary of it (the default is empty text), which is what
                        # fills the "working…" wait. Each summary arrives when its
                        # thinking ends, not as it is written.
                        thinking={"type": "adaptive", "display": "summarized"},
                        output_config={"effort": "medium"},
                        # The conversation so far is read from the cache on the
                        # next request; the system prompt carries its own marker.
                        cache_control={"type": "ephemeral"},
                        **(_FALLBACK if fb else {}),
                    ) as stream:
                        for event in stream:
                            loop.call_soon_threadsafe(queue.put_nowait, event)
                        state["final"] = stream.get_final_message()
                except BaseException as exc:  # noqa: BLE001 — re-raised to caller below
                    state["error"] = exc
                finally:
                    loop.call_soon_threadsafe(queue.put_nowait, _DONE)

            task = asyncio.create_task(asyncio.to_thread(worker))
            events: list = []
            full_text: list = []
            while True:
                item = await queue.get()
                if item is _DONE:
                    break
                events.append(item)
                if item.type != "content_block_delta":
                    continue
                delta = item.delta
                dtype = getattr(delta, "type", None)
                if dtype == "thinking_delta":
                    chunk = getattr(delta, "thinking", "") or ""
                    if chunk:
                        yield {"type": "thinking", "text": chunk}
                elif dtype == "text_delta" or hasattr(delta, "text"):
                    chunk = getattr(delta, "text", "") or ""
                    if chunk:
                        full_text.append(chunk)
                        yield {"type": "text", "text": chunk}
            await task
            sink["events"] = events
            sink["full_text"] = full_text
            sink["final"] = state.get("final")
            sink["error"] = state.get("error")

        max_retries = 3
        retry_delay = 1.0
        fb = settings.models.refusal_fallback
        model_in_use = self.model
        sink: dict = {}

        for attempt in range(max_retries):
            sink = {}
            yielded_any = False
            async for chunk in _stream_live(model_in_use, sink):
                yielded_any = True
                yield chunk
            err = sink.get("error")
            if err is None:
                break
            # Only this 400 changes models. Any other one (an edited history, a
            # bad schema, a parameter the model does not take) is raised below.
            if needs_data_retention(err) and fb and fb != model_in_use and not yielded_any:
                logger.warning(
                    "%s needs 30-day data retention, which this organisation does not "
                    "keep; this request runs on %s instead",
                    model_in_use,
                    fb,
                )
                model_in_use = fb
                continue
            if isinstance(err, APIStatusError):
                error_type = getattr(err, "body", {})
                if isinstance(error_type, dict):
                    error_type = error_type.get("error", {}).get("type", "")
                overloaded = (
                    error_type in ("overloaded_error", "rate_limit_error")
                    or "overloaded" in str(err).lower()
                )
                if overloaded and attempt < max_retries - 1 and not yielded_any:
                    wait_time = retry_delay * (2**attempt)
                    logger.warning(
                        "API overloaded, retrying in %.1fs (attempt %d/%d)",
                        wait_time,
                        attempt + 1,
                        max_retries,
                    )
                    yield {
                        "type": "text",
                        "text": f"\n*[API busy, retrying in {wait_time:.0f}s...]*\n",
                    }
                    await asyncio.sleep(wait_time)
                    continue
            raise err
        else:
            raise RuntimeError("API overloaded after multiple retries")

        final_message = sink["final"]
        full_text = sink["full_text"]
        self._track_token_usage(final_message)

        # A declined turn was already retried by the API on another model
        # (_FALLBACK), so a refusal here is the whole chain's. Say so, and keep
        # the turn in the history: a user message with no reply after it would
        # leave the next request malformed.
        if final_message.stop_reason == "refusal":
            logger.warning("Claude declined the request (model=%s)", final_message.model)
            yield {"type": "text", "text": DECLINED}
            self.conversation_history.append(
                {"role": "assistant", "content": [{"type": "text", "text": DECLINED}]}
            )
            auto_save_fn()
            return

        # Diagnostic: per-response counts. DEBUG, not WARNING — stop_reason=tool_use
        # with matching tool blocks is normal; the genuine anomaly is the
        # logger.error below (tool blocks present but stop_reason != tool_use).
        tool_block_count = sum(
            1 for b in final_message.content if hasattr(b, "type") and b.type == "tool_use"
        )
        logger.debug(
            "Claude response: stop_reason=%s, content_blocks=%d, "
            "tool_use_blocks=%d, tools_passed=%d, model=%s",
            final_message.stop_reason,
            len(final_message.content),
            tool_block_count,
            len(tools),
            model_in_use,
        )
        if tool_block_count > 0 and final_message.stop_reason != "tool_use":
            logger.error(
                "BUG: Claude returned %d tool_use blocks but stop_reason=%s (expected 'tool_use')",
                tool_block_count,
                final_message.stop_reason,
            )

        # Detect fake XML tool calls in text (Claude writing tool_use as text)
        joined_text = "".join(full_text)
        if "<tool_use>" in joined_text or "<function_calls>" in joined_text:
            logger.error(
                "DETECTED: Claude wrote XML tool tags as plain text instead of "
                "using API tool_use mechanism. stop_reason=%s, text_preview=%.200s",
                final_message.stop_reason,
                joined_text[:200],
            )

        response_content = after_a_model_switch(final_message.content)

        # Process tool calls if any
        if final_message.stop_reason == "tool_use":
            # Brief pause so the TUI can flush the streamed text before
            # the tool_start event commits it into <Static>.  Without this,
            # Ink on Windows leaves "ghost" text in the dynamic area.
            await asyncio.sleep(0.05)

            tool_results = []

            # Concurrency fast-path: run a turn's tool calls in parallel when ALL of
            # them are non-hardware and non-interactive (e.g. several strain / paper /
            # lab-history lookups). Any microscope action or ask_user_choice in the
            # batch falls back to the serial path below, so we never race hardware or
            # an interactive prompt, and ordering of stateful ops is preserved.
            tool_blocks = [b for b in response_content if getattr(b, "type", None) == "tool_use"]
            _interactive = {"ask_user_choice"}
            # Only parallelize genuinely read-only tools (independent lookups). Mutating
            # tools (create_/update_/delete_/set_…) must stay serial — they share state
            # (e.g. a campaign's plan file) and are order-dependent, so concurrent runs
            # could race or corrupt it.
            _readonly_prefixes = (
                "search_",
                "read_",
                "query_",
                "get_",
                "list_",
                "recall_",
                "find_",
                "fetch_",
                "lookup_",
            )

            def _parallel_safe(b):
                td = self._tool_registry.get(b.name)
                return (
                    td is not None
                    and not td.requires_microscope
                    and b.name not in _interactive
                    and b.name.startswith(_readonly_prefixes)
                )

            handled_parallel = False
            if len(tool_blocks) > 1 and all(_parallel_safe(b) for b in tool_blocks):
                handled_parallel = True
                starts = {b.id: time.time() for b in tool_blocks}
                for b in tool_blocks:
                    yield {
                        "type": "tool_start",
                        "tool_name": b.name,
                        "tool_input": b.input,
                        "tool_label": tool_label_fn(b.name, b.input),
                        "tool_id": b.id,
                    }
                gathered = await asyncio.gather(
                    *[
                        self._execute_single_tool(b.name, b.input, tool_use_id=b.id)
                        for b in tool_blocks
                    ],
                    return_exceptions=True,
                )
                for b, res in zip(tool_blocks, gathered, strict=True):
                    if isinstance(res, BaseException):
                        is_error_flag = True
                        result_text = f"Error: {res}"
                        tool_results.append(
                            {
                                "type": "tool_result",
                                "tool_use_id": b.id,
                                "content": result_text,
                                "is_error": True,
                            }
                        )
                    else:
                        is_error_flag = False
                        result_text = as_text(res)
                        tool_results.append(
                            {"type": "tool_result", "tool_use_id": b.id, "content": res}
                        )
                    result_summary = next(
                        (ln.strip() for ln in (result_text or "").splitlines() if ln.strip()),
                        "",
                    )
                    if len(result_summary) > 140:
                        result_summary = result_summary[:139] + "…"
                    result_full = result_text or ""
                    if len(result_full) > 4000:
                        result_full = result_full[:4000] + "\n…(truncated)"
                    yield {
                        "type": "tool_call",
                        "tool_name": b.name,
                        "tool_input": b.input,
                        "duration": time.time() - starts[b.id],
                        "result_summary": result_summary,
                        "result_full": result_full,
                        "is_error": is_error_flag,
                        "tool_id": b.id,
                    }

            for block in response_content:
                if handled_parallel:
                    break
                if hasattr(block, "type") and block.type == "tool_use":
                    start_time = time.time()

                    yield {
                        "type": "tool_start",
                        "tool_name": block.name,
                        "tool_input": block.input,
                        "tool_label": tool_label_fn(block.name, block.input),
                        "tool_id": block.id,
                    }

                    is_error_flag = False
                    result_text = ""
                    try:
                        tool_result = await self._execute_single_tool(
                            block.name, block.input, tool_use_id=block.id
                        )

                        if isinstance(tool_result, str):
                            try:
                                from gently.app.tools.interaction_tools import CHOICE_RESPONSE_TYPE

                                choice_data = json.loads(tool_result)
                                if (
                                    isinstance(choice_data, dict)
                                    and choice_data.get("_type") == CHOICE_RESPONSE_TYPE
                                ):
                                    user_selection = yield {
                                        "type": "choice_request",
                                        "choice_data": choice_data,
                                    }
                                    tool_result = user_selection or "cancelled"
                            except (json.JSONDecodeError, TypeError):
                                pass

                        result_text = as_text(tool_result)
                        tool_results.append(
                            {"type": "tool_result", "tool_use_id": block.id, "content": tool_result}
                        )
                    except Exception as e:
                        is_error_flag = True
                        result_text = f"Error: {str(e)}"
                        tool_results.append(
                            {
                                "type": "tool_result",
                                "tool_use_id": block.id,
                                "content": result_text,
                                "is_error": True,
                            }
                        )

                    # First non-empty line of the result, trimmed — gives the chat
                    # UI a one-line summary so the operator can see what a tool did
                    # (or didn't do), not just that it ran.
                    result_summary = next(
                        (ln.strip() for ln in (result_text or "").splitlines() if ln.strip()),
                        "",
                    )
                    if len(result_summary) > 140:
                        result_summary = result_summary[:139] + "…"

                    # Full result (bounded) so the UI's expandable tool card can
                    # show what the tool actually returned — not just the 140-char
                    # one-liner. The web client caps/scrolls this further; keep the
                    # streamed payload sane.
                    result_full = result_text or ""
                    if len(result_full) > 4000:
                        result_full = result_full[:4000] + "\n…(truncated)"

                    yield {
                        "type": "tool_call",
                        "tool_name": block.name,
                        "tool_input": block.input,
                        "duration": time.time() - start_time,
                        "result_summary": result_summary,
                        "result_full": result_full,
                        "is_error": is_error_flag,
                        "tool_id": block.id,
                    }

            self.conversation_history.append({"role": "assistant", "content": response_content})
            self.conversation_history.append({"role": "user", "content": tool_results})

            auto_save_fn()

            # Recurse for next response
            recursive_gen = self.call_claude_stream(
                system_prompt, tools, tool_label_fn, auto_save_fn
            )
            sent_value = None
            try:
                while True:
                    if sent_value is None:
                        chunk = await recursive_gen.__anext__()
                    else:
                        chunk = await recursive_gen.asend(sent_value)
                        sent_value = None
                    sent_value = yield chunk
            except StopAsyncIteration:
                pass

        else:
            # No tool calls - add final message to history
            self.conversation_history.append({"role": "assistant", "content": response_content})
            auto_save_fn()

    # ===== Tool Label =====

    def tool_label(self, tool_name: str, tool_input: dict) -> str:
        """Build a human-readable label for a tool call.

        Used in tool_start chunks so the TUI shows biologist-friendly
        summaries instead of raw UUIDs.
        """
        inp = tool_input or {}

        # Plan tools: resolve campaign/item IDs to names
        campaign_id = inp.get("campaign_id")
        if campaign_id and self.context_store:
            campaign = self.context_store.get_campaign(campaign_id)
            if campaign:
                campaign_label = campaign.shorthand or campaign.description
                if tool_name in (
                    "propose_plan",
                    "get_plan_status",
                    "export_plan",
                    "snapshot_plan",
                    "list_plan_versions",
                ):
                    return campaign_label
                if tool_name == "create_campaign" and inp.get("parent_id"):
                    return f"phase under {campaign_label}"
                if tool_name == "create_plan_item":
                    title = inp.get("title", "")
                    phase = inp.get("phase_number")
                    prefix = f"P{phase}" if phase else campaign_label
                    return f"{prefix}: {title}" if title else prefix
                if tool_name == "delete_phase":
                    phase = inp.get("phase_number")
                    return f"{campaign_label} phase {phase}" if phase else campaign_label
                if tool_name == "restore_plan_version":
                    vn = inp.get("version_number")
                    return f"{campaign_label} → v{vn}" if vn else campaign_label

        # Item reference tools
        item_ref = inp.get("item_ref") or inp.get("ref") or inp.get("item_id")
        if item_ref and tool_name in (
            "get_plan_item",
            "update_plan_item",
            "delete_plan_item",
            "move_plan_item",
        ):
            if self.context_store:
                item = self.context_store.resolve_plan_item(str(item_ref), campaign_id=campaign_id)
                if item:
                    return item.title
            return str(item_ref)

        # Research tools
        if tool_name == "search_literature":
            return inp.get("query", "")
        if tool_name == "search_strains":
            return inp.get("gene", "") or inp.get("query", "")
        if tool_name == "query_lab_history":
            return inp.get("query", "")

        # Campaign creation
        if tool_name == "create_campaign":
            return inp.get("shorthand") or inp.get("description", "")

        # Generic fallback
        for key in ("title", "description", "query", "question"):
            val = inp.get(key)
            if val and isinstance(val, str):
                return val[:60]

        return ""

    async def _execute_single_tool(
        self,
        tool_name: str,
        tool_input: dict,
        context: dict | None = None,
        tool_use_id: str | None = None,
    ) -> str:
        """Execute a single tool call using the tool registry.

        Parameters
        ----------
        tool_name : str
            Name of tool to execute
        tool_input : dict
            Tool input parameters
        context : dict, optional
            Execution context (agent, client, etc.).
            If None, uses self._tool_context (set by agent).
        """
        refused = self.tool_gate(tool_name) if self.tool_gate else None
        if refused:
            return refused
        ctx = context or self._tool_context
        # A tool that starts a subagent reads this to nest its events under the call.
        current_tool_use_id.set(tool_use_id)
        return await self._tool_registry.execute(tool_name, tool_input, ctx)

    # ===== Token Tracking =====

    def _track_token_usage(self, response):
        """Track token usage from API response, including cache metrics."""
        if hasattr(response, "usage"):
            usage = response.usage
            self.total_input_tokens += usage.input_tokens
            self.total_output_tokens += usage.output_tokens
            self.api_call_count += 1
            self.cache_creation_tokens += getattr(usage, "cache_creation_input_tokens", 0)
            self.cache_read_tokens += getattr(usage, "cache_read_input_tokens", 0)

    @property
    def current_context_tokens(self) -> int:
        """Estimate current context window size in tokens."""
        system_tokens = 0  # Caller manages system prompt

        tool_tokens = 10000  # ~10K tokens for 65 tools

        conv_chars = 0
        for msg in self.conversation_history:
            content = msg.get("content", "")
            if isinstance(content, str):
                conv_chars += len(content)
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, dict):
                        conv_chars += len(str(block.get("text", "")))
                    elif hasattr(block, "text"):
                        conv_chars += len(str(block.text))
                    else:
                        conv_chars += len(str(block))
            else:
                conv_chars += len(str(content))

        conv_tokens = conv_chars // 4

        return system_tokens + tool_tokens + conv_tokens

    @property
    def token_usage_summary(self) -> str:
        """Get human-readable token usage summary."""
        cache_read = self.cache_read_tokens
        cache_created = self.cache_creation_tokens
        total_input = self.total_input_tokens + cache_read + cache_created
        total = total_input + self.total_output_tokens

        # No dollar figure: nothing shows this, and the price is per model.
        summary = (
            f"Tokens: {total:,} total ({total_input:,} in, {self.total_output_tokens:,} out) | "
            f"API calls: {self.api_call_count}"
        )
        if cache_read > 0:
            summary += f" | read from cache: {cache_read:,}"
        return summary

    # ===== API Retry Logic =====

    async def _call_api_with_retry(self, api_func, *args, max_retries=3, **kwargs):
        """
        Call an API function with retry logic for transient errors.

        Parameters
        ----------
        api_func : callable
            The API function to call
        max_retries : int
            Maximum number of retry attempts

        Returns
        -------
        The API response

        Raises
        ------
        Exception
            If all retries fail
        """
        from anthropic import APIStatusError

        retry_delay = 1.0

        for attempt in range(max_retries):
            try:
                return await asyncio.to_thread(api_func, *args, **kwargs)
            except APIStatusError as e:
                error_type = getattr(e, "body", {})
                if isinstance(error_type, dict):
                    error_type = error_type.get("error", {}).get("type", "")

                is_retryable = (
                    error_type in ("overloaded_error", "rate_limit_error")
                    or "overloaded" in str(e).lower()
                    or "rate_limit" in str(e).lower()
                )

                if is_retryable and attempt < max_retries - 1:
                    wait_time = retry_delay * (2**attempt)
                    logger.warning(
                        f"API error ({error_type}), retrying in {wait_time:.1f}s "
                        f"(attempt {attempt + 1}/{max_retries})"
                    )
                    await asyncio.sleep(wait_time)
                    continue

                raise

        raise RuntimeError(f"API call failed after {max_retries} retries")
