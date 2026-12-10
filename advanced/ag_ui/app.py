"""AG-UI two-pane real-time investigation & Q&A app for Day 24."""

from __future__ import annotations

import asyncio
import json
import re
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

from ag_ui.core import (
    RunAgentInput,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    StateDeltaEvent,
    StateSnapshotEvent,
    StepFinishedEvent,
    StepStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
)
from ag_ui.encoder import EventEncoder
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, StreamingResponse
from starlette.routing import Route

from student_agent.cases import CASE_ID_PATTERN, load_case_set
from student_agent.config import Settings
from student_agent.contracts import Contracts
from student_agent.mcp_gateway import connect_gateway
from student_agent.resilience import ErrorKind, GatewayError, ResilientGateway, ToolOutcome
from student_agent.trace import TraceWriter
from student_agent.workflow import solve_case

SolverFn = Callable[[dict[str, Any], Any, Any], Awaitable[dict[str, Any]]]

AGUI_HTML = """<!DOCTYPE html>
<html lang="vi">
<head>
  <meta charset="utf-8" />
  <title>AG-UI · Day 24 Agent Investigation</title>
  <style>
    :root { --bg: #0b1120; --panel: #111827; --border: #1f2937; --text: #f3f4f6; --muted: #9ca3af; --accent: #3b82f6; --ok: #10b981; }
    * { box-sizing: border-box; }
    body { margin: 0; font-family: system-ui, -apple-system, Segoe UI, sans-serif; background: var(--bg); color: var(--text); height: 100vh; display: flex; flex-direction: column; }
    header { display: flex; gap: 10px; align-items: center; padding: 12px 18px; background: var(--panel); border-bottom: 1px solid var(--border); }
    select, input, button { padding: 8px 12px; border-radius: 7px; border: 1px solid #374151; background: #0f172a; color: var(--text); font-size: 13px; }
    button { background: var(--accent); border-color: var(--accent); cursor: pointer; font-weight: 600; }
    .panes { flex: 1; display: grid; grid-template-columns: 1.2fr 1fr; gap: 12px; padding: 14px; overflow: hidden; }
    .pane { background: var(--panel); border: 1px solid var(--border); border-radius: 10px; display: flex; flex-direction: column; overflow: hidden; }
    .pane h2 { margin: 0; padding: 12px 14px; font-size: 14px; border-bottom: 1px solid var(--border); color: var(--muted); text-transform: uppercase; }
    .scroll { flex: 1; overflow-y: auto; padding: 12px 14px; font-size: 13px; }
    .item { padding: 7px 10px; border-radius: 7px; background: #0f172a; border: 1px solid var(--border); margin-bottom: 8px; }
    .chat-form { display: flex; gap: 8px; padding: 12px; border-top: 1px solid var(--border); }
    .chat-form input { flex: 1; }
    .badge { display: inline-block; padding: 2px 7px; border-radius: 999px; font-size: 11px; background: #1e3a8a; color: #bfdbfe; margin-right: 6px; }
    .badge.ok { background: #064e3b; color: #a7f3d0; }
  </style>
</head>
<body>
  <header>
    <strong>AG-UI Live Agent</strong>
    <select id="case-id"></select>
    <button id="run-btn" type="button">Investigate Case</button>
    <span id="status-pill" class="badge">idle</span>
  </header>
  <div class="panes">
    <section class="pane">
      <h2>Investigation Timeline &amp; Tool Calls</h2>
      <div id="timeline-box" class="scroll"></div>
    </section>
    <section class="pane">
      <h2>Case Q&amp;A Chat</h2>
      <div id="chat-box" class="scroll"></div>
      <form id="chat-form" class="chat-form">
        <input id="chat-input" type="text" placeholder="Hỏi về kết quả: hoàn bao nhiêu? ai chịu trách nhiệm? bằng chứng nào?" />
        <button type="submit">Ask</button>
      </form>
    </section>
  </div>
  <script>
    const caseSelect = document.getElementById("case-id");
    const statusPill = document.getElementById("status-pill");
    const timelineBox = document.getElementById("timeline-box");
    const chatBox = document.getElementById("chat-box");
    let threadId = "thread_" + Math.random().toString(36).slice(2, 10);
    let appState = { status: "idle", timeline: [], output: null };

    function addLine(container, label, text, ok = false) {
      const div = document.createElement("div");
      div.className = "item";
      const badge = document.createElement("span");
      badge.className = "badge" + (ok ? " ok" : "");
      badge.textContent = label;
      const span = document.createElement("span");
      span.textContent = text;
      div.appendChild(badge);
      div.appendChild(span);
      container.appendChild(div);
      container.scrollTop = container.scrollHeight;
      return span;
    }

    function applyPatch(state, ops) {
      for (const op of ops || []) {
        if (op.op === "replace" && op.path === "/status") state.status = op.value;
        else if (op.op === "replace" && op.path === "/output") state.output = op.value;
        else if (op.op === "add" && op.path === "/timeline/-") state.timeline.push(op.value);
      }
    }

    async function streamRun(payload) {
      const res = await fetch("/agent", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload)
      });
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buf = "";
      let activeMsgSpan = null;
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        const parts = buf.split("\\n\\n");
        buf = parts.pop() || "";
        for (const chunk of parts) {
          for (const line of chunk.split("\\n")) {
            if (!line.startsWith("data: ")) continue;
            const ev = JSON.parse(line.slice(6));
            if (ev.type === "RUN_STARTED") {
              statusPill.textContent = "running";
            } else if (ev.type === "STATE_SNAPSHOT") {
              appState = ev.snapshot;
              statusPill.textContent = appState.status || "running";
            } else if (ev.type === "STATE_DELTA") {
              applyPatch(appState, ev.delta);
              statusPill.textContent = appState.status || "running";
            } else if (ev.type === "STEP_STARTED") {
              addLine(timelineBox, "STEP START", ev.stepName);
            } else if (ev.type === "STEP_FINISHED") {
              addLine(timelineBox, "STEP DONE", ev.stepName, true);
            } else if (ev.type === "TOOL_CALL_START") {
              addLine(timelineBox, "TOOL", ev.toolCallName + " (" + ev.toolCallId + ")");
            } else if (ev.type === "TOOL_CALL_RESULT") {
              addLine(timelineBox, "EVIDENCE", ev.content, true);
            } else if (ev.type === "TEXT_MESSAGE_START") {
              activeMsgSpan = addLine(chatBox, "AGENT", "");
            } else if (ev.type === "TEXT_MESSAGE_CONTENT" && activeMsgSpan) {
              activeMsgSpan.textContent += ev.delta;
            } else if (ev.type === "RUN_FINISHED") {
              statusPill.textContent = appState.status || "done";
              statusPill.className = "badge ok";
            } else if (ev.type === "RUN_ERROR") {
              statusPill.textContent = "error";
              addLine(chatBox, "ERROR", ev.message);
            }
          }
        }
      }
    }

    fetch("/api/cases").then(r => r.json()).then(cases => {
      cases.slice(0, 40).forEach(cid => {
        const opt = document.createElement("option");
        opt.value = cid;
        opt.textContent = cid;
        caseSelect.appendChild(opt);
      });
    });

    document.getElementById("run-btn").addEventListener("click", async () => {
      const cid = caseSelect.value;
      if (!cid) return;
      timelineBox.textContent = "";
      threadId = "thread_" + cid + "_" + Date.now();
      addLine(chatBox, "USER", "Investigate " + cid);
      await streamRun({
        threadId,
        runId: "run_" + Date.now(),
        state: { case_id: cid },
        messages: [{ id: "m1", role: "user", content: "Investigate " + cid }],
        tools: [],
        context: [],
        forwardedProps: { case_id: cid }
      });
    });

    document.getElementById("chat-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const input = document.getElementById("chat-input");
      const text = input.value.trim();
      if (!text) return;
      input.value = "";
      addLine(chatBox, "USER", text);
      await streamRun({
        threadId,
        runId: "run_" + Date.now(),
        state: appState,
        messages: [{ id: "m_" + Date.now(), role: "user", content: text }],
        tools: [],
        context: [],
        forwardedProps: {}
      });
    });
  </script>
</body>
</html>
"""


