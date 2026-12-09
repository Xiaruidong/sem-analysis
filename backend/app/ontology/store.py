# -*- coding: utf-8 -*-
"""指标库(Measurement Store)

把每次工具执行的结果登记为结构化记录,支撑:
- 按指标/工具/时间查询历史值
- 每个数值的完整溯源链(数据源 → 工具版本 → 参数指纹 → 公式 → 标准)

存储用 SQLite(单文件,随服务走),不引入图数据库依赖。
后续接图库时,本表即 Measurement 节点的事实来源。
"""

import hashlib
import json
import logging
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.core.config import settings

logger = logging.getLogger(__name__)

_DB_PATH: Optional[Path] = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS measurement (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at    TEXT NOT NULL,
    tool          TEXT NOT NULL,
    tool_version  TEXT,
    params_hash   TEXT,
    image_path    TEXT,
    image_name    TEXT,
    pixel_size_um REAL,
    metrics_json  TEXT,     -- {field_path: metric_id}
    values_json   TEXT,     -- {metric_id: value}
    verdict       TEXT,     -- ok / warn / error
    validations   TEXT,     -- JSON 数组
    raw_json      TEXT      -- 完整结果快照
);
CREATE INDEX IF NOT EXISTS idx_m_tool ON measurement(tool);
CREATE INDEX IF NOT EXISTS idx_m_time ON measurement(created_at);
CREATE INDEX IF NOT EXISTS idx_m_image ON measurement(image_name);
"""


def db_path() -> Path:
    global _DB_PATH
    if _DB_PATH is None:
        root = Path(settings.RESULT_DIR)
        if not root.is_absolute():
            root = (Path(__file__).resolve().parents[2] / root).resolve()
        root.mkdir(parents=True, exist_ok=True)
        _DB_PATH = root / "ontology.db"
        init_db(_DB_PATH)
    return _DB_PATH


def init_db(path: Path) -> None:
    with sqlite3.connect(str(path)) as conn:
        conn.executescript(SCHEMA)


def params_hash(params: Dict[str, Any]) -> str:
    clean = {k: v for k, v in params.items() if k != "image_path"}
    return hashlib.sha1(json.dumps(clean, sort_keys=True, ensure_ascii=False)
                        .encode()).hexdigest()[:12]


def _collect_values(payload: Dict, mapping: Dict[str, str]) -> Dict[str, Any]:
    """按 field_path -> metric_id 映射,从结果里取出数值"""
    out: Dict[str, Any] = {}
    for field, mid in mapping.items():
        cur: Any = payload
        ok = True
        for part in field.split("."):
            idx = None
            if part.endswith("]") and "[" in part:
                name, i = part[:-1].split("[")
                part, idx = name, int(i)
            if not isinstance(cur, dict):
                ok = False
                break
            cur = cur.get(part)
            if idx is not None:
                if isinstance(cur, list) and len(cur) > idx:
                    cur = cur[idx]
                else:
                    ok = False
                    break
            if cur is None:
                ok = False
                break
        if ok and isinstance(cur, (int, float)) and not isinstance(cur, bool):
            out[mid] = cur
    return out


def record(tool: str, params: Dict[str, Any], ontology: Dict[str, Any],
           payload: Dict[str, Any]) -> Optional[int]:
    """登记一条测量记录(幂等性不做,允许重复登记以便对比)"""
    try:
        path = db_path()
        mapping = ontology.get("metrics") or {}
        values = _collect_values(payload, mapping)
        image_path = params.get("image_path") or ""
        with sqlite3.connect(str(path)) as conn:
            cur = conn.execute(
                "INSERT INTO measurement(created_at, tool, tool_version, params_hash,"
                " image_path, image_name, pixel_size_um, metrics_json, values_json,"
                " verdict, validations, raw_json)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (datetime.now().isoformat(timespec="seconds"), tool,
                 ontology.get("tool_version"), ontology.get("params_hash"),
                 image_path, Path(image_path).name if image_path else "",
                 payload.get("pixel_size_um"),
                 json.dumps(mapping, ensure_ascii=False),
                 json.dumps(values, ensure_ascii=False),
                 ontology.get("verdict"),
                 json.dumps(ontology.get("validations") or [], ensure_ascii=False),
                 json.dumps(payload, ensure_ascii=False)[:20000]))
            return cur.lastrowid
    except Exception as e:  # noqa: BLE001
        logger.warning("写指标库失败: %s", e)
        return None


def query(metric_id: Optional[str] = None, tool: Optional[str] = None,
          image_like: Optional[str] = None, since: Optional[str] = None,
          limit: int = 50) -> List[Dict]:
    """查询历史测量(按指标过滤在 Python 侧做,数据量小)"""
    path = db_path()
    sql = "SELECT id, created_at, tool, tool_version, params_hash, image_name, " \
          "pixel_size_um, metrics_json, values_json, verdict, validations " \
          "FROM measurement WHERE 1=1"
    args: List[Any] = []
    if tool:
        sql += " AND tool = ?"
        args.append(tool)
    if image_like:
        sql += " AND image_name LIKE ?"
        args.append(f"%{image_like}%")
    if since:
        sql += " AND created_at >= ?"
        args.append(since)
    if metric_id:
        # 在 SQL 层过滤,避免按时间截断后丢掉早期记录
        sql += " AND values_json LIKE ?"
        args.append(f'%"{metric_id}"%')
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(max(1, min(limit, 500)))

    rows = []
    with sqlite3.connect(str(path)) as conn:
        conn.row_factory = sqlite3.Row
        for r in conn.execute(sql, args):
            values = json.loads(r["values_json"] or "{}")
            if metric_id and metric_id not in values:
                continue
            rows.append({
                "measurement_id": r["id"],
                "created_at": r["created_at"],
                "tool": r["tool"],
                "tool_version": r["tool_version"],
                "params_hash": r["params_hash"],
                "image": r["image_name"],
                "pixel_size_um": r["pixel_size_um"],
                "verdict": r["verdict"],
                "validations": json.loads(r["validations"] or "[]"),
                "value": values.get(metric_id) if metric_id else values,
            })
            if len(rows) >= limit:
                break
    return rows


def trace(measurement_id: int) -> Dict:
    """完整溯源链:数值 → 指标 → 公式 → 标准 + 数据源 + 工具参数"""
    path = db_path()
    with sqlite3.connect(str(path)) as conn:
        conn.row_factory = sqlite3.Row
        r = conn.execute("SELECT * FROM measurement WHERE id = ?",
                         (measurement_id,)).fetchone()
    if not r:
        return {}
    from app.ontology import describe_metric
    mapping = json.loads(r["metrics_json"] or "{}")
    values = json.loads(r["values_json"] or "{}")
    items = []
    for mid, v in values.items():
        d = describe_metric(mid)
        items.append({"metric_id": mid, "name": d.get("name"), "value": v,
                      "unit": d.get("unit"), "expression": d.get("expression"),
                      "standards": d.get("standards")})
    return {
        "measurement_id": r["id"],
        "created_at": r["created_at"],
        "data_source": {"image": r["image_path"], "pixel_size_um": r["pixel_size_um"]},
        "producer": {"tool": r["tool"], "tool_version": r["tool_version"],
                     "params_hash": r["params_hash"]},
        "values": items,
        "verdict": r["verdict"],
        "validations": json.loads(r["validations"] or "[]"),
    }
