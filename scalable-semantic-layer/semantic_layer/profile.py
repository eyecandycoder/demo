"""LEARNED USER PROFILE: personalise answers without asking anything up front.

Instead of an onboarding form (persona, domain, region, role ...), every question a user asks
is evidence. The profile is rebuilt from their recent question history:

  focus          which domains and metrics they ask about most
  usual grouping the breakdown they keep choosing (e.g. by month)
  meanings       what they chose when BDP said a word was ambiguous ("on-time delivery")
  places         members they keep filtering on (e.g. North)

How it is used, always visibly ("Personalised: ..." in the answer), never silently:
  step 2   an ambiguous word uses a meaning the user REMEMBERED or chose twice in a row
  step 5   a question with no breakdown gets the user's usual grouping
  after    follow-up suggestions and one-tap filter chips ("Only North")
Filters are only ever suggested, never applied on their own: a hidden filter changes numbers.
A profile never changes a metric definition (BDP) or data access (Unity Catalog).
"""
from __future__ import annotations

import datetime as dt
import json
from collections import Counter
from dataclasses import dataclass, field
from typing import Optional

from .loader import norm_term

HISTORY = 50                 # recent questions the profile is built from
MIN_FOR_GROUPING = 3         # questions before a usual grouping is applied
GROUPING_SHARE = 0.5         # ... and it must be at least this share of answered questions
PREFERRED_BREAKDOWNS = ["location.region", "calendar.fiscal_month", "product.category",
                        "channel.channel", "customer.segment", "carrier.carrier", "calendar.fiscal_week"]
STARTERS = ["OTD by region", "Why did OTD drop in North in August?", "Forecast accuracy by category",
            "Show on-time delivery by region", "Stock on hand by region by month"]


@dataclass
class Event:
    user: str
    ts: str
    question: str
    status: str                                   # answered | clarify | refused | ... | remember
    domains: list = field(default_factory=list)
    metrics: list = field(default_factory=list)
    group_by: list = field(default_factory=list)
    filters: list = field(default_factory=list)   # [[dim, value], ...]
    choices: dict = field(default_factory=dict)   # ambiguous words -> metric used

    def row(self) -> dict:
        return {"user_id": self.user, "ts": self.ts, "question": self.question, "status": self.status,
                "domains": json.dumps(self.domains), "metrics": json.dumps(self.metrics),
                "group_by": json.dumps(self.group_by), "filters": json.dumps(self.filters),
                "choices": json.dumps(self.choices)}

    @classmethod
    def from_row(cls, r: dict) -> "Event":
        def js(v, default):
            try:
                return json.loads(v) if v else default
            except (TypeError, ValueError):
                return default
        return cls(user=r["user_id"], ts=str(r["ts"]), question=r["question"] or "", status=r["status"] or "",
                   domains=js(r.get("domains"), []), metrics=js(r.get("metrics"), []),
                   group_by=js(r.get("group_by"), []), filters=js(r.get("filters"), []),
                   choices=js(r.get("choices"), {}))

    @classmethod
    def from_answer(cls, user: str, ans) -> "Event":
        domains, metrics, group_by, filters = [], [], [], []
        if ans.compiled is not None:
            domains = sorted({l.domain for l in ans.compiled.legs})
            metrics = [m.qualified for m in ans.compiled.metrics]
            group_by = [str(d) for d in ans.compiled.dims]
            filters = [[str(f.dim), f.value] for f in ans.compiled.filters if f.op == "="]
        return cls(user=user, ts=_now(), question=ans.question, status=ans.status, domains=domains,
                   metrics=metrics, group_by=group_by, filters=filters, choices=dict(ans.choices_used))


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


