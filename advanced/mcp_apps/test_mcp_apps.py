"""In-process MCP Client tests for the Day 24 Bonus MCP Apps `case-review` server."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from mcp import Client
from mcp.shared.exceptions import MCPError

from advanced.mcp_apps.server import REVIEW_URI, create_server


def _seed_workspace(tmp_path: Path) -> Path:
    outputs = tmp_path / "outputs"
    traces = tmp_path / "traces"
    outputs.mkdir()
    traces.mkdir()

    sample_output = {
        "schema_version": "day24-l3a-output-v2",
        "case_id": "L3A_MOCK_001",
        "assessment": {
            "primary_issue": "canceled_order_paid",
            "case_status": "action_required",
            "confidence": 0.97,
        },
        "affected_entities": {
            "order_ids": ["ord_1"],
            "item_ids": [],
            "seller_ids": [],
            "payment_references": ["pay_1"],
            "shipment_ids": [],
        },
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": "CANCELED_ORDER_PAID", "rank": 1}],
            "responsible_parties": [{"party_type": "platform", "party_id": None}],
        },
        "evidence_refs": ["ev_linked_00000000000000000001", "ev_unlinked_0000000000000000002"],
        "data_conflicts": [],
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": 56.47,
            "refund_lines": [
                {"reason_code": "FULL_REFUND", "amount_brl": 56.47, "entity_id": "ord_1"}
            ],
        },
        "resolution_actions": ["ISSUE_FULL_REFUND"],
    }
    (outputs / "L3A_MOCK_001.json").write_text(json.dumps(sample_output), encoding="utf-8")

    trace_events = [
        {
            "schema_version": "day24-trace-event-v1",
            "event_id": "evt_00000000000001",
            "case_id": "L3A_MOCK_001",
            "event_type": "case_received",
            "occurred_at": "2026-12-10T00:00:00Z",
            "actor": "coordinator",
        },
        {
            "schema_version": "day24-trace-event-v1",
            "event_id": "evt_00000000000002",
            "case_id": "L3A_MOCK_001",
            "event_type": "tool_result_consumed",
            "occurred_at": "2026-12-10T00:00:01Z",
            "actor": "payment_agent",
            "tool_name": "get_payments",
            "evidence_refs": ["ev_linked_00000000000000000001"],
        },
    ]
    (traces / "trace.jsonl").write_text(
        "\n".join(json.dumps(e) for e in trace_events) + "\n", encoding="utf-8"
    )
    return tmp_path


def test_mcp_apps_review_and_flag(tmp_path: Path) -> None:
    asyncio.run(_run_mcp_apps_review_and_flag(tmp_path))


async def _run_mcp_apps_review_and_flag(tmp_path: Path) -> None:
    root = _seed_workspace(tmp_path)
    server = create_server(root)

    async with Client(server) as client:
        tools_res = await client.list_tools()
        tools = {t.name: t for t in tools_res.tools}
        assert "review_case" in tools
        assert "flag_case" in tools
        assert "list_cases" in tools
        assert "list_flagged" in tools

        review_meta = tools["review_case"].meta or {}
        assert review_meta["ui"]["resourceUri"] == REVIEW_URI

        flag_meta = tools["flag_case"].meta or {}
        assert flag_meta["ui"]["visibility"] == ["app"]

        res = await client.read_resource(REVIEW_URI)
        assert res.contents[0].mime_type == "text/html;profile=mcp-app"
        assert "ui/initialize" in res.contents[0].text

        reviewed = await client.call_tool("review_case", {"case_id": "L3A_MOCK_001"})
        sc = reviewed.structured_content
        assert sc["case_id"] == "L3A_MOCK_001"
        linkage = {item["evidence_ref"]: item["consumed_by"] for item in sc["evidence_refs"]}
        assert linkage["ev_linked_00000000000000000001"] == "payment_agent"
        assert linkage["ev_unlinked_0000000000000000002"] == "không liên kết"

        bad = await client.call_tool("review_case", {"case_id": "../secrets"})
        assert bad.is_error

        # Idempotent flag_case
        await client.call_tool(
            "flag_case", {"case_id": "L3A_MOCK_001", "reason_code": "HIGH_REFUND_CHECK"}
        )
        await client.call_tool(
            "flag_case", {"case_id": "L3A_MOCK_001", "reason_code": "HIGH_REFUND_CHECK"}
        )
        flagged = await client.call_tool("list_flagged", {})
        flags = flagged.structured_content["result"]
        assert len(flags) == 1
        assert flags[0]["case_id"] == "L3A_MOCK_001"
        assert flags[0]["reason_code"] == "HIGH_REFUND_CHECK"
