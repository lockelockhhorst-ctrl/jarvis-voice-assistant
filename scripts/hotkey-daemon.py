"""Murdock global hotkey + speech-to-text daemon.

Numpad 0 (with NumLock on or off) -> capture mic audio -> Whisper transcribe ->
POST /utterance to Murdock server. Independent of which window has focus, so it
works while gaming, fullscreen apps, anywhere.
"""
import json
import os
import queue
import sys
import threading
import time
import urllib.error
import urllib.request

# Whisper model — should match config or what was previously downloaded
WHISPER_MODEL = "medium"
WHISPER_DEVICE = "cpu"
WHISPER_COMPUTE = "int8"

# Hotkey: VK_NUMPAD0 (NumLock on) or VK_INSERT (NumLock off, same physical key)
HOTKEY_VKS = {96, 45}
# F12 = Clip-Hotkey: triggert OBS Replay-Buffer-Save direkt (kein STT-Roundtrip).
CLIP_HOTKEY_VKS = {123}

SAMPLE_RATE = 16000
LISTEN_MAX = 12.0       # hard cap on recording length
SILENCE_END = 1.2       # silence (seconds) after speech ends recording
SILENCE_RMS = 0.012

UTTERANCE_URL = "http://localhost:8340/utterance"
TRIGGER_STATE_URL = "http://localhost:8340/trigger"  # for visual orb feedback
CLIP_SAVE_URL = "http://localhost:8340/clip/save"


_busy = False
_model = None


def post_utterance(text: str, duration_s: float = 0.0):
    if not text.strip():
        return
    body = json.dumps({"text": text, "duration_s": duration_s}).encode("utf-8")
    req = urllib.request.Request(
        UTTERANCE_URL, data=body, method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        urllib.request.urlopen(req, timeout=3).read()
    except urllib.error.URLError as e:
        print(f"[stt] server unreachable: {e}", flush=True)
    except Exception as e:
        print(f"[stt] post error: {e}", flush=True)


def post_state_trigger():
    """Notify the UI to enter listening visual state."""
    try:
        urllib.request.urlopen(
            urllib.request.Request(TRIGGER_STATE_URL, method="POST"),
            timeout=1,
        ).read()
    except Exception:
        pass


def post_clip_save():
    """Fire-and-forget POST /clip/save — triggert OBS Replay-Buffer-Save."""
    try:
        urllib.request.urlopen(
            urllib.request.Request(CLIP_SAVE_URL, method="POST"),
            timeout=2,
        ).read()
        print("[clip] F12 -> /clip/save ok", flush=True)
    except urllib.error.URLError as e:
        print(f"[clip] server unreachable: {e}", flush=True)
    except Exception as e:
        print(f"[clip] post error: {e}", flush=True)


def load_model():
    global _model
    try:
        from faster_whisper import WhisperModel
    except ImportError as e:
        print(f"[stt] missing faster_whisper: {e}", flush=True)
        return
    print(f"[stt] loading Whisper '{WHISPER_MODEL}' ({WHISPER_DEVICE}/{WHISPER_COMPUTE})...", flush=True)
    try:
        _model = WhisperModel(WHISPER_MODEL, device=WHISPER_DEVICE, compute_type=WHISPER_COMPUTE)
        print(f"[stt] ready - press Numpad 0 to talk", flush=True)
    except Exception as e:
        print(f"[stt] load failed: {e}", flush=True)


def listen_once():
    global _busy
    if _busy or _model is None:
        return
    threading.Thread(target=_run_once, daemon=True).start()


def _run_once():
    global _busy
    import numpy as np
    import sounddevice as sd

    _busy = True
    post_state_trigger()
    print("[stt] listening...", flush=True)

    chunk_secs = 0.1
    samples_per_chunk = int(SAMPLE_RATE * chunk_secs)
    q = queue.Queue()

    def cb(indata, frames, t, status):
        q.put(indata.copy())

    chunks = []
    spoke = False
    silent_time = 0.0
    total_time = 0.0

    try:
        with sd.InputStream(
            samplerate=SAMPLE_RATE, channels=1, dtype="float32",
            blocksize=samples_per_chunk, callback=cb,
        ):
            while total_time < LISTEN_MAX:
                try:
                    chunk = q.get(timeout=0.3)
                except queue.Empty:
                    continue
                chunks.append(chunk)
                total_time += chunk_secs
                rms = float(np.sqrt(np.mean(chunk * chunk)))
                if rms > SILENCE_RMS:
                    spoke = True
                    silent_time = 0.0
                else:
                    silent_time += chunk_secs
                    if spoke and silent_time >= SILENCE_END:
                        break
    except Exception as e:
        print(f"[stt] stream error: {e}", flush=True)

    text = ""
    if spoke and chunks:
        audio = np.concatenate(chunks).flatten().astype(np.float32)
        try:
            segments, _info = _model.transcribe(
                audio, language="de", vad_filter=True, beam_size=5,
            )
            text = " ".join(seg.text.strip() for seg in segments).strip()
        except Exception as e:
            print(f"[stt] transcribe failed: {e}", flush=True)

    _busy = False
    if text:
        # Spoken-duration aus chunks (silent tail trimmen): grobe Schaetzung
        dur = max(0.0, len(chunks) * chunk_secs - silent_time)
        print(f"[stt] heard ({dur:.1f}s): {text}", flush=True)
        post_utterance(text, duration_s=dur)


def main():
    from pynput import keyboard

    threading.Thread(target=load_model, daemon=True).start()
    print("[hotkey] armed: Numpad-0 = STT, F12 = Clip-Save", flush=True)

    def on_press(key):
        vk = getattr(key, "vk", None)
        is_f12 = (vk in CLIP_HOTKEY_VKS) or (key == keyboard.Key.f12)
        if vk in HOTKEY_VKS:
            listen_once()
        elif is_f12:
            print(f"[hotkey] F12 detected (vk={vk}) -> POST /clip/save", flush=True)
            threading.Thread(target=post_clip_save, daemon=True).start()

    listener = keyboard.Listener(on_press=on_press)
    listener.start()
    listener.join()


if __name__ == "__main__":
    main()
