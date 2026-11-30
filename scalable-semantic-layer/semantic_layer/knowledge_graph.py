"""KNOWLEDGE GRAPH: the taxonomy and the ontology as ONE graph.

CI compiles it from three sources and publishes it as two tables, kg_nodes and kg_edges:
  * the domain packages (the semantic model YAMLs): metrics, synonyms, relations, drivers
  * the conformed-entity taxonomy (config/taxonomy) plus the members found in the dimension tables
  * the BDP export (config/bdp): certified terms and the words BDP knows are ambiguous

Nobody edits the graph by hand. At question time the workflow reads it for
  step 2, route selection   which words are certified metrics, and which domains own them
  step 3, ontology check     which drivers matter, and whether the domains connect

Node ids                                   Edge types
  domain:<name>                              TAXONOMY  term -means-> metric        (one meaning)
  metric:<domain.metric>                               term -may_mean-> metric     (ambiguous: ask)
  term:<normalised words>                              metric -in_domain-> domain
  entity:<name>                                        entity -has_level-> level
  level:<entity.level>                                 level -rolls_up_to-> level
  member:<entity.level:value>                          member -in_level-> level
  concept:<name>                                       member -part_of-> member
                                             ONTOLOGY  metric -measures-> concept
                                                       metric -driven_by-> metric
                                                       concept -<relation>-> concept   (carries join keys)
                                                       concept -is_a-> concept
                                                       concept -represents-> entity
"""
from __future__ import annotations

import json
import re
from collections import deque
from dataclasses import dataclass, field
from typing import Optional

from .loader import norm_term
from .model import DerivedMetric, SemanticModel

MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september",
          "october", "november", "december"]
GROUPING_WORDS = {"by", "per", "each", "across", "wise", "split", "breakdown"}
PERIOD_GROUPING = {"daily": "day", "weekly": "fiscal_week", "monthly": "fiscal_month",
                   "quarterly": "fiscal_quarter", "yearly": "fiscal_year", "trend": "fiscal_month"}
CAUSAL_WORDS = {"why", "cause", "caused", "causes", "drop", "dropped", "fall", "fell", "decline",
                "declined", "driver", "drivers", "impact", "impacted", "reason", "explain", "worse"}
LEVEL_ALIASES = {                     # extra words people use for a level, beyond its name and label
    "location.location": ["site", "dc", "warehouse", "plant", "location"],
    "calendar.fiscal_month": ["month"], "calendar.fiscal_week": ["week"],
    "calendar.fiscal_quarter": ["quarter"], "calendar.fiscal_year": ["year"],
    "product.product_family": ["family"], "carrier.transport_mode": ["mode"],
}
MAX_MEMBERS_PER_LEVEL = 120            # very fine levels (e.g. 183 days) get no member nodes


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower().replace("_", " "))


@dataclass
class Match:
    """What route selection found in a question."""
    terms: list[tuple[str, str]] = field(default_factory=list)      # (words in question, term node id)
    members: list[tuple[str, str]] = field(default_factory=list)    # (words, member node id)
    group_levels: list[str] = field(default_factory=list)           # level node ids to group by
    causal: bool = False


