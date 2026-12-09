# -*- coding: utf-8 -*-
"""
系统配置接口(供前端读取部署环境信息)
"""

from pathlib import Path

from fastapi import APIRouter

from app.core.config import settings

router = APIRouter()


@router.get("/api/system/config")
async def system_config():
    """返回前端初始化所需的环境配置"""
    data_root = settings.DATA_ROOT or ""
    return {
        "data_root": data_root,
        "data_root_exists": bool(data_root) and Path(data_root).is_dir(),
        "version": "1.5",
    }
