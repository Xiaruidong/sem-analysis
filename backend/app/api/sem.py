# -*- coding: utf-8 -*-
"""
SEM 定量分析 API（一期：标定 + 颗粒形貌/粒度分布）
"""

import json
import logging
import uuid
from pathlib import Path
from typing import List, Optional

from fastapi import APIRouter, File, HTTPException, UploadFile
from pydantic import BaseModel

from app.core.config import settings
from app.core.paths import allowed_roots, ensure_allowed
from app.sem.calibration import calibrate_image
from app.sem.particles import analyze_image, particle_size_distribution

router = APIRouter()
logger = logging.getLogger(__name__)


class AnalyzeRequest(BaseModel):
    """单张/批量分析请求"""
    image_paths: List[str] = []    # BMP 路径列表
    min_area_px: int = 150         # 最小颗粒面积（像素），过滤边缘纹理碎片
    method: str = "gradient"      # "gradient" 梯度分水岭 / "otsu" 全局阈值 / "gap" 缝隙法
    min_diameter_um: Optional[float] = None  # 最小颗粒粒径（μm），按物理尺度过滤
    watershed_split: bool = True    # 分水岭拆分粘连颗粒
    brightness: str = "bright"      # bright=颗粒亮 / dark=颗粒暗
    particle_type: str = "secondary"  # secondary 二次颗粒 / primary 一次颗粒
    pixel_size_um: Optional[float] = None  # 手工标定（缺元数据时）
    bins: int = 20
    quick: bool = False            # 快速模式：跳过 Feret，只圈颗粒+面积/等效直径
    save_annotated: bool = False   # 输出红框标注图


class BatchRequest(AnalyzeRequest):
    directory: str                  # 扫描目录下所有 bmp（忽略 image_paths）


def _run_analysis(req: AnalyzeRequest) -> dict:
    results, errors = [], []
    all_diameters = []
    for path in req.image_paths:
        try:
            r = analyze_image(
                path, min_area_px=req.min_area_px,
                watershed_split=req.watershed_split, brightness=req.brightness,
                particle_type=req.particle_type, pixel_size_um=req.pixel_size_um,
                bins=req.bins, quick=req.quick, save_annotated=req.save_annotated,
                output_dir=str(Path(settings.RESULT_DIR) / "sem" / "annotated"),
                method=req.method, min_diameter_um=req.min_diameter_um)
            results.append(r)
            all_diameters.extend([p["equiv_diameter_um"] for p in r["particles"]])
        except Exception as e:  # noqa: BLE001
            logger.warning("SEM 分析失败 %s: %s", path, e)
            errors.append({"image": path, "error": str(e)})

    task_id = str(uuid.uuid4())
    payload = {
        "task_id": task_id,
        "image_count": len(results),
        "results": results,
        "errors": errors,
        "overall_psd": particle_size_distribution(all_diameters, bins=req.bins),
    }
    out = Path(settings.RESULT_DIR) / "sem" / f"{task_id}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    payload["result_file"] = str(out)
    return payload


@router.post("/sem/analyze")
async def sem_analyze(req: AnalyzeRequest):
    """分析指定的一张或多张 SEM 图像"""
    if not req.image_paths:
        raise HTTPException(400, "image_paths 不能为空")
    for p in req.image_paths:
        ensure_allowed(p, kind="图像路径")
        if not Path(p).exists():
            raise HTTPException(404, f"图像不存在: {p}")
    return _run_analysis(req)


@router.post("/sem/analyze_directory")
async def sem_analyze_directory(req: BatchRequest):
    """批量分析目录下所有 bmp（含子目录）"""
    d = ensure_allowed(req.directory, kind="目录")
    if not d.is_dir():
        raise HTTPException(404, f"目录不存在: {d}")
    bmps = sorted(d.rglob("*.bmp"))
    if not bmps:
        raise HTTPException(400, "目录下没有 bmp 文件")
    req.image_paths = [str(p) for p in bmps]
    return _run_analysis(req)


