# -*- coding: utf-8 -*-
"""基体中二次相(碳化物等)自动识别分析

面向金相固定处理流程图像:二次相经深腐蚀呈最暗类。
指标(与集团需求口径一致):
- 二次相数量(标记区域总数)
- 单个二次相像素面积 + 基于标定的实际面积(um^2) + 面积占比(该相像素/图像总像素)
- 单个及批次平均最大 Feret 直径(凸包精确算法)

分割:三分量 Otsu 取最暗类(排除晶界腐蚀网络) + 形态学闭开 + 填洞。
导出:按导入批次汇总 Excel(批次汇总 + 逐相明细两个 sheet)。
"""

import logging
from pathlib import Path
from typing import Dict, List, Optional

import cv2
import numpy as np
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from scipy import ndimage
from skimage.filters import threshold_multiotsu

from app.sem.particles import annotate_labels, measure_particles
from app.sem.sphericity import imread_gray

logger = logging.getLogger(__name__)

TOOL_VERSION = "1.0"


def segment_phase(img: np.ndarray, min_area_px: int = 50,
                  polarity: str = "dark") -> np.ndarray:
    """三分量 Otsu 取端部类;dark=最暗类(深腐蚀二次相),bright=最亮类"""
    ths = threshold_multiotsu(img, classes=3)
    mask = img < ths[0] if polarity == "dark" else img > ths[-1]
    mask = ndimage.binary_closing(mask, np.ones((5, 5)))
    mask = ndimage.binary_opening(mask, np.ones((5, 5)))
    mask = ndimage.binary_fill_holes(mask)
    labels, _ = ndimage.label(mask)
    sizes = np.bincount(labels.ravel())
    keep = sizes >= min_area_px
    keep[0] = False
    lut = np.zeros(len(sizes), np.int32)
    lut[keep] = np.arange(1, int(keep.sum()) + 1)
    return lut[labels]


def analyze_phase(image_path: str, pixel_size_um: Optional[float] = None,
                  min_area_px: int = 50, polarity: str = "dark",
                  info_bar_ratio: float = 0.07,
                  save_annotated: bool = False,
                  output_dir: Optional[str] = None) -> Dict:
    """单张金相图二次相分析

    pixel_size_um: 标尺标定(um/px);None 时 um 尺度指标为 None,仅输出像素口径
    """
    g = imread_gray(image_path)
    h, w = g.shape
    img = g[: int(h * (1.0 - info_bar_ratio)), :]   # 裁底部信息栏
    labels = segment_phase(img, min_area_px=min_area_px, polarity=polarity)
    ps = pixel_size_um or 1.0
    props = measure_particles(labels, ps, exclude_border=False)

    phases: List[Dict] = []
    for p in props:
        a_px = p["area_um2"] / ps ** 2
        item = {
            "index": len(phases) + 1,
            "area_px": int(round(a_px)),
            "area_fraction": round(a_px / img.size, 6),
            "feret_max_px": round(float(p["feret_max_um"]) / ps, 2),
        }
        if pixel_size_um:
            item["area_um2"] = round(float(p["area_um2"]), 2)
            item["feret_max_um"] = round(float(p["feret_max_um"]), 2)
        phases.append(item)

    fmax_key = "feret_max_um" if pixel_size_um else "feret_max_px"
    fvals = [p[fmax_key] for p in phases]
    result = {
        "image": image_path,
        "title": Path(image_path).stem,
        "pixel_size_um": pixel_size_um,
        "image_area_px": int(img.size),
        "count": len(phases),
        "area_fraction_total": round(sum(p["area_fraction"] for p in phases), 6),
        "feret_max_mean": round(float(np.mean(fvals)), 2) if fvals else None,
        "feret_max_min": round(float(np.min(fvals)), 2) if fvals else None,
        "feret_max_max": round(float(np.max(fvals)), 2) if fvals else None,
        "feret_unit": "um" if pixel_size_um else "px",
        "phases": phases,
        "parameters": {"min_area_px": min_area_px, "polarity": polarity,
                       "info_bar_ratio": info_bar_ratio},
    }

    if save_annotated:
        out_dir = Path(output_dir) if output_dir else Path("sem_results")
        out_dir.mkdir(parents=True, exist_ok=True)
        out_file = out_dir / f"{Path(image_path).stem}_phase.png"
        cv2.imencode(".png", annotate_labels(img, labels))[1].tofile(str(out_file))
        result["annotated_image"] = str(out_file)
    return result


def export_excel(results: List[Dict], out_path: str) -> str:
    """按批次汇总导出 Excel:sheet1 批次汇总 / sheet2 逐相明细"""
    wb = Workbook()
    ws = wb.active
    ws.title = "二次相汇总"
    head_font = Font(bold=True, color="FFFFFF")
    head_fill = PatternFill("solid", fgColor="1F6FB2")
    thin = Side(style="thin", color="C9D6E2")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    center = Alignment(horizontal="center", vertical="center")

    calibrated = any(r.get("pixel_size_um") for r in results)
    header = ["图像编号", "图像面积(px)", "二次相总数", "二次相面积占比(%)",
              "平均最大Feret直径(um)"]
    if calibrated:
        header.insert(2, "图像面积(um^2)")
    for c, t in enumerate(header, 1):
        cell = ws.cell(1, c, t)
        cell.font, cell.fill, cell.border, cell.alignment = head_font, head_fill, border, center

    detail = wb.create_sheet("单个二次相明细")
    dheader = ["图像编号", "二次相编号", "像素面积(px)", "面积占比(%)",
               "最大Feret直径(um)"]
    for c, t in enumerate(dheader, 1):
        cell = detail.cell(1, c, t)
        cell.font, cell.fill, cell.border, cell.alignment = head_font, head_fill, border, center

    fkey = "feret_max_um" if calibrated else "feret_max_px"
    for r, res in enumerate(results, 2):
        row = [res["title"], res["image_area_px"]]
        if calibrated:
            row.append(round(res["image_area_px"] * (res.get("pixel_size_um") or 0) ** 2, 1)
                      if res.get("pixel_size_um") else None)
        row += [res["count"], round(res["area_fraction_total"] * 100, 3), res.get(fkey)]
        for c, v in enumerate(row, 1):
            cell = ws.cell(r, c, v)
            cell.border, cell.alignment = border, center

    dr = 2
    for res in results:
        for p in res["phases"]:
            vals = [res["title"], p["index"], p["area_px"],
                    round(p["area_fraction"] * 100, 4), p.get(fkey)]
            for c, v in enumerate(vals, 1):
                cell = detail.cell(dr, c, v)
                cell.border, cell.alignment = border, center
            dr += 1

    widths = [16, 14, 14, 12, 18, 20]
    for sheet in (ws, detail):
        for i, wd in enumerate(widths[: len(sheet[1])], 1):
            sheet.column_dimensions[get_column_letter(i)].width = wd
        sheet.freeze_panes = "A2"
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    wb.save(out_path)
    return out_path
