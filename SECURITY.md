# Security & Industrial OT Safety Policy

`simatic7-mcp` interfaces with industrial Programmable Logic Controllers (PLCs). Treating safety and fail-closed authorization as first-class security boundaries is mandatory.

## Fail-Closed OT Safety Model

1. **Read-Only by Default**: Live PLC mutations require `--mode full`, `S7_WRITES_ENABLED=true`, and explicit `confirm_live_write=True`.
2. **Asymmetric Human Sign-Off (RFC 8032 Ed25519)**:
   - Configure **only** `S7_APPROVAL_PUBLIC_KEY` on the MCP server host.
   - Keep `S7_APPROVAL_PRIVATE_KEY` exclusively on the Senior PLC Engineer's workstation for out-of-band CLI sign-off (`simatic-s7-mcp approve-change`).
   - Approval tickets are single-use, bound to exact SHA-256 project/block fingerprints and target PLC coordinates, and atomically consumed in a fail-closed SQLite WAL ledger.
3. **Policy Pinning**: Pin your engineer-owned safety policy via `S7_SAFETY_POLICY_PATH` and `S7_SAFETY_POLICY_SHA256` so an AI agent cannot relax locked E-Stop/F-block rules or safe-state interlocks.
4. **Live Safe-State Interlocks**: Before any live write, block download, CPU mode change, DB restore, or rollback, configured safe-state tags are read live from the PLC; any read error or unsafe machine state blocks actuation immediately.
5. **Tamper-Evident IEC 62443 Audit Ledger**: All safety evaluations, approvals, rejections, and live PLC actions are written with cross-process file locking and `fsync` to a SHA-256 hash-chained JSONL log verifiable via `simatic-s7-mcp audit-verify`.

## Explicit Safety Scope Disclaimer

- The lowered-IR static hazard analyzer, bounded safety invariant checker, and fuzzer are **engineering verification aids**, not an IEC 61508 SIL-rated formal verifier.
- Never rely on software AI guardrails as a substitute for certified hardware safety relays, F-CPUs, or hardwired Emergency Stop circuits.

## Reporting a Vulnerability

If you discover a security flaw, safety-gate bypass, or cryptographic issue:
- **Do not** open a public GitHub issue with exploit details.
- Report it privately via **GitHub Security Advisories** (`Security → Advisories → New draft security advisory`) on `seniorhwan/simatic7-mcp`.
- Include reproduction steps, affected version, and impact. We aim to acknowledge reports within 48 hours.
