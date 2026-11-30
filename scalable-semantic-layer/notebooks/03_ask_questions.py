# Databricks notebook source
# MAGIC %md
# MAGIC # 03 · Ask questions: the 11-step workflow
# MAGIC User question → route selection → ontology check → semantic metadata + metric blocks → LLM plan →
# MAGIC local checker → BDP-governed data engine → Databricks execution → stitch → result checks → rendered answer.
# MAGIC
# MAGIC Steps 2 and 3 read the **knowledge graph** that notebook 02 published (`semantic_registry.kg_nodes` / `kg_edges`).
# MAGIC Step 5 uses a rule-based stand-in for the LLM; notebook 05 shows where your LLM plugs in.

# COMMAND ----------
# MAGIC %pip install pyyaml --quiet

# COMMAND ----------
import os, sys, json
import pandas as pd
ROOT = os.path.abspath("..")
sys.path.insert(0, ROOT)

from semantic_layer import SparkRunner, TableNames, load_model
from semantic_layer.knowledge_graph import KnowledgeGraph
from semantic_layer.workflow import Workflow
from semantic_layer.agent_tools import SemanticTools

dbutils.widgets.text("domain_dirs", "domains", "Comma-separated package folders")
dbutils.widgets.dropdown("engine", "sql", ["sql", "metric_view"], "Execution engine")
dirs = [os.path.join(ROOT, d.strip()) for d in dbutils.widgets.get("domain_dirs").split(",")]
model = load_model(ROOT, dirs)
runner = SparkRunner(spark)
names = TableNames(model.platform, "databricks")

graph = KnowledgeGraph.load(runner, names)            # the published graph, not the YAML
print("knowledge graph:", graph.stats())
wf = Workflow(model, runner, names, graph=graph, engine=dbutils.widgets.get("engine"))

def ask(question, choices=None, plan=None):
    ans = wf.answer(question, choices, plan)
    print(ans.trace(), "\n")
    print(ans.text)
    if ans.rows:
        display(pd.DataFrame(ans.rows))
    return ans

# COMMAND ----------
# MAGIC %md ### Single domain: steps ③ and ⑨ do nothing, exactly like the current path

# COMMAND ----------
ask("Forecast accuracy by category")

# COMMAND ----------
# MAGIC %md ### Ambiguous BDP term: the agent asks first, then answers once the user chooses

# COMMAND ----------
ask("Show on-time delivery by region")

# COMMAND ----------
ask("Show on-time delivery by region", choices={"on-time delivery": "OTD vs promise"})

# COMMAND ----------
# MAGIC %md ### Cross-domain "why" question: the ontology adds driver metrics from other domains

# COMMAND ----------
ask("Why did OTD drop in North in August?")

# COMMAND ----------
# MAGIC %md ### Refused at the ontology check: service tickets have no location

# COMMAND ----------
ask("OTD and tickets by region")

# COMMAND ----------
# MAGIC %md ### Browse the knowledge graph

# COMMAND ----------
reg = f"{model.platform['catalog']}.{model.platform['schemas']['registry']}"
display(spark.sql(f"SELECT edge_type, count(*) AS edges FROM {reg}.kg_edges GROUP BY edge_type ORDER BY edges DESC"))
display(spark.sql(f"SELECT * FROM {reg}.kg_edges WHERE edge_type IN ('driven_by', 'may_mean', 'ships_from', 'is_a')"))
display(spark.sql(f"SELECT * FROM {reg}.bdp_terms"))

# COMMAND ----------
# MAGIC %md ### The same steps through the agent tools (what an LLM calls)

# COMMAND ----------
tools = SemanticTools(model, runner, names, graph=graph)
routed = tools.route_question("Forecast accuracy by category")
print(json.dumps({k: routed[k] for k in ("status", "steps")}, indent=2))
out = tools.run_query({"metrics": [m["metric"] for m in routed["context"]["metrics"]],
                       "by": routed["context"]["mentioned"]["group_by"]})
print(out["answer_text"])
