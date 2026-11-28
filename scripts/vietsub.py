#!/usr/bin/env python3
"""Vietsub helper: Chinese video -> Vietnamese subtitles (translation done by Claude).

Standalone: needs only Python 3.10+, `pip install faster-whisper`, and ffmpeg/ffprobe on PATH.
The mechanical work (ASR, chunking, validation, SRT building, burn-in) lives here so Claude
spends its tokens on translation only.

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
    print(f"Next: python scripts/vietsub.py transcribe --project {a.project}")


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


def _separate_vocals(video: str, out_wav: Path) -> dict | None:
    """Strip background music with Demucs (htdemucs) and write a 16 kHz mono vocals track.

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
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    with sf.SoundFile(str(out_wav), "w", samplerate=ASR_RATE, channels=1, subtype="PCM_16") as wav:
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
            wav.write(resample_frac(vocals, SEP_RATE, ASR_RATE).clamp(-1, 1).cpu().numpy())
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
            levels = _separate_vocals(job["video"], vocals_wav)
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

    chunk_dir = _chunks(a.project)
    if chunk_dir.exists():
        for f in chunk_dir.glob("zh_*.jsonl"):
            f.unlink()
    chunk_dir.mkdir(parents=True, exist_ok=True)
    size = job["chunk_size"]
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

    flagged = sum(1 for s in segs if s.get("flag") == "suspect_asr")
    music = sum(1 for s in segs if s.get("flag") == "music")
    _set_job(a.project, stage="transcribed", approved=False)
    print(f"OK segments={len(segs)} chunks={n_chunks} suspect_asr={flagged} music={music} device={data.get('device')}")
    print(f"Next: python scripts/vietsub.py status --project {a.project}")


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
        raise SystemExit("No chunks yet. Run transcribe first.")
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

    if a.mode in ("hard", "both"):
        out = renders / f"{video.stem}.vietsub.mp4"
        style = {
            "font": a.font, "font_size": a.font_size, "bold": True,
            "outline_width": a.outline, "shadow": 0, "margin_v": a.margin_v,
            "alignment": 8 if a.position == "top" else 2,
        }
        src_srt = vi_srt.with_name(f"{job['source_language']}.srt")
        if a.dual and not src_srt.exists():
            raise SystemExit(f"{src_srt.name} missing. Run subs first.")
        burn_input = video
        covered = renders / f"{video.stem}.covered.tmp.mp4"
        if a.cover_h > 0:
            # hide subtitles already burned into the source: near-lossless intermediate, then burn on top
            print(f"Covering source subtitles (y={a.cover_y}, h={a.cover_h})...", flush=True)
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(video),
                            "-vf", f"drawbox=x=0:y={a.cover_y}:w=iw:h={a.cover_h}:color=black:t=fill",
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "12", "-c:a", "copy", str(covered)],
                           check=True)
            burn_input = covered
        print(f"Burning subtitles with FFmpeg (libx264 crf {a.crf}). This re-encodes the whole video...", flush=True)
        vf = _sub_filter(vi_srt, style)
        if a.dual:
            # one encode: source language above, Vietnamese below (fixed slots, room for 2-line Vietnamese cues)
            vf = f"{_sub_filter(src_srt, {**style, 'margin_v': a.dual_margin_v})},{vf}"
        try:
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-stats", "-i", str(burn_input),
                            "-vf", vf, "-c:v", "libx264", "-crf", str(a.crf), "-c:a", "copy", str(out)],
                           check=True)
        finally:
            covered.unlink(missing_ok=True)
        outputs.append(out)

    if a.mode in ("soft", "both"):
        out = renders / f"{video.stem}.vietsub-soft.mkv"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(video), "-i", str(vi_srt),
                        "-map", "0", "-map", "1", "-c", "copy", "-c:s", "srt",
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

    _set_job(a.project, stage="rendered", outputs=[str(o) for o in outputs])


# --------------------------------------------------------------------------- cli

def main() -> None:
    p = argparse.ArgumentParser(description="vietsub helper (zh video -> vi subtitles)")
    sub = p.add_subparsers(dest="cmd", required=True)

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
    s.add_argument("--margin-v", type=int, default=20)
    s.add_argument("--crf", type=int, default=20)
    s.add_argument("--cover-y", type=int, default=0, help="top of a black band hiding subtitles burned into the source (px)")
    s.add_argument("--cover-h", type=int, default=0, help="height of that band in px; 0 = no band")
    s.add_argument("--dual", action="store_true", help="burn the source-language SRT above the Vietnamese one")
    s.add_argument("--dual-margin-v", type=int, default=41, help="bottom margin of the source-language line in --dual")
    s.set_defaults(fn=cmd_render)

    for stream in (sys.stdout, sys.stderr):  # Vietnamese/Chinese on Windows consoles
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    a = p.parse_args()
    if shutil.which("ffprobe") is None:
        raise SystemExit("ffmpeg/ffprobe not found on PATH")
    a.fn(a)


if __name__ == "__main__":
    main()
