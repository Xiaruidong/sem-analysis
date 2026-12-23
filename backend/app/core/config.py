# -*- coding: utf-8 -*-
"""
应用配置管理
"""

from pydantic_settings import BaseSettings
from typing import List
import os
from pathlib import Path


class Settings(BaseSettings):
    """应用配置"""

    # API配置
    API_HOST: str = "0.0.0.0"
    API_PORT: int = 8000
    API_RELOAD: bool = True
    API_CORS_ORIGINS: List[str] = ["http://localhost:3000", "http://localhost:5173"]

    # 数据库配置
    DATABASE_URL: str = "sqlite:///./jinxiangshibie.db"

    # Redis配置
    REDIS_URL: str = "redis://localhost:6379/0"

    # 模型配置
    SAM_MODEL_PATH: str = "models/sam_vit_h_4b8939.pth"
    SAM_MODEL_TYPE: str = "default"
    DEVICE: str = "cuda"

    # 存储配置
    DATA_ROOT: str = ""  # SEM 图像根目录(部署时由 .env 指定,前端材料分类基于此拼接)
    # 额外允许访问的根目录(逗号分隔)。接口只接受这些目录下的路径,越界返回 403。
    ALLOWED_ROOTS: str = ""
    UPLOAD_DIR: str = "../storage/uploads"
    RESULT_DIR: str = "../storage/results"
    EXPORT_DIR: str = "../storage/exports"

    # 处理配置
    MAX_UPLOAD_SIZE: int = 50 * 1024 * 1024  # 50MB
    UPLOAD_QUOTA_GB: float = 5.0             # 上传目录总配额，超限返回 507
    UPLOAD_TTL_HOURS: float = 168.0          # 上传件保留时长(7 天)，过期自动清理
    BATCH_SIZE: int = 32
    IMG_SIZE: int = 224

    # JWT配置
    SECRET_KEY: str = "your-secret-key-here-change-in-production"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30

    class Config:
        env_file = ".env"
        case_sensitive = True


# 创建配置实例
settings = Settings()
