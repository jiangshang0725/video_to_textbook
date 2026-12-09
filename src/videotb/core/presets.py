"""Versioned audience definitions and pre-acquisition delivery planning."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from importlib import resources
from importlib.util import find_spec

from . import PipelineError
from .templates import EXPORT_TYPES, get_template

PRESET_IDS = ("academic", "dev", "enterprise", "creator")
PRESET_ONLY_EXPORTS = ("pdf", "bundle")
REPORT_EXPORTS = ("auto", *EXPORT_TYPES, *PRESET_ONLY_EXPORTS)


def _digest(data: dict) -> str:
    serialized = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def list_audience_presets() -> list[dict]:
    directory = resources.files("videotb").joinpath("presets")
    return [json.loads(directory.joinpath(f"{name}.json").read_text(encoding="utf-8")) for name in PRESET_IDS]


class PresetError(PipelineError, ValueError):
    def __init__(self, code: str, audience: list[str], conflicts: list[dict], allowed: list[dict]):
        self.code = code
        self.status = 400 if code in ("invalid_audience", "unknown_template", "unknown_export") else 422
        self.audience = audience
        self.conflicts = conflicts
        self.allowed = allowed
        super().__init__("；".join(item["reason"] for item in conflicts))

    def payload(self) -> dict:
        return {"ok": False, "error": str(self), "code": self.code, "audience_preset": self.audience,
                "conflicts": self.conflicts, "allowed": self.allowed}


def _conflict(preset: str, field: str, value: object, reason: str) -> dict:
    return {"audience_preset": preset, "field": field, "value": value, "reason": reason}


def normalize_audience(value: object) -> list[str]:
    """Normalize scalar and ordered list inputs. A standalone auto clears the selection."""
    choices = [value] if isinstance(value, str) else value
    if choices == ["auto"]:
        return []
    if not isinstance(choices, list) or any(not isinstance(item, str) or item not in PRESET_IDS for item in choices):
        message = "受众预设须为已知 ID；auto 只能单独使用。可选：" + "、".join(PRESET_IDS)
        raise PresetError("invalid_audience", [], [_conflict("", "audience_preset", value, message)],
                          list_audience_presets())
    return list(dict.fromkeys(choices))


@dataclass(frozen=True)
class DeliveryPlan:
    audience_preset: str
    preset_version: str
    preset_hash: str
    template_id: str
    template_hash: str
    requested_export: str
    primary: str
    files: tuple[str, ...]
    optional_files: tuple[str, ...]
    pdf_enabled: bool
    pdf_required: bool

    def to_dict(self) -> dict:
        return {**asdict(self), "files": list(self.files), "optional_files": list(self.optional_files)}


def resolve_presets(
    audience_preset: object, *, template_id: str | None = None, export: str = "auto",
    engine: str = "doc", media_mode: str = "auto", pdf: bool = True, pdf_explicit: bool = False,
) -> tuple[DeliveryPlan, ...]:
    """Resolve the shared request for every selected audience before running any pipeline stage."""
    audience = normalize_audience(audience_preset)
    if not audience:
        if export in PRESET_ONLY_EXPORTS:
            message = f"{export} 导出需要选择兼容的受众预设"
            raise PresetError("preset_conflict", [], [_conflict("", "report_export", export, message)],
                              [item for item in list_audience_presets() if export in item["allowed_exports"]])
        return ()

    definitions = {item["id"]: item for item in list_audience_presets()}
    allowed = [definitions[name] for name in audience]
    requested_template = "" if template_id in (None, "", "auto") else template_id
    requested_export = "auto" if export in ("", "auto") else export
    template = get_template(requested_template) if isinstance(requested_template, str) and requested_template else None
    if requested_template != "" and template is None:
        message = f"未知报告模板：{template_id!r}"
        raise PresetError("unknown_template", audience,
                          [_conflict("", "report_template", template_id, message)], allowed)
    if requested_export not in REPORT_EXPORTS:
        message = f"未知导出格式：{export!r}"
        raise PresetError("unknown_export", audience, [_conflict("", "report_export", export, message)], allowed)

    plans = []
    conflicts = []
    for preset in allowed:
        name = preset["id"]
        exports = preset["allowed_exports"]
        start = len(conflicts)

        def conflict(field: str, value: object, reason: str, *, preset_id: str = name) -> None:
            conflicts.append(_conflict(preset_id, field, value, f"{preset_id}：{reason}"))

        if engine != "doc":
            conflict("report_engine", engine, "受众预设使用 doc 引擎；也可取消受众选择后使用旧引擎")
        if media_mode not in ("auto", "off", "ocr"):
            conflict("media_mode", media_mode, "受众预设的画面模式可用 OCR 或关闭")
        if requested_export == "pdf" and pdf_explicit and not pdf:
            conflict("report_pdf", pdf, "PDF 导出与本次关闭编译冲突")
        if requested_export not in exports and requested_export != "auto":
            conflict("report_export", export, f"可用格式为 auto、{'、'.join(exports)}")

        combination = exports.get(requested_export, preset["default_export"])
        selected = requested_template or combination.get("template") or preset["base_template"]
        if selected not in preset["compatible_templates"]:
            conflict("report_template", template_id, "可用模板为 " + "、".join(preset["compatible_templates"]))
        elif selected in exports and exports[selected].get("template") == selected:
            if requested_export not in ("auto", selected):
                conflict("report_export", export, f"工程模板 {selected} 需要 auto 或同名导出")
            combination = exports[selected]
        elif combination.get("template", selected) != selected:
            conflict("report_template", template_id, f"{requested_export} 导出需要同名工程模板")
        if len(conflicts) > start:
            continue

        chosen_template = template or get_template(selected)
        if chosen_template is None:
            raise PresetError("unknown_template", audience,
                              [_conflict(name, "report_template", selected, f"模板资源不可用：{selected}")], allowed)
        plans.append(DeliveryPlan(
            audience_preset=name, preset_version=preset["version"], preset_hash=_digest(preset),
            template_id=selected, template_hash=_digest(asdict(chosen_template)), requested_export=requested_export,
            primary=combination["primary"], files=tuple(combination["files"]),
            optional_files=tuple(combination.get("with_pdf", ())) if pdf else (),
            pdf_enabled=requested_export == "pdf" or (pdf and bool(combination.get("with_pdf"))),
            pdf_required=requested_export == "pdf",
        ))

    if conflicts:
        if len(audience) > 1:
            conflicts[-1]["reason"] += "；可取消全局约束或分开提交"
        raise PresetError("preset_conflict", audience, conflicts, allowed)
    return tuple(plans)


def check_export_capabilities(plan: tuple[DeliveryPlan, ...]) -> None:
    failures = []
    for item in plan:
        if item.pdf_required:
            from .exporters import find_latex

            if not find_latex():
                failures.append(_conflict(item.audience_preset, "report_export", "pdf",
                                          f"{item.audience_preset}：PDF 导出需要 LaTeX 编译器"))
        if "lesson.ipynb" in item.files and find_spec("nbformat") is None:
            failures.append(_conflict(item.audience_preset, "report_export", item.requested_export,
                                      f"{item.audience_preset}：Notebook 需要安装 videotb[notebook]"))
    if failures:
        audience = [item.audience_preset for item in plan]
        allowed = [item for item in list_audience_presets() if item["id"] in audience]
        raise PresetError("missing_capability", audience, failures, allowed)
