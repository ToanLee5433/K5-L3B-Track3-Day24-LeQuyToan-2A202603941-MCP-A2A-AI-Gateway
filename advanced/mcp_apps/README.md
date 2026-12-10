# Bonus 1 · MCP Apps (`case-review`)

## Cấu trúc
- `server.py`: MCP server `case-review` dùng `mcp.server.apps.Apps`, chỉ đọc `outputs/` và `traces/trace.jsonl`, hỗ trợ `review_case`, `flag_case` (`visibility=["app"]`), `list_cases`, `list_flagged`.
- `review.html`: Giao diện tự chứa, trao đổi với host qua `postMessage` (`ui/initialize`, `ui/notifications/initialized`, `ui/notifications/tool-input`, `ui/notifications/tool-result`, `tools/call`, `ui/notifications/size-changed`), chỉ render bằng `textContent`.
- `host_demo.py`: Mini host HTTP phục vụ `review.html` trong iframe `sandbox="allow-scripts"` để duyệt trực tiếp trên trình duyệt.
- `test_mcp_apps.py`: Kiểm thử in-process bằng `mcp.Client`.

## Cách chạy
```powershell
# Chạy test
.\.venv\Scripts\python.exe -m pytest -q advanced/mcp_apps/test_mcp_apps.py

# Mở demo UI trên trình duyệt tại http://127.0.0.1:8785
.\.venv\Scripts\python.exe -m advanced.mcp_apps.host_demo
```

## Trả lời câu hỏi thảo luận
1. **Vì sao tách server duyệt khỏi Evidence Gateway?**
   Vì Evidence Gateway chịu trách nhiệm truy xuất dữ liệu gốc và ghi audit log có ký `evidence_ref` cho bài làm; server duyệt chỉ đọc kết quả đầu ra và trace để kiểm tra tính hợp lệ, tránh lộ quyền ghi/gọi nguồn dữ liệu gốc hoặc vô tình tạo thêm `evidence_ref` giả.
2. **Khi nào nên để con người duyệt trước khi hoàn tiền?**
   Khi `confidence` thấp (ví dụ dưới `0.85`), số tiền hoàn lớn vượt ngưỡng rủi ro của đơn hàng, hoặc ca xuất hiện `data_conflicts` giữa các nguồn dữ liệu (cần kiểm tra lại nguồn ưu tiên).
3. **Dữ liệu nào không được phép đi qua kênh `postMessage`?**
   Không được gửi API key (`MCP_API_KEY`, `ANTHROPIC_API_KEY`), biến `.env`, prompt hệ thống, chain-of-thought nội bộ, hoặc dữ liệu thô nhạy cảm ngoài phần tóm tắt cần cho người duyệt.
