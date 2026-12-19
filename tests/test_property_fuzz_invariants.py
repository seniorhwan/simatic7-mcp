"""Deterministic seeded property-based fuzzing for LAD, PDF 1.4, and S7 parsers.

Zero external dependencies (stdlib `random` with explicit replay seeds). Any
failure prints the exact seed and counterexample input for instant reproduction.
"""

from __future__ import annotations

import math
import random
import re
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import lad_converter  # noqa: E402
from simatic_s7_mcp.pdf_docs import (  # noqa: E402
    PDFDocumentStore,
    extract_block_local_variables,
    extract_db_or_udt_layout,
    generate_plc_documentation_pdf,
    normalize_symbols,
    parse_block_for_lad_diagrams,
)
from simatic_s7_mcp.runtime_engine import (  # noqa: E402
    decode_s7_value,
    encode_s7_value,
    parse_s7_address,
)

FUZZ_SEED = 20261219


def _assert_pdf_binary_invariants(tc: unittest.TestCase, pdf_bytes: bytes, context: str) -> None:
    tc.assertTrue(pdf_bytes.startswith(b"%PDF-1.4\n"), f"{context}: missing %PDF-1.4 header")
    tc.assertTrue(pdf_bytes.rstrip().endswith(b"%%EOF"), f"{context}: missing %%EOF trailer")
    m_start = re.search(rb"startxref\n(\d+)\n%%EOF", pdf_bytes)
    tc.assertIsNotNone(m_start, f"{context}: missing startxref")
    xref_offset = int(m_start.group(1))
    tc.assertEqual(pdf_bytes[xref_offset : xref_offset + 4], b"xref", f"{context}: bad startxref offset")
    xref_sec = pdf_bytes[xref_offset : m_start.start()].decode("ascii")
    entries = re.findall(r"^(\d{10}) (\d{5}) ([nf])\s*$", xref_sec, flags=re.MULTILINE)
    tc.assertGreater(len(entries), 4, f"{context}: too few xref objects")
    for obj_idx, (off_str, _gen, flag) in enumerate(entries):
        if flag == "n":
            off = int(off_str)
            prefix = f"{obj_idx} 0 obj".encode("ascii")
            tc.assertEqual(
                pdf_bytes[off : off + len(prefix)],
                prefix,
                f"{context}: xref mismatch for object {obj_idx} at offset {off}",
            )
    # Decompress every FlateDecode stream to verify zero corrupt streams
    pos = 0
    stream_count = 0
    while True:
        idx = pdf_bytes.find(b"stream\n", pos)
        if idx == -1:
            break
        start = idx + len(b"stream\n")
        end = pdf_bytes.find(b"\nendstream", start)
        tc.assertNotEqual(end, -1, f"{context}: unterminated stream")
        decompressed = zlib.decompress(pdf_bytes[start:end])
        tc.assertGreater(len(decompressed), 0, f"{context}: empty decompressed stream")
        stream_count += 1
        pos = end + len(b"\nendstream")
    tc.assertGreaterEqual(stream_count, 1, f"{context}: no compressed streams found")


def _random_boolean_expr_lines(rng: random.Random, tags: List[str], depth: int = 0) -> List[str]:
    """Generate random valid S7 STL Boolean contact sequences."""
    n = rng.randint(1, 4 if depth == 0 else 2)
    lines: List[str] = []
    for i in range(n):
        if depth < 1 and rng.random() < 0.25 and i > 0:
            opener = rng.choice(["A(", "AN(", "O(", "ON("])
            lines.append(opener)
            lines.extend(_random_boolean_expr_lines(rng, tags, depth=depth + 1))
            lines.append(")")
        else:
            op = rng.choice(["A", "AN", "O", "ON"]) if i > 0 else rng.choice(["A", "AN", "O", "ON"])
            lines.append(f"{op} {rng.choice(tags)}")
    return lines


def _evil_pdf_text(rng: random.Random, max_len: int = 48) -> str:
    """Generate adversarial text with PDF syntax delimiters, escapes, whitespace, and non-ASCII."""
    alphabet = "abcXYZ0123456789()\\/<>[]{}%\"'\t\r\n -_+=:;!?éöüßΩ✓"
    return "".join(rng.choice(alphabet) for _ in range(rng.randint(0, max_len)))


