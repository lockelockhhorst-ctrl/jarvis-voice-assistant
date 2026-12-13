"""
Murdock Dunkin Desktop Window
Frameless, transparent Qt window pointing at the local server.
Push-to-listen: press HOTKEY to capture one utterance via Vosk.
Run server.py first, then this.
"""

import json
import os
import queue
import sys
import threading
import time

# Allow mic + autoplay in QtWebEngine
os.environ.setdefault(
    "QTWEBENGINE_CHROMIUM_FLAGS",
    "--autoplay-policy=no-user-gesture-required --use-fake-ui-for-media-stream",
)

from PySide6.QtCore import Qt, QUrl, QObject, QEvent, Signal, QAbstractNativeEventFilter
from PySide6.QtGui import QColor, QGuiApplication
from PySide6.QtWidgets import QApplication, QMainWindow, QWidget
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile, QWebEngineSettings
from PySide6.QtWebEngineWidgets import QWebEngineView

URL = "http://localhost:8340"
WIDTH = 460
HEIGHT = 560
TARGET_SCREEN_INDEX = 1  # Qt screen index — 1 = 2276WM (links unten)
SAMPLE_RATE = 16000

# Whisper STT — far more accurate than Vosk for German.
# Models: tiny (39MB), base (74MB), small (244MB), medium (769MB), large-v3 (1550MB)
WHISPER_MODEL = "medium"
WHISPER_DEVICE = "cpu"
WHISPER_COMPUTE = "int8"  # int8 for CPU, float16 for GPU

# Hotkey: Numpad 0. 96 = VK_NUMPAD0 (NumLock on), 45 = VK_INSERT (NumLock off).
HOTKEY_VKS = (96, 45)
HOTKEY_LABEL = "Numpad 0"
LISTEN_MAX = 12.0       # hard cap on recording length
SILENCE_END = 1.2       # silence (seconds) after speech ends recording
SILENCE_RMS = 0.012     # below this RMS = silence

# Voice wake-word — bypasses keyboard hooks entirely (works through DirectInput games).
# Phonetic variants since Vosk's German model transcribes "Murdock" inconsistently.
WAKE_MODEL_PATH = os.path.join(os.path.dirname(__file__), "scripts", "vosk-model-small-de-0.15")
WAKEWORDS = ("mörder", "murdock", "mördock", "mördok", "merdock", "merdok")
# Live Conversational Repair: Murdock-mid-speech-interrupt. Diese Worte fluten
# /interrupt — Server stoppt nur wenn er gerade redet (sonst no-op).
BARGE_IN_WORDS = ("halt", "stop", "stopp", "nein", "warte", "schluss jetzt",
                  "schluss", "ruhe", "still")
INTERRUPT_URL = "http://localhost:8340/interrupt"


class MicAutoGrantPage(QWebEnginePage):
    def __init__(self, profile, parent=None):
        super().__init__(profile, parent)
        self.featurePermissionRequested.connect(self._on_feature)

    def _on_feature(self, origin, feature):
        if feature in (
            QWebEnginePage.MediaAudioCapture,
            QWebEnginePage.MediaVideoCapture,
            QWebEnginePage.MediaAudioVideoCapture,
        ):
            self.setFeaturePermission(origin, feature, QWebEnginePage.PermissionGrantedByUser)
        else:
            self.setFeaturePermission(origin, feature, QWebEnginePage.PermissionDeniedByUser)


class WhisperListener(QObject):
    """Listens for one utterance on demand using faster-whisper."""
    heard = Signal(str)
    state = Signal(str)  # 'idle' | 'listening'

    def __init__(self):
        super().__init__()
        self._model = None
        self._busy = False

    def load_async(self):
        threading.Thread(target=self._load, daemon=True).start()

    def _load(self):
        try:
            from faster_whisper import WhisperModel
        except ImportError as e:
            print(f"[whisper] missing deps: {e}", flush=True)
            return
        print(f"[whisper] loading model '{WHISPER_MODEL}' ({WHISPER_DEVICE}/{WHISPER_COMPUTE})...", flush=True)
        try:
            self._model = WhisperModel(WHISPER_MODEL, device=WHISPER_DEVICE, compute_type=WHISPER_COMPUTE)
            print(f"[whisper] ready — press {HOTKEY_LABEL} to talk", flush=True)
        except Exception as e:
            print(f"[whisper] load failed: {e}", flush=True)

    def listen_once(self):
        if self._busy or self._model is None:
            return
        # Set busy BEFORE spawning the thread to close the race window where two rapid
        # wake-word triggers could both pass the guard and double-spawn capture threads.
        self._busy = True
        threading.Thread(target=self._run_once, daemon=True).start()

    def _run_once(self):
        import numpy as np
        import sounddevice as sd

        self.state.emit("listening")
        print("[whisper] listening...", flush=True)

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
            print(f"[whisper] stream error: {e}", flush=True)

        text = ""
        if spoke and chunks:
            audio = np.concatenate(chunks).flatten().astype(np.float32)
            try:
                segments, _info = self._model.transcribe(
                    audio, language="de", vad_filter=True, beam_size=5,
                )
                text = " ".join(seg.text.strip() for seg in segments).strip()
            except Exception as e:
                print(f"[whisper] transcribe failed: {e}", flush=True)

        self._busy = False
        if text:
            print(f"[whisper] heard: {text}", flush=True)
            self.heard.emit(text)
        self.state.emit("idle")


