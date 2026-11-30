# Databricks notebook source
# MAGIC %md
# MAGIC # 06 · Give the chat app access to the data
# MAGIC The app (`app.yaml`, deployed by `databricks.yml`) runs as its own **service principal**.
# MAGIC Unity Catalog decides what it can read, so grant it exactly what the semantic layer uses:
# MAGIC
# MAGIC | What | Why |
# MAGIC | --- | --- |
# MAGIC | `USE CATALOG`, `USE SCHEMA` | reach the schemas |
# MAGIC | `SELECT` on gold, semantic, semantic_registry | answer questions, read the knowledge graph + BDP terms |
# MAGIC | `SELECT, MODIFY` on `semantic_registry.app_events` | remember what each user asks (the learned profile) |
# MAGIC
# MAGIC Find the principal: **Compute → Apps → semantic-layer-assistant → Authorization** (the service principal's
# MAGIC application ID, a UUID). Run once after the first app deploy; rerun after adding a schema.
# MAGIC
# MAGIC Want each user to see only their own rows? Set `USE_USER_TOKEN=1` in `app.yaml` and enable user
# MAGIC authorization (scope `sql`) on the app: queries then run as the signed-in user, and row filters and
# MAGIC column masks apply to them. The service principal then only needs the `app_events` grants.

# COMMAND ----------
# MAGIC %pip install pyyaml --quiet

# COMMAND ----------
import os, sys, yaml
ROOT = os.path.abspath("..")
sys.path.insert(0, ROOT)
from semantic_layer.profile import ProfileStore

platform = yaml.safe_load(open(f"{ROOT}/config/platform.yaml"))
catalog, schemas = platform["catalog"], platform["schemas"]

dbutils.widgets.text("app_principal", "", "App service principal (application ID)")
principal = dbutils.widgets.get("app_principal").strip()
assert principal, "Paste the app's service principal application ID into the app_principal widget"

# COMMAND ----------
events = f"{catalog}.{schemas['registry']}.app_events"
cols = ", ".join(f"{c} STRING" for c in ProfileStore.COLUMNS)
spark.sql(f"CREATE TABLE IF NOT EXISTS {events} ({cols}) COMMENT 'Questions asked in the chat app (learned profile)'")

grants = [f"GRANT USE CATALOG ON CATALOG {catalog} TO `{principal}`"]
for key in ("gold", "semantic", "registry"):
    s = f"{catalog}.{schemas[key]}"
    grants += [f"GRANT USE SCHEMA ON SCHEMA {s} TO `{principal}`",
               f"GRANT SELECT ON SCHEMA {s} TO `{principal}`"]
grants.append(f"GRANT SELECT, MODIFY ON TABLE {events} TO `{principal}`")
for g in grants:
    spark.sql(g)
    print(g)

# COMMAND ----------
# MAGIC %md
# MAGIC Now open the app's URL. The **Status** tab should say *Databricks SQL warehouse* and
# MAGIC *Learning stored in: ...app_events*. If it says "in memory", the `app_events` grant is missing.