class KnowledgeGraph:
    def __init__(self, nodes: dict[str, dict], edges: list[dict]):
        self.nodes = nodes                      # id -> {"type", "name", **props}
        self.edges = edges                      # {"src", "type", "dst", **props}
        self._out: dict[str, list[dict]] = {}
        self._in: dict[str, list[dict]] = {}
        for e in edges:
            self._out.setdefault(e["src"], []).append(e)
            self._in.setdefault(e["dst"], []).append(e)
        self._alias: dict[tuple[str, ...], list[str]] = {}
        for nid, n in nodes.items():
            for a in n.get("aliases", []):
                key = tuple(_tokens(a))
                if key:
                    self._alias.setdefault(key, []).append(nid)
        self._max_alias = max((len(k) for k in self._alias), default=1)

    # ------------------------------------------------------------------ basics
    def out(self, nid: str, etype: Optional[str] = None) -> list[dict]:
        return [e for e in self._out.get(nid, []) if etype is None or e["type"] == etype]

    def into(self, nid: str, etype: Optional[str] = None) -> list[dict]:
        return [e for e in self._in.get(nid, []) if etype is None or e["type"] == etype]

    def stats(self) -> dict:
        kinds: dict[str, int] = {}
        for n in self.nodes.values():
            kinds[n["type"]] = kinds.get(n["type"], 0) + 1
        return {"nodes": len(self.nodes), "edges": len(self.edges), **kinds}

    # ----------------------------------------------------- step 2: route selection
    def match(self, question: str) -> Match:
        """Longest-match scan of the question against every term, member and level alias."""
        toks = _tokens(question)
        m = Match(causal=bool(CAUSAL_WORDS & set(toks)))
        i = 0
        while i < len(toks):
            hit = None
            for n in range(min(self._max_alias, len(toks) - i), 0, -1):
                ids = self._alias.get(tuple(toks[i:i + n]))
                if ids:
                    hit = (n, ids)
                    break
            if hit is None:
                if toks[i] in PERIOD_GROUPING:
                    lv = f"level:calendar.{PERIOD_GROUPING[toks[i]]}"
                    if lv in self.nodes and lv not in m.group_levels:
                        m.group_levels.append(lv)
                i += 1
                continue
            n, ids = hit
            words = " ".join(toks[i:i + n])
            kinds = {self.nodes[x]["type"]: x for x in ids}
            if "term" in kinds:                                   # a metric word wins
                m.terms.append((words, kinds["term"]))
            elif "member" in kinds:
                m.members.append((words, kinds["member"]))
            elif "level" in kinds:
                before = set(toks[max(0, i - 2):i])
                after = toks[i + n] if i + n < len(toks) else ""
                if before & GROUPING_WORDS or after == "wise":
                    if kinds["level"] not in m.group_levels:
                        m.group_levels.append(kinds["level"])
            i += n
        return m

    def meanings(self, term_id: str) -> tuple[list[str], Optional[str]]:
        """Metrics a term means. A second value means BDP says the word is ambiguous: ask the user."""
        sure = [e["dst"] for e in self.out(term_id, "means") if e["dst"] in self.nodes]
        maybe = [e for e in self.out(term_id, "may_mean") if e["dst"] in self.nodes]
        if len(maybe) > 1:
            return [e["dst"] for e in maybe], maybe[0].get("question", "")
        return sure + [e["dst"] for e in maybe], None

    def metric(self, metric_id: str) -> dict:
        return self.nodes[metric_id]

    def domain_of(self, metric_id: str) -> str:
        return self.nodes[metric_id]["domain"]

    # ------------------------------------------------------ step 3: ontology check
    def drivers(self, metric_id: str) -> list[str]:
        return [e["dst"] for e in self.out(metric_id, "driven_by") if e["dst"] in self.nodes]

    def concept_of(self, metric_id: str) -> str:
        return self.out(metric_id, "measures")[0]["dst"]

    def links(self, concept_id: str) -> dict[str, dict]:
        """entity -> {level, via, rel} for every joinable relation of a fact concept."""
        out = {}
        for e in self.out(concept_id):
            if e.get("joinable") and e.get("entity"):
                out[e["entity"]] = {"level": e.get("level"), "via": e["dst"].split(":", 1)[1], "rel": e["type"]}
        return out

    def level_index(self, entity: str, level: str) -> int:
        return self.nodes[f"level:{entity}.{level}"]["index"]

    def is_conformed(self, entity: str) -> bool:
        return bool(self.nodes[f"entity:{entity}"].get("conformed"))

    def shared_grain(self, concept_ids: list[str]) -> dict[str, str]:
        """Conformed entities every concept links to, at the finest level all of them support."""
        if not concept_ids:
            return {}
        maps = [self.links(c) for c in concept_ids]
        common = set(maps[0])
        for mp in maps[1:]:
            common &= set(mp)
        out = {}
        for en in sorted(common):
            if len(concept_ids) > 1 and not self.is_conformed(en):
                continue
            idx = max(self.level_index(en, mp[en]["level"]) for mp in maps)
            out[en] = next(n["level"] for n in self.nodes.values()
                           if n["type"] == "level" and n["entity"] == en and n["index"] == idx)
        return out

    def reaches(self, concept_id: str, entity: str, level: str) -> bool:
        link = self.links(concept_id).get(entity)
        return bool(link) and self.level_index(entity, level) >= self.level_index(entity, link["level"])

    def path(self, a: str, b: str) -> Optional[list[str]]:
        """Shortest relationship path between two concepts, as readable steps."""
        start, goal = f"concept:{a}", f"concept:{b}"
        seen, q = {start}, deque([(start, [])])
        while q:
            node, steps = q.popleft()
            if node == goal:
                return steps
            for e, nxt in [(e, e["dst"]) for e in self._out.get(node, [])] + [(e, e["src"]) for e in self._in.get(node, [])]:
                if not nxt.startswith("concept:") or nxt in seen:
                    continue
                seen.add(nxt)
                label = f"{e['src'].split(':', 1)[1]} -{e['type']}-> {e['dst'].split(':', 1)[1]}"
                q.append((nxt, steps + [label]))
        return None

    # ------------------------------------------------------------- persistence
    def rows(self) -> tuple[list[dict], list[dict]]:
        nodes = [{"node_id": nid, "node_type": n["type"], "name": n["name"],
                  "props": json.dumps({k: v for k, v in n.items() if k not in ("type", "name")}, sort_keys=True)}
                 for nid, n in self.nodes.items()]
        edges = [{"src": e["src"], "edge_type": e["type"], "dst": e["dst"],
                  "props": json.dumps({k: v for k, v in e.items() if k not in ("src", "type", "dst")}, sort_keys=True)}
                 for e in self.edges]
        return nodes, edges

    @classmethod
    def from_rows(cls, node_rows: list[dict], edge_rows: list[dict]) -> "KnowledgeGraph":
        """Rebuild the graph from the published kg_nodes / kg_edges tables."""
        nodes = {r["node_id"]: {"type": r["node_type"], "name": r["name"], **json.loads(r["props"] or "{}")}
                 for r in node_rows}
        edges = [{"src": r["src"], "type": r["edge_type"], "dst": r["dst"], **json.loads(r["props"] or "{}")}
                 for r in edge_rows]
        return cls(nodes, edges)

    @classmethod
    def load(cls, runner, names) -> "KnowledgeGraph":
        nodes = runner.query(f"SELECT * FROM {names.physical('registry.kg_nodes')}")
        edges = runner.query(f"SELECT * FROM {names.physical('registry.kg_edges')}")
        return cls.from_rows(nodes, edges)