class ObservingGateway:
    """Wrapper around ResilientGateway emitting TOOL_CALL_* AG-UI events without leaking raw data."""

    def __init__(
        self,
        inner: ResilientGateway,
        queue: asyncio.Queue[Any],
        message_id: str,
    ) -> None:
        self._inner = inner
        self._queue = queue
        self._message_id = message_id

    async def list_tools(self) -> list[str]:
        return await self._inner.list_tools()

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        tool_call_id = f"tc_{secrets.token_hex(6)}"
        await self._queue.put(
            ToolCallStartEvent(tool_call_id=tool_call_id, tool_call_name=tool_name)
        )
        await self._queue.put(
            ToolCallArgsEvent(
                tool_call_id=tool_call_id,
                delta=json.dumps({"case_id": case_id, **arguments}, ensure_ascii=False),
            )
        )
        try:
            evidence = await self._inner.call(tool_name, case_id=case_id, **arguments)
        finally:
            await self._queue.put(ToolCallEndEvent(tool_call_id=tool_call_id))

        summary = {
            "evidence_ref": evidence.get("evidence_ref"),
            "domain": evidence.get("domain"),
            "found": evidence.get("data", {}).get("found", True),
        }
        await self._queue.put(
            ToolCallResultEvent(
                message_id=self._message_id,
                tool_call_id=tool_call_id,
                content=json.dumps(summary, ensure_ascii=False),
                role="tool",
            )
        )
        return evidence

    async def try_call(self, tool_name: str, *, case_id: str, **arguments: str) -> ToolOutcome:
        try:
            evidence = await self.call(tool_name, case_id=case_id, **arguments)
        except GatewayError as exc:
            return ToolOutcome(False, None, exc.kind, str(exc), exc.idempotency_key)
        return ToolOutcome(True, evidence, None, None, f"obs_{case_id}_{tool_name}")


