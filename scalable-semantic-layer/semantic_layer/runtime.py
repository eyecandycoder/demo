"""Runtime adapters.

The same generated SQL runs on Databricks (Spark SQL) and locally on SQLite for CI tests.
Only two things differ by runtime: how a logical table name becomes a physical one,
and how rows are written.
"""
from __future__ import annotations

import sqlite3
from typing import Any, Optional


class TableNames:
    """Logical 'gold.dim_product' -> physical name for the target runtime."""

    def __init__(self, platform: dict, mode: str = "databricks"):
        self.catalog = platform.get("catalog", "main")
        self.schemas = platform.get("schemas", {})
        self.mode = mode

    def physical(self, logical: str) -> str:
        schema_alias, table = logical.split(".", 1)
        schema = self.schemas.get(schema_alias, schema_alias)
        if self.mode == "sqlite":
            return f"{schema}__{table}"
        return f"{self.catalog}.{schema}.{table}"

    def logical(self, schema_alias: str, table: str) -> str:
        return f"{schema_alias}.{table}"


class SqliteRunner:
    mode = "sqlite"

    def __init__(self, path: str = ":memory:", check_same_thread: bool = True):
        self.conn = sqlite3.connect(path, check_same_thread=check_same_thread)

    def query(self, sql: str) -> list[dict[str, Any]]:
        cur = self.conn.execute(sql)
        cols = [d[0] for d in cur.description] if cur.description else []
        return [dict(zip(cols, row)) for row in cur.fetchall()]

    def execute(self, sql: str) -> None:
        self.conn.executescript(sql)

    def table_exists(self, physical: str) -> bool:
        rows = self.query(f"SELECT name FROM sqlite_master WHERE type IN ('table','view') AND name = '{physical}'")
        return bool(rows)

    def write_table(self, physical: str, rows: list[dict], columns: Optional[list[str]] = None) -> None:
        cols = columns or (list(rows[0].keys()) if rows else [])
        if not cols:
            return
        self.conn.execute(f'DROP TABLE IF EXISTS "{physical}"')
        col_list = ", ".join('"' + c + '"' for c in cols)
        self.conn.execute(f'CREATE TABLE "{physical}" ({col_list})')
        self.conn.executemany(
            f'INSERT INTO "{physical}" VALUES ({", ".join("?" for _ in cols)})',
            [tuple(r.get(c) for c in cols) for r in rows],
        )
        self.conn.commit()


class SparkRunner:
    """Used inside Databricks notebooks: SparkRunner(spark)."""
    mode = "databricks"

    def __init__(self, spark):
        self.spark = spark

    def query(self, sql: str) -> list[dict[str, Any]]:
        return [r.asDict() for r in self.spark.sql(sql).collect()]

    def execute(self, sql: str) -> None:
        for stmt in [s for s in sql.split(";\n") if s.strip()]:
            self.spark.sql(stmt)

    def table_exists(self, physical: str) -> bool:
        return self.spark.catalog.tableExists(physical)

    def write_table(self, physical: str, rows: list[dict], columns: Optional[list[str]] = None) -> None:
        if not rows:
            return
        cols = columns or list(rows[0].keys())
        df = self.spark.createDataFrame([tuple(r.get(c) for c in cols) for r in rows], schema=cols)
        df.write.mode("overwrite").option("overwriteSchema", "true").saveAsTable(physical)


