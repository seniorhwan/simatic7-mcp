"""Comprehensive tests for pure-Python PDF 1.4 vector PLC documentation & binary MCP resource."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from typing import Dict, List

import simatic_s7_mcp_server as srv
from simatic_s7_mcp import (
    DOC_ID_RE,
    PDFDocumentStore,
    extract_block_local_variables,
    extract_db_or_udt_layout,
    generate_plc_documentation_pdf,
    parse_block_for_lad_diagrams,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _extract_pdf_streams(pdf_bytes: bytes) -> List[str]:
    """Decompress every FlateDecode stream in a PDF 1.4 binary and return decoded text."""
    streams: List[str] = []
    pos = 0
    marker = b"stream\n"
    end_marker = b"\nendstream"
    while True:
        idx = pdf_bytes.find(marker, pos)
        if idx == -1:
            break
        start = idx + len(marker)
        end = pdf_bytes.find(end_marker, start)
        if end == -1:
            raise AssertionError("Unterminated PDF stream")
        raw_chunk = pdf_bytes[start:end]
        decompressed = zlib.decompress(raw_chunk)
        streams.append(decompressed.decode("latin-1", errors="replace"))
        pos = end + len(end_marker)
    return streams


def _assert_valid_pdf_14(tc: unittest.TestCase, pdf_bytes: bytes) -> List[str]:
    """Verify PDF 1.4 header, exact xref offsets, startxref, %%EOF, bookmarks, and FlateDecode streams."""
    tc.assertTrue(pdf_bytes.startswith(b"%PDF-1.4\n"), "Missing %PDF-1.4 header")
    tc.assertTrue(pdf_bytes.rstrip().endswith(b"%%EOF"), "Missing %%EOF trailer")

    m_start = re.search(rb"startxref\n(\d+)\n%%EOF", pdf_bytes)
    tc.assertIsNotNone(m_start, "Missing startxref pointer")
    xref_offset = int(m_start.group(1))
    tc.assertTrue(
        pdf_bytes[xref_offset : xref_offset + 4] == b"xref",
        f"startxref offset {xref_offset} does not point to 'xref'",
    )

    # Validate every in-use xref entry points directly to `<obj_num> 0 obj`
    xref_section = pdf_bytes[xref_offset : m_start.start()].decode("ascii")
    entries = re.findall(r"^(\d{10}) (\d{5}) ([nf])\s*$", xref_section, flags=re.MULTILINE)
    tc.assertGreater(len(entries), 5, "Expected multiple PDF objects in xref table")
    obj_idx = 0
    for off_str, _gen, flag in entries:
        if flag == "n":
            off = int(off_str)
            expected_prefix = f"{obj_idx} 0 obj".encode("ascii")
            tc.assertTrue(
                pdf_bytes[off : off + len(expected_prefix)] == expected_prefix,
                f"xref object {obj_idx} offset {off} does not match {expected_prefix!r}",
            )
        obj_idx += 1

    # Verify Outlines (native clickable PDF bookmarks)
    tc.assertIn(b"/Type /Outlines", pdf_bytes, "Expected native PDF /Outlines bookmarks")

    # Decompress every content stream to verify FlateDecode integrity
    streams = _extract_pdf_streams(pdf_bytes)
    tc.assertGreaterEqual(len(streams), 2, "Expected compressed FlateDecode page streams")
    return streams


def _sample_full_plc_blocks() -> Dict[str, str]:
    """Rich multi-language STEP 7 Classic project covering OB, FC, FB, DB, UDT, SCL, GRAPH, and double coil."""
    return {
        "UDT1": "\n".join([
            "TYPE UDT 1",
            "STRUCT",
            "  RunCmd : BOOL := FALSE;",
            "  Faulted : BOOL := FALSE;",
            "  SpeedRPM : INT := 1500;",
            "  CurrentAmp : REAL := 0.0;",
            "END_STRUCT;",
            "END_TYPE",
        ]),
        "DB10": "\n".join([
            "DATA_BLOCK DB 10",
            "TITLE = Conveyor_Process_Data",
            "STRUCT",
            "  AutoMode : BOOL := TRUE;",
            "  GuardClosed : BOOL := TRUE;",
            "  SetpointSpeed : INT := 1200;",
            "  LineSpeed : REAL := 1.25;",
            "  CycleCount : DINT := 0;",
            "END_STRUCT;",
            "BEGIN",
            "END_DATA_BLOCK",
        ]),
        "OB1": "\n".join([
            "ORGANIZATION_BLOCK OB 1",
            "TITLE = Main_Conveyor_Cycle",
            "VAR_TEMP",
            "  OB1_EV_CLASS : BYTE;",
            "  ScanOk : BOOL;",
            "END_VAR",
            "BEGIN",
            "NETWORK",
            "TITLE = Seal-In Conveyor Motor Start/Stop",
            "  O(",
            "  A I 0.0",
            "  O Q 0.0",
            "  )",
            "  AN I 0.1",
            "  = Q 0.0",
            "NETWORK",
            "TITLE = Edge Trigger, Speed Comparator & On-Delay Timer",
            "  A I 0.2",
            "  FP M 10.0",
            "  L MW 10",
            "  L 50",
            "  >=I",
            "  L S5T#5S",
            "  SD T 1",
            "NETWORK",
            "TITLE = Counter, MOVE & Math Scaling",
            "  A T 1",
            "  CU C 1",
            "  L MW 10",
            "  T DB10.DBW 2",
            "  L MW 10",
            "  L 5",
            "  +I",
            "  T MW 12",
            "NETWORK",
            "TITLE = Alarm Latch SR Flip-Flop",
            "  A I 0.3",
            "  S Q 0.1",
            "  A I 0.4",
            "  R Q 0.1",
            "NETWORK",
            "TITLE = Call Drive Interface FC10",
            "  CALL FC 10",
            "   Enable := Q 0.0",
            "   SpeedSP := MW 10",
            "NETWORK",
            "TITLE = Double Coil Demo Line 1",
            "  A I 0.5",
            "  = Q 0.5",
            "NETWORK",
            "TITLE = Double Coil Demo Line 2",
            "  A I 0.6",
            "  = Q 0.5",
            "END_ORGANIZATION_BLOCK",
        ]),
        "FC10": "\n".join([
            "FUNCTION FC 10 : VOID",
            "TITLE = Drive_Control_Block",
            "VAR_INPUT",
            "  Enable : BOOL;",
            "  SpeedSP : INT;",
            "END_VAR",
            "VAR_OUTPUT",
            "  DriveReady : BOOL;",
            "END_VAR",
            "VAR_TEMP",
            "  ScaledOut : INT;",
            "END_VAR",
            "BEGIN",
            "NETWORK",
            "TITLE = Enable Drive Output",
            "  A #Enable",
            "  = #DriveReady",
            "END_FUNCTION",
        ]),
        "FC20": "\n".join([
            "FUNCTION FC20 : INT",
            "VAR_INPUT",
            "  RawVal : INT;",
            "  Gain : INT;",
            "END_VAR",
            "BEGIN",
            "  IF RawVal > 0 THEN",
            "    FC20 := RawVal * Gain;",
            "  ELSE",
            "    FC20 := 0;",
            "  END_IF;",
            "END_FUNCTION",
        ]),
        "FB30": "\n".join([
            "FUNCTION_BLOCK FB 30",
            "INITIAL_STEP S1_IDLE :",
            "  N : Q 0.2;",
            "END_STEP",
            "TRANSITION T1_START FROM S1_IDLE TO S2_RUN :",
            "  I 0.0;",
            "END_TRANSITION",
            "STEP S2_RUN :",
            "  N : Q 0.3;",
            "END_STEP",
            "END_FUNCTION_BLOCK",
        ]),
    }


def _sample_symbols() -> List[Dict[str, str]]:
    return [
        {"symbol": "Start_PB", "address": "I 0.0", "data_type": "BOOL", "comment": "Operator start pushbutton"},
        {"symbol": "EStop_NC", "address": "I 0.1", "data_type": "BOOL", "comment": "Emergency stop NC channel"},
        {"symbol": "Part_Sensor", "address": "I 0.2", "data_type": "BOOL", "comment": "Infeed photoelectric sensor"},
        {"symbol": "Conveyor_Motor", "address": "Q 0.0", "data_type": "BOOL", "comment": "Main conveyor contactor"},
        {"symbol": "Fault_Lamp", "address": "Q 0.1", "data_type": "BOOL", "comment": "Red alarm stack light"},
        {"symbol": "Startup_Timer", "address": "T 1", "data_type": "TIMER", "comment": "5s startup delay timer"},
        {"symbol": "Part_Counter", "address": "C 1", "data_type": "COUNTER", "comment": "Total parts produced"},
        {"symbol": "Speed_Ref", "address": "MW 10", "data_type": "INT", "comment": "Speed reference RPM"},
    ]


class TestPurePythonPDFAndVectorLAD(unittest.TestCase):
    """Test PDF 1.4 structural validity, vector LAD drawing, variable/DB extraction, and secret redaction."""

    def test_parsers_extract_local_vars_db_offsets_and_lad_networks(self) -> None:
        blocks = _sample_full_plc_blocks()
        local_vars = extract_block_local_variables("FC10", blocks["FC10"])
        scopes = {v["scope"] for v in local_vars}
        self.assertTrue({"VAR_INPUT", "VAR_OUTPUT", "VAR_TEMP"}.issubset(scopes))
        self.assertTrue(any(v["name"] == "SpeedSP" and v["data_type"] == "INT" for v in local_vars))

        db_layout = extract_db_or_udt_layout("DB10", blocks["DB10"])
        self.assertTrue(db_layout)
        fields_by_name = {f["name"]: f for f in db_layout}
        # Siemens S7 alignment: BOOL at 0.0, BOOL at 0.1, INT word-aligned at 2.0, REAL at 4.0, DINT at 8.0
        self.assertEqual(fields_by_name["AutoMode"]["offset"], "0.0")
        self.assertEqual(fields_by_name["GuardClosed"]["offset"], "0.1")
        self.assertEqual(fields_by_name["SetpointSpeed"]["offset"], "2.0")
        self.assertEqual(fields_by_name["LineSpeed"]["offset"], "4.0")
        self.assertEqual(fields_by_name["CycleCount"]["offset"], "8.0")

        lad_nets = parse_block_for_lad_diagrams("OB1", blocks["OB1"])
        self.assertGreaterEqual(len(lad_nets), 5)
        terminal_kinds = {t.kind for n in lad_nets for t in n.terminals}
        self.assertTrue({"COIL", "TIMER", "COUNTER", "MOVE", "MATH", "SR", "CALL"}.issubset(terminal_kinds))

    def test_full_engineering_dossier_pdf_structure_vector_lad_and_redaction(self) -> None:
        blocks = _sample_full_plc_blocks()
        symbols = _sample_symbols()
        hw_val = {
            "station_name": "SIMATIC 300(Line1)",
            "valid": True,
            "total_backplane_ma": 920,
            "supply_capacity_ma": 2000,
            "modules": [
                {"rack": 0, "slot": 1, "mlfb": "6ES7 307-1EA01-0AA0", "short_name": "PS 307 5A", "input_range": "-", "output_range": "-", "backplane_ma": 0},
                {"rack": 0, "slot": 2, "mlfb": "6ES7 315-2EH14-0AB0", "short_name": "CPU 315-2 PN/DP", "input_range": "-", "output_range": "-", "backplane_ma": 750},
                {"rack": 0, "slot": 4, "mlfb": "6ES7 321-1BH02-0AA0", "short_name": "SM 321 DI16xDC24V", "input_range": "IB 0..1", "output_range": "-", "backplane_ma": 90},
                {"rack": 0, "slot": 5, "mlfb": "6ES7 322-1BH01-0AA0", "short_name": "SM 322 DO16xDC24V", "input_range": "-", "output_range": "QB 0..1", "backplane_ma": 80},
            ],
        }
        fat_cert = {
            "certificate_id": "fat_abc123456789",
            "gate_status": "PASS",
            "passed_scenarios": 4,
            "total_scenarios": 4,
            "coverage_pct": 100.0,
        }
        # Inject sensitive keys to prove redaction prevents any secret leak into the PDF
        leaky_safety = {
            "plant_name": "PackagingLine_01",
            "ed25519_verification_mode": "strict_public_key",
            "private_key": "SUPER_SECRET_ED25519_PRIVATE_KEY_DO_NOT_LEAK",
            "api_token": "SECRET_TOKEN_99999",
        }
        audit_chain = {"valid": True, "entries_checked": 12}

        with tempfile.TemporaryDirectory() as td:
            store = PDFDocumentStore(Path(td) / "docs")
            meta = generate_plc_documentation_pdf(
                project_name="ConveyorLine_A1",
                blocks=blocks,
                symbols=symbols,
                plc_family="S7-300",
                hw_validation=hw_val,
                fat_certificate=fat_cert,
                safety_summary=leaky_safety,
                audit_chain=audit_chain,
                document_store=store,
                include_base64=True,
            )

            self.assertTrue(meta["ok"])
            self.assertRegex(meta["doc_id"], DOC_ID_RE)
            self.assertEqual(meta["resource_uri"], f"s7://documents/{meta['doc_id']}.pdf")
            self.assertGreaterEqual(meta["page_count"], 8)
            self.assertIn("pdf_base64", meta)

            pdf_path = Path(meta["pdf_path"])
            self.assertTrue(pdf_path.is_file())
            pdf_bytes = pdf_path.read_bytes()
            self.assertEqual(hashlib.sha256(pdf_bytes).hexdigest(), meta["sha256"])
            self.assertEqual(base64.b64decode(meta["pdf_base64"]), pdf_bytes)

            # Structural PDF 1.4 verification + stream decompression
            streams = _assert_valid_pdf_14(self, pdf_bytes)
            all_text = "\n".join(streams)

            # Mixed page orientations: A4 Portrait + A4 Landscape for LAD diagrams
            self.assertIn(b"/MediaBox [0 0 595.28 841.89]", pdf_bytes)
            self.assertIn(b"/MediaBox [0 0 841.89 595.28]", pdf_bytes)

            # Running Page X of Y footer
            self.assertIn(f"Page 2 of {meta['page_count']}", all_text)

            # Vector LAD drawing primitives (move, line, cubic Bezier coils, rect)
            self.assertRegex(all_text, r"\d+\.\d+ \d+\.\d+ m \d+\.\d+ \d+\.\d+ l S")
            self.assertRegex(all_text, r"\d+\.\d+ \d+\.\d+ \d+\.\d+ \d+\.\d+ \d+\.\d+ \d+\.\d+ c S")
            self.assertIn("re B", all_text)

            # Dual-line symbolic tags + absolute S7 addresses in LAD & tables
            for expected_token in (
                "ConveyorLine_A1",
                "6ES7 315-2EH14-0AB0",
                "Start_PB",
                "EStop_NC",
                "Conveyor_Motor",
                "I 0.0",
                "Q 0.0",
                "S_ODT",
                "S_CU",
                "MOVE",
                "MATH",
                "CALL FC 10",
                "DOUBLE COIL",
                "DB10",
                "UDT1",
                "SetpointSpeed",
                "S1_IDLE",
                "S2_RUN",
                "fat_abc123456789",
                "Appendix A. Complete Source Code Listing",
            ):
                self.assertIn(expected_token, all_text, f"Missing expected dossier content: {expected_token}")

            # Zero secret leakage
            self.assertNotIn("SUPER_SECRET_ED25519_PRIVATE_KEY_DO_NOT_LEAK", all_text)
            self.assertNotIn("SECRET_TOKEN_99999", all_text)

            # Store security: valid retrieval & path traversal rejection
            self.assertEqual(store.read_pdf_bytes(meta["doc_id"]), pdf_bytes)
            for bad_id in ("../etc/passwd", "doc_../../etc", "doc_ZZZZZZZZZZZZ", "", "doc_123"):
                with self.assertRaises(ValueError):
                    store.read_pdf_bytes(bad_id)


class TestMCPToolBinaryResourceReadOnlyAndCLI(unittest.TestCase):
    """Test MCP tool s7_export_documentation_pdf, binary resource s7://documents/{doc_id}.pdf, read-only guard & CLI."""

    def setUp(self) -> None:
        self._orig_mode = srv.ACTIVE_ACCESS_MODE
        self._orig_doc_store = srv.PDF_DOCUMENT_STORE
        self._tmpdir = tempfile.TemporaryDirectory()
        srv.PDF_DOCUMENT_STORE = PDFDocumentStore(Path(self._tmpdir.name) / "docs")

    def tearDown(self) -> None:
        srv.ACTIVE_ACCESS_MODE = self._orig_mode
        srv.PDF_DOCUMENT_STORE = self._orig_doc_store
        self._tmpdir.cleanup()

    def test_mcp_tool_works_in_read_only_mode_and_serves_binary_pdf_resource(self) -> None:
        srv.set_access_mode("read-only")
        blocks = _sample_full_plc_blocks()
        symbols = _sample_symbols()

        # 1. Confined workspace export succeeds even in read-only mode
        res = json.loads(
            srv.s7_export_documentation_pdf(
                project_name="ReadOnlyDossier",
                blocks=blocks,
                symbols=symbols,
                plc_family="S7-300",
                include_base64=False,
            )
        )
        self.assertTrue(res["ok"], res)
        doc_id = res["doc_id"]
        self.assertRegex(doc_id, DOC_ID_RE)
        self.assertEqual(res["resource_uri"], f"s7://documents/{doc_id}.pdf")
        self.assertNotIn("pdf_base64", res)

        # 2. Binary MCP resource returns raw %PDF-1.4 bytes matching saved file SHA-256
        raw_bytes = srv.resource_s7_document_pdf(doc_id)
        self.assertIsInstance(raw_bytes, bytes)
        self.assertTrue(raw_bytes.startswith(b"%PDF-1.4\n"))
        self.assertEqual(hashlib.sha256(raw_bytes).hexdigest(), res["sha256"])
        self.assertEqual(Path(res["pdf_path"]).read_bytes(), raw_bytes)

        # 3. Custom output_path outside confined docs store is blocked in read-only mode
        outside_path = Path(self._tmpdir.name) / "outside_custom.pdf"
        denied = json.loads(
            srv.s7_export_documentation_pdf(
                project_name="BlockedOutside",
                blocks=blocks,
                output_path=str(outside_path),
            )
        )
        self.assertFalse(denied.get("success", True), denied)
        self.assertFalse(outside_path.exists())

        # 4. In read-write mode, custom output_path succeeds and base64 guard works
        srv.set_access_mode("read-write")
        ok_custom = json.loads(
            srv.s7_export_documentation_pdf(
                project_name="AllowedCustom",
                blocks=blocks,
                symbols=symbols,
                output_path=str(outside_path),
                include_base64=True,
                max_base64_bytes=4096,  # intentionally tiny to test base64_omitted guard
            )
        )
        self.assertTrue(ok_custom["ok"], ok_custom)
        self.assertTrue(outside_path.is_file())
        self.assertTrue(ok_custom.get("base64_omitted"))
        self.assertNotIn("pdf_base64", ok_custom)

        # 5. Inline base64 succeeds when within max_base64_bytes
        ok_b64 = json.loads(
            srv.s7_export_documentation_pdf(
                project_name="InlineB64",
                blocks={"OB1": blocks["OB1"]},
                symbols=symbols,
                include_base64=True,
                max_base64_bytes=262144,
            )
        )
        self.assertTrue(ok_b64["ok"], ok_b64)
        self.assertIn("pdf_base64", ok_b64)
        decoded = base64.b64decode(ok_b64["pdf_base64"])
        self.assertEqual(hashlib.sha256(decoded).hexdigest(), ok_b64["sha256"])

    def test_handover_package_generate_pdf_and_gateway_discovery(self) -> None:
        srv.set_access_mode("read-write")
        disc = json.loads(srv.s7_discover(query="pdf ladder documentation", detail="compact"))
        self.assertTrue(disc["ok"])
        self.assertIn("s7_export_documentation_pdf", disc["tools_toon"])

        out_dir = Path(self._tmpdir.name) / "handover"
        out_dir.mkdir(parents=True, exist_ok=True)
        handover = json.loads(
            srv.s7_generate_handover_package(
                project_name="HandoverPDFTest",
                output_dir=str(out_dir),
                generate_pdf=True,
            )
        )
        self.assertTrue(handover["success"], handover)
        self.assertTrue(Path(handover["pdf_path"]).is_file())
        self.assertRegex(handover["doc_id"], DOC_ID_RE)
        self.assertEqual(handover["pdf_resource_uri"], f"s7://documents/{handover['doc_id']}.pdf")
        raw = srv.resource_s7_document_pdf(handover["doc_id"])
        self.assertTrue(raw.startswith(b"%PDF-1.4\n"))

        # Workspace status resource reports generated PDF documents count
        ws = json.loads(srv.resource_s7_workspace_status())
        self.assertGreaterEqual(ws["generated_pdf_documents"], 1)

    def test_cli_export_pdf_demo_subcommand(self) -> None:
        out_pdf = Path(self._tmpdir.name) / "cli_demo_dossier.pdf"
        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "simatic_s7_mcp_server.py"),
                "export-pdf",
                "--demo",
                "--output",
                str(out_pdf),
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, f"CLI export-pdf failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"], payload)
        self.assertTrue(out_pdf.is_file())
        streams = _assert_valid_pdf_14(self, out_pdf.read_bytes())
        self.assertIn("Conveyor", "\n".join(streams))


if __name__ == "__main__":
    unittest.main()
