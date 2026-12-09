"""Content-keyed cache for expensive, independently reusable preprocessing stages."""
from __future__ import annotations

import shutil
import tempfile
from collections import Counter
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path



from .evidence import (
    ASSETS, EvidenceError, atomic_copy, canonical, check_cancelled, digest, file_digest,
    frame_capture, milliseconds, read_json, replace_file, require, stage_record,
)
from .frames import FrameInfo
from .publication import STATE, write_lock


def version_of(*packages) -> str | None:
    for package in packages:
        try:
            return version(package)
        except PackageNotFoundError:
            continue
    return None


def _cache_dir(pub, stage):
    return pub.root / STATE / "cache" / stage["stage"] / stage["fingerprint"]


def _output_digest(stage: str, payload, files: dict) -> str:
    if stage == "audio":
        return files["audio.wav"]
    if stage == "asr":
        return files[payload["primary"]]
    return digest(canonical(payload))


def load_stage(pub, stage, *, reusable=True):
    if not reusable or not stage["processor_version"]:
        return None
    folder = _cache_dir(pub, stage)
    try:
        require(folder.resolve() == pub.root.resolve() / folder.relative_to(pub.root), "unsafe cache path")
        record = read_json(folder / "record.json")
        files, payload, saved = (record[k] for k in ("files", "payload", "stage"))
        require(all(canonical(saved[k]) == canonical(stage[k]) for k in
                    ("stage", "scope", "fingerprint", "inputs", "params", "processor", "processor_version")),
                "cache stage mismatch")
        require(saved["status"] == "ok", "incomplete cache stage")
        for name, sha in files.items():
            require(Path(name).name == name and "\\" not in name and ":" not in name and
                    name not in ("", ".", "..", "record.json"), "invalid cache file")
            path = folder / name
            require(path.resolve().parent == folder.resolve() and file_digest(path) == sha, "cache file changed")
        require(saved["output_sha256"] == _output_digest(saved["stage"], payload, files), "cache digest mismatch")
        if saved["stage"] == "frames":
            require({f["compat_name"]: f["sha256"] for f in payload["captures"]} == files,
                    "cached frame metadata and files differ")
        if saved["stage"] == "asr":
            require("txt" in files, "missing cached transcript")
        return saved, payload, {name: folder / name for name in files}
    except (OSError, EvidenceError, ValueError, KeyError, TypeError):
        return None


def store_stage(pub, stage, payload, files=None, *, reusable=True):
    files = files or {}
    checksums = {name: file_digest(path) for name, path in files.items()}
    stage = {**stage, "output_sha256": _output_digest(stage["stage"], payload, checksums)}
    check_cancelled(pub.cancelled)
    if reusable and stage["processor_version"]:
        target = _cache_dir(pub, stage)
        require(target.resolve() == pub.root.resolve() / target.relative_to(pub.root), "unsafe cache directory")
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".stage-", dir=target.parent) as tmp:
            candidate = Path(tmp) / "entry"
            for name, path in files.items():
                atomic_copy(candidate / name, path)
            atomic_copy(candidate / "record.json", canonical(dict(stage=stage, payload=payload, files=checksums)))
            with write_lock(pub.root):
                check_cancelled(pub.cancelled)
                if not load_stage(pub, stage):
                    if target.exists():
                        replace_file(target, Path(tmp) / "invalid")
                    replace_file(candidate, target)
    return stage


def cached_audio(pub, video, source_sha, ffmpeg, extract, report):
    # The executable byte digest identifies the encoder and build without relying on its path or mtime.
    version = file_digest(ffmpeg) if ffmpeg and ffmpeg.is_file() else None
    stage = stage_record("audio", source_sha, "ffmpeg", version, {
        "track": "ffmpeg_default", "sample_rate": 16000, "channels": 1, "codec": "pcm_s16le",
    }, [source_sha])
    target = pub.workspace.audio_dir / f"{video.stem}.wav"
    cached = load_stage(pub, stage)
    if cached:
        stage, _, files = cached
        atomic_copy(target, files["audio.wav"])
        report("audio", 1.0, f"复用已校验音频：{target.name}")
    else:
        extract(video, target, ffmpeg=ffmpeg, report=report, cancelled=pub.cancelled)
        require(target.is_file(), "音频抽取未产生输出")
        stage = store_stage(pub, stage, None, {"audio.wav": target})
    pub.stages.append(stage)
    pub.local_audio = target, stage["output_sha256"]
    return target


def asr_configuration(model, device, language, model_dir):
    from .transcribe import is_complete, model_filename, resolve_device

    actual, fp16 = resolve_device(device)
    path = ((model_dir / model_filename(model)) if model_dir else
            Path.home() / ".cache" / "whisper" / model_filename(model))
    weights = file_digest(path) if is_complete(path, model) else None
    return dict(model=model, weights_id=weights, language=language or None, device=actual,
                precision="fp16" if fp16 else "fp32", decode={"whisper_cli_defaults": True},
                hotwords_id=None)


