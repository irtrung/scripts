"""Tests for TrialOrderBatchRunner edge cases (§1–§3) and PlaywrightLunaBackend DOM integration."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path
from typing import Any

from cl_trials_orderer.io_loader import load_orders_json
from cl_trials_orderer.models import (
    ExpandedOrderLine,
    LunaOrderLineResult,
    OrderHistoryRecord,
    SheetRowRecord,
    TrialOrderLineInput,
    TrialOrderRequest,
)
from cl_trials_orderer.run_logger import RunLogger
from cl_trials_orderer.runner import (
    DoctorOverrideRequiredError,
    LunaTimeoutError,
    NonSinglePackSizeError,
    PaymentApprovalRequiredError,
    PlaywrightLunaBackend,
    SignInFailedError,
    TrialOrderBatchRunner,
    UnconfirmedSelectorsError,
    WrongPortalError,
)
from cl_trials_orderer.selectors import LunaPortalSelectors
from cl_trials_orderer.sheet_client import InMemorySheetClient

ORDER_DATE = date(2026, 12, 1)
FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fixtures"


class FakeLunaBackend:
    """Programmable in-memory Luna backend for testing every §1–§3 edge case."""

    def __init__(self) -> None:
        self.sign_in_calls = 0
        self.restart_calls = 0
        self.fail_sign_in_times = 0
        self.timeout_on_line_call: int | None = None
        self.doctor_override_on_line_call: int | None = None
        self.payment_approval_on_submit = False
        self.history_records: list[OrderHistoryRecord] = []
        self.entered_lines: list[ExpandedOrderLine] = []
        self.low_stock_eyes: set[str] = set()
        self.backorder_by_eye: dict[str, str] = {}
        self._seq = 0

    def ensure_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]:
        self.sign_in_calls += 1
        if self.fail_sign_in_times > 0:
            self.fail_sign_in_times -= 1
            raise LunaTimeoutError("Luna login timed out")
        return {"is_retry": is_retry}

    def restart_from_internal_site(self) -> dict[str, Any]:
        self.restart_calls += 1
        return {"is_retry": True}

    def check_order_history(
        self, request: TrialOrderRequest, lines: list[ExpandedOrderLine]
    ) -> list[OrderHistoryRecord]:
        return list(self.history_records)

    def enter_order_line(self, line: ExpandedOrderLine) -> LunaOrderLineResult:
        call_num = len(self.entered_lines) + 1
        if self.timeout_on_line_call == call_num:
            self.timeout_on_line_call = None
            raise LunaTimeoutError("Session expired mid-order")
        if self.doctor_override_on_line_call == call_num:
            self.doctor_override_on_line_call = None
            raise DoctorOverrideRequiredError("Doctor override required for high power")

        self.entered_lines.append(line)
        is_low = line.eye in self.low_stock_eyes
        bo_date = self.backorder_by_eye.get(line.eye)
        note = None
        if is_low:
            note = "flagged Low Stock at ordering, ships when available, does not delay the rest"
        elif bo_date:
            note = f"backordered, expected on {bo_date}"

        return LunaOrderLineResult(
            product_luna=line.product_luna,
            product_rx=line.product_rx,
            eye=line.eye,
            sph=line.sph,
            cyl=line.cyl,
            axis=line.axis,
            add=line.add,
            bc=line.bc,
            dia=line.dia,
            quantity_lenses=line.quantity_lenses,
            comments=line.comments,
            status="low_stock" if is_low else "ordered",
            note=note,
            backorder_expected_date=bo_date,
        )

    def submit_order(
        self,
        request: TrialOrderRequest,
        *,
        confirmation_pdf_path: Path | None = None,
    ) -> tuple[str, str | None]:
        if self.payment_approval_on_submit:
            raise PaymentApprovalRequiredError("Payment approval required: $12.00")
        self._seq += 1
        return f"PV{self._seq:08d}", None

    def capture_raw_page_text(self) -> str:
        return "MOCK LUNA PORTAL"


class TestTrialOrderBatchRunner(unittest.TestCase):
    def _sample_patient_order(self) -> TrialOrderRequest:
        return load_orders_json(FIXTURES_DIR / "dummy_orders.json")[0]

    def _sample_stock_order(self) -> TrialOrderRequest:
        return load_orders_json(FIXTURES_DIR / "dummy_orders.json")[1]

    def test_sign_in_retries_once_and_stops_on_second_failure(self) -> None:
        backend = FakeLunaBackend()
        backend.fail_sign_in_times = 1
        runner = TrialOrderBatchRunner(
            backend,
            sheet_client=InMemorySheetClient(),
            human_delay_sec=0.0,
            default_order_date=ORDER_DATE,
        )
        results = runner.run_batch([self._sample_patient_order()])
        self.assertEqual(backend.sign_in_calls, 2)
        self.assertEqual(results[0].status, "completed")

        backend_fail = FakeLunaBackend()
        backend_fail.fail_sign_in_times = 2
        runner_fail = TrialOrderBatchRunner(backend_fail, human_delay_sec=0.0)
        with self.assertRaises(SignInFailedError):
            runner_fail.run_batch([self._sample_patient_order()])
        self.assertEqual(backend_fail.sign_in_calls, 2)

    def test_mid_order_timeout_restarts_from_internal_and_resumes_without_duplicate_line(self) -> None:
        backend = FakeLunaBackend()
        backend.timeout_on_line_call = 2  # Expire before OS line (2nd line)
        runner = TrialOrderBatchRunner(
            backend,
            sheet_client=InMemorySheetClient(),
            human_delay_sec=0.0,
            default_order_date=ORDER_DATE,
        )
        res = runner.run_batch([self._sample_patient_order()])[0]
        self.assertEqual(backend.restart_calls, 1)
        self.assertEqual(res.status, "completed")
        self.assertEqual([ln.eye for ln in backend.entered_lines], ["OD", "OS"])

    def test_duplicate_check_luna_history_open_pauses_but_cancelled_proceeds(self) -> None:
        backend = FakeLunaBackend()
        backend.history_records = [
            OrderHistoryRecord(confirmation="PV99999999", status="open", comments="el,jo")
        ]
        pauses: list[str] = []
        runner = TrialOrderBatchRunner(
            backend,
            sheet_client=InMemorySheetClient(),
            pause_callback=lambda m: (pauses.append(m), "")[1],
            human_delay_sec=0.0,
            default_order_date=ORDER_DATE,
        )
        res = runner.run_batch([self._sample_patient_order()])[0]
        self.assertEqual(res.status, "needs_review")
        self.assertIn("duplicate_check_paused", res.flags)
        self.assertEqual(len(backend.entered_lines), 0)
        self.assertEqual(len(pauses), 1)

        # Cancelled order does NOT block when David explicitly instructs reorder (§2.5)
        backend2 = FakeLunaBackend()
        backend2.history_records = [
            OrderHistoryRecord(confirmation="PV88888888", status="cancelled", comments="el,jo")
        ]
        runner2 = TrialOrderBatchRunner(
            backend2,
            sheet_client=InMemorySheetClient(),
            human_delay_sec=0.0,
            default_order_date=ORDER_DATE,
        )
        res2 = runner2.run_batch([self._sample_patient_order()])[0]
        self.assertEqual(res2.status, "completed")
        self.assertEqual(len(backend2.entered_lines), 2)

    def test_duplicate_check_sheet_active_pauses_but_received_adds_new_row(self) -> None:
        lenses = "Biofinity Toric\nOD -4.00-1.25x180\nOS -3.50-1.25x170"
        active_sheet = InMemorySheetClient(
            initial_rows=[
                SheetRowRecord(
                    row_number=251, last_name="Ellis", first_name="Jordan", lenses=lenses
                )
            ]
        )
        backend = FakeLunaBackend()
        runner = TrialOrderBatchRunner(
            backend, sheet_client=active_sheet, human_delay_sec=0.0, default_order_date=ORDER_DATE
        )
        res = runner.run_batch([self._sample_patient_order()])[0]
        self.assertEqual(res.status, "needs_review")
        self.assertIn("duplicate_active_sheet_row", res.flags)

        received_sheet = InMemorySheetClient(
            initial_rows=[
                SheetRowRecord(
                    row_number=239,
                    last_name="Ellis",
                    first_name="Jordan",
                    lenses=lenses,
                    received="11/02",
                )
            ]
        )
        backend2 = FakeLunaBackend()
        runner2 = TrialOrderBatchRunner(
            backend2,
            sheet_client=received_sheet,
            human_delay_sec=0.0,
            default_order_date=ORDER_DATE,
        )
        res2 = runner2.run_batch([self._sample_patient_order()])[0]
        self.assertEqual(res2.status, "completed")
        self.assertTrue(res2.sheet_row_added)
        self.assertEqual(res2.sheet_row, 240)

    def test_partial_stock_order_completes_and_skips_sheet(self) -> None:
        backend = FakeLunaBackend()
        sheet = InMemorySheetClient(start_row_if_empty=252)
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "run.jsonl"
            logger = RunLogger(log_path)
            runner = TrialOrderBatchRunner(
                backend,
                sheet_client=sheet,
                logger=logger,
                human_delay_sec=0.0,
                default_order_date=ORDER_DATE,
            )
            res = runner.run_batch([self._sample_stock_order()])[0]
            self.assertEqual(res.status, "partial")
            self.assertEqual(res.lines_ordered, 3)
            self.assertEqual(res.lines_failed, 2)
            self.assertEqual(res.lenses_total, 3)
            self.assertFalse(res.sheet_row_added)
            self.assertIsNone(res.sheet_row)
            self.assertEqual(sheet.write_calls, 0)
            self.assertTrue(log_path.exists())
            self.assertIn("Did not go through (2 lines", res.confirmation_message or "")

    def test_low_stock_and_backorder_proceed_and_report(self) -> None:
        backend = FakeLunaBackend()
        backend.low_stock_eyes.add("OD")
        backend.backorder_by_eye["OS"] = "Dec 15, 2026"
        runner = TrialOrderBatchRunner(
            backend,
            sheet_client=InMemorySheetClient(),
            human_delay_sec=0.0,
            default_order_date=ORDER_DATE,
        )
        res = runner.run_batch([self._sample_patient_order()])[0]
        self.assertEqual(res.status, "completed")
        self.assertIn("low_stock", res.flags)
        self.assertIn("backordered", res.flags)
        self.assertIn("expected on Dec 15, 2026", res.confirmation_message or "")

    def test_doctor_override_payment_approval_and_ambiguous_qty_pause(self) -> None:
        # §3.7 Doctor override
        b_doc = FakeLunaBackend()
        b_doc.doctor_override_on_line_call = 1
        r_doc = TrialOrderBatchRunner(b_doc, human_delay_sec=0.0, default_order_date=ORDER_DATE)
        res_doc = r_doc.run_batch([self._sample_patient_order()])[0]
        self.assertEqual(res_doc.status, "needs_review")
        self.assertIn("doctor_override_paused", res_doc.flags)

        # §3.8 Payment approval
        b_pay = FakeLunaBackend()
        b_pay.payment_approval_on_submit = True
        r_pay = TrialOrderBatchRunner(b_pay, human_delay_sec=0.0, default_order_date=ORDER_DATE)
        res_pay = r_pay.run_batch([self._sample_patient_order()])[0]
        self.assertEqual(res_pay.status, "needs_review")
        self.assertIn("payment_approval_paused", res_pay.flags)

        # §3.15 Ambiguous quantity
        req_ambig = self._sample_patient_order()
        req_ambig.quantity_ambiguous = True
        b_amb = FakeLunaBackend()
        r_amb = TrialOrderBatchRunner(b_amb, human_delay_sec=0.0, default_order_date=ORDER_DATE)
        res_amb = r_amb.run_batch([req_ambig])[0]
        self.assertEqual(res_amb.status, "needs_review")
        self.assertIn("quantity_unclear", res_amb.flags)


MOCK_INTERNAL_HTML = """<!doctype html>
<html>
<body>
  <h1>Luxottica EyeCare Internal</h1>
  <div class="link-row">
    <span>28 April 2023</span>
    <a id="pearle-link" target="_blank" href="https://mock.local/api/ssojwt?url=https%3A%2F%2Fpearle.premiumvision.com%2FPartnerOrderPortal%2F1%2FSearch">Order Trial Contact Lenses</a>
  </div>
  <div class="link-row">
    <span>24 March 2023</span>
    <a id="target-link" target="_blank" href="https://mock.local/api/ssojwt?url=https%3A%2F%2Ftarget.premiumvision.com%2FPartnerOrderPortal%2F1%2FSearch">Order Trial Contact Lenses</a>
  </div>
