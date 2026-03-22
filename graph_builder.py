"""
graph_builder.py — Build a NetworkX graph from the SQLite database.

Node types:
  - sales_order, sales_order_item
  - billing_document, billing_document_item
  - delivery, delivery_item
  - journal_entry
  - payment
  - business_partner (customer)
  - product
  - plant

Edge types (directed):
  sales_order → sales_order_item
  sales_order_item → billing_document_item
  billing_document_item → billing_document
  billing_document → journal_entry
  journal_entry → payment
  sales_order_item → delivery_item
  delivery_item → delivery
  business_partner → sales_order
  product → sales_order_item
  plant → delivery
"""

import sqlite3
from typing import Any
import networkx as nx


def _q(conn: sqlite3.Connection, sql: str, params=()):
    conn.row_factory = sqlite3.Row
    cur = conn.execute(sql, params)
    return [dict(r) for r in cur.fetchall()]


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    res = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return res is not None


def build_graph(db_path: str) -> nx.DiGraph:
    conn = sqlite3.connect(db_path)
    G = nx.DiGraph()

    # -----------------------------------------------------------------------
    # Sales Order Headers
    # -----------------------------------------------------------------------
    if _table_exists(conn, "sales_order_headers"):
        for r in _q(conn, "SELECT * FROM sales_order_headers LIMIT 500"):
            nid = f"SO:{r.get('sales_order')}"
            G.add_node(nid, type="sales_order", label=f"SO {r.get('sales_order')}", **_clean(r))

    # -----------------------------------------------------------------------
    # Sales Order Items
    # -----------------------------------------------------------------------
    if _table_exists(conn, "sales_order_items"):
        for r in _q(conn, "SELECT * FROM sales_order_items LIMIT 2000"):
            so = r.get("sales_order")
            item = r.get("sales_order_item")
            nid = f"SOI:{so}/{item}"
            G.add_node(nid, type="sales_order_item", label=f"SOI {so}/{item}", **_clean(r))
            if so:
                so_nid = f"SO:{so}"
                if so_nid not in G:
                    G.add_node(so_nid, type="sales_order", label=f"SO {so}", sales_order=so)
                G.add_edge(so_nid, nid, relation="HAS_ITEM")

    # -----------------------------------------------------------------------
    # Billing Document Headers
    # -----------------------------------------------------------------------
    if _table_exists(conn, "billing_document_headers"):
        for r in _q(conn, "SELECT * FROM billing_document_headers LIMIT 500"):
            nid = f"BD:{r.get('billing_document')}"
            G.add_node(nid, type="billing_document", label=f"Bill {r.get('billing_document')}", **_clean(r))
            # billing → business_partner (sold_to_party)
            bp = r.get("sold_to_party")
            if bp:
                bp_nid = f"BP:{bp}"
                if bp_nid not in G:
                    G.add_node(bp_nid, type="business_partner", label=f"BP {bp}", business_partner=bp)
                G.add_edge(bp_nid, nid, relation="SOLD_TO")

    # -----------------------------------------------------------------------
    # Billing Document Items
    # -----------------------------------------------------------------------
    if _table_exists(conn, "billing_document_items"):
        for r in _q(conn, "SELECT * FROM billing_document_items LIMIT 2000"):
            bd = r.get("billing_document")
            item = r.get("billing_document_item")
            nid = f"BDI:{bd}/{item}"
            G.add_node(nid, type="billing_document_item", label=f"BDI {bd}/{item}", **_clean(r))

            # billing_item → billing_header
            if bd:
                bd_nid = f"BD:{bd}"
                if bd_nid not in G:
                    G.add_node(bd_nid, type="billing_document", label=f"Bill {bd}", billing_document=bd)
                G.add_edge(nid, bd_nid, relation="BELONGS_TO_BILLING")

            # sales_order_item → billing_item
            so = r.get("sales_order")
            soi = r.get("sales_order_item")
            if so and soi:
                soi_nid = f"SOI:{so}/{soi}"
                if soi_nid not in G:
                    G.add_node(soi_nid, type="sales_order_item", label=f"SOI {so}/{soi}", sales_order=so)
                G.add_edge(soi_nid, nid, relation="BILLED_AS")

    # -----------------------------------------------------------------------
    # Outbound Delivery Headers
    # -----------------------------------------------------------------------
    if _table_exists(conn, "outbound_delivery_headers"):
        for r in _q(conn, "SELECT * FROM outbound_delivery_headers LIMIT 500"):
            nid = f"DL:{r.get('delivery_document')}"
            G.add_node(nid, type="delivery", label=f"DL {r.get('delivery_document')}", **_clean(r))

    # -----------------------------------------------------------------------
    # Outbound Delivery Items
    # -----------------------------------------------------------------------
    if _table_exists(conn, "outbound_delivery_items"):
        for r in _q(conn, "SELECT * FROM outbound_delivery_items LIMIT 2000"):
            dl = r.get("delivery_document")
            item = r.get("delivery_document_item")
            nid = f"DLI:{dl}/{item}"
            G.add_node(nid, type="delivery_item", label=f"DLI {dl}/{item}", **_clean(r))

            # delivery_item → delivery_header
            if dl:
                dl_nid = f"DL:{dl}"
                if dl_nid not in G:
                    G.add_node(dl_nid, type="delivery", label=f"DL {dl}", delivery_document=dl)
                G.add_edge(nid, dl_nid, relation="BELONGS_TO_DELIVERY")

            # sales_order_item → delivery_item
            so = r.get("sales_order")
            soi = r.get("sales_order_item")
            if so and soi:
                soi_nid = f"SOI:{so}/{soi}"
                if soi_nid not in G:
                    G.add_node(soi_nid, type="sales_order_item", label=f"SOI {so}/{soi}", sales_order=so)
                G.add_edge(soi_nid, nid, relation="DELIVERED_AS")

    # -----------------------------------------------------------------------
    # Journal Entry Items
    # -----------------------------------------------------------------------
    if _table_exists(conn, "journal_entry_items"):
        for r in _q(conn, "SELECT * FROM journal_entry_items LIMIT 1000"):
            acc = r.get("accounting_document")
            item = r.get("ledger_g_l_line_item") or r.get("accounting_document_item") or "1"
            nid = f"JE:{acc}/{item}"
            G.add_node(nid, type="journal_entry", label=f"JE {acc}", **_clean(r))

            # billing_document → journal_entry (via accountingDocument on billing header)
            # We link via accounting_document key
            if acc:
                # find billing docs with this accounting_document
                if _table_exists(conn, "billing_document_headers"):
                    bds = _q(conn,
                        "SELECT billing_document FROM billing_document_headers WHERE accounting_document=?",
                        (acc,))
                    for bd_row in bds:
                        bd_nid = f"BD:{bd_row['billing_document']}"
                        if bd_nid not in G:
                            G.add_node(bd_nid, type="billing_document",
                                       label=f"Bill {bd_row['billing_document']}")
                        G.add_edge(bd_nid, nid, relation="POSTED_TO_JE")

    # -----------------------------------------------------------------------
    # Payments
    # -----------------------------------------------------------------------
    if _table_exists(conn, "payments"):
        for r in _q(conn, "SELECT * FROM payments LIMIT 500"):
            acc = r.get("accounting_document")
            seq = r.get("sequential_number_of_account_at_bp") or r.get("payment_id") or "1"
            nid = f"PAY:{acc}/{seq}"
            G.add_node(nid, type="payment", label=f"PAY {acc}", **_clean(r))

            # journal_entry → payment
            if acc:
                je_nodes = [n for n in G.nodes if n.startswith(f"JE:{acc}/")]
                for je_nid in je_nodes:
                    G.add_edge(je_nid, nid, relation="SETTLED_BY")

    # -----------------------------------------------------------------------
    # Business Partners
    # -----------------------------------------------------------------------
    if _table_exists(conn, "business_partners"):
        for r in _q(conn, "SELECT * FROM business_partners LIMIT 500"):
            bp = r.get("business_partner")
            nid = f"BP:{bp}"
            if nid in G:
                G.nodes[nid].update(_clean(r))
            else:
                G.add_node(nid, type="business_partner", label=f"BP {bp}", **_clean(r))

    # -----------------------------------------------------------------------
    # Products
    # -----------------------------------------------------------------------
    if _table_exists(conn, "products"):
        for r in _q(conn, "SELECT * FROM products LIMIT 500"):
            prod = r.get("product")
            nid = f"PROD:{prod}"
            G.add_node(nid, type="product", label=f"Prod {prod}", **_clean(r))

    # Link product descriptions
    if _table_exists(conn, "product_descriptions"):
        for r in _q(conn, "SELECT * FROM product_descriptions WHERE language='EN' OR language='en'"):
            prod = r.get("product")
            nid = f"PROD:{prod}"
            if nid in G:
                G.nodes[nid]["product_description"] = r.get("product_description", "")
                G.nodes[nid]["label"] = r.get("product_description") or f"Prod {prod}"

    # Link products to sales order items
    if _table_exists(conn, "sales_order_items"):
        for r in _q(conn, "SELECT sales_order, sales_order_item, material FROM sales_order_items WHERE material IS NOT NULL LIMIT 2000"):
            mat = r.get("material")
            so = r.get("sales_order")
            soi = r.get("sales_order_item")
            if mat and so and soi:
                prod_nid = f"PROD:{mat}"
                soi_nid = f"SOI:{so}/{soi}"
                if prod_nid not in G:
                    G.add_node(prod_nid, type="product", label=f"Prod {mat}", product=mat)
                if soi_nid in G:
                    G.add_edge(prod_nid, soi_nid, relation="ORDERED_IN")

    # -----------------------------------------------------------------------
    # Plants
    # -----------------------------------------------------------------------
    if _table_exists(conn, "plants"):
        for r in _q(conn, "SELECT * FROM plants LIMIT 200"):
            plant = r.get("plant")
            nid = f"PLANT:{plant}"
            G.add_node(nid, type="plant", label=f"Plant {plant}", **_clean(r))

    conn.close()
    print(f"Graph built: {G.number_of_nodes()} nodes, {G.number_of_edges()} edges")
    return G


