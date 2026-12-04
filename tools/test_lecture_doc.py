#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""讲解文档装配的自检脚本（不需要大模型、不需要视频）。

    python tools/test_lecture_doc.py                      # 用内置样例素材
    python tools/test_lecture_doc.py <工作区目录>          # 用真实工作区的 materials_index.json

检查项：
1. 分章装配能跑通，章节覆盖所有页、无重复；
2. 生成物含「目录 / 学习地图 / 各章 / 公式速查 / 术语勘误 / 页面对照 / 自测题」；
3. 图片引用是 ../frames/… 且真实存在；
4. 过一遍 validate_output，不应有 error。
"""

from __future__ import annotations

import json
import shutil
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from videotb.core import lecture_doc  # noqa: E402
from videotb.core.templates import load_template  # noqa: E402
from videotb.core.validate import validate_output  # noqa: E402

SAMPLE = {
    "title": "样例课程：正交基与傅里叶级数",
    "duration_text": "00:12:00",
    "segmentation": "page",
    "segment_count": 8,
    "frame_count": 8,
    "segments": [
        {"segment_id": i,
         "start": (i - 1) * 90, "end": i * 90,
         "start_text": f"00:{(i - 1) * 90 // 60:02d}:{(i - 1) * 90 % 60:02d}",
         "end_text": f"00:{i * 90 // 60:02d}:{i * 90 % 60:02d}",
         "title_hint": f"第{i}页板书",
         "screen_text": f"cos nωt cos mωt 积分 第{i}页",
         "text": f"这是第{i}页的讲解原话，说明正交信号与系数提取的关系。",
         "image": f"frame_{i:04d}_0000{i:02d}s.jpg",
         "frames": []}
        for i in range(1, 9)
    ],
}


def _index_from_workspace(path: Path) -> dict:
    index_path = path / "ai_input_package" / "materials_index.json"
    if not index_path.exists():
        raise SystemExit(f"找不到素材索引：{index_path}")
    return json.loads(index_path.read_text(encoding="utf-8"))


def main() -> int:
    if len(sys.argv) > 1:
        workspace = Path(sys.argv[1]).resolve()
        index = _index_from_workspace(workspace)
    else:
        workspace = None
        index = SAMPLE

    # 没有截图时给假的空目录，validate 里的图片检查会跳过（因为文件确实不存在 → 需造图）
    # 注意：不要用 tempfile.mkdtemp —— 它在 Windows 上给目录加受限 ACL，沙箱里写不进去
    tmp = ROOT / f"_lec_check_{uuid.uuid4().hex[:8]}"
    tmp.mkdir(parents=True, exist_ok=True)
    out_dir = tmp / "target_output"
    out_dir.mkdir(parents=True, exist_ok=True)
    frames = tmp / "frames"
    frames.mkdir(exist_ok=True)
    for seg in index["segments"]:
        image = seg.get("image")
        if not image:
            continue
        target = frames / image
        if workspace is not None:
            src = workspace / "frames" / image
            if src.exists():
                target.write_bytes(src.read_bytes())
                continue
        target.write_bytes(b"\xff\xd8\xff\xd9")          # 最小 JPEG 占位

    text, warnings, meta = lecture_doc.build(index, {"video_type": "math_derivation"},
                                             llm=None)
    lesson = out_dir / "lesson.md"
    lesson.write_text(text, encoding="utf-8")

    template = load_template("lecture_document")
    validation = validate_output(lesson, template, index, need_images=True)

    chapters = meta.get("chapters", 0)
    pages = [p for c in meta.get("plan", []) for p in c["pages"]]
    seg_ids = [int(s["segment_id"]) for s in index["segments"]]

    checks = [
        ("章节数 >= 2", chapters >= 2, str(chapters)),
        ("页不重复且全覆盖", sorted(pages) == sorted(seg_ids),
         f"{len(pages)} 页 / 素材 {len(seg_ids)} 页"),
        ("有目录", "## 目录" in text),
        ("有学习地图", "一、学习地图" in text),
        ("有公式速查", "关键公式与结论速查" in text),
        ("有页面对照", "页面对照索引" in text),
        ("有自测题", "自测题与答案要点" in text),
        ("有来源与许可", "附：来源与许可" in text),
        ("图片用 ../frames/", "../frames/" in text),
        ("章末有板书图", "> 板书：" in text),
        ("校验无 error", not validation["errors"],
         "；".join(validation["errors"][:3])),
    ]
    failed = 0
    for item in checks:
        name, ok = item[0], bool(item[1])
        detail = item[2] if len(item) > 2 else ""
        print(f"{'[OK]  ' if ok else '[FAIL]'} {name}" + (f" ｜ {detail}" if detail else ""))
        failed += 0 if ok else 1
    # 术语表/勘误表要模型判断，离线没有就整节不写——这不算失败
    print(("  -  " if "术语" not in text else "[OK]  ")
          + "术语表/勘误表（需要模型判断，离线时整节省略）")

    print(f"\n产物：{lesson}（{len(text)} 字，{chapters} 章）")
    if warnings:
        print("提示：" + "；".join(warnings[:3]))
    # 临时目录必须删掉：里面同样有 frames/ 和 target_output/，
    # 留着会被 /api/state 当成真工作区列出来，界面上「刚跑完」选中的可能是它。
    shutil.rmtree(tmp, ignore_errors=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
