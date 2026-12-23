# -*- coding: utf-8 -*-
"""
图片上传接口（方案 C：调用方把文件推到服务端，再用返回值当 image_path 分析）

为什么需要它：
    分析接口的 image_path 是"服务端绝对路径"，调用方（智能体平台）的图在自己的
    磁盘上，两个容器互不可见。本接口负责把图片收进来，返回一个落在白名单目录内
    的可直接用于 image_path 的路径。

几个约束：
- 内容寻址：file_id = sha1(图片字节 + 元数据字节)[:20]，同一张图重复上传不重复占空间
- 落盘名完全由 file_id 决定，**不采用调用方给的文件名**，从根上杜绝路径穿越
- 按文件头魔数判断真实格式（只看扩展名会被随意伪造）
- 元数据物化成同名 .txt：pixel_size_um 会合成为最小 JEOL 元数据，
  这样 calibration.py 的换算逻辑一行不用改
"""

import asyncio
import hashlib
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import cv2
import numpy as np
from fastapi import APIRouter, File, Form, HTTPException, UploadFile

from app.core.config import settings
from app.sem.calibration import calibrate_image

router = APIRouter()

INBOX_SUBDIR = "inbox"

# 支持的真实格式：魔数 -> 扩展名
_MAGIC = (
    (b"BM", "bmp"),
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff", "jpg"),
    (b"II*\x00", "tif"),
    (b"MM\x00*", "tif"),
)

_last_cleanup = 0.0


# ---------------------------------------------------------------- 目录与清理

def inbox_root() -> Path:
    """上传件根目录（相对路径按进程 CWD 解析，与 RESULT_DIR 同口径）"""
    root = Path(settings.UPLOAD_DIR or "storage/uploads") / INBOX_SUBDIR
    root.mkdir(parents=True, exist_ok=True)
    return root


def _shard_path(root: Path, file_id: str, ext: str) -> Path:
    return root / file_id[:2] / f"{file_id}.{ext}"


def _dir_size(root: Path) -> int:
    total = 0
    for p in root.rglob("*"):
        try:
            if p.is_file():
                total += p.stat().st_size
        except OSError:
            continue
    return total


def cleanup(root: Path, ttl_hours: float) -> int:
    """删除超过 TTL 的上传件，返回删除数量"""
    cutoff = time.time() - ttl_hours * 3600
    removed = 0
    for p in root.rglob("*"):
        try:
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def cleanup_if_due(force: bool = False) -> None:
    """惰性清理：一小时最多跑一次（避免每次上传都全目录遍历）"""
    global _last_cleanup
    now = time.time()
    if not force and now - _last_cleanup < 3600:
        return
    _last_cleanup = now
    try:
        cleanup(inbox_root(), settings.UPLOAD_TTL_HOURS)
    except OSError:
        pass


# ---------------------------------------------------------------- 工具函数

def _detect_ext(data: bytes) -> Optional[str]:
    for magic, ext in _MAGIC:
        if data.startswith(magic):
            return ext
    return None


async def _read_limited(file: UploadFile, limit: int) -> bytes:
    chunks, total = [], 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise HTTPException(413, f"文件超过 {limit // 1024 // 1024}MB 限制")
        chunks.append(chunk)
    if not chunks:
        raise HTTPException(400, "上传的文件为空")
    return b"".join(chunks)


def _compose_meta(meta_bytes: Optional[bytes], meta_text: Optional[str],
                  pixel_size_um: Optional[float]) -> Optional[bytes]:
    """把元数据统一成 UTF-8 字节；只有 pixel_size_um 时合成最小 JEOL 元数据"""
    if meta_bytes and meta_text:
        raise HTTPException(400, "meta_file 与 meta_text 只能二选一")
    if meta_bytes:
        return meta_bytes
    if meta_text:
        return meta_text.encode("utf-8", "ignore")
    if pixel_size_um and pixel_size_um > 0:
        # 标尺像素长度取 1，物理长度取该值，calibration 的换算就是 value/1
        return (
            "$$SM_MICRON_BAR 1\n"
            f"$$SM_MICRON_MARKER {pixel_size_um}um\n"
            "$SEM_CALIB_SOURCE manual\n"
        ).encode("utf-8")
    return None


