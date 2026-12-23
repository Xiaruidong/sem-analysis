# -*- coding: utf-8 -*-
"""
智能体工具统一入口

POST /api/tools/list    -> 可用工具清单 + 参数 Schema(供智能体平台自动接入)
POST /api/tools/execute -> 统一执行入口 {"tool": "...", "params": {...}}

三个工具复用 app/sem 既有算法,结果为 JSON 可序列化结构;
标注图落盘 storage/results,返回相对 URL(/results/...)供调用方下载。
"""

import logging
from pathlib import Path
from urllib.parse import quote
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.core.config import settings

router = APIRouter()
logger = logging.getLogger(__name__)

RESULT_ROOT = Path(settings.RESULT_DIR)

# 工具定义:名称 / 描述 / 参数 Schema(JSON Schema 子集,可直接导入智能体平台)
TOOL_DEFS: Dict[str, Dict[str, Any]] = {
    "particle_analysis": {
        "description": "粉末颗粒形貌与粒度分析:分割颗粒并输出颗粒数、等效直径、长径比、圆度、粒度分布 D10/D50/D90",
        "params_schema": {
            "type": "object",
            "properties": {
                "image_path": {"type": "string", "description": "SEM 图像(BMP)绝对路径"},
                "method": {"type": "string", "enum": ["gradient", "otsu", "gap"], "default": "gradient", "description": "分割方法"},
                "brightness": {"type": "string", "enum": ["bright", "dark"], "default": "bright", "description": "颗粒亮/暗"},
                "watershed_split": {"type": "boolean", "default": True, "description": "分水岭拆分粘连颗粒"},
                "min_area_px": {"type": "integer", "default": 150, "description": "最小颗粒面积(像素)"},
                "min_diameter_um": {"type": "number", "description": "最小颗粒粒径(μm),可选"},
                "pixel_size_um": {"type": "number", "description": "手工指定像素尺寸(μm/px),缺省自动标定"},
                "bins": {"type": "integer", "default": 20, "description": "粒度直方图分箱数"},
            },
            "required": ["image_path"],
        },
    },
    "thickness_analysis": {
        "description": "涂层/膜厚分析:截面图自动识别层结构,亚像素边界定位,多点统计输出厚度均值±标准差与 CV",
        "params_schema": {
            "type": "object",
            "properties": {
                "image_path": {"type": "string", "description": "截面 SEM 图像(BMP)绝对路径"},
                "orientation": {"type": "string", "enum": ["auto", "horizontal", "vertical"], "default": "auto", "description": "界面方向"},
                "pixel_size_um": {"type": "number", "description": "手工指定像素尺寸(μm/px),缺省自动标定"},
            },
            "required": ["image_path"],
        },
    },
    "porosity_analysis": {
        "description": "孔隙参数分析:2D 面分析法输出孔隙率与孔径分布 D10/D50/D90",
        "params_schema": {
            "type": "object",
            "properties": {
                "image_path": {"type": "string", "description": "SEM 图像(BMP)绝对路径"},
                "method": {"type": "string", "enum": ["fixed", "otsu", "adaptive"], "default": "fixed", "description": "二值化方法"},
                "threshold": {"type": "integer", "default": 100, "description": "fixed 方法灰度阈值"},
                "sensitivity": {"type": "integer", "default": 12, "description": "adaptive 方法局部均值偏移"},
                "min_diameter_um": {"type": "number", "default": 0.2, "description": "最小孔径(μm)"},
                "pixel_size_um": {"type": "number", "description": "手工指定像素尺寸(μm/px),缺省自动标定"},
                "bins": {"type": "integer", "default": 20},
            },
            "required": ["image_path"],
        },
    },
    "sphericity_analysis": {
        "description": "球形度/球形率分析:输出颗粒球形度(周长法,Da/Dp)、球形率(长宽比<=1.2占比)及各视场汇总,无需像素标定",
        "params_schema": {
            "type": "object",
            "properties": {
                "image_path": {"type": "string", "description": "SEM 图像绝对路径,支持 bmp/jpg/png/tif"},
                "brightness": {"type": "string", "enum": ["bright", "dark"], "default": "bright", "description": "颗粒亮/暗"},
                "h_abs": {"type": "number", "description": "分水岭抑制阈值(像素),越大越不易拆分;缺省自动"},
                "min_area_px": {"type": "integer", "default": 20, "description": "最小颗粒面积(像素)"},
                "ar_threshold": {"type": "number", "default": 1.2, "description": "球形率判定阈值:长宽比<=该值视为球形"},
                "s_threshold": {"type": "number", "default": 5.0, "description": "真圆度判定阈值(%%):S=|Dx-Dy|/(Dx+Dy)<=该值视为圆形(焊锡球口径)"},
                "pixel_size_um": {"type": "number", "description": "可选,提供后额外输出 μm 参数"},
                "bins": {"type": "integer", "default": 20},
                "tile_size": {"type": "integer", "default": 0, "description": ">0 启用滑动窗口分割(大视野图防小球漏检/粘连拆分更稳),如 1024"},
                "overlap": {"type": "integer", "default": 0, "description": "窗口重叠像素,0=按颗粒尺度自动"},
                "method": {"type": "string", "enum": ["watershed", "sam"], "default": "watershed", "description": "分割后端:sam 为模型分割,重度堆叠/无暗缝粘连批次(如 TJPAG018)建议用 sam;CPU 下单图约 3-4 分钟"},
                "exclude_overlapped": {"type": "boolean", "default": False, "description": "剔除真重叠颗粒(接触颈无暗缝,分水岭硬切不可信);重度烧结/堆叠样品建议开启"},
                "neck_dark_delta": {"type": "integer", "default": 20, "description": "真重叠判定阈值:接触颈需比颗粒其余边界暗的灰度级数"},
            },
            "required": ["image_path"],
        },
    },
    "microstructure_analysis": {
        "description": "稀土永磁(NdFeB类)SEM显微组织定量:晶粒尺寸(均值/最大/最小)、主相与晶界相体积分数、晶界相宽度与分布状态、孔洞体积分数",
        "params_schema": {
            "type": "object",
            "properties": {
                "image_path": {"type": "string", "description": "BSE 背散射图像绝对路径"},
                "gb_polarity": {"type": "string", "enum": ["bright", "dark"], "default": "bright", "description": "晶界相相对亮/暗"},
                "t_pore": {"type": "number", "description": "孔洞灰度上限,缺省自动"},
                "t_gb": {"type": "number", "description": "晶界相灰度下限,缺省自动"},
                "h_abs": {"type": "number", "description": "晶粒拆分强度,缺省自动"},
                "min_grain_area_px": {"type": "integer", "default": 200},
                "pixel_size_um": {"type": "number", "description": "手工标定;缺省读元数据"},
            },
            "required": ["image_path"],
        },
    },
    "phase_analysis": {
        "description": "基体中二次相(碳化物等)自动识别:金相图自动标记二次相,输出数量、单个二次相像素面积/实际面积(um2)/面积占比、最大Feret直径(逐相+平均)",
        "params_schema": {
            "type": "object",
            "properties": {
                "image_path": {"type": "string", "description": "金相图像绝对路径(jpg)"},
                "pixel_size_um": {"type": "number", "description": "标尺标定(um/px);缺省仅输出像素口径"},
                "min_area_px": {"type": "integer", "default": 50, "description": "最小二次相面积(像素)"},
                "polarity": {"type": "string", "enum": ["dark", "bright", "both", "low_contrast_bright", "low_contrast_bright_candidates", "low_contrast_candidates"], "default": "dark", "description": "二次相极性: dark=最暗类/bright=最亮类/both=亮相+暗相/low_contrast_bright=低对比亮相/low_contrast_bright_candidates=低对比亮相候选框/low_contrast_candidates=低对比亮相+暗相候选框(圆标记,人工复核)"},
                "lc_delta": {"type": "number", "default": 12.0, "description": "低对比亮相: 比局部背景亮多少灰度判为亮相"},
            },
            "required": ["image_path"],
        },
    },
    "gap_analysis": {
        "description": "粉末表面形貌图颗粒间隙占比:俯视 SEM 图中颗粒间暗区(间隙+阴影)面积占比,反映堆积密实程度;无需像素标定",
        "params_schema": {
            "type": "object",
            "properties": {
                "image_path": {"type": "string", "description": "SEM 表面形貌图像绝对路径"},
                "method": {"type": "string", "enum": ["otsu", "fixed", "adaptive"], "default": "otsu", "description": "暗区分割方法"},
                "threshold": {"type": "integer", "default": 100, "description": "fixed 方法的灰度阈值"},
                "sensitivity": {"type": "integer", "default": 12, "description": "adaptive 方法的局部均值偏移"},
            },
            "required": ["image_path"],
        },
    },
}