class CalibrateRequest(BaseModel):
    image_path: str


class ListRequest(BaseModel):
    directory: str
    recursive: bool = True


@router.post("/sem/list_images")
async def sem_list_images(req: ListRequest):
    """列出目录下所有 SEM 图像（返回绝对路径供 analyze 使用）"""
    d = ensure_allowed(req.directory, kind="目录")
    if not d.is_dir():
        raise HTTPException(404, f"目录不存在: {d}")
    pattern = "**/*" if req.recursive else "*"
    exts = (".bmp", ".jpg", ".jpeg", ".png", ".tif", ".tiff")
    imgs = sorted(p for p in d.glob(pattern) if p.is_file() and p.suffix.lower() in exts)
    return {
        "directory": str(d),
        "count": len(imgs),
        "images": [{"path": str(p), "name": p.name, "stem": p.stem,
                    "has_meta": p.with_suffix(".txt").exists()} for p in imgs],
    }


@router.get("/sem/list_dirs")
async def sem_list_dirs(path: str = "", only_with_images: bool = False):
    """按服务端目录树列出子目录（页面「浏览」用；浏览器拿不到服务器目录）

    path 为空：返回允许根目录列表（白名单没配时返回空，前端回退到手工输入）
    path 非空：返回该目录下的子目录，parent 只在白名单内时才给出
    """
    roots = allowed_roots()
    if not path:
        return {
            "path": "",
            "parent": None,
            "roots": [{"name": r.name or str(r), "path": str(r)} for r in roots],
            "dirs": [],
        }

    base = ensure_allowed(path, kind="目录")
    if not base.is_dir():
        raise HTTPException(404, f"目录不存在: {base}")

    dirs = []
    for p in sorted(base.iterdir()):
        if not p.is_dir() or p.name.startswith("."):
            continue
        if only_with_images and not any(p.rglob("*.bmp")):
            continue
        dirs.append({"name": p.name, "path": str(p)})

    parent = base.parent
    in_scope = not roots or any(parent == r or r in parent.parents for r in roots)
    return {
        "path": str(base),
        "parent": str(parent) if in_scope and parent != base else None,
        "roots": [{"name": r.name or str(r), "path": str(r)} for r in roots],
        "dirs": dirs,
    }


@router.post("/sem/upload")
async def sem_upload(files: List[UploadFile] = File(...)):
    """上传图像到服务端(storage/uploads),返回保存目录与文件列表"""
    import time

    exts = (".bmp", ".jpg", ".jpeg", ".png", ".tif", ".tiff")
    upload_root = (Path(settings.RESULT_DIR).parent / "uploads").resolve()
    batch_dir = upload_root / time.strftime("%Y%m%d_%H%M%S")
    batch_dir.mkdir(parents=True, exist_ok=True)
    saved, skipped = [], []
    for f in files:
        name = Path(f.filename or "").name          # 去掉可能的路径部分
        if not name or Path(name).suffix.lower() not in exts:
            skipped.append(f.filename)
            continue
        dest = batch_dir / name
        with open(dest, "wb") as out:
            while chunk := await f.read(1024 * 1024):
                out.write(chunk)
        saved.append({"path": str(dest), "name": name,
                      "has_meta": False})
    logger.info("上传 %d 张至 %s(跳过 %d)", len(saved), batch_dir, len(skipped))
    return {"directory": str(batch_dir), "saved": saved,
            "skipped": skipped, "count": len(saved)}


