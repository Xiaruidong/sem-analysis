# -*- coding: utf-8 -*-
"""稀土永磁(烧结 NdFeB 类)SEM 显微组织定量分析

针对 BSE 背散射电子像,提取需求字段:
- 晶粒(主相)尺寸:均值 / 最大 / 最小
- 主相体积分数(2D 面分数)
- 晶界相(富稀土相)体积分数、近似尺寸(平均宽度)、分布状态(连续性)
- 孔洞体积分数
- 杂质(零散亮块,可选忽略)

方法:
- 三相灰度分割:孔洞(极暗)、主相(中灰)、晶界相(亮,BSE 中富稀土相平均原子序数高)
- 高倍图像中晶界沟槽(形貌衬度,暗色网状)易与主相混淆,提供 gb_polarity 与手工阈值
- 晶粒拆分:主相掩膜距离变换 + 分水岭
- 晶界分布状态:骨架连通性 + 最大连通占比 -> 连续/部分连续/三角晶界聚集
"""

import logging
import math
from pathlib import Path
from typing import Dict, Optional

import cv2
import numpy as np
from scipy import ndimage
from skimage.feature import peak_local_max
from skimage.filters import threshold_multiotsu
from skimage.measure import regionprops
from skimage.morphology import skeletonize
from skimage.segmentation import watershed

from app.sem.particles import measure_particles
from app.sem.sphericity import imread_gray, crop_info_bar, _hist

logger = logging.getLogger(__name__)


def segment_phases(gray: np.ndarray,
                   t_pore: Optional[float] = None,
                   t_gb: Optional[float] = None,
                   gb_polarity: str = "bright",
                   pore_fill_thresh: float = 0.45,
                   min_pore_area_px: int = 80,
                   max_gb_component_frac: float = 0.005):
    """三相分割:返回 (pores, matrix, gb_phase, thresholds)

    t_pore: 孔洞上限灰度;t_gb: 晶界相下限灰度;缺省用 multiotsu 自动
    gb_polarity: bright=晶界相较亮(常规 BSE,富稀土相) / dark=较暗(衬度反常图)
    孔洞从"暗类"中筛致密连通域;细碎暗纹并回主相
    max_gb_component_frac: 单个晶界相连通域占整图面积上限,超过视为大块误判
        (腐蚀坑/缺陷边缘),并回主相
    """
    if t_pore is None or t_gb is None:
        th = threshold_multiotsu(gray, classes=3)
        t_pore = t_pore if t_pore is not None else float(th[0])
        t_gb = t_gb if t_gb is not None else float(th[1])

    dark, bright = gray < t_pore, gray >= t_gb
    if gb_polarity == "bright":
        gb = bright
        residual_dark = dark          # 暗类里找孔洞
    else:
        gb = dark
        residual_dark = bright        # 亮类里找孔洞(衬度反常)

    # 从 residual 类提取致密孔洞(环状孔:暗核+亮边,bbox 致密度放宽)
    pores = np.zeros_like(residual_dark)
    lab, n = ndimage.label(residual_dark)
    if n:
        sizes = ndimage.sum(residual_dark, lab, range(1, n + 1))
        for i in range(1, n + 1):
            if sizes[i - 1] < min_pore_area_px:
                continue
            ys, xs = np.where(lab == i)
            fill = sizes[i - 1] / ((ys.max() - ys.min() + 1) * (xs.max() - xs.min() + 1))
            if fill >= pore_fill_thresh:
                pores |= (lab == i)

    # 晶界相剔除大块误判(孤立大团=缺陷/坑边缘,非沿晶相)
    if max_gb_component_frac and gb.any():
        labg, ng = ndimage.label(gb)
        if ng:
            szg = ndimage.sum(gb, labg, range(1, ng + 1))
            bad = np.zeros(ng + 1, dtype=bool)
            bad[1:] = szg > max_gb_component_frac * gray.size
            gb = gb & ~bad[labg]

    # 基质 = 除孔洞与晶界相外的全部(含高倍图中的暗色晶界沟槽,
    # 沟槽是晶粒间的形貌凹陷,参与分水岭拆晶粒而非晶界相)
    matrix = ~(pores | gb)
    return pores, matrix, gb, {"t_pore": round(float(t_pore), 1), "t_gb": round(float(t_gb), 1)}


