# -*- coding: utf-8 -*-
"""球形度 / 球形率定量分析

指标定义(与常用 CLEMEX / YS-T 报告口径一致,均无量纲):
- 球形度 S = Da / Dp
    Da = sqrt(4A/pi)  按面积算的圆当量直径
    Dp = P/pi         按周长算的圆当量直径
    等价于 S = 2*sqrt(pi*A) / P = sqrt(4*pi*A / P^2)
- 长宽比 AR = Feret_max / Feret_min
- 球形率 = 长宽比 <= ar_threshold(默认 1.2)的颗粒数占比

分割:中值滤波压制表面纹理 -> Otsu 亮颗粒前景 -> 距离变换
      -> h-maxima 抑制纹理峰 -> 分水岭拆分粘连颗粒。
球形度/球形率均为无量纲指标,没有 txt 元数据也能计算;
提供 pixel_size_um 时额外输出 μm 尺度参数。
"""

import logging
import math
from pathlib import Path
from typing import Dict, List, Optional

import cv2
import numpy as np
from scipy import ndimage
from skimage.feature import peak_local_max
from skimage.segmentation import watershed

from app.sem.particles import measure_particles

logger = logging.getLogger(__name__)

SUPPORTED_EXTS = (".bmp", ".jpg", ".jpeg", ".png", ".tif", ".tiff")


def imread_gray(path: str) -> np.ndarray:
    """读图(兼容中文路径与多种格式)"""
    img = cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    if img is None:
        raise ValueError(f"无法读取图像: {path}")
    return img


def crop_info_bar(gray: np.ndarray, default_ratio: float = 0.09) -> np.ndarray:
    """裁掉底部信息栏。

    JEOL / CLEMEX 导出图底部通常有标尺信息栏(占高度 ~9%,结构为黑底白字)。
    先检测连续纯黑行:黑边超过默认比例则按黑边裁;否则按默认比例裁。
    """
    h = gray.shape[0]
    rows = gray.mean(axis=1)
    cut = h
    for r in range(h - 1, int(h * 0.5), -1):
        if rows[r] < 15:
            cut = r
        else:
            break
    if (h - cut) / h >= default_ratio:
        return gray[:cut, :]
    return gray[: int(h * (1.0 - default_ratio)), :]


