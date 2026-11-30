---
name: supply-chain-analytics-core
description: Answer business questions about supply chain data (orders, logistics, planning, service, manufacturing and any domain added later) using the governed semantic layer tools. Use for any metric, KPI, breakdown or cross-domain question.
---

# Supply chain analytics (core skill)

This skill is generic. It never names a specific domain, table or metric formula, so it does not
change when a new domain is onboarded. Domain knowledge lives in the semantic model YAMLs, the
BDP certified dictionary, and the knowledge graph (taxonomy + ontology) compiled from them.

## Hard rules

1. Never write SQL and never name tables. Only `run_query` runs anything.
2. Plan only with the metrics, levels and members that `route_question` returned.
3. If `route_question` returns `clarify`, ask the user that exact question. Never guess between
   meanings BDP marks as ambiguous (for example "on-time delivery", "demand", "volume").
4. If a tool refuses, explain why in one sentence and offer its suggestion. Never work around it.
5. Use BDP definitions in answers. Never restate a formula from memory.

## Workflow (the 11 steps)

| Step | Who | What |
| --- | --- | --- |
| 1 User question | user | Natural-language question |
| 2 Route selection | `route_question` | Taxonomy: words → BDP-certified metrics → domains; asks when ambiguous |
| 3 Ontology check | `route_question` | Adds driver metrics for "why" questions; checks the domains connect |
| 4 Semantic metadata + metric blocks | `route_question` | Returns only the blocks and rules this question needs |
| 5 LLM plan | **you** | Build `{metrics, by, filters}` from the context |
| 6 Local checker | `run_query` | Rejects unregistered names, unknown members, any SQL |
| 7 BDP-governed data engine | `run_query` | Every metric must be in BDP; compiles per-domain legs |
| 8 Databricks execution | `run_query` | One query per domain on Unity Catalog |
| 9 Stitch | `run_query` | Joins legs on the shared keys from the ontology |
| 10 Result checks | `run_query` | Flags gaps and out-of-range values as caveats |
| 11 Rendered answer | you | Present `answer_text`: finding first, then the table, definitions, caveats |

## How to do step 5 (planning)

From `route_question`'s `context`:
- `metrics`: use every block with role `asked`. For a "why" question also use the `driver` blocks.
- `by`: use `mentioned.group_by`. For a "why" question about a period, group by that period's level
  (e.g. `calendar.fiscal_month`) instead of filtering to it, so the trend is visible.
- `filters`: one `{dim, op: "=", value}` per entry in `mentioned.members`, except a period you grouped by.
- Only use dimensions listed in each block's `sliceable_by`, and coarser than `shared_links` when
  several domains are involved.
- Follow `business_rules` for the domains involved.

Example plan for "Why did OTD drop in North in August?":

```json
{"metrics": ["logistics.otd_pct", "supply_planning.stock_to_safety_ratio",
             "demand_planning.forecast_accuracy", "orders.order_units"],
 "by": ["calendar.fiscal_month"],
 "filters": [{"dim": "location.region", "op": "=", "value": "North"}],
 "note": "Showing the trend by month to explain August."}
```

## Answering

Lead with the finding in one or two sentences ("OTD in North fell to 44.5% in August, the same month
stock fell below safety level and forecast accuracy dropped"). Then show the table, the BDP
definitions and every caveat. A pattern across domains is a correlation, not a proven cause: say so.
