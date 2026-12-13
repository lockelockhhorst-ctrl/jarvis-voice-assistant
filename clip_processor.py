"""
clip_processor.py — Tag 2 der Twitch-Clip-Pipeline.

Nimmt eine Roh-MP4 (z.B. aus H:\\videoclip\\pending\\, generiert von OBS Replay-
Buffer-Save) und produziert daraus einen TikTok/Shorts/Reels-ready 9:16-Clip
mit Burn-In Captions + einer caption.json mit Hook + Hashtags.

Pipeline-Schritte:
  1) Center-Crop 16:9 -> 9:16 (1080x1920) via ffmpeg (NVENC, libx264-Fallback)
  2) Transcript via faster_whisper (small/CPU/int8 by default)
  3) SRT-Burn-In via ffmpeg subtitles filter
  4) Hook + Hashtags via Claude Haiku
  5) Output: <CLIP_OUTPUT_DIR>/ready/<base>.mp4 + <base>.json

Standalone-CLI:  python clip_processor.py <input.mp4> [game_hint]
Server-Import:   from clip_processor import process_clip
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

CONFIG_PATH = os.path.join(os.path.dirname(__file__), "config.json")
with open(CONFIG_PATH, "r", encoding="utf-8") as f:
    _config = json.load(f)

CLIP_OUTPUT_DIR = _config.get("clip_output_dir", "").strip()
ANTHROPIC_API_KEY = _config.get("anthropic_api_key", "")
WHISPER_MODEL = _config.get("clip_whisper_model", "small")
WHISPER_DEVICE = _config.get("clip_whisper_device", "cpu")
WHISPER_COMPUTE = _config.get("clip_whisper_compute", "int8")

VERTICAL_W = 1080
VERTICAL_H = 1920
TARGET_FPS = 30

_whisper_model = None
_anthropic_client = None


def _ready_dir() -> str:
    if not CLIP_OUTPUT_DIR:
        raise RuntimeError("clip_output_dir nicht in config.json gesetzt")
    p = os.path.join(CLIP_OUTPUT_DIR, "ready")
    os.makedirs(p, exist_ok=True)
    return p


def _get_whisper():
    global _whisper_model
    if _whisper_model is not None:
        return _whisper_model
    from faster_whisper import WhisperModel
    _whisper_model = WhisperModel(WHISPER_MODEL, device=WHISPER_DEVICE, compute_type=WHISPER_COMPUTE)
    return _whisper_model


def _get_anthropic():
    global _anthropic_client
    if _anthropic_client is not None:
        return _anthropic_client
    import anthropic
    _anthropic_client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    return _anthropic_client


def _run_ffmpeg_with_fallback(cmd_gpu: list[str]) -> None:
    """Try NVENC; on failure rewrite to libx264 and retry once."""
    proc = subprocess.run(cmd_gpu, capture_output=True, text=True)
    if proc.returncode == 0:
        return
    nvenc_err = proc.stderr[-300:]
    # Rewrite NVENC-specific flags to libx264 equivalents
    cmd_cpu = []
    skip_next = False
    for i, c in enumerate(cmd_gpu):
        if skip_next:
            skip_next = False
            continue
        if c == "h264_nvenc":
            cmd_cpu.append("libx264")
        elif c == "-preset" and i + 1 < len(cmd_gpu) and cmd_gpu[i + 1] in ("p1","p2","p3","p4","p5","p6","p7"):
            cmd_cpu.extend(["-preset", "veryfast"])
            skip_next = True
        elif c == "-cq":
            cmd_cpu.append("-crf")
        else:
            cmd_cpu.append(c)
    proc2 = subprocess.run(cmd_cpu, capture_output=True, text=True)
    if proc2.returncode != 0:
        raise RuntimeError(
            f"ffmpeg failed (NVENC: ...{nvenc_err}) (libx264: ...{proc2.stderr[-300:]})"
        )


def _crop_vertical(input_path: str, output_path: str) -> None:
    """16:9 (or wider/narrower) -> centered 9:16 1080x1920."""
    vf = f"crop=ih*9/16:ih:(iw-ih*9/16)/2:0,scale={VERTICAL_W}:{VERTICAL_H}:flags=lanczos"
    cmd = [
        "ffmpeg", "-y", "-i", input_path,
        "-vf", vf,
        "-c:v", "h264_nvenc",
        "-preset", "p5",
        "-cq", "23",
        "-c:a", "aac", "-b:a", "128k",
        "-r", str(TARGET_FPS),
        "-movflags", "+faststart",
        output_path,
    ]
    _run_ffmpeg_with_fallback(cmd)


def _transcribe(input_path: str) -> tuple[list[dict], str]:
    """Returns (segments, full_text). Empty list if no speech detected."""
    model = _get_whisper()
    segments, _info = model.transcribe(
        input_path, language="de", vad_filter=True, beam_size=5,
    )
    seg_list = []
    parts = []
    for s in segments:
        text = (s.text or "").strip()
        if not text:
            continue
        seg_list.append({"start": float(s.start), "end": float(s.end), "text": text})
        parts.append(text)
    return seg_list, " ".join(parts)


def _fmt_srt_ts(t: float) -> str:
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = int(t % 60)
    ms = int((t * 1000) % 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _write_srt(segments: list[dict], srt_path: str) -> None:
    lines = []
    for i, s in enumerate(segments, 1):
        text = s["text"].replace("\n", " ").strip()
        lines.append(str(i))
        lines.append(f"{_fmt_srt_ts(s['start'])} --> {_fmt_srt_ts(s['end'])}")
        lines.append(text)
        lines.append("")
    with open(srt_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


def _burn_captions(input_vert: str, srt_path: str, output_final: str) -> None:
    """SRT subtitles brennen — bold white text + black outline, lower-third center."""
    # ffmpeg subtitles filter braucht escaped Windows-Pfade: \ -> /, : -> \:
    srt_escaped = srt_path.replace("\\", "/").replace(":", "\\:")
    style = (
        "FontName=Arial,FontSize=22,Bold=1,"
        "PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,"
        "BorderStyle=1,Outline=3,Shadow=0,"
        "Alignment=2,MarginV=180"
    )
    vf = f"subtitles='{srt_escaped}':force_style='{style}'"
    cmd = [
        "ffmpeg", "-y", "-i", input_vert,
        "-vf", vf,
        "-c:v", "h264_nvenc", "-preset", "p5", "-cq", "23",
        "-c:a", "copy",
        "-movflags", "+faststart",
        output_final,
    ]
    _run_ffmpeg_with_fallback(cmd)


def _haiku_caption(transcript: str, game_hint: str = "") -> dict:
    """TikTok/Shorts-Hook + 6 Hashtags via Haiku. Returns {caption, hashtags}."""
    client = _get_anthropic()
    prompt = (
        "Du bekommst ein Transkript aus einem Twitch-Clip von lockelockhorst. "
        "Schreibe:\n"
        "1. Einen knappen, neugierig-machenden TikTok-Hook auf Deutsch "
        "(max 100 Zeichen, kein Klischee wie 'Schaut wie...', kein 'POV:').\n"
        "2. Genau 6 Hashtags (Mix aus deutsch + englisch, auf FYP-Reach optimiert).\n\n"
        f"Spiel/Kontext: {game_hint or 'unbekannt'}\n"
        f"Transkript: {transcript[:1500]}\n\n"
        "Antworte AUSSCHLIESSLICH als JSON, ohne Markdown-Fences:\n"
        '{"caption": "...", "hashtags": ["#tag1", "#tag2", "#tag3", "#tag4", "#tag5", "#tag6"]}'
    )
    resp = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=300,
        messages=[{"role": "user", "content": prompt}],
    )
    raw = resp.content[0].text.strip()
    if raw.startswith("```"):
        raw = raw.split("```", 2)[1]
        if raw.startswith("json"):
            raw = raw[4:]
        raw = raw.strip("`\n ")
    try:
        data = json.loads(raw)
        return {
            "caption": str(data.get("caption", "")).strip()[:200],
            "hashtags": [str(h).strip() for h in data.get("hashtags", []) if h][:8],
        }
    except Exception:
        return {"caption": (raw[:100] or "Twitch-Highlight"), "hashtags": ["#twitchclips", "#fyp"]}


def process_clip(input_path: str, game_hint: str = "") -> dict:
    """Full pipeline: raw MP4 -> 9:16 + burned captions + meta JSON.
    Returns the metadata dict (also written to disk as <base>.json)."""
    if not os.path.exists(input_path):
        raise FileNotFoundError(input_path)

    t0 = time.time()
    ready = _ready_dir()
    raw_base = os.path.splitext(os.path.basename(input_path))[0]
    base = raw_base.replace("_replay", "")
    out_video = os.path.join(ready, f"{base}.mp4")
    out_meta = os.path.join(ready, f"{base}.json")

    with tempfile.TemporaryDirectory(prefix="murdock_clip_") as tmp:
        vert_path = os.path.join(tmp, "vert.mp4")
        srt_path = os.path.join(tmp, "subs.srt")

        print(f"[clip-proc] {base}: 9:16 crop ...", flush=True)
        _crop_vertical(input_path, vert_path)

        print(f"[clip-proc] {base}: transcribe ({WHISPER_MODEL}/{WHISPER_DEVICE}) ...", flush=True)
        segments, transcript = _transcribe(vert_path)

        if segments:
            _write_srt(segments, srt_path)
            print(f"[clip-proc] {base}: burn captions ({len(segments)} segments) ...", flush=True)
            _burn_captions(vert_path, srt_path, out_video)
        else:
            print(f"[clip-proc] {base}: no speech detected, skipping burn-in", flush=True)
            shutil.copy2(vert_path, out_video)

    print(f"[clip-proc] {base}: Haiku caption ...", flush=True)
    try:
        cap = _haiku_caption(transcript, game_hint=game_hint)
    except Exception as e:
        print(f"[clip-proc] {base}: Haiku failed: {e}", flush=True)
        cap = {"caption": "Twitch-Highlight", "hashtags": ["#twitchclips", "#fyp", "#gaming"]}

    meta = {
        "base": base,
        "caption": cap["caption"],
        "hashtags": cap["hashtags"],
        "transcript": transcript,
        "segments": segments,
        "source": os.path.basename(input_path),
        "output": os.path.basename(out_video),
        "game_hint": game_hint,
        "processed_at": int(time.time()),
        "processing_secs": round(time.time() - t0, 1),
    }
    with open(out_meta, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)

    print(f"[clip-proc] {base}: done in {meta['processing_secs']}s -> {out_video}", flush=True)
    return meta


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python clip_processor.py <input.mp4> [game_hint]")
        sys.exit(1)
    inp = sys.argv[1]
    hint = sys.argv[2] if len(sys.argv) > 2 else ""
    process_clip(inp, game_hint=hint)
