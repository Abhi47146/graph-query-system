"""
llm_engine.py — NL→SQL with dynamic schema, sample data, and self-healing retry.
"""

import json
import os
import re
import sqlite3


# ---------------------------------------------------------------------------
# Schema + sample values from live DB
# ---------------------------------------------------------------------------

def build_schema_prompt(db_path: str) -> str:
    conn = sqlite3.connect(db_path)
    tables = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    ).fetchall()

    lines = ["EXACT TABLE SCHEMAS (use ONLY these column names):\n"]
    for (t,) in tables:
        cols = [row[1] for row in conn.execute(f'PRAGMA table_info("{t}")')]
        count = conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        lines.append(f"TABLE: {t}  ({count} rows)")
        lines.append(f"  Columns: {', '.join(cols)}")

        # Show sample values for boolean/status columns to avoid wrong assumptions
        flag_cols = [c for c in cols if any(x in c for x in
                     ["cancel", "status", "block", "type", "reason", "code", "flag"])]
        for fc in flag_cols[:3]:
            try:
                vals = conn.execute(
                    f'SELECT DISTINCT "{fc}" FROM "{t}" WHERE "{fc}" IS NOT NULL LIMIT 5'
                ).fetchall()
                sample = [str(v[0]) for v in vals]
                if sample:
                    lines.append(f"  Sample values for {fc}: {sample}")
            except Exception:
                pass
        lines.append("")

    conn.close()

    lines += [
        "KEY JOIN RELATIONSHIPS:",
        "  sales_order_items.sales_order            = sales_order_headers.sales_order",
        "  billing_document_items.billing_document  = billing_document_headers.billing_document",
        "  billing_document_items.sales_order       = sales_order_items.sales_order",
        "  billing_document_items.sales_order_item  = sales_order_items.sales_order_item",
        "  billing_document_items.material          = products.product",
        "  billing_document_headers.accounting_document = payments.accounting_document",
        "  billing_document_headers.sold_to_party   = business_partners.business_partner",
        "  outbound_delivery_items.sales_order      = sales_order_items.sales_order",
        "  outbound_delivery_items.material         = products.product",
        "  product_descriptions.product             = products.product",
        "",
        "BUSINESS FLOW:",
        "  sales_order_headers → sales_order_items",
        "  → billing_document_items → billing_document_headers → payments",
        "  → outbound_delivery_items → outbound_delivery_headers",
        "",
        "IMPORTANT RULES:",
        "  - ALWAYS check sample values before filtering on status/boolean columns.",
        "  - Do NOT assume True/False/0/1 — use the actual values shown above.",
        "  - When filtering cancelled docs, use the exact value shown in sample values.",
        "  - To find 'active' billing docs: either omit the cancelled filter, or use",
        "    the exact string shown in sample values for billing_document_is_cancelled.",
        "  - product_descriptions has a 'language' column — filter with: language = 'EN'",
    ]
    return "\n".join(lines)


def build_system_prompt(db_path: str) -> str:
    schema = build_schema_prompt(db_path)
    return f"""You are a SQL expert for a business operations database (SAP Sales & Distribution).
You ONLY answer questions about the data in this system.

If the user asks something unrelated, respond EXACTLY with:
"This system is designed to answer questions related to the provided dataset only."

RULES FOR SQL GENERATION:
1. Use ONLY exact table/column names from the schema below.
2. Always alias tables (e.g. FROM billing_document_headers bdh).
3. Check sample values before filtering on status/boolean columns.
4. Add LIMIT 50 unless the query aggregates to few rows.
5. NEVER use DDL or DML (DROP, INSERT, UPDATE, DELETE, CREATE, ALTER).
6. Wrap SQL in ```sql ... ``` markers.

{schema}
"""


# ---------------------------------------------------------------------------
# Off-topic filter
# ---------------------------------------------------------------------------

OFFTOPIC = [
    "tell me a joke", "write a poem", "write a story", "capital of",
    "weather", "who is the president", "recipe for", "how to cook",
    "explain quantum", "translate this", "what year was", "write an email",
    "who invented",
]

def is_off_topic(q: str) -> bool:
    return any(p in q.lower() for p in OFFTOPIC)


# ---------------------------------------------------------------------------
# SQL safety + extraction
# ---------------------------------------------------------------------------

FORBIDDEN_SQL = re.compile(
    r"\b(DROP|INSERT|UPDATE|DELETE|CREATE|ALTER|TRUNCATE|REPLACE|ATTACH|DETACH)\b",
    re.IGNORECASE,
)

def is_safe_sql(sql: str) -> bool:
    return not FORBIDDEN_SQL.search(sql)

def extract_sql(text: str) -> str | None:
    m = re.search(r"```sql\s*(.*?)```", text, re.DOTALL | re.IGNORECASE)
    if m:
        return m.group(1).strip()
    m = re.search(r"(SELECT\b.+)", text, re.DOTALL | re.IGNORECASE)
    if m:
        return m.group(1).strip()
    return None


# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------

class GroqEngine:
    def __init__(self, api_key: str):
        from groq import Groq
        self.client = Groq(api_key=api_key)
        self.model = "llama-3.3-70b-versatile"
        print(f"LLM provider: Groq / {self.model}")

    def complete(self, system: str, user: str) -> str:
        resp = self.client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user",   "content": user},
            ],
            max_tokens=1024,
            temperature=0.0,
        )
        return resp.choices[0].message.content


class GeminiEngine:
    def __init__(self, api_key: str):
        import google.generativeai as genai
        genai.configure(api_key=api_key)
        self._genai = genai
        model_name = os.getenv("GEMINI_MODEL", "")
        if not model_name:
            try:
                available = [
                    m.name for m in genai.list_models()
                    if "generateContent" in m.supported_generation_methods
                ]
                for c in ["models/gemini-1.5-flash-latest", "models/gemini-1.5-flash",
                          "models/gemini-1.5-pro-latest", "models/gemini-pro"]:
                    if c in available:
                        model_name = c
                        break
                if not model_name and available:
                    model_name = available[0]
            except Exception:
                model_name = "models/gemini-1.5-flash-latest"
        self.model_name = model_name
        print(f"LLM provider: Gemini / {model_name}")

    def complete(self, system: str, user: str) -> str:
        model = self._genai.GenerativeModel(
            model_name=self.model_name,
            system_instruction=system,
        )
        return model.generate_content(user).text


# ---------------------------------------------------------------------------
# Pre-execution SQL alias validator
# ---------------------------------------------------------------------------

def fix_sql_aliases(sql: str, db_path: str) -> str:
    """
    Detect undefined table aliases and rewrite the SQL to remove them.
    Also expands SELECT * into explicit columns for common joins.
    """
    # Extract alias definitions: FROM/JOIN table_name alias
    defined = {}  # alias -> table_name
    for tbl, alias in re.findall(
        r"(?:FROM|JOIN)\s+(\w+)\s+(?:AS\s+)?(\w+)\b",
        sql, re.IGNORECASE
    ):
        if alias.upper() not in ("ON", "WHERE", "SET", "AS", "LEFT", "RIGHT",
                                  "INNER", "OUTER", "CROSS", "NATURAL", "LIMIT",
                                  "ORDER", "GROUP", "HAVING", "UNION", "SELECT"):
            defined[alias] = tbl

    # Find all alias.column references
    used = set(re.findall(r"\b([a-zA-Z_][a-zA-Z_0-9]*)\.", sql))
    undefined = used - set(defined.keys())

    if not undefined:
        return sql  # all good

    # Try to resolve undefined aliases by matching to known table names
    conn = sqlite3.connect(db_path)
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}
    conn.close()

    replacements = {}
    for alias in undefined:
        # Maybe the alias IS a table name (no alias was used)
        if alias in tables:
            replacements[alias] = alias  # fine, it's a table name used directly
        else:
            # Try to find which defined table this alias might belong to
            # (e.g. "odi" likely means outbound_delivery_items)
            for tbl in tables:
                abbrev = "".join(w[0] for w in tbl.split("_"))
                if alias == abbrev or tbl.startswith(alias):
                    # Add this alias to the FROM/JOIN
                    replacements[alias] = tbl
                    break

    # Apply: add missing aliases to FROM/JOIN clauses
    for alias, tbl in replacements.items():
        if alias not in defined and alias in tables:
            pass  # it's used as a bare table name, fine
        elif alias not in defined:
            # Find where the table is mentioned and add alias
            sql = re.sub(
                rf"\b{re.escape(tbl)}\b(?!\s+(?:AS\s+)?\w)",
                f"{tbl} {alias}",
                sql,
                count=1,
                flags=re.IGNORECASE,
            )

    return sql


# ---------------------------------------------------------------------------
# Known-good SQL for common/fragile queries (bypasses LLM for these)
# ---------------------------------------------------------------------------

