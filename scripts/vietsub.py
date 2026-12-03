#!/usr/bin/env python3
"""Vietsub helper: Chinese video -> Vietnamese subtitles (translation done by Claude).

Standalone: needs only Python 3.10+, `pip install faster-whisper`, and ffmpeg/ffprobe on PATH.
The mechanical work (ASR, chunking, validation, SRT building, burn-in) lives here so Claude
spends its tokens on translation only.

Two sources: `transcribe` (speech, faster-whisper) or `ocr` (subtitles burned into the video,
RapidOCR). `screen` + `overlay` translate other on-screen Chinese text on request; `dub` replaces
the Chinese voice with a Vietnamese AI voice (VieNeu-TTS preset; optional cloning).

Run from the repo root:

    python scripts/vietsub.py init        --project P --video input/stream.mp4
    python scripts/vietsub.py transcribe  --project P [--model large-v3]
    python scripts/vietsub.py status      --project P          # what to translate next
    python scripts/vietsub.py build-script --project P         # -> awaiting_human
    python scripts/vietsub.py approve     --project P          # after the user says OK
    python scripts/vietsub.py subs        --project P          # assets stage
    python scripts/vietsub.py render      --project P [--mode hard|soft|both]

Working files live in projects/<P>/work/:
    job.json                 source video + settings + progress ("stage", "approved")
    zh_segments.json         compact transcript (id, start, end, zh, flag)
    chunks/zh_000.jsonl      input for the agent, one JSON object per line
    chunks/vi_000.jsonl      agent output: {"id": <same id>, "vi": "<Vietnamese>"}
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
PROJECTS_DIR = Path(os.environ.get("VIETSUB_PROJECTS_DIR") or (REPO_ROOT / "projects"))

MAX_CHARS_PER_LINE = 42
MAX_LINES = 2
MIN_CUE_SECONDS = 1.0
MAX_CUE_SECONDS = 7.0
TARGET_CPS = 17.0  # comfortable Vietnamese reading speed (chars / second)
GAP = 0.05

# Phrases Whisper is known to hallucinate on silence / music in Chinese audio.
HALLUCINATION_PATTERNS = [
    "字幕由", "字幕提供", "Amara", "请不吝点赞", "订阅", "转发", "打赏支持",
    "明镜", "点点栏目", "优优独播", "谢谢观看", "感谢观看", "下期再见",
]


# --------------------------------------------------------------------------- utils

def _proj(project: str) -> Path:
    return PROJECTS_DIR / project


def _work(project: str) -> Path:
    return _proj(project) / "work"


def _chunks(project: str) -> Path:
    return _work(project) / "chunks"


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def _read_jsonl(path: Path) -> list[dict]:
    rows = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise SystemExit(f"{path.name}: line {n} is not valid JSON: {exc}")
    return rows


def _job(project: str) -> dict:
    path = _work(project) / "job.json"
    if not path.exists():
        raise SystemExit(f"Project {project!r} not initialised. Run: vietsub.py init --project {project} --video <file>")
    return _read_json(path)


def _fmt_clock(sec: float) -> str:
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _srt_ts(sec: float) -> str:
    ms = int(round(max(sec, 0) * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _ffprobe_duration(path: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    return float(out)


def _ffprobe_video(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height,codec_name,r_frame_rate",
         "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout
    streams = json.loads(out).get("streams") or [{}]
    return streams[0]


def _set_job(project: str, **fields: Any) -> dict:
    """Merge fields into work/job.json (the only state file)."""
    job = _job(project)
    job.update(fields)
    _write_json(_work(project) / "job.json", job)
    return job


def _rel(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def _ass_style(style: dict) -> str:
    """ASS force_style string for ffmpeg's subtitles filter."""
    def _safe(val: Any) -> str:
        # values end up inside -vf "...force_style='...'": strip chars that could break out
        return "".join(c for c in str(val) if c not in "'\\:,;[]=")
    return ",".join([
        f"FontName={_safe(style['font'])}", f"FontSize={_safe(style['font_size'])}",
        f"Bold={1 if style.get('bold', True) else 0}",
        "PrimaryColour=&H00FFFFFF", "OutlineColour=&H00000000", "BorderStyle=1",
        f"Outline={_safe(style['outline_width'])}", "Shadow=0",
        f"MarginV={_safe(style['margin_v'])}", f"Alignment={_safe(style['alignment'])}",
    ])


def _sub_filter(path: Path, style: dict) -> str:
    escaped = str(path.resolve()).replace("\\", "/").replace(":", "\\:")
    return f"subtitles='{escaped}':force_style='{_ass_style(style)}'"


# --------------------------------------------------------------------------- init

def cmd_init(a: argparse.Namespace) -> None:
    video = Path(a.video).expanduser().resolve()
    if not video.exists():
        raise SystemExit(f"Video not found: {video}")
    if (_work(a.project) / "job.json").exists():
        raise SystemExit(f"Project {a.project!r} already exists. Use status to resume.")
    job = {
        "video": str(video),
        "source_language": a.source_lang,
        "target_language": "vi",
        "glossary": a.glossary,
        "chunk_size": a.chunk_size,
        "duration_seconds": round(_ffprobe_duration(video), 3),
        "mode": a.mode,
        "position": a.position,
        "stage": "initialised",
        "approved": False,
    }
    _write_json(_work(a.project) / "job.json", job)
    print(f"OK project={a.project} video={video.name} duration={_fmt_clock(job['duration_seconds'])}")
    print(f"Next: python scripts/vietsub.py transcribe --project {a.project}   (audio)\n"
          f"   or: python scripts/vietsub.py ocr --project {a.project}          (burned-in Chinese subtitles)")


# --------------------------------------------------------------------------- transcribe

def _looks_hallucinated(text: str, prev: list[str]) -> bool:
    if any(p in text for p in HALLUCINATION_PATTERNS):
        return True
    if len(prev) >= 2 and text and text == prev[-1] == prev[-2]:
        return True
    # one short token repeated many times, e.g. "嗯嗯嗯嗯嗯嗯嗯嗯"
    if len(text) >= 8 and len(set(text)) <= 2:
        return True
    return False


def _add_cuda_dlls() -> None:
    """Windows: expose cuBLAS/cuDNN from the pip wheels (nvidia-cublas-cu12, nvidia-cudnn-cu12)."""
    if os.name != "nt":
        return
    import importlib.util
    spec = importlib.util.find_spec("nvidia")
    if spec is None or not spec.submodule_search_locations:
        return
    for root in spec.submodule_search_locations:
        for bin_dir in Path(root).glob("*/bin"):
            os.add_dll_directory(str(bin_dir))
            os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")


SEP_RATE = 44100          # Demucs htdemucs sample rate
SEP_BLOCK_SECONDS = 300   # process long VODs in 5-minute blocks to bound RAM/VRAM
ASR_RATE = 16000


