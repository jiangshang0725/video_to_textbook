# -*- coding: utf-8 -*-
"""图像工具：给多模态模型准备输入、去重重复幻灯片。

只依赖 opencv（项目本来就有），不引入 Pillow：
- ``to_data_url``     缩放 + 压 JPEG + base64，控制视觉 token
- ``dhash``           感知哈希，判断两帧是不是同一页幻灯片
- ``pick_key_frames`` 一格里挑「和上一张不一样」的几张，避免同页重复送模型
"""

from __future__ import annotations

import base64
import hashlib
from pathlib import Path

import numpy as np

DEFAULT_MAX_WIDTH = 1024
DEFAULT_QUALITY = 72


def _cv2():
    import cv2  # noqa: PLC0415

    return cv2


def imread(path: Path, flags: int | None = None):
    """读图：绕开 ``cv2.imread`` 在 Windows 上对中文路径的失败（返回 None）。

    cv2 用 C 的 fopen 打开文件，遇到非 ASCII 路径（``冒烟测试2_output``、
    ``…高清-AVC_output``）直接打不开。先按字节读进来再 ``imdecode`` 就没这问题。
    """
    cv2 = _cv2()
    path = Path(path)
    try:
        raw = np.frombuffer(path.read_bytes(), dtype=np.uint8)
    except OSError:
        return None
    if raw.size == 0:
        return None
    mode = cv2.IMREAD_COLOR if flags is None else flags
    return cv2.imdecode(raw, mode)


def to_data_url(image: Path, *, max_width: int = DEFAULT_MAX_WIDTH,
                quality: int = DEFAULT_QUALITY) -> str:
    """把图片压成 data URL（JPEG base64），供 OpenAI 兼容接口的 image_url 使用。"""
    cv2 = _cv2()
    image = Path(image)
    img = imread(image)
    if img is None:
        raise ValueError(f"读不了图片：{image}")
    h, w = img.shape[:2]
    if max_width and w > max_width:
        img = cv2.resize(img, (max_width, int(h * max_width / w)), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        raise ValueError(f"图片编码失败：{image}")
    b64 = base64.b64encode(buf.tobytes()).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


def dhash(image: Path, size: int = 8) -> str:
    """差分感知哈希（64 位），同一页幻灯片几乎必然相同。"""
    cv2 = _cv2()
    img = imread(image, cv2.IMREAD_GRAYSCALE)
    if img is None:
        return ""
    small = cv2.resize(img, (size + 1, size), interpolation=cv2.INTER_AREA)
    bits = (small[:, 1:] > small[:, :-1]).flatten()
    value = 0
    for bit in bits:
        value = (value << 1) | int(bool(bit))
    return f"{value:016x}"


def hamming(a: str, b: str) -> int:
    if not a or not b or len(a) != len(b):
        return 999
    try:
        return bin(int(a, 16) ^ int(b, 16)).count("1")
    except ValueError:
        return 999


def pick_key_frames(paths: list[Path], *, limit: int = 3, threshold: int = 6) -> list[Path]:
    """从头按顺序挑最多 limit 张「与已选图不同」的帧。"""
    if limit <= 0:
        return []
    picked: list[Path] = []
    hashes: list[str] = []
    for path in paths:
        digest = dhash(path)
        if any(hamming(digest, seen) <= threshold for seen in hashes):
            continue
        picked.append(path)
        hashes.append(digest)
        if len(picked) >= limit:
            break
    return picked or paths[:1]


def image_part(path: Path, *, max_width: int = DEFAULT_MAX_WIDTH) -> dict:
    """OpenAI 兼容的多模态消息片段。"""
    return {
        "type": "image_url",
        "image_url": {"url": to_data_url(path, max_width=max_width)},
    }


def fingerprint(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "ignore")).hexdigest()[:12]
