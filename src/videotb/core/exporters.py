# -*- coding: utf-8 -*-
"""交付物导出：Markdown → LaTeX / PDF，以及 `<file path="...">` 工程树。

对齐参考项目 ``video_textbook_agent`` 的 target_output：

    lesson.md        正文
    lesson.tex       LaTeX（ctexart）
    lesson.pdf       编译产物（有 TeX Live 就编）
    lesson.ipynb     Notebook
    generated_project/  项目类视频的可运行工程

为什么要自己转 tex：让 0.6B/7B 模型直接写 LaTeX，公式和转义几乎必然出错；
Markdown 已经校验过（结构、配图、时间戳），再确定性转成 tex 最稳。
公式仍按原样透传（``$...$`` / ``$$...$$``），不会被转义破坏。
"""

from __future__ import annotations

import re
import shutil
import subprocess
import time
from pathlib import Path

from .evidence import check_cancelled, require

# ---------------------------------------------------------------- Markdown → TeX

TEX_PREAMBLE = r"""\documentclass[UTF8,a4paper]{ctexart}
\usepackage{amsmath}
\usepackage{amssymb}
\usepackage{graphicx}
\usepackage{float}
\usepackage{geometry}
\usepackage{enumitem}
\usepackage{listings}
\usepackage{xcolor}
\usepackage{hyperref}
\geometry{margin=2.5cm}
\graphicspath{{./}{../}}
\lstset{basicstyle=\ttfamily\small, breaklines=true, frame=single, columns=fullflexible}
\title{%(title)s}
\author{%(author)s}
\date{\today}
\begin{document}
\maketitle
"""

MATH_SPAN = re.compile(r"(\$\$[\s\S]*?\$\$|\$[^$\x60\n]+?\$)")
TABLE_RULE = re.compile(r"^\|[\s:\-|]+\|$")
IMAGE_LINE = re.compile(r"^\s*!\[([^\]]*)\]\(([^)\s]+)\)\s*$")
INLINE_IMAGE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)\)")


MATH_COMMANDS = frozenset("""
alpha beta gamma delta epsilon varepsilon zeta eta theta vartheta iota kappa lambda mu nu xi pi rho
sigma tau upsilon phi varphi chi psi omega Gamma Delta Theta Lambda Xi Pi Sigma Upsilon Phi Psi Omega
frac dfrac tfrac sqrt sum prod int iint lim log ln exp sin cos tan cot max min inf sup
cdot times div pm mp le leq ge geq neq approx sim equiv propto infty partial nabla
left right langle rangle lvert rvert vert mid in notin subset subseteq cup cap setminus emptyset
to mapsto rightarrow leftarrow Rightarrow Leftarrow Leftrightarrow forall exists
mathbf mathrm mathit mathsf mathcal mathbb boldsymbol vec hat bar overline underline dot ddot
ldots cdots vdots ddots degree circ text quad qquad
""".split())
PMATRIX = re.compile(r"\\begin\{pmatrix\}(.*?)\\end\{pmatrix\}", re.S)


def _matrix_cells(match):
    rows = [row.split("&") for row in match[1].split(r"\\")]
    require(len({len(row) for row in rows}) == 1 and all(cell.strip() for row in rows for cell in row),
            "矩阵的行列格式无效")
    return " ".join(cell for row in rows for cell in row)


def _checked_math(fragment: str) -> str:
    math = PMATRIX.sub(_matrix_cells, fragment)
    macros = re.findall(r"\\([A-Za-z]+|.)", math)
    require(set(macros) <= MATH_COMMANDS | {",", ";", "!", " ", "{", "}", "|", "%", "_", "&"}
            and "^^" not in math and not re.search(r"(?<!\\)[%#&]", math)
            and math.count("{") == math.count("}"), "公式含有不支持的 TeX 控制序列")
    return fragment


def expand_inline_images(markdown: str) -> str:
    """把「文字 + 行内图片」的行拆成独立行。

    讲义的章末配图写成 ``> 板书：页1 · 00:00:00 ｜ ![](../frames/x.jpg)``——
    Markdown 预览好看，但 tex 转换器只认「整行就是图片」，
    不拆的话 PDF 里会印出 ``![](../frames/x.jpg)`` 这串原文。
    """
    out: list[str] = []
    for line in (markdown or "").replace("\r\n", "\n").split("\n"):
        if "![" not in line or IMAGE_LINE.match(line):
            out.append(line)
            continue
        pos = 0
        for match in INLINE_IMAGE.finditer(line):
            before = line[pos:match.start()].strip().rstrip("｜|·- ").strip()
            if before:
                out.append(before)
            out.append(f"![{match.group(1)}]({match.group(2)})")
            pos = match.end()
        tail = line[pos:].strip()
        if tail:
            out.append(tail)
    return "\n".join(out)



