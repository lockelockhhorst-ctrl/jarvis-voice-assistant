"""
Murdock Dunkin — Desktop per Stimme bedienen
============================================

Mit pc_control.py kann Murdock den Rechner ueber PowerShell steuern. Das
reicht fuer alles, was man tippen kann — aber nicht fuer das, was man
normalerweise klickt: Fenster holen, scrollen, Text in ein Programm
diktieren, Lautstaerke, Medientasten, Zwischenablage.

Dieses Modul macht genau das, ueber ctypes und SendInput. Keine neue
Abhaengigkeit, nur user32.

Die Grenze "nichts Sensibles" laeuft hier anders als bei Dateipfaden: ein
Klick in ein Passwortfeld hat keinen Pfad, den man pruefen koennte. Deshalb
schaut jede Eingabe vorher nach, welches Fenster gerade vorne ist, und
pc_control.window_verdict() entscheidet. Geprueft wird unmittelbar vor der
Eingabe, nicht einmal am Anfang — der Fokus kann zwischendurch wechseln.

Gesperrt sind damit Passwortmanager, Anmelde- und 2FA-Fenster, Windows-
Sicherheitsdialoge, Banking und Wallets. Dort tippt, klickt und scrollt
Murdock nicht, und er sieht auch nicht hin.
"""

from __future__ import annotations

import ctypes
import re
import time
from ctypes import wintypes

import pc_control

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

# ===========================================================================
# === Win32-Grundlagen ======================================================
# ===========================================================================
ULONG_PTR = ctypes.POINTER(ctypes.c_ulong)

INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0002, 0x0004
MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP = 0x0008, 0x0010
MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP = 0x0020, 0x0040
MOUSEEVENTF_WHEEL, MOUSEEVENTF_HWHEEL = 0x0800, 0x1000
WHEEL_DELTA = 120

SW_HIDE, SW_MAXIMIZE, SW_MINIMIZE, SW_RESTORE = 0, 3, 6, 9
WM_CLOSE = 0x0010


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ULONG_PTR)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD),
                ("wParamH", wintypes.WORD)]


class _INPUTunion(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTunion)]


def _send(*inputs: INPUT) -> int:
    arr = (INPUT * len(inputs))(*inputs)
    return user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))


def _key_input(vk: int, up: bool = False, extended: bool = False) -> INPUT:
    flags = (KEYEVENTF_KEYUP if up else 0) | \
            (KEYEVENTF_EXTENDEDKEY if extended else 0)
    return INPUT(type=INPUT_KEYBOARD,
                 u=_INPUTunion(ki=KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags,
                                             time=0, dwExtraInfo=None)))


def _char_input(ch: str, up: bool = False) -> INPUT:
    flags = KEYEVENTF_UNICODE | (KEYEVENTF_KEYUP if up else 0)
    return INPUT(type=INPUT_KEYBOARD,
                 u=_INPUTunion(ki=KEYBDINPUT(wVk=0, wScan=ord(ch),
                                             dwFlags=flags, time=0,
                                             dwExtraInfo=None)))


def _mouse_input(flags: int, data: int = 0, dx: int = 0, dy: int = 0) -> INPUT:
    return INPUT(type=INPUT_MOUSE,
                 u=_INPUTunion(mi=MOUSEINPUT(dx=dx, dy=dy, mouseData=data,
                                             dwFlags=flags, time=0,
                                             dwExtraInfo=None)))


