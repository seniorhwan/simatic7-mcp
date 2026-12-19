---
name: simatic-s7-plc
description: Safe engineering, Virtual PLC verification, and fail-closed commissioning workflow for Siemens S7-300/400 (STEP 7 Classic) and S7-1200/1500 (S7comm PUT/GET) via simatic7-mcp.
---

# Simatic7-MCP Agent Skill

Use this skill whenever you are connected to `simatic-s7-classic` (`simatic7-mcp`) to author, validate, simulate, diagnose, or stage changes for Siemens PLCs.

## 1. Non-Negotiable Industrial OT Safety Rules

1. **Never assume live write access.** By default, live PLC actuation is disabled (`S7_WRITES_ENABLED=false`). Read-only diagnostics and offline simulation always work safely.
2. **Never attempt to modify locked safety logic or I/O.** Do not write to E-Stop inputs/outputs, safety relays, F-blocks (`F_*`), or bypass hardware interlocks. The OT Safety Gate blocks these before staging and makes approval ticket minting cryptographically impossible.
3. **Respect the human Ed25519 sign-off boundary.** There is intentionally **no MCP tool** to approve changes or access `S7_APPROVAL_PRIVATE_KEY`. After staging a change and running shadow replay, present the `change_request_id` and review dossier command to the human Senior PLC Engineer:
   ```bash
   simatic-s7-mcp review-change --request <change_request_id>
   simatic-s7-mcp approve-change --request <change_request_id> --approver "<name>" --reason "<rationale>"
   ```
4. **Never write unbounded loops in SCL/STL.** Always bound loops with fixed limits so PLC OB1 scan-cycle watchdogs (`OB80`) cannot trip.

## 2. Token-Efficient Gateway Workflow

The default MCP surface exposes 4 cache-static gateway tools (`s7_discover`, `s7_call`, `s7_pipeline`, `s7_artifact`):

1. **Discover before calling**: Use `s7_discover(query="...", detail="compact")` to locate tools, then `s7_discover(tools=["<tool_name>"], detail="schema")` for exact parameter schemas, descriptions, and examples.
2. **Chain multi-step reads/checks in one turn**: Prefer `s7_pipeline(steps=[...], return_mode="summary")` with `$step_id.field` references rather than emitting many sequential tool calls.
3. **Inspect large outputs losslessly**: Any response >4 KB is offloaded to disk and returns an `art_<12hex>` handle. Inspect it with `s7_artifact(action="info"|"slice"|"grep"|"jq", artifact_id=...)` instead of re-running expensive scans.
4. **Handle MCP `ToolError` (`isError: true`) payloads**: Hard execution failures raise protocol `ToolError` containing compact JSON (`ok: false`, `failure_category`, `error`, and remediation hints). Read the embedded JSON error to fix invalid arguments, S7-1200/1500 PUT/GET settings, or missing prerequisites.

## 3. Standard Authoring & Verification Loop (Fast Zero-Rework Workflow)

1. **Check environment**: Call `s7_doctor` and `s7_workspace_status`.
2. **Hardware & symbols**: Configure rack/slots (`s7_hw_configure_station`, `s7_hw_validate_and_verify_io`) and symbol tables (`s7_symbols_manage`).
3. **Pure Siemens LAD/KOP — Canary Preflight First (Zero Rework)**:
   - Never guess whether STEP 7 Classic will silently fall back to STL! Test one small canary block (or your whole batch) first with `s7_block_write(..., compile_only=true, require_pure_lad=true, convert_to_lad=true)`. This runs in milliseconds with **zero COM calls** and works even in `--mode read-only`.
   - `audit_lad_renderability` flags every pattern that triggers STL fallback in STEP 7 Classic: multi-coil rungs, unparenthesized AND/OR mixes, bare `L`/`T`, raw jumps, STL-only opcodes (`OPN`, `LAR1`/`LAR2`, `BEC`/`BEU`, `TAK`, `[AR1,P#...]`), chained arithmetic in one `JNB` box, and unpadded S5 timers missing 4× `NOP 0`.
4. **Batch Dependency-Ordered Writes + Fast COM Mode**:
   - Pass multiple blocks at once via `s7_block_write(blocks={"UDT1": ..., "DB10": ..., "FC2": ..., "OB1": ...}, backend="com", convert_to_lad=true, require_pure_lad=true, skip_readback=true)`.
   - All blocks are pre-validated atomically before any COM mutation, compiled in Siemens dependency order (`UDT -> DB -> FB -> FC -> OB`), and `skip_readback=true` skips the redundant 2nd COM `GenerateSource` readback (cutting COM latency ~40% while keeping pre-write backup, compile verification, rollback, and SHA-256 audit logging).
   - For single edits on existing blocks, capture `content_hash` when reading and pass `expected_content_hash` on writes.
   - `s7_open_block` automatically detects and closes blank LAD/STL/FBD editor shells that shadow SIMATIC Manager.