class Profile:
    def __init__(self, user: str, events: list[Event]):
        self.user = user
        events = sorted(events, key=lambda e: e.ts)                 # oldest -> newest
        self.remembered: dict[str, str] = {}
        for e in events:
            if e.status == "remember":
                self.remembered.update({norm_term(k): v for k, v in e.choices.items()})
        asked = [e for e in events if e.status != "remember"][-HISTORY:]
        self.answered = [e for e in asked if e.status == "answered"]
        self.n_questions = len(asked)
        self.domains = Counter(d for e in self.answered for d in e.domains)
        self.metrics = Counter(m for e in self.answered for m in e.metrics)
        self.group_by = Counter(g for e in self.answered for g in e.group_by)
        self.filters = Counter((f[0], str(f[1])) for e in self.answered for f in e.filters)
        self.choices: dict[str, list[str]] = {}
        for e in asked:
            for k, v in e.choices.items():
                self.choices.setdefault(norm_term(k), []).append(v)

    # --------------------------------------------------- used by the workflow
    def term_default(self, words: str, options: list[str]) -> tuple[Optional[str], str]:
        """Meaning to use for an ambiguous word: remembered, or chosen the last two times."""
        key = norm_term(words)
        by_name = {o.split(":", 1)[-1]: o for o in options}          # options are metric:<domain.metric>
        if self.remembered.get(key) in by_name:
            return by_name[self.remembered[key]], "you asked me to remember this"
        last = self.choices.get(key, [])[-2:]
        if len(last) == 2 and last[0] == last[1] and last[0] in by_name:
            return by_name[last[0]], "your last two choices"
        return None, ""

    def grouping_default(self) -> Optional[str]:
        if len(self.answered) < MIN_FOR_GROUPING or not self.group_by:
            return None
        dim, n = self.group_by.most_common(1)[0]
        return dim if n >= MIN_FOR_GROUPING and n / len(self.answered) >= GROUPING_SHARE else None

    def filter_chips(self, current: list) -> list[dict]:
        used = {(f[0], str(f[1])) for f in current}
        return [{"dim": d, "value": v, "label": f"Only {v}"}
                for (d, v), n in self.filters.most_common(3) if n >= 2 and (d, v) not in used]

    # --------------------------------------------------- shown to the user
    def summary(self, graph=None) -> dict:
        total = sum(self.domains.values()) or 1
        def metric_label(m):
            return _label(graph, f"metric:{m}") if graph else m
        return {
            "user": self.user,
            "questions": self.n_questions,
            "focus": [{"domain": d, "share": round(n / total, 2)} for d, n in self.domains.most_common(5)],
            "top_metrics": [{"metric": m, "label": metric_label(m), "count": n} for m, n in self.metrics.most_common(5)],
            "usual_grouping": self.grouping_default(),
            "groupings": [{"dim": g, "count": n} for g, n in self.group_by.most_common(5)],
            "places": [{"dim": d, "value": v, "count": n} for (d, v), n in self.filters.most_common(5)],
            "meanings": [{"term": t, "metric": m, "label": metric_label(m), "why": "remembered"}
                         for t, m in self.remembered.items()],
        }

    def suggestions(self, graph, loaded: set, last=None, limit: int = 4) -> list[str]:
        """Follow-up questions that will route, built from the ontology and the profile."""
        out: list[str] = []
        if last is not None and last.compiled is not None and last.status == "answered":
            primary = f"metric:{last.compiled.metrics[0].qualified}"
            label = _label(graph, primary)
            used_dims = {str(d) for d in last.compiled.dims}
            filtered = {str(f.dim) for f in last.compiled.filters}
            drivers = [d for d in graph.drivers(primary) if d in loaded]
            if drivers and not last.context.get("causal"):
                out.append(f"Why did {label} change?")
            sliceable = _sliceable(graph, primary)
            for dim in PREFERRED_BREAKDOWNS:
                if dim in sliceable and dim not in used_dims and dim not in filtered:
                    out.append(f"{label} by {_level_label(graph, dim)}")
                    break
            for (d, v), n in self.filters.most_common(3):
                if n >= 2 and d not in filtered and d in sliceable:
                    out.append(f"{label} in {v}")
                    break
            if drivers:
                out.append(f"Compare {label} and {_label(graph, drivers[0])} by month")
        for m, _ in self.metrics.most_common(3):
            mid = f"metric:{m}"
            if mid in loaded:
                out.append(f"{_label(graph, mid)} by month")
        out += STARTERS
        seen, final = set(), []
        for q in out:
            key = q.lower()
            if key in seen or (last is not None and key == last.question.lower()):
                continue
            seen.add(key)
            if _routes(graph, q, loaded):
                final.append(q)
            if len(final) == limit:
                break
        return final


