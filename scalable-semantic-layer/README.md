# Scalable semantic layer for supply chain analytics (reference implementation)

A working demo of a metadata-driven semantic layer on Databricks with **taxonomy** and **ontology** layers
and a **deterministic query compiler**. A new domain is onboarded by adding one `package.yaml` folder:
no planner, agent, skill or SQL changes.

The demo ships five domains (orders, logistics, demand planning, supply planning, service) and proves
scalability by onboarding a sixth (manufacturing) that uses different product codes.

## The question workflow (11 steps)

Your existing primary path, with the knowledge graph added at steps 3 and 9 (and powering step 2):

```
 1  User question                      "Why did OTD drop in North in August?"
 2  Route selection                    taxonomy: words -> BDP-certified metrics -> domains   (asks if ambiguous)
 3  Ontology check            (new)    "why" -> driver metrics in other domains; do the domains connect?
 4  Semantic metadata + metric blocks  only the routed domains' blocks and business rules
 5  LLM plan                           {metrics, by, filters}  (pluggable; a rule-based stand-in ships)
 6  Local checker                      only registered metrics, levels and members; no SQL
 7  BDP-governed data engine           every metric must be in BDP; compiles one leg per domain
 8  Databricks execution               legs run on Unity Catalog (gold tables or metric views)
 9  Stitch                    (new)    legs joined on the shared keys from the ontology
10  Result checks                      gaps and out-of-range values become caveats
11  Rendered answer                    numbers, period, BDP definitions, domains combined, caveats
```

For a single-domain question steps 3 and 9 do nothing: it runs exactly like the current path.
Code: `semantic_layer/workflow.py`. Try it: `python -m semantic_layer.cli ask --db demo.db "Why did OTD drop in North in August?"`.

## The layers

```
BDP (Business Data Portal)   config/bdp/certified_terms.yaml   certified terms + metric definitions; ambiguous words
        │
Semantic model YAMLs         domains/<domain>/package.yaml     one per domain (your existing semantic models)
        │  CI: check terms against BDP and keys against the data, then compile
        ▼
Knowledge graph              semantic_registry.kg_nodes / kg_edges
   taxonomy: term -means-> metric, metric -in_domain-> domain, level -rolls_up_to-> level, member -part_of-> member
   ontology: metric -driven_by-> metric, concept -ships_from-> concept (with join keys), concept -is_a-> concept
        │  read at steps 2 and 3
        ▼
Metric layer + data          Unity Catalog: gold tables, generated metric views semantic.mv_<domain>_<concept>
```

| Your team's term | In this repo |
| --- | --- |
| BDP | `config/bdp/certified_terms.yaml` (export) → `semantic_registry.bdp_terms`; enforced by CI and step 7 |
| Semantic model YAML | `domains/<domain>/package.yaml` |
| Taxonomy + ontology (knowledge graph) | Compiled by `semantic_layer/knowledge_graph.py` → `kg_nodes`, `kg_edges` |
| Context Studio | Where packages are authored and reviewed (here: a Git folder + CI) |
| Relationship rules | `relations` in packages (each bound to a key and tested) |
| Business rules | `business_rules` in each package (behaviour only, never formulas) |
| Cookbook / RL data skill | The agent using `skills/core/SKILL.md` + `TOOL_SCHEMAS` |
| Metric layer | Generated Metric Views `semantic.mv_<domain>_<concept>` |

### What each semantic model YAML holds for the graph

| Section | Example | Feeds | Used at step |
| --- | --- | --- | --- |
| `synonyms` (per metric) | `OTD: [OTD, delivery performance]` | taxonomy | 2 |
| `relations` with `key` + `level` | `ships_from Warehouse via ship_from_location_id` | ontology, join keys | 3, 7, 9 |
| `drivers` (per metric) | `otd_pct` driven by `stock_to_safety_ratio`, `forecast_accuracy` … | ontology | 3 |
| `grain`, `additivity`, `time_agg` | forecast weekly; inventory = last day | validation | 6, 7 |
| hierarchies | `config/taxonomy/entities.yaml` (shared) or `local_entities` | taxonomy | 2 |

## Rules the design enforces

