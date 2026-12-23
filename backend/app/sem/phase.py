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


def _local_contrast_bright(img: np.ndarray, delta: float = 12.0,
                           sigma: float = 60.0,
                           min_area_px: int = 150,
                           max_area_px: int = 8000,
                           max_aspect: float = 2.2,
                           min_fill: float = 0.5) -> np.ndarray:
    """低对比亮相检测:大尺度局部对比 + 闭运算(补破损) + 形状过滤

    适用于亮相与基体灰度接近、全局阈值分不开的图(如 EE-3)。
    返回 bool 掩膜。
    """
    bg = cv2.GaussianBlur(img, (0, 0), sigma)
    diff = img.astype(np.int16) - bg.astype(np.int16)
    m = diff > delta
    m = ndimage.binary_closing(m, np.ones((7, 7)))   # 补齐破损缺口
    lab, n = ndimage.label(m)
    if n == 0:
        return np.zeros_like(m)
    sizes = np.bincount(lab.ravel())
    objs = ndimage.find_objects(lab)
    keep = np.zeros(len(sizes), bool)
    for i, sl in enumerate(objs, 1):
        if sl is None:
            continue
        hh = sl[0].stop - sl[0].start
        ww = sl[1].stop - sl[1].start
        if sizes[i] < min_area_px or sizes[i] > max_area_px:
            continue
        ar = max(hh, ww) / max(1, min(hh, ww))
        fill = sizes[i] / (hh * ww)
        if ar <= max_aspect and fill >= min_fill:
            keep[i] = True
    return keep[lab]


def find_bright_candidates(img: np.ndarray, delta: float = 8.0,
                           sigma: float = 60.0,
                           min_area_px: int = 60,
                           max_area_px: int = 20000,
                           polarity: str = "bright") -> list:
    """低对比候选框:宽松条件检出所有候选亮斑(或暗斑),不做形状过滤

    polarity: bright=比局部背景亮的候选 / dark=比局部背景暗的候选
    (delta 默认 8,不做长宽比/填充度过滤),目的是**尽量多召回**候选
    交给人工复核,不追求精确轮廓。
    返回 [{"index","polarity","bbox_px":[x0,y0,x1,y1],"area_px","peak_delta"}, ...]
    """
    bg = cv2.GaussianBlur(img, (0, 0), sigma)
    diff = img.astype(np.int16) - bg.astype(np.int16)
    signed = diff if polarity == "bright" else -diff
    m = signed > delta
    m = ndimage.binary_closing(m, np.ones((7, 7)))
    lab, n = ndimage.label(m)
    if n == 0:
        return []
    sizes = np.bincount(lab.ravel())
    objs = ndimage.find_objects(lab)
    out = []
    for i, sl in enumerate(objs, 1):
        if sl is None or sizes[i] < min_area_px or sizes[i] > max_area_px:
            continue
        ys, xs = sl
        sub = (lab[sl] == i)
        peak = float(signed[sl][sub].max()) if sub.any() else 0.0
        # 掩膜最小外接圆(比 bbox 外接圆更贴合候选实际形状)
        yy, xx = np.where(sub)
        pts = np.stack([xx + xs.start, yy + ys.start], axis=1).astype(np.float32)
        (ccx, ccy), cr = cv2.minEnclosingCircle(pts) if len(pts) else ((0, 0), 0)
        out.append({
            "polarity": polarity,
            "bbox_px": [int(xs.start), int(ys.start), int(xs.stop), int(ys.stop)],
            "circle": [round(float(ccx), 1), round(float(ccy), 1), round(float(cr), 1)],
            "area_px": int(sizes[i]),
            "peak_delta": round(peak, 1),
        })
    out.sort(key=lambda c: -c["area_px"])
    return out


def _dedupe_candidates(cands: list) -> list:
    """重叠候选去重:亮相优先, 被已选中候选覆盖(中心落在圆内)则丢弃

    亮相(相本体)优先于暗相(常是亮相的边缘/缺口/划痕), 同区域重叠时留亮相。
    同极性内按面积降序, 大候选优先。
    """
    order = sorted(cands, key=lambda c: (0 if c.get("polarity", "bright") == "bright" else 1,
                                         -c.get("area_px", 0)))
    kept = []
    for c in order:
        x0, y0, x1, y1 = c["bbox_px"]
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        dup = False
        for k in kept:
            kx0, ky0, kx1, ky1 = k["bbox_px"]
            kcx, kcy = (kx0 + kx1) / 2, (ky0 + ky1) / 2
            kr = ((kx1 - kx0) ** 2 + (ky1 - ky0) ** 2) ** 0.5 / 2
            if ((cx - kcx) ** 2 + (cy - kcy) ** 2) ** 0.5 <= kr:
                dup = True
                break
        if not dup:
            kept.append(c)
    return kept