def _separate_vocals(video: str, out_wav: Path | None, accomp_out: Path | None = None,
                     vocals_hq_out: Path | None = None) -> dict | None:
    """Strip background music with Demucs (htdemucs) and write a 16 kHz mono vocals track.

    Optionally also writes the accompaniment (everything but the voice, 44.1 kHz stereo FLAC; the
    background bed for dubbing) and the vocals at 44.1 kHz mono (voice-clone reference material).

    Also returns per-second RMS levels of the vocals and of the music (drums+bass+other),
    used to flag segments where music dominates (likely song lyrics, not the streamer).
    Returns None when torch/demucs are not installed.
    """
    try:
        import numpy as np
        import soundfile as sf
        import torch
        from demucs.apply import apply_model
        from demucs.pretrained import get_model
        from julius import resample_frac
    except ImportError as exc:
        print(f"WARNING vocal separation skipped ({exc.name} not installed); "
              "transcribing the original audio", flush=True)
        return None

    device = "cuda" if torch.cuda.is_available() else "cpu"
    model = get_model("htdemucs").to(device).eval()
    vocals_idx = model.sources.index("vocals")
    print(f"Separating vocals with Demucs htdemucs on {device}...", flush=True)

    proc = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-i", video, "-vn", "-ac", "2", "-ar", str(SEP_RATE),
         "-f", "f32le", "-"], stdout=subprocess.PIPE)
    block_bytes = SEP_BLOCK_SECONDS * SEP_RATE * 2 * 4
    voc_lvl: list[float] = []
    mus_lvl: list[float] = []
    done = 0.0
    import contextlib
    with contextlib.ExitStack() as files:
        def _open(path: Path | None, rate: int, ch: int, fmt: str, subtype: str):
            if path is None:
                return None
            path.parent.mkdir(parents=True, exist_ok=True)
            return files.enter_context(sf.SoundFile(str(path), "w", samplerate=rate, channels=ch,
                                                    format=fmt, subtype=subtype))
        wav = _open(out_wav, ASR_RATE, 1, "WAV", "PCM_16")
        acc = _open(accomp_out, SEP_RATE, 2, "FLAC", "PCM_16")
        vhq = _open(vocals_hq_out, SEP_RATE, 1, "FLAC", "PCM_16")
        while True:
            raw = proc.stdout.read(block_bytes)
            if not raw:
                break
            pcm = np.frombuffer(raw[: len(raw) // 8 * 8], dtype=np.float32).reshape(-1, 2).T
            mix = torch.from_numpy(pcm.copy()).to(device)
            ref = mix.mean(0)
            mean, std = ref.mean(), ref.std() + 1e-8
            with torch.no_grad():
                stems = apply_model(model, ((mix - mean) / std)[None], device=device,
                                    split=True, overlap=0.25, progress=False)[0]
            stems = stems * std + mean
            vocals = stems[vocals_idx].mean(0)
            music = (stems.sum(0) - stems[vocals_idx]).mean(0)
            for sig, lvl in ((vocals, voc_lvl), (music, mus_lvl)):
                n = sig.shape[-1] // SEP_RATE * SEP_RATE
                if n:
                    lvl.extend(sig[:n].reshape(-1, SEP_RATE).pow(2).mean(1).sqrt().cpu().tolist())
            if wav is not None:
                wav.write(resample_frac(vocals, SEP_RATE, ASR_RATE).clamp(-1, 1).cpu().numpy())
            if acc is not None:
                acc.write((stems.sum(0) - stems[vocals_idx]).clamp(-1, 1).T.cpu().numpy())
            if vhq is not None:
                vhq.write(vocals.clamp(-1, 1).cpu().numpy())
            done += pcm.shape[1] / SEP_RATE
            print(f"\r  {_fmt_clock(done)}", end="", flush=True)
    print(flush=True)
    if proc.wait() != 0:
        raise SystemExit("ffmpeg failed to decode the audio track")
    del model
    if device == "cuda":
        torch.cuda.empty_cache()
    return {"vocals_rms": [round(x, 5) for x in voc_lvl], "music_rms": [round(x, 5) for x in mus_lvl]}


def _music_dominant(levels: dict | None, start: float, end: float) -> bool:
    """True when the music stem is louder than the vocal stem over [start, end)."""
    if not levels:
        return False
    a, b = int(start), max(int(start) + 1, int(end + 0.999))
    voc, mus = levels["vocals_rms"][a:b], levels["music_rms"][a:b]
    if not voc:
        return False
    return sum(mus) / len(mus) > 1.2 * (sum(voc) / len(voc))


def _whisper(video: str, model_size: str, language: str) -> dict:
    """Run faster-whisper (CUDA if CTranslate2 sees a GPU, else CPU int8) with VAD."""
    _add_cuda_dlls()
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        raise SystemExit("faster-whisper is not installed. Run: pip install faster-whisper")

    device, compute_type = "cpu", "int8"
    try:
        import ctranslate2
        if ctranslate2.get_cuda_device_count() > 0:
            supported = ctranslate2.get_supported_compute_types("cuda")
            for cand in ("float16", "int8_float16", "float32"):
                if cand in supported:
                    device, compute_type = "cuda", cand
                    break
    except Exception:
        pass

    def run(dev: str, ct: str) -> list[dict]:
        model = WhisperModel(model_size, device=dev, compute_type=ct)
        it, _info = model.transcribe(video, language=language, vad_filter=True,
                                     condition_on_previous_text=False)  # avoids repetition loops
        out = []
        for seg in it:  # lazy iterator: draining it here keeps CUDA DLL errors inside the fallback
            out.append({"start": round(seg.start, 3), "end": round(seg.end, 3), "text": seg.text.strip()})
            print(f"\r  {_fmt_clock(seg.end)}", end="", flush=True)
        print(flush=True)
        return out

    fallback = None
    try:
        segments = run(device, compute_type)
    except Exception as exc:
        if device == "cpu":
            raise
        fallback = f"{type(exc).__name__}: {exc}"
        print(f"GPU failed ({fallback}); falling back to CPU int8", flush=True)
        device, compute_type = "cpu", "int8"
        segments = run(device, compute_type)
    return {"segments": segments, "device": device, "compute_type": compute_type,
            "language": language, "gpu_fallback_reason": fallback}


def _write_zh_chunks(project: str, segs: list[dict], size: int) -> int:
    """Split segments into chunks/zh_NNN.jsonl (agent input). Returns the chunk count."""
    chunk_dir = _chunks(project)
    if chunk_dir.exists():
        for f in chunk_dir.glob("zh_*.jsonl"):
            f.unlink()
    chunk_dir.mkdir(parents=True, exist_ok=True)
    n_chunks = 0
    for i in range(0, len(segs), size):
        rows = []
        for s in segs[i:i + size]:
            row = {"id": s["id"], "t": _fmt_clock(s["start"]), "zh": s["zh"]}
            if "flag" in s:
                row["flag"] = s["flag"]
            rows.append(json.dumps(row, ensure_ascii=False))
        (chunk_dir / f"zh_{n_chunks:03d}.jsonl").write_text("\n".join(rows) + "\n", encoding="utf-8")
        n_chunks += 1
    return n_chunks


def cmd_transcribe(a: argparse.Namespace) -> None:
    job = _job(a.project)
    if (_work(a.project) / "zh_segments.json").exists() and not a.force:
        raise SystemExit("Already transcribed (work/zh_segments.json exists). Use --force to redo.")
    print(f"Transcribing {Path(job['video']).name} with faster-whisper {a.model} "
          f"(lang={job['source_language']}). Long videos on CPU can take a while...", flush=True)
    asr_dir = _work(a.project) / "asr"
    audio, levels = job["video"], None
    if not a.no_separate:
        vocals_wav = asr_dir / "vocals.wav"
        levels_path = asr_dir / "levels.json"
        if vocals_wav.exists() and levels_path.exists() and not a.force_separate:
            print(f"Reusing {_rel(vocals_wav)}", flush=True)
            levels = _read_json(levels_path)
        else:
            levels = _separate_vocals(job["video"], vocals_wav, asr_dir / "accomp.flac",
                                      asr_dir / "vocals_44k.flac")
            if levels:
                _write_json(levels_path, levels)
        if levels:
            audio = str(vocals_wav)
    data = _whisper(audio, a.model, job["source_language"])
    data["audio"] = audio
    _write_json(asr_dir / "raw_transcript.json", data)

    segs, prev = [], []
    for s in data["segments"]:
        text = (s.get("text") or "").strip()
        if not text:
            continue
        seg = {"id": len(segs), "start": s["start"], "end": s["end"], "zh": text}
        if _looks_hallucinated(text, prev):
            seg["flag"] = "suspect_asr"
        elif _music_dominant(levels, s["start"], s["end"]):
            seg["flag"] = "music"
        prev.append(text)
        segs.append(seg)

    work = _work(a.project)
    _write_json(work / "zh_segments.json", {
        "model": a.model, "device": data.get("device"),
        "language": data.get("language"), "vocals_separated": levels is not None,
        "segments": segs,
    })

    n_chunks = _write_zh_chunks(a.project, segs, job["chunk_size"])

    flagged = sum(1 for s in segs if s.get("flag") == "suspect_asr")
    music = sum(1 for s in segs if s.get("flag") == "music")
    _set_job(a.project, stage="transcribed", approved=False)
    print(f"OK segments={len(segs)} chunks={n_chunks} suspect_asr={flagged} music={music} device={data.get('device')}")
    print(f"Next: python scripts/vietsub.py status --project {a.project}")


# --------------------------------------------------------------------------- ocr (burned-in subtitles)

OCR_MIN_SCORE = 0.6
OCR_SAME_TEXT = 0.75     # difflib ratio above which two OCR readings are the same subtitle
OCR_SKIP_DIFF = 2.0      # mean abs gray diff below which a frame is treated as unchanged


def _ocr_engine():
    """RapidOCR (PP-OCR). PyTorch on CUDA when available (~30 ms/frame), else ONNX CPU mobile models."""
    import warnings
    warnings.filterwarnings("ignore", category=UserWarning)
    try:
        from rapidocr import EngineType, ModelType, OCRVersion, RapidOCR
    except ImportError:
        raise SystemExit("rapidocr is not installed. Run: pip install -r requirements.txt")
    base = {"Det.limit_type": "max", "Det.limit_side_len": 960, "Global.use_cls": False,
            "Global.log_level": "error"}
    try:
        import torch
        if torch.cuda.is_available():
            eng = RapidOCR(params={**base, "Det.engine_type": EngineType.TORCH,
                                   "Rec.engine_type": EngineType.TORCH, "EngineConfig.torch.use_cuda": True})
            return eng, "cuda"
    except Exception as exc:
        print(f"GPU OCR failed ({type(exc).__name__}: {exc}); using CPU", flush=True)
    eng = RapidOCR(params={**base, "Det.ocr_version": OCRVersion.PPOCRV5, "Det.model_type": ModelType.MOBILE,
                           "Rec.ocr_version": OCRVersion.PPOCRV5, "Rec.model_type": ModelType.MOBILE})
    return eng, "cpu"


def _ocr_boxes(engine, img) -> list[dict]:
    """[{x, y, w, h, text, score}] for every text line found in a BGR image."""
    r = engine(img)
    if r.boxes is None or not r.txts:
        return []
    out = []
    for box, txt, sc in zip(r.boxes, r.txts, r.scores):
        txt = (txt or "").strip()
        if not txt or sc < OCR_MIN_SCORE:
            continue
        xs, ys = [p[0] for p in box], [p[1] for p in box]
        x, y = int(min(xs)), int(min(ys))
        out.append({"x": x, "y": y, "w": int(max(xs)) - x, "h": int(max(ys)) - y,
                    "text": txt, "score": round(float(sc), 3)})
    return out


def _norm_zh(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", text)


def _similar(a: str, b: str) -> float:
    import difflib
    a, b = _norm_zh(a), _norm_zh(b)
    if not a or not b:
        return 1.0 if a == b else 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def _parse_time(text: str) -> float:
    """'83.5', '01:23', '1:02:03.5' -> seconds."""
    sec = 0.0
    for part in str(text).strip().split(":"):
        sec = sec * 60 + float(part)
    return sec


def _ffmpeg_frames(video: str, start: float, duration: float | None, fps: float,
                   crop: tuple[int, int, int, int] | None, size: tuple[int, int]):
    """Yield (t, BGR ndarray) frames sampled at `fps`, optionally cropped to (x, y, w, h)."""
    import numpy as np
    w, h = (crop[2], crop[3]) if crop else size
    # convert to RGB before cropping: crop on yuv420 rounds odd sizes and the frames come out sheared
    vf = f"fps={fps},format=bgr24" + (f",crop={crop[2]}:{crop[3]}:{crop[0]}:{crop[1]}" if crop else "")
    cmd = ["ffmpeg", "-v", "error", "-ss", f"{max(start, 0):.3f}"]
    if duration is not None:
        cmd += ["-t", f"{duration:.3f}"]
    cmd += ["-i", video, "-an", "-vf", vf, "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)  # early stop = broken pipe
    n, frame_bytes = 0, w * h * 3
    try:
        while True:
            raw = proc.stdout.read(frame_bytes)
            if len(raw) < frame_bytes:
                break
            yield start + n / fps, np.frombuffer(raw, np.uint8).reshape(h, w, 3)
            n += 1
    finally:
        proc.stdout.close()
        proc.kill()
        proc.wait()


def _grab_frame(video: str, t: float):
    import cv2
    import numpy as np
    out = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.3f}", "-i", video, "-frames:v", "1",
                          "-f", "image2pipe", "-vcodec", "png", "-"], capture_output=True, check=True).stdout
    img = cv2.imdecode(np.frombuffer(out, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise SystemExit(f"Could not read a frame at {_fmt_clock(t)}")
    return img


def _detect_sub_band(engine, video: str, dur: float, width: int, height: int, samples: int = 40) -> dict | None:
    """Find the horizontal band holding burned-in subtitles.

    Samples frames across the video; keeps lines in the lower half whose text changes between
    samples (static titles/watermarks repeat), and picks the row covered in the most samples.
    """
    per_sample: list[list[dict]] = []
    counts: dict[str, int] = {}
    for i in range(samples):
        t = dur * (0.03 + 0.94 * i / max(samples - 1, 1))
        boxes = [b for b in _ocr_boxes(engine, _grab_frame(video, t))
                 if b["y"] + b["h"] / 2 > height * 0.5 and b["h"] < height * 0.15]
        per_sample.append(boxes)
        for k in {_norm_zh(b["text"]) for b in boxes}:
            counts[k] = counts.get(k, 0) + 1
    changing = [[b for b in boxes if counts[_norm_zh(b["text"])] <= max(2, samples // 5)]
                for boxes in per_sample]
    best_y, best_n = None, 0
    for y in range(height // 2, height, 2):
        n = sum(1 for boxes in changing if any(b["y"] <= y <= b["y"] + b["h"] for b in boxes))
        if n > best_n:
            best_y, best_n = y, n
    if best_y is None or best_n < 3:
        return None
    hits = [b for boxes in changing for b in boxes if b["y"] <= best_y <= b["y"] + b["h"]]
    ys1 = sorted(b["y"] for b in hits)
    ys2 = sorted(b["y"] + b["h"] for b in hits)
    line_h = sorted(b["h"] for b in hits)[len(hits) // 2]
    top = ys1[int(len(ys1) * 0.05)] - int(line_h * 0.35)
    bottom = ys2[min(int(len(ys2) * 0.95), len(ys2) - 1)] + int(line_h * 0.35)
    top, bottom = max(top, 0), min(bottom, height)
    return {"y": top, "h": bottom - top, "line_h": line_h, "hits": best_n, "samples": samples}


def _band_text(boxes: list[dict]) -> tuple[str, float]:
    """Join the lines found inside the subtitle band (top-to-bottom, left-to-right)."""
    if not boxes:
        return "", 0.0
    rows: list[list[dict]] = []
    for b in sorted(boxes, key=lambda b: b["y"]):
        if rows and abs(rows[-1][0]["y"] - b["y"]) < b["h"] * 0.6:
            rows[-1].append(b)
        else:
            rows.append([b])
    text = " ".join("".join(x["text"] for x in sorted(r, key=lambda b: b["x"])) for r in rows)
    return text, min(b["score"] for b in boxes)


def _frames_to_segments(frames: list[tuple[float, str, float]], step: float) -> list[dict]:
    """Collapse per-frame readings into subtitle segments with start/end times."""
    runs: list[dict] = []
    for t, text, score in frames:
        cur = runs[-1] if runs else None
        if cur and text and _similar(text, cur["ref"]) >= OCR_SAME_TEXT and t - cur["last"] <= step * 2.5:
            cur["last"] = t
            cur["variants"][text] = cur["variants"].get(text, 0) + 1
            cur["scores"].append(score)
            if cur["variants"][text] > cur["variants"].get(cur["ref"], 0):
                cur["ref"] = text
        elif text:
            runs.append({"first": t, "last": t, "ref": text, "variants": {text: 1}, "scores": [score]})
        # empty frames simply end the run (the next text starts a new one unless it is within 2.5 steps)
    segs = []
    for r in runs:
        n = sum(r["variants"].values())
        avg = sum(r["scores"]) / len(r["scores"])
        if n == 1 and avg < 0.85:
            continue  # single blurry frame during a fade
        seg = {"start": round(r["first"], 3), "end": round(r["last"] + step, 3), "zh": r["ref"]}
        if avg < 0.8:
            seg["flag"] = "suspect_ocr"
        segs.append(seg)
    return segs


def cmd_ocr(a: argparse.Namespace) -> None:
    import cv2
    import numpy as np
    job = _job(a.project)
    work = _work(a.project)
    if (work / "zh_segments.json").exists() and not a.force:
        raise SystemExit("Already has work/zh_segments.json. Use --force to redo.")
    video, dur = job["video"], job["duration_seconds"]
    info = _ffprobe_video(Path(video))
    width, height = int(info["width"]), int(info["height"])
    engine, device = _ocr_engine()
    print(f"OCR engine: RapidOCR PP-OCR on {device}", flush=True)

    if a.band_y is not None and a.band_h:
        band = {"y": a.band_y, "h": a.band_h, "manual": True}
    else:
        print("Detecting the subtitle band...", flush=True)
        band = _detect_sub_band(engine, video, dur, width, height)
        if not band:
            sample = work / "ocr_sample.jpg"
            cv2.imwrite(str(sample), _grab_frame(video, dur / 2))
            raise SystemExit(f"Could not find burned-in subtitles automatically. Look at {_rel(sample)} "
                             "and pass --band-y Y --band-h H (pixels).")
    band["y"] = max(0, min(band["y"], height - 2))
    band["h"] = max(2, min(band["h"], height - band["y"]))
    print(f"Subtitle band: y={band['y']} h={band['h']} (of {width}x{height})", flush=True)
    preview = _grab_frame(video, dur / 2)
    cv2.rectangle(preview, (0, band["y"]), (width - 1, band["y"] + band["h"]), (0, 255, 255), 3)
    cv2.imwrite(str(work / "ocr_band.jpg"), preview)

    step = 1.0 / a.fps
    frames: list[tuple[float, str, float]] = []
    prev_small, prev_read, n_ocr = None, ("", 0.0), 0
    crop = (0, band["y"], width, band["h"])
    for t, img in _ffmpeg_frames(video, 0.0, None, a.fps, crop, (width, height)):
        small = cv2.resize(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), None, fx=0.25, fy=0.25)
        if prev_small is None or float(np.mean(cv2.absdiff(small, prev_small))) >= OCR_SKIP_DIFF:
            boxes = [b for b in _ocr_boxes(engine, img) if b["h"] >= band.get("line_h", 0) * 0.5]
            prev_read = _band_text(boxes)
            prev_small = small
            n_ocr += 1
        frames.append((t, *prev_read))
        if len(frames) % int(a.fps * 30) == 0:
            print(f"\r  {_fmt_clock(t)} / {_fmt_clock(dur)}", end="", flush=True)
    print(flush=True)

    segs = _frames_to_segments(frames, step)
    for i, s in enumerate(segs):
        s["id"] = i
    segs = [{"id": s["id"], **{k: v for k, v in s.items() if k != "id"}} for s in segs]
    _write_json(work / "ocr" / "frames.json", [{"t": round(t, 3), "zh": x, "score": sc} for t, x, sc in frames])
    _write_json(work / "zh_segments.json", {"source": "ocr", "device": device, "fps": a.fps,
                                            "band": band, "segments": segs})
    n_chunks = _write_zh_chunks(a.project, segs, job["chunk_size"])
    suspect = sum(1 for s in segs if s.get("flag") == "suspect_ocr")
    _set_job(a.project, stage="transcribed", approved=False, source="ocr", sub_band=band)
    print(f"OK segments={len(segs)} chunks={n_chunks} suspect_ocr={suspect} "
          f"frames={len(frames)} ocr_calls={n_ocr} device={device}")
    print(f"Band preview: {_rel(work / 'ocr_band.jpg')}")
    print(f"Next: python scripts/vietsub.py status --project {a.project}")


# --------------------------------------------------------------------------- fetch (Bilibili subtitles)

BILI_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
BILI_COOKIE_FILE = REPO_ROOT / ".bilibili_cookie"
WBI_TAB = [46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49, 33, 9, 42, 19,
           29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
           22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52]


def _bili_cookie(arg: str | None) -> str:
    """Cookie header: --cookie, env BILI_COOKIE, or the .bilibili_cookie file (gitignored).
    Accepts the full cookie string or just the SESSDATA value."""
    raw = arg or os.environ.get("BILI_COOKIE") or ""
    if not raw and BILI_COOKIE_FILE.exists():
        raw = BILI_COOKIE_FILE.read_text(encoding="utf-8")
    raw = raw.strip()
    if raw and "=" not in raw:
        raw = f"SESSDATA={raw}"
    return raw


def _bili_get(url: str, cookie: str = "", params: dict | None = None) -> Any:
    import urllib.parse
    import urllib.request
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={
        "User-Agent": BILI_UA, "Referer": "https://www.bilibili.com/",
        **({"Cookie": cookie} if cookie else {}),
    })
    import urllib.error
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            body = r.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        hint = ""
        if exc.code == 412:
            hint = (" — Bilibili từ chối request. Dán nguyên chuỗi cookie của trình duyệt đang đăng nhập "
                    f"bilibili.com (gồm SESSDATA, buvid3) vào {_rel(BILI_COOKIE_FILE)}; xem CLAUDE.md.")
        raise SystemExit(f"HTTP {exc.code} {url.split('?')[0]}{hint}")
    except urllib.error.URLError as exc:
        raise SystemExit(f"Không kết nối được {url.split('?')[0]}: {exc.reason}")
    return json.loads(body)


def _bili_api(url: str, cookie: str, params: dict | None = None) -> dict:
    data = _bili_get(url, cookie, params)
    if data.get("code") != 0:
        raise SystemExit(f"Bilibili API error {data.get('code')}: {data.get('message')} ({url})")
    return data["data"]


def _wbi_sign(params: dict, cookie: str) -> dict:
    import hashlib
    import time
    import urllib.parse
    nav = _bili_get("https://api.bilibili.com/x/web-interface/nav", cookie)
    img = nav["data"]["wbi_img"]
    key = "".join(Path(u).stem for u in (img["img_url"], img["sub_url"]))
    mixin = "".join(key[i] for i in WBI_TAB)[:32]
    signed = {**params, "wts": int(time.time())}
    signed = {k: "".join(c for c in str(v) if c not in "!'()*") for k, v in sorted(signed.items())}
    signed["w_rid"] = hashlib.md5((urllib.parse.urlencode(signed) + mixin).encode()).hexdigest()
    return signed


def _parse_bili_url(url: str) -> tuple[str, int]:
    """-> (bvid, page). Follows b23.tv short links."""
    import urllib.parse
    import urllib.request
    url = url.strip()
    if re.fullmatch(r"BV[0-9A-Za-z]{10}", url):
        return url, 1
    if "b23.tv" in url:
        req = urllib.request.Request(url if url.startswith("http") else "https://" + url,
                                     headers={"User-Agent": BILI_UA})
        with urllib.request.urlopen(req, timeout=20) as r:
            url = r.geturl()
    m = re.search(r"(BV[0-9A-Za-z]{10})", url)
    if not m:
        raise SystemExit(f"Không thấy mã BV trong link: {url}")
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    page = int((q.get("p") or ["1"])[0])
    return m.group(1), page


def cmd_fetch(a: argparse.Namespace) -> None:
    cookie = _bili_cookie(a.cookie)
    bvid, page = _parse_bili_url(a.url)
    if a.page:
        page = a.page
    view = _bili_api("https://api.bilibili.com/x/web-interface/view", cookie, {"bvid": bvid})
    pages = view.get("pages") or []
    if not 1 <= page <= max(len(pages), 1):
        raise SystemExit(f"Video chỉ có {len(pages)} phần (P1..P{len(pages)}), không có P{page}.")
    pg = pages[page - 1]
    project = a.project or (f"bili-{bvid}" + (f"-p{page}" if len(pages) > 1 else ""))
    work = _work(project)
    job_path = work / "job.json"

    if (work / "zh_segments.json").exists() and not a.force:
        print(f"Project {project!r} already has work/zh_segments.json (use --force to refetch).")
        print(f"Next: python scripts/vietsub.py status --project {project}")
        return

    print(f"{bvid} P{page}/{len(pages)}: {view.get('title')} | {pg.get('part')} "
          f"| {_fmt_clock(pg.get('duration', 0))} | UP: {view.get('owner', {}).get('name')}", flush=True)
    params = {"aid": view["aid"], "cid": pg["cid"]}
    try:
        player = _bili_api("https://api.bilibili.com/x/player/wbi/v2", cookie, _wbi_sign(params, cookie))
    except (SystemExit, KeyError, OSError):
        player = _bili_api("https://api.bilibili.com/x/player/v2", cookie, params)
    subs = (player.get("subtitle") or {}).get("subtitles") or []
    if not cookie and not subs:
        raise SystemExit("Không lấy được danh sách phụ đề: sub AI của Bilibili cần đăng nhập. "
                         f"Lưu cookie SESSDATA vào {_rel(BILI_COOKIE_FILE)} (xem CLAUDE.md) rồi chạy lại.")
    zh = [s for s in subs if s.get("lan", "").lower() in ("zh-cn", "zh-hans", "zh", "zh-hant", "ai-zh")]
    if not zh:
        langs = ", ".join(s.get("lan", "?") for s in subs) or "không có"
        raise SystemExit(f"Video này không có phụ đề tiếng Trung (có: {langs}). "
                         "Tải video bằng yt-dlp rồi dùng init + transcribe.")
    # Prefer subtitles written by the uploader over the AI ones.
    pick = sorted(zh, key=lambda s: s.get("lan", "").startswith("ai-"))[0]
    sub_url = pick.get("subtitle_url") or ""
    if not sub_url:
        raise SystemExit("Bilibili trả về link phụ đề rỗng — cookie SESSDATA có thể đã hết hạn.")
    if sub_url.startswith("//"):
        sub_url = "https:" + sub_url
    body = _bili_get(sub_url).get("body") or []

    segs = []
    for row in body:
        text = re.sub(r"\s+", " ", str(row.get("content") or "")).strip()
        if not text:
            continue
        segs.append({"id": len(segs), "start": round(float(row["from"]), 3),
                     "end": round(float(row["to"]), 3), "zh": text})
    if not segs:
        raise SystemExit("File phụ đề rỗng.")

    bili = {"bvid": bvid, "page": page, "aid": view["aid"], "cid": pg["cid"],
            "title": view.get("title"), "part": pg.get("part"),
            "owner": view.get("owner", {}).get("name"),
            "url": f"https://www.bilibili.com/video/{bvid}" + (f"?p={page}" if page > 1 else ""),
            "subtitle_lan": pick.get("lan")}
    if job_path.exists():
        job = _set_job(project, bilibili=bili, source="bilibili", stage="transcribed", approved=False)
    else:
        job = {"video": None, "source_language": "zh", "target_language": "vi",
               "glossary": a.glossary, "chunk_size": a.chunk_size,
               "duration_seconds": float(pg.get("duration") or segs[-1]["end"]),
               "mode": "hard", "position": "bottom", "source": "bilibili", "bilibili": bili,
               "stage": "transcribed", "approved": False}
        _write_json(job_path, job)
    if a.video:
        video = Path(a.video).expanduser().resolve()
        if not video.exists():
            raise SystemExit(f"Video not found: {video}")
        _set_job(project, video=str(video), duration_seconds=round(_ffprobe_duration(video), 3))
    _write_json(work / "zh_segments.json", {"source": "bilibili", "subtitle_lan": pick.get("lan"),
                                            "segments": segs})
    n_chunks = _write_zh_chunks(project, segs, job["chunk_size"])
    print(f"OK project={project} segments={len(segs)} chunks={n_chunks} subtitle={pick.get('lan')}")
    print(f"Next: python scripts/vietsub.py status --project {project}")


# --------------------------------------------------------------------------- on-screen text (on request)

def _screen_dir(project: str) -> Path:
    return _work(project) / "screen"


def _overlays_path(project: str) -> Path:
    return _work(project) / "overlays.json"


def _load_overlays(project: str) -> list[dict]:
    p = _overlays_path(project)
    return _read_json(p) if p.exists() else []


def _tkey(t: float) -> str:
    return f"{int(t // 60):02d}m{t % 60:05.2f}s".replace(".", "_")


def cmd_screen(a: argparse.Namespace) -> None:
    """OCR the whole frame at a time and list every text box (numbered), with an annotated image."""
    import cv2
    job = _job(a.project)
    t = _parse_time(a.at)
    if not 0 <= t < job["duration_seconds"]:
        raise SystemExit(f"--at {a.at} is outside the video (0..{_fmt_clock(job['duration_seconds'])})")
    engine, _ = _ocr_engine()
    img = _grab_frame(job["video"], t)
    boxes = sorted(_ocr_boxes(engine, img), key=lambda b: (b["y"] // 20, b["x"]))
    band = job.get("sub_band")
    out_dir = _screen_dir(a.project)
    out_dir.mkdir(parents=True, exist_ok=True)
    ann = img.copy()
    for i, b in enumerate(boxes, 1):
        b["n"] = i
        b["in_sub_band"] = bool(band and band["y"] <= b["y"] + b["h"] / 2 <= band["y"] + band["h"])
        cv2.rectangle(ann, (b["x"], b["y"]), (b["x"] + b["w"], b["y"] + b["h"]), (0, 0, 255), 2)
        cv2.putText(ann, str(i), (b["x"], max(b["y"] - 6, 18)), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 0, 0), 5)
        cv2.putText(ann, str(i), (b["x"], max(b["y"] - 6, 18)), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 255, 255), 2)
    key = _tkey(t)
    cv2.imwrite(str(out_dir / f"{key}.png"), img)
    cv2.imwrite(str(out_dir / f"{key}_boxes.jpg"), ann)
    _write_json(out_dir / f"{key}.json", {"t": t, "boxes": boxes})
    print(f"SCREEN @ {_fmt_clock(t)} ({t:.2f}s): {len(boxes)} text boxes")
    for b in boxes:
        tag = "  [subtitle band]" if b["in_sub_band"] else ""
        print(f"  {b['n']:>2}  x={b['x']} y={b['y']} w={b['w']} h={b['h']}  {b['text']}{tag}")
    print(f"Annotated: {_rel(out_dir / f'{key}_boxes.jpg')}")
    print(f"Next: python scripts/vietsub.py overlay --project {a.project} --at {a.at} "
          f"--item \"1=<tiếng Việt>\" [--item \"2+3=...\"]")


def _visible_range(engine, video: str, t: float, rect: tuple[int, int, int, int], ref_text: str,
                   dur: float, size: tuple[int, int], fps: float = 4.0, limit: float = 600.0) -> tuple[float, float]:
    """How long the text inside `rect` stays on screen around time t (pixel match, OCR as tie-breaker)."""
    import cv2
    import numpy as np
    ref = cv2.cvtColor(_grab_frame(video, t)[rect[1]:rect[1] + rect[3], rect[0]:rect[0] + rect[2]],
                       cv2.COLOR_BGR2GRAY).astype(np.int16)

    def present(img) -> bool:
        g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).astype(np.int16)
        if float(np.mean(np.abs(g - ref))) < 10:
            return True
        return _similar(" ".join(b["text"] for b in _ocr_boxes(engine, img)), ref_text) >= 0.6

    def scan(frames) -> float | None:
        last, misses = None, 0
        for ft, img in frames:
            if present(img):
                last, misses = ft, 0
            else:
                misses += 1
                if misses >= 2:
                    return last
        return last if misses else None  # None = still visible at window edge

    window = 30.0
    end, cur = t, t
    while cur < min(dur, t + limit):
        hit = scan(_ffmpeg_frames(video, cur, window, fps, rect, size))
        if hit is not None:
            end = hit
            break
        cur += window
        end = min(cur, dur)
    start, cur = t, t
    while cur > max(0.0, t - limit):
        s = max(0.0, cur - window)
        frames = list(_ffmpeg_frames(video, s, cur - s, fps, rect, size))
        hit = scan(reversed(frames))
        if hit is not None:
            start = hit
            break
        cur = s
        start = s
    return round(max(start - 0.5 / fps, 0.0), 2), round(min(end + 1.0 / fps, dur), 2)


def _fill_color(img, x: int, y: int, w: int, h: int) -> tuple[int, int, int]:
    """Median BGR of a thin ring around the box (the background the text sits on)."""
    import numpy as np
    H, W = img.shape[:2]
    pad = max(3, h // 6)
    x0, y0, x1, y1 = max(x - pad, 0), max(y - pad, 0), min(x + w + pad, W), min(y + h + pad, H)
    region = img[y0:y1, x0:x1].reshape(-1, 3)
    inner = np.zeros((y1 - y0, x1 - x0), bool)
    inner[max(y - y0, 0):y + h - y0, max(x - x0, 0):x + w - x0] = True
    ring = region[~inner.reshape(-1)]
    px = ring if len(ring) else region
    return tuple(int(v) for v in np.median(px, axis=0))


def cmd_overlay(a: argparse.Namespace) -> None:
    """Add / list / remove Vietnamese boxes that cover on-screen Chinese text."""
    import cv2
    job = _job(a.project)
    overlays = _load_overlays(a.project)
    if a.remove is not None:
        before = len(overlays)
        overlays = [o for o in overlays if o["id"] != a.remove]
        if len(overlays) == before:
            raise SystemExit(f"No overlay with id {a.remove}")
        _write_json(_overlays_path(a.project), overlays)
        print(f"OK removed overlay {a.remove}")
    if a.list or a.remove is not None:
        for o in overlays:
            print(f"  #{o['id']}  {_fmt_clock(o['start'])}-{_fmt_clock(o['end'])}  "
                  f"x={o['x']} y={o['y']} w={o['w']} h={o['h']}  {o['zh']} -> {o['vi']}")
        print(f"{len(overlays)} overlay(s)")
        return
    if not a.at or not a.item:
        raise SystemExit("Need --at and at least one --item N=text (run screen --at first).")

    t = _parse_time(a.at)
    shot = _screen_dir(a.project) / f"{_tkey(t)}.json"
    if not shot.exists():
        raise SystemExit(f"Run first: python scripts/vietsub.py screen --project {a.project} --at {a.at}")
    boxes = {b["n"]: b for b in _read_json(shot)["boxes"]}
    info = _ffprobe_video(Path(job["video"]))
    size = (int(info["width"]), int(info["height"]))
    img = cv2.imread(str(shot.with_suffix(".png")))
    engine = None
    for item in a.item:
        if "=" not in item:
            raise SystemExit(f"--item {item!r}: expected N=text or N+M=text")
        nums, vi = item.split("=", 1)
        try:
            picked = [boxes[int(n)] for n in nums.split("+")]
        except (KeyError, ValueError):
            raise SystemExit(f"--item {item!r}: box numbers must be from {sorted(boxes)}")
        vi = vi.strip()
        if re.search(r"[一-鿿]", vi):
            raise SystemExit(f"--item {item!r}: Vietnamese text still contains Chinese characters")
        x0 = min(b["x"] for b in picked)
        y0 = min(b["y"] for b in picked)
        x1 = max(b["x"] + b["w"] for b in picked)
        y1 = max(b["y"] + b["h"] for b in picked)
        zh = "".join(b["text"] for b in sorted(picked, key=lambda b: (b["y"] // 20, b["x"])))
        if a.start is not None and a.end is not None:
            start, end = _parse_time(a.start), _parse_time(a.end)
        else:
            if engine is None:
                engine, _ = _ocr_engine()
            start, end = _visible_range(engine, job["video"], t, (x0, y0, x1 - x0, y1 - y0), zh,
                                        job["duration_seconds"], size)
            if a.start is not None:
                start = _parse_time(a.start)
            if a.end is not None:
                end = _parse_time(a.end)
        line_h = sorted(b["h"] for b in picked)[0]
        o = {"id": max((x["id"] for x in overlays), default=0) + 1, "start": start, "end": end,
             "x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0, "line_h": line_h, "lines_zh": len(picked),
             "fill_bgr": list(_fill_color(img, x0, y0, x1 - x0, y1 - y0)), "zh": zh, "vi": vi}
        overlays.append(o)
        print(f"OK overlay #{o['id']} {_fmt_clock(start)}-{_fmt_clock(end)} ({end - start:.1f}s)  {zh} -> {vi}")
    _write_json(_overlays_path(a.project), overlays)
    print(f"Next: render (overlays are burned in hard mode; the time range can be fixed with "
          f"overlay --remove ID then --start/--end)")


def _ass_escape(text: str) -> str:
    return text.replace("\\", "＼").replace("{", "(").replace("}", ")").replace("\n", " ")


def _ass_time(sec: float) -> str:
    cs = int(round(max(sec, 0) * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _write_overlays_ass(path: Path, overlays: list[dict], size: tuple[int, int], font: str) -> None:
    """Opaque box in the background colour over the Chinese text + fitted Vietnamese text on top."""
    W, H = size
    char_w = 0.56  # average Arial-bold glyph width / font size, Vietnamese text
    min_scale = 0.75  # horizontal squeeze (\fscx) allowed before wrapping to 2 lines

    def lane(o: dict) -> tuple[float, float]:
        """Horizontal room for o: up to halfway to the nearest box on the same row shown at the same time."""
        cx = o["x"] + o["w"] / 2
        left, right = 8.0, W - 8.0
        for p in overlays:
            if p is o:
                continue
            both = min(p["end"], o["end"]) - max(p["start"], o["start"])
            if both < 0.5 * min(p["end"] - p["start"], o["end"] - o["start"]):
                continue  # not really on screen together (one replaces the other)
            if p["y"] >= o["y"] + o["h"] or o["y"] >= p["y"] + p["h"]:
                continue  # different row
            if p["x"] + p["w"] <= o["x"]:
                left = max(left, (p["x"] + p["w"] + o["x"]) / 2 + 3)
            elif o["x"] + o["w"] <= p["x"]:
                right = min(right, (o["x"] + o["w"] + p["x"]) / 2 - 3)
        return left, right

    events = []
    for o in overlays:
        vi = _ass_escape(o["vi"])
        pad = max(4, o["line_h"] // 6)
        cx, cy = o["x"] + o["w"] / 2, o["y"] + o["h"] / 2
        left, right = lane(o)
        max_w = max(min(right - left, max(o["w"] * 1.8, o["w"] + 240)), o["w"] + 2 * pad)
        fs_cap = o["line_h"] * 0.95

        def fit(lines: list[str]) -> tuple[float, float]:
            longest = max(len(x) for x in lines) or 1
            avail = max_w - 2 * pad
            fs = min(fs_cap, avail / (char_w * min_scale * longest))
            scale = min(1.0, avail / (char_w * fs * longest))
            return fs, scale

        lines = [vi]
        fs, scale = fit(lines)
        if fs < o["line_h"] * 0.55 and len(vi.split()) > 1:
            two = _balance_two(_wrap(vi, max(len(vi) // 2 + 1, 1)))
            if len(two) == 2:
                fs2, scale2 = fit(two)
                if fs2 > fs:
                    lines, fs, scale = two, fs2, scale2
        fs = max(fs, 14)
        text_w = char_w * fs * scale * max(len(x) for x in lines)
        bw = min(max(o["w"] + 2 * pad, text_w + 2 * pad), max(right - left, o["w"] + 2 * pad))
        bh = max(o["h"] + 2 * pad, fs * 1.15 * len(lines) + 2 * pad)
        bx = min(max(cx - bw / 2, left), right - bw)
        bx = min(max(bx, 0), W - bw)
        by = min(max(cy - bh / 2, 0), H - bh)
        b, g, r = o["fill_bgr"]
        fill = f"&H{b:02X}{g:02X}{r:02X}&"
        light = (0.299 * r + 0.587 * g + 0.114 * b) > 140
        txt, outline = ("&H000000&", "&HFFFFFF&") if light else ("&HFFFFFF&", "&H000000&")
        st, en = _ass_time(o["start"]), _ass_time(o["end"])
        rect = f"m 0 0 l {bw:.0f} 0 {bw:.0f} {bh:.0f} 0 {bh:.0f}"
        events.append(f"Dialogue: 0,{st},{en},Box,,0,0,0,,{{\\an7\\pos({bx:.0f},{by:.0f})\\p1\\bord0\\shad0"
                      f"\\1c{fill}\\1a&H00&}}{rect}{{\\p0}}")
        events.append(f"Dialogue: 1,{st},{en},Text,,0,0,0,,{{\\an5\\pos({bx + bw / 2:.0f},{by + bh / 2:.0f})"
                      f"\\q2\\fs{fs:.0f}\\fscx{scale * 100:.0f}\\1c{txt}\\3c{outline}\\bord{max(1.0, fs / 18):.1f}}}" + "\\N".join(lines))
    header = [
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {W}", f"PlayResY: {H}",
        "ScaledBorderAndShadow: yes", "WrapStyle: 2", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Box,{font},20,&H00000000,&H00000000,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1",
        f"Style: Text,{font},40,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,2,0,5,0,0,0,1",
        "", "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(header + events) + "\n", encoding="utf-8-sig")


# --------------------------------------------------------------------------- status

def _chunk_state(project: str) -> list[dict]:
    states = []
    for zh_path in sorted(_chunks(project).glob("zh_*.jsonl")):
        idx = zh_path.stem.split("_")[1]
        vi_path = zh_path.with_name(f"vi_{idx}.jsonl")
        zh_ids = [r["id"] for r in _read_jsonl(zh_path)]
        st = {"chunk": idx, "zh": zh_path, "vi": vi_path, "n": len(zh_ids), "problems": []}
        if not vi_path.exists():
            st["state"] = "todo"
        else:
            try:
                rows = _read_jsonl(vi_path)
            except SystemExit as exc:
                st["state"] = "invalid"
                st["problems"].append(str(exc))
                states.append(st)
                continue
            vi_ids = [r.get("id") for r in rows]
            missing = sorted(set(zh_ids) - set(vi_ids))
            extra = sorted(set(vi_ids) - set(zh_ids))
            dupes = sorted({i for i in vi_ids if vi_ids.count(i) > 1})
            no_vi = [r.get("id") for r in rows if "vi" not in r or not isinstance(r["vi"], str)]
            leftover_zh = [r["id"] for r in rows
                           if isinstance(r.get("vi"), str) and re.search(r"[一-鿿]", r["vi"])]
            if missing:
                st["problems"].append(f"missing ids {missing[:10]}")
            if extra:
                st["problems"].append(f"unknown ids {extra[:10]}")
            if dupes:
                st["problems"].append(f"duplicate ids {dupes[:10]}")
            if no_vi:
                st["problems"].append(f"rows without a 'vi' string {no_vi[:10]}")
            if leftover_zh:
                st["problems"].append(f"Chinese characters left in vi for ids {leftover_zh[:10]}")
            st["state"] = "invalid" if st["problems"] else "done"
        states.append(st)
    return states


def cmd_status(a: argparse.Namespace) -> None:
    job = _job(a.project)
    print(f"STAGE {job.get('stage', '?')} approved={job.get('approved', False)}")
    states = _chunk_state(a.project)
    if not states:
        raise SystemExit("No chunks yet. Run transcribe (audio) or ocr (burned-in subtitles) first.")
    done = [s for s in states if s["state"] == "done"]
    for s in states:
        if s["state"] != "done":
            print(f"chunk {s['chunk']}: {s['state'].upper()} ({s['n']} lines)"
                  + (f" -> {'; '.join(s['problems'])}" if s["problems"] else ""))
    print(f"SUMMARY done={len(done)}/{len(states)}")
    pending = [s for s in states if s["state"] != "done"]
    if pending:
        nxt = pending[0]
        print(f"NEXT read {_rel(nxt['zh'])} -> write {_rel(nxt['vi'])}")
    elif job.get("stage") in ("transcribed", "translating"):
        print(f"All chunks translated. Next: python scripts/vietsub.py build-script --project {a.project}")
    if pending and job.get("stage") == "transcribed":
        _set_job(a.project, stage="translating")


# --------------------------------------------------------------------------- build-script

def _merged_segments(project: str) -> list[dict]:
    segs = _read_json(_work(project) / "zh_segments.json")["segments"]
    vi: dict[int, str] = {}
    for f in sorted(_chunks(project).glob("vi_*.jsonl")):
        for r in _read_jsonl(f):
            vi[int(r["id"])] = r["vi"].strip()
    for s in segs:
        s["vi"] = vi.get(s["id"], "")
    return segs


def cmd_build_script(a: argparse.Namespace) -> None:
    _job(a.project)
    states = _chunk_state(a.project)
    bad = [s for s in states if s["state"] != "done"]
    if bad:
        raise SystemExit(f"{len(bad)} chunk(s) not done/valid yet. Run status.")
    segs = _merged_segments(a.project)

    blank = sum(1 for x in segs if not x["vi"])

    # Bilingual review file the user can open in any player / Subtitle Edit.
    review = _work(a.project) / "review_zh_vi.srt"
    lines = []
    for n, s in enumerate((x for x in segs if x["vi"]), 1):
        lines += [str(n), f"{_srt_ts(s['start'])} --> {_srt_ts(s['end'])}", s["vi"], s["zh"], ""]
    review.write_text("\n".join(lines), encoding="utf-8")

    _set_job(a.project, stage="awaiting_review", approved=False)
    print(f"OK lines={len(segs) - blank} blank={blank}")
    print(f"Review file: {_rel(review)}")
    print("Awaiting review. Present a sample to the user and STOP until they approve.")


def cmd_approve(a: argparse.Namespace) -> None:
    job = _job(a.project)
    if job.get("stage") != "awaiting_review":
        raise SystemExit(f"Stage is {job.get('stage')!r}, not awaiting_review. Run build-script first.")
    _set_job(a.project, stage="approved", approved=True)
    print("OK translation approved")


# --------------------------------------------------------------------------- subs (assets)

def _wrap(text: str, width: int) -> list[str]:
    words, lines, cur = text.split(), [], ""
    for w in words:
        cand = f"{cur} {w}".strip()
        if cur and len(cand) > width:
            lines.append(cur)
            cur = w
        else:
            cur = cand
    if cur:
        lines.append(cur)
    return lines


def _balance_two(lines: list[str]) -> list[str]:
    """Make a 2-line cue look balanced instead of long+short."""
    if len(lines) != 2:
        return lines
    words = " ".join(lines).split()
    best, best_diff = lines, abs(len(lines[0]) - len(lines[1]))
    for i in range(1, len(words)):
        l1, l2 = " ".join(words[:i]), " ".join(words[i:])
        if len(l1) <= MAX_CHARS_PER_LINE and len(l2) <= MAX_CHARS_PER_LINE:
            d = abs(len(l1) - len(l2))
            if d < best_diff:
                best, best_diff = [l1, l2], d
    return best


def _split_balanced(text: str) -> list[list[str]]:
    """Split text into the fewest cues of <= MAX_LINES lines, with even cue lengths.

    Prefers breaking after punctuation so a cue does not end on a dangling word.
    """
    if len(_wrap(text, MAX_CHARS_PER_LINE)) <= MAX_LINES:
        return [_wrap(text, MAX_CHARS_PER_LINE)]
    words = text.split()
    n = 2
    while True:
        target = len(text) / n
        parts, cur = [], []
        for i, w in enumerate(words):
            cur.append(w)
            cur_len = len(" ".join(cur))
            remaining_parts = n - len(parts) - 1
            if remaining_parts and cur_len >= target * 0.8:
                punct = w[-1] in ",.!?;:…"
                nxt_len = cur_len + 1 + len(words[i + 1]) if i + 1 < len(words) else cur_len
                if punct or cur_len >= target or nxt_len > target * 1.25:
                    parts.append(cur)
                    cur = []
        if cur:
            parts.append(cur)
        groups = [_wrap(" ".join(p), MAX_CHARS_PER_LINE) for p in parts]
        if all(len(g) <= MAX_LINES for g in groups) or n > 12:
            return [g[:MAX_LINES] if len(g) <= MAX_LINES else _wrap(" ".join(g), 10**6) for g in groups]
        n += 1


def _build_cues(segs: list[dict]) -> list[dict]:
    cues = []
    for s in segs:
        if not s["vi"]:
            continue
        groups = _split_balanced(s["vi"])
        total = sum(len(" ".join(g)) for g in groups) or 1
        t = s["start"]
        span = max(s["end"] - s["start"], 0.3)
        for g in groups:
            share = span * len(" ".join(g)) / total
            cues.append({"start": t, "end": t + share, "lines": _balance_two(g)})
            t += share

    # timing cleanup: reading speed, min duration, no overlaps
    for i, c in enumerate(cues):
        nxt = cues[i + 1]["start"] if i + 1 < len(cues) else c["end"] + MAX_CUE_SECONDS
        chars = len(" ".join(c["lines"]))
        want = max(MIN_CUE_SECONDS, chars / TARGET_CPS)
        if c["end"] - c["start"] < want:
            c["end"] = min(c["start"] + want, nxt - GAP, c["start"] + MAX_CUE_SECONDS)
        c["end"] = min(c["end"], nxt - GAP)
        if c["end"] <= c["start"]:
            c["end"] = c["start"] + 0.3
    return cues


def _write_srt(path: Path, cues: list[dict]) -> None:
    out = []
    for n, c in enumerate(cues, 1):
        out += [str(n), f"{_srt_ts(c['start'])} --> {_srt_ts(c['end'])}", *c["lines"], ""]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(out), encoding="utf-8")


def cmd_subs(a: argparse.Namespace) -> None:
    job = _job(a.project)
    if not job.get("approved"):
        print("WARNING translation not approved yet (run build-script, review, approve)")
    segs = _merged_segments(a.project)
    dur = job["duration_seconds"]
    cues = [c for c in _build_cues(segs) if c["start"] < dur - 0.1]
    for c in cues:
        c["end"] = min(c["end"], dur)
    sub_dir = _proj(a.project) / "assets" / "subtitles"
    vi_srt = sub_dir / "vi.srt"
    zh_srt = sub_dir / "zh.srt"
    _write_srt(vi_srt, cues)
    _write_srt(zh_srt, [{"start": s["start"], "end": s["end"], "lines": [s["zh"]]} for s in segs])
    if job["source_language"] != "zh":
        # readable subtitle track in the source language, for --dual burn-in or upload
        _write_srt(sub_dir / f"{job['source_language']}.srt", _build_cues([{**s, "vi": s["zh"]} for s in segs]))

    fast = sum(1 for c in cues if len(" ".join(c["lines"])) / max(c["end"] - c["start"], 0.01) > 22)
    if job.get("approved"):
        _set_job(a.project, stage="subs")
    print(f"OK cues={len(cues)} too_fast={fast}")
    print(f"vi.srt: {_rel(vi_srt)}")
    print(f"Next: python scripts/vietsub.py render --project {a.project}")


# --------------------------------------------------------------------------- dub (Vietnamese AI voice)

DUB_RATE = 48000          # VieNeu-TTS output rate
DUB_GAP = 0.08            # silence kept between two dubbed lines (s)
DUB_VOICE = "Trúc Ly"     # default VieNeu preset: female, northern accent, natural style


def _dub_dir(project: str) -> Path:
    return _work(project) / "dub"


def _ensure_stems(project: str, job: dict) -> tuple[Path, Path, dict | None]:
    """Accompaniment (voice removed) + 44.1 kHz vocals; reuses the ones `transcribe` saved."""
    asr = _work(project) / "asr"
    acc, vhq, lv = asr / "accomp.flac", asr / "vocals_44k.flac", asr / "levels.json"
    # an interrupted separation leaves empty/truncated files behind -> treat them as missing
    if not all(p.exists() and p.stat().st_size > 1024 for p in (acc, vhq)):
        print("Separating the Chinese voice from music/game sound (Demucs)...", flush=True)
        levels = _separate_vocals(job["video"], None, acc, vhq)
        if levels is None:
            raise SystemExit("Dubbing needs torch + demucs: pip install -r requirements.txt")
        if not lv.exists():
            _write_json(lv, levels)
    return acc, vhq, (_read_json(lv) if lv.exists() else None)


def _pick_reference(segs: list[dict], levels: dict | None) -> tuple[float, float] | None:
    """Cleanest 3-8 s stretch of the speaker: consecutive lines (gaps <= 1 s), loud voice stem,
    quiet music stem."""
    best = None
    for i, s in enumerate(segs):
        if s.get("flag"):
            continue
        st, en = s["start"], s["end"]
        for nxt in segs[i + 1:]:
            if en - st >= 6.0 or nxt.get("flag") or nxt["start"] - en > 1.0:
                break
            en = nxt["end"]
        en = min(en, st + 8.0)
        d = en - st
        if d < 3.0:
            continue
        score = d
        if levels:
            a, b = int(st), max(int(st) + 1, int(en))
            voc, mus = levels["vocals_rms"][a:b], levels["music_rms"][a:b]
            if not voc or not mus:
                continue
            score *= (sum(voc) / len(voc)) / (sum(mus) / len(mus) + 1e-3)
        if best is None or score > best[0]:
            best = (score, st, en)
    return (best[1], best[2]) if best else None


def _trim_silence(x, sr: int, thr_db: float = -40.0):
    import numpy as np
    if not len(x):
        return x
    env = np.abs(x)
    idx = np.where(env > max(float(env.max()), 1e-6) * 10 ** (thr_db / 20))[0]
    if not len(idx):
        return x[:0]
    pad = int(0.03 * sr)
    return x[max(idx[0] - pad, 0):idx[-1] + pad]


def _atempo(x, sr: int, speed: float):
    """Speed up speech without changing pitch (ffmpeg atempo, WSOLA)."""
    import numpy as np
    out = subprocess.run(["ffmpeg", "-v", "error", "-f", "f32le", "-ar", str(sr), "-ac", "1", "-i", "-",
                          "-af", f"atempo={speed:.4f}", "-f", "f32le", "-"],
                         input=x.astype(np.float32).tobytes(), capture_output=True, check=True).stdout
    return np.frombuffer(out, np.float32)


def cmd_dub(a: argparse.Namespace) -> None:
    import hashlib
    import numpy as np
    import soundfile as sf
    job = _job(a.project)
    if not job.get("approved"):
        print("WARNING translation not approved yet (the dub reads the current vi chunks)")
    segs = [s for s in _merged_segments(a.project) if s["vi"]]
    if not segs:
        raise SystemExit("No translated lines. Translate and run build-script first.")
    dur = job["duration_seconds"]
    ddir = _dub_dir(a.project)
    clips = ddir / "tts"
    clips.mkdir(parents=True, exist_ok=True)
    acc, vhq, levels = _ensure_stems(a.project, job)

    # --- voice: preset (default), or clone the original speaker from a clean stretch of the vocal stem
    if not (a.clone or a.ref_at):
        voice = a.voice or DUB_VOICE
        voice_kw, voice_key = {"voice": voice}, f"preset:{voice}"
        print(f"Voice: preset {voice!r}")
    else:
        if a.ref_at:
            st = _parse_time(a.ref_at)
            span = (st, min(st + a.ref_dur, dur))
        else:
            span = _pick_reference(segs, levels)
            if not span:
                raise SystemExit("No clean 3 s+ line to clone the voice from. Pass --ref-at MM:SS "
                                 "(a moment where only the speaker talks) or --voice <preset>.")
        info = sf.info(str(vhq))
        data, sr = sf.read(str(vhq), start=int(span[0] * info.samplerate),
                           stop=int(span[1] * info.samplerate), dtype="float32")
        ref = ddir / "ref.wav"
        sf.write(str(ref), data, sr)
        voice_kw = {"ref_audio": str(ref)}
        voice_key = "ref:" + hashlib.sha1(data.tobytes()).hexdigest()[:12]
        print(f"Voice: clone from {_fmt_clock(span[0])}-{_fmt_clock(span[1])} of the vocal stem -> {_rel(ref)}")

    # --- TTS (cached per line: only new/changed lines or a new voice are regenerated)
    manifest_path = ddir / "manifest.json"
    manifest = _read_json(manifest_path) if manifest_path.exists() and not a.redo else {}
    todo = [s for s in segs
            if manifest.get(str(s["id"]), {}).get("key") != f"{voice_key}|{s['vi']}"
            or not (clips / f"{s['id']:05d}.wav").exists()]
    if todo:
        try:
            from vieneu import Vieneu
        except ImportError:
            raise SystemExit('VieNeu-TTS missing: pip install vieneu "transformers==4.57.6"')
        print(f"Generating {len(todo)} line(s) with VieNeu-TTS...", flush=True)
        tts = Vieneu()
        print(f"  backend={getattr(tts, 'backend', '?')}", flush=True)
        for i in range(0, len(todo), a.batch):
            part = todo[i:i + a.batch]
            audios = tts.infer_batch([s["vi"] for s in part], **voice_kw)
            for s, wav in zip(part, audios):
                sf.write(str(clips / f"{s['id']:05d}.wav"), np.asarray(wav, np.float32), DUB_RATE)
                manifest[str(s["id"])] = {"key": f"{voice_key}|{s['vi']}"}
            _write_json(manifest_path, manifest)
            print(f"\r  {min(i + a.batch, len(todo))}/{len(todo)}", end="", flush=True)
        print(flush=True)
        if hasattr(tts, "close"):
            tts.close()

    # --- place lines on the timeline: start with the original line, speed up to fit the gap
    total = int(dur * DUB_RATE) + 1
    voice_path = ddir / "voice_vi.f32"
    track = np.memmap(voice_path, dtype=np.float32, mode="w+", shape=(total,))
    target_rms = 10 ** (-20 / 20)
    cursor, sped, delayed, max_speed_used, max_delay = 0.0, 0, 0, 1.0, 0.0
    for i, s in enumerate(segs):
        x, _ = sf.read(str(clips / f"{s['id']:05d}.wav"), dtype="float32")
        x = _trim_silence(np.asarray(x, np.float32).reshape(-1), DUB_RATE)
        if not len(x):
            continue
        rms = float(np.sqrt(np.mean(x ** 2))) or 1e-6
        x = x * min(target_rms / rms, 0.95 / max(float(np.abs(x).max()), 1e-6))
        nxt = segs[i + 1]["start"] if i + 1 < len(segs) else dur
        place = max(s["start"], cursor)
        avail = max(nxt - place - DUB_GAP, s["end"] - s["start"], 0.3)
        need = len(x) / DUB_RATE
        if need > avail:
            speed = min(need / avail, a.max_speed)
            x = _atempo(x, DUB_RATE, speed)
            sped += speed > 1.15
            max_speed_used = max(max_speed_used, speed)
        delay = place - s["start"]
        if delay > 1.0:
            delayed += 1
        max_delay = max(max_delay, delay)
        a0 = int(place * DUB_RATE)
        a1 = min(a0 + len(x), total)
        if a0 < total:
            track[a0:a1] += x[:a1 - a0]
        cursor = place + len(x) / DUB_RATE + DUB_GAP
    voice_wav = ddir / "voice_vi.wav"
    with sf.SoundFile(str(voice_wav), "w", samplerate=DUB_RATE, channels=1, subtype="PCM_16") as f:
        for b in range(0, total, DUB_RATE * 600):
            f.write(np.clip(track[b:b + DUB_RATE * 600], -1, 1))
    del track
    voice_path.unlink(missing_ok=True)

    # --- mix with the background (ducked under the voice unless --no-duck)
    out = _proj(a.project) / "assets" / "audio" / "dub_vi.m4a"
    out.parent.mkdir(parents=True, exist_ok=True)
    if a.no_duck:
        graph = (f"[0:a]aresample={DUB_RATE},volume={a.bg_volume}[bg];[1:a]volume={a.voice_volume}[v];"
                 "[bg][v]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[out]")
    else:
        graph = (f"[0:a]aresample={DUB_RATE},volume={a.bg_volume}[bg];[1:a]volume={a.voice_volume},asplit[v][sc];"
                 "[bg][sc]sidechaincompress=threshold=0.02:ratio=4:attack=15:release=350[bgd];"
                 "[bgd][v]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[out]")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(acc), "-i", str(voice_wav),
                    "-filter_complex", graph, "-map", "[out]", "-c:a", "aac", "-b:a", "192k", str(out)],
                   check=True)
    _set_job(a.project, dub={"audio": str(out), "voice": voice_key, "lines": len(segs)})
    print(f"OK lines={len(segs)} sped_up={sped} max_speed={max_speed_used:.2f} "
          f"delayed>1s={delayed} max_delay={max_delay:.1f}s")
    print(f"Dub audio: {_rel(out)}  (voice only: {_rel(voice_wav)})")
    print(f"Next: python scripts/vietsub.py render --project {a.project}   (uses the dub automatically)")


# --------------------------------------------------------------------------- render (compose)

def cmd_render(a: argparse.Namespace) -> None:
    job = _job(a.project)
    a.mode = a.mode or job.get("mode", "hard")
    a.position = a.position or job.get("position", "bottom")
    video = Path(job["video"])
    vi_srt =_proj(a.project) / "assets" / "subtitles" / "vi.srt"
    if not vi_srt.exists():
        raise SystemExit("vi.srt missing. Run subs first.")
    renders = _proj(a.project) / "renders"
    renders.mkdir(parents=True, exist_ok=True)
    outputs: list[Path] = []

    # audio: original Chinese, Vietnamese dub, or both tracks (dub first = default)
    dub = (job.get("dub") or {}).get("audio")
    dub_ok = bool(dub) and Path(dub).exists()
    audio = a.audio
    if audio == "auto":
        audio = "dub" if dub_ok else "orig"
    if audio in ("dub", "both") and not dub_ok:
        raise SystemExit("No dubbed audio yet. Run: python scripts/vietsub.py dub --project " + a.project)
    audio_in = ["-i", str(dub)] if audio in ("dub", "both") else []
    audio_map = {"orig": ["-map", "0:a?"],
                 "dub": ["-map", "1:a"],
                 "both": ["-map", "1:a", "-map", "0:a?",
                          "-metadata:s:a:0", "language=vie", "-metadata:s:a:0", "title=Lồng tiếng Việt (AI)",
                          "-metadata:s:a:1", "language=chi", "-metadata:s:a:1", "title=Gốc",
                          "-disposition:a:0", "default", "-disposition:a:1", "0"]}[audio]
    if audio == "dub":
        audio_map += ["-metadata:s:a:0", "language=vie", "-metadata:s:a:0", "title=Lồng tiếng Việt (AI)"]
    print(f"Audio: {audio}", flush=True)

    overlays = _load_overlays(a.project)
    vinfo = _ffprobe_video(video)
    vsize = (int(vinfo["width"]), int(vinfo["height"]))
    band = job.get("sub_band")
    cover_y, cover_h = a.cover_y, a.cover_h
    if cover_h <= 0 and band and not a.no_cover:
        # OCR project: hide the burned-in Chinese subtitles we just translated
        cover_y, cover_h = band["y"], band["h"]
    margin_v = a.margin_v
    if margin_v is None:
        margin_v = 20
        if cover_h > 0 and a.position == "bottom":
            # sit the Vietnamese line on the cover band (SRT styles use a 288-px-high script space)
            gap = vsize[1] - (cover_y + cover_h)
            margin_v = max(4, round((gap + cover_h * 0.15) * 288 / vsize[1]))

    if a.mode in ("hard", "both"):
        out = renders / f"{video.stem}.vietsub.mp4"
        style = {
            "font": a.font, "font_size": a.font_size, "bold": True,
            "outline_width": a.outline, "shadow": 0, "margin_v": margin_v,
            "alignment": 8 if a.position == "top" else 2,
        }
        src_srt = vi_srt.with_name(f"{job['source_language']}.srt")
        if a.dual and not src_srt.exists():
            raise SystemExit(f"{src_srt.name} missing. Run subs first.")
        filters = []
        if cover_h > 0:
            print(f"Covering source subtitles (y={cover_y}, h={cover_h})", flush=True)
            filters.append(f"drawbox=x=0:y={cover_y}:w=iw:h={cover_h}:color=black:t=fill")
        if overlays:
            ov_ass = _proj(a.project) / "assets" / "subtitles" / "overlays.ass"
            _write_overlays_ass(ov_ass, overlays, vsize, a.font)
            escaped = str(ov_ass.resolve()).replace("\\", "/").replace(":", "\\:")
            filters.append(f"subtitles='{escaped}'")
            print(f"On-screen text overlays: {len(overlays)}", flush=True)
        if a.dual:
            # source language above, Vietnamese below (fixed slots, room for 2-line Vietnamese cues)
            filters.append(_sub_filter(src_srt, {**style, "margin_v": a.dual_margin_v}))
        if not a.no_subs:
            filters.append(_sub_filter(vi_srt, style))
        if filters:
            print(f"Burning with FFmpeg (libx264 crf {a.crf}). This re-encodes the whole video...", flush=True)
            vcodec = ["-vf", ",".join(filters), "-c:v", "libx264", "-crf", str(a.crf)]
        else:
            vcodec = ["-c:v", "copy"]  # nothing to burn (--no-subs): only swap the audio
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-stats", "-i", str(video), *audio_in,
                        "-map", "0:v:0", *audio_map, *vcodec, "-c:a", "copy", "-shortest", str(out)],
                       check=True)
        outputs.append(out)
    elif overlays:
        print(f"WARNING {len(overlays)} on-screen text overlay(s) are only burned in hard mode")

    if a.mode in ("soft", "both"):
        out = renders / f"{video.stem}.vietsub-soft.mkv"
        sub_idx = 2 if audio_in else 1
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(video), *audio_in, "-i", str(vi_srt),
                        "-map", "0:v:0", *audio_map, "-map", str(sub_idx), "-c", "copy", "-c:s", "srt",
                        "-metadata:s:s:0", "language=vie", "-metadata:s:s:0", "title=Tiếng Việt",
                        "-disposition:s:0", "default", str(out)], check=True)
        outputs.append(out)

    src_dur = job["duration_seconds"]
    for out in outputs:
        v = _ffprobe_video(out)
        dur = _ffprobe_duration(out)
        print(f"OUTPUT {_rel(out)} {v.get('width')}x{v.get('height')} {dur:.1f}s")
        if abs(dur - src_dur) > 1.0:
            print(f"WARNING {out.name}: duration {dur:.1f}s differs from source {src_dur:.1f}s")

    # sample frames for a visual check of diacritics / placement
    if any(o.suffix == ".mp4" for o in outputs):
        hard = next(o for o in outputs if o.suffix == ".mp4")
        segs = _merged_segments(a.project)
        picks = [s for s in segs if s["vi"] and s["start"] < src_dur]
        picks = [picks[int(len(picks) * f)] for f in (0.1, 0.5, 0.9)] if len(picks) >= 3 else picks
        for i, s in enumerate(picks):
            t = min((s["start"] + s["end"]) / 2, src_dur - 0.2)
            frame = renders / f"check_{i}.jpg"
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{t:.2f}", "-i", str(hard),
                            "-frames:v", "1", "-q:v", "3", str(frame)], check=False)
            if frame.exists():
                print(f"FRAME {_rel(frame)} @ {_fmt_clock(t)}: {s['vi'][:60]}")
        for o in overlays[:6]:
            t = min((o["start"] + o["end"]) / 2, src_dur - 0.2)
            frame = renders / f"check_overlay_{o['id']}.jpg"
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{t:.2f}", "-i", str(hard),
                            "-frames:v", "1", "-q:v", "3", str(frame)], check=False)
            if frame.exists():
                print(f"FRAME {_rel(frame)} @ {_fmt_clock(t)}: overlay #{o['id']} {o['vi'][:50]}")

    _set_job(a.project, stage="rendered", outputs=[str(o) for o in outputs])


# --------------------------------------------------------------------------- cli

# --------------------------------------------------------------------------- serve (watch on bilibili.com)

USERSCRIPT = REPO_ROOT / "web" / "vietsub.user.js"


def _web_payload(project: str) -> dict:
    """Subtitles of the chunks translated so far (no approval needed: personal viewing)."""
    job = _job(project)
    states = _chunk_state(project)
    vi: dict[int, str] = {}
    for st in states:
        if st["state"] == "done":
            for r in _read_jsonl(st["vi"]):
                vi[int(r["id"])] = r["vi"].strip()
    segs = _read_json(_work(project) / "zh_segments.json")["segments"]
    for s in segs:
        s["vi"] = vi.get(s["id"], "")
    cues = _build_cues(segs)
    r3 = lambda x: round(x, 3)  # noqa: E731
    return {
        "project": project, "title": (job.get("bilibili") or {}).get("title"),
        "chunks_done": sum(1 for s in states if s["state"] == "done"), "chunks_total": len(states),
        "approved": bool(job.get("approved")),
        "vi": [{"s": r3(c["start"]), "e": r3(c["end"]), "t": "\n".join(c["lines"])} for c in cues],
        "zh": [{"s": r3(s["start"]), "e": r3(s["end"]), "t": s["zh"]} for s in segs],
    }


def _find_bili_project(bvid: str, page: int) -> str | None:
    best = None
    for job_path in PROJECTS_DIR.glob("*/work/job.json"):
        try:
            b = _read_json(job_path).get("bilibili") or {}
        except (OSError, json.JSONDecodeError):
            continue
        if b.get("bvid") == bvid and int(b.get("page", 1)) == page:
            if best is None or job_path.stat().st_mtime > best.stat().st_mtime:
                best = job_path
    return best.parent.parent.name if best else None


def cmd_serve(a: argparse.Namespace) -> None:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs, urlparse

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8") -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Private-Network", "true")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, data: Any) -> None:
            self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"))

        def do_OPTIONS(self) -> None:  # noqa: N802
            self._send(204, b"")

        def do_GET(self) -> None:  # noqa: N802
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path == "/api/ping":
                return self._json(200, {"ok": True})
            if u.path == "/vietsub.user.js":
                return self._send(200, USERSCRIPT.read_bytes(), "text/javascript; charset=utf-8")
            if u.path == "/api/subs":
                bvid = (q.get("bvid") or [""])[0]
                try:
                    page = int((q.get("p") or ["1"])[0])
                except ValueError:
                    page = 1
                project = _find_bili_project(bvid, page) if bvid else None
                if not project:
                    return self._json(404, {"error": "not_found", "bvid": bvid, "p": page})
                try:
                    return self._json(200, _web_payload(project))
                except (SystemExit, OSError, KeyError, json.JSONDecodeError) as exc:
                    return self._json(500, {"error": str(exc), "project": project})
            self._json(404, {"error": "unknown path"})

        def log_message(self, fmt: str, *args: Any) -> None:
            if "/api/subs" in str(args[0] if args else ""):
                sys.stderr.write(f"{self.address_string()} {fmt % args}\n")

    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    print(f"Vietsub server: http://127.0.0.1:{a.port}  (projects: {_rel(PROJECTS_DIR)})")
    print(f"Cài userscript (Tampermonkey): http://127.0.0.1:{a.port}/vietsub.user.js")
    print("Ctrl+C để dừng.", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


VIDEO_CMDS = {"transcribe", "ocr", "screen", "overlay", "dub", "render"}


def main() -> None:
    p = argparse.ArgumentParser(description="vietsub helper (zh video -> vi subtitles)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("fetch", help="get the Chinese (AI) subtitles of a Bilibili video, no download")
    s.add_argument("--url", required=True, help="bilibili.com/video/BV..., b23.tv link or BV id")
    s.add_argument("--project", help="default bili-<BVID>[-p<N>]")
    s.add_argument("--page", type=int, help="part number (P) of a multi-part video; default from ?p=")
    s.add_argument("--cookie", help="SESSDATA or full cookie (default: env BILI_COOKIE / .bilibili_cookie)")
    s.add_argument("--video", help="local copy of the video (enables render/dub)")
    s.add_argument("--glossary", default="glossaries/tft.yaml")
    s.add_argument("--chunk-size", type=int, default=40)
    s.add_argument("--force", action="store_true", help="refetch even if zh_segments.json exists")
    s.set_defaults(fn=cmd_fetch)

    s = sub.add_parser("serve", help="local server feeding translated subtitles to the bilibili userscript")
    s.add_argument("--port", type=int, default=8765)
    s.set_defaults(fn=cmd_serve)

    s = sub.add_parser("init")
    s.add_argument("--project", required=True)
    s.add_argument("--video", required=True)
    s.add_argument("--source-lang", default="zh")
    s.add_argument("--glossary", default="glossaries/tft.yaml")
    s.add_argument("--chunk-size", type=int, default=40)
    s.add_argument("--mode", choices=["hard", "soft", "both"], default="hard")
    s.add_argument("--position", choices=["bottom", "top"], default="bottom")
    s.set_defaults(fn=cmd_init)

    s = sub.add_parser("transcribe")
    s.add_argument("--project", required=True)
    s.add_argument("--model", default="large-v3",
                   choices=["tiny", "base", "small", "medium", "large-v2", "large-v3"])
    s.add_argument("--force", action="store_true", help="re-transcribe even if zh_segments.json exists")
    s.add_argument("--no-separate", action="store_true",
                   help="skip Demucs vocal separation (transcribe the original audio)")
    s.add_argument("--force-separate", action="store_true",
                   help="redo vocal separation even if work/asr/vocals.wav exists")
    s.set_defaults(fn=cmd_transcribe)

    s = sub.add_parser("ocr", help="read burned-in Chinese subtitles instead of transcribing audio")
    s.add_argument("--project", required=True)
    s.add_argument("--fps", type=float, default=5.0, help="frames sampled per second (timing precision)")
    s.add_argument("--band-y", type=int, help="top of the subtitle band in px (default: auto-detect)")
    s.add_argument("--band-h", type=int, help="height of the subtitle band in px")
    s.add_argument("--force", action="store_true", help="redo even if zh_segments.json exists")
    s.set_defaults(fn=cmd_ocr)

    s = sub.add_parser("screen", help="OCR the whole frame at a time; list numbered text boxes")
    s.add_argument("--project", required=True)
    s.add_argument("--at", required=True, help="time: 83.5, 01:23 or 1:02:03")
    s.set_defaults(fn=cmd_screen)

    s = sub.add_parser("overlay", help="cover on-screen Chinese text with a Vietnamese box")
    s.add_argument("--project", required=True)
    s.add_argument("--at", help="time used in screen --at")
    s.add_argument("--item", action="append", help='"N=text" or "N+M=text" (box numbers from screen); repeatable')
    s.add_argument("--start", help="override start time (default: auto, while the text stays on screen)")
    s.add_argument("--end", help="override end time")
    s.add_argument("--list", action="store_true")
    s.add_argument("--remove", type=int, help="overlay id to delete")
    s.set_defaults(fn=cmd_overlay)

    s = sub.add_parser("dub", help="replace the Chinese voice with a Vietnamese AI voice (VieNeu-TTS)")
    s.add_argument("--project", required=True)
    s.add_argument("--voice", help=f"VieNeu preset voice (default {DUB_VOICE!r})")
    s.add_argument("--clone", action="store_true",
                   help="clone the original speaker instead of a preset (auto-picks a clean line)")
    s.add_argument("--ref-at", help="clone the voice from this time (implies --clone)")
    s.add_argument("--ref-dur", type=float, default=8.0, help="reference length in seconds (3-8)")
    s.add_argument("--max-speed", type=float, default=1.35, help="max speed-up to fit a line in its slot")
    s.add_argument("--bg-volume", type=float, default=1.0, help="music/game sound level")
    s.add_argument("--voice-volume", type=float, default=1.0)
    s.add_argument("--no-duck", action="store_true", help="do not lower the background under the voice")
    s.add_argument("--batch", type=int, default=32, help="lines per TTS batch")
    s.add_argument("--redo", action="store_true", help="regenerate every line (ignore the cache)")
    s.set_defaults(fn=cmd_dub)

    for name, fn in (("status", cmd_status), ("build-script", cmd_build_script), ("subs", cmd_subs)):
        s = sub.add_parser(name)
        s.add_argument("--project", required=True)
        s.set_defaults(fn=fn)

    s = sub.add_parser("approve")
    s.add_argument("--project", required=True)
    s.set_defaults(fn=cmd_approve)

    s = sub.add_parser("render")
    s.add_argument("--project", required=True)
    s.add_argument("--mode", choices=["hard", "soft", "both"], help="default: value from init")
    s.add_argument("--position", choices=["bottom", "top"], help="default: value from init")
    s.add_argument("--font", default="Arial")
    s.add_argument("--font-size", type=int, default=18)
    s.add_argument("--outline", type=float, default=2)
    s.add_argument("--margin-v", type=int, default=None,
                   help="bottom margin (SRT script units); default 20, or on the cover band in OCR projects")
    s.add_argument("--no-cover", action="store_true",
                   help="OCR project: do not hide the original burned-in subtitles")
    s.add_argument("--crf", type=int, default=20)
    s.add_argument("--cover-y", type=int, default=0, help="top of a black band hiding subtitles burned into the source (px)")
    s.add_argument("--cover-h", type=int, default=0, help="height of that band in px; 0 = no band")
    s.add_argument("--dual", action="store_true", help="burn the source-language SRT above the Vietnamese one")
    s.add_argument("--audio", choices=["auto", "orig", "dub", "both"], default="auto",
                   help="auto = Vietnamese dub if `dub` was run, else original; both = 2 audio tracks")
    s.add_argument("--no-subs", action="store_true", help="hard mode: do not burn the Vietnamese subtitles")
    s.add_argument("--dual-margin-v", type=int, default=41, help="bottom margin of the source-language line in --dual")
    s.set_defaults(fn=cmd_render)

    for stream in (sys.stdout, sys.stderr):  # Vietnamese/Chinese on Windows consoles
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    a = p.parse_args()
    if a.cmd in VIDEO_CMDS and not _job(a.project).get("video"):
        raise SystemExit("Project này chỉ có phụ đề lấy từ Bilibili, chưa có file video. Tải video "
                         f"(yt-dlp) rồi chạy: vietsub.py fetch --url <link> --project {a.project} --video <file> --force")
    if a.cmd not in ("fetch", "serve", "status", "build-script", "approve") and shutil.which("ffprobe") is None:
        raise SystemExit("ffmpeg/ffprobe not found on PATH")
    a.fn(a)


if __name__ == "__main__":
    main()