TOOL_VERSION = "1.5"


def _params_hash(params: Dict[str, Any]) -> str:
    """参数指纹(排除图像路径):同一参数的多次结果可归并"""
    from app.ontology.store import params_hash
    return params_hash(params or {})


class ExecuteRequest(BaseModel):
    tool: str
    params: Dict[str, Any] = {}
    save_annotated: bool = True  # 默认生成标注图并返回下载 URL


def _rel_url(abs_path: Optional[str]) -> Optional[str]:
    """标注图绝对路径 -> /results 静态相对 URL(URL 编码,兼容空格与中文)"""
    if not abs_path:
        return None
    try:
        rel = Path(abs_path).resolve().relative_to(RESULT_ROOT.resolve()).as_posix()
        return "/results/" + quote(rel, safe="/")
    except ValueError:
        return None


def _run_tool(tool: str, params: Dict[str, Any], save_annotated: bool) -> Dict[str, Any]:
    image_path = params.get("image_path")
    if not image_path:
        raise HTTPException(400, "params.image_path 不能为空")
    if not Path(image_path).is_file():
        raise HTTPException(404, f"图像不存在: {image_path}")

    out_dir = str(RESULT_ROOT / "sem" / "tools")

    if tool == "particle_analysis":
        from app.sem.particles import analyze_image
        r = analyze_image(
            image_path,
            method=params.get("method", "gradient"),
            brightness=params.get("brightness", "bright"),
            watershed_split=params.get("watershed_split", True),
            min_area_px=params.get("min_area_px", 150),
            min_diameter_um=params.get("min_diameter_um"),
            pixel_size_um=params.get("pixel_size_um"),
            bins=params.get("bins", 20),
            save_annotated=save_annotated, output_dir=out_dir,
        )
        r["annotated_image_url"] = _rel_url(r.pop("annotated_image", None))
        r.pop("particles", None)  # 逐颗粒明细较大,默认不返回
        return r

    if tool == "thickness_analysis":
        from app.sem.thickness import analyze_thickness
        r = analyze_thickness(
            image_path,
            orientation=params.get("orientation", "auto"),
            pixel_size_um=params.get("pixel_size_um"),
            save_annotated=save_annotated, output_dir=out_dir,
        )
        r["annotated_image_url"] = _rel_url(r.pop("annotated_image", None))
        for layer in r.get("layers", []):
            layer.pop("annotated_image", None)
        return r

    if tool == "porosity_analysis":
        from app.sem.porosity import analyze_porosity
        r = analyze_porosity(
            image_path,
            method=params.get("method", "fixed"),
            threshold=params.get("threshold", 100),
            sensitivity=params.get("sensitivity", 12),
            min_diameter_um=params.get("min_diameter_um", 0.2),
            pixel_size_um=params.get("pixel_size_um"),
            bins=params.get("bins", 20),
            save_annotated=save_annotated, output_dir=out_dir,
        )
        r["annotated_image_url"] = _rel_url(r.pop("annotated_image", None))
        return r

    if tool == "sphericity_analysis":
        from app.sem.sphericity import analyze_sphericity
        r = analyze_sphericity(
            image_path,
            brightness=params.get("brightness", "bright"),
            h_abs=params.get("h_abs"),
            min_area_px=params.get("min_area_px", 20),
            ar_threshold=params.get("ar_threshold", 1.2),
            s_threshold=params.get("s_threshold", 5.0),
            pixel_size_um=params.get("pixel_size_um"),
            bins=params.get("bins", 20),
            tile_size=params.get("tile_size", 0),
            overlap=params.get("overlap", 0),
            method=params.get("method", "watershed"),
            exclude_overlapped=params.get("exclude_overlapped", False),
            neck_dark_delta=params.get("neck_dark_delta", 20),
            save_annotated=save_annotated, output_dir=out_dir,
        )
        r["annotated_image_url"] = _rel_url(r.pop("annotated_image", None))
        return r

    if tool == "microstructure_analysis":
        from app.sem.microstructure import analyze_microstructure
        r = analyze_microstructure(
            image_path,
            t_pore=params.get("t_pore"),
            t_gb=params.get("t_gb"),
            gb_polarity=params.get("gb_polarity", "bright"),
            h_abs=params.get("h_abs"),
            min_grain_area_px=params.get("min_grain_area_px", 200),
            pixel_size_um=params.get("pixel_size_um"),
            save_annotated=save_annotated, output_dir=out_dir,
        )
        r["annotated_image_url"] = _rel_url(r.pop("annotated_image", None))
        return r

    if tool == "phase_analysis":
        from app.sem.phase import analyze_phase
        r = analyze_phase(
            image_path,
            pixel_size_um=params.get("pixel_size_um"),
            min_area_px=params.get("min_area_px", 50),
            polarity=params.get("polarity", "dark"),
            lc_delta=params.get("lc_delta", 12.0),
            save_annotated=save_annotated, output_dir=out_dir,
        )
        r["annotated_image_url"] = _rel_url(r.pop("annotated_image", None))
        return r

    if tool == "gap_analysis":
        from app.sem.porosity import analyze_gap
        r = analyze_gap(
            image_path,
            method=params.get("method", "otsu"),
            threshold=params.get("threshold", 100),
            sensitivity=params.get("sensitivity", 12),
            save_annotated=save_annotated, output_dir=out_dir,
        )
        r["annotated_image_url"] = _rel_url(r.pop("annotated_image", None))
        return r

    raise HTTPException(404, f"未知工具: {tool},可用: {list(TOOL_DEFS)}")