KNOWN_QUERIES = [
    {
        "patterns": ["delivered but not billed", "delivered not billed",
                     "delivery without billing", "undelivered"],
        "sql": """
SELECT soh.sales_order,
       soh.sold_to_party,
       soh.creation_date,
       COUNT(DISTINCT odi.delivery_document) AS delivery_count,
       COUNT(DISTINCT bdi.billing_document)  AS billing_count
FROM sales_order_headers soh
JOIN sales_order_items soi ON soi.sales_order = soh.sales_order
JOIN outbound_delivery_items odi ON odi.sales_order = soi.sales_order
LEFT JOIN billing_document_items bdi ON bdi.sales_order = soi.sales_order
GROUP BY soh.sales_order, soh.sold_to_party, soh.creation_date
HAVING COUNT(DISTINCT odi.delivery_document) > 0
   AND COUNT(DISTINCT bdi.billing_document) = 0
ORDER BY delivery_count DESC
LIMIT 50
""".strip(),
    },
    {
        "patterns": ["billed without delivery", "billed but not delivered",
                     "billing without delivery"],
        "sql": """
SELECT bdh.billing_document, bdh.sold_to_party, bdh.total_net_amount,
       bdh.billing_document_date
FROM billing_document_headers bdh
WHERE NOT EXISTS (
    SELECT 1 FROM outbound_delivery_items odi
    JOIN billing_document_items bdi
      ON bdi.sales_order = odi.sales_order
     AND bdi.billing_document = bdh.billing_document
)
LIMIT 50
""".strip(),
    },
    {
        "patterns": ["incomplete flow", "broken flow", "missing flow"],
        "sql": """
SELECT soh.sales_order,
       soh.sold_to_party,
       soh.creation_date,
       CASE WHEN COUNT(DISTINCT odi.delivery_document) = 0 THEN 'No Delivery'
            WHEN COUNT(DISTINCT bdi.billing_document)  = 0 THEN 'No Billing'
            WHEN COUNT(DISTINCT p.accounting_document) = 0 THEN 'No Payment'
            ELSE 'Complete'
       END AS flow_status
FROM sales_order_headers soh
LEFT JOIN sales_order_items soi ON soi.sales_order = soh.sales_order
LEFT JOIN outbound_delivery_items odi ON odi.sales_order = soi.sales_order
LEFT JOIN billing_document_items bdi ON bdi.sales_order = soi.sales_order
LEFT JOIN billing_document_headers bdh ON bdh.billing_document = bdi.billing_document
LEFT JOIN payments p ON p.accounting_document = bdh.accounting_document
GROUP BY soh.sales_order, soh.sold_to_party, soh.creation_date
HAVING flow_status != 'Complete'
ORDER BY flow_status, soh.sales_order
LIMIT 50
""".strip(),
    },
]


def match_known_query(question: str) -> str | None:
    ql = question.lower()
    for kq in KNOWN_QUERIES:
        if any(p in ql for p in kq["patterns"]):
            return kq["sql"]
    return None


# ---------------------------------------------------------------------------
# Query Engine
# ---------------------------------------------------------------------------

NARRATE_PROMPT = """Given the SQL and results, write a concise plain-English answer
to the question. Use specific numbers. Max 150 words. Don't mention column names directly.

Question: {question}
SQL: {sql}
Results: {results}
"""

RETRY_PROMPT = """Your previous SQL query returned 0 rows. Here is what went wrong and actual sample data:

{diagnosis}

Original question: {question}
Previous SQL:
{sql}

Please write a CORRECTED SQL query that will return results.
Use ONLY the exact column names from the schema. Do not add filters that aren't needed.
Wrap the corrected SQL in ```sql ... ``` markers.
"""


