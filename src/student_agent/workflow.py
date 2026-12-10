"""L3A workflow: coordinator + specialist agents + verifier, rules only (no LLM).

Luồng của một case:

1. coordinator đọc lời khách -> ``claim`` (loại khiếu nại khách *nói*), chỉ dùng để chọn agent;
2. order-agent lấy ``get_order``: đơn không tồn tại -> ``insufficient_evidence``;
3. đơn canceled/unavailable -> refund-agent (``get_refunds``) + payment-agent (``get_payments``);
   đơn đã giao -> payment-agent hoặc shipment-agent tuỳ ``claim``;
4. policy-agent lấy ``get_policy`` cho loại vấn đề và ghi ``policy_decided``;
5. coordinator ghép output; verifier kiểm bất biến, không qua thì hạ cấp.

Kết luận luôn lấy từ evidence, không từ số liệu khách tự khai.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .resilience import ResilientGateway
from .trace import TraceWriter

MONEY_TOLERANCE = 0.01

# Loại khiếu nại theo lời khách (chỉ để định tuyến, không phải kết luận).
CLAIM_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("refund_status",
     re.compile(r"haven't received my refund|where is the refund|refund .*not", re.I)),
    ("unavailable", re.compile(r"out of stock|unavailable", re.I)),
    ("canceled_charged", re.compile(r"cancel", re.I)),
    ("multiple_charges",
     re.compile(r"twice|double charge|more than one charge|several payments", re.I)),
    ("amount_mismatch", re.compile(r"charged more|does not match|amount", re.I)),
    ("not_received", re.compile(r"never received|not received", re.I)),
    ("late_delivery", re.compile(r"\blate\b|after the promised date", re.I)),
]
PAYMENT_CLAIMS = {"multiple_charges", "amount_mismatch"}
DELIVERY_CLAIMS = {"late_delivery", "not_received"}


def classify_claim(message: str) -> str:
    for claim, pattern in CLAIM_PATTERNS:
        if pattern.search(message):
            return claim
    return "unspecified"


def parse_ts(value: str | None) -> datetime | None:
    """'2018-07-21T10:32:58Z' hoặc '2018-07-21 10:32:58' -> datetime (naive, UTC)."""
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "").replace("T", " "))


def money(value: float) -> float:
    return round(value + 0.0, 2)


@dataclass
class Decision:
    primary_issue: str
    case_status: str
    confidence: float
    causes: list[str]
    parties: list[tuple[str, str | None]]
    refund_lines: list[dict[str, Any]] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    claim_verdict: str = "supported"
    policy_topic: str | None = None
    policy_code: str | None = None


class CaseRun:
    """Trạng thái của một case: gateway, trace và mọi evidence đã *dùng*."""

    def __init__(self, case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter):
        self.case = case
        self.cid: str = case["case_id"]
        self.gateway = gateway
        self.trace = trace
        self.cited: list[str] = []          # ref trích dẫn trong output (theo thứ tự dùng)
        self.received: set[str] = set()     # mọi ref server cấp trong case này
        self.entities: dict[str, list[str]] = {
            "order_ids": [], "item_ids": [], "seller_ids": [],
            "payment_references": [], "shipment_ids": [],
        }
        self.conflicts: list[dict[str, Any]] = []
        self.last_ref: str | None = None

    # --- trace helpers ------------------------------------------------------------------
    def assign(self, agent: str, code: str) -> None:
        self.trace.emit(case_id=self.cid, event_type="task_assigned", actor="coordinator",
                        target=agent, decision_code=code)

    def handoff(self, agent: str, code: str) -> None:
        self.trace.emit(case_id=self.cid, event_type="handoff", actor=agent,
                        target="coordinator", decision_code=code)

    # --- evidence -----------------------------------------------------------------------
    async def fetch(self, agent: str, tool: str, **args: str) -> dict[str, Any]:
        """Gọi tool qua ResilientGateway; ghi ``tool_result_consumed`` và trích dẫn ref.

        Mọi evidence agent lấy đều là evidence bắt buộc cho kết luận: nguồn vẫn lỗi sau
        retry thì ``GatewayError`` đi lên CLI, CLI ghi fallback ``insufficient_evidence``
        (và đếm vào ``Fallback cases``), thay vì đoán kết luận khi thiếu dữ liệu.
        """
        evidence = await self.gateway.call(tool, case_id=self.cid, **args)
        ref = evidence["evidence_ref"]
        self.last_ref = ref
        self.received.add(ref)
        if ref not in self.cited:
            self.cited.append(ref)
        self.trace.emit(case_id=self.cid, event_type="tool_result_consumed", actor=agent,
                        tool_name=tool, evidence_refs=[ref],
                        attributes={"found": evidence["data"].get("found", True)})
        return evidence["data"]

    def add_entity(self, kind: str, *values: str | None) -> None:
        for value in values:
            if value and value not in self.entities[kind]:
                self.entities[kind].append(value)


# =========================================================================================
# Specialist agents. Mỗi agent chỉ gọi tool trong miền của nó.
# =========================================================================================

async def order_agent(run: CaseRun, order_id: str) -> dict[str, Any]:
    run.assign("order-agent", "LOOKUP_ORDER")
    order = await run.fetch("order-agent", "get_order", order_id=order_id)
    run.add_entity("order_ids", order_id)
    found = order.get("found", True) is not False
    run.handoff("order-agent", f"ORDER_{str(order.get('order_status')).upper()}" if found
                else "ORDER_NOT_FOUND")
    return order


async def item_lookup(run: CaseRun, agent: str, order_id: str) -> list[dict[str, Any]]:
    data = await run.fetch(agent, "get_order_items", order_id=order_id)
    return list(data.get("items", []))


async def payment_agent(run: CaseRun, order_id: str, *, with_items: bool) -> dict[str, Any]:
    """Tổng capture so với tiền hàng + phí ship; xem authorization_id để tìm capture trùng."""
    run.assign("payment-agent", "CHECK_PAYMENTS")
    data = await run.fetch("payment-agent", "get_payments", order_id=order_id)
    captured = [p for p in data.get("payments", []) if p.get("status") == "captured"]
    run.add_entity("payment_references", *(p["payment_reference"] for p in captured))
    result: dict[str, Any] = {
        "captured": captured,
        "captured_total": money(sum(p["payment_value"] for p in captured)),
    }
    # Capture trùng: cùng authorization_id và cùng số tiền -> các lần sau là bản trùng.
    seen: dict[tuple[str, float], dict[str, Any]] = {}
    duplicates: list[dict[str, Any]] = []
    for p in sorted(captured, key=lambda p: p.get("payment_sequential", 0)):
        key = (p["authorization_id"], money(p["payment_value"]))
        if key in seen:
            duplicates.append(p)
        else:
            seen[key] = p
    result["duplicates"] = duplicates
    if with_items:
        items = await item_lookup(run, "payment-agent", order_id)
        run.add_entity("item_ids", *(i["item_id"] for i in items))
        result["items"] = items
        result["order_total"] = money(sum(i["price"] + i["freight_value"] for i in items))
    if duplicates:
        code = "DUPLICATE_CAPTURE_FOUND"
    elif with_items and result["captured_total"] > result["order_total"] + MONEY_TOLERANCE:
        code = "OVERCHARGE_FOUND"
    elif len(captured) > 1:
        code = "SPLIT_PAYMENT_MATCHES_TOTAL" if with_items else "MULTIPLE_CAPTURES"
    else:
        code = "PAYMENT_CONSISTENT"
    result["code"] = code
    run.handoff("payment-agent", code)
    return result


async def refund_agent(run: CaseRun, order_id: str) -> list[dict[str, Any]]:
    run.assign("refund-agent", "CHECK_REFUNDS")
    data = await run.fetch("refund-agent", "get_refunds", order_id=order_id)
    refunds = list(data.get("refunds", []))
    statuses = sorted({r.get("status", "unknown") for r in refunds})
    run.handoff("refund-agent", "REFUNDS_" + ("_".join(statuses).upper() if statuses else "NONE"))
    return refunds


async def shipment_agent(run: CaseRun, order: dict[str, Any], order_id: str) -> dict[str, Any]:
    """Giao trễ theo ngày lịch; lỗi seller/vận chuyển theo thời điểm bàn giao."""
    run.assign("shipment-agent", "CHECK_SHIPMENT")
    shipment = await run.fetch("shipment-agent", "get_shipment", order_id=order_id)
    if shipment.get("found") is False:
        run.handoff("shipment-agent", "SHIPMENT_NOT_FOUND")
        return {"found": False}
    run.add_entity("shipment_ids", shipment.get("shipment_id"))
    items = await item_lookup(run, "shipment-agent", order_id)
    run.add_entity("item_ids", *(i["item_id"] for i in items))

    # Xung đột nguồn: tracking của hãng vận chuyển là nguồn được tin (policy data_sources).
    ship_delivered = parse_ts(shipment.get("delivered_at"))
    order_delivered = parse_ts(order.get("order_delivered_customer_date"))
    conflict = bool(ship_delivered and order_delivered
                    and ship_delivered.date() != order_delivered.date())
    estimated = parse_ts(shipment.get("estimated_delivery_date")
                         or order.get("order_estimated_delivery_date"))
    delivered = ship_delivered if ship_delivered else None
    is_late = bool(delivered and estimated and delivered.date() > estimated.date())
    late_days = 0
    if is_late and delivered and estimated:
        late_days = (delivered.date() - estimated.date()).days

    handed = parse_ts(shipment.get("handed_to_carrier_at"))
    limits = [parse_ts(i.get("shipping_limit_date")) for i in items]
    latest_limit = max((x for x in limits if x), default=None)
    seller_late = bool(handed and latest_limit and handed > latest_limit)
    late_sellers = sorted({i["seller_id"] for i in items if i.get("seller_id")})

    result = {
        "found": True, "shipment": shipment, "items": items, "delivered": delivered,
        "is_late": is_late, "late_days": late_days, "seller_late": seller_late,
        "sellers": late_sellers, "conflict": conflict,
        "freight_total": money(sum(i["freight_value"] for i in items)),
        "status": shipment.get("status"),
    }
    if not delivered:
        code = "NOT_DELIVERED"
    elif not is_late:
        code = "DELIVERED_ON_TIME"
    else:
        code = "LATE_SELLER_HANDOFF" if seller_late else "LATE_IN_TRANSIT"
    run.handoff("shipment-agent", code + ("_SOURCE_CONFLICT" if conflict else ""))
    return result


async def policy_agent(run: CaseRun, topic: str, decision_code: str) -> dict[str, Any]:
    run.assign("policy-agent", f"POLICY_{topic.upper()}")
    policy = await run.fetch("policy-agent", "get_policy", topic=topic)
    assert run.last_ref is not None
    run.trace.emit(case_id=run.cid, event_type="policy_decided", actor="policy-agent",
                   decision_code=decision_code, evidence_refs=[run.last_ref],
                   attributes={"topic": topic})
    run.handoff("policy-agent", decision_code)
    return policy


# =========================================================================================
# Coordinator: suy luận nghiệp vụ.
# =========================================================================================

def _line(reason: str, amount: float, entity: str | None) -> dict[str, Any]:
    return {"reason_code": reason, "amount_brl": money(amount), "entity_id": entity}


async def decide_canceled_or_unavailable(run: CaseRun, order: dict[str, Any], order_id: str,
                                         claim: str) -> Decision:
    status = order.get("order_status")
    refunds = await refund_agent(run, order_id)
    received_at = parse_ts(run.case.get("received_at"))

    failed = [r for r in refunds if r.get("status") == "failed"]
    pending = [r for r in refunds if r.get("status") == "pending"]
    if failed:
        policy = await policy_agent(run, "refund_sla", "REISSUE_FAILED_REFUND")
        del policy  # "Re-issue the full refund amount; the payment provider failed it."
        lines = [_line("REFUND_REISSUE", r["amount"], r["refund_id"]) for r in failed]
        run.add_entity("payment_references", *(r.get("payment_reference") for r in failed))
        reason = str(failed[0].get("failure_reason") or "provider_failure").upper()
        return Decision("refund_failed", "action_required", 0.9,
                        ["REFUND_FAILED_AT_PAYMENT_PROVIDER", f"REFUND_{reason}"[:80]],
                        [("payment_provider", None)], lines,
                        ["REISSUE_REFUND", "NOTIFY_CUSTOMER"])
    if pending:
        policy = await policy_agent(run, "refund_sla", "REFUND_WITHIN_SLA_CHECK")
        within = all(received_at and parse_ts(r.get("expected_by"))
                     and received_at <= parse_ts(r.get("expected_by")) for r in pending)
        run.add_entity("payment_references", *(r.get("payment_reference") for r in pending))
        if within:
            del policy  # "No new refund; inform the customer of the expected date."
            return Decision("refund_pending", "no_action", 0.9, ["REFUND_IN_PROGRESS_WITHIN_SLA"],
                            [("platform", None)], [],
                            ["INFORM_CUSTOMER_EXPECTED_REFUND_DATE"])
        # Quá hạn SLA mà vẫn pending: chính sách không nói rõ -> cần người xem.
        return Decision("refund_pending", "needs_investigation", 0.5,
                        ["REFUND_PENDING_PAST_SLA"], [("payment_provider", None)], [],
                        ["ESCALATE_TO_PAYMENTS_TEAM"])

    # Chưa có refund nào: đơn huỷ / hết hàng mà tiền đã bị trừ.
    payments = await payment_agent(run, order_id, with_items=False)
    if payments["captured_total"] <= 0:
        return Decision("unsupported_claim", "no_action", 0.8, ["NO_CAPTURED_PAYMENT"], [], [],
                        ["SHARE_PAYMENT_EVIDENCE_WITH_CUSTOMER"], claim_verdict="unsupported")
    policy = await policy_agent(run, "refund", "FULL_REFUND_OF_CAPTURED_AMOUNT")
    entity_field = str(policy.get("refund_line_entity") or "order_id")
    entity = order_id if entity_field == "order_id" else None
    if status == "unavailable":
        items = await item_lookup(run, "order-agent", order_id)
        run.add_entity("item_ids", *(i["item_id"] for i in items))
        sellers = sorted({i["seller_id"] for i in items if i.get("seller_id")})
        run.add_entity("seller_ids", *sellers)
        parties = [("seller", s) for s in sellers] or [("seller", None)]
        return Decision("unavailable_order_paid", "action_required", 0.9,
                        ["ORDER_UNAVAILABLE_AFTER_CAPTURE"], parties,
                        [_line("UNAVAILABLE_ORDER_REFUND", payments["captured_total"], entity)],
                        ["REFUND_FULL_CAPTURED_AMOUNT", "NOTIFY_CUSTOMER"])
    return Decision("canceled_order_paid", "action_required", 0.9,
                    ["ORDER_CANCELED_AFTER_CAPTURE"], [("platform", None)],
                    [_line("CANCELED_ORDER_REFUND", payments["captured_total"], entity)],
                    ["REFUND_FULL_CAPTURED_AMOUNT", "NOTIFY_CUSTOMER"])


async def decide_payment(run: CaseRun, order_id: str) -> Decision:
    payments = await payment_agent(run, order_id, with_items=True)
    if payments["duplicates"]:
        await policy_agent(run, "payments", "REFUND_DUPLICATE_CAPTURE")
        lines = [_line("DUPLICATE_CAPTURE", p["payment_value"], p["payment_reference"])
                 for p in payments["duplicates"]]
        return Decision("duplicate_charge", "action_required", 0.95,
                        ["DUPLICATE_CAPTURE_SAME_AUTHORIZATION"], [("payment_provider", None)],
                        lines, ["REFUND_DUPLICATE_CAPTURE", "NOTIFY_CUSTOMER"])
    difference = money(payments["captured_total"] - payments["order_total"])
    if difference > MONEY_TOLERANCE:
        await policy_agent(run, "payments", "REFUND_OVERCHARGE_DIFFERENCE")
        captured = payments["captured"]
        entity = captured[0]["payment_reference"] if len(captured) == 1 else order_id
        return Decision("payment_mismatch", "action_required", 0.9,
                        ["CAPTURED_TOTAL_EXCEEDS_ORDER_TOTAL"], [("platform", None)],
                        [_line("OVERCHARGE_DIFFERENCE", difference, entity)],
                        ["REFUND_OVERCHARGE_DIFFERENCE", "NOTIFY_CUSTOMER"])
    if len(payments["captured"]) > 1 and abs(difference) <= MONEY_TOLERANCE:
        await policy_agent(run, "payments", "SPLIT_PAYMENT_VALID")
        return Decision("valid_split_payment", "no_action", 0.9,
                        ["SPLIT_PAYMENT_SUM_MATCHES_ORDER_TOTAL"], [], [],
                        ["EXPLAIN_SPLIT_PAYMENT_TO_CUSTOMER"], claim_verdict="unsupported")
    if abs(difference) <= MONEY_TOLERANCE:
        await policy_agent(run, "payments", "PAYMENT_MATCHES_ORDER_TOTAL")
        return Decision("unsupported_claim", "no_action", 0.85,
                        ["PAYMENT_MATCHES_ORDER_TOTAL"], [], [],
                        ["SHARE_PAYMENT_EVIDENCE_WITH_CUSTOMER"], claim_verdict="unsupported")
    # Trừ ít hơn tiền hàng: không thuộc luật nào -> cần người xem.
    return Decision("insufficient_evidence", "needs_investigation", 0.4,
                    ["CAPTURED_TOTAL_BELOW_ORDER_TOTAL"], [("unknown", None)], [],
                    ["ESCALATE_TO_MANUAL_REVIEW"], claim_verdict="insufficient_evidence")


async def decide_delivery(run: CaseRun, order: dict[str, Any], order_id: str,
                          claim: str) -> Decision:
    ship = await shipment_agent(run, order, order_id)
    if not ship["found"]:
        return Decision("insufficient_evidence", "needs_investigation", 0.3,
                        ["SHIPMENT_RECORD_NOT_FOUND"], [("unknown", None)], [],
                        ["ESCALATE_TO_MANUAL_REVIEW"], claim_verdict="insufficient_evidence")
    if ship["conflict"]:
        sources = await policy_agent(run, "data_sources", "CARRIER_TRACKING_AUTHORITATIVE")
        del sources  # "Carrier tracking (shipment) is authoritative over the order record."
        run.conflicts.append({
            "field": "delivered_at",
            "sources": ["order.order_delivered_customer_date", "shipment.delivered_at"],
            "selected_source": "shipment.delivered_at",
            "resolution_code": "CARRIER_TRACKING_AUTHORITATIVE",
        })
    confidence_penalty = 0.05 if ship["conflict"] else 0.0

    if ship["delivered"] is None:
        # Chưa giao: khách nói trễ/không nhận được, nhưng chưa có ngày giao để kết luận.
        return Decision("insufficient_evidence", "needs_investigation", 0.35,
                        [f"SHIPMENT_{str(ship['status']).upper()}"], [("unknown", None)], [],
                        ["ESCALATE_TO_CARRIER"], claim_verdict="insufficient_evidence")

    if not ship["is_late"]:
        await policy_agent(run, "late_delivery", "DELIVERED_ON_OR_BEFORE_ESTIMATE")
        cause = "DELIVERY_CONFIRMED_BY_CARRIER" if claim == "not_received" else \
            "DELIVERED_ON_OR_BEFORE_ESTIMATED_DATE"
        return Decision("unsupported_claim", "no_action", 0.85 - confidence_penalty,
                        [cause], [], [], ["SHARE_DELIVERY_EVIDENCE_WITH_CUSTOMER"],
                        claim_verdict="unsupported")

    await policy_agent(run, "late_delivery",
                       "SELLER_RESPONSIBLE" if ship["seller_late"] else "LOGISTICS_RESPONSIBLE")
    line = _line("LATE_DELIVERY_FREIGHT_REFUND", ship["freight_total"], order_id)
    if ship["seller_late"]:
        run.add_entity("seller_ids", *ship["sellers"])
        return Decision("late_delivery_seller", "action_required", 0.9 - confidence_penalty,
                        ["SELLER_HANDED_TO_CARRIER_AFTER_SHIPPING_LIMIT"],
                        [("seller", s) for s in ship["sellers"]] or [("seller", None)],
                        [line], ["REFUND_FREIGHT", "FLAG_SELLER_LATE_HANDOFF"])
    carrier = ship["shipment"].get("carrier_id")
    return Decision("late_delivery_logistics", "action_required", 0.9 - confidence_penalty,
                    ["CARRIER_TRANSIT_DELAY"], [("logistics_provider", carrier)],
                    [line], ["REFUND_FREIGHT", "ESCALATE_TO_CARRIER"])


# =========================================================================================
# Verifier
# =========================================================================================

def verify(run: CaseRun, output: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    fin = output["financial_resolution"]
    total = money(sum(line["amount_brl"] for line in fin["refund_lines"]))
    if abs(total - fin["recommended_refund_brl"]) > MONEY_TOLERANCE / 2:
        problems.append("REFUND_LINES_SUM_MISMATCH")
    status = output["assessment"]["case_status"]
    issue = output["assessment"]["primary_issue"]
    if status == "no_action" and fin["recommended_refund_brl"] > 0:
        problems.append("NO_ACTION_WITH_REFUND")
    if status == "action_required" and not output["resolution_actions"]:
        problems.append("ACTION_REQUIRED_WITHOUT_ACTION")
    if any(ref not in run.received for ref in output["evidence_refs"]):
        problems.append("REF_NOT_RECEIVED_IN_CASE")
    if not output["evidence_refs"] and issue != "insufficient_evidence":
        problems.append("CONCLUSION_WITHOUT_EVIDENCE")
    if issue == "insufficient_evidence" and (output["assessment"]["confidence"] > 0.5
                                             or fin["recommended_refund_brl"] > 0):
        problems.append("INSUFFICIENT_EVIDENCE_TOO_CONFIDENT")
    if any(line["amount_brl"] < 0 for line in fin["refund_lines"]):
        problems.append("NEGATIVE_REFUND_LINE")
    return problems


def build_output(run: CaseRun, decision: Decision) -> dict[str, Any]:
    lines = decision.refund_lines
    claim_confidence = decision.confidence
    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": run.cid,
        "assessment": {
            "primary_issue": decision.primary_issue,
            "case_status": decision.case_status,
            "confidence": round(decision.confidence, 2),
        },
        "affected_entities": {k: v[:20] for k, v in run.entities.items()},
        "claim_assessments": [{
            "claim_id": "CUSTOMER_CLAIM_1",
            "verdict": decision.claim_verdict,
            "confidence": round(claim_confidence, 2),
            "evidence_refs": run.cited[:30],
        }],
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": c, "rank": i + 1}
                              for i, c in enumerate(decision.causes[:5])],
            "responsible_parties": [{"party_type": t, "party_id": p}
                                    for t, p in decision.parties[:5]],
        },
        "evidence_refs": run.cited[:30],
        "data_conflicts": run.conflicts[:5],
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": money(sum(line["amount_brl"] for line in lines)),
            "refund_lines": lines[:10],
        },
        "resolution_actions": list(dict.fromkeys(decision.actions))[:8],
    }


def degraded(decision_reason: str, status: str = "needs_investigation") -> Decision:
    return Decision("insufficient_evidence", status, 0.2, [decision_reason[:80]],
                    [("unknown", None)], [], ["ESCALATE_TO_MANUAL_REVIEW"],
                    claim_verdict="insufficient_evidence")


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Coordinator: định tuyến theo lời khách, kết luận theo evidence, verifier chốt."""
    run = CaseRun(case, gateway, trace)
    claim = classify_claim(case.get("customer_message", ""))
    order_ids = list(case.get("referenced_order_ids") or [])

    if not order_ids:
        decision = Decision("insufficient_evidence", "needs_investigation", 0.2,
                            ["NO_ORDER_REFERENCED"], [("unknown", None)], [],
                            ["REQUEST_ORDER_ID_FROM_CUSTOMER"],
                            claim_verdict="insufficient_evidence")
    else:
        order_id = order_ids[0]
        order = await order_agent(run, order_id)
        status = order.get("order_status")
        # === Quyết định primary_issue: theo trạng thái đơn (evidence) trước, lời khách sau.
        if order.get("found") is False:
            # Bằng chứng của sự vắng mặt: trích dẫn chính ref get_order (found=false).
            decision = Decision("insufficient_evidence", "needs_investigation", 0.3,
                                ["ORDER_NOT_FOUND_IN_SOURCE_SYSTEM"], [("unknown", None)],
                                [], ["REQUEST_ORDER_DETAILS_FROM_CUSTOMER",
                                     "ESCALATE_TO_MANUAL_REVIEW"],
                                claim_verdict="insufficient_evidence")
        elif status in ("canceled", "unavailable"):
            decision = await decide_canceled_or_unavailable(run, order, order_id, claim)
        elif claim in PAYMENT_CLAIMS:
            decision = await decide_payment(run, order_id)
        elif claim in DELIVERY_CLAIMS:
            decision = await decide_delivery(run, order, order_id, claim)
        else:
            # Lời khách không rõ: kiểm thanh toán trước, rồi giao hàng.
            decision = await decide_payment(run, order_id)
            if decision.primary_issue in ("unsupported_claim", "insufficient_evidence"):
                decision = await decide_delivery(run, order, order_id, claim)

    output = build_output(run, decision)
    problems = verify(run, output)
    if problems:
        # Kiểm không qua -> hạ cấp, không "sửa cho đẹp". Chỉ giữ ref thật đã nhận.
        run.cited = [ref for ref in run.cited if ref in run.received]
        output = build_output(run, degraded("VERIFIER_" + problems[0]))
    trace.emit(case_id=run.cid, event_type="verification_completed", actor="verifier",
               decision_code="PASS" if not problems else "DOWNGRADED_" + problems[0][:60],
               evidence_refs=output["evidence_refs"][:20] or None,
               attributes={"primary_issue": output["assessment"]["primary_issue"],
                           "claim": claim, "checks_failed": len(problems)})
    return output


