import unittest
from datetime import datetime, timezone

from crmsync.fake_pipedrive import load
from crmsync.sheet_plan import apply_plan, col_letter, plan_status, plan_upsert, safe_cell
from crmsync.transform import FieldMap, columns_for, deal_to_row

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
FIELDS = FieldMap(load("deal_fields.json"))
STAGES = {s["id"]: s["name"] for s in load("stages.json")}
DEALS = {d["id"]: d for d in load("deals.json")}
COLUMNS = columns_for(FIELDS)


def row(deal_id, **changes):
    d = dict(DEALS[deal_id], **changes)
    return deal_to_row(d, FIELDS, STAGES, COLUMNS, NOW)


class TransformTest(unittest.TestCase):
    def test_custom_fields_get_their_names_and_labels(self):
        r = row(105)
        self.assertEqual(r["Lead source"], "Trade show")             # single option id -> label
        self.assertEqual(r["Services"], "Website, Automation, Hosting")  # multiple options
        self.assertEqual(r["Contract value"], "6900 EUR")           # monetary object
        self.assertEqual(r["Next step"], "Wait for owner feedback")
        self.assertEqual(r["Stage"], "Proposal sent")
        self.assertEqual(r["Synced at"], "2026-12-08 12:00:00 UTC")

    def test_columns(self):
        self.assertEqual(COLUMNS[:4], ["Deal ID", "Title", "Status", "Stage"])
        self.assertEqual(COLUMNS[-1], "Synced at")
        self.assertEqual(columns_for(FIELDS, ["Next step"])[-2:], ["Next step", "Synced at"])

    def test_v1_field_metadata_names_also_work(self):
        fm = FieldMap([{"key": "a" * 40, "name": "Region", "field_type": "enum", "options": [{"id": 5, "label": "DACH"}]}])
        self.assertEqual(fm.decode("a" * 40, 5), "DACH")
        self.assertEqual(fm.decode("unknown", 3.0), 3)

    def test_deleted_and_unknown_stage(self):
        self.assertEqual(row(101, is_deleted=True)["Status"], "deleted")
        self.assertEqual(row(101, stage_id=99)["Stage"], "stage 99")


class PlanTest(unittest.TestCase):
    def test_first_write_creates_header_and_rows(self):
        plan = plan_upsert([], COLUMNS, [row(101), row(102)])
        grid = apply_plan([], plan)
        self.assertEqual(grid[0], COLUMNS)
        self.assertEqual([g[0] for g in grid[1:]], [101, 102])
        self.assertEqual((plan.inserted, plan.updated), (2, 0))

    def test_upsert_updates_in_place_and_never_duplicates(self):
        grid = apply_plan([], plan_upsert([], COLUMNS, [row(101), row(102)]))
        plan = plan_upsert(grid, COLUMNS, [row(102, value=9999), row(101), row(103)])
        grid = apply_plan(grid, plan)
        self.assertEqual((plan.inserted, plan.updated, plan.unchanged), (1, 1, 1))
        ids = [str(g[0]) for g in grid[1:]]
        self.assertEqual(ids, ["101", "102", "103"])
        self.assertEqual(grid[2][COLUMNS.index("Value")], 9999)

    def test_same_deal_twice_in_one_batch_keeps_the_last(self):
        plan = plan_upsert([], COLUMNS, [row(101, value=1), row(101, value=2)])
        grid = apply_plan([], plan)
        self.assertEqual(len(grid), 2)
        self.assertEqual(grid[1][COLUMNS.index("Value")], 2)

    def test_manual_columns_are_never_touched(self):
        grid = apply_plan([], plan_upsert([], COLUMNS, [row(101)]))
        grid[0].append("Notes")
        grid[1].append("=TODAY()-30")
        plan = plan_upsert(grid, COLUMNS, [row(101, title="Harbor Dental - website + SEO")])
        notes_col = len(COLUMNS)
        self.assertTrue(all(c + len(v) <= notes_col for _, c, v in plan.writes))
        grid = apply_plan(grid, plan)
        self.assertEqual(grid[1][notes_col], "=TODAY()-30")
        self.assertEqual(grid[1][1], "Harbor Dental - website + SEO")

    def test_new_managed_column_goes_after_manual_ones(self):
        grid = [["Deal ID", "Title", "Notes"], ["101", "old", "keep me"]]
        plan = plan_upsert(grid, ["Deal ID", "Title", "Status"], [{"Deal ID": 101, "Title": "new", "Status": "open"}])
        grid = apply_plan(grid, plan)
        self.assertEqual(grid[0], ["Deal ID", "Title", "Notes", "Status"])
        self.assertEqual(grid[1], [101, "new", "keep me", "open"])
        self.assertIn((1, 0, [101, "new"]), plan.writes)  # two runs around the manual column
        self.assertIn((1, 3, ["open"]), plan.writes)

    def test_formula_injection_is_neutralised(self):
        self.assertEqual(safe_cell('=HYPERLINK("http://x")'), '\'=HYPERLINK("http://x")')
        self.assertEqual(safe_cell("-15% promo"), "'-15% promo")
        self.assertEqual(safe_cell(-15), -15)
        self.assertEqual(safe_cell("Harbor"), "Harbor")
        grid = apply_plan([], plan_upsert([], COLUMNS, [row(101, title="=1+1")]))
        again = plan_upsert(grid, COLUMNS, [row(101, title="=1+1")])
        self.assertEqual(again.unchanged, 1)

    def test_status_plan_and_letters(self):
        grid = apply_plan([], plan_upsert([], COLUMNS, [row(101), row(104)]))
        plan = plan_status(grid, "104", "Status", "deleted")
        self.assertEqual(plan.writes, [(2, COLUMNS.index("Status"), ["deleted"])])
        self.assertEqual(plan_status(grid, "999", "Status", "deleted").writes, [])
        self.assertEqual([col_letter(i) for i in (0, 25, 26, 701, 702)], ["A", "Z", "AA", "ZZ", "AAA"])


if __name__ == "__main__":
    unittest.main()