5. **Headless FAT in VirtualS7PLC**:
   - Load blocks and symbols with `s7_verify_load_project` (set `reset_memory=true` on clean runs).
   - Run deterministic scan-cycle scenarios via `s7_plcsim_run_scenario` or closed-loop tests via `s7_run_closed_loop_sim`.
   - Generate a SHA-256 FAT certificate with `s7_verify_run_fat`.

## 4. Live PLC Diagnostics & Commissioning (S7-300/400 & S7-1200/1500)

1. **Always probe connectivity first**: Call `s7_plc_diagnose_connectivity(host=...)`.
   - **S7-300 / S7-400**: Default `rack=0, slot=2` (or `slot=3` for S7-400). Supports full live reads/writes, classic MC7 block upload/download, and `SZL 0x00A0` fault buffer decoding (`s7_plc_diagnose_faults`).
   - **S7-1200 / S7-1500**: Default `rack=0, slot=1` using `S7_BASIC` TSAP (up to 960B PDU).
     - If you see S7comm return code `0x03`, tell the engineer to enable **Permit access with PUT/GET communication from remote partner** in TIA Portal CPU Properties.
     - If you see `0x05` or `0x0A` on a DB read/write, tell the engineer to uncheck **Optimized block access** on that Data Block (or verify the DB number/offset).
     - Do not call classic MC7 block transfer or `SZL 0x00A0` on S7-1200/1500 (`0x8104` is expected and unsupported).
2. **Stage & shadow-replay before any live deployment**:
   - Call `s7_safety_evaluate_change` to run lowered-IR static hazard analysis + bounded safety invariant prover + fuzzer and mint a `change_request_id`.
   - Call `s7_safety_shadow_replay` to capture read-only live PLC I/O and replay it against an isolated `VirtualS7PLC` clone (zero writes to the physical PLC).
   - Hand off `change_request_id` to the human engineer for out-of-band Ed25519 approval; only after receiving their single-use `approval_ticket` (and verifying safe-state standstill interlocks) call `s7_plc_deploy_program`.

## 5. Batch Zero-GUI PLC Documentation PDFs & Fast Text Verification

When the user asks to **document a PLC program** or **download a PDF** with ladder diagrams, variables, DB layouts, cross-references, and audit evidence:

1. **Never loop through the STEP 7 GUI print dialog block by block!** Call `s7_export_documentation_pdf` once (works in `--mode read-only` inside the confined `docs/` store; zero third-party dependencies):
   - When live STEP 7 COM is available and `blocks` is omitted, it automatically batch-exports every user block (`OB`, `FC`, `FB`, `DB`, `UDT`) and the symbol table directly via COM with **zero GUI windows**.
   - Pass `per_block_pdfs=true` if you also need individual per-block PDFs alongside the master engineering dossier.
   - By default, all sections are included: Cover & KPIs, native PDF Bookmarks, Hardware Rack & I/O Contract, Global Symbol Table + per-block local variables (`VAR_INPUT`/`VAR_OUTPUT`/`VAR_IN_OUT`/`VAR`/`VAR_TEMP`), Data Block & UDT exact S7 `byte.bit` memory maps, Cross-Reference Matrix (with `DOUBLE COIL` alerts) & Block Call Graph, **true vector graphical Ladder Diagrams (LAD/KOP)** on A4 Landscape sheets, SCL/S7-GRAPH/FBD logic, Static Safety Audit / FAT Certificate / IEC 62443 Audit Chain (secret-redacted), and full verbatim source appendix.
2. **Verify via `verification_summary` JSON instead of rendering large PNGs**:
   - Every `s7_export_documentation_pdf` call returns `verification_summary` (`text_verification_passed`, `lad_render_ratio_pct`, `pure_lad_networks`, `stl_fallback_networks`, `stl_fallback_blocks`, `variables_count`, `data_blocks_count`, `double_coil_alerts`). Check this JSON first in milliseconds instead of visually inspecting dozens of screenshots.
3. **Deliver the PDF to the user**:
   - Return the saved `pdf_path`, `doc_id`, `sha256`, `page_count`, and the binary MCP resource URI `s7://documents/{doc_id}.pdf` (`mime_type="application/pdf"`).
   - If the MCP client supports reading binary resources, read `s7://documents/{doc_id}.pdf` directly to obtain raw `%PDF-1.4` bytes.
   - If the client cannot fetch binary resources and needs inline transfer, re-run with `include_base64=true` (guarded by `max_base64_bytes`, default `262144`).
   - You can also pass `generate_pdf=true` to `s7_generate_handover_package` to emit Markdown, JSON, and PDF together.

## 6. Repository Self-Verification

When modifying `simatic7-mcp` itself, run the single hard gate before finishing:

```bash
python scripts/verify.py --with-build
```

This runs syntax checks, `flake8` (including `F401`), `scripts/check_invariants.py` (cross-module signatures, manifest sync, token ceilings, silent-exception ratchet), unit + seeded property-based fuzz tests, live `stdio` & Streamable HTTP MCP E2E tests, CLI smoke checks (`doctor`, `token-audit`, `export-pdf --demo`), and package build validation.

