"""Unit tests for catalog mapping, line expansion, SJ Trials sheet verification, and formatters (§2 & §4)."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

from cl_trials_orderer.catalog import (
    check_pack_size_is_single_lens,
    expand_order_lines,
    is_ambiguous_catalog_matches,
    resolve_luna_product,
)
from cl_trials_orderer.formatter import (
    build_sheet_row_record,
    format_confirmation_message,
    format_sheet_date,
    format_sheet_lenses_cell,
)
from cl_trials_orderer.io_loader import (
    MissingInstructionError,
    load_orders_json,
    load_stock_order_csv,
)
from cl_trials_orderer.models import (
    LunaOrderLineResult,
    SheetRowRecord,
    TrialOrderLineInput,
    TrialOrderRequest,
    TrialOrderResult,
    format_axis_3digit,
    format_axis_portal,
    format_diopter,
    format_patient_comments,
)
from cl_trials_orderer.sheet_client import (
    GoogleSheetsApiClient,
    GSheetsCliClient,
    InMemorySheetClient,
    JsonFileSheetClient,
    SheetReadBackMismatchError,
    SheetWritePolicyError,
    _decode_cell_str,
    _decode_sheets_date,
    find_active_duplicate_sheet_rows,
    write_and_verify_sheet_row,
)

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fixtures"


class TestCatalogAndExpansion(unittest.TestCase):
    def test_confirmed_product_mappings(self) -> None:
        self.assertEqual(
            resolve_luna_product("Biofinity Toric").product_luna,
            "up&up Mon Perf Ast/Biof Tor 1p (Dx)",
        )
        self.assertEqual(
            resolve_luna_product("Biofinity Toric (CooperVision)").product_luna,
            "up&up Mon Perf Ast/Biof Tor 1p (Dx)",
        )
        self.assertEqual(
            resolve_luna_product("MyDay daily disposable (sphere)").product_luna,
            "up&up perf/MyDay 5pk (Dx) (Dx)",
        )
        self.assertEqual(
            resolve_luna_product("MyDay daily disposable toric").product_luna,
            "up&up perf astig/MyDay Trc 5pk (Dx)",
        )
        self.assertEqual(
            resolve_luna_product("Acuvue Oasys 1-Day with HydraLuxe for Astigmatism").product_luna,
            "Acuvue Oasys 1-Day Astigmatism",
        )

    def test_not_in_catalog_products_blocked_without_substitution(self) -> None:
        for rx_name in ("plain Biofinity Toric", "GP lens", "RGP", "Arise ortho-k"):
            res = resolve_luna_product(rx_name)
            self.assertIsNone(res.product_luna, msg=f"{rx_name} must not map to a substitute")
            self.assertIsNotNone(res.blocked_reason)

    def test_pack_size_check_enforces_1p(self) -> None:
        self.assertEqual(check_pack_size_is_single_lens("up&up Mon Perf Ast/Biof Tor 1p (Dx)"), (True, 1))
        self.assertEqual(check_pack_size_is_single_lens("Acuvue Oasys 1-Day Astigmatism"), (True, None))
        self.assertEqual(check_pack_size_is_single_lens("Some Lens 6p"), (False, 6))
        self.assertEqual(check_pack_size_is_single_lens("Some Lens 30 pack"), (False, 30))

    def test_ambiguous_multifocal_detection(self) -> None:
        candidates = [
            "Biofinity Toric MF D Trial",
            "Biofinity Toric MF N Trial",
            "Biofinity Toric XR",
        ]
        self.assertTrue(is_ambiguous_catalog_matches("Biofinity Toric", candidates))
        self.assertFalse(
            is_ambiguous_catalog_matches(
                "up&up Mon Perf Ast/Biof Tor 1p (Dx)",
                ["up&up Mon Perf Ast/Biof Tor 1p (Dx)"],
            )
        )

    def test_example_1_patient_pairs_and_comments(self) -> None:
        orders = load_orders_json(FIXTURES_DIR / "dummy_orders.json")
        req1 = orders[0]  # Jordan Ellis, 12 pairs
        lines = expand_order_lines(req1)
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0].eye, "OD")
        self.assertEqual(lines[0].quantity_lenses, 12)
        self.assertEqual(lines[0].comments, "el,jo")
        self.assertEqual(lines[0].product_luna, "up&up Mon Perf Ast/Biof Tor 1p (Dx)")
        self.assertEqual(lines[1].eye, "OS")
        self.assertEqual(lines[1].quantity_lenses, 12)
        self.assertEqual(lines[1].comments, "el,jo")

    def test_example_3_two_axes_for_one_eye(self) -> None:
        orders = load_orders_json(FIXTURES_DIR / "dummy_orders.json")
        req3 = orders[2]  # Sam Ortiz, OD x020 and x030, OS x180, 2 pairs
        lines = expand_order_lines(req3)
        self.assertEqual(len(lines), 3)
        self.assertEqual([(ln.eye, ln.axis, ln.quantity_lenses, ln.comments) for ln in lines], [
            ("OD", 20, 2, "or,sa"),
            ("OD", 30, 2, "or,sa"),
            ("OS", 180, 2, "or,sa"),
        ])
        self.assertEqual(sum(ln.quantity_lenses for ln in lines), 6)

    def test_formatting_helpers(self) -> None:
        self.assertEqual(format_diopter(-8.0), "-8.00")
        self.assertEqual(format_diopter(4.75), "+4.75")
        self.assertEqual(format_axis_3digit(20), "020")
        self.assertEqual(format_axis_portal(20, zero_padded=False), "20")
        self.assertEqual(format_axis_portal(20, zero_padded=True), "020")
        self.assertEqual(format_patient_comments("Ellis", "Jordan"), "el,jo")
        self.assertEqual(format_sheet_date(date(2026, 12, 1)), "12/1/26")


class TestIoLoaderSafety(unittest.TestCase):
    def test_missing_instruction_source_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "bad.json"
            p.write_text(
                json.dumps(
                    {
                        "order_type": "stock",
                        "lines": [
                            {
                                "product_rx": "MyDay",
                                "eye": "OD",
                                "sph": -2.0,
                                "bc": 8.4,
                                "dia": 14.2,
                                "quantity_lenses": 1,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(MissingInstructionError):
                load_orders_json(p)

    def test_load_stock_csv_requires_instruction_source(self) -> None:
        csv_path = FIXTURES_DIR / "dummy_stock_order.csv"
        with self.assertRaises(MissingInstructionError):
            load_stock_order_csv(csv_path, instruction_source="")
        req = load_stock_order_csv(
            csv_path, instruction_source="WhatsApp stock table 2026-12-01 09:15"
        )
        self.assertEqual(req.order_type, "stock")
        self.assertEqual(len(req.lines), 5)
        self.assertEqual(req.comments_value, "")


class TestSheetClientAndFormatters(unittest.TestCase):
    def test_sheet_row_policy_blocks_forbidden_columns(self) -> None:
        client = InMemorySheetClient(start_row_if_empty=252)
        bad_row = SheetRowRecord(
            row_number=252,
            date_str="12/1/26",
            age_formula="=today()-B252",
            last_name="Ellis",
            first_name="Jordan",
            patient_number="111222333",
            lenses="Biofinity Toric\nOD -4.00-1.25x180",
            complete="yes",  # Col L NEVER fill (§4.2)
        )
        with self.assertRaises(SheetWritePolicyError):
            write_and_verify_sheet_row(client, bad_row)

    def test_sheet_readback_catches_typo_and_retries(self) -> None:
        # Mirrors §4.2 real gotcha: keystroke error x1700 caught on read-back, cleared, re-entered as x170
        client = InMemorySheetClient(
            start_row_if_empty=252,
            corrupt_first_write_lenses="Biofinity Toric\nOD -4.00-1.25x180\nOS -3.50-1.25x1700",
        )
        req = TrialOrderRequest(
            order_type="patient",
            instruction_source="Order CL trials chat 2026-12-01 09:00",
            patient_first_name="Jordan",
            patient_last_name="Ellis",
            patient_number="111222333",
            instructions="MNCL dispense",
            quantity_pairs=12,
            lines=[],
        )
        ordered_lines = [
            LunaOrderLineResult(
                product_luna="up&up Mon Perf Ast/Biof Tor 1p (Dx)",
                product_rx="Biofinity Toric",
                eye="OD",
                sph=-4.0,
                cyl=-1.25,
                axis=180,
                add=None,
                bc=8.7,
                dia=14.5,
                quantity_lenses=12,
                comments="el,jo",
                status="ordered",
            ),
            LunaOrderLineResult(
                product_luna="up&up Mon Perf Ast/Biof Tor 1p (Dx)",
                product_rx="Biofinity Toric",
                eye="OS",
                sph=-3.5,
                cyl=-1.25,
                axis=170,
                add=None,
                bc=8.7,
                dia=14.5,
                quantity_lenses=12,
                comments="el,jo",
                status="ordered",
            ),
        ]
        row = build_sheet_row_record(
            row_number=252,
            order_date=date(2026, 12, 1),
            request=req,
            lines=ordered_lines,
        )
        verified = write_and_verify_sheet_row(client, row)
        self.assertEqual(client.write_calls, 2)
        self.assertEqual(client.clear_calls, 1)
        self.assertEqual(verified.lenses, "Biofinity Toric\nOD -4.00-1.25x180\nOS -3.50-1.25x170")
        self.assertEqual(verified.age_formula, "=today()-B252")

    def test_active_vs_received_duplicate_sheet_row(self) -> None:
        lenses = "Biofinity Toric\nOD -4.00-1.25x180\nOS -3.50-1.25x170"
        received_row = SheetRowRecord(
            row_number=239,
            last_name="Ellis",
            first_name="Jordan",
            lenses=lenses,
            received="11/02",
        )
        active_row = SheetRowRecord(
            row_number=252,
            last_name="Ellis",
            first_name="Jordan",
            lenses=lenses,
        )
        self.assertEqual(
            find_active_duplicate_sheet_rows(
                [received_row], last_name="Ellis", first_name="Jordan", lenses_text=lenses
            ),
            [],
        )
        self.assertEqual(
            len(
                find_active_duplicate_sheet_rows(
                    [received_row, active_row],
                    last_name="Ellis",
                    first_name="Jordan",
                    lenses_text=lenses,
                )
            ),
            1,
        )

    def test_confirmation_message_patient_and_stock(self) -> None:
        patient_res = TrialOrderResult(
            order_type="patient",
            patient="Ellis, Jordan",
            patient_number="111222333",
            order_date="2026-12-01",
            confirmation="PV00000001",
            store="9669",
            shipping="Economy",
            lines=[
                LunaOrderLineResult(
                    product_luna="up&up Mon Perf Ast/Biof Tor 1p (Dx)",
                    product_rx="Biofinity Toric",
                    eye="OD",
                    sph=-4.0,
                    cyl=-1.25,
                    axis=180,
                    add=None,
                    bc=8.7,
                    dia=14.5,
                    quantity_lenses=12,
                    comments="el,jo",
                    status="low_stock",
                ),
                LunaOrderLineResult(
                    product_luna="up&up Mon Perf Ast/Biof Tor 1p (Dx)",
                    product_rx="Biofinity Toric",
                    eye="OS",
                    sph=-3.5,
                    cyl=-1.25,
                    axis=170,
                    add=None,
                    bc=8.7,
                    dia=14.5,
                    quantity_lenses=12,
                    comments="el,jo",
                    status="ordered",
                ),
            ],
            lines_ordered=2,
            lines_failed=0,
            lenses_total=24,
            sheet_row=252,
            sheet_row_added=True,
            status="completed",
            flags=["low_stock"],
        )
        msg = format_confirmation_message(
            patient_res,
            order_date=date(2026, 12, 1),
            instructions="MNCL dispense",
            quantity_pairs=12,
        )
        self.assertIn("Trial order placed — confirmation PV00000001, Dec 1, economy shipping to store 9669.", msg)
        self.assertIn("Ordered 12 pairs (24 lenses total):", msg)
        self.assertIn("flagged Low Stock at ordering, ships when available, does not delay the rest.", msg)
        self.assertIn("Recorded on the SJ Trials sheet, row 252. Instructions: MNCL dispense.", msg)

    def test_json_file_sheet_client_persists_across_instances(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sheet_path = Path(tmp) / "sj_trials.json"
            client1 = JsonFileSheetClient(sheet_path, start_row_if_empty=252)
            self.assertEqual(client1.find_next_blank_row(), 252)
            row = SheetRowRecord(
                row_number=252,
                date_str="12/1/26",
                age_formula="=today()-B252",
                last_name="Ellis",
                first_name="Jordan",
                patient_number="111222333",
                lenses="Biofinity Toric\nOD -4.00-1.25x180",
                instructions="MNCL dispense",
            )
            verified = write_and_verify_sheet_row(client1, row)
            self.assertEqual(verified.row_number, 252)

            client2 = JsonFileSheetClient(sheet_path, start_row_if_empty=252)
            self.assertEqual(client2.find_next_blank_row(), 253)
            loaded = client2.read_row(252)
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded.last_name, "Ellis")
            self.assertEqual(loaded.instructions, "MNCL dispense")

    def test_google_sheets_api_client_policy_and_typo_retry(self) -> None:
        class _MockWorksheet:
            def __init__(self) -> None:
                # 14 columns B..O; header row 1 + existing row 251
                self.grid: dict[int, list[str]] = {
                    1: ["Date", "Age", "Last", "First", "Number", "", "Lenses", "Rec", "InOpt", "Ship", "Comp", "", "", "Inst"],
                    251: ["11/30/26", "=today()-B251", "Doe", "Pat", "999888777", "", "Biofinity Toric\nOD -2.00-0.75x180", "12/01", "", "", "yes", "", "", ""],
                }
                self.batch_update_calls: list[tuple[list[dict[str, object]], str]] = []
                self.batch_clear_calls: list[list[str]] = []
                self.corrupt_first_write = True

            def get(self, cell_range: str, value_render_option: str = "FORMATTED_VALUE") -> list[list[str]]:
                assert value_render_option == "FORMULA"
                if cell_range == "B1:O":
                    max_r = max(self.grid)
                    return [self.grid.get(r, [""] * 14) for r in range(1, max_r + 1)]
                row_num = int(cell_range.split(":")[0][1:])
                row = self.grid.get(row_num)
                return [row] if row else []

            def batch_update(self, data: list[dict[str, object]], value_input_option: str = "RAW") -> None:
                self.batch_update_calls.append((data, value_input_option))
                col_idx_map = {"B": 0, "C": 1, "D": 2, "E": 3, "F": 4, "H": 6, "O": 13}
                for entry in data:
                    rng = str(entry["range"])
                    col_letter = rng[0]
                    row_num = int(rng[1:])
                    val = str(entry["values"][0][0])  # type: ignore[index]
                    row_cells = self.grid.setdefault(row_num, [""] * 14)
                    if col_letter == "H" and self.corrupt_first_write:
                        self.corrupt_first_write = False
                        row_cells[col_idx_map[col_letter]] = val.replace("x180", "x1800")
                    else:
                        row_cells[col_idx_map[col_letter]] = val

            def batch_clear(self, ranges: list[str]) -> None:
                self.batch_clear_calls.append(ranges)
                for rng in ranges:
                    if ":" in rng:
                        start_col, rest = rng.split(":")
                        row_num = int(start_col[1:])
                        row_cells = self.grid.get(row_num, [""] * 14)
                        for idx in range(5):  # B..F
                            row_cells[idx] = ""
                    else:
                        col_letter = rng[0]
                        row_num = int(rng[1:])
                        row_cells = self.grid.get(row_num, [""] * 14)
                        idx = 6 if col_letter == "H" else 13
                        row_cells[idx] = ""

        ws = _MockWorksheet()
        client = GoogleSheetsApiClient(worksheet=ws)
        self.assertEqual(client.find_next_blank_row(), 252)

        row = SheetRowRecord(
            row_number=252,
            date_str="12/1/26",
            age_formula="=today()-B252",
            last_name="Ellis",
            first_name="Jordan",
            patient_number="111222333",
            lenses="Biofinity Toric\nOD -4.00-1.25x180",
            instructions="MNCL dispense",
        )
        verified = write_and_verify_sheet_row(client, row)
        self.assertEqual(verified.lenses, "Biofinity Toric\nOD -4.00-1.25x180")
        self.assertEqual(len(ws.batch_update_calls), 2)
        self.assertEqual(len(ws.batch_clear_calls), 1)
        written_ranges = [d["range"] for d in ws.batch_update_calls[0][0]]
        self.assertEqual(written_ranges, ["B252", "C252", "D252", "E252", "F252", "H252", "O252"])
        self.assertEqual(ws.batch_update_calls[0][1], "USER_ENTERED")
        self.assertEqual(ws.batch_clear_calls[0], ["B252:F252", "H252", "O252"])

    def test_sheets_serial_date_and_cell_decoding(self) -> None:
        self.assertEqual(_decode_sheets_date(46343), "11/17/26")
        self.assertEqual(_decode_sheets_date(46357), "12/1/26")
        self.assertEqual(_decode_sheets_date("12/1/26"), "12/1/26")
        self.assertEqual(_decode_cell_str(111222333.0), "111222333")
        self.assertEqual(_decode_cell_str(None), "")

    def test_gsheets_cli_client_batch_writes_serial_readback_and_typo_retry(self) -> None:
        grid: dict[int, list[object]] = {
            1: ["Date", "Age", "Last", "First", "Number", "", "Lenses", "Rec", "InOpt", "Ship", "Comp", "", "", "Inst"],
            251: [46356, "=today()-B251", "Doe", "Pat", 999888777, "", "Biofinity Toric\nOD -2.00-0.75x180", "12/01", "", "", "yes", "", "", ""],
            # Row 252 has pre-filled Age formula only — must still be treated as blank!
            252: ["", "=today()-B252"],
        }
        batch_history: list[list[dict[str, object]]] = []
        corrupt_first = True

        def fake_runner(args: list[str]) -> str:
            nonlocal corrupt_first
            if args[:2] == ["readonly", "read"]:
                rng = args[3].split("!")[1]
                if rng == "B1:O":
                    max_r = max(grid)
                    return json.dumps([grid.get(r, []) for r in range(1, max_r + 1)])
                row_num = int(rng.split(":")[0][1:])
                return json.dumps([grid.get(row_num, [])]) if row_num in grid else json.dumps([])
            if args[:2] == ["mutate", "batch"]:
                ops = json.loads(Path(args[4]).read_text(encoding="utf-8"))
                batch_history.append(ops)
                col_idx_map = {"B": 0, "C": 1, "D": 2, "E": 3, "F": 4, "H": 6, "O": 13}
                for op in ops:
                    a1 = str(op["range"]).split("!")[1]
                    if op["op"] == "write":
                        col_letter = a1[0]
                        row_num = int(a1[1:])
                        val = op["data"][0][0]
                        row_cells = grid.setdefault(row_num, [""] * 14)
                        if len(row_cells) < 14:
                            row_cells.extend([""] * (14 - len(row_cells)))
                        if col_letter == "B" and val == "12/1/26":
                            # Simulate Google Sheets storing date as numeric serial 46357
                            row_cells[0] = 46357
                        elif col_letter == "H" and corrupt_first:
                            corrupt_first = False
                            row_cells[6] = str(val).replace("x180", "x1800")
                        else:
                            row_cells[col_idx_map[col_letter]] = val
                    elif op["op"] == "clear":
                        if ":" in a1:
                            row_num = int(a1.split(":")[0][1:])
                            for idx in range(5):
                                grid[row_num][idx] = ""
                        else:
                            col_letter = a1[0]
                            row_num = int(a1[1:])
                            grid[row_num][col_idx_map[col_letter]] = ""
                return "ok"
            raise AssertionError(f"Unexpected gsheets args: {args}")

        client = GSheetsCliClient(command_runner=fake_runner)
        self.assertEqual(client.find_next_blank_row(), 252)

        row = SheetRowRecord(
            row_number=252,
            date_str="12/1/26",
            age_formula="=today()-B252",
            last_name="Ellis",
            first_name="Jordan",
            patient_number="111222333",
            lenses="Biofinity Toric\nOD -4.00-1.25x180",
            instructions="MNCL dispense",
        )
        verified = write_and_verify_sheet_row(client, row)
        self.assertEqual(verified.date_str, "12/1/26")
        self.assertEqual(verified.lenses, "Biofinity Toric\nOD -4.00-1.25x180")
        # 3 batch calls: write (corrupt H), clear, re-write
        self.assertEqual(len(batch_history), 3)
        self.assertEqual(
            [op["range"] for op in batch_history[0]],
            ["Sheet1!B252", "Sheet1!C252", "Sheet1!D252", "Sheet1!E252", "Sheet1!F252", "Sheet1!H252", "Sheet1!O252"],
        )
        self.assertTrue(all("data" in op and "values" not in op for op in batch_history[0]))
        self.assertEqual(
            [op["range"] for op in batch_history[1]],
            ["Sheet1!B252:F252", "Sheet1!H252", "Sheet1!O252"],
        )


if __name__ == "__main__":
    unittest.main()
