# -*- coding: utf-8 -*-
"""历史结果回灌:把 storage/results 下的结果 JSON 批量登记进指标库

用法(在 backend 目录):
    venv/Scripts/python.exe -m scripts.backfill_ontology [--dry-run]

数据来源:
- /api/sem/analyze 落盘的 {task_id}.json(颗粒分析,含 results[] 多图)
- 其他工具若不落盘 JSON,则只能回灌本次之后新产生的记录

回灌规则:
- 每条 JSON 展开为逐图记录(一张图 = 一条 measurement)
- 指标按 metrics.yaml 的 produced_by 映射
- 工具版本标记为 "backfill",params_hash 置 None(原始参数未保存)
"""

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.ontology import tag  # noqa: E402
from app.ontology.store import db_path, record  # noqa: E402


def iter_result_files(root: Path):
    for p in sorted(root.glob("*.json")):
        try:
            yield p, json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue


def backfill(dry_run: bool = False) -> dict:
    base = Path(__file__).resolve().parents[2] / "storage" / "results" / "sem"
    if not base.is_dir():
        return {"error": f"结果目录不存在: {base}"}

    stats = {"files": 0, "records": 0, "skipped": 0, "by_tool": {}}
    for path, data in iter_result_files(base):
        stats["files"] += 1
        results = data.get("results")
        if not isinstance(results, list):
            stats["skipped"] += 1
            continue
        for r in results:
            if not isinstance(r, dict):
                stats["skipped"] += 1
                continue
            # 判断工具类型(按结果字段特征)
            if "particle_count" in r:
                tool = "particle_analysis"
            elif "layers" in r:
                tool = "thickness_analysis"
            elif "porosity_percent" in r:
                tool = "porosity_analysis"
            elif "sphericity_mean" in r:
                tool = "sphericity_analysis"
            elif "grain_stats" in r:
                tool = "microstructure_analysis"
            else:
                stats["skipped"] += 1
                continue

            payload = dict(r)
            if not dry_run:
                tag(tool, payload, param_hash=None, tool_version="backfill")
                record(tool, {"image_path": r.get("image", "")},
                       payload["_ontology"], payload)
            stats["records"] += 1
            stats["by_tool"][tool] = stats["by_tool"].get(tool, 0) + 1
    return stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只统计不写库")
    args = ap.parse_args()
    stats = backfill(dry_run=args.dry_run)
    print("回灌完成:", json.dumps(stats, ensure_ascii=False, indent=2))
    if not args.dry_run:
        print("指标库:", db_path())


if __name__ == "__main__":
    main()