</body>
</html>
"""

MOCK_LUNA_HISTORY_HTML = """<!doctype html>
<html>
<body>
  <header>
    <a href="/PartnerOrderPortal/1/History/Search">Order History</a>
    <a id="newOrderMenu" href="#" onclick="document.getElementById('PlaceStoreStockOrder').style.display='inline'">New Order</a>
    <a id="PlaceStoreStockOrder" href="https://mock.local/PartnerOrderPortal/1/StoreOrder/Create" style="display:none">Trials</a>
    <label for="locationSelect">Selected Location:</label>
    <select id="locationSelect"><option value="2135">Target - 9669</option></select>
  </header>
  <input id="OrderNumberOrPersonName" type="text" />
  <input id="orderType2" type="checkbox" />
  <button id="searchButton" type="button">Search</button>
  <table>
    <thead><tr><th>Order Date</th><th>Order #</th></tr></thead>
    <tbody>
      <tr data-comments="zz,yy" data-product="up&amp;up perf/MyDay 5pk (Dx) (Dx)" data-power="-1.00">
        <td>11/30/26</td><td>PV00009999</td><td>Shipped</td>
      </tr>
    </tbody>
  </table>
</body>
</html>
"""

MOCK_LUNA_CREATE_HTML = """<!doctype html>
<html>
<body>
  <header>
    Trials Lens - New Order
    <select id="locationSelect"><option value="2135">Target - 9669</option></select>
  </header>
  <table>
    <thead><tr><th>PRODUCT</th><th>QTY</th><th>SPH</th><th>BC</th><th>DIA</th><th>CYL</th><th>AXIS</th><th>Comments</th></tr></thead>
    <tbody>
      <tr>
        <td><input name="Products[0].ProductName" type="text" oninput="openAc(0)" /></td>
        <td><select name="Products[0].Quantity"><option value="0">0</option><option value="1">1</option><option value="12">12</option></select></td>
        <td><select name="Products[0].Power"><option value="0.00">Plano</option><option value="-3.50">-3.50</option><option value="-4.00">-4.00</option></select></td>
        <td><select name="Products[0].BaseCurve"><option value="8.7">8.7</option></select></td>
        <td><select name="Products[0].Diameter"><option value="14.5">14.5</option></select></td>
        <td><select name="Products[0].Cylinder"><option value="">-</option><option value="-1.25">-1.25</option></select></td>
        <td><select name="Products[0].Axis"><option value="10">10</option><option value="20">20</option><option value="170">170</option><option value="180">180</option><option value="">-</option></select></td>
        <td><input name="Products[0].PatientName" type="text" /></td>
      </tr>
      <tr>
        <td><input name="Products[1].ProductName" type="text" oninput="openAc(1)" /></td>
        <td><select name="Products[1].Quantity"><option value="0">0</option><option value="1">1</option><option value="12">12</option></select></td>
        <td><select name="Products[1].Power"><option value="0.00">Plano</option><option value="-3.50">-3.50</option><option value="-4.00">-4.00</option></select></td>
        <td><select name="Products[1].BaseCurve"><option value="8.7">8.7</option></select></td>
        <td><select name="Products[1].Diameter"><option value="14.5">14.5</option></select></td>
        <td><select name="Products[1].Cylinder"><option value="">-</option><option value="-1.25">-1.25</option></select></td>
        <td><select name="Products[1].Axis"><option value="10">10</option><option value="20">20</option><option value="170">170</option><option value="180">180</option><option value="">-</option></select></td>
        <td><input name="Products[1].PatientName" type="text" /></td>
      </tr>
    </tbody>
  </table>
  <ul class="ui-autocomplete" id="ac-list" style="display:none"></ul>
  <select id="shippingMethod">
    <option value="">Select a Shipping Method ...</option>
    <option value="25">Economy</option>
  </select>
  <textarea id="Note">should-be-cleared</textarea>
  <button id="reviewOrderBtn" type="button" onclick="goReview()">Review Order &gt;</button>
  <script>
    window.activeRow = 0;
    function openAc(idx) {
      window.activeRow = idx;
      const q = document.querySelector(`input[name='Products[${idx}].ProductName']`).value.trim();
      const ul = document.getElementById('ac-list');
      ul.innerHTML = '';
      if (!q) { ul.style.display = 'none'; return; }
      const catalog = [
        'up&up Mon Perf Ast/Biof Tor 1p (Dx)',
        'up&up perf/MyDay 5pk (Dx) (Dx)',
        'up&up perf astig/MyDay Trc 5pk (Dx)',
        'Acuvue Oasys 1-Day Astigmatism'
      ];
      let shown = 0;
      for (const item of catalog) {
        if (item.toLowerCase().includes(q.toLowerCase())) {
          const li = document.createElement('li');
          const a = document.createElement('a');
          a.href = '#';
          a.innerText = item;
          a.onclick = (e) => {
            e.preventDefault();
            document.querySelector(`input[name='Products[${window.activeRow}].ProductName']`).value = item;
            ul.style.display = 'none';
          };
          li.appendChild(a);
          ul.appendChild(li);
          shown++;
        }
      }
      ul.style.display = shown ? 'block' : 'none';
    }
    function goReview() {
      const payload = [0, 1].map(i => ({
        product: document.querySelector(`input[name='Products[${i}].ProductName']`).value,
        qty: document.querySelector(`select[name='Products[${i}].Quantity']`).value,
        sph: document.querySelector(`select[name='Products[${i}].Power']`).value,
        bc: document.querySelector(`select[name='Products[${i}].BaseCurve']`).value,
        dia: document.querySelector(`select[name='Products[${i}].Diameter']`).value,
        cyl: document.querySelector(`select[name='Products[${i}].Cylinder']`).value,
        axis: document.querySelector(`select[name='Products[${i}].Axis']`).value,
        comments: document.querySelector(`input[name='Products[${i}].PatientName']`).value,
      }));
      localStorage.setItem('mockOrderPayload', JSON.stringify({
        lines: payload,
        shipping: document.getElementById('shippingMethod').value,
        note: document.getElementById('Note').value
      }));
      window.location.href = 'https://mock.local/PartnerOrderPortal/1/StoreOrder/Review';
    }
  </script>