1. **The LLM never joins.** It picks registered metric and dimension names; the compiler decides tables, joins and SQL.
2. **Facts never join to facts.** Domains meet only through conformed entities (product, location, customer, channel, calendar).
3. **Drill-across.** Each fact is aggregated separately to the requested grain, then legs are joined on the grain keys. No fan-out.
4. **Every ontology edge is bound and tested.** Key match rate ≥ 98%, unique grain, 1:1 crosswalks, or the deploy fails.
5. **Refuse, don't guess.** Missing link, too-fine level, or a domain-only dimension used cross-domain → an error with a suggestion.
6. **Definitions live in one place.** Formulas are in measures; business rules containing formulas fail validation.
7. **BDP governs terms.** A metric without a BDP entry fails CI and is refused at step 7; a word BDP marks ambiguous
   ("on-time delivery", "demand", "volume") always triggers a clarifying question.

## Repo layout

```
config/
  platform.yaml              catalog, schemas, quality gates
  bdp/certified_terms.yaml   BDP export: certified terms, definitions, ambiguous words
  taxonomy/entities.yaml     conformed entities and their hierarchies (finest -> coarsest)
  ontology/core.yaml         core concepts incl. subtypes (Warehouse is_a Location)
domains/<domain>/package.yaml     live domain packages
domains_incoming/manufacturing/   a new domain waiting to be onboarded
semantic_layer/
  loader.py        YAML -> model (discovers every */package.yaml)
  taxonomy.py      term resolution, metric tree, hierarchy members, breakdowns
  ontology.py      concept graph, bound relations, paths, linkage matrix
  knowledge_graph.py  taxonomy + ontology compiled into one graph (kg_nodes / kg_edges)
  workflow.py      the 11-step question workflow
  planner.py       deterministic compiler: request -> drill-across SQL
  metric_views.py  generates Databricks Metric View DDL
  validate.py      static + data quality gate
  pipeline.py      validate -> generate -> publish registry -> golden questions
  agent_tools.py   the only interface the LLM gets, with tool schemas
  profile.py       learned user profile (no onboarding): meanings, usual breakdown, places, suggestions
  runtime.py       Spark, SQL warehouse (REST, for the app) and SQLite (local/CI) runners
app/server.py            chat app + API (standard library); app/static/index.html is the UI
app.yaml                 Databricks App definition (deployed by databricks.yml)
skills/core/SKILL.md     generic agent instructions
demo_data/generator.py   deterministic synthetic data with a planted North-region disruption
notebooks/00..06         Databricks notebooks (06 = grants for the chat app)
tests/                   guarantees: no fan-out, snapshot logic, ratios, refusals, validator, workflow
```

## Run it locally (2 minutes, no Databricks)

```bash
pip install -r requirements.txt
python scripts/run_local_demo.py            # full walkthrough incl. the workflow and onboarding manufacturing
python -m unittest discover -s tests -v     # 40 tests
python -m semantic_layer.cli --include-incoming local-deploy --db demo.db
python -m semantic_layer.cli --include-incoming ask --db demo.db "Why did OTD drop in North in August?"
python -m semantic_layer.cli ask --db demo.db "Show on-time delivery by region" --choose "on-time delivery=OTD vs promise"
python -m semantic_layer.cli describe OTD
python -m semantic_layer.cli plan '{"metrics":["OTD","forecast accuracy"],"by":["location.region"]}'
python -m semantic_layer.cli --include-incoming render-views   # Databricks Metric View DDL
```

## Chat app: ask straight away, no onboarding

Users open the app and type. Nobody fills in a persona, domain or region first: every question is evidence,
and the app learns from it (`semantic_layer/profile.py`, stored in `semantic_registry.app_events`).

| Learned from questions | Used how | Shown as |
| --- | --- | --- |
| Meaning chosen for an ambiguous BDP word | reused when the user ticked "remember", or chose it twice in a row | "'on time delivery' read as OTD vs promise (you asked me to remember this)" |
| Usual breakdown (≥3 questions and ≥50%) | added when a question has no breakdown | "grouped by fiscal month (your usual breakdown)" |
| Places they filter on | offered as a one-tap chip, **never applied silently** | "Only North" |
| Domains / metrics they ask about | follow-up suggestions that are checked to route | "Why did OTD change?", "OTD by month" |

The profile never changes a definition (BDP) or what data a user may see (Unity Catalog), and the
"What I've learned" tab shows everything it holds, with a reset button.

**Try it locally (no Databricks):**

```bash
python app/server.py --local --domains domains,domains_incoming      # http://127.0.0.1:8000
```

**Run it on Databricks:**

1. Deploy the bundle: `databricks bundle deploy -t prod` (CI does this on merge). It creates the app
   `semantic-layer-assistant` with the warehouse named "Serverless Starter Warehouse"
   (other name: `--var warehouse_id=<id>`).
