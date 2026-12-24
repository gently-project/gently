"""
Agent WebSocket route — /ws/agent

The bridge between the browser's agent panel and the agent: chat
messages in; streaming responses, tool calls, choice pickers, command
results and notifications out.
"""

import asyncio
import json
import logging
from collections.abc import Callable
from datetime import datetime

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from gently.settings import settings

logger = logging.getLogger(__name__)


def create_router(server) -> APIRouter:
    """Create the /ws/agent router.

    Parameters
    ----------
    server : VisualizationServer
        Must have a ``agent_bridge`` attribute (set by launch_gently.py
        after the bridge is created).
    """
    router = APIRouter()

    # Pending choice futures keyed by request_id
    _choice_futures: dict[str, asyncio.Future] = {}

    # ── Single-driver control arbitration ─────────────────────
    # Shared across all /ws/agent clients (the router is created once).
    # Only the control holder may drive the agent (chat/command/cancel);
    # everyone else is an observer until they take control. This is the
    # seed of the multi-user control lock and also prevents the shared
    # agent conversation from being corrupted when >1 client connects.
    _control: dict[str, str | None] = {"holder": None}
    _clients: dict[str, Callable] = {}
    _client_labels: dict[str, str] = {}
    _client_counter = {"n": 0}
    _raw_clients: dict[str, WebSocket] = {}  # client_id -> websocket (broadcast)

    # ── Uniform display transcript ────────────────────────────
    # A single conversation history shared by every client of this session.
    # Persisted to <session>/chat_display.json so it survives reconnects and
    # restarts; broadcast live so all instances stay in sync.
    _history: list = []
    _history_state = {"sid": None, "path": None, "agent_buf": None, "autonomous": False}

    # ── The turn in flight ────────────────────────────────────
    # The router's, not a connection's: a reload does not end the turn, any
    # tab can stop it, and a page that connects part-way is told where it is.
    _turn: dict = {"task": None}  # the user turn's task (a wake turn is the agent's)
    _live: dict = {"busy": None, "tools": []}  # 'user' | 'wake' | None; tools running
    _pending_choices: dict[str, dict] = {}  # request_id -> the turn's unanswered question

    async def _broadcast_control_status():
        """Tell every connected agent client who currently holds control."""
        holder = _control["holder"]
        holder_label = _client_labels.get(holder) if holder else None
        for cid, fn in list(_clients.items()):
            try:
                await fn(
                    {
                        "type": "control_status",
                        "holder": holder,
                        "holder_label": holder_label,
                        "you_have_control": (cid == holder),
                    }
                )
            except Exception:
                pass

    def _load_history_for_session(bridge):
        """Load the current session's display history, reloading if the
        session changed (e.g. after a resume from the Sessions tab)."""
        try:
            agent = bridge.agent
            store = getattr(agent, "store", None)
            sid = getattr(agent, "session_id", None)
        except Exception:
            return
        if sid == _history_state["sid"]:
            return  # already loaded for this session
        # Session changed (or first load): reset and reload from disk.
        # A turn still talking belongs to the session that was left; before
        # the turn outlived its page, the reload onto the new session ended it.
        if _turn["task"] and not _turn["task"].done():
            _turn["task"].cancel()
        _live["busy"], _live["tools"] = None, []
        _pending_choices.clear()
        _history.clear()
        _history_state["sid"] = sid
        _history_state["path"] = None
        _history_state["agent_buf"] = None
        _history_state["autonomous"] = False
        try:
            if store and sid:
                sdir = store._session_dir(sid)
                if sdir:
                    p = sdir / "chat_display.json"
                    _history_state["path"] = p
                    if p.exists():
                        loaded = json.loads(p.read_text(encoding="utf-8")) or []
                        if isinstance(loaded, list):
                            _history.extend(loaded)
        except Exception:
            logger.debug("Could not load chat history", exc_info=True)

        # Fallback: sessions created before chat_display.json existed (or any
        # session resumed for the first time) — derive a best-effort transcript
        # from the saved Claude conversation so the chat still shows history.
        if not _history and store and sid:
            try:
                snap = store.load_session_snapshot(sid) or {}
                for m in snap.get("conversation_history") or []:
                    role = m.get("role")
                    content = m.get("content")
                    if isinstance(content, list):
                        text = "".join(
                            b.get("text", "")
                            for b in content
                            if isinstance(b, dict) and b.get("type") == "text"
                        )
                    else:
                        text = content if isinstance(content, str) else ""
                    text = (text or "").strip()
                    if not text:
                        continue
                    if role == "user":
                        _history.append({"role": "user", "text": text})
                    elif role == "assistant":
                        _history.append({"role": "agent", "text": text})
            except Exception:
                logger.debug("Could not derive history from conversation", exc_info=True)

    def _save_history():
        p = _history_state["path"]
        if not p:
            return
        try:
            tmp = p.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(_history[-500:]), encoding="utf-8")
            tmp.replace(p)
        except Exception:
            pass

    def _record(item):
        _history.append(item)
        if len(_history) > 500:
            del _history[: len(_history) - 500]
        _save_history()

    def _flush_agent_buf():
        buf = _history_state["agent_buf"]
        if buf:
            # An autonomous (wake) turn's text is recorded distinctly so replay
            # shows it as "Gently · autonomous", not an ordinary agent reply.
            role = "autonomous" if _history_state.get("autonomous") else "agent"
            _record({"role": role, "text": buf})
        _history_state["agent_buf"] = None

    def _record_display(msg):
        """Fold a streamed chunk into the persistent display history."""
        t = msg.get("type")
        if t == "stream_start":
            _live["busy"] = "user"
        elif t == "tool_start":
            _live["tools"].append({"name": msg.get("tool_name"), "label": msg.get("tool_label")})
        elif t == "choice_request":
            _pending_choices[msg.get("request_id", "")] = msg
        if t == "user_message":
            _flush_agent_buf()
            _history_state["autonomous"] = False
            _record(
                {
                    "role": "user",
                    "text": msg.get("text", ""),
                    "author": msg.get("author"),
                    "author_id": msg.get("author_id"),
                }
            )
        elif t == "autonomous_start":
            # An autonomous wake turn is beginning — record the trigger banner
            # and mark following text as autonomous until stream_end.
            _flush_agent_buf()
            _history_state["autonomous"] = True
            _live["busy"] = "wake"
            _record({"role": "autonomous_start", "trigger": msg.get("trigger", "")})
        elif t == "text":
            _history_state["agent_buf"] = (_history_state["agent_buf"] or "") + msg.get("text", "")
        elif t == "tool_call" and msg.get("parent_id"):
            # A subagent's own tool call: in its transcript file, not the chat's
            # history. The delegating call's summary line carries the count and cost.
            pass
        elif t == "tool_call":
            for running in _live["tools"]:
                if running["name"] == msg.get("tool_name"):
                    _live["tools"].remove(running)
                    break
            _flush_agent_buf()
            _record(
                {
                    "role": "tool",
                    "name": msg.get("tool_name"),
                    "duration": msg.get("duration"),
                    "summary": msg.get("result_summary"),
                }
            )
        elif t in ("stream_end", "error"):
            _flush_agent_buf()
            _history_state["autonomous"] = False
            _live["busy"] = None
            _live["tools"] = []
            _pending_choices.clear()
            if msg.get("stopped_by"):
                _record(
                    {
                        "role": "system",
                        "level": "warning",
                        "text": f"Stopped by {msg['stopped_by']}",
                    }
                )
        elif t == "choice_timeout":
            _pending_choices.pop(msg.get("request_id", ""), None)
            _record({"role": "system", "level": "warning", "text": msg.get("text", "")})

    async def _broadcast(msg):
        """Record to history + send a display message to ALL clients."""
        _record_display(msg)
        for _cid, ws in list(_raw_clients.items()):
            try:
                await ws.send_json(msg)
            except Exception:
                pass

    async def _run_wizard(
        wizard, websocket, send_fn, _choice_futures, bridge=None, log_transcript=None
    ):
        """Run the wizard's interactive loop.

        Returns the wizard task so callers can check for exceptions.
        Used both at startup and for the /wizard command.
        """
        _wizard_input_future: asyncio.Future | None = None

        async def _wizard_wait_for_input() -> str:
            nonlocal _wizard_input_future
            loop = asyncio.get_event_loop()
            _wizard_input_future = loop.create_future()
            return await _wizard_input_future

        async def _wizard_wait_for_choice(choice_data: dict) -> str:
            request_id = _make_request_id()
            choice_data["request_id"] = request_id
            await send_fn(
                {
                    "type": "choice_request",
                    "choice_data": choice_data,
                    "request_id": request_id,
                }
            )
            loop = asyncio.get_event_loop()
            future = loop.create_future()
            _choice_futures[request_id] = future
            return await future

        wizard_task = asyncio.create_task(
            wizard.run(send_fn, _wizard_wait_for_input, _wizard_wait_for_choice)
        )

        while not wizard_task.done():
            try:
                raw = await asyncio.wait_for(
                    websocket.receive_text(),
                    timeout=60.0,
                )
            except asyncio.TimeoutError:
                await websocket.send_json({"type": "ping"})
                continue

            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                continue

            if log_transcript:
                log_transcript("in", data)

            msg_type = data.get("type")

            if msg_type == "chat":
                text = data.get("text", "").strip()
                if text and _wizard_input_future and not _wizard_input_future.done():
                    _wizard_input_future.set_result(text)

            elif msg_type == "choice_response":
                request_id = data.get("request_id", "")
                selected = data.get("selected", "")
                if bridge is not None and await bridge.handle_choice_response(
                    request_id, selected, send_fn
                ):
                    # A confirmed /reset-context re-creates the wizard, and
                    # kills this one — its context is gone.
                    if bridge._wizard is not wizard:
                        wizard_task.cancel()
                        await send_fn(
                            {
                                "type": "stream_end",
                                "tokens": {
                                    "input_tokens": 0,
                                    "output_tokens": 0,
                                    "total_tokens": 0,
                                    "api_calls": 0,
                                },
                                "wizard_complete": True,
                            }
                        )
                        return wizard_task
                    continue
                future = _choice_futures.pop(request_id, None)
                if future and not future.done():
                    future.set_result(selected)

            elif msg_type == "command":
                # Forward commands even during wizard (e.g. /reset-context)
                command = data.get("command", "").strip()
                if command and bridge is not None:
                    await bridge.handle_command(command, send_fn)

            elif msg_type == "ping":
                await websocket.send_json({"type": "pong"})

            elif msg_type == "pong":
                pass

        return wizard_task

    def _handle_wizard_result(wizard_task):
        """Check wizard task for errors, return exception or None."""
        if wizard_task.done() and not wizard_task.cancelled():
            return wizard_task.exception()
        return None

    @router.websocket("/ws/agent")
    async def agent_websocket(websocket: WebSocket):
        await websocket.accept()

        bridge = getattr(server, "agent_bridge", None)
        if bridge is None:
            await websocket.send_json(
                {
                    "type": "error",
                    "error": "Agent bridge not initialized",
                }
            )
            await websocket.close()
            return

        # Route autonomous (wake-router) turns through this router's _broadcast so
        # they stream to all chat clients + persist to the display transcript.
        # Idempotent; _broadcast is router-scoped and fans out to whoever is live.
        bridge.register_display_broadcaster(_broadcast)

        # ── Authenticate the connection (account mode) ────────────
        # When user accounts are configured, identity comes from the signed
        # session cookie (set at login). Viewers may watch but not drive;
        # operators/admins may take the control lock. With no accounts
        # configured we fall back to the legacy "anyone connected can drive".
        from gently.ui.web.accounts import CONTROL_ROLES, get_account_store
        from gently.ui.web.auth import SESSION_COOKIE, same_origin, socket_may_control

        _acct = get_account_store()
        username = None
        # With no accounts: the rig PC or the control token, as for the HTTP
        # routes. It was True for whoever connected.
        can_control = socket_may_control(websocket)
        if _acct is not None and _acct.has_users():
            # Viewing is open: anonymous clients may connect and *watch* the
            # conversation. Only authenticated operators/admins can hold or
            # take the control lock (enforced on the drive actions below).
            _token = websocket.cookies.get(SESSION_COOKIE)
            username = _acct.verify_session(_token) if _token else None
            role = _acct.get_role(username) if username else None
            # An operator's own page, not another site's page using their cookie.
            can_control = role in CONTROL_ROLES and same_origin(websocket.headers)

        # Assign a stable id for control arbitration. The label shown to other
        # clients is the username when authenticated, else where they are:
        # "At the microscope" or "Guest". The UI renders "You" for the
        # viewer's own messages by matching client_id, so unnamed
        # participants don't need disambiguating numbers.
        from gently.ui.web.auth import chat_label

        _client_counter["n"] += 1
        client_id = f"agent_client_{_client_counter['n']}"
        client_label = chat_label(username, websocket)

        # Send connection metadata (version, tokens, embryo count, commands).
        # you_id lets the client label its own messages "You".
        meta = bridge.get_connect_metadata()
        _connected_msg = {
            "type": "connected",
            **meta,
            "you_id": client_id,
            # May this page take the wheel? Then it may also stop a turn.
            "can_control": can_control,
            "timestamp": datetime.now().isoformat(),
        }
        await websocket.send_json(_connected_msg)

        wizard_task = None
        bootstrap_task: asyncio.Task | None = None

        # ── Session transcript ────────────────────────────────
        # Log every WebSocket message (both directions) to a JSONL
        # file in the session directory. This captures the full
        # conversation as it appeared on screen — every text chunk,
        # tool call, choice picker, and user message.
        _transcript_file = None
        try:
            agent = bridge.agent
            store = getattr(agent, "store", None)
            sid = getattr(agent, "session_id", None)
            if store and sid:
                sdir = store._session_dir(sid)
                if sdir and sdir.exists():
                    _transcript_file = open(
                        sdir / "transcript.jsonl",
                        "a",
                        encoding="utf-8",
                    )
                    logger.info("Transcript logging to %s", sdir / "transcript.jsonl")
        except Exception as e:
            logger.debug("Could not open transcript file: %s", e)

        def _log_transcript(direction: str, data: dict):
            """Append a timestamped message to the transcript."""
            if _transcript_file is None:
                return
            try:
                entry = {
                    "ts": datetime.now().isoformat(),
                    "dir": direction,
                    **data,
                }
                _transcript_file.write(json.dumps(entry, default=str) + "\n")
                _transcript_file.flush()
            except Exception:
                pass

        # Retroactively log the connected message that was sent before
        # the transcript file was opened.
        _log_transcript("out", _connected_msg)

        async def send_fn(data: dict):
            """Send a JSON message to the client."""
            _log_transcript("out", data)
            try:
                await websocket.send_json(data)
            except Exception:
                logger.debug("Failed to send to client")

        def choice_future_factory(choice_data: dict) -> asyncio.Future:
            """Create a future for a choice request and send it to the client."""
            request_id = choice_data.get("request_id") or _make_request_id()
            # Write request_id back so the bridge can attach it to the chunk
            choice_data["request_id"] = request_id
            future = asyncio.get_event_loop().create_future()
            _choice_futures[request_id] = future
            return future

        def _discard_choice(request_id: str) -> None:
            _choice_futures.pop(request_id, None)

        # Give the bridge the choice-factory + discard too, so ASK-mode autonomous
        # turns can round-trip an approval picker through this connection's channel
        # and clean up the future on timeout/cancel.
        bridge.register_display_broadcaster(_broadcast, choice_future_factory, _discard_choice)

        # Register this client for control arbitration; grant control if free
        # (only to clients allowed to drive — viewers never auto-hold).
        _clients[client_id] = send_fn
        _client_labels[client_id] = client_label
        _raw_clients[client_id] = websocket
        if _control["holder"] is None and can_control:
            _control["holder"] = client_id
        await _broadcast_control_status()

        # Replay the uniform session transcript so every client (and every
        # reconnect/refresh) shows the same conversation.
        _load_history_for_session(bridge)
        if _history:
            try:
                await websocket.send_json({"type": "history", "items": list(_history)})
            except Exception:
                pass

        # Where the agent is: a page that loads part-way through a turn joins
        # it, with the reply so far, the tools running and any open question.
        try:
            await websocket.send_json(
                {
                    "type": "turn_state",
                    "busy": _live["busy"],
                    "text": _history_state["agent_buf"] or "",
                    "tools": list(_live["tools"]),
                }
            )
            for rid, pending in list(_pending_choices.items()):
                fut = _choice_futures.get(rid)
                if fut is not None and not fut.done():
                    await websocket.send_json(pending)
        except Exception:
            pass

        try:
            # ── Wizard phase ──────────────────────────────────────
            # The startup wizard no longer auto-pops in the chat — setup is now
            # launched on demand from the Home page (which sends /wizard) or via
            # the /wizard command. Re-enable auto-run by setting
            # server.wizard_autorun = True. NOTE: wizard_ran below is still
            # derived from wizard.needed, so the briefing/resolution path is
            # unaffected by this gate.
            wizard = getattr(bridge, "_wizard", None)
            if wizard is not None and wizard.needed and getattr(server, "wizard_autorun", False):
                wizard_task = await _run_wizard(
                    wizard,
                    websocket,
                    send_fn,
                    _choice_futures,
                    bridge,
                    log_transcript=_log_transcript,
                )
                exc = _handle_wizard_result(wizard_task)
                if exc:
                    logger.error(f"Wizard error: {exc}", exc_info=exc)
                    await send_fn(
                        {
                            "type": "stream_end",
                            "tokens": {
                                "input_tokens": 0,
                                "output_tokens": 0,
                                "total_tokens": 0,
                                "api_calls": 0,
                            },
                            "wizard_complete": True,
                        }
                    )

            # ── Auto-briefing or resolution picker ────────────────
            # New sessions with multiple unblocked imaging candidates
            # open into a structured resolution picker. The picker is
            # deterministic (no LLM call) and dispatches the user's
            # pick server-side. It runs concurrently with the REPL so
            # its awaited choice future can be resolved by incoming
            # ``choice_response`` messages. All other launches fall
            # back to the deterministic briefing text.
            wizard_ran = wizard is not None and wizard.needed

            async def _run_resolution_bootstrap():
                try:
                    await bridge.bootstrap_resolution_picker(
                        send_fn,
                        choice_future_factory,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.error(
                        "Resolution picker failed; falling back to static briefing: %s",
                        exc,
                        exc_info=exc,
                    )
                    try:
                        briefing = bridge.get_session_briefing()
                        if briefing:
                            await send_fn({"type": "stream_start"})
                            await send_fn({"type": "text", "text": briefing})
                            await send_fn(
                                {
                                    "type": "stream_end",
                                    "tokens": {
                                        "input_tokens": 0,
                                        "output_tokens": 0,
                                        "total_tokens": 0,
                                        "api_calls": 0,
                                    },
                                }
                            )
                    except Exception:
                        pass

            if not wizard_ran:
                enter_resolution = bridge.should_enter_resolution()
                # Under ux_v2 a new session starts unattached and says nothing
                # on connect: the operator is on their way to the instrument,
                # and a picker asking "plan or standalone?" in the chat would be
                # in the way. A session is attached to a plan from the Plans
                # tab, or by asking the assistant (/plan).
                if enter_resolution and not settings.ui.ux_v2:
                    bootstrap_task = asyncio.create_task(_run_resolution_bootstrap())
                elif not enter_resolution:
                    # Resume / already-resolved sessions still get their briefing.
                    briefing = bridge.get_session_briefing()
                    if briefing:
                        await send_fn({"type": "stream_start"})
                        await send_fn({"type": "text", "text": briefing})
                        await send_fn(
                            {
                                "type": "stream_end",
                                "tokens": {
                                    "input_tokens": 0,
                                    "output_tokens": 0,
                                    "total_tokens": 0,
                                    "api_calls": 0,
                                },
                            }
                        )

            # ── Main REPL loop ────────────────────────────────────
            while True:
                try:
                    raw = await asyncio.wait_for(
                        websocket.receive_text(),
                        timeout=60.0,
                    )
                except asyncio.TimeoutError:
                    await websocket.send_json({"type": "ping"})
                    continue

                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    logger.warning(f"Invalid JSON from client: {raw[:100]}")
                    continue

                _log_transcript("in", data)
                msg_type = data.get("type")

                # ── Control arbitration ───────────────────────────
                # A client requesting the wheel.
                if msg_type == "take_control":
                    if not can_control:
                        await send_fn(
                            {
                                "type": "notification",
                                "level": "warning",
                                "title": "View-only role",
                                "body": "Your account can watch but not control the microscope.",
                            }
                        )
                        await _broadcast_control_status()
                        continue
                    prev = _control["holder"]
                    _control["holder"] = client_id
                    if prev and prev != client_id and prev in _clients:
                        try:
                            await _clients[prev](
                                {
                                    "type": "notification",
                                    "level": "warning",
                                    "title": f"Control taken by {client_label}",
                                    "body": "You are now viewing.",
                                }
                            )
                        except Exception:
                            pass
                    await _broadcast_control_status()
                    continue

                # Only the holder may drive the agent. Observers are told
                # to take control rather than silently corrupting the
                # single shared conversation.
                # Stop is not driving: whoever may take the wheel may stop the
                # turn without taking it first.
                if (msg_type in ("chat", "command") and client_id != _control["holder"]) or (
                    msg_type == "cancel" and not can_control
                ):
                    holder_label = _client_labels.get(_control["holder"] or "") or "another client"
                    await send_fn(
                        {
                            "type": "notification",
                            "level": "info",
                            "title": f"Viewing only — control is held by {holder_label}",
                            "body": "Take control to drive the microscope.",
                        }
                    )
                    await _broadcast_control_status()
                    continue

                if msg_type == "chat":
                    text = data.get("text", "").strip()
                    if not text:
                        continue

                    # Cancel any previous stream
                    prev_task = _turn["task"]
                    if prev_task and not prev_task.done():
                        prev_task.cancel()

                    # Echo the user's message to ALL clients (so observers see
                    # what was asked), then stream the reply to everyone. author
                    # is the display name (username or "Anonymous"); author_id
                    # lets each client render its own messages as "You".
                    await _broadcast(
                        {
                            "type": "user_message",
                            "text": text,
                            "author": client_label,
                            "author_id": client_id,
                        }
                    )
                    _turn["task"] = asyncio.create_task(
                        bridge.stream_response(text, _broadcast, choice_future_factory)
                    )

                elif msg_type == "choice_response":
                    # Only the control holder answers pickers (observers see
                    # them read-only).
                    if _control["holder"] != client_id:
                        continue
                    request_id = data.get("request_id", "")
                    selected = data.get("selected", "")
                    # Check if bridge owns this choice (e.g. /import-embryos picker)
                    if await bridge.handle_choice_response(request_id, selected, send_fn):
                        pass  # bridge handled it
                    else:
                        future = _choice_futures.pop(request_id, None)
                        _pending_choices.pop(request_id, None)
                        if future and not future.done():
                            future.set_result(selected)

                elif msg_type == "cancel":
                    # The turn in flight, whichever tab started it. A wake turn
                    # is the agent's own task and sends its own stream_end.
                    turn_task = _turn["task"]
                    if turn_task and not turn_task.done():
                        turn_task.cancel()
                        _turn["task"] = None
                        # A cancelled stream emits no stream_end of its own, so
                        # tell every client the turn is over — otherwise their
                        # "Working…" indicator spins forever after Stop.
                        await _broadcast({"type": "stream_end", "stopped_by": client_label})
                    elif not bridge.stop_wake_turn(client_label):
                        # Nothing was running: the page asking is out of step.
                        await send_fn({"type": "stream_end"})

                elif msg_type == "command":
                    command = data.get("command", "").strip()
                    if not command:
                        continue

                    # /wizard — run the wizard inline
                    if command.lower() in ("/wizard",):
                        w = getattr(bridge, "_wizard", None)
                        if w is None:
                            await send_fn(
                                {
                                    "type": "command_result",
                                    "command": "/wizard",
                                    "error": "Wizard not available",
                                }
                            )
                        else:
                            # Re-create wizard so it re-assesses gaps
                            cs = getattr(bridge, "_context_store", None)
                            cc = w.claude_client
                            bridge.init_wizard(cs, cc)
                            w = bridge._wizard

                            # Tell the client we're entering wizard mode
                            await send_fn(
                                {
                                    "type": "command_result",
                                    "command": "/wizard",
                                    "content": {"wizard_active": True},
                                }
                            )

                            wizard_task = await _run_wizard(
                                w,
                                websocket,
                                send_fn,
                                _choice_futures,
                                bridge,
                                log_transcript=_log_transcript,
                            )
                            exc = _handle_wizard_result(wizard_task)
                            if exc:
                                logger.error(f"Wizard error: {exc}", exc_info=exc)
                                await send_fn(
                                    {
                                        "type": "stream_end",
                                        "tokens": {
                                            "input_tokens": 0,
                                            "output_tokens": 0,
                                            "total_tokens": 0,
                                            "api_calls": 0,
                                        },
                                        "wizard_complete": True,
                                    }
                                )
                    else:
                        try:
                            await bridge.handle_command(
                                command, send_fn, choice_futures=_choice_futures
                            )
                        except Exception as e:
                            logger.error("Command '%s' failed: %s", command, e, exc_info=True)
                            await send_fn(
                                {
                                    "type": "command_result",
                                    "command": command,
                                    "error": str(e),
                                }
                            )

                elif msg_type == "ping":
                    await websocket.send_json({"type": "pong"})

                elif msg_type == "pong":
                    pass  # response to our ping

        except WebSocketDisconnect:
            logger.info("Agent websocket client disconnected")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Agent WS error: {e}", exc_info=True)
        finally:
            # Close transcript file
            if _transcript_file is not None:
                try:
                    _transcript_file.close()
                except Exception:
                    pass
            if wizard_task and not wizard_task.done():
                wizard_task.cancel()
            # The turn in flight is not this connection's to end: it runs on,
            # and the page that comes back is sent a turn_state to rejoin it.
            if bootstrap_task is not None and not bootstrap_task.done():
                bootstrap_task.cancel()
            # Release control arbitration for this client; hand the wheel
            # to any remaining client (or free it) and resync everyone.
            _clients.pop(client_id, None)
            _client_labels.pop(client_id, None)
            _raw_clients.pop(client_id, None)
            if _control["holder"] == client_id:
                _control["holder"] = next(iter(_clients), None)
                try:
                    await _broadcast_control_status()
                except Exception:
                    pass
            # Clean up pending futures only when the last client leaves —
            # otherwise we'd cancel another connected client's pending choices.
            # A running turn's question stays open for whoever connects next.
            if not _clients:
                for rid in [r for r in _choice_futures if r not in _pending_choices]:
                    future = _choice_futures.pop(rid)
                    if not future.done():
                        future.cancel()

    return router


_request_counter = 0


def _make_request_id() -> str:
    """Generate a simple unique request ID."""
    global _request_counter
    _request_counter += 1
    return f"req_{_request_counter}"
