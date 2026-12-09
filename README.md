# Siemens SIMATIC STEP 7 Classic Autonomous MCP Server (`v3.1`)

A **pure Python, headless, ultra-low-token autonomous Model Context Protocol (MCP)** stdio server giving AI coding agents inside **VS Code, Google Antigravity, OpenAI Codex, and Claude Code** complete, closed-loop engineering, verification, commissioning, and fault-triage control over **Siemens SIMATIC Manager / STEP 7 Classic (V5.5 / V5.6 / V5.7)** for **S7-300, S7-400, ET 200M, and WinAC** controllers.

> **Scope:** Strictly **Siemens SIMATIC STEP 7 Classic** (not TIA Portal). Pure Python headless MCP server — zero frontend UI bundle.

---

## Production-Grade Token Efficiency (`~97%` Upfront Reduction)

Engineered with frontier-lab MCP token-economics patterns (Anthropic, Cloudflare, Cursor, Speakeasy, and MCP 2025/2026 specs):

- **Static 4-Tool Progressive Gateway Default (`--surface gateway`, ~396 tokens vs. ~13,651 tokens = `97.1%` reduction)**:
  - `s7_discover` — 3-tier discovery (`names` → compact TOON index → `schema` + minimal example) across all 40 underlying STEP 7 tools.
  - `s7_call` — Invoke any tool with dot-path `fields` projection, `format="auto"|"json"|"toon"`, and hard 4KB cap.
  - `s7_pipeline` — Execute multi-step PLC engineering DAGs server-side in **1 LLM round-trip** with `$step_id.field` references, `when` guards, and halt-on-error.
  - `s7_artifact` — Inspect >4KB offloaded payloads losslessly (`list`, `info`, `slice`, `grep`, `jq`) backed by confined disk storage and `s7://artifacts/{artifact_id}`.
  - **100% Prompt-Cache Safe**: Zero mid-session `tools/list_changed` mutations — keeps Anthropic and OpenAI KV prompt-cache prefixes permanently hot.
- **Alternative Static Surfaces & Opt-In Python Code Mode**:
  - `--surface direct`: All 40 compressed orthogonal tools (~5,648 tokens).
  - `--surface profile:authoring|verify|commissioning`: Role-scoped static slices (~1,444–2,396 tokens).
  - `--enable-code-mode` (`S7_MCP_CODE_MODE=true`): Adds opt-in AST-sandboxed `s7_code_exec` (blocks imports, dunder traversal, unsafe builtins, and enforces strict wall-clock timeouts).
- **Minified JSON + TOON Hybrid Wire Encoding & 4KB Response Governor**:
  - Eliminates all pretty-print `indent=2` wire overhead (saving 25–35% per response).
  - Encodes dense uniform tables (`s7://catalog/modules`, `s7://reference/szl-event-codes`, discovery indexes, pipeline traces) in **TOON (Token-Oriented Object Notation)** (~76–82% resource reduction).
  - Enforces a universal **4,096-byte** response cap (`--max-response-bytes`) with summary-first defaults and lossless disk artifact offloading.

---

## End-to-End Autonomous Architecture

1. **Hybrid Runtime Execution**
   - **Windows STEP 7 Classic + S7-PLCSIM**: Sub-15 ms persistent 32-bit COM worker (`simatic_s7_mcp/com_worker.py`) for `Simatic.Simatic` and `S7wspsmx.S7ProSim.1`.
   - **Cross-Platform Virtual PLC & S7comm TCP**: Deterministic `VirtualS7PLC` (AWL/LAD/FBD/SCL/GRAPH, `OB35` cyclic interrupts, CPU Clock Memory Byte `M<n>.0..7`, Siemens standard library `SFB0..5`, `FC105`/`FC106`, `FB41` CONT_C, `SFC20`/`21`/`64`) plus direct RFC1006/ISO-on-TCP (`port 102`) physical PLC block transfer and monitoring.
2. **Code-to-Hardware I/O Contract & Multi-Block Consistency**
   - Configures central racks, CPU properties (`clock_memory_byte`, retentive memory, `OB35` period, PII/PIQ sizes), and distributed **ET 200M** PROFIBUS DP / PROFINET IO stations.
   - Cross-checks every `I`/`Q`/`PIW`/`PQW` operand in code & symbols against configured hardware slots, PII/PIQ boundaries, analog word alignment, and clock-memory write conflicts (`failure_category="io_contract_error"`).
   - Resolves topological compilation order (`UDT -> Global DB -> FC/FB -> Auto Instance DB -> OB`), detects cyclic calls and interface/call mismatches, and audits mandatory Siemens error/startup OBs (`OB100`, `OB80`, `OB82`, `OB86`, `OB121`, `OB122`).