</body>
</html>
"""

MOCK_LUNA_REVIEW_HTML = """<!doctype html>
<html>
<body>
  <header>
    Trials Lens - Order Review
    <select id="locationSelect"><option value="2135">Target - 9669</option></select>
  </header>
  <div>Target Optical 9669 / 533 COLEMAN AVE / SAN JOSE, CA, 95110 / Direct (no merge)</div>
  <table>
    <thead><tr><th>Product</th><th>QTY</th><th>SPH</th><th>Comments</th><th>Stock</th></tr></thead>
    <tbody id="review-body"></tbody>
  </table>
  <button id="backBtn" type="button">&lt; Edit Order</button>
  <button id="saveOrderBtn" type="button" onclick="placeOrder()">Place Order</button>
  <div id="confirmation-box" style="display:none"></div>
  <script>
    const saved = JSON.parse(localStorage.getItem('mockOrderPayload') || '{"lines":[]}');
    const tbody = document.getElementById('review-body');
    for (const ln of saved.lines) {
      if (!ln.product) continue;
      const tr = document.createElement('tr');
      const commentsText = ln.comments || 'For Office Stock';
      const stockText = ln.sph === '-4.00' ? 'Low Stock' : 'In Stock';
      tr.innerHTML = `<td>${ln.product}</td><td>${ln.qty}</td><td>${ln.sph}</td><td>${commentsText}</td><td>${stockText}</td>`;
      tbody.appendChild(tr);
    }
    function placeOrder() {
      document.getElementById('confirmation-box').innerText = 'Order confirmed: PV00000001';
      document.getElementById('confirmation-box').style.display = 'block';
    }
  </script>
