# Architecture Record · Day 24 · Track 3

## 1. System overview

Hệ thống xử lý từng ca khiếu nại từ `inputs/<case_id>.json` theo kiến trúc điều phối đa agent bất đồng bộ (`CoordinatorAgent` -> các specialist chạy song song qua `asyncio.gather` -> `VerifierAgent`), giao tiếp dữ liệu duy nhất thông qua `ResilientGateway` kết nối tới MCP Evidence Gateway (`day24 mock-server`):

```text
inputs/<case_id>.json
   │
   ▼
CoordinatorAgent (task_assigned)
   ├── OrderAgent     ──► get_order, get_order_items
   ├── PaymentAgent   ──► get_payments
   ├── RefundAgent    ──► get_refunds
   └── ShipmentAgent  ──► get_shipment
           │  (tất cả đi qua ResilientGateway: idempotency + retry + cache âm)
           ▼
CoordinatorAgent (handoff) ──► VerifierAgent
   │                              ├── phát hiện conflict / kiểm tra policy ──► PolicyAgent (get_policy)
   │                              └── đối chiếu rule, tính hoàn tiền, kiểm tra linkage
   ▼
outputs/<case_id>.json + traces/trace.jsonl (verification_completed)
```

## 2. Agent ownership

| Actor | Input | Trách nhiệm | Output/handoff |
| --- | --- | --- | --- |
| `coordinator` | Object case (`case_id`, `customer_id`, `referenced_order_ids`, `received_at`, `customer_message`) | Phân loại intent ban đầu, gán nhiệm vụ cho 4 specialist song song, phát `task_assigned` và `handoff` sang `verifier`. | Giao `EvidenceBundle` đã thu thập cho `verifier`. |
| `order_agent` | `case_id`, `order_id` | Chỉ gọi `get_order` và `get_order_items` để lấy trạng thái đơn hàng và danh sách item (`price`, `freight_value`, `shipping_limit_date`, `seller_id`). | Cập nhật `bundle.order`, `bundle.items`, ghi `tool_result_consumed`. |
| `payment_agent` | `case_id`, `order_id` | Chỉ gọi `get_payments` để kiểm tra số giao dịch, `authorization_id`, `payment_value` và trạng thái `captured`. | Cập nhật `bundle.payments`, ghi `tool_result_consumed`. |
| `shipment_agent` | `case_id`, `order_id` | Chỉ gọi `get_shipment` để lấy thông tin tracking thực tế (`delivered_at`, `estimated_delivery_date`, `handed_to_carrier_at`, `carrier_id`). | Cập nhật `bundle.shipment`, ghi `tool_result_consumed`. |
| `refund_agent` | `case_id`, `order_id` | Chỉ gọi `get_refunds` để kiểm tra các yêu cầu hoàn tiền (`pending`, `failed`, `completed`, `expected_by`). | Cập nhật `bundle.refunds`, ghi `tool_result_consumed`. |
| `policy_agent` | `case_id`, `topic` | Chỉ gọi `get_policy(topic)` khi `verifier` cần tra quy tắc nghiệp vụ (`refund`, `refund_sla`, `payments`, `late_delivery`, `data_sources`). | Lưu policy vào `bundle.policies`, phát `tool_result_consumed` và `policy_decided`. |
| `verifier` | `EvidenceBundle` đầy đủ | Phát hiện `data_conflicts`, áp dụng chính sách ưu tiên nguồn, phân loại 1 trong 11 `primary_issue`, tính số tiền hoàn và kiểm tra invariant trước khi trả kết quả. | Kết quả JSON chuẩn `day24-l3a-output-v2` và sự kiện `verification_completed`. |

Nguyên tắc phân quyền: mỗi specialist chỉ gọi đúng tool thuộc domain của mình, không agent nào được phép đọc file trực tiếp từ `mock-data/` hay gọi chéo sang domain không liên quan.

## 3. Giao tiếp giữa các agent

- **Message envelope & correlation:** Toàn bộ dữ liệu trao đổi trong một ca được gom vào `EvidenceBundle` gắn chặt với `case_id` duy nhất. Mọi hàm `gateway.call(..., case_id=bundle.case_id, ...)` và `trace.emit(case_id=bundle.case_id, ...)` đều truyền kèm `case_id` để khóa phạm vi dữ liệu.
- **Điều kiện handoff:** `CoordinatorAgent` chỉ phát `handoff` sang `VerifierAgent` sau khi `asyncio.gather` của 4 specialist (`order_agent`, `payment_agent`, `refund_agent`, `shipment_agent`) hoàn tất toàn bộ.
- **Timeout & chống lặp:** Mỗi lời gọi MCP chịu giới hạn `call_timeout=60.0s` ở `RetryPolicy`, tối đa `3` lần thử với backoff lũy tiến có jitter. Luồng điều phối là đồ thị một chiều (`Coordinator` -> `Specialists` -> `Verifier`), không có vòng lặp gọi lại giữa các specialist.
- **Trace sạch:** Chỉ ghi nhận sự kiện quan sát được (`task_assigned`, `tool_result_consumed`, `policy_decided`, `handoff`, `verification_completed`) cùng `decision_code` và `evidence_refs`; tuyệt đối không ghi prompt hay suy luận nội bộ vào trace.

## 4. Evidence lifecycle