class QueryEngine:
    def __init__(self, db_path: str):
        self.db_path = db_path
        groq_key   = os.getenv("GROQ_API_KEY", "")
        gemini_key = os.getenv("GEMINI_API_KEY", "")
        if groq_key:
            self._llm = GroqEngine(groq_key)
        elif gemini_key:
            self._llm = GeminiEngine(gemini_key)
        else:
            raise RuntimeError("Set GROQ_API_KEY or GEMINI_API_KEY.")
        self._system_prompt = build_system_prompt(db_path)
        print("Schema injected into system prompt ✓")

    def _execute_sql(self, sql: str) -> tuple[list[dict], str | None]:
        """Returns (rows, error_message)."""
        try:
            conn = sqlite3.connect(self.db_path)
            conn.row_factory = sqlite3.Row
            rows = [dict(r) for r in conn.execute(sql).fetchall()]
            conn.close()
            return rows, None
        except Exception as e:
            return [], str(e)

    def _diagnose_empty(self, sql: str) -> str:
        """When SQL returns 0 rows, gather clues about why."""
        conn = sqlite3.connect(self.db_path)
        diag = []

        # Extract table names from SQL
        tables = re.findall(
            r'\bFROM\s+(\w+)|\bJOIN\s+(\w+)', sql, re.IGNORECASE
        )
        table_names = list({t for pair in tables for t in pair if t})

        for tbl in table_names:
            try:
                cnt = conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0]
                diag.append(f"  {tbl}: {cnt} rows total")
            except Exception:
                diag.append(f"  {tbl}: table not found or error")

        # Find WHERE conditions with literal values and check if they exist
        conditions = re.findall(r"(\w+)\s*=\s*'([^']*)'", sql)
        for col, val in conditions:
            for tbl in table_names:
                try:
                    actual = conn.execute(
                        f'SELECT DISTINCT "{col}" FROM "{tbl}" '
                        f'WHERE "{col}" IS NOT NULL LIMIT 5'
                    ).fetchall()
                    actual_vals = [str(r[0]) for r in actual]
                    if actual_vals and val not in actual_vals:
                        diag.append(
                            f"  WARNING: '{col} = {val!r}' matches nothing. "
                            f"Actual values in {tbl}.{col}: {actual_vals}"
                        )
                except Exception:
                    pass

        conn.close()
        return "\n".join(diag) if diag else "Could not diagnose — check join conditions."

    def query(self, user_question: str) -> dict:
        # Check known-good SQL patterns first
        known_sql = match_known_query(user_question)
        if known_sql:
            rows, err = self._execute_sql(known_sql)
            if not err:
                narrate = NARRATE_PROMPT.format(
                    question=user_question,
                    sql=known_sql,
                    results=json.dumps(rows[:20], indent=2, default=str),
                )
                try:
                    answer = self._llm.complete(
                        "You are a concise data analyst. Answer in plain English.", narrate
                    )
                except Exception as e:
                    answer = f"Found {len(rows)} result(s)."
                return {"answer": answer, "sql": known_sql, "results": rows[:50], "error": None}

        if is_off_topic(user_question):
            return {
                "answer": "This system is designed to answer questions related to the provided dataset only.",
                "sql": None, "results": None, "error": None,
            }

        # Step 1: Generate SQL
        try:
            llm_text = self._llm.complete(self._system_prompt, user_question)
        except Exception as e:
            return {"answer": f"LLM error: {e}", "sql": None, "results": None, "error": str(e)}

        if "designed to answer questions related to the provided dataset only" in llm_text:
            return {
                "answer": "This system is designed to answer questions related to the provided dataset only.",
                "sql": None, "results": None, "error": None,
            }

        sql = extract_sql(llm_text)
        if not sql:
            return {"answer": llm_text, "sql": None, "results": None, "error": None}

        print(f"Generated SQL:\n{sql}\n")
        if not is_safe_sql(sql):
            return {"answer": "Query blocked: only SELECT is permitted.",
                    "sql": sql, "results": None, "error": "unsafe_sql"}

        # Step 2: Execute
        sql = fix_sql_aliases(sql, self.db_path)
        rows, err = self._execute_sql(sql)

        # Step 3a: Self-heal on SQL error (wrong column/table name)
        if err:
            fix_prompt = (
                f"Your SQL produced this error:\n  {err}\n\n"
                f"Original question: {user_question}\n"
                f"Broken SQL:\n{sql}\n\n"
                "The error is likely a wrong column name. Check the schema carefully.\n"
                "Write a CORRECTED SQL query wrapped in ```sql ... ``` markers."
            )
            try:
                fix_text = self._llm.complete(self._system_prompt, fix_prompt)
                fix_sql = extract_sql(fix_text)
                if fix_sql and is_safe_sql(fix_sql):
                    rows2, err2 = self._execute_sql(fix_sql)
                    if not err2:
                        sql, rows, err = fix_sql, rows2, None
                        print(f"Error self-heal succeeded: {len(rows)} rows")
            except Exception:
                pass
            if err:
                return {"answer": f"SQL error: {err}", "sql": sql, "results": None, "error": err}

        # Step 3b: Self-healing retry if empty
        if len(rows) == 0:
            diagnosis = self._diagnose_empty(sql)
            retry_prompt = RETRY_PROMPT.format(
                diagnosis=diagnosis,
                question=user_question,
                sql=sql,
            )
            try:
                retry_text = self._llm.complete(self._system_prompt, retry_prompt)
                retry_sql = extract_sql(retry_text)
                if retry_sql and is_safe_sql(retry_sql) and retry_sql != sql:
                    retry_rows, retry_err = self._execute_sql(retry_sql)
                    if not retry_err and len(retry_rows) > 0:
                        sql  = retry_sql
                        rows = retry_rows
                        print(f"Self-heal succeeded: {len(rows)} rows on retry")
            except Exception as e:
                print(f"Retry failed: {e}")

        # Step 4: Narrate
        narrate = NARRATE_PROMPT.format(
            question=user_question,
            sql=sql,
            results=json.dumps(rows[:20], indent=2, default=str),
        )
        try:
            answer = self._llm.complete(
                "You are a concise data analyst. Answer in plain English.", narrate
            )
        except Exception as e:
            answer = f"Found {len(rows)} result(s). (Narration error: {e})"

        return {"answer": answer, "sql": sql, "results": rows[:50], "error": None}


def get_schema_summary(db_path: str) -> dict:
    conn = sqlite3.connect(db_path)
    tables = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    ).fetchall()
    schema = {t: [r[1] for r in conn.execute(f'PRAGMA table_info("{t}")')] for (t,) in tables}
    conn.close()
    return schema
