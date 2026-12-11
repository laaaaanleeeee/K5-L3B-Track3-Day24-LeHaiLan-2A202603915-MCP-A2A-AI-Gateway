# Architecture Record · Day 24 · Track 3

Thiết kế của `src/student_agent/workflow.py`: một coordinator, 5 agent chuyên trách và một verifier,
chỉ dùng luật (không dùng LLM). Tài liệu mô tả các quyết định kiểm chứng được qua code và trace;
không ghi prompt hay nội dung suy luận.

## 1. System overview

```text
inputs/<case_id>.json
      │ (CLI: case_received)
      ▼
Coordinator ── classify_claim(customer_message) → claim (chỉ để định tuyến)
      │
      ├─► order-agent ── get_order ─────────────┐
      │      found=false → insufficient_evidence │
      │                                         │
      ├─ order_status ∈ {canceled, unavailable}  │
      │      ├─► refund-agent ── get_refunds     │
      │      ├─► payment-agent ── get_payments   │   MCP Evidence Gateway
      │      └─► (unavailable) get_order_items   ├── qua ResilientGateway
      │                                         │   (idempotency, retry, timeout)
      ├─ delivered + claim thanh toán            │
      │      └─► payment-agent ── get_payments, get_order_items
      │                                         │
      ├─ delivered + claim giao hàng             │
      │      └─► shipment-agent ── get_shipment, get_order_items
      │                                         │
      └─► policy-agent ── get_policy(topic) ────┘ → policy_decided
      ▼
Decision (primary_issue, status, confidence, causes, parties, refund_lines, actions)
      ▼
build_output → Verifier (invariants) ── fail → hạ cấp insufficient_evidence
      ▼
outputs/<case_id>.json + traces/trace.jsonl (CLI: case_finalized)
```

Nguyên tắc chính: **evidence quyết định, lời khách chỉ định tuyến.**
- Trạng thái đơn (`order_status`) được xét trước `claim`. Một đơn `canceled` luôn đi nhánh
  refund/payment, kể cả khi khách viết gì khác.
- Số tiền, số ngày trễ hay "bị trừ hai lần" trong lời khách không bao giờ được dùng để tính toán.

## 2. Agent ownership

| Actor | Input | Trách nhiệm | Output/handoff |
| --- | --- | --- | --- |
| Coordinator | `case` (input), kết quả handoff | Phân loại claim bằng regex (`CLAIM_PATTERNS`, 7 nhóm). Chọn nhánh theo `order_status` rồi `claim`. Quyết định `primary_issue`, `case_status`, `confidence`, bên chịu trách nhiệm, `refund_lines`, hành động. **Không gọi tool.** | `task_assigned` cho từng agent; `Decision` cho `build_output` |
| Order/item (`order-agent`) | `order_id` từ `referenced_order_ids[0]` | Tra đơn và trạng thái; với đơn `unavailable` thì tra item để biết seller | `get_order`, `get_order_items`; `handoff` `ORDER_<STATUS>` / `ORDER_NOT_FOUND` |
| Payment (`payment-agent`) | `order_id` | Tính tổng capture và so với tiền hàng + phí ship; tìm capture trùng (cùng `authorization_id` và cùng số tiền) | `get_payments`, `get_order_items`; `handoff` `DUPLICATE_CAPTURE_FOUND` / `OVERCHARGE_FOUND` / `SPLIT_PAYMENT_MATCHES_TOTAL` / `PAYMENT_CONSISTENT` |
| Shipment (`shipment-agent`) | `order` đã lấy, `order_id` | Xét trễ theo ngày lịch (`delivered_at` so với `estimated_delivery_date`); xét lỗi seller/hãng vận chuyển theo thời điểm (`handed_to_carrier_at` so với `shipping_limit_date` muộn nhất của item); phát hiện lệch ngày giao giữa order và shipment | `get_shipment`, `get_order_items`; `handoff` `LATE_SELLER_HANDOFF` / `LATE_IN_TRANSIT` / `DELIVERED_ON_TIME` / `NOT_DELIVERED` (+`_SOURCE_CONFLICT`) |
| Refund (`refund-agent`) | `order_id` | Tra refund và trạng thái (`pending` / `failed`) | `get_refunds`; `handoff` `REFUNDS_<STATUS>` / `REFUNDS_NONE` |
| Policy (`policy-agent`) | `topic`, mã quyết định | Lấy policy của loại vấn đề (`refund`, `late_delivery`, `refund_sla`, `payments`, `data_sources`) làm căn cứ cho số tiền và trách nhiệm | `get_policy`; `policy_decided` (kèm ref policy); `handoff` |
| Verifier | output đã ghép, tập ref đã nhận | Kiểm bất biến ở mục 6; không qua thì hạ cấp | `verification_completed` `PASS` / `DOWNGRADED_<lý do>` |

