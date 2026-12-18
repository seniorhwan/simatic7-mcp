# Changelog

All notable changes to `simatic7-mcp` (`simatic-s7-classic-mcp`) are documented in this file.

## [3.2.0] - 2026-12-10

### Added
- **60-Second Zero-Hardware Interactive Demo (`simatic-s7-mcp demo`)**: Self-contained 6-stage terminal walkthrough running locally on macOS, Linux, and Windows without Siemens software or physical hardware (Pure-LAD conversion, unsafe AI safety-relay write blocked, bounded invariant prover, RFC 1006 loopback I/O shadow replay, RFC 8032 Ed25519 sign-off + safe-state interlocks, and IEC 62443 audit tamper detection). Supports `--json` and `--no-color`.
- **Siemens S7-1200 / S7-1500 S7comm (PUT/GET) Support**:
  - Added `S7_PLC_PROFILES` and `resolve_plc_profile()` supporting `S7-300`, `S7-400`, `S7-1200`, and `S7-1500`.
  - Automatic `S7_BASIC`-first TSAP ordering for `rack=0, slot=0/1` and up to 960-byte PDU negotiation.
  - Actionable S7comm item return-code diagnostics (`describe_s7_item_return_code`) translating `0x03` (PUT/GET disabled), `0x05` / `0x0A` (Optimized DB access / missing DB), and `0x8104` (classic block/SZL unavailable on S7-1200/1500).
  - `EnhancedS7LoopbackServer(..., put_get_only=True)` simulation mode for CI verification of S7-1200/1500 targets.
- **MCP 2026-07-28 Spec Alignment & Onboarding**:
  - Added dual MCP Python SDK v2 (`mcp.server.MCPServer`, `mcp.server.mcpserver.exceptions.ToolError`) and SDK v1 (`FastMCP`) compatibility (`mcp>=1.6.0,<3.0.0`).
  - Added protocol-level `ToolError` (`isError: true`) wrapper at the MCP server registration boundary (preserving full compact JSON diagnostics while keeping `APPROVAL_REQUIRED` staging pauses as structured non-error results and direct Python calls backward-compatible).
  - Enforced strict `stderr`-only structured logging (`--log-level` / `S7_LOG_LEVEL`) to guarantee clean STDIO JSON-RPC streams on `stdout`.
  - Added **Streamable HTTP** transport (`--transport streamable-http --host 127.0.0.1 --port 8000 --http-path /mcp`) with localhost-first binding and non-loopback security warnings.
  - Added concise `Args:` parameter descriptions on the 4+1 gateway tools (keeping upfront schema strictly `<600` tokens) and on-demand per-parameter schema descriptions in `s7_discover(detail="schema")`.
  - Added **Claude for Desktop** (`init-client --client claude-desktop` with macOS/Linux/Windows paths), **MCP Inspector** debugging guide, root `llms.txt`, and reusable Agent Skill (`skills/simatic-s7-plc/SKILL.md`).
- **Downloadable Vector PLC Documentation PDFs (`s7_export_documentation_pdf` & `s7://documents/{doc_id}.pdf`)**:
  - Added pure-Python PDF 1.4 vector generator (`simatic_s7_mcp/pdf_docs.py`, zero third-party dependencies, `FlateDecode` zlib compression, clickable native PDF Outlines/Bookmarks, A4 Portrait + A4 Landscape LAD sheets, running `Page X of Y` footers).
  - Renders true vector graphical Ladder Diagrams (LAD/KOP) from `lad_converter`'s Boolean Contact Graph AST (power rails, NO/NC/Edge contacts, parallel OR branches, comparators, S5 timers, counters, MOVE/Math/SR/RS/CALL boxes, rounded Bézier coils, blue symbolic tags & monospace S7 addresses).
  - Compiles complete engineering dossiers: Cover & KPIs, Hardware Rack/MLFB & I/O Contract, Global Symbol Table + per-block local variable interfaces, DB & UDT exact S7 `byte.bit` offsets, Operand Cross-Reference Matrix (with `DOUBLE COIL` alerts) & Block Call Graph, SCL/S7-GRAPH/FBD listings, Static Safety Audit / FAT / IEC 62443 Audit Ledger (with secret redaction), and verbatim SHA-256 source appendix.
  - Added confined `PDFDocumentStore`, binary MCP Resource `s7://documents/{doc_id}.pdf` (`mime_type="application/pdf"`), optional `include_base64=True`, `s7_generate_handover_package(generate_pdf=True)`, and CLI `simatic-s7-mcp export-pdf [--demo]`.
- **Distribution & Open-Source Polish**:
  - Added GitHub Actions PyPI Trusted Publishing release workflow (`release.yml`), official MCP Registry manifest (`server.json`), `SECURITY.md`, `CONTRIBUTING.md`, `CHANGELOG.md`, and GitHub issue templates.
  - Rewrote `README.md` with safety-first positioning, honest PLC compatibility matrix, Mermaid architecture diagram, and `uvx` client configs.

### Fixed
- Fixed `flake8` CI lint failures (11 unused imports and missing `canonical_json` import in `safety-policy-init`).
- Fixed `_load_fresh_virtual_plc` calling non-existent `VirtualS7PLC.load_symbols()` instead of `set_symbols()`.
- Fixed `VirtualS7PLC.set_symbols()` to accept both `"symbol"` and `"name"` keys in symbol list dictionaries.

## [3.1.0] - 2026-12-09

### Added
- **Industrial OT Safety Gate**: Engineer-owned SHA-256-pinned Plant Safety Policy, lowered-IR static hazard analyzer (`OPN DB`, symbolic aliases, unbounded SCL loops), bounded safety invariant prover + adversarial fuzzer, live read-only I/O shadow replay, pure-Python RFC 8032 Ed25519 human approval tickets, fail-closed SQLite WAL ticket ledger, live machine-safe-state interlocks, and hash-chained IEC 62443 audit ledger.
- **Token-Optimized MCP Surface**: Static 4-tool Progressive Gateway (396 tokens, 97.1% upfront reduction), TOON table encoding, 4 KB response governor with lossless disk artifact offloading, and opt-in AST-sandboxed Python Code Mode.
