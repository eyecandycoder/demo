"""The 11-step question workflow and the knowledge graph.  Run: python -m unittest discover -s tests -v"""
import shutil
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from demo_data import generator as g  # noqa: E402
from semantic_layer import SqliteRunner, TableNames, load_model  # noqa: E402
from semantic_layer.agent_tools import SemanticTools  # noqa: E402
from semantic_layer.knowledge_graph import KnowledgeGraph, build_graph  # noqa: E402
from semantic_layer.validate import static_checks  # noqa: E402
from semantic_layer.workflow import Workflow  # noqa: E402


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.model = load_model(ROOT, [ROOT / "domains", ROOT / "domains_incoming"])
        cls.names = TableNames(cls.model.platform, "sqlite")
        cls.runner = SqliteRunner()
        g.load(cls.runner, cls.names, g.core_tables())
        g.load(cls.runner, cls.names, g.manufacturing_tables())
        cls.graph = build_graph(cls.model, cls.runner, cls.names)
        cls.wf = Workflow(cls.model, cls.runner, cls.names, graph=cls.graph)

    def statuses(self, ans):
        return {s.no: s.status for s in ans.steps}


class TestRouteSelection(Base):
    def test_finds_metric_members_and_grouping(self):
        m = self.graph.match("Why did OTD drop in North in August?")
        self.assertEqual([t for _, t in m.terms], ["term:otd"])
        self.assertEqual({x for _, x in m.members},
                         {"member:location.region:North", "member:calendar.fiscal_month:2026-08"})
        self.assertTrue(m.causal)
        self.assertEqual(self.graph.match("forecast accuracy by product family").group_levels,
                         ["level:product.product_family"])

    def test_longest_term_wins(self):
        m = self.graph.match("forecast accuracy and actual demand")
        self.assertEqual([t for _, t in m.terms], ["term:forecast accuracy", "term:actual demand"])

    def test_ambiguous_bdp_term_asks_the_user(self):
        ans = self.wf.answer("Show on-time delivery by region")
        self.assertEqual(ans.status, "clarify")
        self.assertEqual({o["metric"] for o in ans.clarify["options"]},
                         {"logistics.otd_pct", "logistics.otd_promised_pct"})
        self.assertNotIn(3, self.statuses(ans))           # stops before anything runs

    def test_choice_resolves_the_ambiguity(self):
        ans = self.wf.answer("Show on-time delivery by region", {"on-time delivery": "OTD vs promise"})
        self.assertEqual(ans.status, "answered")
        self.assertEqual(ans.columns, ["location_region", "otd_promised_pct"])

    def test_no_metric_found_asks(self):
        self.assertEqual(self.wf.answer("hello there").status, "clarify")


class TestSingleDomainIsTheCurrentPath(Base):
    def test_steps_3_and_9_do_nothing(self):
        ans = self.wf.answer("Forecast accuracy by category")
        self.assertEqual(ans.status, "answered")
        st = self.statuses(ans)
        self.assertEqual(st[3], "skipped")
        self.assertEqual(st[9], "skipped")
        self.assertEqual(sorted(st), list(range(1, 12)))


