# -*- coding: utf-8 -*-
"""知识图层:节点/边存储与查询

图模型(节点类型 -> 含义):
    Material    材料(NdFeB、316L、AlSi10Mg…)
    Batch       批次(图像所在目录名)
    Sample      样品/图像(单张 bmp/jpg)
    Measurement 一次工具执行(对应指标库一行)
    Metric      指标(字典中的 metric_id)
    Formula     公式口径
    Standard    标准
    Tool        分析工具
    Method      表征方法

关系:
    (Material)-[:HAS_BATCH]->(Batch)-[:HAS_SAMPLE]->(Sample)
    (Sample)-[:MEASURED_IN]->(Measurement)
    (Measurement)-[:YIELDS]->(Metric)
    (Measurement)-[:USES_TOOL]->(Tool)
    (Measurement)-[:BY_METHOD]->(Method)
    (Metric)-[:DEFINED_BY]->(Formula)-[:COMPLIES_WITH]->(Standard)

存储:SQLite node/edge 表(与指标库同文件)。
可导出 Cypher 语句直接灌入 Neo4j。
"""

import json
import logging
import sqlite3
from pathlib import Path
from typing import Dict, List, Optional

import yaml

from app.ontology import formulas, metrics
from app.ontology.store import db_path

logger = logging.getLogger(__name__)

GRAPH_SCHEMA = """
CREATE TABLE IF NOT EXISTS node (
    gid        TEXT PRIMARY KEY,          -- "{type}:{key}"
    type       TEXT NOT NULL,
    key        TEXT NOT NULL,
    name       TEXT,
    props_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_node_type ON node(type);
CREATE TABLE IF NOT EXISTS edge (
    src        TEXT NOT NULL,
    dst        TEXT NOT NULL,
    rel        TEXT NOT NULL,
    props_json TEXT,
    PRIMARY KEY (src, dst, rel)
);
CREATE INDEX IF NOT EXISTS idx_edge_src ON edge(src);
CREATE INDEX IF NOT EXISTS idx_edge_dst ON edge(dst);
"""