# Tastennamen, wie Murdock sie sagen wuerde, auf Virtual-Key-Codes.
VK = {
    "backspace": 0x08, "tab": 0x09, "enter": 0x0D, "return": 0x0D,
    "shift": 0x10, "ctrl": 0x11, "strg": 0x11, "control": 0x11,
    "alt": 0x12, "pause": 0x13, "capslock": 0x14, "esc": 0x1B,
    "escape": 0x1B, "space": 0x20, "leertaste": 0x20,
    "pageup": 0x21, "bildauf": 0x21, "pagedown": 0x22, "bildab": 0x22,
    "end": 0x23, "ende": 0x23, "home": 0x24, "pos1": 0x24,
    "left": 0x25, "links": 0x25, "up": 0x26, "hoch": 0x26,
    "right": 0x27, "rechts": 0x27, "down": 0x28, "runter": 0x28,
    "printscreen": 0x2C, "druck": 0x2C, "insert": 0x2D, "einfg": 0x2D,
    "delete": 0x2E, "entf": 0x2E, "entfernen": 0x2E,
    "win": 0x5B, "windows": 0x5B, "super": 0x5B, "menu": 0x5D,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73, "f5": 0x74,
    "f6": 0x75, "f7": 0x76, "f8": 0x77, "f9": 0x78, "f10": 0x79,
    "f11": 0x7A, "f12": 0x7B,
    "numlock": 0x90, "scrolllock": 0x91,
    "volumemute": 0xAD, "volumedown": 0xAE, "volumeup": 0xAF,
    "medianext": 0xB0, "mediaprev": 0xB1, "mediastop": 0xB2,
    "mediaplay": 0xB3,
    "plus": 0xBB, "comma": 0xBC, "minus": 0xBD, "period": 0xBE,
}
# Tasten, die als "extended" gesendet werden muessen, sonst landen sie
# auf dem Nummernblock statt auf dem Pfeilkreuz.
_EXTENDED = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E,
             0x5B, 0x5D, 0x90, 0xAD, 0xAE, 0xAF, 0xB0, 0xB1, 0xB2, 0xB3}
_MODIFIERS = {"shift", "ctrl", "strg", "control", "alt", "win", "windows",
              "super"}


def _vk_for(name: str) -> int | None:
    n = (name or "").strip().lower()
    if not n:
        return None
    if n in VK:
        return VK[n]
    if len(n) == 1:
        res = user32.VkKeyScanW(ctypes.c_wchar(n))
        if res != -1:
            return res & 0xFF
    return None


# ===========================================================================
# === Fenster ===============================================================
# ===========================================================================
def _title_of(hwnd) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value or ""


def active_window() -> dict:
    """Welches Fenster ist gerade vorne? Liefert Titel, Adresse und Freigabe.

    Der Titel allein genuegt nicht: ein Online-Banking in einem Tab namens
    "Startseite" wuerde durchrutschen. Bei Browserfenstern kommt deshalb
    die Adressleiste dazu, die pc_ui ueber UI Automation liest. Der Import
    liegt in der Funktion, weil pc_ui umgekehrt pc_desktop braucht."""
    hwnd = user32.GetForegroundWindow()
    title = _title_of(hwnd)
    verdict, reason = pc_control.window_verdict(title)
    url = ""
    if verdict == pc_control.ALLOW:
        try:
            import pc_ui
            url = pc_ui.browser_url(hwnd)
        except Exception:
            url = ""
        if url:
            verdict, reason = pc_control.url_verdict(url)
    # Zuletzt der strenge Modus, falls eingeschaltet: dann zaehlt nicht mehr,
    # was NICHT verdaechtig ist, sondern nur, was freigegeben wurde.
    if verdict == pc_control.ALLOW:
        verdict, reason = pc_control.strict_verdict(title)
    return {"hwnd": hwnd, "title": title, "url": url, "verdict": verdict,
            "reason": reason, "safe_title": pc_control.mask_title(title),
            "safe_url": pc_control.mask_url(url)}


def guard(what: str = "das") -> dict | None:
    """Prueft unmittelbar vor einer Eingabe, ob das aktive Fenster tabu ist.
    Liefert None, wenn alles in Ordnung ist, sonst das Fehler-Dict."""
    win = active_window()
    if win["verdict"] != pc_control.ALLOW:
        return {"ok": False, "blocked": True,
                "out": f"Nein — {win['reason']}. Mach {what} bitte selbst."}
    return None


_ENUM_PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