def annotate_candidates(img: np.ndarray, candidates: list) -> np.ndarray:
    """在图上把候选用圆标出来(亮相红圆 / 暗相蓝圆 + 序号),供人工复核

    圆 = 候选 bbox 的外接圆(圆心=框中心, 半径=框对角线一半),覆盖整个候选。
    """
    vis = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
    for c in candidates:
        if c.get("circle"):
            cx, cy, r = [int(round(v)) for v in c["circle"]]
        else:
            x0, y0, x1, y1 = c["bbox_px"]
            cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
            r = int(round(((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5 / 2))
        r = max(r, 3)
        color = (0, 0, 255) if c.get("polarity", "bright") == "bright" else (255, 120, 0)
        cv2.circle(vis, (cx, cy), r, color, 2)
        cv2.putText(vis, str(c["index"]), (cx - r, max(12, cy - r - 4)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 1, cv2.LINE_AA)
    return vis


def segment_phase(img: np.ndarray, min_area_px: int = 50,
                  polarity: str = "dark",
                  bright_matrix_ratio: float = 0.5,
                  lc_delta: float = 12.0) -> tuple:
    """三分量 Otsu 取端部类;dark=最暗类(深腐蚀二次相),bright=最亮类,
    both=两端同时取(亮相+暗相),low_contrast_bright=低对比亮相
    (大尺度局部对比检测,适用于亮相与基体灰度接近、全局阈值分不开的图)

    both 模式带一个常识别断:若最亮类面积超过视场 bright_matrix_ratio
    (默认 0.5),说明亮类其实是基体(如暗相主导的图),此时自动跳过亮类,
    避免把整个基体误当亮相。

    返回 (labels, label_polarity): label_polarity 为 {label_id: 'dark'|'bright'}
    """
    ths = threshold_multiotsu(img, classes=3)
    if polarity == "low_contrast_bright":
        groups = (("bright", _local_contrast_bright(
            img, delta=lc_delta, min_area_px=min_area_px)),)
    elif polarity == "both":
        bright_mask = img > ths[-1]
        if bright_mask.mean() > bright_matrix_ratio:
            logger.info("亮类占比 %.1f%% > %.0f%%,判为基体,跳过亮相识别",
                        bright_mask.mean() * 100, bright_matrix_ratio * 100)
            groups = (("dark", img < ths[0]),)
        else:
            groups = (("dark", img < ths[0]), ("bright", bright_mask))
    elif polarity == "bright":
        groups = (("bright", img > ths[-1]),)
    else:
        groups = (("dark", img < ths[0]),)

    def clean(m):
        m = ndimage.binary_closing(m, np.ones((5, 5)))
        m = ndimage.binary_opening(m, np.ones((5, 5)))
        return ndimage.binary_fill_holes(m)

    out = np.zeros(img.shape, np.int32)
    label_polarity: Dict[int, str] = {}
    next_id = 1
    for pol, m in groups:
        labels, n = ndimage.label(clean(m))
        if n == 0:
            continue
        sizes = np.bincount(labels.ravel())
        keep = sizes >= min_area_px
        keep[0] = False
        nk = int(keep.sum())
        lut = np.zeros(n + 1, np.int32)
        lut[keep] = np.arange(next_id, next_id + nk)
        for k in range(1, n + 1):
            if keep[k]:
                label_polarity[int(lut[k])] = pol
        tmp = lut[labels]
        out = np.where(tmp > 0, tmp, out)
        next_id += nk
    return out, label_polarity


def analyze_phase(image_path: str, pixel_size_um: Optional[float] = None,
                  min_area_px: int = 50, polarity: str = "dark",
                  info_bar_ratio: float = 0.07,
                  lc_delta: float = 12.0,
                  save_annotated: bool = False,
                  output_dir: Optional[str] = None) -> Dict:
    """单张金相图二次相分析

    pixel_size_um: 标尺标定(um/px);None 时 um 尺度指标为 None,仅输出像素口径
    """
    g = imread_gray(image_path)
    h, w = g.shape
    img = g[: int(h * (1.0 - info_bar_ratio)), :]   # 裁底部信息栏

    if polarity in ("low_contrast_bright_candidates", "low_contrast_candidates"):
        return _analyze_candidates(image_path, img, info_bar_ratio,
                                   min_area_px, lc_delta, pixel_size_um,
                                   save_annotated, output_dir,
                                   include_dark=(polarity == "low_contrast_candidates"))

    labels, label_polarity = segment_phase(img, min_area_px=min_area_px,
                                           polarity=polarity, lc_delta=lc_delta)
    ps = pixel_size_um or 1.0
    props = measure_particles(labels, ps, exclude_border=False)

    phases: List[Dict] = []
    for p in props:
        a_px = p["area_um2"] / ps ** 2
        lid = int(p.get("label", 0))
        item = {
            "index": len(phases) + 1,
            "polarity": label_polarity.get(lid, polarity if polarity != "both" else "dark"),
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
                       "info_bar_ratio": info_bar_ratio,
                       "lc_delta": lc_delta if polarity == "low_contrast_bright" else None},
    }
    # 分组统计(both 模式区分亮相/暗相;单极性时只含一组)
    by_pol = {}
    for pol in ("dark", "bright"):
        grp = [p for p in phases if p["polarity"] == pol]
        if not grp:
            continue
        gv = [p[fmax_key] for p in grp]
        by_pol[pol] = {
            "count": len(grp),
            "area_fraction": round(sum(p["area_fraction"] for p in grp), 6),
            "feret_max_mean": round(float(np.mean(gv)), 2),
            "feret_max_max": round(float(np.max(gv)), 2),
        }
    result["by_polarity"] = by_pol

    if save_annotated:
        out_dir = Path(output_dir) if output_dir else Path("sem_results")
        out_dir.mkdir(parents=True, exist_ok=True)
        out_file = out_dir / f"{Path(image_path).stem}_phase.png"
        cv2.imencode(".png", annotate_labels(img, labels))[1].tofile(str(out_file))
        result["annotated_image"] = str(out_file)
    return result


def _analyze_candidates(image_path: str, img: np.ndarray, info_bar_ratio: float,
                        min_area_px: int, lc_delta: float,
                        pixel_size_um: Optional[float],
                        save_annotated: bool, output_dir: Optional[str],
                        include_dark: bool = True) -> Dict:
    """低对比候选框模式:只定位不精确测量,输出候选列表 + 圆标注图

    include_dark=True 时同时检出暗相(比局部背景暗)并统一编号;
    亮相红圈 / 暗相蓝圈。
    """
    # 候选模式优先控量: 阈值取 max(lc_delta, 14), 默认 lc_delta=12 时实际用 14
    eff_delta = max(lc_delta, 14.0)
    cands = find_bright_candidates(img, delta=eff_delta, min_area_px=min_area_px,
                                   polarity="bright")
    if include_dark:
        # 暗相单独更严: 基体划痕/污渍会产生大量暗纹碎片
        cands += find_bright_candidates(img, delta=max(eff_delta, 16.0),
                                        min_area_px=max(min_area_px, 150),
                                        polarity="dark")
    cands.sort(key=lambda c: -c["area_px"])
    cands = _dedupe_candidates(cands)
    for k, c in enumerate(cands, 1):
        c["index"] = k
    ps = pixel_size_um or 1.0
    phases = []
    for c in cands:
        x0, y0, x1, y1 = c["bbox_px"]
        ww, hh = x1 - x0, y1 - y0
        item = {
            "index": c["index"],
            "polarity": c.get("polarity", "bright"),
            "bbox_px": c["bbox_px"],
            "bbox_w_px": ww,
            "bbox_h_px": hh,
            "circle": c.get("circle"),
            "area_px": c["area_px"],
            "area_fraction": round(c["area_px"] / img.size, 6),
            "peak_delta": c["peak_delta"],
            "feret_max_px": round(max(ww, hh), 2),   # 候选框用 bbox 长边近似
        }
        if pixel_size_um:
            item["bbox_um"] = [round(v * ps, 1) for v in c["bbox_px"]]
            item["feret_max_um"] = round(max(ww, hh) * ps, 2)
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
        "candidate_mode": True,   # 标记: 候选框模式(需人工复核)
        "parameters": {"min_area_px": min_area_px,
                       "polarity": "low_contrast_candidates",
                       "info_bar_ratio": info_bar_ratio, "lc_delta": lc_delta},
    }
    by_pol = {}
    for pol in ("dark", "bright"):
        grp = [p for p in phases if p["polarity"] == pol]
        if not grp:
            continue
        gv = [p[fmax_key] for p in grp]
        by_pol[pol] = {
            "count": len(grp),
            "area_fraction": round(sum(p["area_fraction"] for p in grp), 6),
            "feret_max_mean": round(float(np.mean(gv)), 2),
            "feret_max_max": round(float(np.max(gv)), 2),
        }
    result["by_polarity"] = by_pol

    if save_annotated:
        out_dir = Path(output_dir) if output_dir else Path("sem_results")
        out_dir.mkdir(parents=True, exist_ok=True)
        out_file = out_dir / f"{Path(image_path).stem}_phase_candidates.png"
        cv2.imencode(".png", annotate_candidates(img, cands))[1].tofile(str(out_file))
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
    # 双极性(both)时增加亮相/暗相分组列
    both = any(r.get("parameters", {}).get("polarity") == "both" for r in results)
    if both:
        header += ["暗相数", "暗相面积占比(%)", "亮相数", "亮相面积占比(%)"]
    for c, t in enumerate(header, 1):
        cell = ws.cell(1, c, t)
        cell.font, cell.fill, cell.border, cell.alignment = head_font, head_fill, border, center

    detail = wb.create_sheet("单个二次相明细")
    candidates = any(r.get("candidate_mode") for r in results)
    dheader = ["图像编号", "二次相编号", "极性", "像素面积(px)", "面积占比(%)",
               "最大Feret直径(um)"]
    if candidates:
        dheader = dheader[:6] + ["候选框(x0,y0,x1,y1)", "框尺寸"]
    for c, t in enumerate(dheader, 1):
        cell = detail.cell(1, c, t)
        cell.font, cell.fill, cell.border, cell.alignment = head_font, head_fill, border, center

    # 汇总 sheet 用 result 里的 feret_max_mean(有标定时一定是 um);
    # 明细 sheet 用逐相字段(逐相只有 calibrated 时才有 um)
    fkey_summary = "feret_max_mean"
    for r, res in enumerate(results, 2):
        row = [res["title"], res["image_area_px"]]
        if calibrated:
            row.append(round(res["image_area_px"] * (res.get("pixel_size_um") or 0) ** 2, 1)
                      if res.get("pixel_size_um") else None)
        row += [res["count"], round(res["area_fraction_total"] * 100, 3), res.get(fkey_summary)]
        if both:
            bp = res.get("by_polarity") or {}
            d, b = bp.get("dark", {}), bp.get("bright", {})
            row += [d.get("count", 0), round(d.get("area_fraction", 0) * 100, 3),
                    b.get("count", 0), round(b.get("area_fraction", 0) * 100, 3)]
        for c, v in enumerate(row, 1):
            if hasattr(v, "__float__"):
                v = float(v)
            cell = ws.cell(r, c, v)
            cell.border, cell.alignment = border, center

    fkey = "feret_max_um" if calibrated else "feret_max_px"
    dr = 2
    for res in results:
        for p in res["phases"]:
            vals = [res["title"], p["index"], p.get("polarity", "dark"), p["area_px"],
                    round(p["area_fraction"] * 100, 4), p.get(fkey)]
            if candidates:
                bb = p.get("bbox_px") or []
                vals += ["(%d,%d,%d,%d)" % tuple(bb) if len(bb) == 4 else "",
                         "%sx%s" % (p.get("bbox_w_px", ""), p.get("bbox_h_px", ""))]
            for c, v in enumerate(vals, 1):
                if hasattr(v, "__float__"):
                    v = float(v)
                cell = detail.cell(dr, c, v)
                cell.border, cell.alignment = border, center
            dr += 1

    widths = [16, 14, 12, 14, 14, 14, 16, 16, 14, 16, 18]
    for sheet in (ws, detail):
        for i, wd in enumerate(widths[: len(sheet[1])], 1):
            sheet.column_dimensions[get_column_letter(i)].width = wd
        sheet.freeze_panes = "A2"
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    wb.save(out_path)
    return out_path
