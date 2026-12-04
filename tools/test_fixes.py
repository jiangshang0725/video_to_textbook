#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""本轮修掉的几个 bug 的回归断言（不联网、不调模型、不用 GPU）。

    python tools/test_fixes.py

覆盖：
1. tex 模板在「模型返回 Markdown / 离线整理」时必须转成真 LaTeX（不能把 md 写进 .tex）；
2. 模型不可用时的错误信息要带底层原因（401/404/连不上），不能只说「没有返回内容」；
3. 「模型档位」要真的传进报告流程（tiny 不等于 medium）；
4. 工作区列表忽略 `_` 开头的临时目录；
5. 调用统计不重复计数（一次 chat 只算一次调用）；
6. 目录行「浏览」链接指向 /list/（/file/ 对目录一律 404）。
"""

from __future__ import annotations

import shutil
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from videotb.core import generation as gen  # noqa: E402
from videotb.core.llm import Usage  # noqa: E402
from videotb.core.templates import load_template  # noqa: E402
from videotb.core.workspace import discover  # noqa: E402

PASS, FAIL = "[OK]  ", "[FAIL]"
failed = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global failed
    print(f"{PASS if ok else FAIL} {name}" + (f" ｜ {detail}" if detail else ""))
    if not ok:
        failed += 1


def sample_index() -> dict:
    return {
        "title": "样例课程",
        "duration_text": "00:06:00",
        "segmentation": "page",
        "segment_count": 3,
        "frame_count": 3,
        "segments": [
            {"segment_id": i, "start": (i - 1) * 120, "end": i * 120,
             "start_text": f"00:0{i - 1}:00", "end_text": f"00:0{i}:00",
             "title_hint": f"第{i}页板书", "screen_text": "", "text": f"第{i}页的讲解原话。",
             "image": f"frame_{i:04d}_0000{i - 1}0s.jpg", "frames": []}
            for i in range(1, 4)
        ],
    }


def test_tex_export(tmp: Path) -> None:
    template = load_template("math_course_tex")
    index = sample_index()
    out = gen.generate(tmp, index, {"video_type": "math_derivation"}, template, None,
                       mode="doc", pdf=False, export_pref="tex")
    tex_path = Path(out["target_path"])
    body = tex_path.read_text(encoding="utf-8", errors="ignore")
    check("tex 模板落盘的是真 LaTeX",
          "\\documentclass" in body and "\\begin{document}" in body and "# " not in body[:200],
          tex_path.name)
    check("tex 导出被如实回报", out["export_type"] == "tex", out["export_type"])


def test_no_output_message() -> None:
    msg = gen.no_output_message(["LLMError: HTTP 404 model_not_found: deepseek-x"])
    check("错误信息带上底层原因", "404" in msg, msg[:60])
    msg2 = gen.no_output_message(["LLMError: 连接失败：<urlopen error [WinError 10061] 无法连接>"])
    check("连不上时给出改哪一项", "base_url" in msg2, msg2[-40:])
    check("没有底层原因时不硬编", "底层原因" not in gen.no_output_message([]))


def test_profile_passed() -> None:
    src = (ROOT / "src" / "videotb" / "core" / "pipeline.py").read_text(encoding="utf-8")
    check("pipeline 把档位传给 generate_report", "profile=settings.report_profile" in src)


def test_discover_skips_scratch() -> None:
    # 不用 tempfile：Windows 下 mkdtemp 会给目录加受限 ACL，沙箱/受限账号里写不进去
    base = ROOT / f"_fix_discover_{uuid.uuid4().hex[:8]}"
    try:
        for name in ("_smoke_output", "_lec_check_deadbeef", "normal_output"):
            (base / name / "frames").mkdir(parents=True, exist_ok=True)
        names = [w.root.name for w in discover(base)]
        check("工作区列表收录正常目录", "normal_output" in names, ",".join(names))
        check("工作区列表忽略 _ 开头的临时目录",
              not any(n.startswith("_") for n in names), ",".join(names))
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_usage_not_double_counted() -> None:
    usage = Usage()
    usage.add(None, 0.25, count_call=False)               # HTTP 层只记耗时
    usage.add({"prompt_tokens": 10, "completion_tokens": 20}, 0.0)   # 逻辑调用记一次
    data = usage.to_dict()
    check("一次调用只算一次", data["calls"] == 1, str(data["calls"]))
    check("token 照常累计",
          data["prompt_tokens"] == 10 and data["completion_tokens"] == 20, str(data))


def test_dir_link() -> None:
    js = (ROOT / "src" / "videotb" / "server" / "static" / "app.js").read_text(encoding="utf-8")
    check("目录行不再用 /file/ 链接", "/file/${encodeURIComponent(a.name)}/" not in js)
    check("目录行走 /list/", "/list/${encodeURIComponent(a.name)}" in js)


def main() -> int:
    tmp = ROOT / f"_fix_check_{uuid.uuid4().hex[:8]}"
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        test_tex_export(tmp)
        test_no_output_message()
        test_profile_passed()
        test_discover_skips_scratch()
        test_usage_not_double_counted()
        test_dir_link()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("\n全部通过" if not failed else f"\n失败 {failed} 项")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

