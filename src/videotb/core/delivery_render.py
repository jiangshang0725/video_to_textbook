"""Render one validated document revision into the requested formats."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

from . import exporters
from .delivery_document import DeliveryError, LABELS
from .evidence import asset_path, require
from .generation import write_notebook
from .publication import _path_key, is_media, release_path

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


def _time(ms):
    seconds, fraction = divmod(ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes}:{seconds:02}.{fraction:03}"


def _location(catalog, refs):
    if not refs:
        return ""
    begin, end = catalog.validate_refs(refs)
    return f"\n\n来源 {_time(begin)}–{_time(end)}"


def _fenced(body, language):
    # Use a fence longer than any sequence in the original snippet.
    marker = "\x60" * max([3, *(len(m) + 1 for m in re.findall(r"\x60+", body))])
    return f"{marker}{language}\n{body}\n{marker}"


def _image_name(frame):
    return f"assets/{frame['sha256']}.jpg"


def _dependency_text(items):
    rows = ["| 模块 | 版本 | 来源 |", "| --- | --- | --- |"]
    tags = {"stdlib": "Python 标准库", "import_inferred": "源码 import", "declared": "视频明示"}
    rows.extend(f"| {item['name']} | {item['version'] or '未指定'} | {tags[item['source']]} |" for item in items)
    return "\n".join(rows) if items else "视频中可发布的 Python 示例未声明额外依赖。"


def _block_markdown(block, catalog, *, code_source=True, ordinal=0, heading=True, locations=True):
    kind, body = block["kind"], block["body"]
    suffix = _location(catalog, block["refs"]) if locations else ""
    if kind == "code":
        if block["execution_scope"] == "reading":
            label = block["reason"]
        else:
            label = "依赖前置单元" if block["depends_on"] else "可独立运行"
        parts = [f"### 示例\n\n{label}{suffix}"]
        if code_source:
            parts.append(_fenced(body, block["language"]))
        return "\n\n".join(parts)
    if kind == "figure":
        name = _image_name(catalog.frames[block["frame_id"]])
        caption = " ".join(body.replace("[", "(").replace("]", ")").splitlines())
        return f"![{caption}]({name}){suffix}"
    if kind == "step":
        return f"### 步骤 {ordinal}\n\n{body}\n\n完成判据：{block['criterion']}{suffix}"
    return (f"## {block.get('title') or LABELS[kind]}\n\n" if heading else "") + f"{body}{suffix}"


def _check_markdown(block, catalog):
    if block["execution_scope"] == "reading":
        return ""
    text = f"检查方法：{block['check']}\n\n"
    if "observed_output" in block:
        return text + "视频所示输出\n\n" + _fenced(block["observed_output"], "text") + _location(
            catalog, block["output_refs"])
    return text + "待运行验证。"


def _questions_markdown(document, catalog, ids, *, locations=True):
    by_id = {question["id"]: question for question in document["questions"]}
    questions = [by_id[question_id] for question_id in ids]
    parts = ["## 练习"] if questions else []
    for index, question in enumerate(questions, 1):
        options = "\n".join(f"- {item['id']}. {item['text']}" for item in question["options"])
        parts.append(f"### 第 {index} 题\n\n{question['stem']}\n\n{options}".rstrip())
    if questions:
        parts.append("## 答案与解析")
    for index, question in enumerate(questions, 1):
        answer = question["answer"]
        text = answer.get("reference_text") or "、".join(answer["option_ids"])
        parts.append(f"### 第 {index} 题\n\n{text}\n\n{question['explanation']}"
                     + (_location(catalog, question["refs"]) if locations else ""))
    return parts


def _sections(document, catalog):
    step = 0
    previous = None
    locations = document["audience_preset"] != "academic"
    for block in document["blocks"]:
        kind = block["kind"]
        if kind == "exercise":
            yield block, "\n\n".join(_questions_markdown(document, catalog, block["question_ids"], locations=locations))
            continue
        if kind == "step":
            step += 1
        section = (kind, block.get("title"))
        yield block, _block_markdown(block, catalog, ordinal=step, heading=section != previous, locations=locations)
        previous = section
        if kind == "environment":
            yield block, _dependency_text(document["dependencies"])
        if kind == "code" and (check := _check_markdown(block, catalog)):
            yield block, check


def _notebook(title, document, catalog, folder):
    import nbformat

    nb = nbformat.v4
    cells = [nb.new_markdown_cell(f"# {title}", id="title",
                                  metadata={"videotb": {"block_id": "title", "refs": []}})]
    results = []
    occurrences = {}
    for block, markdown in _sections(document, catalog):
        block_id = block["block_id"]
        ordinal = occurrences.get(block_id, 0)
        occurrences[block_id] = ordinal + 1
        data = dict(block_id=block_id, refs=block["refs"])
        executable = block["kind"] == "code" and block["execution_scope"] != "reading"
        if executable and not ordinal:
            markdown = _block_markdown(block, catalog, code_source=False)
        if ordinal and "output_refs" in block:
            data["refs"] = block["output_refs"]
        cells.append(nb.new_markdown_cell(markdown, id=f"{block_id}-md-{ordinal}", metadata={"videotb": data}))
        if executable and not ordinal:
            cid = f"{block_id}-code"
            parents = [f"{parent}-code" for parent in block["depends_on"]]
            code_data = {**data, "execution_scope": block["execution_scope"], "depends_on": parents}
            cells.append(nb.new_code_cell(block["body"], id=cid, metadata={"videotb": code_data}))
            results.append(dict(cell_id=cid, syntax="passed", dependencies="passed", execution="not_run"))
    if not results:
        raise DeliveryError("no_executable_code", "缺少有依据且语法完整的 Python；可改用 dev + markdown")
    notebook = nb.new_notebook(cells=cells, metadata={
        "kernelspec": {"name": "python3", "language": "python", "display_name": "Python 3"},
        "language_info": {"name": "python"},
        "videotb": {"dependencies": document["dependencies"], "pack_id": document["pack_id"]},
    })
    nbformat.validate(notebook, version=4, version_minor=5)
    write_notebook(json.dumps(notebook, ensure_ascii=False), folder, native=True)
    return results


def _validate_tex_input(markdown):
    # The legacy renderer passes math and listings through to TeX.
    for match in exporters.MATH_OR_CODE.finditer(markdown):
        math = match[1]
        if math is None:
            continue
        math = PMATRIX.sub(_matrix_cells, math)
        macros = re.findall(r"\\([A-Za-z]+|.)", math)
        require(set(macros) <= MATH_COMMANDS | {",", ";", "!", " ", "{", "}", "|", "%", "_", "&"}
                and "^^" not in math and not re.search(r"(?<!\\)[%#&]", math)
                and math.count("{") == math.count("}"), "公式含有不支持的 TeX 控制序列")
    require(r"\end{lstlisting}" not in markdown and "\x00" not in markdown, "正文含有不支持的 TeX 控制序列")


def _pdf_pages(path, compilation_log):
    with path.open("rb") as stream:
        if not stream.read(8).startswith(b"%PDF-") or stream.seek(0, 2) < 8:
            return 0
        stream.seek(-min(stream.tell(), 2048), 2)
        if not stream.read().rstrip().endswith(b"%%EOF"):
            return 0
    if tool := shutil.which("pdfinfo"):
        process = subprocess.run([tool, str(path)], capture_output=True, timeout=20)
        match = re.search(rb"(?m)^Pages:\s*(\d+)", process.stdout)
        return int(match[1]) if process.returncode == 0 and match else 0
    match = re.search(r"(?:Output written on|PDF written on)[\s\S]*?\((\d+) pages?\b", compilation_log)
    return int(match[1]) if match else 0


def _write_project(folder, files):
    if not isinstance(files, dict) or not files:
        raise DeliveryError("insufficient_evidence", "缺少有依据的工程文件")
    seen = set()
    for rel, source in files.items():
        release_path(folder, rel)
        key = _path_key(rel)
        require(key not in seen and not is_media(rel) and isinstance(source, str), "工程文件路径或内容无效")
        require(all(not part.startswith(".") or part in (".env.example", ".gitignore") for part in rel.split("/")),
                "工程包含未允许的隐藏文件")
        require(Path(rel).suffix.lower() in (".py", ".md", ".txt", ".toml", ".yaml", ".yml", ".json", ".example", ""),
                "工程包含不支持的文件类型")
        seen.add(key)
    written = exporters.write_project_tree(folder, files)
    require(len(written) == len(files), "工程文件未全部写入")
    errors, warnings = exporters.validate_project_tree(folder)
    require(not errors, "；".join(errors))
    return warnings


def render_delivery(root, folder, title, plan, document, catalog, project_files, *, cancelled=None):
    title = " ".join(title.splitlines()).strip() or "视频讲义"
    if re.search(r"[<>\[\]\x60]", title):
        title = re.sub(r"[<>\[\]\x60]", "", title)
    figures = {}
    for block in document["blocks"]:
        if fid := block.get("frame_id"):
            frame = catalog.frames[fid]
            rel = _image_name(frame)
            source = asset_path(root, frame["asset_relpath"], frame["sha256"])
            dest = folder / rel
            dest.parent.mkdir(exist_ok=True)
            if not dest.exists():
                shutil.copyfile(source, dest)
            figures[fid] = dict(frame_id=fid, path=rel, sha256=frame["sha256"])
    parts = [f"# {title}", *(text for _, text in _sections(document, catalog))]
    if document.get("edition") == "excerpt":
        parts.insert(1, "本地字幕摘录 · 供备课时查阅")
    omissions = document["omissions"]
    if omissions:
        if document["audience_preset"] == "enterprise":
            parts.insert(1, " ".join(item["reason"] for item in omissions))
        else:
            parts.extend(["## 待核与缺项", *(f"- {item['reason']}" for item in omissions)])
    markdown = "\n\n".join(parts) + "\n"
    (folder / "lesson.md").write_text(markdown, encoding="utf-8")
    validation = dict(passed=True, errors=[], warnings=[])
    if "calculations" in document:
        validation["calculations_checked"] = len(document["calculations"])
        validation["numeric_equalities_checked"] = document["numeric_equalities_checked"]
        if pending := document.get("numeric_equalities_pending"):
            validation["numeric_equalities_pending"] = pending
            validation["warnings"].append(f"{pending} 处数字等式超出当前自动核对范围，待人工核对")
    planned = (*plan.files, *plan.optional_files)
    if "lesson.ipynb" in planned:
        validation["notebook_cells"] = _notebook(title, document, catalog, folder)
    if "generated_project/" in planned:
        validation["warnings"].extend(_write_project(folder / "generated_project", project_files))
    if "lesson.tex" in planned:
        _validate_tex_input(markdown)
        path = folder / "lesson.tex"
        path.write_text(exporters.md_to_tex(markdown, title=title), encoding="utf-8")
        if plan.pdf_enabled:
            pdf, reason = exporters.compile_tex(path, cancelled=cancelled)
            pages = _pdf_pages(pdf, reason) if pdf else 0
            if pages:
                validation["pdf_pages"] = pages
            elif plan.pdf_required:
                raise DeliveryError("pdf_unavailable", f"lesson.pdf 生成失败：{reason.strip()[-200:] or 'PDF 无法读取'}")
            else:
                path.with_suffix(".pdf").unlink(missing_ok=True)
                validation["warnings"].append(f"pdf_unavailable：{reason.strip()[-200:] or 'PDF 无法读取'}")
    return validation, list(figures.values())
