"""Minimal MCP Apps Host demo serving `review.html` in a sandboxed iframe."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from mcp import Client
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from advanced.mcp_apps.server import REVIEW_URI, create_server

HOST_HTML = """<!DOCTYPE html>
<html lang="vi">
<head>
  <meta charset="utf-8" />
  <title>MCP Apps Host · Case Review</title>
  <style>
    body { margin: 0; font-family: system-ui, sans-serif; background: #0f172a; color: #e2e8f0; }
    header { display: flex; gap: 12px; align-items: center; padding: 12px 18px; background: #1e293b; border-bottom: 1px solid #334155; }
    select, button { padding: 7px 12px; border-radius: 6px; border: 1px solid #475569; background: #0f172a; color: #f8fafc; font-size: 13px; }
    button { background: #2563eb; border-color: #2563eb; cursor: pointer; font-weight: 600; }
    main { padding: 16px; display: grid; grid-template-columns: 1fr; gap: 12px; max-width: 1080px; margin: 0 auto; }
    iframe { width: 100%; min-height: 640px; border: 1px solid #334155; border-radius: 10px; background: #f6f7f9; }
    .meta { font-size: 12px; color: #94a3b8; }
  </style>
</head>
<body>
  <header>
    <strong>MCP Apps Host</strong>
    <select id="case-select"></select>
    <button id="load-btn" type="button">Review Case</button>
    <span id="host-status" class="meta">Initializing...</span>
  </header>
  <main>
    <iframe id="app-frame" sandbox="allow-scripts"></iframe>
  </main>
  <script>
    const frame = document.getElementById("app-frame");
    const select = document.getElementById("case-select");
    const status = document.getElementById("host-status");
    let frameReady = false;

    async function initHost() {
      const res = await fetch("/api/cases");
      const cases = await res.json();
      cases.slice(0, 30).forEach(c => {
        const opt = document.createElement("option");
        opt.value = c.case_id;
        opt.textContent = c.case_id + " · " + c.primary_issue + " (" + c.case_status + ")";
        select.appendChild(opt);
      });
      const htmlRes = await fetch("/api/resource");
      const payload = await htmlRes.json();
      frame.srcdoc = payload.html;
      status.textContent = "Loaded " + cases.length + " cases";
    }

    window.addEventListener("message", async (event) => {
      if (event.source !== frame.contentWindow) return;
      const msg = event.data;
      if (!msg || typeof msg !== "object") return;
      if (msg.method === "ui/initialize") {
        frame.contentWindow.postMessage({
          jsonrpc: "2.0",
          id: msg.id,
          result: { protocolVersion: "2026-01-26", hostCapabilities: {} }
        }, "*");
        frameReady = true;
      } else if (msg.method === "ui/notifications/initialized") {
        if (select.value) loadCase(select.value);
      } else if (msg.method === "ui/notifications/size-changed") {
        const h = (msg.params && msg.params.height) || 640;
        frame.style.height = Math.max(520, h + 24) + "px";
      } else if (msg.method === "tools/call") {
        const r = await fetch("/api/call", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(msg.params)
        });
        const data = await r.json();
        frame.contentWindow.postMessage({ jsonrpc: "2.0", id: msg.id, result: data }, "*");
      }
    });

    async function loadCase(caseId) {
      if (!frameReady) return;
      status.textContent = "Reviewing " + caseId + "...";
      frame.contentWindow.postMessage({
        jsonrpc: "2.0",
        method: "ui/notifications/tool-input",
        params: { arguments: { case_id: caseId } }
      }, "*");
      const r = await fetch("/api/call", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: "review_case", arguments: { case_id: caseId } })
      });
      const result = await r.json();
      frame.contentWindow.postMessage({
        jsonrpc: "2.0",
        method: "ui/notifications/tool-result",
        params: result
      }, "*");
      status.textContent = "Reviewed " + caseId;
    }

    document.getElementById("load-btn").addEventListener("click", () => loadCase(select.value));
    initHost();
  </script>
</body>
</html>
"""


def create_host_app(root: Path | None = None) -> Starlette:
    repo_root = (root or Path.cwd()).resolve()
    mcp_server = create_server(repo_root)

    async def index(_: Request) -> HTMLResponse:
        return HTMLResponse(HOST_HTML)

    async def api_cases(_: Request) -> JSONResponse:
        async with Client(mcp_server) as client:
            res = await client.call_tool("list_cases", {})
            return JSONResponse((res.structured_content or {}).get("result", []))

    async def api_resource(_: Request) -> JSONResponse:
        async with Client(mcp_server) as client:
            res = await client.read_resource(REVIEW_URI)
            return JSONResponse(
                {"mime_type": res.contents[0].mime_type, "html": res.contents[0].text}
            )

    async def api_call(request: Request) -> JSONResponse:
        body: dict[str, Any] = await request.json()
        async with Client(mcp_server) as client:
            res = await client.call_tool(body["name"], body.get("arguments") or {})
            payload = {
                "content": [{"type": "text", "text": c.text} for c in res.content if hasattr(c, "text")],
                "structuredContent": res.structured_content,
                "isError": bool(res.is_error),
            }
            return JSONResponse(payload)

    return Starlette(
        routes=[
            Route("/", index),
            Route("/api/cases", api_cases),
            Route("/api/resource", api_resource),
            Route("/api/call", api_call, methods=["POST"]),
        ]
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(create_host_app(), host="127.0.0.1", port=8785)