@router.get("/sem/thumbnail")
async def sem_thumbnail(path: str, size: int = 160):
    """本地图像缩略图(前端图像列表预览用),兼容中文路径"""
    import cv2
    import numpy as np
    from fastapi.responses import Response
    from app.sem.sphericity import SUPPORTED_EXTS

    p = ensure_allowed(path, kind="图像路径")
    if not p.is_file() or p.suffix.lower() not in SUPPORTED_EXTS:
        raise HTTPException(404, f"图像不存在: {path}")
    img = cv2.imdecode(np.fromfile(str(p), dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    if img is None:
        raise HTTPException(400, f"无法读取图像: {path}")
    h, w = img.shape[:2]
    s = max(64, min(int(size), 512))
    if max(h, w) > s:
        scale = s / max(h, w)
        img = cv2.resize(img, (max(1, int(w * scale)), max(1, int(h * scale))))
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 80])
    return Response(content=buf.tobytes(), media_type="image/jpeg")


class PhaseRequest(BaseModel):
    image_paths: List[str] = []
    pixel_size_um: Optional[float] = None  # 标尺标定(um/px);缺省仅输出像素口径
    min_area_px: int = 50                 # 最小二次相面积(像素)
    polarity: str = "dark"                # dark/bright/both/low_contrast_bright/low_contrast_bright_candidates/low_contrast_candidates(亮相+暗相候选框)
    lc_delta: float = 12.0                # 低对比亮相: 比局部背景亮多少灰度判为亮相
    info_bar_ratio: float = 0.07          # 底部信息栏裁剪比例
    export_excel: bool = True             # 按批次汇总导出 Excel


@router.post("/sem/phase")
async def sem_phase(req: PhaseRequest):
    """基体中二次相(碳化物等)自动识别:数量/面积(像素+um2)/占比/最大Feret直径"""
    from app.sem.phase import analyze_phase, export_excel
    if not req.image_paths:
        raise HTTPException(400, "image_paths 不能为空")
    for pth in req.image_paths:
        ensure_allowed(pth, kind="图像路径")
    results, errors = [], []
    out_dir = str(Path(settings.RESULT_DIR) / "sem" / "annotated")
    for path in req.image_paths:
        try:
            results.append(analyze_phase(
                path, pixel_size_um=req.pixel_size_um, min_area_px=req.min_area_px,
                polarity=req.polarity, info_bar_ratio=req.info_bar_ratio,
                lc_delta=req.lc_delta,
                save_annotated=True, output_dir=out_dir))
        except Exception as e:  # noqa: BLE001
            logger.warning("二次相分析失败 %s: %s", path, e)
            errors.append({"image": path, "error": str(e)})
    excel_path = None
    if req.export_excel and results:
        xlsx = Path(settings.RESULT_DIR) / "sem" / "excel" / \
            f"phase_{uuid.uuid4().hex[:8]}.xlsx"
        excel_path = export_excel(results, str(xlsx))
    return {
        "image_count": len(results),
        "results": [{k: v for k, v in r.items() if k != "phases"} |
                    {"phases_preview": r["phases"][:20],
                     "phase_count": len(r["phases"])} for r in results],
        "excel_path": excel_path,
        "errors": errors,
    }


class GapRequest(BaseModel):
    image_paths: List[str] = []
    method: str = "otsu"           # fixed / otsu / adaptive
    threshold: int = 100           # fixed 方法灰度阈值
    sensitivity: int = 12          # adaptive 方法局部均值偏移


@router.post("/sem/gap")
async def sem_gap(req: GapRequest):
    """粉末表面形貌图:颗粒间隙+阴影占比(俯视图,非截面孔隙率;无需标定)"""
    from app.sem.porosity import analyze_gap
    if not req.image_paths:
        raise HTTPException(400, "image_paths 不能为空")
    for pth in req.image_paths:
        ensure_allowed(pth, kind="图像路径")
    results, errors = [], []
    out_dir = str(Path(settings.RESULT_DIR) / "sem" / "annotated")
    for path in req.image_paths:
        try:
            results.append(analyze_gap(
                path, method=req.method, threshold=req.threshold,
                sensitivity=req.sensitivity,
                save_annotated=True, output_dir=out_dir))
        except Exception as e:  # noqa: BLE001
            logger.warning("间隙占比分析失败 %s: %s", path, e)
            errors.append({"image": path, "error": str(e)})
    valid = [r for r in results if r.get("gap_fraction_percent") is not None]
    overall = None
    if valid:
        vals = [r["gap_fraction_percent"] for r in valid]
        overall = {"image_count": len(valid),
                   "gap_fraction_mean": round(sum(vals) / len(vals), 2),
                   "gap_fraction_min": round(min(vals), 2),
                   "gap_fraction_max": round(max(vals), 2)}
    return {"image_count": len(results), "results": results,
            "overall": overall, "errors": errors}