2. Make sure the deploy job has run once (it publishes `kg_nodes`, `kg_edges`, `bdp_terms`).
3. Open **Compute → Apps → semantic-layer-assistant → Authorization**, copy the service principal's application ID,
   and run `notebooks/06_app_access.py` with it (grants SELECT on gold/semantic/registry and write access to `app_events`).
4. Start the app: `databricks bundle run semantic_assistant -t prod` (or **Deploy** in the Apps UI), then open its URL.
   The **Status** tab should show *Databricks SQL warehouse* and *Learning stored in: semantic_registry.app_events*.

`app.yaml` settings: `DOMAIN_DIRS` (add `,domains_incoming` after notebook 04),
`USE_USER_TOKEN=1` to run every query as the signed-in user so their row filters and column masks apply.
To test against your workspace from a laptop: `DATABRICKS_HOST=... DATABRICKS_TOKEN=... WAREHOUSE_ID=... python app/server.py`.

## Run it on Databricks

1. Clone the repo into a **Databricks Git folder**.
2. Set `catalog` in `config/platform.yaml` (you need permission to create schemas in it).
3. Run notebooks in order: `00_setup` → `01_load_demo_data` → `02_deploy_semantic_layer` → `03_ask_questions` → `04_onboard_manufacturing`.
   `03` asks plain-language questions through the 11 steps using the published knowledge graph; `05` shows where your LLM plugs in.
4. Optional: `databricks bundle deploy` to create the `deploy-semantic-layer` job; the GitHub workflow runs it on merge to `main`.

Check before production:
- **Metric View syntax** is versioned by Databricks. The generator targets `version: 0.1` with star-schema joins
  (`METRIC_VIEW_VERSION` in `metric_views.py`). Confirm against current docs.
- The planner's default `sql` engine queries gold tables directly and works without Metric Views.
  The `metric_view` engine queries the generated views (additive measures only; snapshot measures fall back to `sql`).
- Run queries **as the asking user** so Unity Catalog row filters and column masks apply.

## Onboarding a new domain

1. Land the domain's facts in `gold` (your normal pipelines).
2. Map its keys to conformed entities. If it uses its own codes, add a crosswalk table (like `xref_material_sku`).
3. Make sure every metric the domain publishes has an entry in BDP (`config/bdp/certified_terms.yaml` export).
4. Write `domains/<new>/package.yaml`: concepts, relations (with key + level), measures, derived metrics,
   synonyms, drivers, business rules, at least 3 golden questions (structured `request` or plain-language `ask`).
   Start with `status: draft`.
5. Open a pull request. CI checks terms against BDP, tests joins on data, rebuilds the knowledge graph,
   generates views, and runs every golden question across all domains.
6. Merge → the job deploys. The agent can now answer the domain alone **and combined with every linked domain**,
   and other domains' `drivers` that point at it switch on automatically.
7. Owner reviews answers, then sets `status: certified` (and BDP status `certified`).

Nothing else changes: not the skill, the workflow, or the SQL compiler.

## How it scales

| Growth | Why it holds |
| --- | --- |
| More domains | Relations are declared once per domain against conformed entities, not per domain pair (N, not N²). |
| Bigger prompts | The agent fetches only matching metrics and the rules of involved domains. |
| More data | Each leg aggregates before joining; add pre-aggregated gold tables or materialized views for hot grains. |
| More teams | Each team owns its package; the platform owns entities, the contract and CI. |
| Drift | Golden questions run on every change; ambiguous terms and formulas in prose are blocked. |

## Next steps for a production build

- **Genie Ontology as the meaning layer** (paid workspaces; not in Free Edition). Started:
  `python scripts/export_genie_ontology.py --include-incoming` writes `genie_ontology/`: one Page per BDP metric
  (definition, formula, metric view, synonyms, drivers, rules), one per ambiguous word, one per domain, and a
  "How domains connect" page, plus `IMPORT.md` (bulk import with Genie Code, certify the metric views, one Genie Agent
  per domain). Genie then answers single-domain questions with the same definitions; this repo's graph + stitch
  (steps 3 and 9) stay the deterministic path for cross-domain answers, routed at step 2.

- Route selection via Databricks Vector Search over `kg_nodes` term aliases, for paraphrases the exact match misses
  (the graph and BDP still confirm the final metric).
- Read BDP live through its API instead of a checked-in export.
- Role-playing dimensions (e.g. order date vs requested date) via named relations.
- SCD Type 2 conformed dimensions for "as of" hierarchies.
- Cross-domain derived metrics (e.g. days of cover = inventory / demand) declared at platform level.
- Plan and result caching keyed on request + data freshness.
- Authoring UI (Context Studio) that writes `package.yaml` and opens the pull request.
