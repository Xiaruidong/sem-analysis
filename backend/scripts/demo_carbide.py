# -*- coding: utf-8 -*-
"""集团需求演示:基体中二次相(碳化物)自动识别分析

流程:批量导入 jpg -> 三分量Otsu取最暗类分割 -> 逐相测量
     (像素面积/实际面积/面积占比/最大Feret直径) -> 标注图落盘 -> Excel 汇总
"""

import sys
from pathlib import Path

import cv2
import numpy as np
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from scipy import ndimage
from skimage.filters import threshold_multiotsu

from app.sem.particles import annotate_labels, measure_particles
from app.sem.sphericity import imread_gray

PIXEL_SIZE_UM = 0.8     # 标尺标定(暂按 125px=100um 假设,待确认)
MIN_AREA_PX = 50        # 最小二次相面积
OUT_DIR = Path(r"D:\vue_project\jinxiangshibie\storage\carbide_demo")


def segment_phase(img: np.ndarray):
    """三分量 Otsu 取最暗类(深腐蚀二次相),排除晶界网络"""
    ths = threshold_multiotsu(img, classes=3)
    mask = img < ths[0]
    mask = ndimage.binary_closing(mask, np.ones((5, 5)))
    mask = ndimage.binary_opening(mask, np.ones((5, 5)))
    mask = ndimage.binary_fill_holes(mask)
    labels, _ = ndimage.label(mask)
    sizes = np.bincount(labels.ravel())
    keep = sizes >= MIN_AREA_PX
    keep[0] = False
    lut = np.zeros(len(sizes), np.int32)
    lut[keep] = np.arange(1, int(keep.sum()) + 1)
    return lut[labels]


def analyze(path: str):
    g = imread_gray(path)
    h, w = g.shape
    img = g[: int(h * 0.93), :]          # 裁底部信息栏
    labels = segment_phase(img)
    n = int(labels.max())
    props = measure_particles(labels, PIXEL_SIZE_UM, exclude_border=False)
    fmax = [p["feret_max_um"] for p in props]
    per_phase = []
    for p in props:
        a_px = p["area_um2"] / PIXEL_SIZE_UM ** 2
        per_phase.append({
            "area_px": int(round(a_px)),
            "area_um2": round(float(p["area_um2"]), 2),
            "frac": a_px / img.size,
            "fmax_um": round(float(p["feret_max_um"]), 2),
        })
    return {
        "image": Path(path).name,
        "img_area_px": int(img.size),
        "img_area_um2": round(img.size * PIXEL_SIZE_UM ** 2, 1),
        "count": n,
        "mean_fmax_um": round(float(np.mean(fmax)), 2) if fmax else None,
        "phases": per_phase,
        "gray": img, "labels": labels,
    }


def main(src_dirs, out_dir: Path = OUT_DIR):
    out_dir.mkdir(parents=True, exist_ok=True)
    annot_dir = out_dir / "annotated"
    annot_dir.mkdir(exist_ok=True)

    wb = Workbook()
    ws = wb.active
    ws.title = "二次相汇总"
    head_font = Font(bold=True, color="FFFFFF")
    head_fill = PatternFill("solid", fgColor="1F6FB2")
    thin = Side(style="thin", color="C9D6E2")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    center = Alignment(horizontal="center", vertical="center")

    header = ["图像编号", "图像面积(px)", "图像面积(μm²)", "二次相总数",
              "二次相面积占比(%)", "平均最大Feret直径(μm)"]
    for c, t in enumerate(header, 1):
        cell = ws.cell(1, c, t)
        cell.font, cell.fill, cell.border, cell.alignment = head_font, head_fill, border, center
    detail = wb.create_sheet("单个二次相明细")
    dheader = ["图像编号", "二次相编号", "像素面积(px)", "实际面积(μm²)",
               "面积占比(%)", "最大Feret直径(μm)"]
    for c, t in enumerate(dheader, 1):
        cell = detail.cell(1, c, t)
        cell.font, cell.fill, cell.border, cell.alignment = head_font, head_fill, border, center

    r = 2
    dr = 2
    total = 0
    for d in src_dirs:
        for f in sorted(Path(d).glob("*.jpg")):
            res = analyze(str(f))
            total += 1
            frac_pct = sum(p["frac"] for p in res["phases"]) * 100
            row = [res["image"], res["img_area_px"], res["img_area_um2"],
                   res["count"], round(frac_pct, 3), res["mean_fmax_um"]]
            for c, v in enumerate(row, 1):
                cell = ws.cell(r, c, v)
                cell.border, cell.alignment = border, center
            r += 1
            for i, p in enumerate(res["phases"], 1):
                vals = [res["image"], i, p["area_px"], p["area_um2"],
                        round(p["frac"] * 100, 4), p["fmax_um"]]
                for c, v in enumerate(vals, 1):
                    cell = detail.cell(dr, c, v)
                    cell.border, cell.alignment = border, center
                dr += 1
            # 标注图落盘
            cv2.imencode(".png", annotate_labels(res["gray"], res["labels"]))[1].tofile(
                str(annot_dir / (Path(res["image"]).stem + "_annotated.png")))
            print(f"{res['image']}: count={res['count']} "
                  f"frac={frac_pct:.2f}% meanFmax={res['mean_fmax_um']}um")

    widths = [16, 14, 14, 12, 16, 20]
    for sheet, wcols in ((ws, widths), (detail, widths)):
        for i, wd in enumerate(wcols, 1):
            sheet.column_dimensions[get_column_letter(i)].width = wd
        sheet.freeze_panes = "A2"
    out = out_dir / "二次相分析结果.xlsx"
    wb.save(out)
    print(f"\n共 {total} 张,Excel: {out}")


if __name__ == "__main__":
    base = r"D:\vue_project\jinxiangshibie\集团总部AI软件开发需求\素材"
    # 演示:每类各取 2 张(实际支持任意批量)
    dirs = [Path(base) / "正面", Path(base) / "反面"]
    files = []
    for d in dirs:
        fs = sorted(d.glob("*.jpg"))
        files += fs[:2]
    # main 接收目录;这里直接传文件所在目录但限量,为演示简单:建临时列表
    import tempfile, shutil
    tmp = Path(tempfile.mkdtemp())
    for f in files:
        side = "F" if "正面" in str(f) else "B"   # 正面/反面 前缀防重名
        shutil.copy(f, tmp / f"{side}-{f.name}")
    main([str(tmp)])
    shutil.rmtree(tmp)