3. **Headless Verification Engine & SHA-256 FAT Gate**
   - Programmatic network/conditional breakpoints, scan & network stepping, per-network coverage reporting, SIMATIC VAT & Force Tables (`FRCE`), 1-scan trace oscilloscope with signal analytics (`min/max/mean/edges/duty/chatter` + PID metrics), and realistic OB/hardware fault injection.
   - Runs isolated-clone Factory Acceptance Tests (`s7_verify_run_fat`) and signs a SHA-256 `FatGateLedger` certificate bound to the exact project blocks.
4. **Three Mandatory Commissioning Guardrails (`s7_plc_deploy_program`)**
   - **FAT Verification Gate**: Physical PLC deployments are blocked unless a matching SHA-256 FAT `PASS` certificate exists (`failure_category="fat_gate_failed"`).
   - **Live DB Actual-Value Preservation**: Snapshots live online DB RAM bytes via PDU-chunked S7comm Read Var and migrates tuned process values into updated DB layouts before download (`preserve_db_actual_values=True`).
   - **Post-Deploy Health Watchdog & Automatic Rollback**: Polls CPU operating mode (`SZL 0x0424`) and diagnostic buffer (`SZL 0x00A0`) after activation; if the CPU enters `STOP`/SF or logs a fatal event, automatically restores backed-up `.mc7` blocks, deletes newly-added blocks, restores live DB actual values, and returns the CPU to `RUN` (`failure_category="rollback_triggered"`).

---

## Quick Start & AI Client Setup

```bash
pip install -e .
# Optional on Windows with STEP 7 Classic installed:
pip install -e ".[windows]"

# Run environment diagnostics:
python simatic_s7_mcp_server.py doctor

# Audit exact MCP tool schema & resource token costs across all surfaces:
python simatic_s7_mcp_server.py token-audit

# Generate drop-in MCP config (defaults to ultra-cheap 4-tool static gateway):
python simatic_s7_mcp_server.py init-client --client all
# Or opt into direct 40-tool surface / Python Code Mode:
python simatic_s7_mcp_server.py --surface gateway --enable-code-mode init-client --client claude
```

---

## Consolidated MCP Surface (4-Tool Static Gateway over 40 Orthogonal Tools, 5 Resources, 4 Prompts)

### Environment, Project Scaffold & Hardware (8 Tools)
- `s7_doctor` — Full environment readiness check (STEP 7, COM, S7ProSim, Python, ports).
- `s7_workspace_status` — Unified status, loaded HW stations, Virtual PLC state, FAT ledger & rollback tx counts.
- `s7_generate_client_config` — Generate MCP configs for VS Code, Antigravity, Codex, and Claude Code.
- `s7_project_scaffold` — One-shot project creation/opening, HW rack + CPU properties, symbols, and mandatory OB skeletons (`OB100`/`OB80`/`OB82`/`OB86`/`OB121`/`OB122`).
- `s7_project_browse` — Browse offline workspace blocks or SIMATIC Manager COM project tree.
- `s7_hw_catalog_search` — Search authentic Siemens S7-300/400/ET 200M MLFB hardware catalog.
- `s7_hw_configure_station` — Configure station rack, CPU properties (clock byte, retentive memory, OB35, PII/PIQ), central modules, and distributed ET 200M stations.
- `s7_hw_manage_module` — Add/remove central rack modules or PROFIBUS DP / PROFINET IO ET 200M stations & modules.
- `s7_hw_validate_and_verify_io` — Validate hardware rules + code-to-hardware I/O contract verification.
- `s7_hw_cfg_io` — Export/import Siemens HW Config `.cfg` station files.
- `s7_hw_compile_station` — Compile station hardware configuration into SDBs.