</body>
</html>
"""

MOCK_PEARLE_HTML = """<!doctype html>
<html><body><header>Luna Partner Order Portal — Pearle Vision</header></body></html>
"""


def _mock_selectors() -> LunaPortalSelectors:
    return LunaPortalSelectors(
        internal_start_url="https://mock.local/internal",
        internal_search_url="https://mock.local/internal",
        confirmed_on_live_run=True,
        confirmation_number_selector="#confirmation-box",
    )


class TestPlaywrightLunaDomIntegration(unittest.TestCase):
    def test_unconfirmed_selectors_rejected(self) -> None:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            try:
                backend = PlaywrightLunaBackend(
                    page, selectors=LunaPortalSelectors(confirmed_on_live_run=False)
                )
                with self.assertRaises(UnconfirmedSelectorsError):
                    backend.ensure_signed_in()
            finally:
                browser.close()

    def test_end_to_end_24_mar_2023_link_and_patient_order_dom(self) -> None:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            context = browser.new_context()
            page = context.new_page()

            def _route_handler(route: Any) -> None:
                url = route.request.url
                if url.endswith("/internal"):
                    route.fulfill(status=200, content_type="text/html", body=MOCK_INTERNAL_HTML)
                elif "target.premiumvision.com" in url or "/History/Search" in url:
                    route.fulfill(status=200, content_type="text/html", body=MOCK_LUNA_HISTORY_HTML)
                elif "/StoreOrder/Create" in url:
                    route.fulfill(status=200, content_type="text/html", body=MOCK_LUNA_CREATE_HTML)
                elif "/StoreOrder/Review" in url:
                    route.fulfill(status=200, content_type="text/html", body=MOCK_LUNA_REVIEW_HTML)
                elif "pearle" in url:
                    route.fulfill(status=200, content_type="text/html", body=MOCK_PEARLE_HTML)
                else:
                    route.abort()

            context.route("https://mock.local/**", _route_handler)
            try:
                backend = PlaywrightLunaBackend(page, selectors=_mock_selectors())
                sheet = InMemorySheetClient(start_row_if_empty=252)
                orders = load_orders_json(FIXTURES_DIR / "dummy_orders.json")

                with tempfile.TemporaryDirectory() as tmp:
                    runner = TrialOrderBatchRunner(
                        backend,
                        sheet_client=sheet,
                        human_delay_sec=0.0,
                        confirmations_dir=tmp,
                        default_order_date=ORDER_DATE,
                    )
                    res = runner.run_batch([orders[0]])[0]

                    self.assertEqual(res.status, "completed")
                    self.assertEqual(res.confirmation, "PV00000001")
                    self.assertEqual(res.lenses_total, 24)
                    self.assertIn("low_stock", res.flags)
                    self.assertEqual(res.lines[0].status, "low_stock")
                    self.assertEqual(res.lines[1].status, "ordered")
                    self.assertTrue(res.sheet_row_added)
                    self.assertEqual(res.sheet_row, 252)
                    self.assertIsNotNone(res.confirmation_pdf_path)

                    # Verify Order Note was forced blank (§2.4) & shipping set to Economy "25" (§2.1)
                    payload = backend.page.evaluate(
                        "() => JSON.parse(localStorage.getItem('mockOrderPayload'))"
                    )
                    self.assertEqual(payload["note"], "")
                    self.assertEqual(payload["shipping"], "25")
                    self.assertEqual(payload["lines"][0]["comments"], "el,jo")
                    self.assertEqual(payload["lines"][0]["qty"], "12")
                    self.assertEqual(payload["lines"][0]["axis"], "180")
            finally:
                browser.close()

    def test_missing_parameter_in_dropdown_returns_not_in_catalog_without_substitution(self) -> None:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()

            def _route_handler(route: Any) -> None:
                url = route.request.url
                if "/StoreOrder/Create" in url:
                    route.fulfill(status=200, content_type="text/html", body=MOCK_LUNA_CREATE_HTML)
                else:
                    route.abort()

            page.route("https://mock.local/**", _route_handler)
            try:
                page.goto("https://mock.local/PartnerOrderPortal/1/StoreOrder/Create")
                backend = PlaywrightLunaBackend(page, selectors=_mock_selectors())
                req = TrialOrderRequest(
                    order_type="patient",
                    instruction_source="Order CL trials chat 2026-12-01 09:00",
                    patient_first_name="Jordan",
                    patient_last_name="Ellis",
                    quantity_pairs=1,
                    lines=[
                        TrialOrderLineInput(
                            product_rx="Biofinity Toric",
                            eye="OD",
                            sph=-15.0,  # Not in Create dropdown options
                            cyl=-1.25,
                            axis=180,
                            bc=8.7,
                            dia=14.5,
                        )
                    ],
                )
                from cl_trials_orderer.catalog import expand_order_lines

                line = expand_order_lines(req)[0]
                res_line = backend.enter_order_line(line)
                self.assertEqual(res_line.status, "not_in_catalog")
                self.assertIn("SPH -15.00 not in catalog", res_line.note or "")
            finally:
                browser.close()

    def test_login_premiumvision_url_detected_as_timeout(self) -> None:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            page.route(
                "https://login.premiumvision.com/**",
                lambda r: r.fulfill(status=200, content_type="text/html", body="<html><body></body></html>"),
            )
            try:
                page.goto("https://login.premiumvision.com/")
                backend = PlaywrightLunaBackend(page, selectors=_mock_selectors())
                with self.assertRaises(LunaTimeoutError):
                    backend._check_portal_health_and_store()
            finally:
                browser.close()

    def test_pearle_portal_raises_wrong_portal_error(self) -> None:
        from playwright.sync_api import sync_playwright

        bad_internal = MOCK_INTERNAL_HTML.replace("target.premiumvision.com", "pearle.premiumvision.com")
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            context = browser.new_context()
            page = context.new_page()

            def _route_handler(route: Any) -> None:
                url = route.request.url
                if url.endswith("/internal"):
                    route.fulfill(status=200, content_type="text/html", body=bad_internal)
                else:
                    route.fulfill(status=200, content_type="text/html", body=MOCK_PEARLE_HTML)

            context.route("https://mock.local/**", _route_handler)
            try:
                backend = PlaywrightLunaBackend(page, selectors=_mock_selectors())
                with self.assertRaises(WrongPortalError):
                    backend.ensure_signed_in()
            finally:
                browser.close()

    def test_stop_at_review_stops_before_place_order_and_skips_sheet(self) -> None:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            context = browser.new_context()
            page = context.new_page()

            def _route_handler(route: Any) -> None:
                url = route.request.url
                if url.endswith("/internal"):
                    route.fulfill(status=200, content_type="text/html", body=MOCK_INTERNAL_HTML)
                elif "target.premiumvision.com" in url or "/History/Search" in url:
                    route.fulfill(status=200, content_type="text/html", body=MOCK_LUNA_HISTORY_HTML)
                elif "/StoreOrder/Create" in url:
                    route.fulfill(status=200, content_type="text/html", body=MOCK_LUNA_CREATE_HTML)
                elif "/StoreOrder/Review" in url:
                    route.fulfill(status=200, content_type="text/html", body=MOCK_LUNA_REVIEW_HTML)
                else:
                    route.abort()

            context.route("https://mock.local/**", _route_handler)
            try:
                pauses: list[str] = []
                backend = PlaywrightLunaBackend(
                    page,
                    selectors=_mock_selectors(),
                    stop_at_review=True,
                    pause_callback=lambda msg: (pauses.append(msg), "")[1],
                )
                sheet = InMemorySheetClient(start_row_if_empty=252)
                orders = load_orders_json(FIXTURES_DIR / "dummy_orders.json")

                with tempfile.TemporaryDirectory() as tmp:
                    runner = TrialOrderBatchRunner(
                        backend,
                        sheet_client=sheet,
                        human_delay_sec=0.0,
                        confirmations_dir=tmp,
                        default_order_date=ORDER_DATE,
                    )
                    res = runner.run_batch([orders[0]])[0]

                    self.assertEqual(res.status, "needs_review")
                    self.assertIsNone(res.confirmation)
                    self.assertFalse(res.sheet_row_added)
                    self.assertIsNone(res.sheet_row)
                    self.assertEqual(sheet.write_calls, 0)
                    self.assertIn("stopped_at_review", res.flags)
                    self.assertIn("low_stock", res.flags)
                    self.assertEqual(len(pauses), 1)
                    self.assertIsNotNone(res.confirmation_pdf_path)
                    # Confirm we stopped on Review (#saveOrderBtn visible, #confirmation-box still hidden)
                    self.assertTrue(backend.page.locator("#saveOrderBtn").is_visible())
                    self.assertFalse(backend.page.locator("#confirmation-box").is_visible())
            finally:
                browser.close()

    def test_myday_5pk_pack_size_guard_and_confirmations(self) -> None:
        from cl_trials_orderer.catalog import expand_order_lines
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            page.route(
                "https://mock.local/**",
                lambda r: r.fulfill(status=200, content_type="text/html", body=MOCK_LUNA_CREATE_HTML)
                if "/StoreOrder/Create" in r.request.url
                else r.abort(),
            )
            try:
                base_req = TrialOrderRequest(
                    order_type="stock",
                    instruction_source="WhatsApp stock table 2026-12-01 09:15",
                    lines=[
                        TrialOrderLineInput(
                            product_rx="MyDay daily disposable (sphere)",
                            eye="OD",
                            sph=-3.5,
                            bc=8.7,
                            dia=14.5,
                            quantity_lenses=1,
                        )
                    ],
                )
                line_default = expand_order_lines(base_req)[0]

                # 1) Blocked by default (§2.2)
                page.goto("https://mock.local/PartnerOrderPortal/1/StoreOrder/Create")
                backend_strict = PlaywrightLunaBackend(page, selectors=_mock_selectors())
                with self.assertRaises(NonSinglePackSizeError):
                    backend_strict.enter_order_line(line_default)

                # 2) Allowed via explicit per-line confirmed_pack_size=5
                page.goto("https://mock.local/PartnerOrderPortal/1/StoreOrder/Create")
                line_confirmed = expand_order_lines(
                    TrialOrderRequest(
                        order_type="stock",
                        instruction_source="WhatsApp stock table 2026-12-01 09:15",
                        lines=[
                            TrialOrderLineInput(
                                product_rx="MyDay daily disposable (sphere)",
                                eye="OD",
                                sph=-3.5,
                                bc=8.7,
                                dia=14.5,
                                quantity_lenses=1,
                                confirmed_pack_size=5,
                            )
                        ],
                    )
                )[0]
                res_line = PlaywrightLunaBackend(page, selectors=_mock_selectors()).enter_order_line(
                    line_confirmed
                )
                self.assertEqual(res_line.status, "ordered")
                self.assertIn("pack size 5p allowed", res_line.note or "")

                # 3) Allowed via allowed_pack_sizes={1, 5} (--allow-pack-sizes 1,5)
                page.goto("https://mock.local/PartnerOrderPortal/1/StoreOrder/Create")
                res_allowed = PlaywrightLunaBackend(
                    page, selectors=_mock_selectors(), allowed_pack_sizes={1, 5}
                ).enter_order_line(line_default)
                self.assertEqual(res_allowed.status, "ordered")

                # 4) Allowed via interactive operator confirmation ("ok")
                page.goto("https://mock.local/PartnerOrderPortal/1/StoreOrder/Create")
                prompts: list[str] = []
                res_interactive = PlaywrightLunaBackend(
                    page,
                    selectors=_mock_selectors(),
                    interactive_pack_confirm=True,
                    pause_callback=lambda m: (prompts.append(m), "ok")[1],
                ).enter_order_line(line_default)
                self.assertEqual(res_interactive.status, "ordered")
                self.assertEqual(len(prompts), 1)
                self.assertIn("5p confirmed by operator", res_interactive.note or "")
            finally:
                browser.close()

    def test_search_location_no_location_selected_auto_picks_9669(self) -> None:
        from playwright.sync_api import sync_playwright

        search_loc_html = """<!doctype html>
        <html><body>
          <h1>Search Location</h1>
          <div>Logged into: Luxottica No location selected</div>
          <label>Search By Location</label>
          <input id="loc-q" type="text" placeholder="Location Name/Store #" />
          <button id="loc-btn" type="button" onclick="showLoc()">Search</button>
          <div id="loc-results"></div>
          <script>
            function showLoc() {
              const q = document.getElementById('loc-q').value.trim();
              if (q === '9669') {
                document.getElementById('loc-results').innerHTML =
                  '<a href="https://mock.local/PartnerOrderPortal/1/History/Search">Target - 9669</a>';
              }
            }
          </script>
        </body></html>
        """

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            page.route(
                "https://mock.local/**",
                lambda r: r.fulfill(
                    status=200,
                    content_type="text/html",
                    body=MOCK_LUNA_HISTORY_HTML if "/History/Search" in r.request.url else search_loc_html,
                ),
            )
            try:
                page.goto("https://mock.local/PartnerOrderPortal/1/Search")
                backend = PlaywrightLunaBackend(page, selectors=_mock_selectors())
                backend._select_target_store_if_prompted()
                backend._check_portal_health_and_store()
                self.assertIn("/History/Search", backend.page.url)
            finally:
                browser.close()

    def test_product_blur_and_ajax_reset_before_review_preserves_qty_and_rx(self) -> None:
        from playwright.sync_api import sync_playwright

        from cl_trials_orderer.models import ExpandedOrderLine, TrialOrderLineInput, TrialOrderRequest
        from cl_trials_orderer.runner import StoppedAtReviewNotice

        create_html = """<!doctype html>
        <html>
        <body>
          <header>
            Trials Lens - New Order
            <select id="locationSelect"><option value="2135">Target - 9669</option></select>
          </header>
          <div id="validation-banner" style="display:none">Quantity: Please select a number between 1 and 99 for QTY.</div>
          <input name="Products[0].ProductName" type="text" oninput="showAc()" onblur="onProdBlur()" />
          <select name="Products[0].Quantity">
            <option value="0">0</option>
            <option value="1">1</option>
          </select>
          <select name="Products[0].Power" onchange="cascadeResetQty()">
            <option value="-0.50">-0.50</option>
            <option value="-4.00">-4.00</option>
          </select>
          <select name="Products[0].BaseCurve" onchange="cascadeResetQty()">
            <option value="">--</option>
            <option value="8.5">8.5</option>
          </select>
          <select name="Products[0].Diameter" onchange="cascadeResetQty()">
            <option value="14.3">14.3</option>
          </select>
          <input name="Products[0].PatientName" type="text" />
          <ul id="ac-list" class="ui-autocomplete" style="display:none">
            <li><a href="#" onclick="pickProd(event)">Acuvue Oasys 1-Day Trial 5pk (Dx)</a></li>
          </ul>
          <select id="shippingMethod"><option value="25" selected>Economy</option></select>
          <textarea id="Note"></textarea>
          <button id="reviewOrderBtn" type="button" onclick="goReview()">Review Order &gt;</button>
          <script>
            window.jQuery = { active: 0 };
            function showAc() {
              document.getElementById('ac-list').style.display = 'block';
            }
            function pickProd(e) {
              e.preventDefault();
              document.querySelector("input[name='Products[0].ProductName']").value = 'Acuvue Oasys 1-Day Trial 5pk (Dx)';
              document.getElementById('ac-list').style.display = 'none';
            }
            function onProdBlur() {
              // Simulate Luna jQuery UI autocomplete change/blur resetting row to defaults
              document.querySelector("select[name='Products[0].Quantity']").value = '0';
              document.querySelector("select[name='Products[0].Power']").value = '-0.50';
              document.querySelector("select[name='Products[0].BaseCurve']").value = '';
            }
            function cascadeResetQty() {
              window.jQuery.active = 1;
              setTimeout(() => {
                document.querySelector("select[name='Products[0].Quantity']").value = '0';
                window.jQuery.active = 0;
              }, 20);
            }
            function goReview() {
              const qty = document.querySelector("select[name='Products[0].Quantity']").value;
              const sph = document.querySelector("select[name='Products[0].Power']").value;
              const bc = document.querySelector("select[name='Products[0].BaseCurve']").value;
              const dia = document.querySelector("select[name='Products[0].Diameter']").value;
              if (qty !== '1' || sph !== '-4.00' || bc !== '8.5' || dia !== '14.3') {
                document.getElementById('validation-banner').style.display = 'block';
                return;
              }
              localStorage.setItem('mockOrderPayload', JSON.stringify({
                lines: [{
                  product: document.querySelector("input[name='Products[0].ProductName']").value,
                  qty, sph, bc, dia,
                  comments: document.querySelector("input[name='Products[0].PatientName']").value,
                }]
              }));
              window.location.href = 'https://mock.local/PartnerOrderPortal/1/StoreOrder/Review';
            }
          </script>
        </body>
        </html>
        """

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            page.route(
                "https://mock.local/**",
                lambda r: r.fulfill(
                    status=200,
                    content_type="text/html",
                    body=MOCK_LUNA_REVIEW_HTML if "/StoreOrder/Review" in r.request.url else create_html,
                ),
            )
            try:
                page.goto("https://mock.local/PartnerOrderPortal/1/StoreOrder/Create")
                backend = PlaywrightLunaBackend(
                    page,
                    selectors=_mock_selectors(),
                    pause_callback=lambda _: "",
                    stop_at_review=True,
                    allowed_pack_sizes={1, 5},
                )
                line = ExpandedOrderLine(
                    product_rx="Acuvue Oasys 1-Day",
                    product_luna="Acuvue Oasys 1-Day Trial 5pk (Dx)",
                    eye="OD",
                    sph=-4.0,
                    cyl=None,
                    axis=None,
                    add=None,
                    bc=8.5,
                    dia=14.3,
                    quantity_lenses=1,
                    comments="",
                )
                res = backend.enter_order_line(line)
                self.assertEqual(res.status, "ordered")
                req = TrialOrderRequest(
                    order_type="stock",
                    instruction_source="stock_test",
                    lines=[
                        TrialOrderLineInput(
                            product_rx="Acuvue Oasys 1-Day",
                            eye="OD",
                            sph=-4.0,
                            bc=8.5,
                            dia=14.3,
                            quantity_lenses=1,
                        )
                    ],
                )
                with self.assertRaises(StoppedAtReviewNotice):
                    backend.submit_order(req)
                self.assertIn("/StoreOrder/Review", page.url)
                self.assertTrue(page.locator("#saveOrderBtn").is_visible())
                review_text = page.locator("body").inner_text()
                self.assertIn("Acuvue Oasys 1-Day Trial 5pk (Dx)", review_text)
                self.assertIn("-4.00", review_text)
                self.assertIn("For Office Stock", review_text)
            finally:
                browser.close()


class TestClTrialsCliPersistence(unittest.TestCase):
    def test_cli_defaults_to_absolute_persistent_profile(self) -> None:
        import order_cl_trials

        args = order_cl_trials.build_arg_parser().parse_args([])
        prof = Path(args.profile_dir)
        self.assertTrue(prof.is_absolute())
        self.assertEqual(prof, order_cl_trials.DEFAULT_PROFILE_DIR)
        self.assertEqual(prof.parts[-3:], ("CL_Trials", "browser_state", "luna"))
        self.assertFalse(args.fresh_session)


if __name__ == "__main__":
    unittest.main()
