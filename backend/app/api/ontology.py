# -*- coding: utf-8 -*-
"""本体接口:指标字典、实体链接、历史测量查询、溯源链

供智能体平台调用:
- GET  /api/ontology/metrics         指标字典(可带关键词过滤)
- POST /api/ontology/link            自然语言 -> 标准指标ID(实体链接)
- GET  /api/ontology/measurements    历史测量查询
- GET  /api/ontology/trace/{id}      单条测量完整溯源链
"""

import logging
from typing import Optional

from fastapi import APIRouter, HTTPException

from app.ontology import alias_index, describe_metric, formulas, link, metrics
from app.ontology import store

router = APIRouter()
logger = logging.getLogger(__name__)


@router.get("/api/ontology/metrics")
async def list_metrics(q: Optional[str] = None, tool: Optional[str] = None):
    """指标字典。q 为关键词(匹配名称/别名),tool 按产出工具过滤"""
    out = []
    for mid, m in metrics().items():
        pb = m.get("produced_by") or {}
        if tool and pb.get("tool") != tool and not pb.get("any"):
            continue
        if q:
            hay = (m.get("name", "") + " " + " ".join(m.get("aliases") or [])).lower()
            if q.lower() not in hay:
                continue
        out.append(describe_metric(mid) | {"applies_to": m.get("applies_to"),
                                           "produced_by": pb})
    return {"count": len(out), "metrics": out}


@router.get("/api/ontology/formulas")
async def list_formulas():
    """公式口径字典"""
    return {"formulas": list(formulas().values())}


@router.post("/api/ontology/link")
async def link_entities(body: dict):
    """自然语言实体链接:把口语词映射到标准 metric_id

    body: {"text": "K438 这批粉末的球形度怎么样"}
    """
    text = (body or {}).get("text") or ""
    if not text:
        raise HTTPException(400, "text 不能为空")
    hits = link(text)
    return {
        "text": text,
        "entities": [{"surface": s, "metric_id": mid,
                      "name": describe_metric(mid).get("name")} for s, mid in hits],
        "alias_count": len(alias_index()),
    }


@router.get("/api/ontology/measurements")
async def list_measurements(metric_id: Optional[str] = None,
                            tool: Optional[str] = None,
                            image: Optional[str] = None,
                            since: Optional[str] = None,
                            limit: int = 50):
    """历史测量查询(可按指标过滤)"""
    rows = store.query(metric_id=metric_id, tool=tool, image_like=image,
                       since=since, limit=min(limit, 500))
    return {"count": len(rows), "metric_id": metric_id, "measurements": rows}


@router.get("/api/ontology/trace/{measurement_id}")
async def trace_measurement(measurement_id: int):
    """单条测量的完整溯源链(数值 -> 指标 -> 公式 -> 标准 + 数据源 + 工具)"""
    t = store.trace(measurement_id)
    if not t:
        raise HTTPException(404, f"测量记录不存在: {measurement_id}")
    return t


@router.post("/api/ontology/ask")
async def ask(body: dict):
    """一句话查询(确定性组装,不依赖 LLM)

    流程:实体链接 -> 按 metric_id 查指标库 -> 汇总 -> 附带溯源
    返回结构可直接作为智能体回答的事实依据。
    """
    from app.ontology import graph as g

    text = (body or {}).get("text") or ""
    limit = int((body or {}).get("limit", 20))
    if not text:
        raise HTTPException(400, "text 不能为空")

    hits = link(text)
    if not hits:
        return {"text": text, "answer": "未识别到已知指标,可查询的指标见 /api/ontology/metrics",
                "entities": [], "evidence": []}

    evidence, sentences = [], []
    for surface, mid in hits:
        d = describe_metric(mid)
        rows = store.query(metric_id=mid, limit=limit)
        vals = [r["value"] for r in rows if isinstance(r["value"], (int, float))]
        # 图谱血缘:最近一次测量的 材料/批次/样品 链
        lineage = {}
        try:
            lin = g.metric_lineage(mid, limit=1)
            if lin.get("lineage"):
                ch = lin["lineage"][0]
                lineage = {"material": ch["material"], "batch": ch["batch"],
                           "sample": ch["sample"]}
        except Exception:  # noqa: BLE001
            pass
        item = {
            "metric_id": mid, "name": d.get("name"), "unit": d.get("unit"),
            "expression": d.get("expression"), "standards": d.get("standards"),
            "sample_count": len(vals),
            "latest": rows[0]["value"] if rows else None,
            "latest_trace_id": rows[0]["measurement_id"] if rows else None,
            "latest_image": rows[0]["image"] if rows else None,
            "lineage": lineage,
        }
        if vals:
            item.update({"min": round(min(vals), 4), "max": round(max(vals), 4),
                         "mean": round(sum(vals) / len(vals), 4)})
            sentences.append(
                f"{d.get('name')}实测 {len(vals)} 条,最新 {rows[0]['value']}"
                f"{'' if d.get('unit') in (None, 'dimensionless') else ' ' + d['unit']}"
                f"(来源 {rows[0]['image']},溯源 #{rows[0]['measurement_id']})")
        else:
            sentences.append(f"{d.get('name')}暂无历史测量记录")
        evidence.append(item)

    return {
        "text": text,
        "entities": [{"surface": s, "metric_id": m} for s, m in hits],
        "answer": ";".join(sentences),
        "evidence": evidence,
    }


# ================= 知识图接口 =================

@router.get("/api/ontology/graph/stats")
async def graph_stats():
    """图统计:节点/边数量,按类型分布"""
    from app.ontology import graph as g
    return g.stats()


@router.post("/api/ontology/graph/rebuild")
async def graph_rebuild():
    """从指标库全量重建图(新增历史数据后执行)"""
    from app.ontology import graph as g
    r = g.rebuild()
    return {"rebuilt": r, "stats": g.stats()}


@router.get("/api/ontology/graph/nodes")
async def graph_nodes(node_type: Optional[str] = None, q: Optional[str] = None,
                      limit: int = 50):
    """节点检索(按类型/关键词)"""
    from app.ontology import graph as g
    nodes = g.find_nodes(node_type, q, min(limit, 500))
    return {"count": len(nodes), "nodes": nodes}


@router.get("/api/ontology/graph/node/{gid:path}")
async def graph_node(gid: str, rel: Optional[str] = None, limit: int = 100):
    """节点邻域(出边/入边对端)"""
    from app.ontology import graph as g
    n = g.neighbors(gid, rel=rel, limit=min(limit, 500))
    if not n:
        raise HTTPException(404, f"节点不存在: {gid}")
    return n


@router.get("/api/ontology/graph/lineage")
async def graph_lineage(metric_id: str, limit: int = 20):
    """指标谱系:Metric<-Measurement<-Sample<-Batch<-Material + Formula/Standard"""
    from app.ontology import graph as g
    if metric_id not in metrics():
        raise HTTPException(404, f"未知指标: {metric_id}")
    return g.metric_lineage(metric_id, min(limit, 200))


@router.get("/api/ontology/graph/export")
async def graph_export():
    """导出 Cypher(迁移 Neo4j 用)"""
    from app.ontology import graph as g
    from fastapi.responses import PlainTextResponse
    return PlainTextResponse(g.to_cypher(), media_type="text/plain")
