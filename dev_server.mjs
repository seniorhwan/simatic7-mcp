import http from "node:http";

const PORT = Number(process.env.PORT || 3000);
const HOST = process.env.HOST || "0.0.0.0";

const STATUS_PAYLOAD = {
  ok: true,
  service: "simatic-s7-classic-mcp",
  version: "3.0.0",
  mode: "headless-python-mcp",
  ui_removed: true,
  entrypoint: "python3 simatic_s7_mcp_server.py --mode read-write",
  cli_commands: ["doctor", "init-client --client all"],
  note: "Pure Python headless Siemens SIMATIC STEP 7 Classic MCP server for autonomous AI agents. Connect via MCP stdio.",
};

const server = http.createServer((req, res) => {
  res.writeHead(200, {
    "Content-Type": "application/json; charset=utf-8",
    "Cache-Control": "no-store",
  });
  res.end(JSON.stringify(STATUS_PAYLOAD, null, 2));
});

server.listen(PORT, HOST, () => {
  console.log(`SIMATIC STEP 7 Classic MCP headless health responder listening on http://${HOST}:${PORT}`);
});