def list_windows(limit: int = 25) -> dict:
    """Alle sichtbaren Fenster mit Titel. Gesperrte werden nicht benannt."""
    found: list[tuple[int, str]] = []

    def cb(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            t = _title_of(hwnd)
            if t and t not in ("Program Manager", "Windows Input Experience"):
                found.append((hwnd, t))
        return True

    user32.EnumWindows(_ENUM_PROC(cb), 0)
    lines = [f"{i + 1}. {pc_control.mask_title(t)}"
             for i, (_h, t) in enumerate(found[:limit])]
    rest = len(found) - limit
    if rest > 0:
        lines.append(f"… und {rest} weitere")
    return {"ok": True, "out": "\n".join(lines) or "(keine Fenster)",
            "count": len(found)}


def find_window(query: str) -> tuple[int | None, str]:
    """Sucht ein sichtbares Fenster, dessen Titel den Text enthaelt."""
    q = (query or "").strip().lower()
    treffer: list[tuple[int, str]] = []

    def cb(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            t = _title_of(hwnd)
            if t and q in t.lower():
                treffer.append((hwnd, t))
        return True

    user32.EnumWindows(_ENUM_PROC(cb), 0)
    if not treffer:
        return (None, "")
    # Exakte Titelgleichheit schlaegt Teiltreffer.
    for hwnd, t in treffer:
        if t.lower() == q:
            return (hwnd, t)
    return treffer[0]


def window_action(action: str, query: str = "") -> dict:
    """focus | min | max | restore | close — auf ein Fenster nach Titel."""
    act = (action or "").strip().lower()
    if act in ("aktiv", "active", "welches"):
        win = active_window()
        zusatz = f" ({win['safe_url']})" if win["url"] else ""
        return {"ok": True,
                "out": f"Vorne ist: {win['safe_title'] or '(ohne Titel)'}{zusatz}"}
    if act in ("liste", "list", "alle"):
        return list_windows()

    if not query:
        return {"ok": False, "out": "Welches Fenster denn?"}
    hwnd, title = find_window(query)
    if not hwnd:
        return {"ok": False, "out": f"Kein Fenster gefunden, das \"{query}\" im Titel hat."}

    verdict, reason = pc_control.window_verdict(title)
    if verdict == pc_control.ALLOW:
        try:
            import pc_ui
            url = pc_ui.browser_url(hwnd)
        except Exception:
            url = ""
        if url:
            verdict, reason = pc_control.url_verdict(url)
    if verdict == pc_control.ALLOW:
        verdict, reason = pc_control.strict_verdict(title)
    if verdict != pc_control.ALLOW:
        return {"ok": False, "blocked": True,
                "out": f"Nein — {reason}. Das Fenster fasse ich nicht an."}

    if act in ("focus", "fokus", "hol", "holen", "nach vorne", "vor"):
        ok = _force_foreground(hwnd)
        return {"ok": ok, "out": f"{'Vorne' if ok else 'Konnte nicht nach vorn holen'}: {title}"}
    if act in ("min", "minimieren", "weg"):
        user32.ShowWindow(hwnd, SW_MINIMIZE)
        return {"ok": True, "out": f"Minimiert: {title}"}
    if act in ("max", "maximieren", "gross"):
        user32.ShowWindow(hwnd, SW_MAXIMIZE)
        return {"ok": True, "out": f"Maximiert: {title}"}
    if act in ("restore", "wiederherstellen", "normal"):
        user32.ShowWindow(hwnd, SW_RESTORE)
        return {"ok": True, "out": f"Wiederhergestellt: {title}"}
    if act in ("close", "schliessen", "zu"):
        user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        return {"ok": True, "out": f"Schliessen geschickt an: {title}"}
    return {"ok": False, "out": f"Unbekannt: {act}. Geht: focus, min, max, "
                                f"restore, close, liste, aktiv"}


def _force_foreground(hwnd) -> bool:
    """Holt ein Fenster nach vorne.

    SetForegroundWindow allein scheitert, wenn der eigene Prozess nicht im
    Vordergrund ist. Der verbreitete Umweg ist ein kurzer Alt-Tipp — der
    ist hier falsch: Alt schaltet das Zielfenster in den Menue-Modus, und
    der verschluckt das naechste Zeichen, sofern es ein Buchstabe ist. Beim
    Diktieren wurde aus "Murdock" so "urdock", waehrend "1234" heil ankam.

    AttachThreadInput haengt stattdessen die eigene Eingabewarteschlange
    kurz an die des Vordergrundfensters. Damit gilt der eigene Prozess als
    im Vordergrund, und es wird keine Taste gedrueckt."""
    user32.ShowWindow(hwnd, SW_RESTORE)
    fg = user32.GetForegroundWindow()
    if fg == hwnd:
        return True
    eigener = kernel32.GetCurrentThreadId()
    fremder = user32.GetWindowThreadProcessId(fg, None) if fg else 0
    angehaengt = False
    if fremder and fremder != eigener:
        angehaengt = bool(user32.AttachThreadInput(eigener, fremder, True))
    try:
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    finally:
        if angehaengt:
            user32.AttachThreadInput(eigener, fremder, False)
    for _ in range(10):
        if user32.GetForegroundWindow() == hwnd:
            return True
        time.sleep(0.05)
    return False


# ===========================================================================
# === Tastatur ==============================================================
# ===========================================================================
def type_text(text: str) -> dict:
    """Tippt Text ins aktive Fenster, Zeichen fuer Zeichen als Unicode —
    damit stimmt auch das deutsche Layout mit Umlauten."""
    if not text:
        return {"ok": False, "out": "Nichts zu tippen."}
    blocked = guard("das Tippen")
    if blocked:
        return blocked
    if len(text) > 5000:
        return {"ok": False, "out": "Zu lang — maximal 5000 Zeichen am Stueck."}
    for ch in text:
        if ch == "\n":
            _send(_key_input(VK["enter"]), _key_input(VK["enter"], up=True))
        else:
            _send(_char_input(ch), _char_input(ch, up=True))
        time.sleep(0.002)
    return {"ok": True, "out": f"Getippt: {len(text)} Zeichen"}


def press_keys(combo: str) -> dict:
    """Tastenkombination, z.B. 'ctrl+s', 'alt+tab', 'win+d', 'f11'.
    Mehrere nacheinander mit Komma: 'ctrl+a, entf'."""
    if not combo:
        return {"ok": False, "out": "Welche Taste?"}
    blocked = guard("das")
    if blocked:
        return blocked

    erledigt = []
    for teil in combo.split(","):
        namen = [p.strip().lower() for p in re.split(r"[+\s]+", teil.strip()) if p.strip()]
        if not namen:
            continue
        vks = []
        for n in namen:
            vk = _vk_for(n)
            if vk is None:
                return {"ok": False, "out": f"Taste kenne ich nicht: {n}"}
            vks.append((n, vk))
        # Modifier zuerst runter, Rest druecken, dann rueckwaerts hoch.
        mods = [vk for n, vk in vks if n in _MODIFIERS]
        keys = [vk for n, vk in vks if n not in _MODIFIERS]
        seq = []
        for vk in mods:
            seq.append(_key_input(vk, extended=vk in _EXTENDED))
        for vk in keys:
            seq.append(_key_input(vk, extended=vk in _EXTENDED))
            seq.append(_key_input(vk, up=True, extended=vk in _EXTENDED))
        for vk in reversed(mods):
            seq.append(_key_input(vk, up=True, extended=vk in _EXTENDED))
        if seq:
            _send(*seq)
            erledigt.append("+".join(namen))
            time.sleep(0.05)
    return {"ok": True, "out": f"Gedrueckt: {', '.join(erledigt)}"}


# ===========================================================================
# === Maus ==================================================================
# ===========================================================================
def screen_size() -> tuple[int, int]:
    return (user32.GetSystemMetrics(0), user32.GetSystemMetrics(1))


def cursor_position() -> tuple[int, int]:
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return (pt.x, pt.y)


def move_mouse(x: int, y: int) -> dict:
    blocked = guard("das")
    if blocked:
        return blocked
    user32.SetCursorPos(int(x), int(y))
    return {"ok": True, "out": f"Maus auf {x},{y}"}


_CLICK_FLAGS = {
    "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
    "links": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
    "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
    "rechts": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
    "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
    "mitte": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
}


def click(button: str = "left", x: int | None = None, y: int | None = None,
          double: bool = False) -> dict:
    b = (button or "left").strip().lower()
    if b in ("double", "doppel", "doppelklick"):
        b, double = "left", True
    flags = _CLICK_FLAGS.get(b)
    if not flags:
        return {"ok": False, "out": f"Maustaste kenne ich nicht: {button}"}
    if x is not None and y is not None:
        user32.SetCursorPos(int(x), int(y))
        time.sleep(0.03)
    # Erst jetzt pruefen: unter dem Cursor kann ein anderes Fenster liegen.
    blocked = guard("den Klick")
    if blocked:
        return blocked
    down, up = flags
    for _ in range(2 if double else 1):
        _send(_mouse_input(down), _mouse_input(up))
        if double:
            time.sleep(0.05)
    pos = cursor_position()
    return {"ok": True,
            "out": f"{'Doppelklick' if double else 'Klick'} ({b}) auf {pos[0]},{pos[1]}"}


def scroll(direction: str = "down", amount: int = 3) -> dict:
    blocked = guard("das Scrollen")
    if blocked:
        return blocked
    d = (direction or "down").strip().lower()
    amount = max(1, min(int(amount or 3), 30))
    if d in ("down", "runter", "unten"):
        _send(*[_mouse_input(MOUSEEVENTF_WHEEL, data=-WHEEL_DELTA)] * amount)
    elif d in ("up", "hoch", "oben"):
        _send(*[_mouse_input(MOUSEEVENTF_WHEEL, data=WHEEL_DELTA)] * amount)
    elif d in ("left", "links"):
        _send(*[_mouse_input(MOUSEEVENTF_HWHEEL, data=-WHEEL_DELTA)] * amount)
    elif d in ("right", "rechts"):
        _send(*[_mouse_input(MOUSEEVENTF_HWHEEL, data=WHEEL_DELTA)] * amount)
    else:
        return {"ok": False, "out": f"Richtung kenne ich nicht: {direction}"}
    return {"ok": True, "out": f"{amount}x gescrollt ({d})"}


# ===========================================================================
# === Lautstaerke und Medien ================================================
# ===========================================================================
def _tap(vk: int, times: int = 1) -> None:
    for _ in range(times):
        _send(_key_input(vk, extended=True),
              _key_input(vk, up=True, extended=True))
        time.sleep(0.005)


def volume(spec: str) -> dict:
    """up/down/mute, oder eine Zahl 0-100.

    Eine absolute Prozentzahl setzt Windows ohne COM-Gefummel nicht, also
    erst 50x runter (damit sicher auf 0) und dann in Zweierschritten hoch.
    Nicht elegant, aber verlaesslich und ohne zusaetzliche Abhaengigkeit."""
    s = (spec or "").strip().lower()
    if s in ("mute", "stumm", "lautlos", "ton aus", "aus"):
        _tap(VK["volumemute"])
        return {"ok": True, "out": "Stumm geschaltet (nochmal fuer an)"}
    m = re.search(r"(\d{1,3})", s)
    if m and not s.startswith(("up", "down", "lauter", "leiser")):
        ziel = max(0, min(int(m.group(1)), 100))
        _tap(VK["volumedown"], 50)
        _tap(VK["volumeup"], round(ziel / 2))
        return {"ok": True, "out": f"Lautstaerke auf etwa {ziel}%"}
    schritte = int(m.group(1)) if m else 4
    schritte = max(1, min(schritte, 50))
    if s.startswith(("up", "lauter", "hoch")):
        _tap(VK["volumeup"], schritte)
        return {"ok": True, "out": f"Lauter ({schritte} Schritte)"}
    if s.startswith(("down", "leiser", "runter")):
        _tap(VK["volumedown"], schritte)
        return {"ok": True, "out": f"Leiser ({schritte} Schritte)"}
    return {"ok": False, "out": "Geht: lauter, leiser, stumm, oder eine Zahl 0-100"}


_MEDIA = {
    "play": "mediaplay", "pause": "mediaplay", "playpause": "mediaplay",
    "start": "mediaplay", "stopp": "mediastop", "stop": "mediastop",
    "next": "medianext", "weiter": "medianext", "naechster": "medianext",
    "skip": "medianext", "prev": "mediaprev", "zurueck": "mediaprev",
    "vorheriger": "mediaprev", "back": "mediaprev",
}


def media(spec: str) -> dict:
    s = (spec or "").strip().lower()
    key = _MEDIA.get(s)
    if not key:
        return {"ok": False, "out": "Geht: play, pause, stop, next, zurueck"}
    _tap(VK[key])
    return {"ok": True, "out": f"Medientaste: {s}"}


# ===========================================================================
# === Zwischenablage ========================================================
# ===========================================================================
def clipboard_read() -> dict:
    """Liest die Zwischenablage — aber nicht, wenn gerade ein Passwort-
    oder Bankfenster vorne ist. Genau dann liegt naemlich mit grosser
    Wahrscheinlichkeit ein kopiertes Passwort drin. Was durchkommt, laeuft
    trotzdem noch durch redact()."""
    blocked = guard("das")
    if blocked:
        return {"ok": False, "blocked": True,
                "out": "Nein — da ist gerade ein Passwort- oder Bankfenster "
                       "vorne, in der Ablage liegt vermutlich genau das."}
    res = pc_control.run_powershell("Get-Clipboard -Raw", timeout=15)
    if not res["ok"]:
        return res
    text = (res["out"] or "").strip()
    if not text or text == "(keine Ausgabe)":
        return {"ok": True, "out": "Ablage ist leer."}
    if len(text) > 2000:
        text = text[:2000] + " … (gekuerzt)"
    return {"ok": True, "out": pc_control.redact(text)}


def clipboard_write(text: str) -> dict:
    if not text:
        return {"ok": False, "out": "Was soll rein?"}
    res = pc_control.run_powershell(
        f"Set-Clipboard -Value {pc_control._ps_quote(text)}", timeout=15)
    if res["ok"]:
        return {"ok": True, "out": f"In der Ablage ({len(text)} Zeichen)"}
    return res


# ===========================================================================
# === Selbsttest ============================================================
# ===========================================================================
def self_check() -> list[str]:
    """Prueft, was sich ohne Nebenwirkung pruefen laesst: Strukturgroessen,
    Tastennamen, Fenstersuche, und dass der Waechter wirklich greift."""
    fehler = []

    erwartet = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
    if ctypes.sizeof(INPUT) != erwartet:
        fehler.append(f"INPUT ist {ctypes.sizeof(INPUT)} Bytes, erwartet {erwartet}")

    for name in ("enter", "strg", "f5", "entf", "hoch", "win", "volumeup"):
        if _vk_for(name) is None:
            fehler.append(f"Taste nicht aufgeloest: {name}")
    if _vk_for("a") is None:
        fehler.append("Buchstabe 'a' nicht aufgeloest")
    if _vk_for("gibtsnicht") is not None:
        fehler.append("Unsinnstaste wurde aufgeloest")

    w, h = screen_size()
    if w < 640 or h < 480:
        fehler.append(f"Bildschirmgroesse unplausibel: {w}x{h}")

    wins = list_windows()
    if not wins["ok"] or wins["count"] < 1:
        fehler.append("keine Fenster gefunden")

    # Der Waechter muss unabhaengig vom echten Fokus richtig urteilen.
    for titel, erwartet_v in (("KeePassXC", pc_control.DENY),
                              ("Sparkasse Online-Banking", pc_control.DENY),
                              ("Windows-Sicherheit", pc_control.DENY),
                              ("Visual Studio Code", pc_control.ALLOW)):
        got, _ = pc_control.window_verdict(titel)
        if got != erwartet_v:
            fehler.append(f"Fensterurteil {titel!r}: {got}, erwartet {erwartet_v}")

    if pc_control.mask_title("Bitwarden") != "(geschuetztes Fenster)":
        fehler.append("mask_title verraet einen gesperrten Titel")

    for url, erwartet_v in (("https://banking.dkb.de/konto", pc_control.DENY),
                            ("https://github.com/login", pc_control.DENY),
                            ("https://www.twitch.tv/lockelockhorst",
                             pc_control.ALLOW)):
        got, _ = pc_control.url_verdict(url)
        if got != erwartet_v:
            fehler.append(f"Adressurteil {url!r}: {got}, erwartet {erwartet_v}")
    if "dkb.de" not in pc_control.mask_url("https://banking.dkb.de/konto/geheim"):
        fehler.append("mask_url nennt den Host nicht")
    if "geheim" in pc_control.mask_url("https://banking.dkb.de/konto/geheim"):
        fehler.append("mask_url verraet den Pfad einer gesperrten Adresse")

    for res, label in ((press_keys("gibtsnicht"), "unbekannte Taste"),
                       (click("hochkant"), "unbekannte Maustaste"),
                       (scroll("diagonal"), "unbekannte Richtung"),
                       (type_text(""), "leerer Text"),
                       (media("remix"), "unbekannter Medienbefehl")):
        if res.get("ok"):
            fehler.append(f"{label} wurde akzeptiert")

    return fehler


if __name__ == "__main__":
    probleme = self_check()
    if not probleme:
        print("Desktop-Selbsttest: alles in Ordnung.")
    else:
        print(f"Desktop-Selbsttest: {len(probleme)} Problem(e):")
        for p in probleme:
            print("  -", p)
    print()
    win = active_window()
    print(f"Aktives Fenster: {win['safe_title']!r} -> {win['verdict']}")
    print(f"Bildschirm: {screen_size()[0]}x{screen_size()[1]}, "
          f"Cursor: {cursor_position()}")
    print(f"Sichtbare Fenster: {list_windows()['count']}")