Quyền gọi tool: mỗi agent chỉ gọi tool trong miền của nó (cột Output). Coordinator và verifier
không gọi tool. Không agent nào gọi `get_seller`, `get_customer`, `get_product`, vì không luật
nghiệp vụ nào cần các tool này. Riêng `seller_id` được lấy từ `get_order_items`, không đoán.

## 3. Giao tiếp giữa các agent

- **Envelope:** các agent là hàm `async` trong cùng process và dùng chung một đối tượng `CaseRun`
  cho mỗi case. `CaseRun` giữ `case_id`, gateway, trace, `cited` (ref sẽ trích dẫn), `received`
  (mọi ref server cấp), `entities` và `conflicts`.
  - Coordinator giao `order_id` (và `order` đã lấy, cho shipment-agent).
  - Agent trả về dict kết quả có cấu trúc (ví dụ `captured_total`, `duplicates`, `is_late`,
    `seller_late`, `freight_total`), kèm một `decision_code` trong `handoff`.
- **Correlation:** mọi lời gọi tool và mọi trace event đều mang `case_id` của case đang xử lý.
  Idempotency key của gateway chứa `case_id`, và CLI gọi `forget_case()` khi xong case.
- **Điều kiện handoff:**
  - order-agent luôn bàn giao về coordinator. `found=false` thì dừng.
  - Đơn `canceled` hoặc `unavailable`: refund-agent trước; có refund thì policy `refund_sla`;
    không có refund thì payment-agent rồi policy `refund`.
  - Đơn `delivered`: claim thanh toán đi payment-agent; claim giao hàng đi shipment-agent; claim
    không rõ thì kiểm payment trước, nếu payment không có vấn đề thì kiểm shipment.
  - Shipment-agent báo `_SOURCE_CONFLICT` thì coordinator giao thêm policy `data_sources`.
- **Tránh vòng lặp:** luồng là cây quyết định một chiều. Mỗi agent được giao tối đa 1 lần cho mỗi
  nhánh, và nhánh "claim không rõ" chạy tối đa 2 agent. Không có agent nào giao việc ngược lại.
- **Timeout:** mỗi lời gọi MCP bị giới hạn bởi `RetryPolicy.call_timeout = 60s`, tối đa 3 lần thử.
- Trace chỉ ghi event và decision code quan sát được (`task_assigned`, `tool_result_consumed`,
  `handoff`, `policy_decided`, `verification_completed`) cùng vài attribute (`found`, `topic`,
  `primary_issue`, `claim`), không ghi nội dung suy luận.

## 4. Evidence lifecycle

1. **Gọi:** `CaseRun.fetch()` gọi `ResilientGateway.call(tool, case_id=..., **args)`.
   `mcp_gateway.py` validate response theo `mcp-evidence-response-v1`; response sai contract sẽ
   thành `GatewayError(invalid_response)`.
2. **Lưu:** `evidence_ref` được thêm vào `received` (mọi ref server cấp trong case này) và `cited`
   (giữ thứ tự, không trùng).
3. **Emit:** ngay khi agent dùng evidence, nó ghi `tool_result_consumed` với `tool_name` và
   `evidence_refs=[ref]`, kèm attribute `found`. Mỗi ref trong output đều có một event
   `tool_result_consumed` tương ứng. Policy còn ghi `policy_decided` với ref của policy.
4. **Map vào output:** agent chỉ gọi tool cần cho nhánh của case, nên mọi ref đã gọi đều là căn cứ
   của kết luận và được đưa vào `evidence_refs` và `claim_assessments[0].evidence_refs`.
   - Entity trong `affected_entities` lấy từ evidence: `order_id`; `item_id` từ items;
     `payment_reference` từ payments đã capture hoặc refund; `shipment_id`; `seller_id` chỉ khi
     seller là bên chịu trách nhiệm.
5. **`found=false`:** evidence của sự vắng mặt vẫn được trích dẫn, ví dụ `get_order` của đơn không
   tồn tại là căn cứ cho `insufficient_evidence`.
6. **Không dùng chéo case:** `CaseRun` được tạo mới cho mỗi case; gateway xoá cache theo `case_id`.
   Verifier từ chối output có ref không nằm trong `received` của chính case đó.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Có: tối đa 3 lần, exponential backoff + jitter, `call_timeout` 60s (`resilience.py`) | Hết lần retry thì `GatewayError(transient)`, case ra `insufficient_evidence` (`fallback.py`) | `verification_completed`, `FALLBACK_TOOL_TRANSIENT` |
