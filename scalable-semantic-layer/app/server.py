"""Semantic Layer Assistant: a chat app over the 11-step workflow. Standard library only (+ pyyaml).

Users go straight to chat. Nothing is asked up front: the profile is learned from their questions.

Run it
  locally on demo data (SQLite):        python app/server.py --local            -> http://localhost:8000
  locally against your workspace:       DATABRICKS_HOST=... DATABRICKS_TOKEN=... WAREHOUSE_ID=... python app/server.py
  as a Databricks App:                  started by app.yaml; WAREHOUSE_ID comes from the sql-warehouse resource

Environment
  WAREHOUSE_ID     SQL warehouse to query (Databricks mode)
  DOMAIN_DIRS      package folders to load, default "domains" (use "domains,domains_incoming" after notebook 04)
  USE_USER_TOKEN   "1" to run queries as the signed-in user (needs user authorization enabled for the app)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from semantic_layer import SqliteRunner, TableNames, load_model                 # noqa: E402
from semantic_layer.knowledge_graph import KnowledgeGraph, build_graph            # noqa: E402
from semantic_layer.ontology import Ontology                                      # noqa: E402
from semantic_layer.profile import Event, ProfileStore, _label, _level_label     # noqa: E402
from semantic_layer.runtime import WarehouseRunner                                # noqa: E402
from semantic_layer.taxonomy import Taxonomy                                      # noqa: E402
from semantic_layer.workflow import STEP_NAMES, Workflow                          # noqa: E402

STATIC = Path(__file__).resolve().parent / "static"
MAX_ROWS = 500


class App:
    def __init__(self, local: bool, db_path: str = "", domain_dirs: str = ""):
        dirs = [ROOT / d.strip() for d in (domain_dirs or os.environ.get("DOMAIN_DIRS", "domains")).split(",") if d.strip()]
        self.model = load_model(ROOT, dirs)
        self.local = local
        self.notes: list[str] = []
        if local:
            self.names = TableNames(self.model.platform, "sqlite")
            fresh = not db_path or not Path(db_path).exists()
            self.runner = SqliteRunner(db_path or ":memory:", check_same_thread=False)
            if fresh:
                self._load_demo(dirs)
            self.warehouse = "local SQLite demo"
        else:
            self.names = TableNames(self.model.platform, "databricks")
            wid = os.environ.get("WAREHOUSE_ID", "")
            if not wid:
                raise SystemExit("WAREHOUSE_ID is not set (add the sql-warehouse resource to the app)")
            self.runner = WarehouseRunner(wid)
            self.warehouse = wid
        try:
            self.graph = KnowledgeGraph.load(self.runner, self.names)
            self.graph_source = "published tables (semantic_registry.kg_nodes / kg_edges)"
        except Exception as e:
            self.notes.append(f"Published knowledge graph not found ({type(e).__name__}); built it from the YAML. "
                              "Run the deploy job (notebook 02) to publish it.")
            self.graph = build_graph(self.model, self.runner, self.names)
            self.graph_source = "built from YAML at start-up"
        self.store = ProfileStore(self.runner, self.names)
        if not self.store.persistent:
            self.notes.append("Can't write semantic_registry.app_events, so learning lasts until the app restarts. "
                              f"({self.store.error})")
        self.workflow = Workflow(self.model, self.runner, self.names, graph=self.graph)
        self.taxonomy = Taxonomy(self.model)
        self.lock = threading.Lock()

    def _load_demo(self, dirs) -> None:
        from demo_data import generator as g
        from semantic_layer.pipeline import deploy
        g.load(self.runner, self.names, g.core_tables())
        if any(d.name == "domains_incoming" for d in dirs):
            g.load(self.runner, self.names, g.manufacturing_tables())
        rep = deploy(self.model, self.runner, self.names)
        if not rep.ok:
            self.notes.append(f"Demo deploy reported {len(rep.errors)} errors, {len(rep.golden_failures)} golden failures")

    # ------------------------------------------------------------------ api
    def workflow_for(self, user_token: str) -> Workflow:
        """On-behalf-of-user: run the SQL as the signed-in user so their Unity Catalog grants apply."""
        if self.local or not user_token or os.environ.get("USE_USER_TOKEN") != "1":
            return self.workflow
        runner = WarehouseRunner(self.warehouse, token=user_token)
        return Workflow(self.model, runner, self.names, graph=self.graph)

    def ask(self, user: str, body: dict, user_token: str = "") -> dict:
        question = (body.get("question") or "").strip()[:500]
        if not question:
            return {"error": "Type a question first."}
        choices = {k: v for k, v in (body.get("choices") or {}).items() if isinstance(v, str)}
        t0 = time.time()
        with self.lock:
            if body.get("remember"):
                for term, metric in choices.items():
                    self.store.remember(user, term, metric)
            profile = self.store.profile(user)
        if self.local:      # SQLite connections are not safe to share across threads
            with self.lock:
                ans = self.workflow.answer(question, choices or None, profile=profile)
        else:
            ans = self.workflow_for(user_token).answer(question, choices or None, profile=profile)
        with self.lock:
            self.store.record(Event.from_answer(user, ans))
            profile = self.store.profile(user)
        return self._answer_json(ans, profile, int((time.time() - t0) * 1000))

    def _answer_json(self, ans, profile, elapsed_ms: int) -> dict:
        units, dims, domains = {}, [], []
        if ans.compiled is not None:
            dims = [d.alias for d in ans.compiled.dims]
            for m, col in zip(ans.compiled.metrics, ans.columns[len(dims):]):
                units[col] = m.unit
            domains = list(dict.fromkeys(l.domain for l in ans.compiled.legs))
        labels = {}
        if ans.compiled is not None:
            for d in ans.compiled.dims:
                labels[d.alias] = _level_label(self.graph, str(d)).capitalize()
            for m, col in zip(ans.compiled.metrics, ans.columns[len(dims):]):
                labels[col] = _label(self.graph, f"metric:{m.qualified}")
        current = [[str(f.dim), f.value] for f in ans.compiled.filters] if ans.compiled is not None else []
        return {
            "status": ans.status, "question": ans.question, "text": ans.text,
            "columns": ans.columns, "labels": labels, "units": units, "dims": dims,
            "rows": ans.rows[:MAX_ROWS], "truncated": len(ans.rows) > MAX_ROWS,
            "caveats": list(dict.fromkeys(ans.caveats)), "definitions": ans.definitions,
            "clarify": ans.clarify, "refusal": ans.refusal, "personalised": ans.personalised,
            "note": (ans.plan or {}).get("note", ""), "domains": domains,
            "filters": [{"dim": d, "value": v} for d, v in current],
            "steps": [{"no": s.no, "name": STEP_NAMES[s.no], "status": s.status, "detail": s.detail} for s in ans.steps],
            "sql": ans.compiled.sql if ans.compiled is not None else "",
            "suggestions": profile.suggestions(self.graph, self.workflow.loaded, ans),
            "chips": profile.filter_chips(current) if ans.status == "answered" else [],
            "elapsed_ms": elapsed_ms,
        }

    def profile(self, user: str) -> dict:
        with self.lock:
            p = self.store.profile(user)
        out = p.summary(self.graph)
        for g in out["groupings"]:
            g["label"] = _level_label(self.graph, g["dim"])
        out["usual_grouping_label"] = _level_label(self.graph, out["usual_grouping"]) if out["usual_grouping"] else None
        out["suggestions"] = p.suggestions(self.graph, self.workflow.loaded, None, limit=5)
        out["storage"] = "saved across sessions" if self.store.persistent else "this session only"
        return out

    def reset(self, user: str) -> dict:
        with self.lock:
            self.store.reset(user)
        return {"ok": True}

    def lookup(self, q: str) -> dict:
        q = q.strip()[:120]
        g = self.graph
        m = g.match(q)
        results = []
        for words, tid in m.terms:
            options, ask = g.meanings(tid)
            options = [o for o in options if o in self.workflow.loaded]
            for mid in options:
                d = self.taxonomy.describe(mid.split(":", 1)[1])
                results.append({
                    "kind": "metric", "matched": words, "ambiguous": bool(ask) and len(options) > 1,
                    "question": ask or "", "metric": d["metric"], "label": _label(g, mid),
                    "bdp_term": d.get("bdp_term", ""), "bdp_status": d.get("bdp_status", ""),
                    "definition": d.get("bdp_definition") or d["description"], "formula": d["formula"],
                    "unit": d["unit"], "path": d["taxonomy_path"], "owner": d["owner"], "synonyms": d["synonyms"],
                    "sliceable_by": [{"dim": s, "label": _level_label(g, s)} for s in d["can_be_sliced_by"]],
                    "drivers": [{"metric": x.split(":", 1)[1], "label": _label(g, x)} for x in g.drivers(mid)
                                if x in self.workflow.loaded],
                })
        for words, mid in m.members:
            node = g.nodes[mid]
            parents, cur = [], mid
            for _ in range(6):
                up = g.out(cur, "part_of")
                if not up:
                    break
                cur = up[0]["dst"]
                parents.append(g.nodes[cur]["name"])
            children = [g.nodes[e["src"]]["name"] for e in g.into(mid, "part_of")][:20]
            results.append({"kind": "member", "matched": words, "value": node["name"],
                            "dim": f"{node['entity']}.{node['level']}", "level": _level_label(g, f"{node['entity']}.{node['level']}"),
                            "parents": parents, "children": children})
        if not results:
            ql = q.lower()
            near = sorted({_label(g, mid) for mid in self.workflow.loaded
                           if ql and (ql in g.nodes[mid]["name"].lower() or ql in (g.nodes[mid].get("bdp_term") or "").lower())})
            return {"results": [], "near": near[:8]}
        return {"results": results}

    def linkage(self) -> dict:
        rows = Ontology(self.model).linkage_rows()
        return {"rows": [{"a": r["domain_a"], "b": r["domain_b"], "shared": r["shared"], "linkable": r["linkable"]}
                         for r in rows]}

    def status(self, user: str) -> dict:
        return {"mode": "local" if self.local else "databricks", "warehouse": self.warehouse,
                "catalog": self.model.platform.get("catalog"), "schemas": self.model.platform.get("schemas"),
                "user": user, "graph": self.graph.stats(), "graph_source": self.graph_source,
                "domains": sorted(self.model.packages), "metrics": len(self.model.metrics()),
                "bdp_terms": len(self.model.bdp.terms), "profile_storage": "table" if self.store.persistent else "memory",
                "notes": self.notes}


# ---------------------------------------------------------------------- http
def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "SemanticLayerAssistant/1.0"

        def log_message(self, fmt, *args):  # quieter logs
            sys.stderr.write("%s %s\n" % (self.command, self.path))

        def _user(self) -> str:
            return (self.headers.get("X-Forwarded-Email") or self.headers.get("X-Forwarded-Preferred-Username")
                    or os.environ.get("LOCAL_USER", "local-user"))

        def _send(self, code: int, payload, ctype: str = "application/json") -> None:
            body = payload if isinstance(payload, bytes) else json.dumps(payload, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 100_000:
                raise ValueError("request too large")
            return json.loads(self.rfile.read(n).decode() or "{}") if n else {}

        def _route(self, method: str):
            url = urlparse(self.path)
            user = self._user()
            try:
                if method == "GET" and url.path in ("/", "/index.html"):
                    return self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
                if method == "GET" and url.path == "/api/status":
                    return self._send(200, app.status(user))
                if method == "GET" and url.path == "/api/profile":
                    return self._send(200, app.profile(user))
                if method == "POST" and url.path == "/api/profile/reset":
                    return self._send(200, app.reset(user))
                if method == "GET" and url.path == "/api/lookup":
                    return self._send(200, app.lookup(parse_qs(url.query).get("q", [""])[0]))
                if method == "GET" and url.path == "/api/linkage":
                    return self._send(200, app.linkage())
                if method == "POST" and url.path == "/api/ask":
                    return self._send(200, app.ask(user, self._body(), self.headers.get("X-Forwarded-Access-Token", "")))
                return self._send(404, {"error": "not found"})
            except Exception as e:
                traceback.print_exc()
                return self._send(500, {"error": f"{type(e).__name__}: {e}"[:600]})

        def do_GET(self):
            self._route("GET")

        def do_POST(self):
            self._route("POST")

    return Handler


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="Semantic Layer Assistant")
    ap.add_argument("--local", action="store_true", help="run on the demo data in SQLite")
    ap.add_argument("--db", default="", help="SQLite file to reuse between runs (local mode)")
    ap.add_argument("--domains", default="", help="package folders, e.g. domains,domains_incoming")
    ap.add_argument("--port", type=int, default=int(os.environ.get("DATABRICKS_APP_PORT", "8000")))
    args = ap.parse_args(argv)
    local = args.local or not os.environ.get("WAREHOUSE_ID")
    app = App(local=local, db_path=args.db, domain_dirs=args.domains)
    host = "0.0.0.0" if os.environ.get("DATABRICKS_APP_PORT") else "127.0.0.1"
    print(f"Semantic Layer Assistant on http://{host}:{args.port}  ({'local demo' if local else 'Databricks'})")
    for n in app.notes:
        print("note:", n)
    ThreadingHTTPServer((host, args.port), make_handler(app)).serve_forever()


if __name__ == "__main__":
    main()
