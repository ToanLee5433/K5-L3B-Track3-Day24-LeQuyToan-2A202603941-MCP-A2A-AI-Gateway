"""MCP Apps server (`case-review`) for human review of Day 24 agent outputs."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.server.apps import Apps
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent

from student_agent.cases import CASE_ID_PATTERN

REVIEW_URI = "ui://case-review/review.html"
REASON_CODE_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{2,79}$")
HTML_PATH = Path(__file__).with_name("review.html")


def _validate_case_id(case_id: str) -> str:
    if not isinstance(case_id, str) or not CASE_ID_PATTERN.fullmatch(case_id):
        raise ValueError(f"Invalid case_id: {case_id!r}")
    return case_id


def _validate_reason_code(reason_code: str) -> str:
    if not isinstance(reason_code, str) or not REASON_CODE_PATTERN.fullmatch(reason_code):
        raise ValueError(f"Invalid reason_code: {reason_code!r}")
    return reason_code


def create_server(root: Path | None = None) -> MCPServer:
    repo_root = (root or Path.cwd()).resolve()
    outputs_dir = repo_root / "outputs"
    trace_path = repo_root / "traces" / "trace.jsonl"
    flags_path = repo_root / "review" / "flags.jsonl"

    def _load_trace_events(case_id: str) -> list[dict[str, Any]]:
        if not trace_path.is_file():
            return []
        events: list[dict[str, Any]] = []
        with trace_path.open("r", encoding="utf-8") as handle:
            for line in handle:
                raw = line.strip()
                if not raw:
                    continue
                ev = json.loads(raw)
                if ev.get("case_id") == case_id:
                    events.append(ev)
        return events

    def _load_flags() -> list[dict[str, Any]]:
        if not flags_path.is_file():
            return []
        records: list[dict[str, Any]] = []
        with flags_path.open("r", encoding="utf-8") as handle:
            for line in handle:
                raw = line.strip()
                if raw:
                    records.append(json.loads(raw))
        return records

    apps = Apps()
    apps.add_html_resource(
        REVIEW_URI,
        HTML_PATH.read_text(encoding="utf-8"),
        name="case_review_ui",
        title="Case Review UI",
        description="Interactive MCP Apps UI for reviewing Day 24 case outputs and traces.",
    )

    @apps.tool(resource_uri=REVIEW_URI)
    def review_case(case_id: str) -> CallToolResult:
        """Review a solved case output together with its trace timeline and evidence linkage."""
        cid = _validate_case_id(case_id)
        output_file = (outputs_dir / f"{cid}.json").resolve()
        if output_file.parent != outputs_dir.resolve() or not output_file.is_file():
            raise FileNotFoundError(f"Case output not found: {cid}")
        output = json.loads(output_file.read_text(encoding="utf-8"))
        events = _load_trace_events(cid)

        consumed_map: dict[str, list[str]] = {}
        timeline: list[dict[str, Any]] = []
        for ev in events:
            timeline.append(
                {
                    "actor": ev.get("actor"),
                    "event_type": ev.get("event_type"),
                    "decision_code": ev.get("decision_code"),
                    "occurred_at": ev.get("occurred_at"),
                }
            )
            if ev.get("event_type") == "tool_result_consumed":
                actor = str(ev.get("actor", "unknown"))
                for ref in ev.get("evidence_refs") or []:
                    consumed_map.setdefault(ref, [])
                    if actor not in consumed_map[ref]:
                        consumed_map[ref].append(actor)

        evidence_linkage = [
            {
                "evidence_ref": ref,
                "consumed_by": ", ".join(consumed_map[ref])
                if ref in consumed_map
                else "không liên kết",
            }
            for ref in (output.get("evidence_refs") or [])
        ]

        structured = {
            "case_id": cid,
            "assessment": output.get("assessment"),
            "financial_resolution": output.get("financial_resolution"),
            "responsible_parties": output.get("root_cause_analysis", {}).get(
                "responsible_parties", []
            ),
            "data_conflicts": output.get("data_conflicts", []),
            "timeline": timeline,
            "evidence_refs": evidence_linkage,
        }
        assessment = output.get("assessment", {})
        refund = output.get("financial_resolution", {}).get("recommended_refund_brl", 0)
        summary_text = (
            f"Case {cid}: {assessment.get('primary_issue')} "
            f"(status={assessment.get('case_status')}, "
            f"confidence={assessment.get('confidence')}, refund={refund} BRL, "
            f"evidence_refs={len(evidence_linkage)})"
        )
        return CallToolResult(
            content=[TextContent(type="text", text=summary_text)],
            structuredContent=structured,
        )

    @apps.tool(resource_uri=REVIEW_URI, visibility=["app"])
    def flag_case(case_id: str, reason_code: str) -> CallToolResult:
        """Flag a case for human follow-up (UI-only, idempotent on (case_id, reason_code))."""
        cid = _validate_case_id(case_id)
        code = _validate_reason_code(reason_code)
        flags_path.parent.mkdir(parents=True, exist_ok=True)
        existing = _load_flags()
        for rec in existing:
            if rec.get("case_id") == cid and rec.get("reason_code") == code:
                return CallToolResult(
                    content=[
                        TextContent(
                            type="text",
                            text=f"Already flagged {cid} with {code} (idempotent).",
                        )
                    ],
                    structuredContent={"flagged": True, "duplicate": True, "record": rec},
                )
        record = {
            "case_id": cid,
            "reason_code": code,
            "flagged_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
        with flags_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        return CallToolResult(
            content=[TextContent(type="text", text=f"Flagged {cid} with {code}.")],
            structuredContent={"flagged": True, "duplicate": False, "record": record},
        )

    server = MCPServer("case-review", extensions=[apps])

    @server.tool()
    def list_cases() -> list[dict[str, Any]]:
        """List available solved cases in outputs/ with summary status."""
        if not outputs_dir.is_dir():
            return []
        items: list[dict[str, Any]] = []
        for p in sorted(outputs_dir.glob("*.json")):
            data = json.loads(p.read_text(encoding="utf-8"))
            assessment = data.get("assessment", {})
            items.append(
                {
                    "case_id": data.get("case_id", p.stem),
                    "primary_issue": assessment.get("primary_issue"),
                    "case_status": assessment.get("case_status"),
                    "confidence": assessment.get("confidence"),
                    "recommended_refund_brl": data.get("financial_resolution", {}).get(
                        "recommended_refund_brl", 0
                    ),
                }
            )
        return items

    @server.tool()
    def list_flagged() -> list[dict[str, Any]]:
        """List all cases flagged by human operators in review/flags.jsonl."""
        return _load_flags()

    return server
