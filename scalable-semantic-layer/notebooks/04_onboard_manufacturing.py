# Databricks notebook source
# MAGIC %md
# MAGIC # 04 · Onboard a new domain (Manufacturing)
# MAGIC The whole onboarding is:
# MAGIC 1. Manufacturing's tables exist in `gold` (loaded below for the demo).
# MAGIC 2. Its `package.yaml` is in a package folder (here we include `domains_incoming`).
# MAGIC 3. The same deploy pipeline runs.
# MAGIC
# MAGIC No changes to the planner, the agent tools, or `skills/core/SKILL.md`.

# COMMAND ----------
# MAGIC %pip install pyyaml --quiet

# COMMAND ----------
import os, sys, json
ROOT = os.path.abspath("..")
sys.path.insert(0, ROOT)

from semantic_layer import SparkRunner, TableNames, deploy, load_model
from semantic_layer.agent_tools import SemanticTools
from demo_data import generator as g

runner = SparkRunner(spark)
model = load_model(ROOT, [os.path.join(ROOT, "domains"), os.path.join(ROOT, "domains_incoming")])
names = TableNames(model.platform, "databricks")

g.load(runner, names, g.manufacturing_tables())
report = deploy(model, runner, names)
assert report.ok, [str(f) for f in report.errors] + report.golden_failures
print("packages now:", sorted(model.packages))

# COMMAND ----------
tools = SemanticTools(model, runner, names)
out = tools.run_query({
    "metrics": ["plan_attainment", "scrap_rate", "on_hand_units", "OTD"],
    "by": ["calendar.fiscal_month"],
    "filters": [{"dim": "location.region", "op": "=", "value": "North"}]})
print("\n".join(out["steps"]), "\n")
print(out["answer_text"])

# COMMAND ----------
# MAGIC %md
# MAGIC ### The new domain answers plain-language questions straight away
# MAGIC Its synonyms ("plant output") and driver link (OTD is driven by plan attainment) came from its YAML
# MAGIC and BDP, through the rebuilt knowledge graph. No skill or code changed.

# COMMAND ----------
from semantic_layer.knowledge_graph import KnowledgeGraph
from semantic_layer.workflow import Workflow

wf = Workflow(model, runner, names, graph=KnowledgeGraph.load(runner, names))
for q in ["Compare OTD and plant output in North by month", "Why did OTD drop in North in August?"]:
    ans = wf.answer(q)
    print(ans.trace(), "\n")
    print(ans.text, "\n")
