"""Tests for Bonus 2 AG-UI SSE ordering, JSON Patch state, follow-up chat and error handling."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from starlette.testclient import TestClient

from advanced.ag_ui.app import create_agui_app


class _FakeEvidenceSource:
    async def list_tools(self) -> list[str]:
        return ["get_order", "get_order_items", "get_payments", "get_shipment", "get_refunds", "get_policy"]

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        oid = arguments.get("order_id", "ord_1")
        if tool_name == "get_order":
            return {
                "schema_version": "day24-mcp-evidence-v1",
                "evidence_ref": "ev_MOCK_order_00000000000000001",
                "result_hash": "sha256:" + "a" * 64,
                "domain": "order",
                "data": {"order_id": oid, "customer_id": "cust_1", "order_status": "canceled"},
            }
        if tool_name == "get_order_items":
            return {
                "schema_version": "day24-mcp-evidence-v1",
                "evidence_ref": "ev_MOCK_items_00000000000000001",
                "result_hash": "sha256:" + "b" * 64,
                "domain": "item",
                "data": {"order_id": oid, "found": True, "items": []},
            }
        if tool_name == "get_payments":
            return {
                "schema_version": "day24-mcp-evidence-v1",
                "evidence_ref": "ev_MOCK_payments_00000000000001",
                "result_hash": "sha256:" + "c" * 64,
                "domain": "payment",
                "data": {
                    "order_id": oid,
                    "found": True,
                    "payments": [{"payment_reference": "pay_1", "payment_value": 56.47, "status": "captured"}],
                },
            }
        if tool_name == "get_shipment":
            return {
                "schema_version": "day24-mcp-evidence-v1",
                "evidence_ref": "ev_MOCK_shipment_00000000000001",
                "result_hash": "sha256:" + "d" * 64,
                "domain": "shipment",
                "data": {"order_id": oid, "found": False},
            }
        if tool_name == "get_refunds":
            return {
                "schema_version": "day24-mcp-evidence-v1",
                "evidence_ref": "ev_MOCK_refunds_000000000000001",
                "result_hash": "sha256:" + "e" * 64,
                "domain": "refund",
                "data": {"order_id": oid, "found": True, "refunds": []},
            }
        return {
            "schema_version": "day24-mcp-evidence-v1",
            "evidence_ref": "ev_MOCK_policy_0000000000000001",
            "result_hash": "sha256:" + "f" * 64,
            "domain": "policy",
            "data": {"topic": arguments.get("topic", "refund")},
        }


@asynccontextmanager
async def _fake_factory():
    yield _FakeEvidenceSource()


def _parse_sse(text: str) -> list[dict[str, Any]]:
    events = []
    for line in text.splitlines():
        if line.startswith("data: "):
            events.append(json.loads(line[6:]))
    return events


def _seed_case_root(tmp_path: Path) -> Path:
    import shutil

    repo_root = Path(__file__).resolve().parents[2]
    shutil.copytree(repo_root / "contracts", tmp_path / "contracts")
    (tmp_path / "inputs").mkdir()
    case = {
        "case_id": "L3A_MOCK_001",
        "channel": "email",
        "received_at": "2018-07-21T10:32:58Z",
        "customer_id": "cust_1",
        "referenced_order_ids": ["ord_1"],
        "customer_message": "My order ord_1 was canceled but I was still charged R$ 56.47.",
    }
    (tmp_path / "inputs" / "L3A_MOCK_001.json").write_text(json.dumps(case), encoding="utf-8")
    (tmp_path / "case-set.json").write_text(
        json.dumps({"variant": "l3a", "dataset": "olist-v2", "case_ids": ["L3A_MOCK_001"]}),
        encoding="utf-8",
    )
    return tmp_path


def test_agui_sse_ordering_patch_and_followup(tmp_path: Path) -> None:
    root = _seed_case_root(tmp_path)
    app = create_agui_app(root, gateway_factory=_fake_factory)
    client = TestClient(app)

    res = client.post(
        "/agent",
        json={
            "threadId": "th_1",
            "runId": "run_1",
            "state": {"case_id": "L3A_MOCK_001"},
            "messages": [{"id": "m1", "role": "user", "content": "Investigate L3A_MOCK_001"}],
            "tools": [],
            "context": [],
            "forwardedProps": {"case_id": "L3A_MOCK_001"},
        },
    )
    assert res.status_code == 200
    events = _parse_sse(res.text)
    assert events[0]["type"] == "RUN_STARTED"
    assert events[-1]["type"] == "RUN_FINISHED"

    # Check tool call pairing
    tool_events: dict[str, list[str]] = {}
    for ev in events:
        if ev["type"].startswith("TOOL_CALL_"):
            tool_events.setdefault(ev["toolCallId"], []).append(ev["type"])
    assert tool_events
    for seq in tool_events.values():
        assert seq == ["TOOL_CALL_START", "TOOL_CALL_ARGS", "TOOL_CALL_END", "TOOL_CALL_RESULT"]

    # Check step pairing
    open_steps: list[str] = []
    for ev in events:
        if ev["type"] == "STEP_STARTED":
            open_steps.append(ev["stepName"])
        elif ev["type"] == "STEP_FINISHED":
            assert ev["stepName"] in open_steps
            open_steps.remove(ev["stepName"])
    assert not open_steps

    # Apply snapshot + deltas
    state: dict[str, Any] = {}
    for ev in events:
        if ev["type"] == "STATE_SNAPSHOT":
            state = ev["snapshot"]
        elif ev["type"] == "STATE_DELTA":
            for op in ev["delta"]:
                if op["op"] == "replace" and op["path"] == "/output":
                    state["output"] = op["value"]
                elif op["op"] == "replace" and op["path"] == "/status":
                    state["status"] = op["value"]
                elif op["op"] == "add" and op["path"] == "/timeline/-":
                    state["timeline"].append(op["value"])

    assert state["status"] == "done"
    assert state["output"]["case_id"] == "L3A_MOCK_001"
    ev_types = {e["event_type"] for e in state["timeline"]}
    assert {
        "case_received",
        "task_assigned",
        "handoff",
        "verification_completed",
        "case_finalized",
    }.issubset(ev_types)

    # Follow-up question in same threadId
    res2 = client.post(
        "/agent",
        json={
            "threadId": "th_1",
            "runId": "run_2",
            "state": state,
            "messages": [{"id": "m2", "role": "user", "content": "Hoàn bao nhiêu tiền?"}],
            "tools": [],
            "context": [],
            "forwardedProps": {},
        },
    )
    events2 = _parse_sse(res2.text)
    assert events2[0]["type"] == "RUN_STARTED"
    assert events2[-1]["type"] == "RUN_FINISHED"
    content = "".join(
        ev["delta"] for ev in events2 if ev["type"] == "TEXT_MESSAGE_CONTENT"
    )
    assert "56.47" in content


def test_agui_solver_error_emits_run_error(tmp_path: Path) -> None:
    root = _seed_case_root(tmp_path)

    async def broken_solver(case: dict[str, Any], gateway: Any, trace: Any) -> dict[str, Any]:
        raise NotImplementedError("solver not ready")

    app = create_agui_app(root, solver=broken_solver, gateway_factory=_fake_factory)
    client = TestClient(app)

    res = client.post(
        "/agent",
        json={
            "threadId": "th_err",
            "runId": "run_err",
            "state": {"case_id": "L3A_MOCK_001"},
            "messages": [{"id": "m1", "role": "user", "content": "Investigate L3A_MOCK_001"}],
            "tools": [],
            "context": [],
            "forwardedProps": {"case_id": "L3A_MOCK_001"},
        },
    )
    events = _parse_sse(res.text)
    assert events[0]["type"] == "RUN_STARTED"
    assert events[-1]["type"] == "RUN_ERROR"
    assert "NotImplementedError" in events[-1]["message"]