class SphericityRequest(BaseModel):
    image_paths: List[str] = []
    brightness: str = "bright"      # bright 亮颗粒 / dark 暗颗粒
    h_abs: Optional[float] = None   # h-maxima 抑制阈值(px),None=自动
    min_area_px: int = 20           # 最小颗粒面积
    ar_threshold: float = 1.2       # 球形率判定:长宽比 <= 该值
    s_threshold: float = 5.0        # 真圆度判定:S(%) <= 该值(焊锡球口径)
    pixel_size_um: Optional[float] = None  # 可选,给则额外输出 μm 参数
    bins: int = 20
    tile_size: int = 0               # >0 启用滑动窗口分割(防大图小球漏检)
    overlap: int = 0                 # 窗口重叠像素,0=自动
    method: str = "watershed"        # watershed 传统分割 / sam 模型分割
    exclude_overlapped: bool = False # 剔除接触颈无暗缝的真重叠颗粒
    neck_dark_delta: int = 20        # 真重叠判定:接触颈需比边界暗的灰度级


@router.post("/sem/sphericity")
async def sem_sphericity(req: SphericityRequest):
    """球形度 / 球形率分析（比值类无量纲指标,无需像素标定）"""
    from app.sem.sphericity import analyze_sphericity, summarize
    if not req.image_paths:
        raise HTTPException(400, "image_paths 不能为空")
    for pth in req.image_paths:
        ensure_allowed(pth, kind="图像路径")
    results, errors = [], []
    for path in req.image_paths:
        try:
            results.append(analyze_sphericity(
                path, brightness=req.brightness, h_abs=req.h_abs,
                min_area_px=req.min_area_px, ar_threshold=req.ar_threshold,
                s_threshold=req.s_threshold,
                pixel_size_um=req.pixel_size_um, bins=req.bins,
                tile_size=req.tile_size, overlap=req.overlap,
                method=req.method,
                exclude_overlapped=req.exclude_overlapped,
                neck_dark_delta=req.neck_dark_delta,
                save_annotated=True,
                output_dir=str(Path(settings.RESULT_DIR) / "sem" / "annotated")))
        except Exception as e:  # noqa: BLE001
            logger.warning("球形度分析失败 %s: %s", path, e)
            errors.append({"image": path, "error": str(e)})
    return {
        "image_count": len(results),
        "results": results,
        "overall": summarize(results, ar_threshold=req.ar_threshold),
        "errors": errors,
    }


class ThicknessRequest(BaseModel):
    image_paths: List[str] = []
    orientation: str = "auto"       # auto / horizontal（界面水平）/ vertical
    pixel_size_um: Optional[float] = None


class PorosityRequest(BaseModel):
    image_paths: List[str] = []
    method: str = "fixed"           # fixed 固定阈值 / otsu / adaptive
    threshold: int = 100            # fixed 方法：低于此灰度判为黑色（孔）
    sensitivity: int = 12           # adaptive 方法：低于局部均值多少灰度判为孔
    min_diameter_um: float = 0.2
    bins: int = 20
    pixel_size_um: Optional[float] = None