def foreground(gray: np.ndarray, brightness: str = "bright",
               median_ksize: int = 5) -> np.ndarray:
    """Otsu 提取颗粒前景。bright=颗粒比背景亮(SEM 二次电子像常规)"""
    g = cv2.medianBlur(gray, median_ksize) if median_ksize > 1 else gray
    _, b = cv2.threshold(g, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    mask = b > 0
    if brightness == "dark":
        mask = ~mask
    mask = ndimage.binary_opening(mask, np.ones((3, 3)))
    return ndimage.binary_fill_holes(mask)


def _segment_mask(mask: np.ndarray, h_abs: Optional[float] = None,
                  min_area_px: int = 20, sigma_rel: float = 0.15,
                  md_rel: float = 0.3, max_area_ratio: float = 0.05,
                  max_area_px: Optional[int] = None) -> np.ndarray:
    """在给定二值前景上做 距离变换 + h-maxima + 分水岭 拆分粘连颗粒。

    max_area_px: 单颗粒面积上限(像素),窗口模式下由调用方按整图典型颗粒
                 尺寸传入,避免"超大团聚体"阈值随窗口前景面积漂移。
    """
    if mask.mean() < 1e-4:
        return np.zeros(mask.shape, dtype=np.int32), 0

    dist = ndimage.distance_transform_edt(mask)
    inner = dist[mask]
    if inner.size < 50:
        return np.zeros(mask.shape, dtype=np.int32), 0

    # 典型颗粒尺度:内切距离中位数约为半径的一半
    r_typ = max(2.0, float(np.median(inner)) * 2.0)
    if h_abs is None:
        h_abs = max(1.5, 0.12 * r_typ)
    smooth = ndimage.gaussian_filter(dist, max(0.8, sigma_rel * r_typ))

    coords = peak_local_max(
        smooth, min_distance=max(3, int(md_rel * r_typ)),
        labels=mask, exclude_border=False, threshold_abs=h_abs,
    )
    if len(coords) == 0:
        return np.zeros(mask.shape, dtype=np.int32), 0

    markers_map = np.zeros(smooth.shape, dtype=bool)
    markers_map[tuple(coords.T)] = True
    markers, n_mark = ndimage.label(markers_map)
    labels = watershed(-smooth, markers, mask=mask).astype(np.int32)

    # 过滤碎片与未拆开的超大团聚体
    sizes = np.bincount(labels.ravel(), minlength=n_mark + 1)
    area_cap = max_area_px if max_area_px else mask.sum() * max_area_ratio
    keep = np.zeros(n_mark + 1, dtype=bool)
    keep[1:] = (sizes[1:] >= min_area_px) & (sizes[1:] <= area_cap)
    labels = np.where(keep[labels], labels, 0)

    # 连续重编号
    uniq = np.unique(labels)
    uniq = uniq[uniq > 0]
    remap = np.zeros(n_mark + 1, dtype=np.int32)
    remap[uniq] = np.arange(1, len(uniq) + 1)
    return remap[labels], len(uniq)


def segment_spheres(gray: np.ndarray, brightness: str = "bright",
                    h_abs: Optional[float] = None,
                    min_area_px: int = 20,
                    sigma_rel: float = 0.15,
                    md_rel: float = 0.3,
                    max_area_ratio: float = 0.05,
                    tile_size: int = 0,
                    overlap: int = 0) -> np.ndarray:
    """球形颗粒分割,返回标签图(0=背景)

    h_abs:        h-maxima 抑制阈值(像素)。越大越不容易把一颗颗粒拆成多块;
                  None 时按图像尺度自动取值(max(1.5, 0.12*R))
    min_area_px:  最小颗粒面积(像素)
    max_area_ratio: 超过前景总面积该比例的连通域视为未拆开的团聚体,丢弃
    tile_size:    >0 时启用滑动窗口(小图自动忽略):每个窗口独立做局部 Otsu,
                  解决大视野图边缘暗场小球被全局阈值吃掉的问题
    overlap:      相邻窗口重叠宽度(像素)。只保留完全落在窗口核心区的颗粒,
                  重叠保证跨窗颗粒在某个窗口中是完整的,从而去重不漏检
    """
    full_mask = foreground(gray, brightness=brightness)
    if full_mask.mean() < 1e-4:
        return np.zeros(gray.shape, dtype=np.int32)

    h, w = gray.shape
    use_tiles = tile_size >= 128 and (h > tile_size or w > tile_size)
    if not use_tiles:
        labels, _ = _segment_mask(full_mask, h_abs=h_abs, min_area_px=min_area_px,
                                  sigma_rel=sigma_rel, md_rel=md_rel,
                                  max_area_ratio=max_area_ratio)
        return labels

    # ---- 滑动窗口模式 ----
    # 按整图估计典型颗粒半径,窗口尺寸/重叠不足时自动放大
    dist0 = ndimage.distance_transform_edt(full_mask)
    r_typ = max(2.0, float(np.median(dist0[full_mask])) * 2.0)
    overlap = max(int(overlap), int(4 * r_typ), 64)
    tile = max(int(tile_size), 2 * overlap + 1)
    stride = tile - overlap

    out = np.zeros(gray.shape, dtype=np.int32)
    next_id = 1
    for y0 in range(0, h, stride):
        for x0 in range(0, w, stride):
            y1, x1 = min(y0 + tile, h), min(x0 + tile, w)
            # 保证窗口覆盖到图边时核心区仍前进
            y0c, x0c = min(y0, max(0, y1 - tile)), min(x0, max(0, x1 - tile))
            tile_gray = gray[y0c:y1, x0c:x1]
            if tile_gray.size == 0:
                continue
            tmask = foreground(tile_gray, brightness=brightness)
            tlabels, _ = _segment_mask(
                tmask, h_abs=h_abs, min_area_px=min_area_px, sigma_rel=sigma_rel,
                md_rel=md_rel, max_area_ratio=max_area_ratio,
                max_area_px=int(2.0 * np.pi * (2.5 * r_typ) ** 2))
            if tlabels.max() == 0:
                continue
            # 核心区(窗口中央不含 margin 的部分):只收 bbox 完全落在核心区的颗粒
            m = overlap // 2
            cy0, cx0 = y0c + m, x0c + m
            cy1, cx1 = y1 - m, x1 - m
            objs = ndimage.find_objects(tlabels)
            for i, sl in enumerate(objs, start=1):
                if sl is None:
                    continue
                by0, bx0 = sl[0].start, sl[1].start
                by1, bx1 = sl[0].stop, sl[1].stop
                if by0 >= cy0 - y0c and bx0 >= cx0 - x0c and by1 <= cy1 - y0c and bx1 <= cx1 - x0c:
                    region = (tlabels[sl] == i).astype(np.uint8)
                    patch = out[by0 + y0c:by1 + y0c, bx0 + x0c:bx1 + x0c]
                    # 核心区约束已保证不与已有颗粒重叠,直接写入
                    patch[region > 0] = next_id
                    next_id += 1
    return out


def drop_overlapped(gray: np.ndarray, labels: np.ndarray,
                    neck_dark_delta: int = 20) -> tuple:
    """剔除"真重叠"颗粒,返回(新标签图, 剔除的颗粒数)。

    判据:颗粒与邻居接触的那段边界,灰度应明显低于该颗粒其余边界
    (SEM 里真接触/重叠处没有暗缝,而正常相邻颗粒间有暗的颈部)。
    SEM 边缘亮化使颗粒边界普遍偏亮,所以必须用"接触段边界 vs
    非接触段边界"比,而不是和内部比。
    """
    if labels.max() == 0:
        return labels, 0
    # 接触掩膜:相邻像素属于不同标签
    contacts = np.zeros(labels.shape, dtype=bool)
    for ax in (0, 1):
        for fwd in (True, False):
            sl1 = [slice(None), slice(None)]
            sl2 = [slice(None), slice(None)]
            if fwd:
                sl1[ax], sl2[ax] = slice(0, -1), slice(1, None)
            else:
                sl1[ax], sl2[ax] = slice(1, None), slice(0, -1)
            a, b = labels[tuple(sl1)], labels[tuple(sl2)]
            contacts[tuple(sl1)] |= (a != b) & (a > 0) & (b > 0)

    out = labels.copy()
    dropped = 0
    objs = ndimage.find_objects(labels)
    for i, sl in enumerate(objs, start=1):
        if sl is None:
            continue
        sub = labels[sl] == i
        inter = ndimage.binary_erosion(sub, iterations=2)
        if inter.sum() < 10:
            continue  # 太小无可靠内部,保留
        bnd = sub & ~inter           # 颗粒边界环
        contact = contacts[sl] & sub
        if contact.sum() < 10 or (bnd & ~contact).sum() < 10:
            continue  # 独立颗粒或接触段过短,保留
        g_bnd = float(gray[sl][bnd & ~contact].mean())
        g_neck = float(gray[sl][contact].mean())
        if g_bnd - g_neck < neck_dark_delta:  # 接触颈不够暗 => 真重叠
            out[sl][sub] = 0
            dropped += 1
    return out, dropped


# ---------------------------------------------------------------- SAM 分割

_SAM_GEN = None


def _sam_generator():
    """懒加载 SAM 自动抠图器(vit_b,CPU 可跑,首次约 30-60s)"""
    global _SAM_GEN
    if _SAM_GEN is None:
        import torch
        from segment_anything import SamAutomaticMaskGenerator, sam_model_registry
        from app.core.config import settings

        backend_root = Path(__file__).resolve().parents[2]
        cand = [(settings.SAM_MODEL_TYPE or "default", backend_root / settings.SAM_MODEL_PATH),
                ("vit_b", backend_root / "models" / "sam_vit_b_01ec64.pth")]
        mtype, ckpt = next(((t, p) for t, p in cand if p.exists()), cand[-1])
        sam = sam_model_registry[mtype](checkpoint=str(ckpt))
        sam.to("cuda" if torch.cuda.is_available() else "cpu")
        _SAM_GEN = SamAutomaticMaskGenerator(
            sam, points_per_side=32, pred_iou_thresh=0.85,
            stability_score_thresh=0.88, min_mask_region_area=30)
    return _SAM_GEN


def segment_spheres_sam(gray: np.ndarray, brightness: str = "bright",
                        min_area_px: int = 20,
                        max_area_ratio: float = 0.1) -> np.ndarray:
    """SAM 自动分割:对重度堆叠/无暗缝粘连的传统法失效批次使用。

    返回标签图,与 segment_spheres 同口径(贴边颗粒由测量层剔除)。
    """
    gen = _sam_generator()
    rgb = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
    masks = gen.generate(rgb)
    # 极性判据用 Otsu 阈值而非全图均值:密实堆积床中颗粒占大半视场,
    # 全图均值被颗粒灰度拉高,会把偏暗的颗粒误判成背景
    t_otsu, _ = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    t_otsu = float(t_otsu)

    labels = np.zeros(gray.shape, dtype=np.int32)
    kept = []
    for m in sorted(masks, key=lambda x: -x["area"]):
        seg = m["segmentation"]
        area = int(seg.sum())
        if area < min_area_px or area > gray.size * max_area_ratio:
            continue
        g = float(gray[seg].mean())
        # 极性过滤:亮颗粒模式的掩膜均值应高于 Otsu 阈值(暗颗粒反之)
        if (brightness == "bright" and g < t_otsu) or \
           (brightness == "dark" and g > t_otsu):
            continue
        kept.append(seg)
    # 大掩膜优先写入,后写的小掩膜覆盖重叠区,保证一像素一归属
    for i, seg in enumerate(kept, start=1):
        labels[seg] = i
    return labels


def roundness_stats(labels: np.ndarray, n_diameters: int = 32) -> List[Dict]:
    """焊锡球行业真圆度口径(多向测径法):

    D = sum(Di)/n  多方向平均球径(n>=15,默认 32 方向)
    S = |Dx-Dy|/(Dx+Dy) * 100%  真圆度,越小越圆(0=正圆)
    方向直径 Di 用凸包在角度 theta_i 方向上的投影宽度(旋转卡尺)。

    返回逐颗粒 [{'D_px':..., 'S_percent':...}, ...]
    """
    from skimage.measure import regionprops

    out = []
    ang = np.deg2rad(np.arange(n_diameters) * 180.0 / n_diameters)
    for region in regionprops(labels):
        pts = region.coords[:, ::-1].astype(np.float64)   # (y,x)->(x,y)
        if pts.shape[0] < 8:
            continue
        try:
            from scipy.spatial import ConvexHull
            hull = ConvexHull(pts)
            pts = pts[hull.vertices]
        except Exception:  # noqa: BLE001
            pass
        widths = []
        for th in ang:
            proj = pts @ np.array([np.cos(th), np.sin(th)])
            widths.append(float(proj.max() - proj.min()) + 1.0)  # 像素栅格补偿
        dx = widths[0]                    # theta=0 => X 方向直径
        dy = widths[n_diameters // 2]     # theta=90° => Y 方向直径
        s = abs(dx - dy) / (dx + dy) * 100.0 if (dx + dy) > 0 else None
        if s is None:
            continue
        out.append({"D_px": float(np.mean(widths)), "S_percent": s})
    return out


def _hist(values: List[float], bins: int = 20) -> Dict:
    if not values:
        return {"edges": [], "counts": []}
    counts, edges = np.histogram(values, bins=bins)
    return {"edges": [round(float(e), 4) for e in edges],
            "counts": [int(c) for c in counts]}


def analyze_sphericity(image_path: str,
                       brightness: str = "bright",
                       h_abs: Optional[float] = None,
                       min_area_px: int = 20,
                       ar_threshold: float = 1.2,
                       s_threshold: float = 5.0,
                       pixel_size_um: Optional[float] = None,
                       bins: int = 20,
                       tile_size: int = 0,
                       overlap: int = 0,
                       method: str = "watershed",
                       exclude_overlapped: bool = False,
                       neck_dark_delta: int = 20,
                       save_annotated: bool = False,
                       output_dir: Optional[str] = None) -> Dict:
    """单张图的球形度/球形率分析

    ar_threshold: 球形率判定的长宽比阈值(<= 该值视为球形)
    s_threshold:  真圆度判定的 S 阈值(%%,<= 该值视为圆形;焊锡球行业口径)
    pixel_size_um: 可选,提供后额外输出 μm 尺度参数;球形度本身无量纲
    tile_size:    >0 启用滑动窗口分割(大视野图防小球漏检),0 为整图分割
    overlap:      窗口重叠像素;不传时按典型颗粒尺度自动取
    method:       分割后端。watershed=传统距离变换分水岭(默认,快);
                  sam=SAM 模型分割(重度堆叠/无暗缝批次,首次加载约 30-60s)
    exclude_overlapped: 剔除接触颈无暗缝的"真重叠"颗粒(2D 上无真实边界,
                  分水岭硬切不可信;重度烧结/堆叠样品建议开启)
    neck_dark_delta: 接触颈比颗粒内部暗多少灰度级才算"有缝",默认 20
    """
    gray = crop_info_bar(imread_gray(image_path))
    if method == "sam":
        labels = segment_spheres_sam(gray, brightness=brightness,
                                     min_area_px=min_area_px)
    else:
        labels = segment_spheres(gray, brightness=brightness, h_abs=h_abs,
                                 min_area_px=min_area_px, tile_size=tile_size,
                                 overlap=overlap)
    overlapped_n = 0
    if exclude_overlapped:
        labels, overlapped_n = drop_overlapped(gray, labels,
                                               neck_dark_delta=neck_dark_delta)

    # 无量纲指标不依赖标定;给 1.0 只是为了复用测量函数
    ps = measure_particles(labels, pixel_size_um or 1.0, exclude_border=True)

    sphericity = [p["sphericity_perimeter"] for p in ps if p.get("sphericity_perimeter")]
    aspect = [p["aspect_ratio"] for p in ps if p.get("aspect_ratio")]
    mean_sp = float(np.mean(sphericity)) if sphericity else None
    spherical_n = sum(1 for a in aspect if a <= ar_threshold)
    rate = spherical_n / len(aspect) if aspect else None

    # 真圆度(焊锡球行业口径:多向测径,S=|Dx-Dy|/(Dx+Dy)%%,越小越圆)
    rstats = roundness_stats(labels)
    svals = [r["S_percent"] for r in rstats]
    round_mean = float(np.mean(svals)) if svals else None
    round_yield = (sum(1 for s in svals if s <= s_threshold) / len(svals)
                   if svals else None)

    annotated_path = None
    if save_annotated:
        from app.sem.particles import annotate_labels
        out_dir = Path(output_dir) if output_dir else Path("sem_results")
        out_dir.mkdir(parents=True, exist_ok=True)
        out_file = out_dir / f"{Path(image_path).stem}_sphericity.png"
        cv2.imencode(".png", annotate_labels(gray, labels))[1].tofile(str(out_file))
        annotated_path = str(out_file)

    result = {
        "image": image_path,
        "title": Path(image_path).stem,
        "pixel_size_um": pixel_size_um,
        "count": len(ps),
        "overlapped_excluded": overlapped_n,
        "sphericity_mean": round(mean_sp, 4) if mean_sp is not None else None,
        "sphericity_median": round(float(np.median(sphericity)), 4) if sphericity else None,
        "sphericity_std": round(float(np.std(sphericity)), 4) if sphericity else None,
        "sphericity_min": round(float(np.min(sphericity)), 4) if sphericity else None,
        "sphericity_max": round(float(np.max(sphericity)), 4) if sphericity else None,
        "ar_threshold": ar_threshold,
        "spherical_count": spherical_n,
        "sphericity_rate": round(rate, 4) if rate is not None else None,
        "aspect_ratio_mean": round(float(np.mean(aspect)), 4) if aspect else None,
        "roundness_mean": round(round_mean, 3) if round_mean is not None else None,
        "roundness_median": round(float(np.median(svals)), 3) if svals else None,
        "roundness_max": round(float(np.max(svals)), 3) if svals else None,
        "s_threshold": s_threshold,
        "roundness_yield": round(round_yield, 4) if round_yield is not None else None,
        "roundness_hist": _hist(svals, bins),
        "sphericity_hist": _hist(sphericity, bins),
        "parameters": {"brightness": brightness, "h_abs": h_abs,
                       "min_area_px": min_area_px, "ar_threshold": ar_threshold,
                       "s_threshold": s_threshold,
                       "method": method, "tile_size": tile_size, "overlap": overlap,
                       "exclude_overlapped": exclude_overlapped,
                       "neck_dark_delta": neck_dark_delta},
        "annotated_image": annotated_path,
    }
    return result


def summarize(results: List[Dict], ar_threshold: float = 1.2) -> Dict:
    """多视场汇总:总平均(按颗粒加权与按视场平均两种口径都给)"""
    valid = [r for r in results if r.get("count")]
    if not valid:
        return {"field_count": 0, "total_particles": 0,
                "sphericity_mean": None, "sphericity_rate": None}
    total = sum(r["count"] for r in valid)
    # 按视场平均(与人工报表一致)
    sp_field = float(np.mean([r["sphericity_mean"] for r in valid if r["sphericity_mean"] is not None]))
    rate_field = float(np.mean([r["sphericity_rate"] for r in valid if r["sphericity_rate"] is not None]))
    # 按颗粒加权
    sp_weighted = sum(r["sphericity_mean"] * r["count"] for r in valid if r["sphericity_mean"] is not None) / total
    rate_weighted = sum(r["spherical_count"] for r in valid) / sum(
        r["count"] - (0 if r.get("sphericity_rate") is None else 0) for r in valid)
    return {
        "field_count": len(valid),
        "total_particles": total,
        "sphericity_mean": round(sp_field, 4),
        "sphericity_rate": round(rate_field, 4),
        "sphericity_mean_weighted": round(sp_weighted, 4),
        "sphericity_rate_weighted": round(rate_weighted, 4),
        "ar_threshold": ar_threshold,
        # 真圆度(焊锡球口径)按视场平均
        "roundness_mean": round(float(np.mean(
            [r["roundness_mean"] for r in valid if r.get("roundness_mean") is not None])), 3)
        if any(r.get("roundness_mean") is not None for r in valid) else None,
        "roundness_yield": round(float(np.mean(
            [r["roundness_yield"] for r in valid if r.get("roundness_yield") is not None])), 4)
        if any(r.get("roundness_yield") is not None for r in valid) else None,
        "s_threshold": valid[0].get("s_threshold") if valid else None,
    }