def _clean(d: dict) -> dict:
    """Remove None values and truncate long strings for node attributes."""
    out = {}
    for k, v in d.items():
        if v is None:
            continue
        if isinstance(v, str) and len(v) > 200:
            v = v[:200]
        out[k] = str(v) if not isinstance(v, (int, float, bool)) else v
    return out


def graph_to_json(G: nx.DiGraph, limit_nodes: int = 300) -> dict:
    """Serialize graph to vis.js-compatible JSON (nodes + edges)."""
    # Color palette by node type
    type_colors = {
        "sales_order":          "#4A90D9",
        "sales_order_item":     "#7AB3E8",
        "billing_document":     "#E8A838",
        "billing_document_item":"#F0C570",
        "delivery":             "#5DBE6E",
        "delivery_item":        "#8ED49A",
        "journal_entry":        "#C97CC4",
        "payment":              "#E87575",
        "business_partner":     "#5EC8C8",
        "product":              "#F0A060",
        "plant":                "#A0A0A0",
    }
    type_shapes = {
        "sales_order":          "box",
        "billing_document":     "diamond",
        "delivery":             "ellipse",
        "journal_entry":        "hexagon",
        "payment":              "star",
        "business_partner":     "triangleDown",
        "product":              "dot",
        "plant":                "square",
    }

    # Sample nodes if too many
    nodes_to_show = list(G.nodes)[:limit_nodes]
    nodes_set = set(nodes_to_show)

    vis_nodes = []
    for nid in nodes_to_show:
        data = G.nodes[nid]
        ntype = data.get("type", "unknown")
        vis_nodes.append({
            "id": nid,
            "label": data.get("label", nid),
            "title": _node_tooltip(nid, data),
            "color": type_colors.get(ntype, "#CCCCCC"),
            "shape": type_shapes.get(ntype, "dot"),
            "group": ntype,
            "data": {k: v for k, v in data.items()},
        })

    vis_edges = []
    edge_id = 0
    for src, dst, edata in G.edges(data=True):
        if src in nodes_set and dst in nodes_set:
            vis_edges.append({
                "id": edge_id,
                "from": src,
                "to": dst,
                "label": edata.get("relation", ""),
                "arrows": "to",
            })
            edge_id += 1

    return {"nodes": vis_nodes, "edges": vis_edges}


def _node_tooltip(nid: str, data: dict) -> str:
    lines = [f"<b>{nid}</b>"]
    skip = {"label", "type"}
    for k, v in data.items():
        if k not in skip and v:
            lines.append(f"{k}: {v}")
    return "<br>".join(lines[:15])


def get_neighbors(G: nx.DiGraph, node_id: str, depth: int = 1) -> dict:
    """Return a subgraph around a node for expansion."""
    if node_id not in G:
        return {"nodes": [], "edges": []}

    neighbors = {node_id}
    frontier = {node_id}
    for _ in range(depth):
        new_frontier = set()
        for n in frontier:
            new_frontier |= set(G.predecessors(n)) | set(G.successors(n))
        neighbors |= new_frontier
        frontier = new_frontier

    subG = G.subgraph(neighbors)
    return graph_to_json(subG, limit_nodes=100)
