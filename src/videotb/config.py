# -*- coding: utf-8 -*-
"""配置：默认参数、ffmpeg 定位、配置持久化。

设计取舍：
- 不在代码里写死绝对路径（旧版把 ffmpeg 路径写死在模块顶部），改为
  「配置 > PATH > Windows 常见安装位置」三级探测。
- 配置文件放在 ``<项目根>/.videotb/config.json``，由 Web UI 写回，
  CLI 与 UI 共用同一份参数。
"""

from __future__ import annotations

import ipaddress
import json
import os
import shutil
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from urllib.parse import urlparse


def project_root() -> Path:
    """项目根目录：源码运行时是仓库根；安装后可显式用 VIDEOTB_PROJECT_ROOT。"""
    candidate = Path(__file__).resolve().parents[2]
    if (candidate / "app.py").exists() or (candidate / "templates").is_dir():
        return candidate
    return Path(os.environ.get("VIDEOTB_PROJECT_ROOT") or Path.cwd()).expanduser().resolve()


def _clamp(value, low: int, high: int, fallback: int) -> int:
    """把配置值夹到合理区间；类型不对就用默认值。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return fallback
    return max(low, min(high, number))


APP_DIR = project_root() / ".videotb"
CONFIG_FILE = APP_DIR / "config.json"

WHISPER_MODELS = ("tiny", "base", "small", "medium", "large", "turbo")
VIDEO_SUFFIXES = (".mp4", ".mkv", ".flv", ".mov", ".avi", ".webm", ".ts", ".m4v", ".mpg", ".mpeg")
AUDIO_SUFFIXES = (".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg", ".opus")
SUBTITLE_SUFFIXES = (".srt", ".vtt", ".txt", ".json", ".ass", ".ssa")
MEDIA_SUFFIXES = VIDEO_SUFFIXES + AUDIO_SUFFIXES + SUBTITLE_SUFFIXES

API_KEY_MASK = "***"

# 画面通道（图片怎么进报告）
MEDIA_MODES = ("off", "ocr", "vision")
MEDIA_LABELS = {
    "off": "只用文本（模型看不到画面）",
    "ocr": "OCR 画面文字（本地免费，推荐）",
    "vision": "多模态看图（需要视觉模型，仅 structured 引擎）",
}

# 界面上的 API 预设：来自 core/providers.py（一个服务多种协议形状，参考 magpie）
def api_presets() -> dict[str, dict[str, str]]:
    try:
        from .core.providers import presets  # noqa: PLC0415

        out: dict[str, dict[str, str]] = {}
        for item in presets():
            out[item["id"]] = {
                "name": item["name"],
                "base": item["base"],
                "model": item["model"],
                "wire": item["wire"],
                "note": item["website"] or "",
            }
        out["custom"] = {"name": "自定义", "base": "", "model": "", "wire": "auto",
                         "note": "任何 OpenAI 兼容 / Anthropic / Gemini 服务或自建网关"}
        return out
    except Exception:  # noqa: BLE001 - provider 目录缺失也不该让界面挂掉
        return {"custom": {"name": "自定义", "base": "", "model": "", "wire": "auto",
                           "note": "任何 OpenAI 兼容服务"}}


API_PRESETS: dict[str, dict[str, str]] = api_presets()


def is_local_base(base: str) -> bool:
    """精确判断 API 地址是否为本机/私网，不用子串匹配。"""
    try:
        host = (urlparse(base).hostname or "").lower()
        if host in ("localhost", "127.0.0.1", "::1"):
            return True
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            return False
        return ip.is_loopback or ip.is_private
    except ValueError:
        return False


def find_ffmpeg(explicit: str | None = None) -> Path | None:
    """按 配置 -> PATH -> 常见安装目录 查找 ffmpeg。"""
    candidates: list[Path] = []
    if explicit:
        p = Path(explicit).expanduser()
        candidates.append(p)
    which = shutil.which("ffmpeg")
    if which:
        candidates.append(Path(which))

    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        winget = Path(local) / "Microsoft" / "WinGet" / "Packages"
        if winget.is_dir():
            try:
                candidates.extend(sorted(winget.glob("Gyan.FFmpeg*/ffmpeg-*/bin/ffmpeg.exe"), reverse=True))
            except OSError:
                pass
    candidates.extend([Path("C:/ffmpeg/bin/ffmpeg.exe"), Path("C:/Program Files/ffmpeg/bin/ffmpeg.exe")])

    for c in candidates:
        try:
            if c and Path(c).is_file():
                return Path(c).resolve()
        except OSError:
            continue
    return None


@dataclass
class Settings:
    """一次任务的全部可调参数。UI / CLI / 配置文件共用。"""

    # ── 输入输出 ──────────────────────────────────────────────
    video: str = ""
    out: str = ""                     # 输出目录（相对项目根或绝对路径，留空则自动命名）
    title: str = ""
    video_url: str = ""               # 来源链接，写进粗稿元信息
    language: str = "Chinese"         # Whisper --language

    # ── 转写 ────────────────────────────────────────────────
    whisper_model: str = "small"
    device: str = "auto"              # auto / cuda / cpu
    whisper_model_dir: str = ""       # 权重目录，留空 = <输出根>/models/whisper
    skip_whisper: bool = False        # 复用已有字幕
    transcript: str = ""              # 指定已有字幕文件

    # ── 抽帧 ────────────────────────────────────────────────
    fixed_interval: int = 0           # 0 = 自动（按视频时长决定）
    scene_threshold: float = 0.15     # 场景变化阈值，越小越敏感
    min_gap: int = 5                  # 两帧最小间隔（秒）
    scene_check_step: int = 5         # 每 N 帧检测一次场景变化
    save_width: int = 1280            # 保存宽度上限
    jpeg_quality: int = 80            # JPEG 质量 1~100
    enable_scene_detect: bool = True
    limit_seconds: float = 0.0        # 只处理前 N 秒（0 = 全部，调试用）

    # ── 粗稿 ────────────────────────────────────────────────
    window_sec: int = 120             # 时间窗对齐粒度

    # ── 报告（大模型 API，OpenAI 兼容）──────────────────────
    api_base: str = "http://127.0.0.1:11434/v1"   # 默认本地 Ollama，装了就开箱可用
    api_key: str = ""                 # 本地服务留空即可
    api_model: str = "qwen3:0.6b"
    api_temperature: float = 0.3
    api_max_tokens: int = 2500
    api_wire: str = "auto"            # auto | chat | responses | anthropic | gemini
    api_provider: str = ""            # core/providers.py 里的 id，留空按 base_url 推断
    report_profile: str = "auto"      # auto | tiny | small | medium | large（模型档位）
    api_timeout: int = 180
    audience_preset: list[str] = field(default_factory=list)
    report_template: str = "auto"   # 报告模板（templates/template_registry.json）
    report_engine: str = "doc"        # doc：整篇生成（默认）｜ structured：旧的分段 JSON 拼装
    report_mode: str = "auto"         # auto：按模型档位决定 ｜ paged：逐页写解说再装配 ｜ doc：一次写整篇
    report_export: str = "auto"       # auto | markdown | ipynb | tex
    report_chunk_sec: int = 0         # 0 = 自动：按时长与页数预算推算
    report_max_segments: int = 0      # 0 = 自动：按时长决定用多少页素材
    report_max_chars_per_segment: int = 1500   # 每段送进模型的字数上限
    report_frames_per_segment: int = 4         # 每段最多配几张图
    report_max_tokens: int = 6000     # 单次生成的最大输出 token
    report_repair: bool = True        # 校验没过时，让模型按错误清单修一轮
    report_pdf: bool = True           # 产物顺带导出 tex 并编译 PDF（有 TeX Live 才生效）
    report_workers: int = 0           # 0 = 自动（按档位给 2~3）
    report_offline: bool = False      # 只做本地规则整理，不调用大模型
    auto_report: bool = True          # 「完整」流程末尾顺带生成报告（默认就一条龙）
    auto_tune: bool = True            # 全自动：抽帧间隔、素材页数、并发、画面通道都按素材自推

    # ── 画面通道（图片怎么进报告）──────────────────────────
    media_mode: str = "auto"          # auto | off | ocr | vision
    ocr_engine: str = "auto"          # auto | windows | rapidocr | tesseract
    ocr_max_chars: int = 600          # 单帧画面文字上限
    vision_frames: int = 2            # 每段最多几张图（vision 模式直接发图）
    frame_dedupe: bool = True         # 同一张幻灯片重复出现时只留一张

    # ── 下载 ────────────────────────────────────────────────
    download_dir: str = ""            # 留空 = <output root>/downloads
    cookies_browser: str = ""         # 需要登录的站点：chrome / edge / firefox（yt-dlp 读浏览器 cookie）
    download_max_height: int = 0      # 0 = 最佳画质；比如 720 就只下 720p 以内

    # ── 环境 ────────────────────────────────────────────────
    ffmpeg: str = ""                  # 留空则自动探测
    workspace_root: str = ""          # 输出根目录，留空 = 项目根

    # 只读派生字段，保存时忽略
    _derived: dict = field(default_factory=dict, repr=False)

    # ------------------------------------------------------------
    def __post_init__(self) -> None:
        from .core.presets import normalize_audience

        self.audience_preset = normalize_audience(self.audience_preset)

    @classmethod
    def from_dict(cls, data: dict) -> "Settings":
        known = {f.name for f in fields(cls) if not f.name.startswith("_")}
        clean = {k: v for k, v in (data or {}).items() if k in known}
        obj = cls(**clean)
        obj._coerce()
        return obj

    def _coerce(self) -> None:
        """把明显不合理的值拉回可用范围。

        踩过的坑：旧配置里 ``report_max_segments=2``、``report_template="lecture"``
        （模板 id 早就换了），结果素材只留 2 页、模板回退默认，讲义直接退化成「只有音频」。
        这类值不能让它们静默生效。
        """
        from .core.presets import REPORT_EXPORTS

        if not self.audience_preset:
            try:
                from .core.templates import CUSTOM_ID, DEFAULT_TEMPLATE, registry  # noqa: PLC0415

                reg = registry()
                if self.report_template == "lecture":
                    self.report_template = "detailed_lecture_notes"
                if self.report_template in ("", "auto"):
                    self.report_template = "auto"        # 交给路由按视频类型挑
                elif isinstance(self.report_template, str) and CUSTOM_ID.fullmatch(self.report_template):
                    if self.report_template not in reg:
                        self.report_template = "auto"
                elif reg and self.report_template not in reg:
                    self.report_template = (DEFAULT_TEMPLATE if DEFAULT_TEMPLATE in reg
                                            else next(iter(reg)))
            except Exception:  # noqa: BLE001 - 模板目录缺失时不阻断
                pass
            if self.report_export not in REPORT_EXPORTS:
                self.report_export = "auto"
        if self.report_engine not in ("doc", "structured"):
            self.report_engine = "doc"
        if self.report_mode not in ("auto", "paged", "doc"):
            self.report_mode = "auto"
        # 0 = 自动（由 autotune 按时长/模型推），其余拉回可用区间
        if self.report_chunk_sec:
            self.report_chunk_sec = _clamp(self.report_chunk_sec, 30, 1800, 180)
        if self.report_max_segments:
            self.report_max_segments = _clamp(self.report_max_segments, 6, 200, 30)
        self.report_max_chars_per_segment = _clamp(self.report_max_chars_per_segment, 200, 8000, 1500)
        self.report_frames_per_segment = _clamp(self.report_frames_per_segment, 1, 12, 4)
        self.report_max_tokens = _clamp(self.report_max_tokens, 500, 32000, 6000)
        if self.report_workers:
            self.report_workers = _clamp(self.report_workers, 1, 8, 2)
        if self.fixed_interval:
            self.fixed_interval = _clamp(self.fixed_interval, 1, 600, 15)
        self.vision_frames = _clamp(self.vision_frames, 0, 8, 2)
        if self.media_mode not in ("auto",) + MEDIA_MODES:
            self.media_mode = "auto"

    def to_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if not k.startswith("_")}

    def redacted_dict(self) -> dict:
        """可写入 manifest / API 的配置视图：密钥只保留存在性提示。"""
        data = self.to_dict()
        if data.get("api_key"):
            data["api_key"] = API_KEY_MASK
        return data

    # ------------------------------------------------------------
    def workspace_root_path(self) -> Path:
        if self.workspace_root:
            return Path(self.workspace_root).expanduser().resolve()
        return project_root()

    def out_dir(self) -> Path:
        """输出目录：绝对路径直接用；相对路径落在 workspace_root 下；留空则按视频名生成。"""
        root = self.workspace_root_path()
        name = self.out.strip()
        if not name:
            stem = Path(self.video).stem if self.video else "untitled"
            name = f"{stem[:40]}_output"
            name = "".join(ch for ch in name if ch not in '\\/:*?"<>|')
        p = Path(name).expanduser()
        if not p.is_absolute():
            p = root / p
        return p.resolve()

    def download_dir_path(self) -> Path:
        """下载落点：留空 = <输出根>/downloads。"""
        if self.download_dir.strip():
            p = Path(self.download_dir).expanduser()
            return (p if p.is_absolute() else self.workspace_root_path() / p).resolve()
        return (self.workspace_root_path() / "downloads").resolve()

    def whisper_model_dir_path(self) -> Path:
        """Whisper 权重目录：留空 = <输出根>/models/whisper（不再往用户目录里写）。"""
        if self.whisper_model_dir.strip():
            p = Path(self.whisper_model_dir).expanduser()
            return (p if p.is_absolute() else self.workspace_root_path() / p).resolve()
        return (self.workspace_root_path() / "models" / "whisper").resolve()

    def effective_video(self) -> Path | None:
        if not self.video.strip():
            return None
        p = Path(self.video).expanduser()
        if not p.is_absolute():
            p = self.workspace_root_path() / p
        return p.resolve()

    def ffmpeg_path(self) -> Path | None:
        return find_ffmpeg(self.ffmpeg or None)

    # ------------------------------------------------------------
    def llm(self):
        """构造 LLM 配置（延迟导入，避免没配 API 时也加载网络模块）。"""
        from .core.llm import LLMConfig  # noqa: PLC0415

        return LLMConfig(
            base_url=self.api_base_effective(),
            api_key=self.api_key_effective(),
            model=self.api_model_effective(),
            temperature=self.api_temperature,
            max_tokens=self.api_max_tokens,
            timeout=self.api_timeout,
            retries=3 if self.report_repair else 1,
            wire=self.api_wire,
            provider=self.api_provider,
        )

    def api_base_effective(self) -> str:
        if self.api_base:
            return self.api_base.rstrip("/")
        if self.api_provider:
            from .core.providers import lookup  # noqa: PLC0415

            found = lookup(self.api_provider)
            if found.get("base"):
                return str(found["base"]).rstrip("/")
        return (os.environ.get("VIDEOTB_API_BASE")
                or os.environ.get("OPENAI_BASE_URL") or "http://127.0.0.1:11434/v1").rstrip("/")

    def api_model_effective(self) -> str:
        if self.api_model:
            return self.api_model
        if self.api_provider:
            from .core.providers import lookup  # noqa: PLC0415

            found = lookup(self.api_provider)
            if found.get("model"):
                return str(found["model"])
        return ""

    def api_key_effective(self) -> str:
        if self.api_key and self.api_key not in (API_KEY_MASK, "***"):
            return self.api_key
        # 只读取当前 provider 对应的环境变量，避免把 DeepSeek 的 Key
        # 当成 OpenAI/其他服务的凭据发出去。
        base = self.api_base_effective()
        try:
            from .core.providers import PROVIDERS, WIRES, lookup, provider_of  # noqa: PLC0415

            # provider 由实际 base 推断，不能只看配置里的 api_provider：
            # 否则把 base 换到攻击者地址时仍会读取旧 provider 的环境变量。
            pid = provider_of(base)
            if pid:
                meta = PROVIDERS.get(pid, {})
                endpoints = [str(meta.get(wire) or "").strip() for wire in WIRES]
                parsed = urlparse(base)
                host = (parsed.hostname or "").lower()
                known_hosts = {(urlparse(item).hostname or "").lower()
                               for item in endpoints if item}
                # 外部 provider 只允许 https + 精确主机；不接受任意子域或明文 HTTP。
                if not is_local_base(base):
                    if parsed.scheme != "https" or host not in known_hosts:
                        return ""
                for var in (meta.get("key_env") or []):
                    value = os.environ.get(str(var))
                    if value:
                        return value
                # 只有 base 仍等于该 provider 的官方端点时，才信任
                # magpie providers.json 里保存的订阅 Key。
                known = {item.rstrip("/") for item in endpoints if item}
                if base.rstrip("/") in known:
                    value = lookup(pid).get("key")
                    if value:
                        return str(value)
        except Exception:  # noqa: BLE001 - provider 目录异常不应阻断本地服务
            pass
        # 自定义外部地址不自动读取应用级 Key；必须是本机/私网地址，
        # 或用户显式在配置里填写 Key。
        if is_local_base(base):
            value = os.environ.get("VIDEOTB_API_KEY")
            if value:
                return value
        return ""

    def api_key_hint(self) -> str:
        """可以安全展示给前端的密钥提示。"""
        key = self.api_key_effective()
        if not key:
            return ""
        if len(key) <= 8:
            return "已配置"
        return f"{key[:4]}…{key[-4:]}"


# ------------------------------------------------------------------ 持久化

DEFAULT_SETTINGS = Settings()

CONFIG_VERSION = 3


def migrate_settings(settings: Settings) -> list[str]:
    """旧配置迁移到当前的产物结构，返回人话说明（空列表 = 没动）。"""
    notes: list[str] = []
    if settings.report_template == "lecture":
        settings.report_template = "detailed_lecture_notes"
        notes.append("旧模板别名 lecture 改为 detailed_lecture_notes")
    return notes


def autotune(settings: Settings, duration: float = 0.0) -> list[str]:
    """把「自动」项按素材推成具体值（就地改），返回人话说明。

    约定：数值项的 ``0`` 与 ``media_mode="auto"`` 表示"你替我定"。
    用户显式填了值就不动——CLI 的 ``--fixed-interval 5`` 依然说话算数。
    """
    if not settings.auto_tune:
        if not settings.fixed_interval:
            settings.fixed_interval = 10
        if settings.media_mode == "auto":
            try:
                from .core.ocr import available_engines  # noqa: PLC0415

                settings.media_mode = "ocr" if available_engines() else "off"
            except Exception:  # noqa: BLE001 - OCR 探测失败就退回纯文本
                settings.media_mode = "off"
        return []
    notes: list[str] = []
    d = float(duration or 0.0)

    if not settings.fixed_interval:
        if d <= 600:
            settings.fixed_interval = 10
        elif d <= 1800:
            settings.fixed_interval = 15
        elif d <= 3600:
            settings.fixed_interval = 20
        else:
            settings.fixed_interval = 30
        notes.append(f"抽帧每 {settings.fixed_interval}s（按 {d / 60:.0f} 分钟片长）")

    if not settings.report_max_segments:
        if d <= 900:
            settings.report_max_segments = 24
        elif d <= 2400:
            settings.report_max_segments = 30
        else:
            settings.report_max_segments = 40
        notes.append(f"素材 {settings.report_max_segments} 页")

    if not settings.report_chunk_sec:
        settings.report_chunk_sec = int(_clamp(int(d / max(1, settings.report_max_segments)) or 180,
                                               60, 600, 180))

    if not settings.report_workers:
        settings.report_workers = 3

    if settings.media_mode == "auto":
        try:
            from .core.ocr import available_engines  # noqa: PLC0415

            settings.media_mode = "ocr" if available_engines() else "off"
        except Exception:  # noqa: BLE001 - OCR 探测失败就退回纯文本
            settings.media_mode = "off"
        notes.append({"ocr": "画面通道：OCR", "off": "画面通道：只读字幕"}[settings.media_mode])
    return notes


def load_settings() -> Settings:
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return Settings()
        settings = Settings.from_dict(data.get("settings", data))
        try:
            version = int(data.get("version") or 1)
        except (TypeError, ValueError):
            version = 1
        if version < CONFIG_VERSION and migrate_settings(settings):
            save_settings(settings)      # 迁移只做一次，写回后版本号也升上去
        return settings
    return Settings()


def save_settings(settings: Settings) -> None:
    APP_DIR.mkdir(parents=True, exist_ok=True)
    payload = {"version": CONFIG_VERSION, "settings": settings.to_dict()}
    CONFIG_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
