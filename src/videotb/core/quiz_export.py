"""Source-checked question bank and its reversible CSV representation."""
from __future__ import annotations

import csv
import json
import re
from pathlib import Path

from .evidence import canonical, require

IDENTITY = ("schema_version", "pack_id", "run_id", "revision", "audience_preset")
COLUMNS = (*IDENTITY, "id", "type", "stem", "options_json", "answer_json", "explanation",
           "objective", "refs_json", "start_ms", "end_ms", "review_state")
JSON_FIELDS = ("options", "answer", "refs")
TEXT_FIELDS = ("id", "type", "stem", "explanation", "objective", "review_state")
FORMULA = re.compile(r"^\s*[=+\-@]|^[\t\r']")


def validate_question(question, refs):
    for key in TEXT_FIELDS[:-1]:
        require(isinstance(question.get(key), str) and question[key].strip(), f"题目缺少 {key}")
    answer, options = question.get("answer"), question.get("options")
    require(isinstance(answer, dict) and isinstance(options, list), "题目选项或答案格式错误")
    kind = question["type"]
    require(kind in ("short_answer", "single_choice", "multiple_choice"), "无效题型")
    if kind == "short_answer":
        rubric = answer.get("rubric")
        require(not options and isinstance(answer.get("reference_text"), str)
                and answer["reference_text"].strip() and isinstance(rubric, list) and rubric
                and all(isinstance(item, str) and item.strip() for item in rubric), "简答题缺参考答案或评分点")
    else:
        require(len(options) >= 2 and all(isinstance(item, dict)
                and all(isinstance(item.get(key), str) and item[key].strip() for key in ("id", "text"))
                for item in options), "选择题缺有效选项")
        ids = {item["id"] for item in options}
        selected = answer.get("option_ids")
        require(len(ids) == len(options) and isinstance(selected, list)
                and all(isinstance(item, str) and item in ids for item in selected)
                and len(set(selected)) == len(selected)
                and (len(selected) == 1 if kind == "single_choice" else len(selected) >= 2),
                "选项重复或答案与题型、选项不符")
    return refs(question.get("refs"))


def write_quiz(folder: Path, document: dict, refs) -> None:
    identity = {key: document[key] for key in IDENTITY}
    questions = [q for q in document["questions"] if q["review_state"] in ("source_checked", "approved")]
    (folder / "quiz.json").write_bytes(canonical({**identity, "questions": questions}))
    with (folder / "quiz.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, COLUMNS)
        writer.writeheader()
        for question in questions:
            start, end = validate_question(question, refs)
            row = {key: ("'" if FORMULA.search(question[key]) else "") + question[key] for key in TEXT_FIELDS}
            writer.writerow({**identity, **row, "start_ms": start, "end_ms": end,
                             **{f"{key}_json": json.dumps(question[key], ensure_ascii=False)
                                for key in JSON_FIELDS}})


def read_quiz_csv(path: Path, identity: dict, refs) -> list[dict]:
    questions = []
    seen = set()
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        require(reader.fieldnames == list(COLUMNS), "CSV 第 1 行表头不匹配")
        for row in reader:
            column = "列数"
            try:
                require(None not in row and all(value is not None for value in row.values()), "列数不匹配")
                for column in IDENTITY:
                    require(row[column] == str(identity[column]), "交付标识不匹配")
                question = {}
                for column in TEXT_FIELDS:
                    value = row[column]
                    if value.startswith("'"):
                        value = value[1:]
                        require(FORMULA.search(value), "多余的转义前缀")
                    else:
                        require(not FORMULA.search(value), "缺少转义前缀")
                    question[column] = value
                for field in JSON_FIELDS:
                    column = f"{field}_json"
                    question[field] = json.loads(row[column])
                column = "id"
                require(question["id"] not in seen, "题目 ID 重复")
                column = "review_state"
                require(question[column] in ("source_checked", "approved"), "题目未通过来源核验")
                column = "type/options_json/answer_json/refs_json"
                start, end = validate_question(question, refs)
                column = "start_ms/end_ms"
                require((str(start), str(end)) == (row["start_ms"], row["end_ms"]), "时间范围与引用不一致")
            except (ValueError, RuntimeError) as exc:
                raise ValueError(f"CSV 第 {reader.line_num} 行 {column}: {exc}") from exc
            seen.add(question["id"])
            questions.append(question)
    return questions
