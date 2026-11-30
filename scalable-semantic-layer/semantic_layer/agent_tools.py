"""AGENT / COOKBOOK TOOL INTERFACE.

These are the ONLY functions the LLM can call. Each takes and returns plain JSON. The LLM
never sees table names to join or writes SQL: it chooses metrics and dimensions by their
registered names, and the deterministic layer does the rest.

TOOL_SCHEMAS can be passed straight to an LLM function-calling API (Claude tool use,
Databricks Agent Framework / Mosaic AI tools, etc.).

The usual sequence for a question (see skills/core/SKILL.md):
  route_question  -> steps 1-4: route selection, ontology check, semantic metadata + metric blocks
  (the LLM plans) -> step 5
  run_query       -> steps 6-11: local checker, BDP-governed data engine, execution, stitch,
                     result checks, rendered answer
"""
from __future__ import annotations

from typing import Any, Optional

from .model import SemanticModel
from .ontology import Ontology
from .planner import Planner, PlanningError
from .runtime import TableNames
from .taxonomy import AmbiguousTerm, Taxonomy, TermNotFound
from .workflow import Workflow


class SemanticTools:
    def __init__(self, model: SemanticModel, runner, names: TableNames, engine: str = "sql", row_limit: int = 500,
                 graph=None):
        self.model, self.runner, self.names, self.row_limit = model, runner, names, row_limit
        self.taxonomy = Taxonomy(model)
        self.ontology = Ontology(model)
        self.planner = Planner(model, names, engine=engine)
        self.workflow = Workflow(model, runner, names, graph=graph, engine=engine)

    # -- steps 1-4 --------------------------------------------------------------
    def route_question(self, question: str, choices: Optional[dict] = None) -> dict:
        """Route selection + ontology check + semantic metadata. Call this first for every question."""
        ans = self.workflow.route(question, choices)
        out = {"status": "ready" if ans.status == "answered" else ans.status,
               "steps": [s.line() for s in ans.steps]}
        if ans.status == "clarify":
            out["clarify"] = ans.clarify
        elif ans.status == "refused":
            out.update({"error": ans.refusal["code"], "message": ans.refusal["message"],
                        "suggestion": ans.refusal["suggestion"]})
        else:
            out["context"] = ans.context
            out["caveats"] = ans.caveats
        return out

    # -- taxonomy ---------------------------------------------------------------
    def find_metric(self, term: str) -> dict:
        """What is OTD? -> definition, owner, taxonomy path, allowed slices."""
        try:
            return self.taxonomy.describe(term)
        except AmbiguousTerm as e:
            return {"error": "ambiguous_term", "candidates": e.candidates,
                    "message": "Ask the user which one they mean."}
        except TermNotFound as e:
            return {"error": "unknown_term", "suggestions": e.suggestions}

    def list_members(self, entity: str, level: str, parent_level: Optional[str] = None,
                     parent_member: Optional[str] = None) -> dict:
        """What is under Snacks? -> list_members('product', 'product_family', 'category', 'Snacks')"""
        try:
            vals = self.taxonomy.members(self.runner, self.names, entity, level, parent_level, parent_member)
            return {"entity": entity, "level": level, "members": vals}
        except KeyError as e:
            return {"error": "unknown_level", "message": str(e)}

    # -- ontology ---------------------------------------------------------------
    def explain_relationship(self, concept_a: str, concept_b: str) -> dict:
        """How are Warehouse and Carrier related?"""
        steps = self.ontology.path(concept_a, concept_b)
        if steps is None:
            return {"related": False, "message": f"No relationship between {concept_a} and {concept_b} is defined."}
        return {"related": True, "path": steps}

    def check_combinable(self, metrics: list[str]) -> dict:
        """Before planning: can these metrics be combined, and by what?"""
        try:
            ms = [self.taxonomy.resolve(t) for t in metrics]
        except (AmbiguousTerm, TermNotFound) as e:
            return {"error": "term", "message": str(e)}
        shared = self.ontology.shared_grain(list(dict.fromkeys(m.concept for m in ms)))
        return {"metrics": [m.qualified for m in ms],
                "combinable_by": {e: f"{lv} or coarser" for e, lv in shared.items()},
                "combinable": bool(shared)}

    def business_rules(self, domains: list[str]) -> dict:
        """Behaviour notes for ONLY the domains a question touches (keeps the prompt small)."""
        return {d: self.model.packages[d].business_rules for d in domains if d in self.model.packages}

    # -- execution --------------------------------------------------------------
    def plan_query(self, request: dict) -> dict:
        try:
            plan = self.planner.plan(request)
        except PlanningError as e:
            return {"error": e.code, "message": e.message, "suggestion": e.suggestion}
        except (AmbiguousTerm, TermNotFound) as e:
            return {"error": "term", "message": str(e)}
        return {"explanation": plan.explanation, "sql": plan.sql, "columns": plan.output_columns,
                "domains": sorted({l.domain for l in plan.legs})}

    def run_query(self, request: dict) -> dict:
        """Steps 6-11: local checker, BDP-governed data engine, execution, stitch, result checks, answer."""
        ans = self.workflow.execute(request)
        steps = [s.line() for s in ans.steps]
        if ans.status in ("refused", "rejected"):
            return {"error": ans.refusal["code"], "message": ans.refusal["message"],
                    "suggestion": ans.refusal.get("suggestion", ""), "steps": steps}
        p = ans.compiled
        return {"explanation": p.explanation, "sql": p.sql, "columns": ans.columns,
                "domains": sorted({l.domain for l in p.legs}), "rows": ans.rows[: self.row_limit],
                "truncated": len(ans.rows) > self.row_limit, "caveats": list(dict.fromkeys(ans.caveats)),
                "definitions": ans.definitions, "answer_text": ans.text, "steps": steps}

    def call(self, name: str, args: dict) -> Any:
        if name not in {t["name"] for t in TOOL_SCHEMAS}:
            return {"error": "unknown_tool", "message": name}
        return getattr(self, name)(**args)


