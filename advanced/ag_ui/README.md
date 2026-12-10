# Bonus 2 · AG-UI (Two-Pane Investigation + Chat)

## Cấu trúc
- `app.py`: Ứng dụng web Starlette/AG-UI với `ObservingGateway` (bọc `ResilientGateway` đẩy `TOOL_CALL_*` mà không lộ payload thô) và `ObservingTrace` (ghi `traces/agui-trace.jsonl` riêng biệt, đẩy `STEP_*` và `STATE_DELTA`).
- `test_ag_ui.py`: Kiểm thử thứ tự SSE event, JSON Patch (`STATE_SNAPSHOT` + `STATE_DELTA`), chat nối tiếp theo `threadId`, và xử lý lỗi `RUN_ERROR`.

## Cách chạy
```powershell
# Chạy test
.\.venv\Scripts\python.exe -m pytest -q advanced/ag_ui/test_ag_ui.py

# Chạy server AG-UI (cần mock-server đang bật)
.\.venv\Scripts\python.exe -m advanced.ag_ui.app
```

## Trả lời câu hỏi thảo luận
1. **Vì sao `TOOL_CALL_RESULT` chỉ nên mang tóm tắt (`evidence_ref`, `domain`) thay vì toàn bộ dữ liệu?**
   Để tránh rò rỉ dữ liệu khách hàng/giao dịch thô qua stream SSE ra trình duyệt và giữ băng thông stream gọn nhẹ, chỉ truyền đủ metadata cho thanh tiến trình.
2. **`STATE_SNAPSHOT` so với `STATE_DELTA`: khi nào nên gửi lại snapshot?**
   Gửi `STATE_SNAPSHOT` khi bắt đầu phiên hoặc khi client reconnect mất đồng bộ; trong quá trình chạy bình thường chỉ gửi `STATE_DELTA` (JSON Patch) cho từng bước để tiết kiệm payload.
3. **Nếu người dùng đóng tab giữa chừng, backend nên làm gì với lần điều tra đang chạy?**
   Backend nên bắt `asyncio.CancelledError` hoặc tín hiệu ngắt kết nối của HTTP stream để hủy task đang chạy dở (hoặc cho hoàn tất có giới hạn timeout nếu cần lưu trạng thái nhưng không giữ kết nối SSE treo).
