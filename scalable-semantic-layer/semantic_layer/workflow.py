"""THE QUESTION WORKFLOW: your existing primary path, plus the knowledge graph.

  1  User question
  2  Route selection                       taxonomy: words -> BDP-certified metrics -> domains (asks if ambiguous)
  3  Ontology check            (new)       drivers for "why" questions; do the domains connect?
  4  Semantic metadata + relevant metric blocks   only the routed domains' blocks
  5  LLM plan                              metrics, filters, dimensions, period (pluggable)
  6  Local checker                         plan uses only registered names, levels and members
  7  BDP-governed data engine              BDP status of every metric, then compile the SQL
  8  Databricks execution                  one query per domain (leg)
  9  Stitch                    (new)       join the legs on the shared keys
  10 Result checks                         empty, missing or out-of-range values
  11 Rendered answer                       numbers, period, BDP definitions, caveats

For a single-domain question steps 3 and 9 do nothing: it is the current path, unchanged.

Step 5 is the only place an LLM is needed. Pass `planner=` any callable(question, context) -> plan
dict (your Metamate / Claude call). The default RuleBasedPlanner is a stand-in so the demo runs
without an LLM; it never sees tables or writes SQL either.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .knowledge_graph import KnowledgeGraph, build_graph
from .loader import norm_term
from .model import DerivedMetric, SemanticModel
from .planner import Plan, Planner, PlanningError
from .runtime import TableNames
from .taxonomy import AmbiguousTerm, Taxonomy, TermNotFound

STEP_NAMES = {1: "User question", 2: "Route selection", 3: "Ontology check",
              4: "Semantic metadata + relevant metric blocks", 5: "LLM plan", 6: "Local checker",
              7: "BDP-governed data engine", 8: "Databricks execution", 9: "Stitch",
              10: "Result checks", 11: "Rendered answer"}
PLAN_KEYS = {"metrics", "by", "filters", "breakdown", "note"}
FILTER_OPS = {"=", "!=", ">", ">=", "<", "<=", "in", "between"}


def circled(n: int) -> str:
    return chr(0x2460 + n - 1)


@dataclass
class Step:
    no: int
    status: str            # ok | skipped | clarify | refused | rejected | warn
    detail: str
    data: dict = field(default_factory=dict)

    @property
    def name(self) -> str:
        return STEP_NAMES[self.no]

    def line(self) -> str:
        return f"{circled(self.no)} {self.name:44} {self.status:8} {self.detail}"


@dataclass
class Answer:
    question: str
    status: str = "answered"   # answered | clarify | refused | rejected | no_data
    steps: list[Step] = field(default_factory=list)
    context: dict = field(default_factory=dict)
    plan: dict = field(default_factory=dict)
    compiled: Optional[Plan] = None
    columns: list[str] = field(default_factory=list)
    rows: list[dict] = field(default_factory=list)
    caveats: list[str] = field(default_factory=list)
    definitions: list[dict] = field(default_factory=list)
    clarify: Optional[dict] = None
    refusal: Optional[dict] = None
    text: str = ""
    choices_used: dict = field(default_factory=dict)    # ambiguous word -> metric used (for the profile)
    personalised: list[str] = field(default_factory=list)

    def trace(self) -> str:
        return "\n".join(s.line() for s in self.steps)

    def step(self, no: int) -> Optional[Step]:
        return next((s for s in self.steps if s.no == no), None)


# ------------------------------------------------------------ step 5 stand-in
class RuleBasedPlanner:
    """Stand-in for the LLM at step 5. Uses only the context from step 4."""

    def __call__(self, question: str, context: dict) -> dict:
        plan = {"metrics": [m["metric"] for m in context["metrics"]],
                "by": list(context["mentioned"]["group_by"]),
                "filters": [{"dim": f"{x['entity']}.{x['level']}", "op": "=", "value": x["value"]}
                            for x in context["mentioned"]["members"]]}
        # A "why" question about a period: show the trend around it instead of one number.
        if context.get("causal"):
            for f in list(plan["filters"]):
                if f["dim"].startswith("calendar.") and f["dim"] not in plan["by"]:
                    plan["filters"].remove(f)
                    plan["by"].insert(0, f["dim"])
                    grain = f["dim"].split(".")[1].replace("fiscal_", "")
                    adj = {"month": "monthly", "week": "weekly", "quarter": "quarterly", "year": "yearly",
                           "date": "daily", "day": "daily"}.get(grain, f"{grain}-by-{grain}")
                    plan["note"] = f"Showing the {adj} trend around {f['value']} so the change is visible."
        return plan


# ------------------------------------------------------------------ workflow
class Workflow:
    def __init__(self, model: SemanticModel, runner, names: TableNames,
                 graph: Optional[KnowledgeGraph] = None,
                 planner: Optional[Callable[[str, dict], dict]] = None, engine: str = "sql"):
        self.model, self.runner, self.names = model, runner, names
        self.graph = graph or build_graph(model, runner, names)
        self.planner = planner or RuleBasedPlanner()
        self.compiler = Planner(model, names, engine=engine)
        self.taxonomy = Taxonomy(model)
        # A published graph may know domains this model has not loaded: only use loaded metrics.
        self.loaded = {f"metric:{m.qualified}" for m in model.metrics()}

    # =============================================================== public
    def answer(self, question: str, choices: Optional[dict] = None, plan: Optional[dict] = None,
               profile=None) -> Answer:
        """Run all 11 steps. `choices` answers a clarification, e.g. {"on-time delivery": "logistics.otd_pct"}.
        `plan` skips step 5 with a plan you already have (e.g. from your own LLM call).
        `profile` (semantic_layer.profile.Profile) personalises steps 2 and 5, always visibly."""
        ans = self.route(question, choices, profile)
        if ans.status != "answered":
            return self._render(ans)
        if plan is None:
            plan = self.planner(question, ans.context)
            self._apply_profile_grouping(ans, plan, profile)
            ans.steps.append(Step(5, "ok", self._describe_plan(plan), {"plan": plan}))
        else:
            ans.steps.append(Step(5, "ok", "plan supplied by caller: " + self._describe_plan(plan), {"plan": plan}))
        return self.execute(plan, ans)

    def _apply_profile_grouping(self, ans: Answer, plan: dict, profile) -> None:
        """A question with no breakdown gets the user's usual one, if every metric supports it."""
        dim = profile.grouping_default() if profile is not None else None
        if not dim or plan.get("by") or any(f.get("dim") == dim for f in plan.get("filters") or []):
            return
        blocks = ans.context.get("metrics", [])
        entity = dim.split(".")[0]
        if not blocks or not all(dim in b["sliceable_by"] for b in blocks):
            return
        if len(ans.context.get("domains", [])) > 1 and not self.graph.is_conformed(entity):
            return
        plan["by"] = [dim]
        ans.personalised.append(f"grouped by {dim.split('.')[1].replace('_', ' ')} (your usual breakdown)")

    def route(self, question: str, choices: Optional[dict] = None, profile=None) -> Answer:
        """Steps 1 to 4: everything the LLM needs before it plans."""
        ans = Answer(question=question)
        ans.steps.append(Step(1, "ok", question))
        self._profile = profile
        routed = self._route_selection(ans, choices or {})
        if routed is None:
            return ans
        checked = self._ontology_check(ans, *routed)
        if checked is None:
            return ans
        self._load_context(ans, *checked)
        return ans

    def execute(self, plan: dict, ans: Optional[Answer] = None) -> Answer:
        """Steps 6 to 11 for a plan. Called after `route`, or directly by the agent tools."""
        ans = ans or Answer(question="")
        ans.plan = plan
        if not self._local_checker(ans, plan) or not self._data_engine(ans, plan):
            return self._render(ans)
        leg_rows = self._execute(ans)
        self._stitch(ans, leg_rows)
        self._result_checks(ans)
        return self._render(ans)

    # ======================================================= step 2: route
    def _route_selection(self, ans: Answer, choices: dict):
        match = self.graph.match(ans.question)
        chosen = {norm_term(k): v for k, v in choices.items()}
        metrics: list[str] = []
        picked = []
        for words, term_id in match.terms:
            options, question = self.graph.meanings(term_id)
            options = [o for o in options if o in self.loaded]
            if len(options) < 2:
                question = None
            if not options:
                continue
            if question:
                pick = chosen.get(norm_term(words))
                pick = self._as_metric_id(pick, options) if pick else None
                profile = getattr(self, "_profile", None)
                if not pick and profile is not None:
                    pick, why = profile.term_default(words, options)
                    if pick:
                        term = self.graph.metric(pick).get("bdp_term") or pick.split(":", 1)[1]
                        ans.personalised.append(f"'{words}' read as {term} ({why})")
                if pick:
                    ans.choices_used[words] = pick.split(":", 1)[1]
                if not pick:
                    ans.status = "clarify"
                    ans.clarify = {"term": words, "question": question,
                                   "options": [self._option(o) for o in options]}
                    ans.steps.append(Step(2, "clarify", f"'{words}' is ambiguous in BDP: ask the user",
                                          ans.clarify))
                    return None
                options = [pick]
            for o in options:
                if o not in metrics:
                    metrics.append(o)
                    picked.append(f"'{words}' → {o.split(':', 1)[1]}")
        if not metrics:
            ans.status = "clarify"
            ans.clarify = {"term": "", "question": "Which certified metric do you mean?",
                           "options": [self._option(m) for m in self._popular_metrics()]}
            ans.steps.append(Step(2, "clarify", "no certified metric found in the question", ans.clarify))
            return None
        domains = list(dict.fromkeys(self.graph.domain_of(m) for m in metrics))
        mentioned = [f"{self.graph.nodes[m]['name']} ({self.graph.nodes[m]['entity']}.{self.graph.nodes[m]['level']})"
                     for _, m in match.members]
        detail = "; ".join(picked) + f" | domains: {', '.join(domains)}"
        if mentioned:
            detail += f" | mentioned: {', '.join(mentioned)}"
        ans.steps.append(Step(2, "ok", detail, {"metrics": metrics, "domains": domains}))
        return metrics, match

    # =============================================== step 3: ontology check
    def _ontology_check(self, ans: Answer, metrics: list[str], match):
        g = self.graph
        drivers: list[str] = []
        if match.causal:
            for m in metrics:
                drivers += [d for d in g.drivers(m) if d in self.loaded and d not in metrics and d not in drivers]
        requested = [(g.nodes[l]["entity"], g.nodes[l]["level"]) for l in match.group_levels]
        requested += [(g.nodes[m]["entity"], g.nodes[m]["level"]) for _, m in match.members]
        concepts = list(dict.fromkeys(g.concept_of(m) for m in metrics))
        if len(concepts) == 1 and not drivers:
            ans.steps.append(Step(3, "skipped", "single domain: nothing to connect"))
            return metrics, [], match, {}

        # primary metrics must all connect, at every requested dimension
        problems = []
        for c in concepts:
            for en, lv in requested:
                if not g.reaches(c, en, lv):
                    problems.append(f"{c.split(':')[1]} has no link to {en}.{lv}")
        shared = g.shared_grain(concepts)
        for en, _ in requested:
            if not g.is_conformed(en) and len(concepts) > 1:
                problems.append(f"{en} belongs to one domain only")
        if problems or not shared:
            ans.status = "refused"
            suggestion = ("These metrics can be combined by: " + ", ".join(f"{e}.{l} or coarser" for e, l in shared.items())
                          if shared else "These metrics share no dimension; ask about them separately.")
            ans.refusal = {"code": "no_common_grain", "message": "; ".join(dict.fromkeys(problems)) or
                           "The domains share no common entity.", "suggestion": suggestion}
            ans.steps.append(Step(3, "refused", ans.refusal["message"], ans.refusal))
            return None

        # drivers are optional: keep those that connect, drop the rest with a note
        kept, dropped = [], []
        for d in drivers:
            c = g.concept_of(d)
            ok = all(g.reaches(c, en, lv) for en, lv in requested) and g.shared_grain(concepts + [c])
            (kept if ok else dropped).append(d)
        if dropped:
            ans.caveats.append("Left out (no link at this level): " + ", ".join(x.split(":", 1)[1] for x in dropped))
        all_concepts = list(dict.fromkeys(concepts + [g.concept_of(d) for d in kept]))
        shared = g.shared_grain(all_concepts)
        paths = []
        for c in all_concepts:
            links = g.links(c)
            via = [f"{e} via {links[e]['via']}" for e in shared if e in links]
            paths.append(f"{c.split(':')[1]} ({', '.join(via)})")
        detail = (f"{len(all_concepts)} domains connect on " + ", ".join(f"{e}≥{l}" for e, l in shared.items()))
        if kept:
            detail += " | drivers added: " + ", ".join(k.split(":", 1)[1] for k in kept)
        ans.steps.append(Step(3, "ok", detail, {"shared": shared, "drivers": kept, "paths": paths}))
        return metrics, kept, match, shared

    # ======================================== step 4: semantic metadata blocks
    def _load_context(self, ans: Answer, metrics: list[str], drivers: list[str], match, shared: dict):
        g = self.graph
        blocks = []
        for mid in metrics + drivers:
            m = self.model.metric(mid.split(":", 1)[1])
            d = self.taxonomy.describe(m.qualified)
            node = g.metric(mid)
            blocks.append({"metric": m.qualified, "bdp_term": node.get("bdp_term", ""),
                           "definition": node.get("definition", ""), "bdp_status": node.get("bdp_status", ""),
                           "formula": d["formula"], "unit": m.unit, "domain": m.domain,
                           "role": "driver" if mid in drivers else "asked",
                           "sliceable_by": d["can_be_sliced_by"]})
        domains = list(dict.fromkeys(b["domain"] for b in blocks))
        ans.context = {
            "question": ans.question,
            "metrics": blocks,
            "domains": domains,
            "business_rules": {d: self.model.packages[d].business_rules for d in domains},
            "shared_links": shared,
            "causal": match.causal,
            "mentioned": {
                "members": [{"entity": g.nodes[m]["entity"], "level": g.nodes[m]["level"],
                             "value": g.nodes[m]["value"]} for _, m in match.members],
                "group_by": [f"{g.nodes[l]['entity']}.{g.nodes[l]['level']}" for l in match.group_levels],
            },
        }
        total = len(self.model.metrics())
        ans.steps.append(Step(4, "ok", f"{len(blocks)} of {total} metric blocks from {len(domains)} of "
                                       f"{len(self.model.packages)} domains, plus their business rules",
                              {"context": ans.context}))

    # ================================================ step 6: local checker
    def _local_checker(self, ans: Answer, plan: dict) -> bool:
        issues = []
        if not isinstance(plan, dict):
            issues.append("plan is not a JSON object")
            plan = {}
        extra = set(plan) - PLAN_KEYS
        if extra:
            issues.append(f"unexpected fields {sorted(extra)}: the plan may not contain SQL or table names")
        allowed = {b["metric"] for b in ans.context.get("metrics", [])} if ans.context else None
        resolved = []
        for t in plan.get("metrics") or []:
            try:
                m = self.taxonomy.resolve(t)
            except (AmbiguousTerm, TermNotFound) as e:
                issues.append(str(e))
                continue
            if allowed is not None and m.qualified not in allowed:
                issues.append(f"{m.qualified} was not in the routed context")
            resolved.append(m.qualified)
        if not plan.get("metrics"):
            issues.append("plan names no metrics")
        dims = list(plan.get("by") or [])
        for f in plan.get("filters") or []:
            if not isinstance(f, dict) or "dim" not in f or "value" not in f:
                issues.append(f"malformed filter {f}")
                continue
            if str(f.get("op", "=")).lower() not in FILTER_OPS:
                issues.append(f"operator {f.get('op')} is not allowed")
            dims.append(f["dim"])
            if f.get("op", "=") == "=" and not self._member_exists(f["dim"], f["value"]):
                issues.append(f"'{f['value']}' is not a known {f['dim']}")
        for d in dims:
            if f"level:{d}" not in self.graph.nodes:
                issues.append(f"'{d}' is not a registered entity.level")
        if issues:
            ans.status = "rejected"
            ans.refusal = {"code": "plan_rejected", "message": "; ".join(issues), "suggestion": "Re-plan with registered names."}
            ans.steps.append(Step(6, "rejected", ans.refusal["message"]))
            return False
        ans.steps.append(Step(6, "ok", f"{len(resolved)} metrics, {len(dims)} dimension references, all registered"))
        return True

    def _member_exists(self, dim: str, value: Any) -> bool:
        lvl = f"level:{dim}"
        if lvl not in self.graph.nodes:
            return True                                   # reported as an unknown level instead
        members = self.graph.into(lvl, "in_level")
        if not members:
            return True                                   # level too fine to hold members (e.g. days)
        return f"member:{dim}:{value}" in self.graph.nodes

    # ============================================ step 7: BDP-governed engine
    def _data_engine(self, ans: Answer, plan: dict) -> bool:
        request = {k: v for k, v in plan.items() if k in ("metrics", "by", "filters", "breakdown")}
        metrics = [self.taxonomy.resolve(t) for t in request["metrics"]]
        missing = [m.qualified for m in metrics if not self.model.bdp.for_metric(m.qualified)]
        if missing:
            ans.status = "rejected"
            ans.refusal = {"code": "not_in_bdp", "message": f"Not certified in BDP: {', '.join(missing)}",
                           "suggestion": "Ask the metric owner to certify it in BDP first."}
            ans.steps.append(Step(7, "rejected", ans.refusal["message"]))
            return False
        provisional = [m.qualified for m in metrics if self.model.bdp.for_metric(m.qualified).status != "certified"]
        try:
            compiled = self.compiler.plan(request)
        except PlanningError as e:
            ans.status = "refused"
            ans.refusal = {"code": e.code, "message": e.message, "suggestion": e.suggestion}
            ans.steps.append(Step(7, "refused", e.message, ans.refusal))
            return False
        ans.compiled = compiled
        if provisional:
            ans.caveats.append("BDP status provisional (not yet certified): " + ", ".join(provisional))
        ans.caveats += [l.strip() for l in compiled.explanation
                        if l.strip().startswith(("Note", "snapshot"))
                        or (l.startswith("Caveat") and "not yet certified" not in l)]
        ans.steps.append(Step(7, "ok", f"all metrics in BDP; compiled {len(compiled.legs)} leg(s)",
                              {"explanation": compiled.explanation, "sql": compiled.sql}))
        return True

    # ================================================ step 8: execution
    def _execute(self, ans: Answer) -> dict[str, list[dict]]:
        out = {}
        for leg in ans.compiled.legs:
            out[leg.concept] = self.runner.query(leg.sql)
        ans.steps.append(Step(8, "ok", " · ".join(f"{l.domain}: {len(out[l.concept])} rows" for l in ans.compiled.legs)))
        return out

    # ================================================ step 9: stitch
    def _stitch(self, ans: Answer, leg_rows: dict[str, list[dict]]) -> None:
        p = ans.compiled
        dcols = [d.alias for d in p.dims]
        index = {c: {tuple(r[k] for k in dcols): r for r in rows} for c, rows in leg_rows.items()}
        keys = list(dict.fromkeys(k for c in index for k in index[c]))
        keys.sort(key=lambda k: tuple((v is None, v if v is not None else 0) for v in k))
        out_names = p.output_columns[len(dcols):]
        rows = []
        for k in keys:
            row = dict(zip(dcols, k))
            for m, col in zip(p.metrics, out_names):
                row[col] = self._metric_value(m, index, k)
            rows.append(row)
        ans.columns, ans.rows = p.output_columns, rows
        if len(leg_rows) == 1:
            ans.steps.append(Step(9, "skipped", "single domain: nothing to stitch"))
        else:
            on = ", ".join(dcols) or "the overall total"
            ans.steps.append(Step(9, "ok", f"joined {len(leg_rows)} legs on {on} → {len(rows)} rows"))

    def _metric_value(self, m, index, key):
        if isinstance(m, DerivedMetric):
            num_m = self.model.measure(m.domain, m.numerator)
            den_m = self.model.measure(m.domain, m.denominator)
            row = index[num_m.concept].get(key)
            if row is None or row.get(den_m.name) in (None, 0):
                return None
            val = float(row[num_m.name] or 0) / float(row[den_m.name])
            return 1 - val if m.one_minus else val
        row = index[m.concept].get(key)
        return None if row is None else row.get(m.name)

    # ================================================ step 10: result checks
    def _result_checks(self, ans: Answer) -> None:
        issues = []
        if not ans.rows:
            ans.status = "no_data"
            ans.steps.append(Step(10, "warn", "no rows matched the filters"))
            return
        metric_cols = ans.columns[len(ans.compiled.dims):]
        for m, col in zip(ans.compiled.metrics, metric_cols):
            empty = [r for r in ans.rows if r[col] is None]
            if empty:
                issues.append(f"{col} has no value for {len(empty)} of {len(ans.rows)} rows "
                              f"({m.domain} has no data there)")
            if m.unit == "pct" and any(r[col] is not None and not -0.001 <= r[col] <= 1.001 for r in ans.rows):
                issues.append(f"{col} has values outside 0-100%")
        ans.caveats += issues
        ans.steps.append(Step(10, "warn" if issues else "ok",
                              "; ".join(issues) if issues else f"{len(ans.rows)} rows, no gaps or out-of-range values"))

    # ================================================ step 11: render
    def _render(self, ans: Answer) -> Answer:
        lines = [f"Q: {ans.question}"] if ans.question else []
        if ans.status == "clarify":
            lines.append(f"Before answering: {ans.clarify['question']}")
            lines += [f"  - {o['bdp_term'] or o['metric']} [{o['metric']}]: {o['definition']}" for o in ans.clarify["options"]]
        elif ans.status in ("refused", "rejected"):
            lines.append(f"Cannot answer as asked: {ans.refusal['message']}")
            if ans.refusal.get("suggestion"):
                lines.append(f"Suggestion: {ans.refusal['suggestion']}")
        elif ans.status == "no_data":
            lines.append("No data matched the question's filters.")
        else:
            if ans.plan.get("note"):
                lines.append(ans.plan["note"])
            lines += ["", _table(ans.rows, ans.columns, ans.compiled.metrics, len(ans.compiled.dims)), ""]
            ans.definitions = []
            for m in ans.compiled.metrics:
                t = self.model.bdp.for_metric(m.qualified)
                ans.definitions.append({"metric": m.qualified, "term": t.term if t else m.name,
                                        "definition": t.definition if t else m.description,
                                        "bdp_status": t.status if t else "not_in_bdp"})
            lines.append("Definitions (BDP):")
            lines += [f"  - {d['term']} [{d['metric']}]: {d['definition']}" for d in ans.definitions]
            domains = list(dict.fromkeys(l.domain for l in ans.compiled.legs))
            filt = ", ".join(f"{f.dim} {f.op} {f.value}" for f in ans.compiled.filters) or "none"
            if ans.personalised:
                lines.append("Personalised: " + "; ".join(ans.personalised))
            lines.append(f"Domains: {', '.join(domains)} | grouped by: "
                         f"{', '.join(str(d) for d in ans.compiled.dims) or 'total'} | filters: {filt}")
            if ans.caveats:
                lines.append("Caveats:")
                lines += [f"  - {c}" for c in dict.fromkeys(ans.caveats)]
        ans.text = "\n".join(lines)
        if ans.steps and ans.steps[-1].no != 11:
            ans.steps.append(Step(11, "ok" if ans.status == "answered" else ans.status,
                                  {"answered": "answer with numbers, definitions and caveats",
                                   "clarify": "asks the user to choose", "refused": "explains why and suggests",
                                   "rejected": "explains why and suggests", "no_data": "says nothing matched"}[ans.status]))
        return ans

    # ================================================================ helpers
    def _option(self, metric_id: str) -> dict:
        n = self.graph.metric(metric_id)
        return {"metric": n["name"], "bdp_term": n.get("bdp_term", ""), "definition": n.get("definition", "")}

    def _as_metric_id(self, pick: str, options: list[str]) -> Optional[str]:
        for o in options:
            n = self.graph.metric(o)
            if pick in (o, n["name"], n["name"].split(".")[1]) or norm_term(pick) == norm_term(n.get("bdp_term", "")):
                return o
        return None

    def _popular_metrics(self) -> list[str]:
        return [m for m in ("metric:logistics.otd_pct", "metric:orders.order_units",
                            "metric:demand_planning.forecast_accuracy", "metric:supply_planning.on_hand_units")
                if m in self.graph.nodes]

    @staticmethod
    def _describe_plan(plan: dict) -> str:
        if not isinstance(plan, dict):
            return str(plan)
        parts = [f"metrics={', '.join(map(str, plan.get('metrics') or []))}"]
        if plan.get("by"):
            parts.append(f"by={', '.join(plan['by'])}")
        if plan.get("filters"):
            parts.append("filters=" + ", ".join(f"{f.get('dim')}={f.get('value')}" for f in plan["filters"]
                                                 if isinstance(f, dict)))
        return " | ".join(parts)


def _fmt(v, unit: str) -> str:
    if v is None:
        return "-"
    if unit == "pct":
        return f"{v * 100:.1f}%"
    if isinstance(v, float):
        return f"{v:,.2f}"
    if isinstance(v, int):
        return f"{v:,}"
    return str(v)


def _table(rows: list[dict], cols: list[str], metrics, ndims: int) -> str:
    units = [""] * ndims + [m.unit for m in metrics]
    cells = [[_fmt(r[c], u) for c, u in zip(cols, units)] for r in rows]
    w = [max([len(c)] + [len(x[i]) for x in cells]) for i, c in enumerate(cols)]
    out = ["  ".join(c.ljust(w[i]) for i, c in enumerate(cols)), "  ".join("-" * x for x in w)]
    out += ["  ".join(x[i].ljust(w[i]) for i in range(len(cols))) for x in cells]
    return "\n".join(out)
