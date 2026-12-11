import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

from app.errors import BusinessError, Conflict
from tests.support import CatalogCase, EDITOR, PUBLISHER, VIEWER, nonempty_example

QUERY = {"text": "local", "panel": "PANEL-Q", "start": 790, "end": 840,
         "seats": 2, "budget_cents": 3000}
BLANK = {"text": "rural", "panel": "PANEL-Q", "start": 790, "end": 840,
         "seats": 2, "budget_cents": 3000}


class ReceptionShiftTests(CatalogCase):
    def shift(self, **extra):
        self.seed()
        return self.catalog.open_shift(PUBLISHER, {"shift": "noon", "threshold_bp": 4500,
                                                   "preference": "inquiry", **extra})

    def visit(self, desk, ticket, query=QUERY):
        return self.catalog.reception_lookup(
            VIEWER, {"shift": "noon", "desk": desk, "ticket": ticket, "query": query})

    def old_receipts(self):
        for number, receipt in enumerate(("OLD-A", "OLD-B")):
            self.catalog.reception_receipt(VIEWER, {
                "shift": "noon", "desk": "old", "receipt": receipt,
                "found": False, "items": [], "query": BLANK})

    def four_guests(self):
        """Three guests find someone, one does not, and the blank is retried twice."""
        self.shift()
        receipts = [self.visit("new-1", f"T{number:02d}") for number in range(3)]
        blank = self.visit("new-1", "T04", BLANK)
        retried = self.visit("new-1", "T04", BLANK)
        retried_again = self.visit("new-1", "T04", BLANK)
        return receipts, blank, retried, retried_again

    def test_retry_returns_the_first_receipt_and_does_not_add_a_guest(self):
        _, blank, retried, again = self.four_guests()
        self.assertTrue(blank["found"] is False)
        self.assertEqual(blank["receipt"], retried["receipt"])
        self.assertEqual(blank["receipt"], again["receipt"])
        self.assertTrue(retried["retried"])
        card = self.catalog.shift_card(VIEWER, {"shift": "noon"})
        self.assertEqual(card["new_desk"]["guests"], 4)
        self.assertEqual(card["guests"]["min"], 4)
        self.assertEqual(card["guests"]["max"], 4)

    def test_empty_result_rate_is_not_inflated_by_retries(self):
        self.four_guests()
        card = self.catalog.shift_card(VIEWER, {"shift": "noon"})
        self.assertEqual(card["blank_ratio"]["min_percent"], 25.0)
        self.assertEqual(card["blank_ratio"]["max_percent"], 25.0)
        self.assertTrue(card["blank_ratio"]["exact"])
        # 25% is below the 45% line, so the floater stays at the entrance.
        self.assertEqual(card["post"], "entrance")

    def test_same_ticket_at_two_desks_is_two_guests(self):
        self.shift()
        self.visit("new-1", "T01")
        self.visit("new-2", "T01")
        card = self.catalog.shift_card(VIEWER, {"shift": "noon"})
        self.assertEqual(card["new_desk"]["guests"], 2)
        self.assertTrue(card["new_desk"]["exact"])

    def test_identical_questions_are_still_two_guests(self):
        self.shift()
        self.visit("new-1", "T01", QUERY)
        self.visit("new-1", "T02", QUERY)
        card = self.catalog.shift_card(VIEWER, {"shift": "noon"})
        self.assertEqual(card["new_desk"]["guests"], 2)

    def test_shift_pins_one_roster_release(self):
        self.shift()
        for number in range(2):
            self.visit("new-1", f"T0{number}", QUERY)
        staged = self.edit("stage", {"policy": {"minimum_votes": 20, "max_candidates": 18,
                                                "organization_limit": 1, "max_minutes": 180,
                                                "test_reception": True}}, "stage")
        self.edit("publish", {"revision": staged["revision"], "expected_generation": 1}, "publish")
        card = self.catalog.shift_card(VIEWER, {"shift": "noon"})
        self.assertEqual(card["roster"]["generation"], 1)

    def test_ambiguous_shift_reports_bounds_and_a_reasoned_post(self):
        self.four_guests()
        self.old_receipts()
        card = self.catalog.shift_card(VIEWER, {"shift": "noon"})
        # Four new guests, one blank; two old blank receipts may be one guest
        # or two, so only the endpoints are supported.
        self.assertEqual(card["guests"]["min"], 5)
        self.assertEqual(card["guests"]["max"], 6)
        self.assertEqual(card["blank_ratio"]["min_percent"], 40.0)
        self.assertEqual(card["blank_ratio"]["max_percent"], 50.0)
        self.assertFalse(card["blank_ratio"]["exact"])
        self.assertEqual(card["assignment"]["rule"], "interval_straddles_threshold")
        self.assertEqual(card["post"], "inquiry")
        self.assertEqual(card["assignment"]["deferred"], "entrance")
        self.assertEqual(card["assignment"]["deferral_minutes"], 30)
        self.assertIn("40.0", card["assignment"]["basis"])
        self.assertIn("50.0", card["assignment"]["basis"])

    def test_preference_decides_the_ambiguous_shift(self):
        self.seed()
        self.catalog.open_shift(PUBLISHER, {"shift": "noon", "threshold_bp": 4500,
                                            "preference": "entrance"})
        self.four_guests()
        self.old_receipts()
        card = self.catalog.shift_card(VIEWER, {"shift": "noon"})
        self.assertEqual(card["post"], "entrance")
        self.assertEqual(card["assignment"]["deferred"], "inquiry")
        self.assertEqual(card["assignment"]["deferral_minutes"], 30)

    def test_exact_count_uses_the_real_ratio(self):
        self.shift()
        self.visit("new-1", "T01")
        self.visit("new-1", "T02", BLANK)
        self.visit("new-1", "T03", BLANK)
        card = self.catalog.shift_card(VIEWER, {"shift": "noon"})
        self.assertEqual(card["blank_ratio"]["min_percent"], 66.67)
        self.assertEqual(card["post"], "inquiry")

    def test_reprints_never_change_the_readings(self):
        _, blank, _, _ = self.four_guests()
        self.old_receipts()
        before = self.catalog.shift_card(VIEWER, {"shift": "noon"})
        for _ in range(7):
            self.catalog.reception_reprint(VIEWER, {"shift": "noon", "receipt": blank["receipt"]})
        after = self.catalog.shift_card(VIEWER, {"shift": "noon"})
        for field in ("guests", "blank", "blank_ratio", "post", "assignment", "新台来客",
                      "全班扑空比例", "机动岗位"):
            self.assertEqual(before[field], after[field], field)

    def test_card_reads_the_documented_labels(self):
        self.four_guests()
        self.old_receipts()
        card = self.catalog.shift_card(VIEWER, {"shift": "noon"})
        self.assertEqual(card["新台来客"], 4)
        self.assertEqual(card["全班扑空比例"]["最低"], 40.0)
        self.assertEqual(card["全班扑空比例"]["最高"], 50.0)
        self.assertFalse(card["全班扑空比例"]["确切"])
        self.assertEqual(card["机动岗位"], "问询处")

    def test_receipts_survive_a_restarted_process(self):
        self.four_guests()
        first = self.visit("new-1", "T04", BLANK)
        reopened = self.catalog.shift_card(VIEWER, {"shift": "noon"})
        self.assertEqual(reopened["guests"]["min"], 4)
        # A new service object on the same file is the "process restart".
        from app.service import CatalogService
        restarted = CatalogService(self.database)
        again = restarted.reception_lookup(
            VIEWER, {"shift": "noon", "desk": "new-1", "ticket": "T04", "query": BLANK})
        self.assertEqual(again["receipt"], first["receipt"])
        self.assertTrue(again["retried"])
        self.assertEqual(restarted.shift_card(VIEWER, {"shift": "noon"})["new_desk"]["guests"], 4)

    def test_new_desk_lookup_requires_its_ticket(self):
        self.shift()
        with self.assertRaises(BusinessError):
            self.catalog.reception_lookup(VIEWER, {"shift": "noon", "desk": "new-1", "query": QUERY})
        # Old desks may keep issuing ticketless receipts.
        legacy = self.catalog.reception_receipt(VIEWER, {
            "shift": "noon", "desk": "old", "receipt": "OLD-C", "found": False,
            "items": [], "query": BLANK})
        self.assertIsNone(legacy["ticket"])

    def test_receipt_cannot_be_reused_for_another_guest(self):
        self.shift()
        first = self.visit("new-1", "T01", QUERY)
        with self.assertRaises(Conflict):
            self.visit("new-1", "T01", BLANK)
        with self.assertRaises(BusinessError):
            self.catalog.reception_reprint(VIEWER, {"shift": "other", "receipt": first["receipt"]})

    def test_card_is_consistent_under_concurrent_reads_and_reprints(self):
        _, blank, _, _ = self.four_guests()
        self.old_receipts()
        readers, reads = 4, 20
        gate = Barrier(readers + 1)
        stop = Event()
        readings, latencies = [], []

        def read(_):
            gate.wait(timeout=5)
            seen = []
            for _ in range(reads):
                started = time.perf_counter()
                card = self.catalog.shift_card(VIEWER, {"shift": "noon"})
                seen.append((card["新台来客"], card["全班扑空比例"]["最低"],
                             card["全班扑空比例"]["最高"], card["机动岗位"]))
                latencies.append(time.perf_counter() - started)
                self.assertEqual(card["新台来客"], 4)
                self.assertEqual(card["全班扑空比例"]["最低"], 40.0)
            stop.wait(0.2)
            return seen

        def reprint():
            gate.wait(timeout=5)
            while not stop.is_set():
                self.catalog.reception_reprint(VIEWER, {"shift": "noon", "receipt": blank["receipt"]})
        with ThreadPoolExecutor(max_workers=readers + 1) as pool:
            workers = [pool.submit(read, number) for number in range(readers)]
            printer = pool.submit(reprint)
            results = [future.result() for future in workers]
            stop.set()
            printer.result()

        self.assertEqual(len({tuple(row) for group in results for row in group}), 1)
        latencies.sort()
        p95 = latencies[max(0, int(len(latencies) * 0.95) - 1)]
        self.assertLess(p95, 0.040, f"p95 read {p95 * 1000:.1f} ms")