def _escape(text: str, *, math: bool = True) -> str:
    """转义 LaTeX 特殊字符（不动数学片段）。"""
    replacements = {
        "\\": r"\textbackslash{}",
        "&": r"\&",
        "%": r"\%",
        "#": r"\#",
        "_": r"\_",
        "$": r"\$",
        "{": r"\{",
        "}": r"\}",
        "~": r"\textasciitilde{}",
        "^": r"\textasciicircum{}",
    }
    out = []
    for i, chunk in enumerate(MATH_SPAN.split(text) if math else [text]):
        if i % 2:                      # 数学片段，原样保留
            out.append(_checked_math(chunk))
            continue
        # 逐字符替换，避免把 \textbackslash{} 里的花括号再次转义。
        out.append("".join(replacements.get(ch, ch) for ch in chunk))
    return "".join(out)


INLINE_TOKEN = re.compile(
    MATH_SPAN.pattern + r"|\*\*([^*\n]+)\*\*|\x60([^\x60\n]+)\x60|(?<!\*)\*([^*\n]+)\*(?!\*)|\[([^\]\n]+)\]\(([^)\s]+)\)"
)


def _inline(text: str) -> str:
    """行内格式：粗体/斜体/行内代码/数学/链接。

    顺序要紧：**先切token、再逐段转义**。反过来（先插入 ``\\textbf{}`` 再整体转义）
    会把反斜杠转成 ``\\textbackslash{}``，PDF 里就印出 ``\\textbf{…}`` 这种原文。
    """
    out: list[str] = []
    pos = 0
    for match in INLINE_TOKEN.finditer(text):
        out.append(_escape(text[pos:match.start()], math=False))
        math, bold, code, em, label, url = match.groups()
        if math is not None:
            out.append(_checked_math(math))
        elif bold is not None:
            out.append(r"\textbf{" + _inline(bold) + "}")
        elif code is not None:
            out.append(r"\texttt{" + _escape(code, math=False) + "}")
        elif em is not None:
            out.append(r"\emph{" + _inline(em) + "}")
        elif label is not None:
            # 目录链接只留文字，外链把地址缩成脚注。
            out.append(_inline(label))
            if url and not url.startswith("#"):
                out.append(r"\footnote{\texttt{" + _escape(url, math=False) + "}}")
        pos = match.end()
    out.append(_escape(text[pos:], math=False))
    return "".join(out)


def _heading_level(line: str) -> tuple[int, str]:
    match = re.match(r"^(#{1,6})\s+(.*)$", line)
    if not match:
        return 0, ""
    return len(match.group(1)), match.group(2).strip()