class TestPropertyFuzzInvariants(unittest.TestCase):
    def test_fuzz_lad_boolean_truth_table_and_idempotency(self) -> None:
        rng = random.Random(FUZZ_SEED)
        tags = ["I 0.0", "I 0.1", "I 0.2", "I 0.3", "M 1.0"]

        for trial in range(60):
            contact_lines = _random_boolean_expr_lines(rng, tags)
            coil_op = rng.choice(["=", "S", "R"])
            coil_dst = rng.choice(["Q 0.0", "Q 0.1", "M 2.0"])
            src = (
                "FUNCTION FC 1 : VOID\n"
                "TITLE = \"Fuzz Block\"\n"
                "BEGIN\n"
                "NETWORK\n"
                f"TITLE = Fuzz Trial {trial}\n"
                + "\n".join(f"      {ln};" for ln in contact_lines)
                + f"\n      {coil_op}     {coil_dst};\n"
                "END_FUNCTION\n"
            )
            ctx = f"seed={FUZZ_SEED} trial={trial} contacts={contact_lines!r}"
            conv = lad_converter.convert_awl_to_pure_lad(src)
            audit = lad_converter.audit_lad_renderability(conv, block_name="FC1")
            self.assertTrue(audit["is_100_percent_lad"], f"{ctx} -> not 100% LAD: {audit}")

            # 2^N truth-table equivalence proof
            nets = lad_converter.parse_awl_networks(conv)
            self.assertEqual(len(nets), 1, f"{ctx} -> expected 1 network, got {len(nets)}")
            conv_contacts = [ln for ln in nets[0]["clean_instructions"] if not ln.startswith(("= ", "S ", "R "))]
            eq, msg = lad_converter.verify_boolean_equivalence(contact_lines, conv_contacts)
            self.assertTrue(eq, f"{ctx} -> truth-table mismatch: {msg} (conv={conv_contacts!r})")

            # Idempotency proof: convert(convert(x)) == convert(x)
            reconv = lad_converter.convert_awl_to_pure_lad(conv)
            self.assertEqual(
                lad_converter.parse_awl_networks(conv),
                lad_converter.parse_awl_networks(reconv),
                f"{ctx} -> conversion is not idempotent",
            )

    def test_fuzz_lad_multi_action_and_adversarial_inputs_never_crash(self) -> None:
        rng = random.Random(FUZZ_SEED + 1)
        op_pool = [
            "A I 0.0", "AN I 0.1", "O M 0.0", "ON M 0.1", "X I 0.2",
            "A(", "O(", ")", "NOT", "FP M 1.0", "FN M 1.1",
            "= Q 0.0", "S Q 0.1", "R Q 0.2",
            "L 10", "L MW 2", "L S5T#2S", "T MW 4", "+I", "-I", "*I",
            "SD T 1", "CU C 1", "JNB m001", "m001: NOP 0",
            "OPN DB 5", "LAR1 P#0.0", "BEC", "BEU", "TAK", "PUSH", "POP",
            "NOP 0", "BLD 103", "CALL FC 9", "garbage??", "", "/// comment",
        ]
        for trial in range(50):
            body = [rng.choice(op_pool) for _ in range(rng.randint(0, 18))]
            src = (
                "ORGANIZATION_BLOCK OB 1\nBEGIN\nNETWORK\nTITLE = Fuzz\n"
                + "\n".join(f"      {ln};" for ln in body)
                + "\nEND_ORGANIZATION_BLOCK\n"
            )
            # Must never raise unhandled exceptions in validate, audit, or convert
            rep = lad_converter.validate_lad_source(src)
            self.assertGreaterEqual(rep.total_networks, 0, f"trial={trial}")
            audit = lad_converter.audit_lad_renderability(src, block_name="OB1")
            self.assertIn("lad_render_ratio_pct", audit, f"trial={trial}")
            conv = lad_converter.convert_awl_to_pure_lad(src)
            self.assertIsInstance(conv, str, f"trial={trial}")
            # Parse converted result for LAD PDF model without crashing
            models = parse_block_for_lad_diagrams("OB1", src)
            self.assertIsInstance(models, list, f"trial={trial}")

    def test_fuzz_pdf_generation_xref_and_stream_integrity(self) -> None:
        rng = random.Random(FUZZ_SEED + 2)
        with tempfile.TemporaryDirectory() as td:
            store = PDFDocumentStore(Path(td) / "docs")
            # Edge case 1: completely empty project
            empty_res = generate_plc_documentation_pdf(
                project_name="Empty (Test) \\ Project",
                blocks={},
                symbols=[],
                document_store=store,
            )
            _assert_pdf_binary_invariants(self, Path(empty_res["pdf_path"]).read_bytes(), "empty-project")
            self.assertTrue(empty_res["verification_summary"]["text_verification_passed"])

            # Randomized adversarial projects with PDF-special characters & mixed block types
            for trial in range(15):
                blocks: Dict[str, str] = {}
                n_blocks = rng.randint(1, 5)
                for b in range(n_blocks):
                    kind = rng.choice(["FC", "OB", "DB", "UDT", "SCL"])
                    if kind in ("FC", "OB"):
                        bname = f"{kind}{b + 1}"
                        hdr = f"ORGANIZATION_BLOCK OB {b + 1}" if kind == "OB" else f"FUNCTION FC {b + 1} : VOID"
                        end = "END_ORGANIZATION_BLOCK" if kind == "OB" else "END_FUNCTION"
                        n_nets = rng.randint(1, 6)
                        nets_txt = []
                        for ni in range(n_nets):
                            title = _evil_pdf_text(rng, 40).replace("\n", " ").replace("\r", " ")
                            if rng.random() < 0.7:
                                nets_txt.append(
                                    f"NETWORK\nTITLE = {title}\n      A     I 0.{ni % 8};\n      AN    I 1.{ni % 8};\n      =     Q 0.{ni % 8};\n"
                                )
                            else:
                                nets_txt.append(
                                    f"NETWORK\nTITLE = {title}\n      OPN   DB 10;\n      A     DBX 0.0;\n      =     Q 1.{ni % 8};\n"
                                )
                        blocks[bname] = f"{hdr}\nTITLE = \"{_evil_pdf_text(rng, 24).replace(chr(10), ' ')}\"\nBEGIN\n" + "\n".join(nets_txt) + f"\n{end}\n"
                    elif kind == "DB":
                        bname = f"DB{10 + b}"
                        fields = [
                            f"    F_{fi} : {rng.choice(['BOOL', 'BYTE', 'WORD', 'INT', 'DWORD', 'REAL'])} ; // {_evil_pdf_text(rng, 24).replace(chr(10), ' ')}"
                            for fi in range(rng.randint(1, 8))
                        ]
                        blocks[bname] = f"DATA_BLOCK DB {10 + b}\n  STRUCT\n" + "\n".join(fields) + "\n  END_STRUCT ;\nBEGIN\nEND_DATA_BLOCK\n"
                    elif kind == "UDT":
                        bname = f"UDT{b + 1}"
                        blocks[bname] = f"TYPE UDT {b + 1}\n  STRUCT\n    Flag : BOOL ;\n    Val : INT ;\n  END_STRUCT ;\nEND_TYPE\n"
                    else:
                        bname = f"FC{20 + b}_SCL"
                        blocks[bname] = f"FUNCTION FC {20 + b} : VOID\nBEGIN\n  // {_evil_pdf_text(rng, 30).replace(chr(10), ' ')}\n  MW10 := 1;\nEND_FUNCTION\n"

                symbols: List[Dict[str, Any]] = [
                    {
                        "symbol": f"TAG_{si}_{_evil_pdf_text(rng, 6).replace(chr(10), '')}",
                        "address": f"{rng.choice(['I', 'Q', 'M'])} {rng.randint(0, 15)}.{rng.randint(0, 7)}",
                        "data_type": "BOOL",
                        "comment": _evil_pdf_text(rng, 50),
                    }
                    for si in range(rng.randint(0, 16))
                ]
                proj_name = _evil_pdf_text(rng, 30).replace("\n", " ") or f"FuzzProj_{trial}"
                res = generate_plc_documentation_pdf(
                    project_name=proj_name,
                    blocks=blocks,
                    symbols=symbols,
                    document_store=store,
                )
                ctx = f"seed={FUZZ_SEED + 2} trial={trial} proj={proj_name!r}"
                pdf_bytes = Path(res["pdf_path"]).read_bytes()
                _assert_pdf_binary_invariants(self, pdf_bytes, ctx)
                vs = res["verification_summary"]
                self.assertEqual(vs["data_blocks_count"], sum(1 for k in blocks if k.startswith(("DB", "UDT"))), ctx)
                self.assertEqual(
                    vs["text_verification_passed"],
                    (vs["stl_fallback_networks"] == 0 and vs["double_coil_alerts"] == 0),
                    ctx,
                )
                # Ensure normalize_symbols & variable extractors agree without crashing
                self.assertIsInstance(normalize_symbols(symbols), list, ctx)
                for bn, bs in blocks.items():
                    self.assertIsInstance(extract_block_local_variables(bn, bs), list, ctx)
                    if bn.startswith(("DB", "UDT")):
                        layout = extract_db_or_udt_layout(bn, bs)
                        prev_off = -1.0
                        for row in layout:
                            parts = str(row.get("offset", "0.0")).split(".")
                            cur_off = int(parts[0]) + (int(parts[1]) / 10.0 if len(parts) > 1 else 0.0)
                            self.assertGreaterEqual(cur_off, prev_off, f"{ctx} non-monotonic DB offset in {bn}")
                            prev_off = cur_off

    def test_fuzz_s7_address_encode_decode_roundtrip(self) -> None:
        rng = random.Random(FUZZ_SEED + 3)

        a_bool = parse_s7_address("M0.0")
        a_byte = parse_s7_address("MB0")
        a_word = parse_s7_address("MW0")
        a_int = parse_s7_address("DB1.DBW0", data_type="INT")
        a_dword = parse_s7_address("MD0")
        a_dint = parse_s7_address("DB1.DBD0", data_type="DINT")
        a_real = parse_s7_address("DB1.DBD4", data_type="REAL")

        # Round-trip invariants for every core scalar S7 data type
        for _ in range(100):
            # BOOL
            bval = rng.choice([True, False])
            self.assertEqual(decode_s7_value(a_bool, encode_s7_value(a_bool, bval)), bval)
            # BYTE
            by = rng.randint(0, 255)
            self.assertEqual(decode_s7_value(a_byte, encode_s7_value(a_byte, by)), by)
            # WORD
            wd = rng.randint(0, 65535)
            self.assertEqual(decode_s7_value(a_word, encode_s7_value(a_word, wd)), wd)
            # INT
            iv = rng.randint(-32768, 32767)
            self.assertEqual(decode_s7_value(a_int, encode_s7_value(a_int, iv)), iv)
            # DWORD
            dw = rng.randint(0, 0xFFFFFFFF)
            self.assertEqual(decode_s7_value(a_dword, encode_s7_value(a_dword, dw)), dw)
            # DINT
            di = rng.randint(-2147483648, 2147483647)
            self.assertEqual(decode_s7_value(a_dint, encode_s7_value(a_dint, di)), di)
            # REAL (float32 round-trip)
            fv = struct.unpack(">f", struct.pack(">f", rng.uniform(-1e5, 1e5)))[0]
            out_f = decode_s7_value(a_real, encode_s7_value(a_real, fv))
            self.assertTrue(math.isclose(out_f, fv, rel_tol=1e-6, abs_tol=1e-6))

        # Valid address corpus parses with expected area & bit bounds
        for _ in range(80):
            area = rng.choice(["I", "Q", "M"])
            byte_off = rng.randint(0, 1024)
            bit_off = rng.randint(0, 7)
            addr = f"{area} {byte_off}.{bit_off}"
            parsed = parse_s7_address(addr)
            self.assertEqual(parsed.byte_offset, byte_off, addr)
            self.assertEqual(parsed.bit_offset, bit_off, addr)
            self.assertEqual(parsed.data_type, "BOOL", addr)

        # Adversarial garbage addresses must raise ValueError cleanly (never AttributeError/IndexError)
        bad_inputs = ["", "   ", "ZZ999.9", "I 0.9", "DB-1.DBW0", "M 99999999999999999999999", "DROP TABLE", "()\\"]
        for bad in bad_inputs:
            with self.assertRaises((ValueError, TypeError), msg=f"bad address {bad!r} did not fail cleanly"):
                parse_s7_address(bad)

    def test_invariant_checker_catches_synthetic_defects(self) -> None:
        from scripts import check_invariants

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "pyproject.toml").write_text('[project]\nversion = "3.2.0"\n', encoding="utf-8")
            (root / "server.json").write_text('{"version": "3.1.0", "packages": [{"version": "3.2.0"}]}', encoding="utf-8")
            (root / "package.json").write_text('{"version": "3.0.0"}', encoding="utf-8")
            (root / "dev_server.mjs").write_text('const X = { version: "2.9.0" };\n', encoding="utf-8")
            errs = check_invariants.check_version_consistency(root)
            self.assertEqual(len(errs), 3, errs)

            # Silent except ratchet must catch ANY new bare except-pass in a new file
            bad_py = root / "new_module.py"
            bad_py.write_text("def f():\n    try:\n        return 1\n    except Exception:\n        pass\n", encoding="utf-8")
            s_errs, s_counts = check_invariants.check_silent_except_ratchet(root)
            self.assertEqual(s_counts["new_module.py"], 1)
            self.assertTrue(any("new_module.py" in e for e in s_errs), s_errs)


if __name__ == "__main__":
    unittest.main()