def segment_grains(matrix: np.ndarray, min_area_px: int = 200,
                   h_abs: Optional[float] = None, sigma_rel: float = 0.15):
    """主相掩膜内分水岭拆晶粒(粘连晶粒按距离变换峰为种子)"""
    m = ndimage.binary_opening(matrix, np.ones((3, 3)))
    m = ndimage.binary_closing(m, np.ones((3, 3)), iterations=1)
    dist = ndimage.distance_transform_edt(m)
    inner = dist[m]
    if inner.size < 100:
        return np.zeros_like(m, dtype=int)
    r = max(2.0, float(np.median(inner)) * 2.0)
    if h_abs is None:
        h_abs = max(1.5, 0.12 * r)
    smooth = ndimage.gaussian_filter(dist, max(0.8, sigma_rel * r))
    coords = peak_local_max(smooth, min_distance=max(3, int(0.3 * r)),
                            labels=m, exclude_border=False, threshold_abs=h_abs)
    if len(coords) == 0:
        lab, _ = ndimage.label(m)
        return lab
    seeds = np.zeros(smooth.shape, dtype=bool)
    seeds[tuple(coords.T)] = True
    markers, n = ndimage.label(seeds)
    lab = watershed(-smooth, markers, mask=m)
    sizes = ndimage.sum(m, lab, range(1, n + 1))
    keep = np.zeros(n + 1, dtype=bool)
    keep[1:] = sizes >= min_area_px
    lab = keep[lab] * lab
    return lab


def gb_metrics(gb: np.ndarray, pixel_size_um: Optional[float] = None) -> Dict:
    """晶界相几何:分数、平均宽度(骨架距离变换)、连续性与分布描述"""
    area_frac = float(gb.mean())
    out: Dict = {"area_fraction": round(area_frac, 4)}

    # 连续性在小间隙处会被阈值截断打断,先闭运算桥接再算连通
    gb_closed = ndimage.binary_closing(gb, structure=np.ones((3, 3)), iterations=2)
    lab, n = ndimage.label(gb_closed)
    if n == 0:
        out.update({"mean_width_um": None, "continuity": None, "distribution": "未检出"})
        return out
    sizes = ndimage.sum(gb, lab, range(1, n + 1))
    largest = float(sizes.max() / gb.sum())
    out["continuity"] = round(largest, 3)
    if largest > 0.7:
        out["distribution"] = "沿晶连续分布"
    elif largest > 0.3:
        out["distribution"] = "部分连续分布"
    else:
        out["distribution"] = "局部聚集(三角晶界为主)"

    # 平均宽度:骨架处局部宽度 = 2×骨架到边界距离
    sk = skeletonize(gb)
    if sk.sum() > 10:
        dist_inside = ndimage.distance_transform_edt(gb)
        widths = 2.0 * dist_inside[sk]
        mean_w_px = float(np.median(widths))
        out["mean_width_px"] = round(mean_w_px, 2)
        out["mean_width_um"] = (round(mean_w_px * pixel_size_um, 4)
                                if pixel_size_um else None)
    # 骨架密度(单位面积晶界长度)——反映分布疏密
    out["skeleton_density_per_px2"] = round(float(sk.sum() / gb.size), 6)
    return out


def _annotate(gray, pores, matrix, gb, labels) -> np.ndarray:
    """三相伪彩标注:孔洞=红、晶界相=黄、晶粒边界=青(封闭网格)"""
    vis = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
    vis[matrix] = np.clip(vis[matrix].astype(int) * 0.6 + (40, 70, 110), 0, 255).astype(np.uint8)
    vis[gb] = (0, 215, 235)                       # 黄(BGR)
    vis[pores] = (0, 0, 220)                      # 红
    if labels is not None and labels.max() > 0:
        from skimage.segmentation import find_boundaries
        # 晶界/沟槽像素按最近晶粒归属,使晶粒网格封闭
        filled = _fill_labels(labels, pores)
        b = find_boundaries(filled, mode="outer")
        vis[b] = (200, 180, 60)                   # 青
    return vis


def _fill_labels(labels: np.ndarray, pores: np.ndarray) -> np.ndarray:
    """把 labels 的 0 区域(晶界/沟槽)按最近晶粒填充,孔洞保持 0"""
    valid = (labels > 0) & ~pores
    if not valid.any():
        return labels
    _, inds = ndimage.distance_transform_edt(~valid, return_indices=True)
    filled = labels[tuple(inds)]
    filled[pores] = 0
    return filled


