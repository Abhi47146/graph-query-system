# Graph Query System

A context graph system with an LLM-powered natural language query interface
over an SAP Sales & Distribution dataset.

---

## Architecture

```
┌─────────────┐     HTTP      ┌───────────────────────────────────────┐
│  Browser    │◄─────────────►│  FastAPI  (main.py)                   │
│  (vis.js    │               │                                       │
│  + chat UI) │               │  ┌──────────────┐  ┌───────────────┐ │
└─────────────┘               │  │ graph_builder│  │  llm_engine   │ │
                               │  │ (NetworkX)   │  │  (Gemini 2.0) │ │
                               │  └──────┬───────┘  └──────┬────────┘ │
                               │         │                  │          │
                               │         └────────┬─────────┘          │
                               │                  ▼                    │
                               │            SQLite DB                  │
                               │           (graph.db)                  │
                               └───────────────────────────────────────┘
```

### Why SQLite (not Neo4j)?

**Decision:** SQLite + NetworkX over a dedicated graph database.

**Reasoning:**
- The dataset is ~tens of thousands of rows — well within SQLite's sweet spot.
- Zero infrastructure: no Docker, no running service, no auth. Runs anywhere.
- The LLM (Gemini) generates **SQL** natively and fluently — far more reliable
  than Cypher or Gremlin generation.
- NetworkX handles all graph traversal needs (BFS for neighbor expansion,
  subgraph extraction) in memory perfectly well at this scale.
- Trade-off: for graphs with millions of nodes and complex multi-hop traversal,
  a property graph DB (Neo4j, Amazon Neptune) would be the right call.

---

## Data Model

### Nodes
| Type | Source Table | Key |
|---|---|---|
| `sales_order` | sales_order_headers | sales_order |
| `sales_order_item` | sales_order_items | sales_order + item |
| `billing_document` | billing_document_headers | billing_document |
| `billing_document_item` | billing_document_items | billing_document + item |
| `delivery` | outbound_delivery_headers | delivery_document |
| `delivery_item` | outbound_delivery_items | delivery_document + item |
| `journal_entry` | journal_entry_items | accounting_document + line |
| `payment` | payments | accounting_document + seq |
| `business_partner` | business_partners | business_partner |
| `product` | products + product_descriptions | product |
| `plant` | plants | plant |

### Key Edges (directed)
```
business_partner ──SOLD_TO──► billing_document
sales_order ──HAS_ITEM──► sales_order_item
sales_order_item ──BILLED_AS──► billing_document_item
billing_document_item ──BELONGS_TO_BILLING──► billing_document
billing_document ──POSTED_TO_JE──► journal_entry
journal_entry ──SETTLED_BY──► payment
sales_order_item ──DELIVERED_AS──► delivery_item
delivery_item ──BELONGS_TO_DELIVERY──► delivery
product ──ORDERED_IN──► sales_order_item
```

---

## LLM Prompting Strategy

### Two-step pipeline

**Step 1 — SQL Generation**
```
System prompt:
  - Hard domain restriction: refuse anything not about the dataset
  - Full schema (all tables, all columns, FK relationships)
  - SQL rules: SELECT only, LIMIT 100, SQLite dialect
  - Output format: ```sql ... ``` fence
  
User message: natural language question
```

**Step 2 — Result Narration**
```
One-shot prompt (no chat history):
  - Original question
  - SQL that was executed
  - First 20 rows of results as JSON
  → Return: plain English paragraph
```

### Why two steps?
Separating SQL generation from narration gives cleaner, more factual answers.
The narration step sees actual data, not the question — it can't hallucinate
results because it only interprets what's there.

### Guardrails

1. **System prompt restriction** — Gemini is instructed to return the exact
   phrase `"This system is designed to answer questions related to the
   provided dataset only."` for off-topic prompts.

2. **Keyword pre-filter** (`is_off_topic()`) — client-side check for common
   off-topic patterns before even hitting the LLM, saving API calls.

3. **SQL safety validator** — regex blocks any DDL or DML (DROP, INSERT,
   UPDATE, DELETE, CREATE, ALTER, TRUNCATE) before execution.

4. **Result capping** — at most 50 rows returned in the API response,
   20 rows sent to the narration LLM.

---

## Setup & Running

### 1. Clone and install

```bash
git clone https://github.com/your-username/graph-query-system
cd graph-query-system
pip install -r requirements.txt
```

### 2. Place your JSONL dataset files

```bash
mkdir data
# Copy all *.jsonl files into ./data/
# Expected files (any subset works):
#   billing_document_headers.jsonl
#   billing_document_items.jsonl
#   sales_order_headers.jsonl
#   sales_order_items.jsonl
#   outbound_delivery_headers.jsonl
#   outbound_delivery_items.jsonl
#   journal_entry_items_accounts_receivable.jsonl
#   payments_accounts_receivable.jsonl
#   business_partners.jsonl
#   products.jsonl
#   ... (others optional)
```

### 3. Ingest data into SQLite

```bash
python ingest.py --data-dir ./data --db ./data/graph.db
```

### 4. Set your Gemini API key

```bash
export GEMINI_API_KEY=your_key_here
```

Get a free key at: https://ai.google.dev

### 5. Run the server

```bash
uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```

Open http://localhost:8000

### VPS deployment

```bash
# Install dependencies
pip install -r requirements.txt

# Run as a background process
nohup uvicorn main:app --host 0.0.0.0 --port 8000 &

# Or use systemd (recommended for production)
# See: https://fastapi.tiangolo.com/deployment/manually/
```

---

## API Reference

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/health` | Health check + config status |
| GET | `/api/graph` | Full graph (vis.js JSON) |
| GET | `/api/graph/node/{id}` | Expand node neighbors |
| GET | `/api/graph/search?q=` | Search nodes by label |
| GET | `/api/schema` | DB table/column listing |
| POST | `/api/query` | NL query → answer |

---

## Example Queries

- *Which products are associated with the highest number of billing documents?*
- *Trace the full flow of billing document 90504248*
- *Which sales orders have been delivered but not billed?*
- *Top 10 customers by total billing amount*
- *Show all cancelled billing documents*
- *Which plants have the most deliveries?*
- *Sales orders with no associated delivery*

---

## Project Structure

```
graph-query-system/
├── main.py              # FastAPI app, all API routes
├── graph_builder.py     # NetworkX graph construction + vis.js serialization
├── llm_engine.py        # Gemini integration, SQL gen, guardrails
├── ingest.py            # JSONL → SQLite loader
├── index.html           # Complete frontend (vis.js + chat, no build step)
├── requirements.txt
├── README.md
└── data/                # (gitignored) JSONL files + graph.db
```

---

## Tech Choices Summary

| Concern | Choice | Rationale |
|---|---|---|
| Backend | FastAPI | Async, fast, auto-docs, Pydantic validation |
| Database | SQLite | Zero setup, portable, LLMs write SQL fluently |
| Graph lib | NetworkX | In-memory traversal, no infra, sufficient at this scale |
| LLM | Gemini 2.0 Flash | Free tier, large context (1M tokens), strong SQL gen |
| Frontend | Vanilla HTML + vis.js | No build step, easy to deploy on any VPS |
| Graph viz | vis.js Network | Best-in-class interactive graph rendering in-browser |