class HotkeyThread(threading.Thread):
    """Global hotkey watcher via pynput WH_KEYBOARD_LL hook. Works in most apps but can be
    swallowed by exclusive-fullscreen / RawInput games. Use Win32HotkeyFilter as a parallel
    path for those cases."""
    def __init__(self, vks: tuple, label: str, on_activate):
        super().__init__(daemon=True)
        self.vks = set(vks)
        self.label = label
        self.on_activate = on_activate

    def run(self):
        try:
            from pynput import keyboard
        except ImportError as e:
            print(f"[hotkey] pynput missing: {e}", flush=True)
            return
        print(f"[hotkey] pynput registered {self.label} (VKs={sorted(self.vks)})", flush=True)

        def on_press(key):
            try:
                if getattr(key, "vk", None) in self.vks:
                    self.on_activate()
            except Exception:
                pass

        listener = keyboard.Listener(on_press=on_press)
        listener.start()
        listener.join()


class VoskWakewordThread(threading.Thread):
    """Continuous mic listener for a wake-word via Vosk. Runs independently of any
    keyboard hook — fires through DirectInput / fullscreen games. On match, calls
    on_activate (typically listener.listen_once).

    Re-trigger guard: 30s cooldown after each fire, because Murdock's TTS reply leaks
    back through the mic and Vosk would otherwise re-detect the wake-word from the
    speaker output."""
    COOLDOWN_SECS = 30.0

    def __init__(self, model_path: str, wakewords, on_activate, busy_check):
        super().__init__(daemon=True)
        self.model_path = model_path
        self.wakewords = [w.lower() for w in wakewords]
        self.on_activate = on_activate
        self.busy_check = busy_check  # callable -> True while Whisper is capturing
        self._cooldown_until = 0.0

    def run(self):
        try:
            import json as _json
            import queue as _queue
            import vosk
            import sounddevice as sd
        except ImportError as e:
            print(f"[wake] missing deps: {e}", flush=True)
            return
        if not os.path.isdir(self.model_path):
            print(f"[wake] model not found at {self.model_path}", flush=True)
            return
        vosk.SetLogLevel(-1)
        try:
            model = vosk.Model(self.model_path)
        except Exception as e:
            print(f"[wake] model load failed: {e}", flush=True)
            return
        rec = vosk.KaldiRecognizer(model, SAMPLE_RATE)
        print(f"[wake] listening for: {', '.join(self.wakewords)} (cooldown {int(self.COOLDOWN_SECS)}s)", flush=True)
        q = _queue.Queue()

        def cb(indata, frames, t, status):
            q.put(bytes(indata))

        try:
            with sd.RawInputStream(
                samplerate=SAMPLE_RATE, blocksize=8000, dtype="int16",
                channels=1, callback=cb,
            ):
                while True:
                    data = q.get()
                    # Skip detection while Whisper is capturing OR while in cooldown
                    # window after a fire (covers TTS playback that echoes into mic).
                    if self.busy_check() or time.time() < self._cooldown_until:
                        # Still drain the recognizer so it doesn't accumulate stale audio.
                        rec.AcceptWaveform(data)
                        continue
                    if rec.AcceptWaveform(data):
                        text = _json.loads(rec.Result()).get("text", "").lower().strip()
                    else:
                        text = _json.loads(rec.PartialResult()).get("partial", "").lower().strip()
                    if text and any(w in text for w in self.wakewords):
                        print(f"[wake] heard: '{text}' — triggering listen", flush=True)
                        self._cooldown_until = time.time() + self.COOLDOWN_SECS
                        self.on_activate()
                        # Reset recognizer state so leftover audio can't immediately re-fire.
                        rec = vosk.KaldiRecognizer(model, SAMPLE_RATE)
        except Exception as e:
            print(f"[wake] stream error: {e}", flush=True)