def summarize_microstructure(results) -> Dict:
    """多视场汇总:分数取平均,晶粒直径按全部晶粒合并统计"""
    valid = [r for r in results if r.get("grain_stats", {}).get("count")]
    if not valid:
        return {"field_count": 0}
    unit = "um" if valid[0].get("pixel_size_um") else "px"
    all_d = []
    for r in valid:
        h = r["grain_stats"].get("diameter_hist") or {}
        # 用均值与计数近似合并;精确分布需逐颗粒,此处按视场均值加权
        m = r["grain_stats"].get(f"diameter_mean_{unit}")
        c = r["grain_stats"]["count"]
        if m is not None:
            all_d.extend([m] * c)
    width_keys = [r["grain_boundary"].get(f"mean_width_{unit}") for r in valid]
    widths = [w for w in width_keys if w is not None]
    return {
        "field_count": len(valid),
        "total_grains": sum(r["grain_stats"]["count"] for r in valid),
        "matrix_fraction": round(float(np.mean([r["matrix_fraction"] for r in valid])), 4),
        "gb_fraction": round(float(np.mean([r["gb_fraction"] for r in valid])), 4),
        "pore_fraction": round(float(np.mean([r["pore_fraction"] for r in valid])), 4),
        f"grain_diameter_mean_{unit}": round(float(np.mean(all_d)), 3) if all_d else None,
        f"gb_mean_width_{unit}": round(float(np.mean(widths)), 4) if widths else None,
        "distributions": sorted({r["grain_boundary"].get("distribution") for r in valid} - {None}),
    }


def analyze_microstructure(image_path: str,
                           t_pore: Optional[float] = None,
                           t_gb: Optional[float] = None,
                           gb_polarity: str = "bright",
                           h_abs: Optional[float] = None,
                           min_grain_area_px: int = 200,
                           pixel_size_um: Optional[float] = None,
                           save_annotated: bool = False,
                           output_dir: Optional[str] = None) -> Dict:
    """单张 BSE 图的显微组织定量(需求字段全量输出)"""
    gray = crop_info_bar(imread_gray(image_path))
    if pixel_size_um is None:
        try:
            from app.sem.calibration import calibrate_image
            pixel_size_um = calibrate_image(image_path).get("pixel_size_um")
        except Exception:  # noqa: BLE001
            pixel_size_um = None
    pores, matrix, gb, th = segment_phases(gray, t_pore=t_pore, t_gb=t_gb,
                                           gb_polarity=gb_polarity)
    total = gray.size
    pore_frac = float(pores.sum()) / total
    matrix_frac = float(matrix.sum()) / total
    gb_frac = float(gb.sum()) / total

    gbm = gb_metrics(gb, pixel_size_um)

    labels = segment_grains(matrix, min_area_px=min_grain_area_px, h_abs=h_abs)
    grains = measure_particles(labels, pixel_size_um or 1.0, exclude_border=True)
    diam_key = "equiv_diameter_um"
    diams = [g[diam_key] for g in grains if g.get(diam_key)]
    # pixel_size_um 为空时 diams 单位是 px,字段名里注明
    unit = "um" if pixel_size_um else "px"
    grain_stats = {
        "count": len(grains),
        f"diameter_mean_{unit}": round(float(np.mean(diams)), 3) if diams else None,
        f"diameter_max_{unit}": round(float(np.max(diams)), 3) if diams else None,
        f"diameter_min_{unit}": round(float(np.min(diams)), 3) if diams else None,
        f"diameter_std_{unit}": round(float(np.std(diams)), 3) if diams else None,
        "diameter_hist": _hist(diams, 20),
    }

    annotated_path = None
    if save_annotated:
        out_dir = Path(output_dir) if output_dir else Path("sem_results")
        out_dir.mkdir(parents=True, exist_ok=True)
        out_file = out_dir / f"{Path(image_path).stem}_micro.png"
        vis = _annotate(gray, pores, matrix, gb, labels)
        cv2.imencode(".png", vis)[1].tofile(str(out_file))
        annotated_path = str(out_file)

    return {
        "image": image_path,
        "title": Path(image_path).stem,
        "pixel_size_um": pixel_size_um,
        "thresholds": th,
        "matrix_fraction": round(matrix_frac, 4),          # 主相体积分数(面分数)
        "gb_fraction": round(gb_frac, 4),                  # 晶界相体积分数
        "pore_fraction": round(pore_frac, 4),              # 孔洞体积分数
        "grain_stats": grain_stats,
        "grain_boundary": gbm,
        "parameters": {"gb_polarity": gb_polarity, "h_abs": h_abs,
                       "min_grain_area_px": min_grain_area_px},
        "annotated_image": annotated_path,
    }