_REQUEST_SCHEMA = {
    "type": "object",
    "properties": {
        "metrics": {"type": "array", "items": {"type": "string"},
                    "description": "Metric names or business terms, e.g. ['OTD', 'forecast_accuracy']"},
        "by": {"type": "array", "items": {"type": "string"},
               "description": "Dimensions as entity.level, e.g. ['location.region', 'calendar.fiscal_month']"},
        "filters": {"type": "array", "items": {"type": "object", "properties": {
            "dim": {"type": "string"}, "op": {"type": "string", "enum": ["=", "!=", ">", ">=", "<", "<=", "in", "between"]},
            "value": {}}, "required": ["dim", "value"]}},
        "breakdown": {"type": "object", "properties": {"of": {"type": "string"}, "member": {"type": "string"}},
                      "description": "Break a member down one level, e.g. {of: product.category, member: Snacks}"},
        "note": {"type": "string", "description": "Optional one-line note shown with the answer"},
    },
    "required": ["metrics"],
}

TOOL_SCHEMAS = [
    {"name": "route_question", "description": "ALWAYS call first. Finds the certified (BDP) metrics and domains in the question, "
     "checks the domains connect, and returns only the metric blocks and rules needed to plan. "
     "If status is 'clarify', ask the user the returned question and call again with choices.",
     "input_schema": {"type": "object", "properties": {
         "question": {"type": "string"},
         "choices": {"type": "object", "description": "Answers to a clarification, e.g. {\"on-time delivery\": \"logistics.otd_pct\"}"}},
         "required": ["question"]}},
    {"name": "find_metric", "description": "Look up a metric or business term in the taxonomy: definition, owner, formula, allowed dimensions.",
     "input_schema": {"type": "object", "properties": {"term": {"type": "string"}}, "required": ["term"]}},
    {"name": "list_members", "description": "List the members of a hierarchy level, optionally under a parent member.",
     "input_schema": {"type": "object", "properties": {"entity": {"type": "string"}, "level": {"type": "string"},
                      "parent_level": {"type": "string"}, "parent_member": {"type": "string"}},
                      "required": ["entity", "level"]}},
    {"name": "explain_relationship", "description": "Explain how two business concepts are related in the ontology.",
     "input_schema": {"type": "object", "properties": {"concept_a": {"type": "string"}, "concept_b": {"type": "string"}},
                      "required": ["concept_a", "concept_b"]}},
    {"name": "check_combinable", "description": "Check whether metrics from different domains can be combined, and by which dimensions.",
     "input_schema": {"type": "object", "properties": {"metrics": {"type": "array", "items": {"type": "string"}}},
                      "required": ["metrics"]}},
    {"name": "business_rules", "description": "Get behaviour rules for the domains involved in a question.",
     "input_schema": {"type": "object", "properties": {"domains": {"type": "array", "items": {"type": "string"}}},
                      "required": ["domains"]}},
    {"name": "plan_query", "description": "Compile a request into a validated plan and SQL without running it.",
     "input_schema": _REQUEST_SCHEMA},
    {"name": "run_query", "description": "Check, compile and run a plan built from route_question's context. Returns rows, "
     "BDP definitions, caveats and a rendered answer; or an error with a suggestion.",
     "input_schema": _REQUEST_SCHEMA},
]