class BargeInThread(threading.Thread):
    """Listenat KONTINUIERLICH auf Barge-In-Worte ('halt', 'stop', 'nein', ...)
    und POSTet bei Treffer /interrupt. Server entscheidet ob's was zu stoppen
    gibt (no-op wenn Murdock nicht gerade spricht). Eigener Vosk-Recognizer
    parallel zum Wake-Word-Listener — separate Streams kollidieren in sd, also
    teilen wir den Stream nicht. Geht trotzdem weil sounddevice multiple
    InputStreams unterstuetzt (Windows mehrkanal/multi-client)."""
    THROTTLE_S = 1.5  # Cooldown nach jedem /interrupt POST

    def __init__(self, model_path: str, barge_words):
        super().__init__(daemon=True)
        self.model_path = model_path
        self.barge_words = [w.lower() for w in barge_words]
        self._last_fired = 0.0

    def run(self):
        try:
            import json as _json
            import queue as _queue
            import urllib.request as _ur
            import vosk
            import sounddevice as sd
        except ImportError as e:
            print(f"[barge] missing deps: {e}", flush=True)
            return
        if not os.path.isdir(self.model_path):
            print(f"[barge] model not found at {self.model_path}", flush=True)
            return
        vosk.SetLogLevel(-1)
        try:
            model = vosk.Model(self.model_path)
        except Exception as e:
            print(f"[barge] model load failed: {e}", flush=True)
            return
        rec = vosk.KaldiRecognizer(model, SAMPLE_RATE)
        print(f"[barge] listening for: {', '.join(self.barge_words)}", flush=True)
        q = _queue.Queue()

        def cb(indata, frames, t, status):
            q.put(bytes(indata))

        try:
            with sd.RawInputStream(
                samplerate=SAMPLE_RATE, blocksize=8000, dtype="int16",
                channels=1, callback=cb,
            ):
                while True:
                    data = q.get()
                    if rec.AcceptWaveform(data):
                        text = _json.loads(rec.Result()).get("text", "").lower().strip()
                    else:
                        text = _json.loads(rec.PartialResult()).get("partial", "").lower().strip()
                    if not text:
                        continue
                    if any(w in text for w in self.barge_words):
                        now = time.time()
                        if now - self._last_fired < self.THROTTLE_S:
                            continue
                        self._last_fired = now
                        print(f"[barge] heard: '{text}' -> /interrupt", flush=True)
                        try:
                            req = _ur.Request(INTERRUPT_URL, method="POST")
                            _ur.urlopen(req, timeout=2).read()
                        except Exception as e:
                            print(f"[barge] POST err: {e}", flush=True)
                        # Reset recognizer state so leftover audio doesn't re-fire
                        rec = vosk.KaldiRecognizer(model, SAMPLE_RATE)
        except Exception as e:
            print(f"[barge] stream error: {e}", flush=True)


class Win32HotkeyFilter(QAbstractNativeEventFilter):
    """Win32 RegisterHotKey path — system-level, runs even when pynput's hook gets
    swallowed by fullscreen DirectInput games. We register the same VKs in parallel.
    A `_busy` guard on the listener prevents double-fire."""
    WM_HOTKEY = 0x0312
    MOD_NOREPEAT = 0x4000

    def __init__(self, vks, on_activate):
        super().__init__()
        self.vks = list(vks)
        self.on_activate = on_activate
        self._registered = []

    def register(self):
        import ctypes
        user32 = ctypes.windll.user32
        for i, vk in enumerate(self.vks, start=1):
            ok = user32.RegisterHotKey(None, i, self.MOD_NOREPEAT, vk)
            if ok:
                self._registered.append(i)
                print(f"[hotkey] win32 registered id={i} vk={vk}", flush=True)
            else:
                err = ctypes.get_last_error()
                print(f"[hotkey] win32 RegisterHotKey vk={vk} failed (errno={err})", flush=True)

    def nativeEventFilter(self, event_type, message):
        try:
            if event_type == b"windows_generic_MSG":
                from ctypes import wintypes
                msg = wintypes.MSG.from_address(int(message))
                if msg.message == self.WM_HOTKEY:
                    self.on_activate()
        except Exception as e:
            print(f"[hotkey] win32 filter error: {e}", flush=True)
        return False, 0


class OrbWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Murdock Dunkin")
        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.Tool
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_NoSystemBackground, True)

        profile = QWebEngineProfile.defaultProfile()
        # Localhost UI gains nothing from a disk HTTP cache (server is always fresh) —
        # keep it in RAM so the always-on orb animation stops hammering C: continuously.
        profile.setHttpCacheType(QWebEngineProfile.MemoryHttpCache)
        page = MicAutoGrantPage(profile, self)

        self.view = QWebEngineView(self)
        self.view.setPage(page)
        self.view.setAttribute(Qt.WA_TranslucentBackground, True)
        page.setBackgroundColor(QColor(0, 0, 0, 0))

        s = self.view.settings()
        s.setAttribute(QWebEngineSettings.JavascriptEnabled, True)
        s.setAttribute(QWebEngineSettings.LocalStorageEnabled, True)
        s.setAttribute(QWebEngineSettings.PlaybackRequiresUserGesture, False)

        self.view.load(QUrl(URL))
        self.setCentralWidget(self.view)

        screens = QGuiApplication.screens()
        target = screens[TARGET_SCREEN_INDEX] if TARGET_SCREEN_INDEX < len(screens) else QGuiApplication.primaryScreen()
        print(f"[screen] using index {TARGET_SCREEN_INDEX}: {target.name()} {target.geometry()}", flush=True)
        geo = target.availableGeometry()
        margin = 24
        self.resize(WIDTH, HEIGHT)
        self.move(geo.left() + margin, geo.bottom() - HEIGHT - margin)

        # Make the whole window draggable: any left-click anywhere triggers a native
        # window move via Qt's startSystemMove. App-wide event filter is needed because
        # QtWebEngineView consumes mouse events before they reach QMainWindow handlers.
        QApplication.instance().installEventFilter(self)

        # Whisper listener (model loads async in background, downloaded on first run)
        self.listener = WhisperListener()
        self.listener.heard.connect(self._inject_text)
        self.listener.state.connect(self._inject_state)
        self.listener.load_async()

        # Global hotkey to trigger listening — two parallel paths:
        # (1) pynput WH_KEYBOARD_LL — works in normal apps + most games
        # (2) Win32 RegisterHotKey — system-level, gets through fullscreen games where
        #     the LowLevel hook is swallowed by DirectInput / anti-cheat.
        # `listener._busy` prevents double-trigger.
        self.hotkey = HotkeyThread(HOTKEY_VKS, HOTKEY_LABEL, self.listener.listen_once)
        self.hotkey.start()
        self.win32_hotkey = Win32HotkeyFilter(HOTKEY_VKS, self.listener.listen_once)
        QApplication.instance().installNativeEventFilter(self.win32_hotkey)
        self.win32_hotkey.register()

        # Voice wake-word — fires regardless of game/keyboard state. 30s cooldown after
        # each trigger to suppress re-firing from TTS audio leaking into the mic.
        self.wake = VoskWakewordThread(
            WAKE_MODEL_PATH, WAKEWORDS, self.listener.listen_once,
            lambda: self.listener._busy,
        )
        self.wake.start()
        # Barge-in listener — separate Vosk-Recognizer fuer Live-Repair.
        self.barge = BargeInThread(WAKE_MODEL_PATH, BARGE_IN_WORDS)
        self.barge.start()

    def _inject_text(self, text: str):
        js = f"if (window.murdockHear) window.murdockHear({json.dumps(text)});"
        self.view.page().runJavaScript(js)

    def _inject_state(self, state: str):
        js = f"if (window.murdockSetState) window.murdockSetState({json.dumps(state)});"
        self.view.page().runJavaScript(js)

    def eventFilter(self, obj, event):
        # Drag the entire window when user holds Alt + left-clicks. The modifier is
        # required because plain left-clicks must reach the WebView (chat input focus).
        if event.type() == QEvent.Type.MouseButtonPress:
            try:
                btn = event.button()
                mods = event.modifiers()
            except Exception:
                btn = None; mods = None
            if btn == Qt.LeftButton and mods == Qt.AltModifier and isinstance(obj, QWidget):
                w = obj
                while w is not None:
                    if w is self:
                        wh = self.windowHandle()
                        if wh:
                            wh.startSystemMove()
                            return True
                        break
                    w = w.parent() if isinstance(w, QWidget) else None
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.close()
        super().keyPressEvent(event)


def main():
    app = QApplication(sys.argv)
    win = OrbWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
