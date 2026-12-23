# -*- coding: utf-8 -*-
"""
访问路径白名单

服务本身无鉴权，接口的 image_path / directory 直接接受服务端绝对路径。
在共享环境（多人在用的测试机）里，这等于开放了"枚举任意目录下的 BMP、
分析任意图片"的能力，因此除允许根目录外一律拒绝。

规则：
- 允许根目录 = DATA_ROOT + UPLOAD_DIR + ALLOWED_ROOTS（逗号分隔，可配多个）
  UPLOAD_DIR 必须放行：平台推上来的图落在那里，分析接口要能读到
- 全部为空 → 不限制（本地开发沿用原行为，避免刚 clone 就跑不起来）
- 容器部署：DATA_ROOT=/data/sem 为只读图库，UPLOAD_DIR=/data/sem-uploads 为上传目录
"""

from pathlib import Path

from fastapi import HTTPException

from app.core.config import settings


def _norm(raw: str) -> Path:
    """展开 ~ 并尽量解析为绝对真实路径"""
    try:
        return Path(raw).expanduser().resolve()
    except OSError:  # 超长路径等极端情况
        return Path(raw).expanduser().absolute()


def allowed_roots() -> list[Path]:
    """当前生效的允许根目录列表（为空表示不限制）"""
    roots: list[Path] = []
    for raw in (settings.DATA_ROOT, settings.UPLOAD_DIR, settings.ALLOWED_ROOTS):
        for item in str(raw or "").replace(";", ",").split(","):
            item = item.strip()
            if item:
                path = _norm(item)
                if path not in roots:
                    roots.append(path)
    return roots


def ensure_allowed(target: str, kind: str = "路径") -> Path:
    """校验 target 落在允许根目录内并返回解析后的 Path；越界抛 403。"""
    path = _norm(target)
    roots = allowed_roots()
    if not roots:
        return path
    for root in roots:
        if path == root or root in path.parents:
            return path
    raise HTTPException(
        403,
        f"{kind}不在允许范围内: {target}"
        f"（允许根目录: {', '.join(str(r) for r in roots)}）",
    )