def md_to_tex(markdown: str, *, title: str = "", author: str = "视频讲义",
              image_prefix: str = "") -> str:
    """把 Markdown 正文转成可编译的 ctexart 文档。

    ``image_prefix``：tex 在工作区子目录（target_output/）里编译时，
    Markdown 里的 ``frames/x.jpg`` 需要补成 ``../frames/x.jpg``。
    """
    require("\x00" not in markdown and not re.search(r"\\end\s*\{\s*lstlisting\s*\}", markdown),
            "正文含有不支持的 TeX 控制序列")
    lines = expand_inline_images(markdown).split("\n")
    body: list[str] = []
    i = 0
    body_title = title
    # 一级标题当作文档标题
    while i < len(lines) and not lines[i].strip():
        i += 1
    level, text = _heading_level(lines[i]) if i < len(lines) else (0, "")
    if level == 1:
        body_title = body_title or text
        i += 1

    in_code = False
    code_buf: list[str] = []
    in_list: str | None = None      # "itemize" | "enumerate"
    in_quote = False
    table_buf: list[str] = []

    def close_list() -> None:
        nonlocal in_list
        if in_list:
            body.append(rf"\end{{{in_list}}}")
            in_list = None

    def close_quote() -> None:
        nonlocal in_quote
        if in_quote:
            body.append(r"\end{quote}")
            in_quote = False

    def flush_table() -> None:
        nonlocal table_buf
        if not table_buf:
            return
        rows = [r for r in table_buf if not TABLE_RULE.match(r.strip())]
        table_buf = []
        cells = [[c.strip() for c in row.strip().strip("|").split("|")] for row in rows]
        if not cells:
            return
        cols = max(len(r) for r in cells)
        spec = "|" + "|".join(["l"] * cols) + "|"
        body.append(r"\begin{center}\small")
        body.append(rf"\begin{{tabular}}{{{spec}}}\hline")
        for idx, row in enumerate(cells):
            padded = row + [""] * (cols - len(row))
            body.append(" & ".join(_inline(c) for c in padded) + r" \\ \hline")
            if idx == 0:
                body.append(r"\hline")
        body.append(r"\end{tabular}\end{center}")

    while i < len(lines):
        line = lines[i]

        # 代码块
        if line.strip().startswith("```"):
            if in_code:
                body.append(r"\begin{lstlisting}")
                body.extend(code_buf)
                body.append(r"\end{lstlisting}")
                code_buf, in_code = [], False
            else:
                close_list()
                close_quote()
                flush_table()
                in_code = True
                code_buf = []
            i += 1
            continue
        if in_code:
            code_buf.append(line)
            i += 1
            continue

        stripped = line.strip()

        # 分隔线：不处理的话 LaTeX 会把 --- 排成「–」
        if re.fullmatch(r"(?:[-*_]\s*){3,}", stripped):
            close_list()
            close_quote()
            flush_table()
            body.append(r"\medskip\hrule\medskip")
            i += 1
            continue

        # 表格
        if stripped.startswith("|") and stripped.endswith("|"):
            close_list()
            close_quote()
            table_buf.append(line)
            i += 1
            continue
        flush_table()

        # 图片独占一行
        image = IMAGE_LINE.match(line)
        if image:
            close_list()
            close_quote()
            alt, src = image.group(1), image.group(2)
            if src.startswith(("http://", "https://", "data:")):
                body.append(rf"\begin{{center}}\fbox{{{_escape(alt or src)}}}\end{{center}}")
            else:
                # 正文里已经写成 ../frames/… 的（讲解文档）不要再补前缀
                if image_prefix and not src.startswith(("/", "../", "./")):
                    src = image_prefix + src
                require(re.fullmatch(r"[\w./+@-]+", src), "TeX 图片路径含有不支持的字符")
                body.append(r"\begin{figure}[H]\centering")
                body.append(rf"\includegraphics[width=0.92\textwidth]{{{src}}}")
                if alt:
                    body.append(rf"\caption{{{_inline(alt)}}}")
                body.append(r"\end{figure}")
            i += 1
            continue

        # 标题
        level, text = _heading_level(line)
        if level >= 2:
            close_list()
            close_quote()
            clean = re.sub(r"^[一二三四五六七八九十]+、", "", text).strip()
            cmd = "section" if level == 2 else ("subsection" if level == 3 else "subsubsection")
            body.append(rf"\{cmd}{{{_inline(clean)}}}")
            i += 1
            continue

        # 引用
        if stripped.startswith(">"):
            close_list()
            if not in_quote:
                body.append(r"\begin{quote}")
                in_quote = True
            body.append(_inline(stripped.lstrip("> ").strip()) + "\n")
            i += 1
            continue
        close_quote()

        # 列表
        bullet = re.match(r"^\s*[-*+]\s+(.*)$", line)
        ordered = re.match(r"^\s*\d+[.)]\s+(.*)$", line)
        if bullet or ordered:
            want = "itemize" if bullet else "enumerate"
            if in_list != want:
                close_list()
                body.append(rf"\begin{{{want}}}")
                in_list = want
            body.append(rf"  \item {_inline((bullet or ordered).group(1).strip())}")
            i += 1
            continue
        close_list()

        if not stripped:
            body.append("")
            i += 1
            continue

        body.append(_inline(stripped))
        if not lines[i].rstrip().endswith("  "):
            body.append("")
        i += 1

    if in_code and code_buf:
        body.append(r"\begin{lstlisting}")
        body.extend(code_buf)
        body.append(r"\end{lstlisting}")
    close_list()
    close_quote()
    flush_table()

    preamble = TEX_PREAMBLE % {
        "title": _inline(body_title or "讲义"),
        "author": _inline(author),
    }
    return preamble + "\n".join(body).strip() + "\n\n\\end{document}\n"


# ---------------------------------------------------------------- PDF 编译


def find_latex() -> str:
    for name in ("xelatex", "lualatex", "pdflatex"):
        found = shutil.which(name)
        if found:
            return found
    return ""