def _looks_like_jeol(meta: Optional[bytes]) -> bool:
    """有标尺/放大倍数这类 JEOL 键才算仪器原始导出（决定要不要裁底部信息栏）

    注意合成元数据也带 $$SM_MICRON_BAR（为了让 calibration 的换算逻辑不用特判），
    但它代表"人工给定的 μm/px"，图本身多半是截图/翻拍，没有底部信息栏，必须排除。
    """
    if not meta:
        return False
    if b"$SEM_CALIB_SOURCE" in meta:
        return False
    return b"$$SM_MICRON_BAR" in meta or b"$CM_MAG" in meta


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def _image_size(data: bytes) -> tuple:
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_GRAYSCALE)
    if img is None:
        raise HTTPException(415, "无法解码为图像，请确认文件是否损坏")
    return int(img.shape[1]), int(img.shape[0])


# ---------------------------------------------------------------- 接口

@router.post("/api/files/upload")
async def upload_file(
    file: UploadFile = File(..., description="图像文件（bmp/png/jpg/tif）"),
    meta_file: UploadFile | None = File(None, description="JEOL 元数据 txt（可选）"),
    meta_text: str | None = Form(None, description="元数据文本内容（与 meta_file 二选一）"),
    pixel_size_um: float | None = Form(None, description="没有元数据时直接给 μm/px"),
):
    """上传图片到服务端，返回可直接作为 image_path 使用的路径"""
    cleanup_if_due()
    data = await _read_limited(file, settings.MAX_UPLOAD_SIZE)

    ext = _detect_ext(data)
    if not ext:
        raise HTTPException(415, "不支持的图像格式（支持 bmp / png / jpg / tif）")

    meta_bytes = _compose_meta(
        (await meta_file.read()) if meta_file is not None else None,
        meta_text, pixel_size_um)

    root = inbox_root()
    quota = int(settings.UPLOAD_QUOTA_GB * 1024 ** 3)
    if quota > 0 and _dir_size(root) > quota:
        cleanup(root, settings.UPLOAD_TTL_HOURS)       # 先按 TTL 清一轮再判断
        if _dir_size(root) > quota:
            raise HTTPException(507, "上传空间已满，请稍后重试或联系管理员清理")

    file_id = hashlib.sha1(data + (meta_bytes or b"")).hexdigest()[:20]
    img_path = _shard_path(root, file_id, ext)
    meta_path = img_path.with_suffix(".txt")
    cached = img_path.exists()

    width, height = await asyncio.to_thread(_image_size, data)

    if not cached:
        await asyncio.to_thread(_write_atomic, img_path, data)
        if meta_bytes:
            await asyncio.to_thread(_write_atomic, meta_path, meta_bytes)

    cal = await asyncio.to_thread(calibrate_image, str(img_path))

    expires = datetime.now().astimezone() + timedelta(hours=settings.UPLOAD_TTL_HOURS)
    return {
        "file_id": file_id,
        "image_path": str(img_path.resolve()),
        "size": len(data),
        "width": width,
        "height": height,
        "calibration": {
            "pixel_size_um": cal.get("pixel_size_um"),
            "source": cal.get("calibration_source"),
        },
        "crop_info_bar": _looks_like_jeol(meta_bytes),
        "cached": cached,
        "expires_at": expires.isoformat(timespec="seconds"),
    }


@router.get("/api/files")
async def list_files(limit: int = 200):
    """列出上传目录内容（排查用；文件多时只返回最近的 limit 个）"""
    root = inbox_root()
    items = []
    for p in root.rglob("*"):
        if not p.is_file() or p.suffix == ".tmp":
            continue
        st = p.stat()
        items.append({
            "name": p.name,
            "file_id": p.stem,
            "size": st.st_size,
            "modified": datetime.fromtimestamp(st.st_mtime).astimezone().isoformat(timespec="seconds"),
            "image_path": str(p.resolve()) if p.suffix != ".txt" else None,
        })
    items.sort(key=lambda x: x["modified"], reverse=True)
    return {"count": len(items), "total_size": _dir_size(root), "items": items[:limit]}


@router.delete("/api/files/{file_id}")
async def delete_file(file_id: str):
    """删除单个上传件（含同名元数据）"""
    if not file_id.isalnum() or len(file_id) > 32:
        raise HTTPException(400, "file_id 非法")
    root = inbox_root()
    removed = []
    shard = root / file_id[:2]
    if shard.is_dir():
        for p in shard.glob(f"{file_id}.*"):
            try:
                p.unlink()
                removed.append(p.name)
            except OSError:
                continue
    if not removed:
        raise HTTPException(404, f"file_id 不存在: {file_id}")
    return {"deleted": removed}
