"""Plan output layout and reading aids: every output sits in its subfolder (html/, md/, office/,
data/), the CSV is a no-openpyxl fallback, every section opens collapsed, the Actions table filters (opening on Phase 1), and the
bin-packing automation action that lets the node autoscaler turn smaller pods into fewer nodes."""
import math
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent)); sys.path.insert(0, str(HERE))
import fixtures  # noqa: E402
from psplan import model, render, verify  # noqa: E402
from psplan.actions import Plan  # noqa: E402
from psplan.config import Config  # noqa: E402
from psplan.util import round_half_up  # noqa: E402


class T(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.cfg = Config.load(fixtures.make(cls.tmp))
        cls.F = model.load_all(cls.cfg, parallel=False)
        cls.S = Plan(cls.cfg, cls.F).build()
        cls.files = render.write_all(cls.cfg, cls.S, cls.F)
        cls.html_path = next(p for p in cls.files if p.name.endswith(".html") and "optimization-plan" in p.name)
        cls.html = cls.html_path.read_text()
        cls.by = {a["id"]: a for a in cls.S["actions"]}

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # ---- 1. files
    def test_plan_json_is_in_data_and_feeds_the_summary(self):
        js = [p for p in self.files if p.suffix == ".json"]
        self.assertEqual([p.parent.name for p in js], ["data"])
        self.assertFalse(list(self.cfg.out().glob("*.json")))           # nothing machine-only at the top level

    def test_no_duplicate_csv_when_the_workbook_is_written(self):
        try:
            import openpyxl  # noqa: F401
        except ImportError:
            self.skipTest("openpyxl missing: the CSV is the fallback")
        self.assertFalse([p for p in self.files if p.suffix == ".csv"])
        self.assertTrue([p for p in self.files if p.suffix == ".xlsx"])

    def test_every_output_sits_in_its_subfolder(self):
        out = self.cfg.out()
        self.assertFalse([p for p in out.iterdir() if p.is_file()])        # nothing loose at the top
        for p in self.files:
            self.assertEqual(p.parent.parent, out, p)
            self.assertEqual(p.parent.name, render.SUBDIR[p.suffix.lstrip(".")], p.name)
        kinds = {p.parent.name for p in self.files}
        self.assertTrue({"html", "md", "data"} <= kinds)
        self.assertTrue(any(p.name.endswith(".html") and "pov-automation-kickoff" in p.name and p.parent.name == "html"
                            for p in self.files))

    def test_overwrite_guard_sees_the_subfolders(self):
        found = render.existing_outputs(self.cfg)
        self.assertEqual(sorted(found), sorted(p for p in self.files if p.exists()))
        from psplan import preflight
        row = next(r for r in preflight.check(self.cfg, network=False) if r[1] == "output folder")
        self.assertEqual(row[0], "WARN")
        self.assertIn(f"{len(found)} '", row[2])

    def test_a_loose_copy_from_the_flat_layout_is_replaced(self):
        out = self.cfg.out()
        stem_name = render.fname(self.cfg, "optimization-plan", "md")
        (out / stem_name).write_text("old flat layout")
        p = render.out_path(self.cfg, "optimization-plan", "md")
        self.assertEqual(p, out / "md" / stem_name)
        self.assertFalse((out / stem_name).exists())
        other = out / "notes-from-the-se.md"                               # never touches anything else
        other.write_text("keep")
        render.out_path(self.cfg, "optimization-plan", "md")
        self.assertTrue(other.exists())
        other.unlink()

    def test_kickoff_launcher_finds_pages_in_html_and_in_older_flat_folders(self):
        import kickoff
        h = kickoff.Helper.__new__(kickoff.Helper)
        h.root = self.tmp
        h.raw = lambda: {"out_dir": str(self.cfg.out())}
        pages = h.pages()
        self.assertTrue(pages)
        self.assertTrue(all(p.parent.name == "html" for p in pages))
        flat = self.tmp / "flat"
        flat.mkdir(exist_ok=True)
        (flat / "acme-prod-pov-automation-kickoff-2026-10-15-v1.html").write_text("<html></html>")
        h.raw = lambda: {"out_dir": str(flat)}
        self.assertEqual(len(h.pages()), 1)

    # ---- 2. collapsed
    def test_every_section_starts_collapsed(self):
        m = re.search(r"var CLOSED=/(.*?)/;", self.html)
        rx = re.compile(m.group(1).replace("\\s\\S", "\\s\\S"))
        for h in re.findall(r"<h2>([^<]+)</h2>", self.html):
            self.assertTrue(rx.match(h), h)

    # ---- 3. bin-packing
    def test_binpacking_unblocks_the_pool_actions_in_phase_1(self):
        b = next(a for a in self.S["actions"] if a["key"] == "binpacking")
        self.assertEqual((b["phase"], b["is_unblocker"], b["action_type"]), (1, True, "binpacking_automation"))
        self.assertEqual(b["topic"], "Node pools and autoscaling")
        shrink = [a for a in self.S["actions"] if a["key"] in ("pool_shrink_blocked", "pool_shrink_free")]
        self.assertTrue(shrink)
        self.assertTrue(all(b["id"] in a["depends_on"] for a in shrink))
        self.assertGreater(b["released_value"], 0)
        self.assertIn("Karpenter", b["title"])                           # fixture pools run Karpenter
        steps = " ".join(b["steps"])
        self.assertIn("DryRun", steps)
        self.assertIn("NodeGroupAutomationConfig", steps)
        self.assertIn("bill only falls when nodes leave", b["evidence"])

    def test_no_binpacking_without_idle_pools(self):
        p = Plan(self.cfg, self.F)
        p.build()
        self.assertTrue(any(a["key"] == "binpacking" for a in p.A))
        q = Plan(self.cfg, self.F)
        q.A, q.claimed_pools = [], set()
        q.r_binpacking()
        self.assertFalse(q.A)

    # ---- 4. filters
    def test_actions_table_filters_open_on_phase_1(self):
        self.assertIn("<div class=afilt>", self.html)
        rows = re.findall(r"<tr data-phase='(\d)' data-topic='([^']+)' data-lane='([^']+)' data-cl='([^']+)'>", self.html)
        self.assertEqual(len(rows), len(self.S["actions"]))
        pm = re.search(r"<div class=menu data-f=phase hidden>(.*?)</div></div>", self.html, re.S).group(1)
        self.assertEqual(re.findall(r"value='(\d+)' checked", pm), ["1"])
        tm = re.search(r"<div class=menu data-f=topic hidden>(.*?)</div></div>", self.html, re.S).group(1)
        self.assertIn("Node pools and autoscaling", tm)
        ok, errs = verify.verify(self.cfg, self.S, self.F, self.files)
        self.assertEqual(errs, [])
        self.assertTrue(any("opens on Phase 1 only" in m for m in ok))

    def test_verify_catches_a_filter_that_opens_on_everything(self):
        good = self.html
        try:
            self.html_path.write_text(good.replace("value='2'>", "value='2' checked>", 1))
            _, errs = verify.verify(self.cfg, self.S, self.F, self.files)
            self.assertTrue(any("Phase 1 only" in m for m in errs))
        finally:
            self.html_path.write_text(good)

    def test_cluster_filter_matches_whole_names(self):
        facts = [{"name": "prod"}, {"name": "prod-a"}]
        self.assertEqual(render.action_clusters({"cluster": "prod-a"}, facts), ["prod-a"])
        self.assertEqual(render.action_clusters({"cluster": "prod and prod-a"}, facts), ["prod", "prod-a"])
        self.assertEqual(render.action_clusters({"cluster": "tenant-wide"}, facts), [render.TENANT_WIDE])

    # ---- 5. next look: on demand or at 30-day maturity, never a fixed date months past the POV
    def test_revisit_is_at_30_day_maturity_or_on_demand(self):
        import copy
        import math
        from datetime import date, timedelta
        rv = self.S["revisit"]
        lag = [f for f in self.F if f["window_days"] < 29.5]
        if lag:
            want = date.fromisoformat(self.cfg["prepared"]) + timedelta(days=max(math.ceil(30 - f["window_days"]) for f in lag))
            self.assertEqual(rv["maturity_date"], want.isoformat())
            self.assertIn("once every cluster has 30 days of observation", rv["text"])
        F2 = copy.deepcopy(self.F)
        for f in F2:
            f["window_days"] = 30.0
        S2 = Plan(self.cfg, F2).build()
        self.assertIsNone(S2["revisit"]["maturity_date"])
        self.assertIn("on demand", S2["revisit"]["text"])
        rr = next(a for a in S2["actions"] if a["key"] == "rerun")
        self.assertEqual(rr["title"], "Regenerate this plan on demand and diff it")
        md = render.render_plan_md(self.cfg, self.S)
        self.assertNotIn("Regenerate on 20", md)                      # no fixed far-off date in the method notes
        self.assertIn("on demand", md)

    def test_exec_summary_categories_start_closed(self):
        if not shutil.which("node"):
            self.skipTest("node not installed; executive summary degrades to a warning")
        es = next(p for p in self.files if p.suffix == ".html" and "executive-summary" in p.name)
        t = es.read_text()
        self.assertGreater(t.count('<details class="sec"><summary><h2>'), 0)
        self.assertEqual(t.count('<details class="sec"><summary><h2>'), t.count("<h2>"))
        self.assertNotIn('<details class="sec" open', t)
        self.assertIn("Expand all", t)
        self.assertNotIn("re-measure on", t.lower())

    # ---- counts in prose must survive the list that illustrates them
    def test_a_truncated_pool_list_still_accounts_for_every_pool_it_counted(self):
        """The pinned-pool step names only the worst few. Whatever it leaves out has to be
        declared: a reader who counts four names under a promise of five has found a hole in
        the evidence, and the dropped pools carry real idle dollars."""
        a = next((x for x in self.S["actions"] if x["key"] == "pool_flex"), None)
        if a is None:
            self.skipTest("fixture has no pinned pools")
        n = int(re.search(r"(\d[\d,]*) of \d", a["scope"]).group(1).replace(",", ""))
        step = a["steps"][0]
        if len(re.findall(r"`[^`]+` \(", step)) < n:
            self.assertRegex(step, r"\d[\d,]* smaller pools?", "unnamed pinned pools go unmentioned")

    def test_counts_of_one_do_not_render_as_plurals(self):
        """'1 node pools' on a page an executive reads makes every other figure look unchecked."""
        bad = re.compile(r"\b1 (?:node pools|pods|controllers|nodes|smaller pools|"
                         r"running controller pods|controller pods|clusters|days)\b")
        for a in self.S["actions"]:
            for field in [a["title"], a.get("scope") or "", a.get("evidence") or "", *a["steps"]]:
                self.assertIsNone(bad.search(field), f"{a['id']} plural at count 1: {field[:90]}")

    def test_day_counts_round_the_same_way_in_python_and_javascript(self):
        """The plan is built in Python and the executive summary in Node. Python's round() is
        half-to-even, so a 4.5-day window became '4 days' in one and '5 days' in the other -
        one measurement reported two ways in a single pack."""
        self.assertEqual(round_half_up(4.5), 5, "must match JavaScript Math.round, not Python round")
        for v in (0.5, 1.5, 2.5, 3.5, 4.5, 5.5, 4.4, 4.6, 1.0):
            self.assertEqual(round_half_up(v), math.floor(v + 0.5))
        # The plan must hand the executive summary a whole-day count rather than let it round
        # the 1-decimal value again: a raw 4.46-day window serializes as 4.5, and re-rounding
        # that gives "5 days" on one page beside "4 days" on the other.
        raw = {f["name"]: f["window_days"] for f in self.F}
        for b in self.S["baselines"]:
            self.assertIsInstance(b["days"], int)
            self.assertEqual(b["days"], max(1, round_half_up(raw[b["name"]])),
                             "days must come from the raw window, not the serialized 1dp value")
        self.assertEqual(self.S["window_days_whole"], max(1, round_half_up(max(raw.values()))))

    def test_the_autoscaler_gap_describes_the_share_it_actually_covers(self):
        """The same rule fires at 85% of the node bill and at 3%. A fixed 'large share'
        overclaims at the low end, which is exactly where a reader checks the arithmetic."""
        a = next((x for x in self.S["actions"] if x["key"] == "autoscaler_labels"), None)
        if a is None:
            self.skipTest("fixture has no unlabelled pools")
        node_cost = sum(f["pools"]["cost"] for f in self.F)
        cost = sum(f["pools"]["unknown_autoscaler_cost"] for f in self.F)
        if node_cost and cost / node_cost < 0.25:
            # "rather than a large share of it" is the correct low-share wording, so match the
            # claim itself ("gates a large share"), not the words it is built from.
            self.assertNotIn("gates a large share", a["evidence"])
            self.assertNotIn("High priority", a["evidence"])


if __name__ == "__main__":
    unittest.main()