# ---------------------------------------------------------------------- build
def build_graph(model: SemanticModel, runner=None, names=None) -> KnowledgeGraph:
    """Compile packages + taxonomy + BDP (+ dimension members when a runner is given)."""
    nodes: dict[str, dict] = {}
    edges: list[dict] = []

    def node(nid, ntype, name, **props):
        if nid not in nodes:
            nodes[nid] = {"type": ntype, "name": name, **props}
        else:
            for k, v in props.items():
                if k == "aliases":
                    nodes[nid]["aliases"] = sorted(set(nodes[nid].get("aliases", [])) | set(v))
                else:
                    nodes[nid].setdefault(k, v)
        return nid

    def edge(src, etype, dst, **props):
        edges.append({"src": src, "type": etype, "dst": dst, **props})

    # domains, metrics, terms (taxonomy)
    for p in model.packages.values():
        node(f"domain:{p.name}", "domain", p.name, group=p.group, status=p.status, owner=p.owner)
    for m in model.metrics():
        bdp = model.bdp.for_metric(m.qualified)
        mid = node(f"metric:{m.qualified}", "metric", m.qualified, domain=m.domain, concept=m.concept,
                   unit=m.unit, category=m.category, kind=m.kind, package_status=m.status,
                   bdp_status=bdp.status if bdp else "not_in_bdp",
                   bdp_term=bdp.term if bdp else "", definition=(bdp.definition if bdp else m.description),
                   additivity=getattr(m, "additivity", "derived"))
        edge(mid, "in_domain", f"domain:{m.domain}")
        edge(mid, "measures", f"concept:{m.concept}")
        words = {m.name, *m.synonyms} | ({bdp.term} if bdp else set())
        for w in words:
            tid = node(f"term:{norm_term(w)}", "term", norm_term(w), aliases=[w])
            edge(tid, "means", mid, source="bdp" if bdp and w == bdp.term else "package")
    for amb in model.bdp.ambiguous.values():
        tid = node(f"term:{norm_term(amb.term)}", "term", norm_term(amb.term), aliases=[amb.term])
        edges[:] = [e for e in edges if not (e["src"] == tid and e["type"] == "means")]
        for cand in amb.candidates:
            edge(tid, "may_mean", f"metric:{cand}", question=amb.question)
    for m in model.metrics():                                    # ontology: metric drivers
        for d in m.drivers:
            edge(f"metric:{m.qualified}", "driven_by", f"metric:{d}")

    # entities and levels (taxonomy)
    for e in model.entities.values():
        eid = node(f"entity:{e.name}", "entity", e.name, conformed=e.is_conformed,
                   owner_domain=e.owner_domain or "", table=e.table, key=e.key)
        for i, lv in enumerate(e.levels):
            lid = f"level:{e.name}.{lv.name}"
            aliases = {lv.name.replace("_", " "), lv.label.lower(), *LEVEL_ALIASES.get(f"{e.name}.{lv.name}", [])}
            if lv.name.startswith("fiscal_"):
                aliases.add(lv.name.replace("fiscal_", ""))
            node(lid, "level", f"{e.name}.{lv.name}", entity=e.name, level=lv.name, index=i,
                 column=lv.column, label=lv.label, aliases=sorted(aliases))
            edge(eid, "has_level", lid, index=i)
            if i + 1 < len(e.levels):
                edge(lid, "rolls_up_to", f"level:{e.name}.{e.levels[i + 1].name}")

    # concepts and their relations (ontology)
    for c in model.concepts.values():
        cid = node(f"concept:{c.name}", "concept", c.name, kind="subtype" if c.is_a else "entity",
                   domain=c.domain or "", condition=c.condition or "")
        if c.entity:
            edge(cid, "represents", f"entity:{c.entity}")
        if c.is_a:
            edge(cid, "is_a", f"concept:{c.is_a}")
    for fc in model.fact_concepts().values():
        cid = node(f"concept:{fc.name}", "concept", fc.name, kind="fact", domain=fc.domain,
                   fact=fc.fact, grain=fc.grain)
        for r in fc.relations:
            edge(cid, r.rel, f"concept:{r.to}", joinable=r.joinable, entity=r.entity or "",
                 key=r.key, level=r.level or "", crosswalk=r.crosswalk or {})

    # members found in the dimension tables (taxonomy), e.g. North -part_of-> India
    if runner is not None and names is not None:
        for e in model.entities.values():
            table = names.physical(e.table)
            if not runner.table_exists(table):
                continue
            cols = ", ".join(lv.column for lv in e.levels)
            rows = runner.query(f"SELECT DISTINCT {cols} FROM {table}")
            keep = [lv for lv in e.levels
                    if len({r[lv.column] for r in rows}) <= MAX_MEMBERS_PER_LEVEL]
            for r in rows:
                prev = None
                for lv in e.levels:
                    if lv not in keep:
                        prev = None
                        continue
                    val = str(r[lv.column])
                    mid = f"member:{e.name}.{lv.name}:{val}"
                    aliases = {val}
                    mm = re.fullmatch(r"(\d{4})-(\d{2})", val)
                    if mm:
                        month = MONTHS[int(mm.group(2)) - 1]
                        aliases |= {month, month[:3], f"{month} {mm.group(1)}", f"{month[:3]} {mm.group(1)}"}
                    if mid not in nodes:
                        node(mid, "member", val, entity=e.name, level=lv.name, value=r[lv.column],
                             aliases=sorted(aliases))
                        edge(mid, "in_level", f"level:{e.name}.{lv.name}")
                    if prev:
                        edge(prev, "part_of", mid)          # levels run finest -> coarsest
                    prev = mid
    unique, seen = [], set()
    for e in edges:
        k = (e["src"], e["type"], e["dst"])
        if k not in seen:
            seen.add(k)
            unique.append(e)
    return KnowledgeGraph(nodes, unique)