@router.post("/sem/thickness")
async def sem_thickness(req: ThicknessRequest):
    """截面层厚分析（涂层厚度/膜厚/包覆层厚度）"""
    from app.sem.thickness import analyze_thickness
    if not req.image_paths:
        raise HTTPException(400, "image_paths 不能为空")
    for pth in req.image_paths:
        ensure_allowed(pth, kind="图像路径")
    results, errors = [], []
    for path in req.image_paths:
        try:
            results.append(analyze_thickness(
                path, orientation=req.orientation, pixel_size_um=req.pixel_size_um,
                save_annotated=True,
                output_dir=str(Path(settings.RESULT_DIR) / "sem" / "annotated")))
        except Exception as e:  # noqa: BLE001
            errors.append({"image": path, "error": str(e)})
    return {"image_count": len(results), "results": results, "errors": errors}


@router.post("/sem/porosity")
async def sem_porosity(req: PorosityRequest):
    """孔隙参数分析（孔隙率/孔径分布，2D 面分析法）"""
    from app.sem.porosity import analyze_porosity
    if not req.image_paths:
        raise HTTPException(400, "image_paths 不能为空")
    for pth in req.image_paths:
        ensure_allowed(pth, kind="图像路径")
    results, errors = [], []
    for path in req.image_paths:
        try:
            results.append(analyze_porosity(
                path, pixel_size_um=req.pixel_size_um, method=req.method,
                threshold=req.threshold, sensitivity=req.sensitivity,
                min_diameter_um=req.min_diameter_um, bins=req.bins,
                save_annotated=True,
                output_dir=str(Path(settings.RESULT_DIR) / "sem" / "annotated")))
        except Exception as e:  # noqa: BLE001
            errors.append({"image": path, "error": str(e)})
    return {"image_count": len(results), "results": results, "errors": errors}


class MicrostructureRequest(BaseModel):
    image_paths: List[str] = []
    t_pore: Optional[float] = None      # 孔洞灰度上限,None=自动 multiotsu
    t_gb: Optional[float] = None        # 晶界相灰度下限,None=自动
    gb_polarity: str = "bright"         # bright 晶界相较亮 / dark 较暗
    h_abs: Optional[float] = None       # 晶粒拆分抑制阈值(px),None=自动
    min_grain_area_px: int = 200        # 最小晶粒面积
    pixel_size_um: Optional[float] = None
    bins: int = 20


@router.post("/sem/microstructure")
async def sem_microstructure(req: MicrostructureRequest):
    """稀土永磁 SEM 显微组织定量(晶粒尺寸 / 主相与晶界相分数 / 孔洞 / 晶界分布)"""
    from app.sem.microstructure import analyze_microstructure, summarize_microstructure
    if not req.image_paths:
        raise HTTPException(400, "image_paths 不能为空")
    for pth in req.image_paths:
        ensure_allowed(pth, kind="图像路径")
    results, errors = [], []
    for path in req.image_paths:
        try:
            results.append(analyze_microstructure(
                path, t_pore=req.t_pore, t_gb=req.t_gb, gb_polarity=req.gb_polarity,
                h_abs=req.h_abs, min_grain_area_px=req.min_grain_area_px,
                pixel_size_um=req.pixel_size_um,
                save_annotated=True,
                output_dir=str(Path(settings.RESULT_DIR) / "sem" / "annotated")))
        except Exception as e:  # noqa: BLE001
            logger.warning("显微组织分析失败 %s: %s", path, e)
            errors.append({"image": path, "error": str(e)})
    return {
        "image_count": len(results),
        "results": results,
        "overall": summarize_microstructure(results),
        "errors": errors,
    }


@router.post("/sem/calibrate")
async def sem_calibrate(req: CalibrateRequest):
    """仅标定：返回像素尺寸与拍摄参数"""
    p = ensure_allowed(req.image_path, kind="图像路径")
    if not p.exists():
        raise HTTPException(404, "图像不存在")
    return calibrate_image(str(p))
