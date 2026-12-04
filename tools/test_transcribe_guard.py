# -*- coding: utf-8 -*-
"""转写兜底逻辑自检：不动真模型、不下权重、不跑 GPU。

    python tools/test_transcribe_guard.py

覆盖：权重文件名映射、残片识别、本机模型扫描、下载失败识别、退回模型选择、报错文案。
"""

from __future__ import annotations

import shutil
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from videotb.core import transcribe as tr  # noqa: E402

checks: list[tuple[str, bool, str]] = []
# 注意：不用 tempfile（Windows 下临时目录会被 ACL 收紧，写不进也删不掉）
work = ROOT / f"_tr_check_{uuid.uuid4().hex[:8]}"


def _new_dir(name: str) -> Path:
    path = work / name
    path.mkdir(parents=True, exist_ok=True)
    return path


def _fake_weight(folder: Path, model: str, *, complete: bool = True) -> Path:
    """造一个稀疏文件当权重：体积够就算完整，否则算残片。"""
    path = folder / tr.model_filename(model)
    size = tr.min_bytes_for(model) + 1024 if complete else tr.min_bytes_for(model) // 10
    with path.open("wb") as fh:
        fh.truncate(size)
    return path


try:
    # 1) 权重文件名映射（写错就会去找一个不存在的文件）
    checks.append(("turbo → large-v3-turbo.pt", tr.model_filename("turbo") == "large-v3-turbo.pt"))
    checks.append(("large → large-v3.pt", tr.model_filename("large") == "large-v3.pt"))
    checks.append(("small → small.pt", tr.model_filename("small") == "small.pt"))

    # 2) 扫描：临时目录里放两个真·体积的假权重，应该按名字识别出来
    #    （把「用户目录缓存」摘掉，保证这条测试不受本机环境影响）
    real_model_dirs = tr.model_dirs
    tr.model_dirs = lambda extra=None: [Path(extra)] if extra else []
    folder = _new_dir("models")
    _fake_weight(folder, "small")
    _fake_weight(folder, "base")
    broken_file = _fake_weight(folder, "tiny", complete=False)
    found = tr.find_local_models(folder)
    checks.append(("扫描到 small/base", {"small", "base"} <= set(found), ",".join(sorted(found))))
    checks.append(("残片不进可用列表", "tiny" not in found))
    all_found = tr.find_local_models(folder, complete_only=False)
    checks.append(("残片能被单独看见", "tiny" in all_found
                   and all_found["tiny"] == broken_file))

    # 3) 退回选择：申请 turbo（本地没有）→ 挑最大的可用模型
    alt = tr.pick_fallback("turbo", found)
    checks.append(("turbo 缺失时退回 small", alt == "small", str(alt)))
    checks.append(("已有模型不换", tr.pick_fallback("small", found) in (None, "base"),
                   str(tr.pick_fallback("small", found))))
    checks.append(("没有可用模型返回 None", tr.pick_fallback("turbo", {}) is None))
    best = tr.pick_fallback("turbo", {"tiny": Path("t"), "medium": Path("m"), "base": Path("b")})
    checks.append(("按优先级挑最大的", best == "medium", str(best)))

    # 4) 已有权重应当「接」到目标目录，而不是重新下载
    target = _new_dir("new_model_dir")
    linked = tr.ensure_local_model("small", target, found)
    checks.append(("把已有权重接到新目录", linked is not None and linked.exists(),
                   str(linked)))
    checks.append(("接过去的是完整文件", bool(linked) and tr.is_complete(linked, "small")))
    checks.append(("没有权重时不乱造", tr.ensure_local_model("turbo", target, found) is None))

    # 5) 清残片：目标目录里的半截文件要删掉，完整文件保留
    _fake_weight(target, "medium", complete=False)
    removed = tr.prune_partials(target)
    left = sorted(p.name for p in target.glob("*.pt"))
    checks.append(("清掉残片保留完整", "medium.pt" in removed and left == ["small.pt"],
                   f"removed={removed} left={left}"))
    tr.model_dirs = real_model_dirs

    # 6) 下载失败识别：真实 whisper traceback 片段
    permission_tail = [
        'File "...whisper/__init__.py", line 73, in _download',
        'with urllib.request.urlopen(url) as source, open(download_target, "wb") as output:',
        "PermissionError: [Errno 13] Permission denied: "
        "'C:\\\\Users\\\\jiangs\\\\.cache\\\\whisper\\\\large-v3-turbo.pt'",
    ]
    checks.append(("识别 PermissionError", tr._looks_like_download_failure(permission_tail)))
    checks.append(("识别网络错误", tr._looks_like_download_failure(["HTTP Error 403: Forbidden"])))
    checks.append(("普通崩溃不误判", not tr._looks_like_download_failure(["CUDA out of memory"])))

    # 7) 报错文案：要说清「下到哪、怎么救、本机已有啥、哪些文件是残片」
    hint = tr._failure_hint("turbo", folder, permission_tail, found, _new_dir("out"),
                            {"tiny": broken_file})
    for must in ("large-v3-turbo.pt", "whisper-model", "本机已有的模型", "small",
                 "没下完", "tiny.pt"):
        checks.append((f"文案含 {must}", must in hint))
finally:
    shutil.rmtree(work, ignore_errors=True)

failed = 0
for item in checks:
    name, ok = item[0], bool(item[1])
    detail = item[2] if len(item) > 2 else ""
    print(f"{'[OK]  ' if ok else '[FAIL]'} {name}" + (f" ｜ {detail}" if detail else ""))
    failed += 0 if ok else 1

print()
print(hint)
print(f"\n{'全部通过' if not failed else f'失败 {failed} 项'}")
raise SystemExit(1 if failed else 0)