class ReceptionEntryTests(CatalogCase):
    def test_open_shift_is_idempotent_and_pins_its_roster(self):
        self.seed()
        first = self.catalog.open_shift(PUBLISHER, {"shift": "noon"})
        self.assertTrue(first["created"])
        again = self.catalog.open_shift(PUBLISHER, {"shift": "noon"})
        self.assertFalse(again["created"])
        with self.assertRaises(Conflict):
            self.catalog.open_shift(PUBLISHER, {"shift": "noon", "threshold_bp": 3000})

    def test_editor_may_open_a_shift_but_not_a_viewer(self):
        self.seed()
        self.catalog.open_shift(EDITOR, {"shift": "noon"})
        with self.assertRaises(BusinessError):
            self.catalog.open_shift(VIEWER, {"shift": "night"})

    def test_unknown_shift_is_missing(self):
        self.seed()
        with self.assertRaises(BusinessError):
            self.catalog.shift_card(VIEWER, {"shift": "nothing"})

    def test_empty_shift_card_has_no_ratio(self):
        self.seed()
        self.catalog.open_shift(PUBLISHER, {"shift": "noon"})
        card = self.catalog.shift_card(VIEWER, {"shift": "noon"})
        self.assertIsNone(card["全班扑空比例"]["最低"])
        self.assertIsNone(card["全班扑空比例"]["最高"])
        self.assertEqual(card["全班扑空比例"]["显示"], "—")
        self.assertEqual(card["新台来客"], 0)