def cached_asr(pub, audio, settings, transcribe, report):
    sha = file_digest(audio)
    requested = dict(model=settings.whisper_model, device=settings.device)
    version = version_of("openai-whisper")
    model_dir = settings.whisper_model_dir_path()
    params = asr_configuration(settings.whisper_model, settings.device, settings.language, model_dir)
    stage = stage_record("asr", sha, "whisper", version, params, [sha], requested=requested)
    out = pub.workspace.transcript_dir
    hit = load_stage(pub, stage, reusable=bool(params["weights_id"]))
    if hit is None and not params["weights_id"]:
        # An earlier successful fallback is reusable only while its actual checkpoint and
        # effective configuration still match and the requested checkpoint is absent.
        previous = next((s for s in pub.previous.get("processing", [])
                         if s["stage"] == "asr" and s["scope"] == sha and
                         s.get("requested") == requested and s["status"] == "ok"), None)
        if previous and previous["params"]["model"] != requested["model"]:
            fallback = asr_configuration(previous["params"]["model"], settings.device,
                                         settings.language, model_dir)
            candidate = stage_record("asr", sha, "whisper", version, fallback, [sha], requested=requested)
            hit = load_stage(pub, candidate, reusable=bool(fallback["weights_id"]))
            if hit:
                stage = candidate
    with tempfile.TemporaryDirectory(prefix=".asr-", dir=pub.workspace.root) as tmp:
        if hit:
            cached, payload, files = hit
            stage = {**stage, "output_sha256": cached["output_sha256"]}
            report("transcribe", 1.0, "复用已校验转写")
        else:
            actual = {}
            txt = transcribe(audio, Path(tmp), model_name=settings.whisper_model, device=settings.device,
                             language=settings.language, model_dir=model_dir, report=report,
                             cancelled=pub.cancelled, evidence=actual)
            require(txt.is_file(), "转写未产生文本")
            params = actual or params
            stage = stage_record("asr", sha, "whisper", version, params, [sha], requested=requested)
            files = {path.suffix.lstrip("."): path for path in Path(tmp).iterdir()
                     if path.is_file() and path.stem == txt.stem and path.suffix in
                     (".json", ".srt", ".txt", ".vtt", ".tsv")}
            # Cache names are independent of the input file name.
            primary = next((name for name in ("json", "srt", "vtt", "txt") if name in files), None)
            require(primary is not None, "转写未产生可识别的输出")
            payload = {"primary": primary}
            stage = store_stage(pub, stage, payload, files, reusable=bool(params["weights_id"]))
        for suffix, source in files.items():
            atomic_copy(out / f"{audio.stem}.{suffix}", source)
        for suffix in {"txt", "json", "srt", "vtt", "tsv"} - files.keys():
            (out / f"{audio.stem}.{suffix}").unlink(missing_ok=True)
    pub.stages.append(stage)
    pub.transcript = out / f"{audio.stem}.{payload['primary']}"
    pub.transcript_origin = "whisper"
    timed = next((out / f"{audio.stem}.{s}" for s in ("srt", "vtt", "json") if s in files), None)
    return out / f"{audio.stem}.txt", timed


def cached_frames(pub, video, source_sha, extract, *, report, **params):
    version = version_of("opencv-python", "opencv-python-headless", "opencv-contrib-python")
    stage = stage_record("frames", source_sha, "opencv", version,
                         {**params, "clock": "frame_rate"}, [source_sha])
    out = pub.workspace.frames_dir
    hit = load_stage(pub, stage)
    with tempfile.TemporaryDirectory(prefix=".frames-", dir=pub.workspace.root) as tmp:
        if hit:
            stage, payload, files = hit
            report("frames", 1.0, f"复用 {len(files)} 张已校验截图")
        else:
            scan = {}
            saved = extract(video, Path(tmp), report=report, cancelled=pub.cancelled, scan=scan, **params)
            files = {f.path.name: f.path for f in saved}
            captures = []
            occurrence = Counter()
            for frame in sorted(saved, key=lambda f: (milliseconds(f.time_sec), f.index)):
                at = milliseconds(frame.time_sec)
                sha = file_digest(frame.path)
                captures.append(dict(at_ms=at, precision_ms=frame.precision_ms, time_source=frame.time_source,
                                     occurrence=occurrence[at], capture_reason=frame.reason,
                                     asset_relpath=f"{ASSETS}/{sha}.jpg", sha256=sha,
                                     compat_name=frame.path.name))
                occurrence[at] += 1
            scan_end = scan.get("end_ms")
            ranges = ([dict(start_ms=0, end_ms=scan_end)] if scan_end else
                      ([] if scan_end == 0 or not saved else None))
            payload = {"captures": frame_capture(captures), "scan_ranges": ranges}
            stage = store_stage(pub, stage, payload, files)
        for path in out.glob("*.jpg"):
            if path.name not in files:
                path.unlink()
        if not hit:
            shutil.rmtree(out / "_ocr", ignore_errors=True)
        for name, source in files.items():
            atomic_copy(out / name, source)
    pub.stages.append(stage)
    pub.scan_ranges = payload["scan_ranges"]
    pub.frame_info = {}
    for i, capture in enumerate(payload["captures"], 1):
        path = out / capture["compat_name"]
        frame = FrameInfo(i, capture["at_ms"] / 1000, path, capture["capture_reason"],
                          capture["time_source"], capture["precision_ms"])
        pub.frame_info[path.name] = frame
    return list(pub.frame_info.values())
