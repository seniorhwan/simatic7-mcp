# Simatic7-MCP — Safety-Gated Siemens PLC MCP Server

[![CI](https://github.com/seniorhwan/simatic7-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/seniorhwan/simatic7-mcp/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/simatic-s7-classic-mcp)](https://pypi.org/project/simatic-s7-classic-mcp/)
[![Python 3.10–3.13](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12%20%7C%203.13-blue)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![MCP Compatible](https://img.shields.io/badge/MCP-2026--07--28%20%7C%20stdio%20%2B%20Streamable%20HTTP-purple)](https://modelcontextprotocol.io)

**A pure-Python Model Context Protocol (MCP) server for Siemens S7-300, S7-400, S7-1200, S7-1500, and built-in Virtual S7 PLCs — engineered so an AI agent can never push an unverified change to a live factory controller.**

Works with **Claude for Desktop, Claude Code, VS Code / GitHub Copilot, Cursor, OpenAI Codex, and Google Antigravity** on **macOS, Linux, and Windows**. Compatible with both **MCP Python SDK v2 (`MCPServer`)** and **SDK v1 (`FastMCP`)**, with protocol-level `ToolError` (`isError: true`) reporting, strict `stderr`-only logging, and **STDIO + Streamable HTTP (`/mcp`)** transports.

> **Why would any senior PLC engineer let an AI agent near a Siemens PLC?**
> Because by default, the AI **cannot** write to a live production PLC. Every change is staged offline, checked by a lowered-IR static hazard analyzer (blocking locked E-Stop/F-block/safety-output writes and unbounded loops), tested by a bounded safety invariant prover + Virtual PLC FAT, replayed against live read-only plant I/O in shadow mode, signed out-of-band by a human engineer with **RFC 8032 Ed25519** (the MCP server holds only the public key), gated by live **machine-safe-state interlock tags**, and logged to a tamper-evident **IEC 62443 SHA-256 hash-chained audit ledger**.

---

## Try It in 60 Seconds (Zero Siemens Hardware Required)

Run the 6-stage interactive demo locally on macOS, Linux, or Windows — no Siemens license, STEP 7 install, or physical PLC needed:

```bash
uvx simatic-s7-classic-mcp demo
# Or from source:
pip install -e . && simatic-s7-mcp demo
```

```text
============================================================================
  SIMATIC7-MCP — 60-Second Zero-Hardware Industrial Safety & PLC Demo
  No Siemens license or physical PLC required (macOS / Linux / Windows)
============================================================================

  [  PASS  ] Stage 1/6 — Pure Siemens LAD Conversion (STL -> Pure LAD) (1.0 ms)
             Converted S7-300 conveyor seal-in STL into 100% pure STEP 7 LAD (1 network checked, 0 violations).

  [BLOCKED ] Stage 2/6 — Hallucinated AI Safety Overwrite Caught by OT Safety Gate (14.2 ms)
             Blocked unsafe AI edit before staging (detected: LOCKED_SAFETY_IO_WRITE, UNBOUNDED_SCL_LOOP). Approval ticket minting is cryptographically impossible.

  [  PASS  ] Stage 3/6 — Lowered-IR Hazard Check + Bounded Safety Invariant Prover (8.7 ms)
             Staged cr_498d1ffdab86 (fingerprint s7proj:sha25..., 0 blocking hazards, bounded invariant prover + fuzzer PASSED).

  [  PASS  ] Stage 4/6 — Read-Only Live S7comm I/O Shadow Replay & Review Dossier (5.2 ms)
             Captured 3 read-only cycles from RFC 1006 loopback PLC onto isolated VirtualS7PLC (0 live writes); generated 51-line Review Dossier.

  [VERIFIED] Stage 5/6 — RFC 8032 Ed25519 Human Sign-Off + Live Safe-State Interlock (17.1 ms)
             Blocked deploy while conveyor ran at 12.5 m/s; at standstill, MCP server verified single-use Ed25519 ticket with public key only and consumed it in SQLite WAL.

  [VERIFIED] Stage 6/6 — IEC 62443 Hash-Chained Audit Ledger & Tamper Detection (1.0 ms)
             Verified 2 SHA-256 linked audit entries; 1-character log edit immediately flagged as TAMPERED.
----------------------------------------------------------------------------
  Result: ALL 6 STAGES VERIFIED in 530 ms
============================================================================
```

---

## Honest Siemens PLC Compatibility Matrix

No marketing fluff — here is exactly what works on each Siemens target:

| Capability | Virtual S7 PLC (Built-In) | S7-300 / S7-400 (STEP 7 Classic) | S7-1200 / S7-1500 (S7comm PUT/GET) |
| :--- | :---: | :---: | :---: |
| **Default Rack / Slot & Max PDU** | Loopback TCP | Rack `0`, Slot `2` / `3` (`240`–`480B`) | Rack `0`, Slot `1` (`240`–`960B`, `S7_BASIC`) |
| **Live Tag Read / Batch / Watch Tables / Historian** | Full | Full (`I`/`Q`/`M`/`DB`/`T`/`C`) | Full (`I`/`Q`/`M` + **non-optimized DBs**)¹ |
| **Live Tag Write (OT Safety Gate + Ed25519)** | Full | Full | Full (**non-optimized DBs**)¹ |
| **Read-Only Live I/O Shadow Replay** | Full | Full | Full¹ |
| **Pure-LAD / FBD / SCL / S7-GRAPH Authoring & FAT** | Full | Full (incl. Windows COM & S7-PLCSIM) | Offline logic/SCL simulation |
| **Classic MC7 Block Upload / Download & Auto-Rollback** | Full | Full | Not supported (use TIA Portal / S7commPlus) |
| **Classic SZL `0x00A0` Diagnostic Buffer Decode** | Full | Full | Not supported (returns `0x8104` cleanly) |
| **Offline HW Config `.cfg` & ET 200M I/O Contract** | Full | Full | S7-300/400/ET 200M catalog |

> ¹ **S7-1200 / S7-1500 Prerequisites:** In TIA Portal CPU Properties, enable **Protection & Security → Permit access with PUT/GET communication from remote partner**, and uncheck **Optimized block access** on any Data Blocks you want to read or write over S7comm. If either setting is off, `simatic7-mcp` decodes the exact Siemens error code (`0x03`, `0x05`, `0x0A`, `0x8104`) into an actionable remediation message.

---

## Quick Setup for AI Coding Clients (Safe Read-Only Default)

All client configs start with live PLC writes **disabled** (`S7_WRITES_ENABLED=false`) and use the 4-tool static gateway (`513` tokens upfront, including per-parameter descriptions).

### Claude for Desktop (`claude_desktop_config.json`)
Add to your Claude for Desktop config file:
- **macOS:** `~/Library/Application Support/Claude/claude_desktop_config.json`
- **Linux:** `~/.config/Claude/claude_desktop_config.json`
- **Windows:** `%APPDATA%\Claude\claude_desktop_config.json`

```json
{
  "mcpServers": {
    "simatic-s7-classic": {
      "command": "uvx",
      "args": ["simatic-s7-classic-mcp", "--mode", "read-only"],
      "env": {
        "S7_WRITES_ENABLED": "false"
      }
    }
  }
}
```
Restart Claude for Desktop after saving (or generate it automatically with `simatic-s7-mcp init-client --client claude-desktop`).

### Claude Code
```bash
claude mcp add simatic-s7-classic -- uvx simatic-s7-classic-mcp --mode read-only
```

### VS Code (`.vscode/mcp.json`) / Cursor (`.cursor/mcp.json`)
```json
{
  "servers": {
    "simatic-s7-classic": {
      "type": "stdio",
      "command": "uvx",
      "args": ["simatic-s7-classic-mcp", "--mode", "read-only"],
      "env": {
        "S7_WRITES_ENABLED": "false"
      }
    }
  }
}
```

### Generate Configs Automatically (Claude Desktop, Claude Code, VS Code, Codex, Antigravity)
```bash
simatic-s7-mcp init-client --client all
simatic-s7-mcp doctor
```

### Debugging with MCP Inspector & Strict `stderr` Logging
Inspect every tool, schema, resource, prompt, and protocol `ToolError` interactively with the official MCP Inspector:

```bash
npx @modelcontextprotocol/inspector uvx simatic-s7-classic-mcp --mode read-only --log-level INFO
```
All server logs route strictly to `stderr` (`--log-level DEBUG|INFO|WARNING|ERROR` or `S7_LOG_LEVEL`), keeping STDIO JSON-RPC on `stdout` 100% clean. Hard execution failures raise protocol-level MCP `ToolError` (`isError: true`) with compact JSON diagnostics inside (pass `--no-protocol-errors` if you need legacy non-error JSON responses).

### Remote / OT Jump-Host Streamable HTTP (`/mcp`)
For isolated OT engineering jump-hosts or Docker containers, run the MCP 2026-07-28 **Streamable HTTP** transport (bound to `127.0.0.1` by default):

```bash
simatic-s7-mcp --transport streamable-http --host 127.0.0.1 --port 8000 --http-path /mcp --mode read-only
```
> **Security Note:** Always keep `--host 127.0.0.1` unless placed behind an authenticated TLS reverse proxy (Nginx/Caddy/Traefik) with strict `Origin` allow-listing and OT firewall rules.

### AI-Native Docs & Reusable Agent Skill
- **[`llms.txt`](llms.txt)** — Machine-readable index of architecture, CLI commands, 44 tools, 6 resources, and Siemens S7comm rules for LLMs.
- **[`skills/simatic-s7-plc/SKILL.md`](skills/simatic-s7-plc/SKILL.md)** — Drop-in Agent Skill teaching Claude Code, Cursor, Codex, and Antigravity the fail-closed Siemens PLC engineering, commissioning, and PDF documentation workflow.

### Downloadable Vector PLC Documentation PDFs (Zero Dependencies)
AI agents can export complete, printable engineering dossiers directly as compressed PDF 1.4 documents — with **true vector graphical Ladder Diagrams (LAD/KOP)** on A4 Landscape pages, full global & local variable tables (`VAR_INPUT`/`VAR_OUTPUT`/`VAR_IN_OUT`/`VAR`/`VAR_TEMP`), Data Block & UDT exact S7 `byte.bit` offsets, Operand Cross-Reference Matrix (highlighting `DOUBLE COIL` hazards), Block Call Graph, Hardware Rack/MLFB & I/O Contract, SCL/S7-GRAPH/FBD logic, Static Safety Audit, FAT Certificate, IEC 62443 Audit Ledger (secret-redacted), native PDF Outlines/Bookmarks, and verbatim SHA-256 source code appendix:

```bash
# Generate a demo vector PLC documentation PDF immediately (zero hardware required)
simatic-s7-mcp export-pdf --demo --output ./plc_dossier.pdf
```

- **MCP Tool:** `s7_export_documentation_pdf` (works safely in `--mode read-only` inside the confined workspace `docs/` store; also available via `s7_generate_handover_package(generate_pdf=True)`).
- **Binary Download Resource:** `s7://documents/{doc_id}.pdf` (`mime_type="application/pdf"` returning raw PDF bytes) plus optional inline `include_base64=True`.

<details>
<summary><strong>Windows STEP 7 Classic + S7-PLCSIM COM Support (Optional)</strong></summary>

```bash
pip install "simatic-s7-classic-mcp[windows]"
```
Enables the sub-15 ms persistent 32-bit SysWOW64 COM worker for `Simatic.Simatic` and `S7wspsmx.S7ProSim.1` alongside the cross-platform RFC 1006 S7comm engine.

</details>

---

## Industrial OT Safety Architecture

```mermaid
flowchart LR
    AI["AI Coding Agent<br/>(Claude / VS Code / Cursor)"] --> GW["4-Tool Static Gateway<br/>(~396 tokens, cache-safe)"]
    GW --> STAGE["Offline Staging<br/>Pure LAD / SCL / HW I/O Contract"]
    STAGE --> GATE["OT Safety Gate<br/>1. Lowered-IR Static Hazards<br/>2. Bounded Invariant Prover + Fuzzer<br/>3. Read-Only Live I/O Shadow Replay"]
    GATE -->|"Unsafe (E-Stop / F-Block / Loop)"| BLOCK["BLOCKED<br/>No ticket possible"]
    GATE -->|"PASS -> Review Dossier"| HUMAN["Senior PLC Engineer CLI<br/>(Out-of-Band Ed25519 Private Key)"]
    HUMAN -->|"Single-Use Ticket (SQLite WAL)"| INTERLOCK["Live Deploy Gate<br/>Ed25519 Public Key +<br/>Safe-State Tag Interlocks"]
    INTERLOCK -->|"Machine Safe + Valid Ticket"| PLC["Physical Siemens PLC<br/>DB Preserve + Watchdog Auto-Rollback"]
    INTERLOCK --> AUDIT["IEC 62443 Audit Ledger<br/>(SHA-256 Hash-Chained JSONL)"]
```

### Out-of-Band Senior Engineer Sign-Off Workflow
The MCP server **never** exposes an approval tool and **never** needs the signing private key. Approvals happen exclusively on the engineer's CLI:

```bash
# 1. Generate Ed25519 keypair (put PUBLIC key on MCP server, keep PRIVATE key on engineer workstation)
simatic-s7-mcp safety-keygen

# 2. Initialize & SHA-256-pin your Plant Safety Policy (locks E-Stops, F-blocks, safe-state interlocks)
simatic-s7-mcp safety-policy-init --output ./plant_policy.json --host 192.168.0.10

# 3. Review the human-readable diff, hazard report & shadow replay dossier
simatic-s7-mcp review-change --request cr_498d1ffdab86

# 4. Mint a single-use, fingerprint-bound Ed25519 approval ticket (consumed atomically in SQLite WAL)
S7_APPROVAL_PRIVATE_KEY=... simatic-s7-mcp approve-change \
  --request cr_498d1ffdab86 --approver "K.Weber" --reason "Verified guard interlock FAT & shadow replay"

# 5. Verify tamper-evident IEC 62443 audit chain at any time
simatic-s7-mcp audit-verify
```

> **Safety Scope Disclaimer:** The bounded state-space safety invariant checker and fuzzer are engineering verification aids, **not** an IEC 61508 SIL-rated formal verifier. Keep certified safety logic in hardware E-Stops and locked F-blocks (`F_CTRL`, `F_ESTOP`, etc.), which this server blocks by default. See [SECURITY.md](SECURITY.md) for the full OT threat model.

---

## Complete Tool, Resource & Prompt Surface

By default, the server exposes a **static 4-tool Progressive Gateway** (`s7_discover`, `s7_call`, `s7_pipeline`, `s7_artifact`) over **44 orthogonal STEP 7 & S7comm tools**, **6 MCP resources**, and **4 guided prompts**. Pass `--surface direct` for all 44 tools directly or `--surface profile:authoring|verify|commissioning` for role-scoped static slices.

<details>
<summary><strong>Expand all 44 MCP Tools, 6 Resources & 4 Prompts</strong></summary>

### Industrial OT Safety Gate & Governance (3 Tools)
- `s7_safety_evaluate_change` — Run lowered-IR static hazards, bounded safety invariant prover + fuzzer, unified diffs, and mint an immutable Change Request + Review Dossier.
- `s7_safety_shadow_replay` — Capture read-only live PLC I/O over S7comm and replay through an isolated `VirtualS7PLC` clone (zero writes to physical PLC).
- `s7_safety_policy_status` — Inspect active Plant Safety Policy, staged change requests, Ed25519 posture (never leaks keys), and verify the IEC 62443 audit chain.

### Environment, Project Scaffold & Hardware (11 Tools)
- `s7_doctor`, `s7_workspace_status`, `s7_generate_client_config`, `s7_project_scaffold`, `s7_project_browse`
- `s7_hw_catalog_search`, `s7_hw_configure_station`, `s7_hw_manage_module`, `s7_hw_validate_and_verify_io`, `s7_hw_cfg_io`, `s7_hw_compile_station`

### Multi-Language Authoring, Consistency Build & Static Safety (8 Tools)
- `s7_block_read`, `s7_block_write`, `s7_block_manage`, `s7_block_convert` (AWL → 100% pure LAD/FBD), `s7_block_validate`
- `s7_symbols_manage`, `s7_analyze_program`, `s7_project_build_and_check`

### Headless Verification, Simulation & FAT Gate (9 Tools)
- `s7_verify_load_project`, `s7_verify_debug` (breakpoints, stepping, coverage), `s7_verify_io_and_force` (VAT & FRCE), `s7_verify_trace` (1-scan oscilloscope & PID analytics), `s7_verify_inject_fault` (`OB80`/`82`/`86`/`100`/`121`/`122`), `s7_verify_run_fat` (SHA-256 FAT certificate)
- `s7_plcsim_control`, `s7_plcsim_run_scenario`, `s7_run_closed_loop_sim`

### Physical PLC Commissioning, Diagnostics, Historian & PDF Documentation (13 Tools)
- `s7_plc_diagnose_connectivity` (7-stage pre-upload probe with S7-300/400/1200/1500 auto slot/TSAP discovery), `s7_plc_diagnose_faults` (`SZL 0x00A0` decoder), `s7_plc_diff_online_offline`
- `s7_plc_read`, `s7_plc_write`, `s7_plc_cpu_control`, `s7_plc_snapshot_and_restore_db`, `s7_plc_deploy_program` (FAT gate + OT safety gate + DB actual-value preservation + watchdog auto-rollback), `s7_plc_rollback`, `s7_plc_block_ops`, `s7_collect_plc_data`, `s7_generate_handover_package`, `s7_export_documentation_pdf` (pure-Python vector LAD & full PLC dossier PDF export)

### MCP Resources (6) & Prompts (4)
- **Resources:** `s7://catalog/modules`, `s7://reference/iec-61131-3`, `s7://workspace/status`, `s7://reference/szl-event-codes`, `s7://artifacts/{artifact_id}`, `s7://documents/{doc_id}.pdf` *(binary `application/pdf`)*
- **Prompts:** `s7_autonomous_project_pipeline`, `s7_safe_commissioning_checklist`, `s7_fault_triage_playbook`, `s7_fat_verification_loop`

</details>

---

## Performance & Token Economics

Large MCP servers often waste 13,000+ context tokens on upfront tool schemas. `simatic7-mcp` defaults to a **100% static, prompt-cache-safe 4-tool gateway** with minified JSON + TOON tables and a 4 KB response governor with lossless disk artifact offloading:

| Surface (`--surface`) | Exposed Tools | Upfront Schema Tokens | Reduction vs. Legacy |
| :--- | :---: | :---: | :---: |
| `gateway` *(default)* | 4 | **513 tokens** *(incl. `Args:` docs)* | **96.2%** |
| `gateway` + `--enable-code-mode` | 5 | **612 tokens** | **95.5%** |
| `profile:authoring` / `verify` / `commissioning` | 14–18 | 1,844–2,862 tokens | 79–86% |
| `direct` | 44 | 6,285 tokens | 54.0% |

Verify locally with `simatic-s7-mcp token-audit`.

---

## Development & Testing

```bash
pip install -e ".[dev]"
flake8 simatic_s7_mcp_server.py lad_converter.py simatic_s7_mcp tests --select=E9,F401,F63,F7,F82 --show-source --statistics
pytest -v
```

See [CONTRIBUTING.md](CONTRIBUTING.md) and [CHANGELOG.md](CHANGELOG.md). Licensed under [MIT](LICENSE).