# ---------------------------------------------------------------- helpers
def _label(graph, metric_id: str) -> str:
    """Readable name for a metric: its BDP term when short, else its shortest synonym."""
    bdp = graph.nodes[metric_id].get("bdp_term", "")
    if bdp and "(" not in bdp and len(bdp.split()) <= 4:
        return bdp
    words = []
    for e in graph.into(metric_id, "means"):
        term = graph.nodes[e["src"]]
        for a in term.get("aliases", [term["name"]]):
            if "(" not in a and "_" not in a:
                words.append(a)
    if not words:
        return graph.nodes[metric_id]["name"].split(".", 1)[1].replace("_", " ")
    words.sort(key=lambda w: (len(w.split()) > 3, len(w)))
    short = [w for w in words if len(w) >= 3] or words
    return short[0]


def _level_label(graph, dim: str) -> str:
    node = graph.nodes.get(f"level:{dim}", {})
    return (node.get("label") or dim.split(".")[1]).lower().replace("fiscal ", "")


def _sliceable(graph, metric_id: str) -> set:
    out = set()
    concept = graph.concept_of(metric_id)
    for en, link in graph.links(concept).items():
        start = graph.level_index(en, link["level"])
        for n in graph.nodes.values():
            if n["type"] == "level" and n["entity"] == en and n["index"] >= start:
                out.add(f"{en}.{n['level']}")
    return out


def _routes(graph, question: str, loaded: set) -> bool:
    m = graph.match(question)
    for _, t in m.terms:
        opts, ask = graph.meanings(t)
        if ask is None and any(o in loaded for o in opts):
            return True
    return False


# ---------------------------------------------------------------- storage
class ProfileStore:
    """Question history in a table (semantic_registry.app_events); in memory if it can't write."""

    COLUMNS = ["user_id", "ts", "question", "status", "domains", "metrics", "group_by", "filters", "choices"]

    def __init__(self, runner, names):
        self.runner, self.names = runner, names
        self.table = names.physical("registry.app_events")
        self.memory: list[Event] = []
        self.persistent = True
        self.error = ""
        try:
            # notebook 06 pre-creates the table, so the app only needs SELECT + MODIFY on it
            if not self.runner.table_exists(self.table):
                cols = ", ".join(f"{c} STRING" for c in self.COLUMNS)
                self.runner.execute(f"CREATE TABLE IF NOT EXISTS {self.table} ({cols})")
        except Exception as e:  # no CREATE/MODIFY privilege: keep working, just not across restarts
            self.persistent, self.error = False, f"{type(e).__name__}: {e}"[:300]

    def record(self, event: Event) -> None:
        if not self.persistent:
            self.memory.append(event)
            return
        r = event.row()
        vals = ", ".join(_lit(r[c]) for c in self.COLUMNS)
        try:
            self.runner.execute(f"INSERT INTO {self.table} VALUES ({vals})")
        except Exception as e:
            self.persistent, self.error = False, f"{type(e).__name__}: {e}"[:300]
            self.memory.append(event)

    def events(self, user: str) -> list[Event]:
        if not self.persistent:
            return [e for e in self.memory if e.user == user]
        rows = self.runner.query(f"SELECT * FROM {self.table} WHERE user_id = {_lit(user)} "
                                 f"ORDER BY ts DESC LIMIT {HISTORY * 2}")
        return [Event.from_row(r) for r in rows]

    def profile(self, user: str) -> Profile:
        return Profile(user, self.events(user))

    def remember(self, user: str, term: str, metric: str) -> None:
        self.record(Event(user=user, ts=_now(), question="", status="remember", choices={term: metric}))

    def reset(self, user: str) -> None:
        self.memory = [e for e in self.memory if e.user != user]
        if self.persistent:
            self.runner.execute(f"DELETE FROM {self.table} WHERE user_id = {_lit(user)}")


def _lit(v) -> str:
    return "NULL" if v is None else "'" + str(v).replace("\\", "\\\\").replace("'", "''") + "'"