class WarehouseRunner:
    """Databricks SQL warehouse over the Statement Execution REST API. Standard library only.

    Auth, in order of preference:
      * token=...                       a user's own token (on-behalf-of-user in Databricks Apps)
      * DATABRICKS_CLIENT_ID / _SECRET  the app's service principal (set automatically in Databricks Apps)
      * DATABRICKS_TOKEN                a personal access token (running locally against your workspace)
    """
    mode = "databricks"
    _INT = {"BYTE", "SHORT", "INT", "LONG", "BIGINT", "TINYINT", "SMALLINT", "INTEGER"}
    _FLOAT = {"FLOAT", "DOUBLE", "DECIMAL", "REAL"}

    def __init__(self, warehouse_id: str, host: Optional[str] = None, token: Optional[str] = None,
                 timeout_s: int = 120):
        import os
        self.warehouse_id = warehouse_id
        host = host or os.environ.get("DATABRICKS_HOST", "")
        self.host = host if host.startswith("http") else f"https://{host}"
        self.host = self.host.rstrip("/")
        self._fixed_token = token or None
        self._client = (os.environ.get("DATABRICKS_CLIENT_ID"), os.environ.get("DATABRICKS_CLIENT_SECRET"))
        self._pat = os.environ.get("DATABRICKS_TOKEN")
        self._oauth: tuple[str, float] = ("", 0.0)
        self.timeout_s = timeout_s

    # ---------------------------------------------------------------- auth
    def _token(self) -> str:
        import base64
        import time
        if self._fixed_token:
            return self._fixed_token
        if self._client[0] and self._client[1]:
            tok, exp = self._oauth
            if tok and time.time() < exp - 60:
                return tok
            basic = base64.b64encode(f"{self._client[0]}:{self._client[1]}".encode()).decode()
            data = self._http("POST", "/oidc/v1/token", body=b"grant_type=client_credentials&scope=all-apis",
                              headers={"Authorization": f"Basic {basic}",
                                       "Content-Type": "application/x-www-form-urlencoded"})
            self._oauth = (data["access_token"], time.time() + float(data.get("expires_in", 3600)))
            return self._oauth[0]
        if self._pat:
            return self._pat
        raise RuntimeError("No Databricks credentials: set DATABRICKS_TOKEN, or run inside Databricks Apps")

    def _http(self, method: str, path: str, body: Optional[bytes] = None, headers: Optional[dict] = None) -> dict:
        import json
        import urllib.error
        import urllib.request
        req = urllib.request.Request(self.host + path, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:500]
            raise RuntimeError(f"Databricks API {e.code} on {path}: {detail}") from None

    def _api(self, method: str, path: str, payload: Optional[dict] = None) -> dict:
        import json
        body = json.dumps(payload).encode() if payload is not None else None
        return self._http(method, path, body, {"Authorization": f"Bearer {self._token()}",
                                               "Content-Type": "application/json"})

    # ------------------------------------------------------------- queries
    def _run(self, sql: str) -> dict:
        import time
        resp = self._api("POST", "/api/2.0/sql/statements/", {
            "statement": sql, "warehouse_id": self.warehouse_id, "wait_timeout": "30s",
            "on_wait_timeout": "CONTINUE", "format": "JSON_ARRAY", "disposition": "INLINE"})
        deadline = time.time() + self.timeout_s
        while resp.get("status", {}).get("state") in ("PENDING", "RUNNING"):
            if time.time() > deadline:
                self._api("POST", f"/api/2.0/sql/statements/{resp['statement_id']}/cancel")
                raise TimeoutError(f"Query took longer than {self.timeout_s}s")
            time.sleep(1.0)
            resp = self._api("GET", f"/api/2.0/sql/statements/{resp['statement_id']}")
        state = resp.get("status", {}).get("state")
        if state != "SUCCEEDED":
            err = resp.get("status", {}).get("error", {})
            raise RuntimeError(f"SQL {state}: {err.get('message', err)}")
        return resp

    @classmethod
    def _convert(cls, value, type_name: str):
        if value is None:
            return None
        t = (type_name or "").upper()
        if t in cls._INT:
            return int(value)
        if t in cls._FLOAT:
            return float(value)
        if t == "BOOLEAN":
            return str(value).lower() == "true"
        return value

    def query(self, sql: str) -> list[dict[str, Any]]:
        resp = self._run(sql)
        cols = [(c["name"], c.get("type_name", "STRING")) for c in resp.get("manifest", {}).get("schema", {}).get("columns", [])]
        result = resp.get("result", {}) or {}
        data = list(result.get("data_array") or [])
        nxt = result.get("next_chunk_index")
        while nxt is not None:
            chunk = self._api("GET", f"/api/2.0/sql/statements/{resp['statement_id']}/result/chunks/{nxt}")
            data += chunk.get("data_array") or []
            nxt = chunk.get("next_chunk_index")
        return [{name: self._convert(v, t) for (name, t), v in zip(cols, row)} for row in data]

    def execute(self, sql: str) -> None:
        for stmt in [s for s in sql.split(";\n") if s.strip()]:
            self._run(stmt)

    def table_exists(self, physical: str) -> bool:
        catalog, schema, table = physical.split(".")
        rows = self.query(f"SELECT 1 AS x FROM {catalog}.information_schema.tables "
                          f"WHERE table_schema = '{schema}' AND table_name = '{table}'")
        return bool(rows)

    def write_table(self, physical: str, rows: list[dict], columns: Optional[list[str]] = None) -> None:
        raise NotImplementedError("Use a notebook (SparkRunner) to publish tables; the app only reads and logs")