| Not found | Không: cache âm theo idempotency key | `try_call` để agent hạ cấp kết luận, hoặc fallback của CLI | `FALLBACK_TOOL_NOT_FOUND` |
| Response sai evidence contract | Không | Fallback, không dùng dữ liệu đó | `FALLBACK_TOOL_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng | Failover qua provider kế tiếp, circuit breaker (`llm_gateway.py`) | Rule fallback bắt buộc | Không trace prompt; ghi `provider` vào attributes nếu cần |
| Source conflict | Không (không phải lỗi gọi) | Hỏi `get_policy(data_sources)`; dùng nguồn được tin (shipment/carrier tracking); ghi `data_conflicts` (`field`, `sources`, `selected_source`, `resolution_code`); giảm confidence 0,05 | `handoff` `..._SOURCE_CONFLICT`; `policy_decided` `CARRIER_TRACKING_AUTHORITATIVE` |
| Invalid specialist result | Không | Verifier phát hiện vi phạm bất biến thì hạ cấp: output mới là `insufficient_evidence` / `needs_investigation`, `confidence = 0.2`, hoàn 0 BRL, chỉ giữ ref đã nhận thật. Tình huống nghiệp vụ không thuộc luật nào (capture thấp hơn tiền hàng, refund pending quá SLA, shipment chưa giao) thì coordinator tự trả `needs_investigation` với confidence thấp | `verification_completed` `DOWNGRADED_<lý do>` |

Lựa chọn thiết kế: `solve_case` **không** tự bắt `GatewayError`. Evidence agent lấy đều cần cho kết
luận, nên khi một nguồn vẫn lỗi sau 3 lần thử, CLI ghi fallback và đếm vào `Fallback cases`. Nhờ
vậy số đo thí nghiệm độ bền phản ánh đúng số case mất kết luận; cách này tốt hơn việc tự hạ cấp
trong workflow và che mất số đó.

Kiểm thử offline: `day24 simulate` và `pytest` (xem `docs/resilience.md`).

Retry phải có giới hạn và idempotent. Không chuyển missing evidence thành dữ liệu phỏng đoán.

## 6. Verification invariants

Hàm `verify()` kiểm trước khi chốt; CLI validate thêm schema bằng `contracts.validate_output`:

1. **Money totals:** tổng `refund_lines[].amount_brl` bằng `recommended_refund_brl` (sai số
   < 0,005); không có dòng âm. Mọi số tiền được làm tròn 2 chữ số.
2. **Status/money consistency:** `no_action` thì không có tiền hoàn; `action_required` thì có ít
   nhất một `resolution_actions`.
3. **Evidence ownership:** mọi `evidence_refs` trong output phải nằm trong `received` của chính
   case đó (ref do server cấp cho key này, trong case này).
4. **Claim linkage:** kết luận khác `insufficient_evidence` phải có ít nhất một evidence ref.
5. **Confidence bounds:** `insufficient_evidence` phải có confidence ≤ 0,5 và không hoàn tiền.
   Confidence luôn trong [0, 1]. Các mức dùng:
   - 0,95: capture trùng, khớp đúng (cùng auth và cùng số tiền);
   - 0,9: kết luận trực tiếp từ evidence;
   - 0,85: `unsupported_claim`, hoặc có xung đột nguồn;
   - 0,3–0,5: cần điều tra;
   - 0,2: hạ cấp hoặc fallback.
6. **Entity scope:** entity chỉ lấy từ evidence của case (đúng order, payment reference, refund_id,
   shipment_id). `entity_id` của dòng hoàn tiền theo policy `refund_line_entity` (`order_id`) cho
   đơn huỷ hoặc hết hàng.
7. **Responsibility/action consistency:**
   - giao trễ do seller: `seller` + `FLAG_SELLER_LATE_HANDOFF`;
   - giao trễ do hãng vận chuyển: `logistics_provider` (`carrier_id`) + `ESCALATE_TO_CARRIER`;
   - refund lỗi, trừ trùng: `payment_provider`.

Bất kỳ kiểm tra nào thất bại thì hạ cấp (mục 5), không "sửa" output cho đẹp. Kết quả được ghi vào
`verification_completed`.

## 7. Reproducibility

- **Model/config:** không dùng LLM (`LLM_PROVIDER` để trống); toàn bộ luật xác định, cùng evidence
  luôn cho cùng output.
- **Dependency:** Python 3.11.0, cài bằng `pip install -e ".[dev]"` theo `pyproject.toml` (ví dụ
  `mcp` 2.3.0, `pytest` 8.4.2 khi chạy).
- **Concurrency:** các case chạy tuần tự (vòng lặp trong `cli.py`); trong một case, các lời gọi
  tool cũng tuần tự, nên không cần giới hạn concurrency.
- **Random seed:** workflow không dùng số ngẫu nhiên. Ngẫu nhiên chỉ có ở jitter của retry
  (`random.Random()` trong `ResilientGateway`) và ở lỗi tiêm của mock-server (không cố định seed).
  Vì vậy `retries` và `fallback_cases` ở `fault > 0` thay đổi giữa các lần chạy; output ở `fault=0`
  thì ổn định.
- **Lệnh chạy:**

  ```sh
  day24 mock-server                  # terminal riêng, không --fault-rate
  day24 run --note "final"
  day24 validate
  day24 package
  day24 verify --mssv 2A202603915
  ```

- **Tài nguyên:** 100 case, 370 lời gọi MCP ở `fault=0`, chạy khoảng 20 giây trên CPU với server
  local; ở `fault=0.2` lâu hơn vì backoff.