### Multi-Language Authoring, Consistency Build & Static Safety (8 Tools)
- `s7_block_read` — Read block source from offline workspace or Windows STEP 7 COM.
- `s7_block_write` — Write AWL/STL, LAD, FBD, SCL, S7-GRAPH, Global/Instance DB, or UDT blocks.
- `s7_block_manage` — Compare two blocks, or copy/delete blocks via STEP 7 COM.
- `s7_block_convert` — Convert AWL/STL to 100% pure LAD or FBD, or validate compliance.
- `s7_block_validate` — Validate AWL/SCL/GRAPH syntax, compile-check, or annotate AWL with symbols.
- `s7_symbols_manage` — Read/write/search offline symbol tables & comments, or import/export via COM.
- `s7_analyze_program` — Single- or multi-block static safety analysis with optional cross-reference & memory usage map.
- `s7_project_build_and_check` — Topological compilation ordering, cyclic call & call-signature consistency checks, automatic FB Instance DB generation, mandatory OB audit, and SHA-256 project fingerprinting.

### Headless Verification, Simulation & FAT Gate (9 Tools)
- `s7_verify_load_project` — Load arbitrary multi-block projects, custom sources, or presets with CPU properties into the headless verification engine.
- `s7_verify_debug` — Step scans/networks, manage network & conditional data breakpoints, control CPU mode, inspect LEDs & coverage.
- `s7_verify_io_and_force` — Write simulated tags, manage VAT watch tables, and apply/clear Siemens Force Tables (`FRCE`).
- `s7_verify_trace` — Configure oscilloscope channels, arm triggers, compute digital/analog/PID waveform analytics, and export CSV.
- `s7_verify_inject_fault` — Inject `OB80`, `OB82`, `OB86`, `OB100`, `OB121`, `OB122`, E-Stop, or overload faults.
- `s7_verify_run_fat` — Run isolated-clone automated FAT suites, sign SHA-256 deploy certificates, check FAT gate status, and export FAT reports.
- `s7_plcsim_control` — Unified S7-PLCSIM COM lifecycle (`start`/`stop`/`connect`/`disconnect`/`set_state`/`set_scan_mode`/`step`/`save`/`load`).
- `s7_plcsim_run_scenario` — Execute scripted multi-step test scenarios on S7-PLCSIM or Virtual PLC.
- `s7_run_closed_loop_sim` — Run closed-loop physical plant simulations (PID tank, thermal, motor) with quantitative assertions.

### Physical PLC Commissioning, Guardrails, Triage & Handover (12 Tools)
- `s7_plc_diagnose_connectivity` — 7-stage pre-upload TCP/COTP/TSAP/PDU/slot connectivity & block-channel diagnostics.
- `s7_plc_diagnose_faults` — Read & decode online `SZL 0x00A0` Event IDs into root causes, missing OBs, and remediations.
- `s7_plc_diff_online_offline` — Diff online PLC block inventory & optional MC7 SHA-256 hashes against offline projects.
- `s7_plc_read` — Single tag read, PDU-packed batch read, or multi-sample VAT watch-table monitoring.
- `s7_plc_write` — Dual-guarded single or batch live tag writes.
- `s7_plc_cpu_control` — Dual-guarded remote CPU `RUN` / `STOP` / `WARM_RESTART`.
- `s7_plc_snapshot_and_restore_db` — Snapshot live DB RAM bytes, preview schema migration, or restore live DB snapshots.
- `s7_plc_deploy_program` — Transactional physical PLC deployment enforcing FAT gate, live DB actual-value preservation, and post-deploy watchdog auto-rollback.
- `s7_plc_rollback` — List archived deployment transactions or execute manual rollback of `.mc7` blocks & live DBs.
- `s7_plc_block_ops` — Online block upload, COM station upload, block delete, and RAM-to-ROM (`_MODU`).
- `s7_collect_plc_data` — High-speed AI time-series historian with per-tag analytics, alerting, and CSV/JSONL export.
- `s7_generate_handover_package` — Export complete Markdown + JSON commissioning dossier (HW BOM, symbols, build report, FAT certificate, deploy/rollback trail).

### MCP Resources (4) & Prompts (4)
- **Resources**: `s7://catalog/modules`, `s7://reference/iec-61131-3`, `s7://workspace/status`, `s7://reference/szl-event-codes`.
- **Prompts**: `s7_autonomous_project_pipeline`, `s7_safe_commissioning_checklist`, `s7_fault_triage_playbook`, `s7_fat_verification_loop`.

---

## Testing & Verification

```bash
python3 -m unittest discover -s tests -v
```
