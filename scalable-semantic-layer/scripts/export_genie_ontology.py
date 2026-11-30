"""Export the semantic layer's governed meaning as Genie Ontology "modeled knowledge".

Genie Ontology (Databricks, GA Nov 2026) treats Pages, Domains, certified Metric Views and curated
Genie Agents as authoritative context. This script turns what we already govern into those inputs,
so Genie and our workflow read ONE set of definitions:

  BDP certified terms   -> one Page per metric (definition, formula, synonyms, steward, status)
  BDP ambiguous words   -> one Page per word that says "ask: it means X or Y"
  domain packages       -> one Domain page each (what it owns, its metric views, business rules)
  ontology relations    -> one "How domains connect" page (shared keys and levels per pair)
  generated metric views-> listed per Domain, to certify in Unity Catalog

Output: genie_ontology/ (Markdown, one file per Page) + IMPORT.md with the Genie Code prompt.
Pages can be bulk-imported with Genie Code ("Bulk import Pages") or synced through the Pages API.

  python scripts/export_genie_ontology.py --include-incoming
"""
from __future__ import annotations

import argparse
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from semantic_layer import load_model  # noqa: E402
from semantic_layer.ontology import Ontology  # noqa: E402


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def formula(model, m) -> str:
    if m.kind == "measure":
        return f"`{m.expr}`"
    expr = f"{m.numerator} / {m.denominator}"
    return f"`1 - ({expr})`" if m.one_minus else f"`{expr}`"


def metric_view(m) -> str:
    return f"semantic.mv_{m.domain}_{m.concept.lower()}"


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--include-incoming", action="store_true")
    ap.add_argument("--out", default=str(ROOT / "genie_ontology"))
    args = ap.parse_args(argv)
    dirs = [ROOT / "domains"] + ([ROOT / "domains_incoming"] if args.include_incoming else [])
    model = load_model(ROOT, dirs)
    catalog = model.platform.get("catalog", "main")
    out = Path(args.out)
    if out.exists():
        shutil.rmtree(out)
    (out / "pages").mkdir(parents=True)

    metrics = {m.qualified: m for m in model.metrics()}
    pages = 0

    # one Page per certified metric
    for q, m in sorted(metrics.items()):
        t = model.bdp.for_metric(q)
        if t is None:
            continue
        drivers = [metrics[d] for d in m.drivers if d in metrics]
        lines = [
            f"# {t.term}",
            "",
            f"**Definition (BDP, {t.status}):** {t.definition}",
            "",
            f"- **Domain:** {m.domain.replace('_', ' ')}",
            f"- **Formula:** {formula(model, m)}",
            f"- **Metric view:** `{catalog}.{metric_view(m)}` (metric `{m.name}`)",
            f"- **Also called:** {', '.join(m.synonyms) or '-'}",
            f"- **Unit:** {m.unit or '-'}",
            f"- **Steward:** {t.steward or m.domain}",
        ]
        if getattr(m, "additivity", "") == "semi_additive":
            lines.append(f"- **Rule:** snapshot measure; over time take the {m.time_agg} value, never a sum.")
        if m.kind == "derived":
            lines.append("- **Rule:** a ratio; recompute from its parts at every level, never average it.")
        if drivers:
            lines.append("- **Driven by:** " + ", ".join(
                f"{(model.bdp.for_metric(d.qualified) or t).term} ({d.domain.replace('_', ' ')})" for d in drivers))
        (out / "pages" / f"{slug(t.term)}.md").write_text("\n".join(lines) + "\n")
        pages += 1

    # one Page per ambiguous word
    for a in model.bdp.ambiguous.values():
        opts = [model.bdp.for_metric(c) for c in a.candidates]
        lines = [f"# {a.term} (ambiguous)", "",
                 f"BDP marks **{a.term}** as ambiguous. Do not guess: ask the user.", "",
                 f"**Question to ask:** {a.question}", "", "**Meanings:**"]
        lines += [f"- **{o.term}**: {o.definition}" for o in opts if o]
        (out / "pages" / f"ambiguous-{slug(a.term)}.md").write_text("\n".join(lines) + "\n")
        pages += 1

    # one Domain page per package
    for name, p in sorted(model.packages.items()):
        views = sorted({metric_view(m) for m in metrics.values() if m.domain == name})
        lines = [f"# Domain: {name.replace('_', ' ')}", "", p.description.strip(), "",
                 f"- **Owner:** {p.owner}", f"- **Status:** {p.status}",
                 "- **Metric views to certify:** " + ", ".join(f"`{catalog}.{v}`" for v in views),
                 "- **Metrics:** " + ", ".join(sorted(
                     (model.bdp.for_metric(q).term if model.bdp.for_metric(q) else q)
                     for q, m in metrics.items() if m.domain == name))]
        if p.business_rules:
            lines += ["", "**Business rules:**"] + [f"- {r}" for r in p.business_rules]
        (out / "pages" / f"domain-{slug(name)}.md").write_text("\n".join(lines) + "\n")
        pages += 1

    # how domains connect
    rows = Ontology(model).linkage_rows()
    lines = ["# How supply chain domains connect", "",
             "Domains combine only through shared things (product, location, customer, channel, date), "
             "at the coarsest level both share. Aggregate each domain first, then join the results: "
             "never join one domain's fact table to another's.", "",
             "| Domain A | Domain B | Shared keys (finest common level) | Can combine |",
             "| --- | --- | --- | --- |"]
    lines += [f"| {r['domain_a'].replace('_', ' ')} | {r['domain_b'].replace('_', ' ')} | {r['shared']} | {r['linkable']} |"
              for r in rows]
    (out / "pages" / "how-domains-connect.md").write_text("\n".join(lines) + "\n")
    pages += 1

    (out / "IMPORT.md").write_text(IMPORT.format(n=pages, catalog=catalog))
    print(f"wrote {pages} pages to {out}")


IMPORT = """# Load this into Genie Ontology

{n} Pages were generated from BDP and the domain packages. Re-run the export after every change
(CI can do it), so Genie Ontology and the semantic layer never disagree.

1. **Domains.** Create one Domain per `domain-*.md` page (Catalog -> Domains), and put that
   domain's tables and metric views in it.
2. **Pages.** Upload the `pages/` folder to a workspace folder, open Genie Code and use the
   "Bulk import Pages" prompt, for example:

   > Bulk import every Markdown file in this folder as Genie Ontology Pages. Put each metric page
   > in the domain named on its "Domain:" line, domain-*.md pages at the top of their domain, and
   > how-domains-connect.md and ambiguous-*.md at the root.

   Or sync them with the Pages public API from your BDP pipeline.
3. **Certify** the metric views listed on each domain page in `{catalog}.semantic`, and mark any
   older copies as deprecated, so OntoRank prefers the certified definitions.
4. **Genie Agents.** One Genie Agent per domain on that domain's metric views (at most 5 tables each).
5. **Check.** Ask Genie "What is OTD?" and "What does on-time delivery mean?": the answer should
   cite the Page, and the second should ask which meaning you want.
"""

if __name__ == "__main__":
    main()