1. **Xác thực phản hồi:** Mọi phản hồi từ MCP Gateway đều được `EvidenceGateway.call` kiểm tra qua JSON Schema `mcp-evidence-response-v1.schema.json` trước khi trả về cho agent.
2. **Lưu và liên kết trace:** Ngay khi nhận phản hồi, `EvidenceBundle.record_tool` lưu `evidence_ref` theo domain/topic và phát ngay sự kiện `tool_result_consumed` với đúng `actor`, `tool_name` và `[evidence_ref]`.
3. **Chọn lọc vào output:** `VerifierAgent._select_refs` chỉ đưa các `evidence_ref` thực sự tham gia vào lập luận của ca vào `output.evidence_refs` và `claim_assessments[0].evidence_refs` (tránh trích dẫn thừa các domain không liên quan).
4. **Cô lập giữa các ca:** Sau khi kết thúc từng ca, CLI gọi `gateway.forget_case(case_id)` để xóa sạch cache idempotency của ca đó, đảm bảo không bao giờ dùng lại `evidence_ref` giữa các ca khác nhau.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Có: tối đa 3 lần, exponential backoff + jitter, `call_timeout` 60s (`resilience.py`) | Hết lần retry thì `GatewayError(transient)`, case ra `insufficient_evidence` (`fallback.py`) | `verification_completed`, `FALLBACK_TOOL_TRANSIENT` |
| Not found | Không: cache âm theo idempotency key | `try_call` để agent hạ cấp kết luận, hoặc fallback của CLI | `FALLBACK_TOOL_NOT_FOUND` |
| Response sai evidence contract | Không | Fallback, không dùng dữ liệu đó | `FALLBACK_TOOL_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng | Failover qua provider kế tiếp, circuit breaker (`llm_gateway.py`) | Rule fallback bắt buộc | Không trace prompt; ghi `provider` vào attributes nếu cần |
| Source conflict | Không retry (lỗi dữ liệu nguồn, không phải lỗi mạng) | `VerifierAgent._detect_conflicts` gọi `get_policy(topic="data_sources")`, chọn `shipment` làm nguồn chuẩn và ghi vào `data_conflicts`. | `policy_decided` (`POLICY_DATA_SOURCES`), `verification_completed` |
| Invalid specialist result | Không retry với cùng tham số | Nếu thiếu `order` hoặc thiếu dữ liệu thiết yếu thì trả `insufficient_evidence` / `needs_investigation`, hoàn tiền `0.0` BRL, leo thang xử lý thủ công. | `verification_completed` (`INSUFFICIENT_EVIDENCE` hoặc `FALLBACK_*`) |

Kiểm thử offline: `day24 simulate` và `pytest` (xem `docs/resilience.md`).

Retry phải có giới hạn và idempotent. Không chuyển missing evidence thành dữ liệu phỏng đoán.

## 6. Verification invariants

Trước khi xuất kết quả từ `VerifierAgent._build_output` và ghi ra `outputs/<case_id>.json`:
- **Schema:** Đối chiếu toàn bộ payload qua `contracts.validate_output` theo `l3a-output-v2.schema.json`.
- **Entity scope:** `affected_entities` (`order_ids`, `item_ids`, `seller_ids`, `payment_references`, `shipment_ids`) chỉ chứa ID lấy từ phản hồi MCP của chính `case_id` đó (ví dụ đơn `unavailable` có `items: []` thì `seller_ids` rỗng).
- **Evidence ownership & linkage:** Mọi `evidence_ref` trong `output.evidence_refs` và `claim_assessments` đều đã được phát `tool_result_consumed` trong cùng `case_id` và tối đa 30 refs không trùng lặp.
- **Money totals & consistency:** Tổng `recommended_refund_brl` bằng tổng `amount_brl` trong `refund_lines`; ca `no_action` hoặc `needs_investigation` luôn có mức hoàn `0.0` BRL; ca trễ hạn chỉ hoàn `freight_value`, ca hủy/hết hàng hoàn đủ `captured_total`, ca thu thừa hoàn phần chênh lệch.
- **Confidence bounds:** Giá trị `confidence` nằm trong đoạn `[0, 1]`, được gán thấp hơn ở ca thiếu dữ liệu/nghi ngờ và cao hơn ở ca có đủ chứng cứ đối chiếu khớp hoàn toàn.

## 7. Reproducibility

- **Cấu hình & Mô hình:** Chạy hoàn toàn deterministic trên CPU với `LLM_PROVIDER=` (trống, không gọi LLM ngoài), `Python 3.12.10`, thư viện cố định trong `pyproject.toml` (`httpx2>=2,<3`, `jsonschema>=4.25,<5`, `mcp>=2,<3`, `python-dotenv>=1.1,<2`, `ag-ui-protocol>=1,<2`, `uvicorn>=0.30`).
- **Concurrency & Retry:** Trong mỗi ca, 4 specialist đọc MCP song song bằng `asyncio.gather`; giữa các ca chạy tuần tự qua `day24 run`. `RetryPolicy` mặc định: `max_attempts=3`, `base_delay=0.5s`, `max_delay=8.0s`, `jitter=0.25`, `call_timeout=60.0s`.
- **Lệnh chạy lại toàn bộ:**
  1. `.\.venv\Scripts\day24.exe mock-server --port 8780`
  2. `.\.venv\Scripts\day24.exe run --note "final"`
  3. `.\.venv\Scripts\day24.exe validate`
  4. `.\.venv\Scripts\day24.exe package`
  5. `.\.venv\Scripts\day24.exe verify --mssv 2A202603941`
- **Bảo mật:** Không lưu `MCP_API_KEY` hay nội dung `.env` trong mã nguồn và tài liệu.