# --- Bước 1 / mốc 0:15-0:30: gọi thử Evidence Gateway để hiểu dữ liệu -----------------
# Chạy (mock-server phải đang chạy):  python -m student_agent.workflow L3A_MOCK_001
async def explore_case(case_id: str = "L3A_MOCK_001") -> None:
    import json

    from .cases import load_case_set
    from .config import Settings
    from .contracts import Contracts
    from .mcp_gateway import connect_gateway

    settings = Settings.load()
    contracts = Contracts(settings.root / "contracts" / "schemas")
    case = load_case_set(settings.root).cases[case_id]
    print("CASE:", json.dumps(case, ensure_ascii=False, indent=2))

    async with connect_gateway(settings.mcp_endpoint, settings.team_api_key, contracts) as raw:
        gateway = ResilientGateway(raw)
        order_id = case["referenced_order_ids"][0]
        for tool in ("get_order", "get_payments", "get_shipment"):
            evidence = await gateway.call(tool, case_id=case_id, order_id=order_id)
            print(f"\n=== {tool} -> evidence_ref={evidence['evidence_ref']}")
            print(json.dumps(evidence["data"], ensure_ascii=False, indent=2))
            if evidence["data"].get("found") is False:
                # Entity không tồn tại vẫn là evidence hợp lệ (có ref do server cấp):
                # bằng chứng của sự vắng mặt, trích dẫn được khi hạ cấp kết luận.
                print("found=false -> envelope:", json.dumps(
                    {k: v for k, v in evidence.items() if k != "data"}, ensure_ascii=False))

        # Gọi lại cùng (case_id, tool, args): idempotency trả lại cùng evidence, không gọi server.
        again = await gateway.call("get_order", case_id=case_id, order_id=order_id)
        print("\nGọi lại get_order, cùng ref:", again["evidence_ref"])
        print("MCP stats:", gateway.stats.as_dict())
        # Lưu ý: order_id ngoài phạm vi case -> GatewayError(invalid_request), không retry.


if __name__ == "__main__":
    import asyncio
    import sys

    asyncio.run(explore_case(sys.argv[1] if len(sys.argv) > 1 else "L3A_MOCK_001"))