@router.get("/api/tools/list")
async def tools_list():
    """工具清单 + 参数 Schema,可直接导入智能体平台"""
    return {"tools": [
        {"name": name, "description": d["description"], "params_schema": d["params_schema"]}
        for name, d in TOOL_DEFS.items()
    ]}


@router.post("/api/tools/execute")
async def tools_execute(req: ExecuteRequest):
    """统一执行入口:{"tool": "particle_analysis", "params": {"image_path": "..."}}"""
    if req.tool not in TOOL_DEFS:
        raise HTTPException(404, f"未知工具: {req.tool},可用: {list(TOOL_DEFS)}")
    try:
        result = _run_tool(req.tool, req.params, req.save_annotated)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        logger.exception("工具执行失败: %s", req.tool)
        raise HTTPException(500, f"工具执行失败: {e}")

    # --- 溯源打标 + 校验 + 登记(失败不影响业务结果) ---
    try:
        from app.ontology import tag
        from app.ontology.store import record
        tag(req.tool, result, param_hash=_params_hash(req.params),
            tool_version=TOOL_VERSION)
        record(req.tool, req.params, result["_ontology"], result)
    except Exception as e:  # noqa: BLE001
        logger.warning("溯源登记失败 %s: %s", req.tool, e)

    return {"tool": req.tool, "input": req.params, "result": result}
