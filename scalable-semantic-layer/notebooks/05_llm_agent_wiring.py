# Databricks notebook source
# MAGIC %md
# MAGIC # 05 · Wiring an LLM agent (cookbook) to the tools
# MAGIC The LLM gets `skills/core/SKILL.md` as instructions and `TOOL_SCHEMAS` as its tools.
# MAGIC Any tool-calling LLM works (Claude via Databricks Foundation Model APIs or the Anthropic API,
# MAGIC Mosaic AI Agent Framework, etc.). The loop below is provider-neutral: plug your client into `call_llm`.

# COMMAND ----------
# MAGIC %pip install pyyaml --quiet

# COMMAND ----------
import os, sys, json
ROOT = os.path.abspath("..")
sys.path.insert(0, ROOT)

from semantic_layer import SparkRunner, TableNames, load_model
from semantic_layer.agent_tools import SemanticTools, TOOL_SCHEMAS
from semantic_layer.knowledge_graph import KnowledgeGraph
from semantic_layer.workflow import Workflow

model = load_model(ROOT)
runner, names = SparkRunner(spark), TableNames(model.platform, "databricks")
graph = KnowledgeGraph.load(runner, names)
tools = SemanticTools(model, runner, names, graph=graph)
SYSTEM_PROMPT = open(f"{ROOT}/skills/core/SKILL.md").read()

def call_llm(system, messages, tools_schema):
    """Replace with your provider. Must return either
       {"tool": name, "args": {...}}  or  {"answer": "text"}."""
    raise NotImplementedError

def agent(question, max_steps=8):
    messages = [{"role": "user", "content": question}]
    for _ in range(max_steps):
        step = call_llm(SYSTEM_PROMPT, messages, TOOL_SCHEMAS)
        if "answer" in step:
            return step["answer"]
        result = tools.call(step["tool"], step["args"])          # deterministic layer does the work
        messages.append({"role": "assistant", "content": json.dumps(step)})
        messages.append({"role": "user", "content": json.dumps(result, default=str)[:20000]})
    return "Stopped: too many steps."

# COMMAND ----------
# MAGIC %md
# MAGIC ### Option A: the LLM drives the tools (agent loop above)
# MAGIC It calls `route_question` (steps 2-4), plans (step 5), then `run_query` (steps 6-11).
# MAGIC Below are the same calls made by hand for "Why did OTD drop in North in August?".

# COMMAND ----------
routed = tools.call("route_question", {"question": "Why did OTD drop in North in August?"})
print("\n".join(routed["steps"]))
ctx = routed["context"]
print(json.dumps({"metrics": [(m["metric"], m["role"]) for m in ctx["metrics"]],
                  "shared_links": ctx["shared_links"], "mentioned": ctx["mentioned"]}, indent=2))

# COMMAND ----------
plan = {"metrics": [m["metric"] for m in ctx["metrics"]],          # what the LLM would return at step 5
        "by": ["calendar.fiscal_month"],
        "filters": [{"dim": "location.region", "op": "=", "value": "North"}]}
out = tools.call("run_query", plan)
print("\n".join(out["steps"]), "\n")
print(out["answer_text"])

# COMMAND ----------
# MAGIC %md
# MAGIC ### Option B: keep the fixed 11-step workflow and call the LLM only at step 5
# MAGIC Pass a planner function. It receives the question and the step-4 context, and must return a plan
# MAGIC dict with `metrics`, `by`, `filters`. Everything before and after stays deterministic.

# COMMAND ----------
def llm_planner(question, context):
    prompt = ("Return ONLY a JSON plan {metrics, by, filters} for the question, using only these "
              "metrics, levels and members.\n" + json.dumps(context, default=str)[:15000] +
              "\nQuestion: " + question)
    reply = call_llm(SYSTEM_PROMPT, [{"role": "user", "content": prompt}], [])
    return json.loads(reply["answer"])

# wf = Workflow(model, runner, names, graph=graph, planner=llm_planner)
# print(wf.answer("Why did OTD drop in North in August?").text)