class ObservingTrace:
    """TraceWriter wrapper writing to a separate trace file and streaming STEP_* + STATE_DELTA."""

    def __init__(self, inner: TraceWriter, queue: asyncio.Queue[Any]) -> None:
        self._inner = inner
        self._queue = queue
        self._active_steps: list[str] = []

    def emit(self, **kwargs: Any) -> dict[str, Any]:
        event = self._inner.emit(**kwargs)
        self._queue.put_nowait(
            StateDeltaEvent(delta=[{"op": "add", "path": "/timeline/-", "value": event}])
        )
        ev_type = event.get("event_type")
        if ev_type == "task_assigned":
            step_name = f"agent:{event.get('target') or event.get('actor')}"
            self._active_steps.append(step_name)
            self._queue.put_nowait(StepStartedEvent(step_name=step_name))
        elif ev_type == "handoff":
            while self._active_steps:
                self._queue.put_nowait(StepFinishedEvent(step_name=self._active_steps.pop(0)))
            step_name = f"handoff:{event.get('target') or 'verifier'}"
            self._active_steps.append(step_name)
            self._queue.put_nowait(StepStartedEvent(step_name=step_name))
        elif ev_type == "verification_completed":
            while self._active_steps:
                self._queue.put_nowait(StepFinishedEvent(step_name=self._active_steps.pop(0)))
        return event


def answer_followup(question: str, output: dict[str, Any]) -> str:
    q = question.lower()
    assessment = output.get("assessment", {})
    fin = output.get("financial_resolution", {})
    parties = output.get("root_cause_analysis", {}).get("responsible_parties", [])
    refs = output.get("evidence_refs", [])
    conflicts = output.get("data_conflicts", [])

    if any(k in q for k in ("hoàn", "refund", "bao nhiêu", "tiền")):
        return (
            f"Ca {output['case_id']} đề xuất hoàn {fin.get('recommended_refund_brl', 0)} BRL "
            f"(trạng thái: {assessment.get('case_status')})."
        )
    if any(k in q for k in ("ai", "trách nhiệm", "responsible", "party")):
        who = ", ".join(
            f"{p.get('party_type')}({p.get('party_id') or '-'})" for p in parties
        ) or "unknown"
        return f"Bên chịu trách nhiệm cho ca {output['case_id']}: {who}."
    if any(k in q for k in ("bằng chứng", "evidence", "ref")):
        return f"Ca {output['case_id']} dựa trên {len(refs)} evidence_refs: {', '.join(refs)}."
    if any(k in q for k in ("mâu thuẫn", "conflict")):
        return (
            f"Có {len(conflicts)} data_conflicts: {json.dumps(conflicts, ensure_ascii=False)}"
            if conflicts
            else f"Ca {output['case_id']} không có data_conflicts."
        )
    return (
        f"Ca {output['case_id']}: primary_issue={assessment.get('primary_issue')}, "
        f"case_status={assessment.get('case_status')}, confidence={assessment.get('confidence')}, "
        f"refund={fin.get('recommended_refund_brl', 0)} BRL."
    )


def _extract_case_id(payload: RunAgentInput) -> str | None:
    if isinstance(payload.forwarded_props, dict):
        cid = payload.forwarded_props.get("case_id")
        if isinstance(cid, str) and CASE_ID_PATTERN.fullmatch(cid):
            return cid
    if isinstance(payload.state, dict):
        cid = payload.state.get("case_id")
        if isinstance(cid, str) and CASE_ID_PATTERN.fullmatch(cid):
            return cid
    for msg in reversed(payload.messages or []):
        content = getattr(msg, "content", "")
        if isinstance(content, str):
            m = re.search(r"\bL3[AB]_[A-Z0-9_]+\b", content)
            if m and CASE_ID_PATTERN.fullmatch(m.group(0)):
                return m.group(0)
    return None