class TestCrossDomain(Base):
    def test_why_question_adds_drivers_from_other_domains(self):
        ans = self.wf.answer("Why did OTD drop in North in August?")
        self.assertEqual(ans.status, "answered")
        domains = {l.domain for l in ans.compiled.legs}
        self.assertTrue({"logistics", "supply_planning", "demand_planning", "orders", "manufacturing"} <= domains)
        aug = next(r for r in ans.rows if r["calendar_fiscal_month"] == "2026-08")
        jun = next(r for r in ans.rows if r["calendar_fiscal_month"] == "2026-06")
        self.assertLess(aug["otd_pct"], jun["otd_pct"])                 # the planted story
        self.assertLess(aug["stock_to_safety_ratio"], 1)

    def test_python_stitch_matches_sql_stitch(self):
        plan = {"metrics": ["otd_pct", "forecast_accuracy", "on_hand_units", "order_units"],
                "by": ["location.region", "calendar.fiscal_month"]}
        ans = self.wf.execute(plan)
        sql_rows = self.runner.query(ans.compiled.sql)
        self.assertEqual(len(ans.rows), len(sql_rows))
        for a, b in zip(ans.rows, sql_rows):
            for k in ans.columns:
                if isinstance(a[k], float):
                    self.assertAlmostEqual(a[k], b[k])
                else:
                    self.assertEqual(a[k], b[k])

    def test_domains_that_do_not_connect_are_refused_at_step_3(self):
        ans = self.wf.answer("OTD and tickets by region")
        self.assertEqual(ans.status, "refused")
        self.assertEqual(self.statuses(ans)[3], "refused")
        self.assertIn("customer", ans.refusal["suggestion"])

    def test_result_checks_flag_rows_that_cannot_overlap(self):
        ans = self.wf.answer("OTD vs plant output by plant")
        self.assertEqual(self.statuses(ans)[10], "warn")
        self.assertTrue(any("no value" in c for c in ans.caveats))


class TestGuards(Base):
    def test_local_checker_rejects_sql_and_unknown_names(self):
        ans = self.wf.execute({"metrics": ["otd_pct"], "sql": "SELECT 1"})
        self.assertEqual(ans.status, "rejected")
        ans = self.wf.execute({"metrics": ["otd_pct"], "filters": [{"dim": "location.region", "value": "Atlantis"}]})
        self.assertEqual(ans.status, "rejected")

    def test_planner_cannot_add_metrics_outside_the_routed_context(self):
        routed = self.wf.route("Forecast accuracy by category")
        ans = self.wf.answer("Forecast accuracy by category",
                             plan={"metrics": ["forecast_accuracy", "freight_cost"], "by": ["product.category"]})
        self.assertEqual(ans.status, "rejected")
        self.assertEqual(routed.status, "answered")

    def test_provisional_bdp_status_becomes_a_caveat(self):
        ans = self.wf.answer("Scrap rate by product family")
        self.assertEqual(ans.status, "answered")
        self.assertTrue(any("provisional" in c for c in ans.caveats))

    def test_metric_missing_from_bdp_fails_ci(self):
        work = Path(tempfile.mkdtemp())
        shutil.copytree(ROOT / "domains", work / "domains")
        (work / "domains" / "pricing").mkdir()
        (work / "domains" / "pricing" / "package.yaml").write_text(textwrap.dedent("""
            package: pricing
            owner: pricing@demo-co.com
            concepts:
              PriceChange:
                description: x
                fact: gold.fact_order_line
                grain: [order_line_id]
                relations:
                  - {rel: for_product, to: Product, key: sku_id, level: sku}
                measures:
                  list_price: {expr: SUM(unit_price), description: Sum of list prices}
        """))
        model = load_model(ROOT, [work / "domains"])
        checks = {f.check for f in static_checks(model) if f.package == "pricing"}
        self.assertIn("not_in_bdp", checks)


class TestGraphTables(Base):
    def test_graph_round_trips_through_its_tables(self):
        nodes, edges = self.graph.rows()
        again = KnowledgeGraph.from_rows(nodes, edges)
        self.assertEqual(again.stats(), self.graph.stats())
        q = "Why did OTD drop in North in August?"
        self.assertEqual(again.match(q).members, self.graph.match(q).members)

    def test_agent_tools_follow_the_same_steps(self):
        tools = SemanticTools(self.model, self.runner, self.names, graph=self.graph)
        routed = tools.route_question("Show on-time delivery by region")
        self.assertEqual(routed["status"], "clarify")
        routed = tools.route_question("Forecast accuracy by category")
        self.assertEqual(routed["status"], "ready")
        out = tools.run_query({"metrics": [m["metric"] for m in routed["context"]["metrics"]],
                               "by": routed["context"]["mentioned"]["group_by"]})
        self.assertEqual(len(out["rows"]), 4)
        self.assertIn("Definitions (BDP)", out["answer_text"])


if __name__ == "__main__":
    unittest.main()
