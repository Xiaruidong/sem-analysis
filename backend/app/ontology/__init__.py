# -*- coding: utf-8 -*-
"""指标字典与本体校验

职责:
1. 加载 metrics.yaml / formulas.yaml(指标与公式口径)
2. 别名 -> 标准 metric_id 映射(供自然语言实体链接)
3. 工具输出自动打溯源标签(_ontology)
4. 值域校验 + 业务一致性校验(机理护栏)

设计原则:
- 公式是一等公民:每个值都带 formula_id,口径不同的数值不可直接比较
- 值域是守卫不是教条:实测会越界的指标(如球形度>1)按实测放宽范围
"""

import logging
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

logger = logging.getLogger(__name__)

_DOC_DIR = Path(__file__).resolve().parent


@lru_cache(maxsize=1)
def _load_yaml(name: str) -> Dict:
    with open(_DOC_DIR / name, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


@lru_cache(maxsize=1)
def metrics() -> Dict[str, Dict]:
    """metric_id -> 指标定义"""
    return {m["metric_id"]: m for m in _load_yaml("metrics.yaml")["metrics"]}


@lru_cache(maxsize=1)
def formulas() -> Dict[str, Dict]:
    """formula_id -> 公式定义"""
    return {f["formula_id"]: f for f in _load_yaml("formulas.yaml")["formulas"]}


@lru_cache(maxsize=1)
def constraints() -> List[Dict]:
    return _load_yaml("metrics.yaml").get("constraints", [])


@lru_cache(maxsize=1)
def alias_index() -> Dict[str, str]:
    """别名(小写) -> metric_id,用于自然语言实体链接"""
    idx: Dict[str, str] = {}
    for mid, m in metrics().items():
        idx[m["name"].lower()] = mid
        for a in m.get("aliases") or []:
            idx[str(a).strip().lower()] = mid
    return idx


# ---------------------------------------------------------------- 实体链接

def link(text: str) -> List[Tuple[str, str]]:
    """从自然语言里找指标提及,按长度降序匹配,返回 [(原文片段, metric_id)]

    轻量实现:不含分词,靠别名最长匹配;后续可替换为向量/LLM 抽取。
    """
    if not text:
        return []
    low = text.lower()
    idx = alias_index()
    hits: List[Tuple[str, str]] = []
    taken: List[Tuple[int, int]] = []
    for alias in sorted(idx, key=len, reverse=True):
        start = low.find(alias)
        while start != -1:
            end = start + len(alias)
            if not any(s < end and start < e for s, e in taken):   # 不重叠
                hits.append((text[start:end], idx[alias]))
                taken.append((start, end))
            start = low.find(alias, end)
    return sorted(hits, key=lambda h: low.find(h[0].lower()))


def metric(metric_id: str) -> Optional[Dict]:
    return metrics().get(metric_id)


def formula(formula_id: Optional[str]) -> Optional[Dict]:
    return formulas().get(formula_id) if formula_id else None


def comparable(metric_id_a: str, metric_id_b: str) -> Tuple[bool, str]:
    """两个数值是否可直接比较(核心:口径一致性)"""
    ma, mb = metric(metric_id_a), metric(metric_id_b)
    if not ma or not mb:
        return False, "未知指标"
    fa, fb = ma.get("formula_id"), mb.get("formula_id")
    if fa == fb:
        return True, "口径一致"
    fda, fdb = formula(fa) or {}, formula(fb) or {}
    if metric_id_a == metric_id_b and fa != fb:
        # 同一指标不同口径:只有当公式互相声明等价时才可比较
        if metric_id_b in (fda.get("equivalent_to") or []) or fa == fb:
            return True, "公式等价"
        return False, f"口径不同({fa} vs {fb}),不可直接比较"
    return False, f"不同指标({metric_id_a} vs {metric_id_b})"


# ---------------------------------------------------------------- 校验

def check_value(metric_id: str, value: Any) -> Dict:
    """值域校验 -> {ok, severity, messages}"""
    m = metric(metric_id)
    if not m:
        return {"ok": True, "severity": None, "messages": []}
    if value is None:
        return {"ok": True, "severity": None, "messages": []}
    msgs, severity = [], None
    lo, hi = (m.get("range") or [None, None])[:2]
    try:
        v = float(value)
    except (TypeError, ValueError):
        return {"ok": False, "severity": "error", "messages": [f"{m['name']} 非数值: {value!r}"]}
    if lo is not None and v < lo:
        msgs.append(f"{m['name']}={v} 低于下限 {lo}")
        severity = "error"
    if hi is not None and v > hi:
        msgs.append(f"{m['name']}={v} 高于上限 {hi}")
        severity = "error"
    bc = m.get("business_check") or {}
    if "max_warn" in bc and v > bc["max_warn"]:
        msgs.append(bc.get("msg", f"{m['name']} 超过经验阈值"))
        severity = severity or "warn"
    if "min_warn" in bc and v < bc["min_warn"]:
        msgs.append(bc.get("msg", f"{m['name']} 低于经验阈值"))
        severity = severity or "warn"
    return {"ok": severity is None, "severity": severity, "messages": msgs}


def _safe_eval(expr: str, ctx: Dict[str, Any]) -> bool:
    """仅允许字面量与基本运算的约束表达式求值"""
    try:
        return bool(eval(expr, {"__builtins__": {}, "abs": abs, "min": min, "max": max}, ctx))
    except Exception as e:  # noqa: BLE001
        logger.warning("约束求值失败 %s: %s", expr, e)
        return True


def check_constraints(tool: str, payload: Dict) -> List[Dict]:
    """业务一致性校验(机理护栏) -> [{rule_id, severity, message}]"""
    hits = []
    for c in constraints():
        if c.get("tool") not in (tool, "all"):
            continue
        if _safe_eval(c["expression"], payload):
            continue
        hits.append({"rule_id": c["rule_id"], "severity": c.get("severity", "warn"),
                     "message": c.get("message", "")})
    return hits


# ---------------------------------------------------------------- 打标

def _dig(payload: Dict, path: str) -> Any:
    """按 'a.b.c' 取值;支持 'layers[0].x' 形式"""
    cur: Any = payload
    for part in path.split("."):
        if cur is None:
            return None
        idx = None
        if part.endswith("]") and "[" in part:
            name, i = part[:-1].split("[")
            part, idx = name, int(i)
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit():
            cur = cur[int(part)]
        else:
            return None
        if idx is not None:
            cur = cur[idx] if isinstance(cur, list) and len(cur) > idx else None
    return cur


def tag(tool: str, payload: Dict, param_hash: Optional[str] = None,
        tool_version: str = "1.3.1") -> Dict:
    """为工具输出附加 _ontology 溯源标签

    payload 中是数值字段,按 metrics.yaml 的 produced_by 反查 metric_id;
    返回 {field_path: metric_id} 形式的映射,写入 payload["_ontology"]["metrics"]。
    同时执行值域与业务约束校验,结果写入 validations。
    """
    mapping: Dict[str, str] = {}
    validations: List[Dict] = []
    for mid, m in metrics().items():
        pb = m.get("produced_by") or {}
        if pb.get("tool") != tool and not pb.get("any"):
            continue
        field = pb.get("field")
        if not field:
            continue
        val = _dig(payload, field)
        if val is None:
            continue
        mapping[field] = mid
        chk = check_value(mid, val)
        for msg in chk["messages"]:
            validations.append({"metric_id": mid, "field": field, "value": val,
                                "severity": chk["severity"], "message": msg})

    for hit in check_constraints(tool, payload):
        validations.append({"rule_id": hit["rule_id"], "severity": hit["severity"],
                            "message": hit["message"]})

    payload["_ontology"] = {
        "tool": tool,
        "tool_version": tool_version,
        "params_hash": param_hash,
        "metrics": mapping,
        "validations": validations,
        "verdict": ("error" if any(v["severity"] == "error" for v in validations)
                    else "warn" if validations else "ok"),
    }
    return payload


def describe_metric(metric_id: str) -> Dict:
    """指标完整说明(供智能体/前端展示口径)"""
    m = metric(metric_id)
    if not m:
        return {}
    f = formula(m.get("formula_id")) or {}
    return {
        "metric_id": metric_id,
        "name": m.get("name"),
        "unit": m.get("unit"),
        "range": m.get("range"),
        "expression": f.get("expression"),
        "formula_name": f.get("name"),
        "standards": f.get("standards") or m.get("standards") or [],
        "aliases": m.get("aliases"),
    }
