"""Multi-agent specialists and verifier for Day 24 e-commerce investigation."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .resilience import ResilientGateway
from .trace import TraceWriter


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    normalized = value.strip().replace("Z", "+00:00").replace(" ", "T")
    dt = datetime.fromisoformat(normalized)
    return dt.replace(tzinfo=None) if dt.tzinfo is not None else dt


def _parse_date(value: str | None) -> str | None:
    if not value:
        return None
    return value.strip()[:10]


def _classify_intent(message: str) -> str:
    text = message.lower()
    if any(
        k in text for k in ("twice", "more than one charge", "double charge", "several payments")
    ):
        return "duplicate_or_split"
    if any(k in text for k in ("more than the price", "does not match", "wrong with the payment")):
        return "payment_check"
    if any(k in text for k in ("out of stock", "unavailable")):
        return "unavailable_paid"
    if any(k in text for k in ("canceled", "cancelled")):
        return "canceled_or_refund"
    if any(k in text for k in ("late", "promised date", "never received")):
        return "delivery_check"
    return "general"


@dataclass
class EvidenceBundle:
    case_id: str
    order_id: str
    customer_id: str
    received_at: str
    customer_message: str
    intent: str
    order: dict[str, Any] | None = None
    items: list[dict[str, Any]] = field(default_factory=list)
    payments: list[dict[str, Any]] = field(default_factory=list)
    shipment: dict[str, Any] | None = None
    refunds: list[dict[str, Any]] = field(default_factory=list)
    policies: dict[str, dict[str, Any]] = field(default_factory=dict)
    refs_by_domain: dict[str, str] = field(default_factory=dict)
    policy_refs: dict[str, str] = field(default_factory=dict)
    found_flags: dict[str, bool] = field(default_factory=dict)

    def record_tool(
        self,
        trace: TraceWriter,
        actor: str,
        tool_name: str,
        domain_key: str,
        outcome_data: dict[str, Any],
        *,
        is_policy: bool = False,
    ) -> dict[str, Any]:
        ref = outcome_data["evidence_ref"]
        data = outcome_data.get("data", {})
        if is_policy:
            self.policy_refs[domain_key] = ref
            self.policies[domain_key] = data
        else:
            self.refs_by_domain[domain_key] = ref
            self.found_flags[domain_key] = bool(data.get("found", True))
        trace.emit(
            case_id=self.case_id,
            event_type="tool_result_consumed",
            actor=actor,
            tool_name=tool_name,
            evidence_refs=[ref],
            attributes={"found": bool(data.get("found", True))},
        )
        return data


class OrderAgent:
    name = "order_agent"

    async def run(
        self, bundle: EvidenceBundle, gateway: ResilientGateway, trace: TraceWriter
    ) -> None:
        order_res, items_res = await asyncio.gather(
            gateway.call("get_order", case_id=bundle.case_id, order_id=bundle.order_id),
            gateway.call("get_order_items", case_id=bundle.case_id, order_id=bundle.order_id),
        )
        order_data = bundle.record_tool(trace, self.name, "get_order", "order", order_res)
        items_data = bundle.record_tool(trace, self.name, "get_order_items", "item", items_res)
        bundle.order = order_data if order_data.get("found", True) else None
        bundle.items = items_data.get("items", []) if items_data.get("found", True) else []


class PaymentAgent:
    name = "payment_agent"

    async def run(
        self, bundle: EvidenceBundle, gateway: ResilientGateway, trace: TraceWriter
    ) -> None:
        pay_res = await gateway.call(
            "get_payments", case_id=bundle.case_id, order_id=bundle.order_id
        )
        pay_data = bundle.record_tool(trace, self.name, "get_payments", "payment", pay_res)
        bundle.payments = pay_data.get("payments", []) if pay_data.get("found", True) else []


class ShipmentAgent:
    name = "shipment_agent"

    async def run(
        self, bundle: EvidenceBundle, gateway: ResilientGateway, trace: TraceWriter
    ) -> None:
        ship_res = await gateway.call(
            "get_shipment", case_id=bundle.case_id, order_id=bundle.order_id
        )
        ship_data = bundle.record_tool(trace, self.name, "get_shipment", "shipment", ship_res)
        bundle.shipment = ship_data if ship_data.get("found", True) else None


class RefundAgent:
    name = "refund_agent"

    async def run(
        self, bundle: EvidenceBundle, gateway: ResilientGateway, trace: TraceWriter
    ) -> None:
        ref_res = await gateway.call(
            "get_refunds", case_id=bundle.case_id, order_id=bundle.order_id
        )
        ref_data = bundle.record_tool(trace, self.name, "get_refunds", "refund", ref_res)
        bundle.refunds = ref_data.get("refunds", []) if ref_data.get("found", True) else []


class PolicyAgent:
    name = "policy_agent"

    async def fetch(
        self, bundle: EvidenceBundle, topic: str, gateway: ResilientGateway, trace: TraceWriter
    ) -> dict[str, Any]:
        if topic in bundle.policies:
            return bundle.policies[topic]
        res = await gateway.call("get_policy", case_id=bundle.case_id, topic=topic)
        data = bundle.record_tool(
            trace, self.name, "get_policy", topic, res, is_policy=True
        )
        trace.emit(
            case_id=bundle.case_id,
            event_type="policy_decided",
            actor=self.name,
            decision_code=f"POLICY_{topic.upper()}",
            evidence_refs=[bundle.policy_refs[topic]],
        )
        return data


class VerifierAgent:
    name = "verifier"

    def _detect_conflicts(self, bundle: EvidenceBundle) -> list[dict[str, Any]]:
        if not bundle.order or not bundle.shipment:
            return []
        conflicts: list[dict[str, Any]] = []
        pairs = [
            (
                "delivered_at",
                bundle.order.get("order_delivered_customer_date"),
                bundle.shipment.get("delivered_at"),
            ),
            (
                "estimated_delivery_date",
                bundle.order.get("order_estimated_delivery_date"),
                bundle.shipment.get("estimated_delivery_date"),
            ),
            (
                "handed_to_carrier_at",
                bundle.order.get("order_delivered_carrier_date"),
                bundle.shipment.get("handed_to_carrier_at"),
            ),
        ]
        for field_name, order_val, ship_val in pairs:
            if order_val and ship_val and str(order_val).strip() != str(ship_val).strip():
                conflicts.append(
                    {
                        "field": field_name,
                        "sources": ["order", "shipment"],
                        "selected_source": "shipment",
                        "resolution_code": "AUTHORITATIVE_CARRIER_TRACKING",
                    }
                )
        return conflicts

    async def verify_and_build(
        self,
        bundle: EvidenceBundle,
        policy_agent: PolicyAgent,
        gateway: ResilientGateway,
        trace: TraceWriter,
    ) -> dict[str, Any]:
        conflicts = self._detect_conflicts(bundle)
        if conflicts:
            await policy_agent.fetch(bundle, "data_sources", gateway, trace)

        # Missing order -> insufficient_evidence
        if bundle.order is None:
            used_refs = [
                bundle.refs_by_domain[d]
                for d in ("order", "item", "payment", "shipment", "refund")
                if d in bundle.refs_by_domain
            ]
            return self._build_output(
                bundle=bundle,
                primary_issue="insufficient_evidence",
                case_status="needs_investigation",
                confidence=0.92,
                cause_code="ORDER_RECORD_NOT_FOUND",
                responsible_parties=[{"party_type": "unknown", "party_id": None}],
                recommended_refund_brl=0.0,
                refund_lines=[],
                resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
                conflicts=conflicts,
                used_refs=used_refs,
                claim_verdict="insufficient_evidence",
            )

        order_status = str(bundle.order.get("order_status", "")).lower()
        captured = [p for p in bundle.payments if p.get("status") == "captured"]
        captured_total = round(sum(float(p.get("payment_value", 0.0)) for p in captured), 2)
        items_total = round(
            sum(
                float(i.get("price", 0.0)) + float(i.get("freight_value", 0.0))
                for i in bundle.items
            ),
            2,
        )
        freight_total = round(sum(float(i.get("freight_value", 0.0)) for i in bundle.items), 2)

        # 1. Check refunds first for canceled/unavailable or explicit refund claims
        if bundle.refunds:
            failed_refs = [r for r in bundle.refunds if r.get("status") == "failed"]
            pending_refs = [r for r in bundle.refunds if r.get("status") == "pending"]
            completed_refs = [r for r in bundle.refunds if r.get("status") == "completed"]
            if failed_refs:
                await policy_agent.fetch(bundle, "refund_sla", gateway, trace)
                amount = round(sum(float(r.get("amount", 0.0)) for r in failed_refs), 2)
                lines = [
                    {
                        "reason_code": "FAILED_REFUND_REISSUE",
                        "amount_brl": round(float(r.get("amount", 0.0)), 2),
                        "entity_id": r.get("payment_reference") or bundle.order_id,
                    }
                    for r in failed_refs
                ]
                return self._build_output(
                    bundle=bundle,
                    primary_issue="refund_failed",
                    case_status="action_required",
                    confidence=0.96,
                    cause_code="PAYMENT_PROVIDER_REFUND_FAILED",
                    responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
                    recommended_refund_brl=amount,
                    refund_lines=lines,
                    resolution_actions=["REISSUE_FAILED_REFUND"],
                    conflicts=conflicts,
                    used_refs=self._select_refs(
                        bundle, ["order", "payment", "refund"], ["refund_sla"]
                    ),
                    claim_verdict="supported",
                )
            if pending_refs:
                await policy_agent.fetch(bundle, "refund_sla", gateway, trace)
                recv_dt = _parse_ts(bundle.received_at)
                exp_dt = _parse_ts(pending_refs[0].get("expected_by"))
                overdue = bool(recv_dt and exp_dt and recv_dt > exp_dt)
                if overdue:
                    amount = round(sum(float(r.get("amount", 0.0)) for r in pending_refs), 2)
                    lines = [
                        {
                            "reason_code": "REFUND_SLA_BREACHED",
                            "amount_brl": round(float(r.get("amount", 0.0)), 2),
                            "entity_id": r.get("payment_reference") or bundle.order_id,
                        }
                        for r in pending_refs
                    ]
                    return self._build_output(
                        bundle=bundle,
                        primary_issue="refund_pending",
                        case_status="action_required",
                        confidence=0.93,
                        cause_code="REFUND_PENDING_SLA_EXCEEDED",
                        responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
                        recommended_refund_brl=amount,
                        refund_lines=lines,
                        resolution_actions=["EXPEDITE_PENDING_REFUND"],
                        conflicts=conflicts,
                        used_refs=self._select_refs(
                            bundle, ["order", "payment", "refund"], ["refund_sla"]
                        ),
                        claim_verdict="supported",
                    )
                return self._build_output(
                    bundle=bundle,
                    primary_issue="refund_pending",
                    case_status="no_action",
                    confidence=0.95,
                    cause_code="REFUND_PENDING_WITHIN_SLA",
                    responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
                    recommended_refund_brl=0.0,
                    refund_lines=[],
                    resolution_actions=["INFORM_CUSTOMER_REFUND_EXPECTED_DATE"],
                    conflicts=conflicts,
                    used_refs=self._select_refs(
                        bundle, ["order", "payment", "refund"], ["refund_sla"]
                    ),
                    claim_verdict="partially_supported",
                )
            if completed_refs and order_status in ("canceled", "unavailable"):
                await policy_agent.fetch(bundle, "refund", gateway, trace)
                return self._build_output(
                    bundle=bundle,
                    primary_issue="unsupported_claim",
                    case_status="no_action",
                    confidence=0.94,
                    cause_code="REFUND_ALREADY_COMPLETED",
                    responsible_parties=[
                        {"party_type": "customer", "party_id": bundle.customer_id}
                    ],
                    recommended_refund_brl=0.0,
                    refund_lines=[],
                    resolution_actions=["DENY_CLAIM_REFUND_ALREADY_COMPLETED"],
                    conflicts=conflicts,
                    used_refs=self._select_refs(
                        bundle, ["order", "payment", "refund"], ["refund"]
                    ),
                    claim_verdict="unsupported",
                )

        # 2. Canceled or unavailable order paid without refund
        if order_status == "canceled" and captured_total > 0:
            await policy_agent.fetch(bundle, "refund", gateway, trace)
            return self._build_output(
                bundle=bundle,
                primary_issue="canceled_order_paid",
                case_status="action_required",
                confidence=0.97,
                cause_code="CANCELED_ORDER_CHARGED_WITHOUT_REFUND",
                responsible_parties=[{"party_type": "platform", "party_id": None}],
                recommended_refund_brl=captured_total,
                refund_lines=[
                    {
                        "reason_code": "CANCELED_ORDER_FULL_REFUND",
                        "amount_brl": captured_total,
                        "entity_id": bundle.order_id,
                    }
                ],
                resolution_actions=["ISSUE_FULL_REFUND"],
                conflicts=conflicts,
                used_refs=self._select_refs(
                    bundle, ["order", "payment", "refund"], ["refund"]
                ),
                claim_verdict="supported",
            )

        if order_status == "unavailable" and captured_total > 0:
            await policy_agent.fetch(bundle, "refund", gateway, trace)
            return self._build_output(
                bundle=bundle,
                primary_issue="unavailable_order_paid",
                case_status="action_required",
                confidence=0.97,
                cause_code="UNAVAILABLE_ORDER_CHARGED_WITHOUT_REFUND",
                responsible_parties=[{"party_type": "platform", "party_id": None}],
                recommended_refund_brl=captured_total,
                refund_lines=[
                    {
                        "reason_code": "UNAVAILABLE_ORDER_FULL_REFUND",
                        "amount_brl": captured_total,
                        "entity_id": bundle.order_id,
                    }
                ],
                resolution_actions=["ISSUE_FULL_REFUND"],
                conflicts=conflicts,
                used_refs=self._select_refs(
                    bundle, ["order", "item", "payment", "refund"], ["refund"]
                ),
                claim_verdict="supported",
            )

        # 3. Payment checks: duplicate_charge, payment_mismatch, valid_split_payment
        dup_groups: dict[tuple[str, float], list[dict[str, Any]]] = {}
        for p in captured:
            auth = str(p.get("authorization_id") or "")
            val = round(float(p.get("payment_value", 0.0)), 2)
            dup_groups.setdefault((auth, val), []).append(p)
        duplicates = [grp for grp in dup_groups.values() if len(grp) > 1]

        if duplicates:
            await policy_agent.fetch(bundle, "payments", gateway, trace)
            extra_lines = []
            extra_total = 0.0
            for grp in duplicates:
                for extra in grp[1:]:
                    val = round(float(extra.get("payment_value", 0.0)), 2)
                    extra_total = round(extra_total + val, 2)
                    extra_lines.append(
                        {
                            "reason_code": "DUPLICATE_CAPTURE_REFUND",
                            "amount_brl": val,
                            "entity_id": extra.get("payment_reference") or bundle.order_id,
                        }
                    )
            return self._build_output(
                bundle=bundle,
                primary_issue="duplicate_charge",
                case_status="action_required",
                confidence=0.97,
                cause_code="DUPLICATE_PAYMENT_CAPTURE",
                responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
                recommended_refund_brl=extra_total,
                refund_lines=extra_lines,
                resolution_actions=["REFUND_DUPLICATE_CAPTURE"],
                conflicts=conflicts,
                used_refs=self._select_refs(
                    bundle, ["order", "item", "payment", "refund"], ["payments"]
                ),
                claim_verdict="supported",
            )

        if bundle.items and abs(captured_total - items_total) > 0.01:
            await policy_agent.fetch(bundle, "payments", gateway, trace)
            if captured_total > items_total + 0.01:
                diff = round(captured_total - items_total, 2)
                return self._build_output(
                    bundle=bundle,
                    primary_issue="payment_mismatch",
                    case_status="action_required",
                    confidence=0.96,
                    cause_code="PAYMENT_OVERCHARGE_EXCEEDS_ORDER_TOTAL",
                    responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
                    recommended_refund_brl=diff,
                    refund_lines=[
                        {
                            "reason_code": "OVERCHARGE_DIFFERENCE_REFUND",
                            "amount_brl": diff,
                            "entity_id": bundle.order_id,
                        }
                    ],
                    resolution_actions=["REFUND_OVERCHARGE_DIFFERENCE"],
                    conflicts=conflicts,
                    used_refs=self._select_refs(
                        bundle, ["order", "item", "payment", "refund"], ["payments"]
                    ),
                    claim_verdict="supported",
                )
            return self._build_output(
                bundle=bundle,
                primary_issue="payment_mismatch",
                case_status="needs_investigation",
                confidence=0.9,
                cause_code="PAYMENT_UNDERCHARGE_MISMATCH",
                responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
                recommended_refund_brl=0.0,
                refund_lines=[],
                resolution_actions=["INVESTIGATE_PAYMENT_MISMATCH"],
                conflicts=conflicts,
                used_refs=self._select_refs(
                    bundle, ["order", "item", "payment"], ["payments"]
                ),
                claim_verdict="partially_supported",
            )

        if bundle.intent in ("duplicate_or_split", "payment_check") and len(captured) >= 2:
            await policy_agent.fetch(bundle, "payments", gateway, trace)
            return self._build_output(
                bundle=bundle,
                primary_issue="valid_split_payment",
                case_status="no_action",
                confidence=0.96,
                cause_code="VALID_SPLIT_PAYMENT_MATCHES_TOTAL",
                responsible_parties=[{"party_type": "customer", "party_id": bundle.customer_id}],
                recommended_refund_brl=0.0,
                refund_lines=[],
                resolution_actions=["EXPLAIN_SPLIT_PAYMENT_TO_CUSTOMER"],
                conflicts=conflicts,
                used_refs=self._select_refs(
                    bundle, ["order", "item", "payment"], ["payments"]
                ),
                claim_verdict="unsupported",
            )

        # 4. Delivery check (using authoritative shipment if available)
        if bundle.shipment is None and order_status != "delivered":
            return self._build_output(
                bundle=bundle,
                primary_issue="insufficient_evidence",
                case_status="needs_investigation",
                confidence=0.88,
                cause_code="MISSING_SHIPMENT_TRACKING_EVIDENCE",
                responsible_parties=[{"party_type": "unknown", "party_id": None}],
                recommended_refund_brl=0.0,
                refund_lines=[],
                resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
                conflicts=conflicts,
                used_refs=self._select_refs(bundle, ["order", "item", "shipment"], []),
                claim_verdict="insufficient_evidence",
            )

        delivered_raw = (
            bundle.shipment.get("delivered_at")
            if bundle.shipment
            else bundle.order.get("order_delivered_customer_date")
        )
        estimated_raw = (
            bundle.shipment.get("estimated_delivery_date")
            if bundle.shipment
            else bundle.order.get("order_estimated_delivery_date")
        )
        handed_raw = (
            bundle.shipment.get("handed_to_carrier_at")
            if bundle.shipment
            else bundle.order.get("order_delivered_carrier_date")
        )

        delivered_day = _parse_date(delivered_raw)
        estimated_day = _parse_date(estimated_raw)

        if delivered_day and estimated_day and delivered_day > estimated_day:
            await policy_agent.fetch(bundle, "late_delivery", gateway, trace)
            handed_dt = _parse_ts(handed_raw)
            limit_dts = [
                dt
                for dt in (_parse_ts(i.get("shipping_limit_date")) for i in bundle.items)
                if dt is not None
            ]
            latest_limit = max(limit_dts) if limit_dts else None
            seller_ids = list(
                dict.fromkeys(i["seller_id"] for i in bundle.items if i.get("seller_id"))
            )
            carrier_id = bundle.shipment.get("carrier_id") if bundle.shipment else None

            if handed_dt and latest_limit and handed_dt > latest_limit:
                parties = (
                    [{"party_type": "seller", "party_id": sid} for sid in seller_ids]
                    if seller_ids
                    else [{"party_type": "seller", "party_id": None}]
                )
                return self._build_output(
                    bundle=bundle,
                    primary_issue="late_delivery_seller",
                    case_status="action_required",
                    confidence=0.96,
                    cause_code="SELLER_HANDOVER_AFTER_SHIPPING_LIMIT",
                    responsible_parties=parties,
                    recommended_refund_brl=freight_total,
                    refund_lines=[
                        {
                            "reason_code": "LATE_DELIVERY_FREIGHT_COMPENSATION",
                            "amount_brl": freight_total,
                            "entity_id": bundle.order_id,
                        }
                    ],
                    resolution_actions=["REFUND_FREIGHT_COMPENSATION"],
                    conflicts=conflicts,
                    used_refs=self._select_refs(
                        bundle,
                        ["order", "item", "shipment"],
                        ["late_delivery", "data_sources"] if conflicts else ["late_delivery"],
                    ),
                    claim_verdict="supported",
                )

            return self._build_output(
                bundle=bundle,
                primary_issue="late_delivery_logistics",
                case_status="action_required",
                confidence=0.96,
                cause_code="CARRIER_DELIVERY_AFTER_ESTIMATED_DATE",
                responsible_parties=[{"party_type": "logistics_provider", "party_id": carrier_id}],
                recommended_refund_brl=freight_total,
                refund_lines=[
                    {
                        "reason_code": "LATE_DELIVERY_FREIGHT_COMPENSATION",
                        "amount_brl": freight_total,
                        "entity_id": bundle.order_id,
                    }
                ],
                resolution_actions=["REFUND_FREIGHT_COMPENSATION"],
                conflicts=conflicts,
                used_refs=self._select_refs(
                    bundle,
                    ["order", "item", "shipment"],
                    ["late_delivery", "data_sources"] if conflicts else ["late_delivery"],
                ),
                claim_verdict="supported",
            )

        # 5. Customer claim is contradicted by delivered / valid records -> unsupported_claim
        extra_policies = ["data_sources"] if conflicts else []
        if bundle.intent in ("duplicate_or_split", "payment_check"):
            await policy_agent.fetch(bundle, "payments", gateway, trace)
            extra_policies.append("payments")
        elif bundle.intent == "delivery_check":
            await policy_agent.fetch(bundle, "late_delivery", gateway, trace)
            extra_policies.append("late_delivery")

        return self._build_output(
            bundle=bundle,
            primary_issue="unsupported_claim",
            case_status="no_action",
            confidence=0.95,
            cause_code="EVIDENCE_CONTRADICTS_CUSTOMER_CLAIM",
            responsible_parties=[{"party_type": "customer", "party_id": bundle.customer_id}],
            recommended_refund_brl=0.0,
            refund_lines=[],
            resolution_actions=["DENY_CLAIM_WITH_EVIDENCE"],
            conflicts=conflicts,
            used_refs=self._select_refs(
                bundle, ["order", "item", "payment", "shipment"], extra_policies
            ),
            claim_verdict="unsupported",
        )

    def _select_refs(
        self, bundle: EvidenceBundle, domains: list[str], policies: list[str]
    ) -> list[str]:
        refs: list[str] = []
        for d in domains:
            ref = bundle.refs_by_domain.get(d)
            if ref:
                refs.append(ref)
        for p in policies:
            ref = bundle.policy_refs.get(p)
            if ref:
                refs.append(ref)
        return list(dict.fromkeys(refs))[:30]

    def _build_output(
        self,
        *,
        bundle: EvidenceBundle,
        primary_issue: str,
        case_status: str,
        confidence: float,
        cause_code: str,
        responsible_parties: list[dict[str, Any]],
        recommended_refund_brl: float,
        refund_lines: list[dict[str, Any]],
        resolution_actions: list[str],
        conflicts: list[dict[str, Any]],
        used_refs: list[str],
        claim_verdict: str,
    ) -> dict[str, Any]:
        item_ids = list(dict.fromkeys(i["item_id"] for i in bundle.items if i.get("item_id")))[:20]
        seller_ids = list(
            dict.fromkeys(i["seller_id"] for i in bundle.items if i.get("seller_id"))
        )[:20]
        pay_refs = list(
            dict.fromkeys(
                p["payment_reference"] for p in bundle.payments if p.get("payment_reference")
            )
        )[:20]
        ship_ids = (
            [bundle.shipment["shipment_id"]]
            if bundle.shipment and bundle.shipment.get("shipment_id")
            else []
        )
        return {
            "schema_version": OUTPUT_SCHEMA_VERSION,
            "case_id": bundle.case_id,
            "assessment": {
                "primary_issue": primary_issue,
                "case_status": case_status,
                "confidence": round(confidence, 4),
            },
            "affected_entities": {
                "order_ids": [bundle.order_id],
                "item_ids": item_ids,
                "seller_ids": seller_ids,
                "payment_references": pay_refs,
                "shipment_ids": ship_ids,
            },
            "claim_assessments": [
                {
                    "claim_id": "claim_1",
                    "verdict": claim_verdict,
                    "confidence": round(confidence, 4),
                    "evidence_refs": used_refs,
                }
            ],
            "root_cause_analysis": {
                "ranked_causes": [{"cause_code": cause_code, "rank": 1}],
                "responsible_parties": responsible_parties[:5],
            },
            "evidence_refs": used_refs,
            "data_conflicts": conflicts[:5],
            "financial_resolution": {
                "currency": "BRL",
                "recommended_refund_brl": round(recommended_refund_brl, 2),
                "refund_lines": refund_lines[:10],
            },
            "resolution_actions": resolution_actions[:8],
        }


class CoordinatorAgent:
    name = "coordinator"

    def __init__(self) -> None:
        self.order_agent = OrderAgent()
        self.payment_agent = PaymentAgent()
        self.shipment_agent = ShipmentAgent()
        self.refund_agent = RefundAgent()
        self.policy_agent = PolicyAgent()
        self.verifier = VerifierAgent()

    async def solve(
        self, case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
    ) -> dict[str, Any]:
        case_id = case["case_id"]
        order_ids = case.get("referenced_order_ids") or []
        order_id = order_ids[0] if order_ids else ""
        intent = _classify_intent(case.get("customer_message", ""))

        bundle = EvidenceBundle(
            case_id=case_id,
            order_id=order_id,
            customer_id=case.get("customer_id", ""),
            received_at=case.get("received_at", ""),
            customer_message=case.get("customer_message", ""),
            intent=intent,
        )

        # Assign primary investigation tasks in parallel
        for target in ("order_agent", "payment_agent", "refund_agent", "shipment_agent"):
            trace.emit(
                case_id=case_id,
                event_type="task_assigned",
                actor=self.name,
                target=target,
                attributes={"intent": intent},
            )

        await asyncio.gather(
            self.order_agent.run(bundle, gateway, trace),
            self.payment_agent.run(bundle, gateway, trace),
            self.refund_agent.run(bundle, gateway, trace),
            self.shipment_agent.run(bundle, gateway, trace),
        )

        trace.emit(
            case_id=case_id,
            event_type="handoff",
            actor=self.name,
            target=self.verifier.name,
            attributes={"intent": intent},
        )
        result = await self.verifier.verify_and_build(bundle, self.policy_agent, gateway, trace)

        trace.emit(
            case_id=case_id,
            event_type="verification_completed",
            actor=self.verifier.name,
            decision_code=result["assessment"]["primary_issue"].upper(),
            evidence_refs=result["evidence_refs"],
            attributes={
                "case_status": result["assessment"]["case_status"],
                "conflicts": len(result["data_conflicts"]),
            },
        )
        return result
