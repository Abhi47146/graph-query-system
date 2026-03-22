"""
main.py — FastAPI backend for the Graph Query System.
"""

import os
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from graph_builder import build_graph, graph_to_json, get_neighbors
from llm_engine import QueryEngine, get_schema_summary

DB_PATH         = os.getenv("DB_PATH", "./data/graph.db")
GRAPH_NODE_LIMIT = int(os.getenv("GRAPH_NODE_LIMIT", "250"))

app = FastAPI(title="Graph Query System", version="1.0.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

static_dir = Path("./static")
if static_dir.exists():
    app.mount("/static", StaticFiles(directory="static"), name="static")

_graph  = None
_engine = None


def get_graph():
    global _graph
    if _graph is None:
        if not Path(DB_PATH).exists():
            raise HTTPException(503, f"Database not found at {DB_PATH}. Run: python ingest.py")
        _graph = build_graph(DB_PATH)
    return _graph


def get_engine() -> QueryEngine:
    global _engine
    if _engine is None:
        groq_key   = os.getenv("GROQ_API_KEY", "")
        gemini_key = os.getenv("GEMINI_API_KEY", "")
        if not groq_key and not gemini_key:
            raise HTTPException(503, "Set GROQ_API_KEY or GEMINI_API_KEY environment variable.")
        if not Path(DB_PATH).exists():
            raise HTTPException(503, f"Database not found at {DB_PATH}. Run: python ingest.py")
        _engine = QueryEngine(DB_PATH)
    return _engine


@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "db_exists": Path(DB_PATH).exists(),
        "groq_key_set": bool(os.getenv("GROQ_API_KEY")),
        "gemini_key_set": bool(os.getenv("GEMINI_API_KEY")),
        "db_path": DB_PATH,
    }


@app.get("/api/graph")
def get_graph_data():
    return graph_to_json(get_graph(), limit_nodes=GRAPH_NODE_LIMIT)


@app.get("/api/graph/node/{node_id:path}")
def expand_node(node_id: str, depth: int = 1):
    G = get_graph()
    if node_id not in G:
        raise HTTPException(404, f"Node '{node_id}' not found")
    return get_neighbors(G, node_id, depth=min(depth, 2))


@app.get("/api/graph/search")
def search_nodes(q: str):
    G = get_graph()
    q_lower = q.lower()
    matches = []
    for nid, data in G.nodes(data=True):
        if q_lower in str(data.get("label", "")).lower() or q_lower in nid.lower():
            matches.append({"id": nid, "label": data.get("label", nid), "type": data.get("type")})
        if len(matches) >= 20:
            break
    return matches


@app.get("/api/schema")
def schema():
    if not Path(DB_PATH).exists():
        raise HTTPException(503, "Database not found")
    return get_schema_summary(DB_PATH)


class QueryRequest(BaseModel):
    question: str
    conversation_id: str | None = None


@app.post("/api/query")
def query(req: QueryRequest):
    question = req.question.strip()
    if not question:
        raise HTTPException(400, "Question cannot be empty")
    if len(question) > 1000:
        raise HTTPException(400, "Question too long (max 1000 chars)")
    return get_engine().query(question)


@app.get("/", response_class=HTMLResponse)
def index():
    html_path = Path("./index.html")
    if html_path.exists():
        return HTMLResponse(html_path.read_text())
    return HTMLResponse("<h1>Graph Query System</h1><p>index.html not found.</p>")
