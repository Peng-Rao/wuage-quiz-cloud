"""把题目配图（存储 key）转换为看图模型可读取的地址。"""

import base64
import mimetypes

from typing import Any

from ..config import Settings
from ..files.storage import get_store

# 模型签名地址的有效期：排队、重试期间都要可用
URL_EXPIRES_S = 3600
# 一道题最多查看的原卷区域数，及区域四周多留的边（占页面宽高的比例）
MAX_REGIONS = 3
REGION_MARGIN = 0.02


def _data_url(data: bytes, mime: str = "image/png") -> str:
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def crop(page_png: bytes, bbox: list[float]) -> bytes:
    """按归一化坐标截取页面图的一块区域（左右取整页宽度，避免截掉折行的文字）。"""
    import pymupdf

    with pymupdf.open(stream=page_png, filetype="png") as doc:
        r = doc[0].rect
        clip = pymupdf.Rect(r.x0, r.y0 + max(0.0, bbox[1] - REGION_MARGIN) * r.height,
                            r.x1, r.y0 + min(1.0, bbox[3] + REGION_MARGIN) * r.height)
        # 页面图按自身像素大小输出：PNG 作为文档打开时按 DPI 换算过尺寸
        zoom = pymupdf.Pixmap(page_png).width / r.width
        return doc[0].get_pixmap(clip=clip, matrix=pymupdf.Matrix(zoom, zoom)).tobytes("png")


def page_input(job_id: str, page: int) -> str | None:
    """原卷某一页的图片；没有该页时为 None。"""
    store, key = get_store(), f"jobs/{job_id}/pages/{page}.png"
    return _data_url(store.get(key)) if store.exists(key) else None


def region_inputs(job_id: str, regions: list[dict[str, Any]]) -> list[str]:
    """题目在原卷上的区域截图。"""
    store = get_store()
    out: list[str] = []
    for r in regions[:MAX_REGIONS]:
        key = f"jobs/{job_id}/pages/{r['page']}.png"
        if store.exists(key):
            out.append(_data_url(crop(store.get(key), r["bbox"])))
    return out


def image_inputs(keys: list[str], settings: Settings) -> list[str]:
    """返回对象存储签名地址，或 data URL（本地存储、或 VISION_IMAGE_MODE=base64）。会访问存储，异步代码中应在线程中调用。"""
    store = get_store()
    out: list[str] = []
    for key in keys[: settings.vision_max_images]:
        url = store.signed_url(key, URL_EXPIRES_S) if settings.vision_image_mode != "base64" else None
        if url is None:
            if settings.vision_image_mode == "url":
                raise ValueError("VISION_IMAGE_MODE=url 需要使用对象存储（OSS / COS），本地文件地址模型服务访问不到")
            url = _data_url(store.get(key), mimetypes.guess_type(key)[0] or "image/png")
        out.append(url)
    return out