def _compile_process(command, cwd, timeout, cancelled):
    options = dict(cwd=str(cwd), text=True, encoding="utf-8", errors="replace")
    if cancelled is None:
        return subprocess.run(command, capture_output=True, timeout=timeout, **options)

    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options) as proc:
        deadline = time.monotonic() + timeout
        try:
            while True:
                check_cancelled(cancelled)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, timeout)
                try:
                    stdout, stderr = proc.communicate(timeout=min(0.25, remaining))
                    return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()


def compile_tex(tex_path: Path, *, timeout: int = 180, cancelled=None) -> tuple[Path | None, str]:
    """编译 tex → pdf，返回 (pdf 路径, 日志尾巴)。没有 TeX 就返回 (None, 原因)。"""
    tex_path = Path(tex_path)
    exe = find_latex()
    if not exe:
        return None, "未找到 xelatex/lualatex/pdflatex，跳过 PDF"
    cwd = tex_path.parent
    pdf = tex_path.with_suffix(".pdf")
    # 旧 PDF 不能冒充本次编译结果。
    try:
        pdf.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        return None, f"旧 PDF 无法删除（文件可能被占用）：{exc}"
    try:
        version = _compile_process([exe, "--version"], cwd, min(timeout, 10), cancelled)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"无法识别 LaTeX 发行版：{exc}"
    if version.returncode:
        return None, "无法识别 LaTeX 发行版，跳过自动编译"
    if "miktex" in (version.stdout or "").lower():
        safe_flags = ["-disable-write18", "-dont-parse-first-line"]
    else:
        safe_flags = ["-no-shell-escape", "-no-parse-first-line"]
    command = [exe, *safe_flags, "-interaction=nonstopmode", "-halt-on-error", tex_path.name]
    log_tail = ""
    for _ in range(2):                 # 两遍，目录/引用才稳
        try:
            proc = _compile_process(command, cwd, timeout, cancelled)
        except subprocess.TimeoutExpired as exc:
            return None, f"LaTeX 编译超时（{timeout}s）：{exc}"
        log_tail = (proc.stdout or "")[-1200:]
        if proc.returncode != 0:
            return None, log_tail or "xelatex 编译失败"
    return (pdf if pdf.exists() else None), log_tail


# ---------------------------------------------------------------- 工程树

FILE_BLOCK = re.compile(r'<file\s+path="([^"]+)">\s*([\s\S]*?)\s*</file>', re.MULTILINE)


def parse_file_blocks(text: str) -> dict[str, str]:
    """解析模型输出的 ``<file path="a/b.py">…</file>`` 文件块。"""
    files: dict[str, str] = {}
    for match in FILE_BLOCK.finditer(text or ""):
        path = match.group(1).strip()
        if path:
            files[path] = match.group(2).rstrip() + "\n"
    return files


def write_project_tree(root: Path, files: dict[str, str]) -> list[str]:
    """把文件块落盘到 generated_project/，返回写入的相对路径。"""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    for rel_path, content in files.items():
        rel = Path(rel_path.replace("\\", "/"))
        if rel.is_absolute() or ".." in rel.parts:
            continue
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        written.append(rel.as_posix())
    return written


def validate_project_tree(root: Path) -> tuple[list[str], list[str]]:
    """按参考项目的口径校验工程：README 章节、.env.example、依赖、Python 语法。"""
    root = Path(root)
    errors: list[str] = []
    warnings: list[str] = []
    if not root.exists() or not any(root.iterdir()):
        return ["generated_project 为空"], warnings

    py_files = sorted(root.rglob("*.py"))
    if not py_files:
        errors.append("工程里没有 Python 文件")
    for path in py_files:
        try:
            compile(path.read_text(encoding="utf-8", errors="replace"), str(path), "exec")
        except SyntaxError as exc:
            errors.append(f"Python 语法错误：{path.relative_to(root)} 第 {exc.lineno} 行 {exc.msg}")

    readme = next((p for p in (root / "README.md", root / "readme.md") if p.exists()), None)
    if readme is None:
        errors.append("缺少 README.md")
    else:
        text = readme.read_text(encoding="utf-8", errors="replace")
        for keyword in ("安装", "运行", "环境变量"):
            if keyword not in text:
                warnings.append(f"README.md 缺少「{keyword}」说明")

    env_example = root / ".env.example"
    if not env_example.exists():
        warnings.append("缺少 .env.example")
    elif "API_KEY" not in env_example.read_text(encoding="utf-8", errors="replace"):
        warnings.append(".env.example 里没看到 API_KEY")
    return errors, warnings