def create_agui_app(
    root: Path | None = None,
    *,
    solver: SolverFn = solve_case,
    gateway_factory: Any = None,
) -> Starlette:
    repo_root = (root or Path.cwd()).resolve()
    thread_outputs: dict[str, dict[str, Any]] = {}
    encoder = EventEncoder()

    async def index(_: Request) -> HTMLResponse:
        return HTMLResponse(AGUI_HTML)

    async def api_cases(_: Request) -> JSONResponse:
        case_set = load_case_set(repo_root)
        return JSONResponse(case_set.case_ids)

    async def agent_endpoint(request: Request) -> StreamingResponse:
        raw = await request.json()
        run_input = RunAgentInput.model_validate(raw)

        async def event_stream() -> AsyncIterator[str]:
            yield encoder.encode(
                RunStartedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id)
            )

            # Follow-up question if thread already has a solved output and no new case requested
            last_msg = run_input.messages[-1].content if run_input.messages else ""
            case_id = _extract_case_id(run_input)
            if run_input.thread_id in thread_outputs and (
                not case_id or case_id == thread_outputs[run_input.thread_id]["case_id"]
                and "investigate" not in str(last_msg).lower()
            ):
                ans = answer_followup(str(last_msg), thread_outputs[run_input.thread_id])
                msg_id = f"msg_{secrets.token_hex(6)}"
                yield encoder.encode(TextMessageStartEvent(message_id=msg_id, role="assistant"))
                yield encoder.encode(TextMessageContentEvent(message_id=msg_id, delta=ans))
                yield encoder.encode(TextMessageEndEvent(message_id=msg_id))
                yield encoder.encode(
                    RunFinishedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id)
                )
                return

            if not case_id:
                yield encoder.encode(
                    RunErrorEvent(message="Missing valid case_id for investigation")
                )
                return

            case_file = (repo_root / "inputs" / f"{case_id}.json").resolve()
            if case_file.parent != (repo_root / "inputs").resolve() or not case_file.is_file():
                yield encoder.encode(RunErrorEvent(message=f"Unknown case_id: {case_id}"))
                return

            case = json.loads(case_file.read_text(encoding="utf-8"))
            contracts = Contracts(repo_root / "contracts" / "schemas")
            agui_trace_path = repo_root / "traces" / "agui-trace.jsonl"
            trace_writer = TraceWriter(agui_trace_path, contracts)

            yield encoder.encode(
                StateSnapshotEvent(
                    snapshot={"status": "running", "case_id": case_id, "timeline": [], "output": None}
                )
            )

            queue: asyncio.Queue[Any] = asyncio.Queue()
            msg_id = f"msg_{secrets.token_hex(6)}"
            obs_trace = ObservingTrace(trace_writer, queue)

            async def _run_solver() -> dict[str, Any]:
                obs_trace.emit(case_id=case_id, event_type="case_received", actor="coordinator")
                if gateway_factory is not None:
                    async with gateway_factory() as inner_gw:
                        resilient = ResilientGateway(inner_gw)
                        obs_gw = ObservingGateway(resilient, queue, msg_id)
                        out = await solver(case, obs_gw, obs_trace)
                else:
                    settings = Settings.load(repo_root)
                    async with connect_gateway(
                        settings.mcp_endpoint, settings.team_api_key, contracts
                    ) as raw_gw:
                        resilient = ResilientGateway(raw_gw)
                        obs_gw = ObservingGateway(resilient, queue, msg_id)
                        out = await solver(case, obs_gw, obs_trace)
                obs_trace.emit(case_id=case_id, event_type="case_finalized", actor="coordinator")
                return out

            task = asyncio.create_task(_run_solver())

            while not task.done() or not queue.empty():
                if not queue.empty():
                    ev = queue.get_nowait()
                    yield encoder.encode(ev)
                else:
                    await asyncio.sleep(0.01)

            try:
                output = await task
            except Exception as exc:
                yield encoder.encode(RunErrorEvent(message=f"{type(exc).__name__}: {exc}"))
                return

            thread_outputs[run_input.thread_id] = output
            yield encoder.encode(
                StateDeltaEvent(
                    delta=[
                        {"op": "replace", "path": "/output", "value": output},
                        {"op": "replace", "path": "/status", "value": "done"},
                    ]
                )
            )
            summary = answer_followup("summary", output)
            yield encoder.encode(TextMessageStartEvent(message_id=msg_id, role="assistant"))
            yield encoder.encode(TextMessageContentEvent(message_id=msg_id, delta=summary))
            yield encoder.encode(TextMessageEndEvent(message_id=msg_id))
            yield encoder.encode(
                RunFinishedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id)
            )

        return StreamingResponse(event_stream(), media_type="text/event-stream")

    return Starlette(
        routes=[
            Route("/", index),
            Route("/api/cases", api_cases),
            Route("/agent", agent_endpoint, methods=["POST"]),
        ]
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(create_agui_app(), host="127.0.0.1", port=8786)