def _graphmap() -> Dict:
    p = Path(__file__).resolve().parent / "graphmap.yaml"
    with open(p, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def infer_material(path: str) -> tuple:
    """图像路径 -> (material_key, material_name);未匹配返回 (MAT.UNKNOWN, 未分类)"""
    for m in _graphmap().get("materials") or []:
        for kw in m.get("keywords") or []:
            kw = str(kw)
            if kw.lower() in path.lower():
                return m["key"], m["name"]
    return "MAT.UNKNOWN", "未分类"


def _conn() -> sqlite3.Connection:
    c = sqlite3.connect(str(db_path()))
    c.row_factory = sqlite3.Row
    c.executescript(GRAPH_SCHEMA)
    return c


# ---------------------------------------------------------------- 构建

def rebuild() -> Dict[str, int]:
    """全量重建图(幂等):从 measurement 表 + 字典构建节点与边"""
    gm = _graphmap()
    nodes: Dict[str, tuple] = {}   # gid -> (type, key, name, props)

    def add(gid, ntype, key, name=None, props=None):
        nodes[gid] = (ntype, key, name or key, json.dumps(props or {}, ensure_ascii=False))

    # 静态层:指标 / 公式 / 标准 / 工具 / 方法
    for mid, m in metrics().items():
        add(f"Metric:{mid}", "Metric", mid, m["name"],
            {"unit": m.get("unit"), "range": m.get("range"),
             "aliases": m.get("aliases")})
    for fid, f in formulas().items():
        add(f"Formula:{fid}", "Formula", fid, f.get("name"),
            {"expression": f.get("expression")})
        for std in f.get("standards") or []:
            add(f"Standard:{std}", "Standard", std, std)
    tools_seen = set()
    for tool, mm in (gm.get("methods") or {}).items():
        add(f"Tool:{tool}", "Tool", tool, tool)
        add(f"Method:{mm['key']}", "Method", mm["key"], mm["name"])

    edges: Dict[tuple, dict] = {}

    def link(src, dst, rel, props=None):
        edges[(src, dst, rel)] = props or {}

    # Metric -DEFINED_BY-> Formula -COMPLIES_WITH-> Standard
    for mid, m in metrics().items():
        fid = m.get("formula_id")
        if fid:
            link(f"Metric:{mid}", f"Formula:{fid}", "DEFINED_BY")
    for fid, f in formulas().items():
        for std in f.get("standards") or []:
            link(f"Formula:{fid}", f"Standard:{std}", "COMPLIES_WITH")

    # 动态层:measurement -> Sample/Batch/Material + 指标
    c = _conn()
    try:
        rows = c.execute("SELECT id, tool, image_path, image_name, values_json,"
                         " verdict, created_at, tool_version, params_hash"
                         " FROM measurement").fetchall()
    finally:
        c.close()

    for r in rows:
        vals = json.loads(r["values_json"] or "{}")
        m_gid = f"Measurement:{r['id']}"
        add(m_gid, "Measurement", str(r["id"]), f"#{r['id']} {r['tool']}",
            {"created_at": r["created_at"], "tool": r["tool"],
             "verdict": r["verdict"], "tool_version": r["tool_version"],
             "params_hash": r["params_hash"], "value_count": len(vals)})
        img = r["image_path"] or r["image_name"] or ""
        if img:
            s_gid = f"Sample:{r['image_name']}"
            add(s_gid, "Sample", r["image_name"], r["image_name"],
                {"path": img})
            link(s_gid, m_gid, "MEASURED_IN")
            # 批次 = 路径倒数第二级目录
            parts = [p for p in img.replace("\\", "/").split("/") if p]
            batch_name = parts[-2] if len(parts) >= 2 else "未分组"
            b_gid = f"Batch:{batch_name}"
            add(b_gid, "Batch", batch_name, batch_name)
            link(b_gid, s_gid, "HAS_SAMPLE")
            mat_key, mat_name = infer_material(img)
            mt_gid = f"Material:{mat_key}"
            add(mt_gid, "Material", mat_key, mat_name)
            link(mt_gid, b_gid, "HAS_BATCH")
        for mid in vals:
            if mid in metrics():
                link(m_gid, f"Metric:{mid}", "YIELDS",
                     {"value": vals[mid]})
        link(m_gid, f"Tool:{r['tool']}", "USES_TOOL")
        mm = (gm.get("methods") or {}).get(r["tool"])
        if mm:
            link(m_gid, f"Method:{mm['key']}", "BY_METHOD")

    # 落库
    c = _conn()
    try:
        with c:
            c.execute("DELETE FROM node")
            c.execute("DELETE FROM edge")
            c.executemany("INSERT OR REPLACE INTO node VALUES(?,?,?,?,?)",
                          [(gid, t, k, n, p) for gid, (t, k, n, p) in nodes.items()])
            c.executemany("INSERT OR REPLACE INTO edge VALUES(?,?,?,?)",
                          [(s, d, r, json.dumps(pr, ensure_ascii=False))
                           for (s, d, r), pr in edges.items()])
    finally:
        c.close()
    return {"nodes": len(nodes), "edges": len(edges)}


# ---------------------------------------------------------------- 查询

def stats() -> Dict:
    c = _conn()
    try:
        by_type = {r["type"]: r["n"] for r in
                   c.execute("SELECT type, COUNT(*) n FROM node GROUP BY type")}
        by_rel = {r["rel"]: r["n"] for r in
                  c.execute("SELECT rel, COUNT(*) n FROM edge GROUP BY rel")}
        return {"nodes": sum(by_type.values()), "edges": sum(by_rel.values()),
                "node_types": by_type, "relations": by_rel}
    finally:
        c.close()


def neighbors(gid: str, rel: Optional[str] = None, direction: str = "both",
              limit: int = 100) -> Dict:
    """节点邻域:节点 + 出边/入边对端"""
    c = _conn()
    try:
        node = c.execute("SELECT * FROM node WHERE gid=?", (gid,)).fetchone()
        if not node:
            return {}
        out: List[Dict] = []
        q1 = "SELECT e.rel, e.props_json p, n.* FROM edge e JOIN node n ON e.dst=n.gid" \
             " WHERE e.src=?" + (" AND e.rel=?" if rel else "")
        args1 = [gid] + ([rel] if rel else [])
        for r in c.execute(q1 + " LIMIT ?", (*args1, limit)):
            out.append(_edge(r, "out"))
        inn: List[Dict] = []
        q2 = "SELECT e.rel, e.props_json p, n.* FROM edge e JOIN node n ON e.src=n.gid" \
             " WHERE e.dst=?" + (" AND e.rel=?" if rel else "")
        args2 = [gid] + ([rel] if rel else [])
        for r in c.execute(q2 + " LIMIT ?", (*args2, limit)):
            inn.append(_edge(r, "in"))
        return {"gid": gid, "type": node["type"], "key": node["key"],
                "name": node["name"], "props": json.loads(node["props_json"] or "{}"),
                "outgoing": out, "incoming": inn}
    finally:
        c.close()


def _edge(r, direction) -> Dict:
    return {"direction": direction, "rel": r["rel"],
            "peer": {"gid": r["gid"], "type": r["type"], "name": r["name"]},
            "props": json.loads(r["p"] or "{}")}


def find_nodes(node_type: Optional[str] = None, q: Optional[str] = None,
               limit: int = 50) -> List[Dict]:
    c = _conn()
    try:
        sql, args = "SELECT * FROM node WHERE 1=1", []
        if node_type:
            sql += " AND type=?"
            args.append(node_type)
        if q:
            sql += " AND (key LIKE ? OR name LIKE ?)"
            args += [f"%{q}%", f"%{q}%"]
        return [{"gid": r["gid"], "type": r["type"], "key": r["key"],
                 "name": r["name"]} for r in c.execute(sql + " LIMIT ?", (*args, limit))]
    finally:
        c.close()


def metric_lineage(metric_id: str, limit: int = 20) -> List[Dict]:
    """指标谱系:Metric <- YIELDS <- Measurement <- Sample <- Batch <- Material
    以及 Metric -> Formula -> Standard,每条带值与时间"""
    c = _conn()
    try:
        chains = []
        q = """
        SELECT m.gid mgid, e1.props_json vp, s.name sname, s.props_json sp,
               b.name bname, mt.name matname
        FROM edge e1
        JOIN node m ON e1.src = m.gid AND m.type='Measurement'
        JOIN edge e2 ON e2.dst = m.gid AND e2.rel='MEASURED_IN'
        JOIN node s ON e2.src = s.gid
        LEFT JOIN edge e3 ON e3.dst = s.gid AND e3.rel='HAS_SAMPLE'
        LEFT JOIN node b ON e3.src = b.gid
        LEFT JOIN edge e4 ON e4.dst = b.gid AND e4.rel='HAS_BATCH'
        LEFT JOIN node mt ON e4.src = mt.gid
        WHERE e1.dst = ? AND e1.rel = 'YIELDS' LIMIT ?"""
        for r in c.execute(q, (f"Metric:{metric_id}", limit)):
            chains.append({
                "measurement": r["mgid"].split(":", 1)[1],
                "value": json.loads(r["vp"] or "{}").get("value"),
                "sample": r["sname"],
                "sample_path": json.loads(r["sp"] or "{}").get("path"),
                "batch": r["bname"], "material": r["matname"],
            })
        stds = []
        fid = metrics().get(metric_id, {}).get("formula_id")
        if fid:
            stds = formulas().get(fid, {}).get("standards") or []
        return {"metric_id": metric_id,
                "name": metrics().get(metric_id, {}).get("name"),
                "formula": fid,
                "standards": stds, "lineage": chains}
    finally:
        c.close()

def to_cypher() -> str:
    """导出 Neo4j Cypher(节点 + 关系),用于迁移到真图库"""
    c = _conn()
    try:
        lines = ["// AUTO-GENERATED by sem-service ontology graph"]
        for r in c.execute("SELECT * FROM node"):
            props = json.loads(r["props_json"] or "{}")
            props["key"], props["name"] = r["key"], r["name"]
            p = ", ".join(f"{k}: {json.dumps(v, ensure_ascii=False)}" for k, v in props.items())
            lines.append(f"MERGE (n:{r['type']} {{gid: '{r['gid']}'}}) SET n += {{{p}}};")
        for r in c.execute("SELECT * FROM edge"):
            lines.append(f"MATCH (a {{gid: '{r['src']}'}}), (b {{gid: '{r['dst']}'}}) "
                         f"MERGE (a)-[:{r['rel']}]->(b);")
        return "\n".join(lines)
    finally:
        c.close()
