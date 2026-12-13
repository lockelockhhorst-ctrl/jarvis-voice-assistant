"""
Murdock Dunkin — Bedienelemente sehen statt Pixel raten
=======================================================

pc_desktop.py kann klicken, aber nur auf Koordinaten. Per Sprache ist das
wertlos: "klick bei 1200,400" kann niemand sagen, und Murdock kann es nicht
wissen. Windows UI Automation liefert stattdessen den Baum der Bedien-
elemente eines Fensters mit Namen, Typ und Position — aus "klick bei
1200,400" wird "klick auf Speichern".

Drei Dinge haengen daran:

  1. Elemente auflisten und benannt anklicken.
  2. Die Sperre dichter machen. Der Fenster-Waechter kennt nur Titel, und
     ein Online-Banking in einem Tab namens "Startseite" rutscht durch.
     Hier kommt die Adressleiste des Browsers dazu, die UIA auch dann
     liefert, wenn der Titel nichts verraet.
  3. Zurueklesen, was in einem Feld steht. Murdock tippt sonst blind.

Braucht comtypes. Ohne das Paket meldet sich das Modul sauber ab, statt
den Server zu zerlegen — pc_desktop bleibt dann auf Koordinaten beschraenkt
und der Waechter auf Fenstertitel.
"""

from __future__ import annotations

import re
import threading
import time

import pc_control

# --- UIA-Konstanten, die wir brauchen -------------------------------------
TreeScope_Descendants = 4
UIA_ControlTypePropertyId = 30003
UIA_ValueValuePropertyId = 30045
UIA_NamePropertyId = 30005
UIA_IsEnabledPropertyId = 30010

CT = {
    50000: "Button", 50001: "Kalender", 50002: "Haken", 50003: "Auswahl",
    50004: "Textfeld", 50005: "Link", 50006: "Bild", 50007: "Listeneintrag",
    50008: "Liste", 50009: "Menue", 50010: "Menueleiste", 50011: "Menuepunkt",
    50012: "Fortschritt", 50013: "Radio", 50014: "Scrollbalken",
    50015: "Schieber", 50016: "Drehfeld", 50017: "Statusleiste",
    50018: "Schalter", 50019: "Tabs", 50020: "Tab", 50021: "Text",
    50022: "Werkzeugleiste", 50023: "Hinweis", 50024: "Baum",
    50025: "Baumeintrag", 50026: "Eigen", 50027: "Gruppe", 50028: "Trenner",
    50029: "Umbruch", 50030: "Bereich", 50031: "Fenster", 50032: "Fenster",
    50033: "Titel", 50034: "Tabelle",
}
# Was man ueberhaupt bedienen kann — alles andere ist Deko und wuerde die
# Liste zumuellen.
BEDIENBAR = {50000, 50002, 50003, 50004, 50005, 50007, 50011, 50013,
             50015, 50016, 50018, 50020, 50024, 50025}

_uia = None
_mod = None
_fehler: str | None = None
_lock = threading.Lock()


def verfuegbar() -> bool:
    return _init() is not None


def _init():
    """COM einmal pro Prozess hochfahren. comtypes kuemmert sich um
    CoInitialize; der Lock verhindert, dass zwei Threads gleichzeitig die
    Typbibliothek erzeugen."""
    global _uia, _mod, _fehler
    if _uia is not None or _fehler is not None:
        return _uia
    with _lock:
        if _uia is not None or _fehler is not None:
            return _uia
        try:
            import comtypes.client as cc
            _mod = cc.GetModule("UIAutomationCore.dll")
            _uia = cc.CreateObject(
                "{ff48dba4-60ef-4201-aa87-54103eef594e}",
                interface=_mod.IUIAutomation)
        except Exception as e:
            _fehler = f"UI Automation nicht verfuegbar: {e}"
            _uia = None
    return _uia


def fehlertext() -> str:
    return _fehler or ""


# ===========================================================================
# === Elemente lesen ========================================================
# ===========================================================================
def _element_fuer_fenster(hwnd):
    uia = _init()
    if not uia or not hwnd:
        return None
    try:
        return uia.ElementFromHandle(hwnd)
    except Exception:
        return None


def _wert(el) -> str:
    for pid in (UIA_ValueValuePropertyId,):
        try:
            v = el.GetCurrentPropertyValue(pid)
            if isinstance(v, str) and v:
                return v
        except Exception:
            pass
    return ""


def _rect(el) -> tuple[int, int, int, int] | None:
    try:
        r = el.CurrentBoundingRectangle
        return (int(r.left), int(r.top), int(r.right), int(r.bottom))
    except Exception:
        return None


def _sammeln(wurzel, limit: int = 60) -> list[dict]:
    """Bedienbare Elemente unterhalb von wurzel. Ein FindAll ueber alle
    Typen waere bei einem Browser quaelend langsam, deshalb wird pro Typ
    gesucht und frueh abgebrochen."""
    uia = _init()
    if not uia or wurzel is None:
        return []
    raus: list[dict] = []
    gesehen = set()
    for ct in sorted(BEDIENBAR):
        if len(raus) >= limit:
            break
        try:
            cond = uia.CreatePropertyCondition(UIA_ControlTypePropertyId, ct)
            treffer = wurzel.FindAll(TreeScope_Descendants, cond)
        except Exception:
            continue
        for i in range(min(treffer.Length, limit)):
            if len(raus) >= limit:
                break
            try:
                el = treffer.GetElement(i)
                name = (el.CurrentName or "").strip()
                if not name:
                    continue
                rect = _rect(el)
                schluessel = (name.lower(), ct)
                if schluessel in gesehen:
                    continue
                gesehen.add(schluessel)
                wert = _wert(el)
                # Jedes Element einzeln beurteilen. Ein harmlos betiteltes
                # Fenster kann sehr wohl einen Tab "Online-Banking" haben.
                urteil, grund = pc_control.text_verdict(name)
                if urteil == pc_control.ALLOW and wert:
                    urteil, grund = pc_control.text_verdict(wert)
                raus.append({
                    "name": name,
                    "typ": CT.get(ct, str(ct)),
                    "rect": rect,
                    "wert": wert,
                    "aktiv": bool(el.CurrentIsEnabled),
                    "gesperrt": urteil != pc_control.ALLOW,
                    "grund": grund if urteil != pc_control.ALLOW else "",
                    "_el": el,
                })
            except Exception:
                continue
    return raus


def fenster_urteil(hwnd) -> tuple[str, str]:
    """Titel UND Adresse pruefen — dasselbe Urteil, das pc_desktop vor jeder
    Eingabe faellt. Muss hier noch einmal stehen, weil elements() auch fuer
    ein Fenster aufgerufen wird, das gerade nicht vorne ist."""
    import pc_desktop
    titel = pc_desktop._title_of(hwnd)
    verdict, grund = pc_control.window_verdict(titel)
    if verdict != pc_control.ALLOW:
        return (verdict, grund)
    url = browser_url(hwnd)
    if url:
        return pc_control.url_verdict(url)
    return (pc_control.ALLOW, "unkritisch")


def elements(hwnd=None, limit: int = 40) -> dict:
    """Bedienelemente des Fensters. Ohne hwnd: das aktive Fenster."""
    uia = _init()
    if not uia:
        return {"ok": False, "out": fehlertext()}
    import pc_desktop
    if hwnd is None:
        hwnd = pc_desktop.user32.GetForegroundWindow()
    titel = pc_desktop._title_of(hwnd)
    verdict, grund = fenster_urteil(hwnd)
    if verdict != pc_control.ALLOW:
        return {"ok": False, "blocked": True,
                "out": f"Nein — {grund}. Da schaue ich nicht rein."}
    wurzel = _element_fuer_fenster(hwnd)
    if wurzel is None:
        return {"ok": False, "out": "Fenster liefert keinen Elementbaum."}
    gefunden = _sammeln(wurzel, limit=limit)
    if not gefunden:
        return {"ok": True, "out": "Keine benannten Bedienelemente gefunden.",
                "items": []}
    zeilen = []
    for e in gefunden:
        if e["gesperrt"]:
            zeilen.append(f"  {e['typ']}: (geschuetzter Inhalt)")
            continue
        zusatz = f" = {e['wert'][:40]}" if e["wert"] else ""
        aus = "" if e["aktiv"] else " (ausgegraut)"
        zeilen.append(f"  {e['typ']}: {e['name'][:60]}{zusatz}{aus}")
    return {"ok": True, "items": gefunden,
            "out": f"In \"{titel[:50]}\":\n" + "\n".join(zeilen)}


def _passt(name: str, suche: str) -> int:
    """Wie gut passt ein Elementname? Hoeher ist besser, 0 ist daneben."""
    n, s = name.lower().strip(), suche.lower().strip()
    if not s:
        return 0
    if n == s:
        return 100
    if n.replace("&", "") == s:
        return 95
    if n.startswith(s):
        return 80
    if s in n:
        return 60
    # Jedes Wort der Suche kommt vor — faengt "speichern unter" bei
    # "Unter Namen speichern".
    woerter = [w for w in re.split(r"\s+", s) if w]
    if woerter and all(w in n for w in woerter):
        return 40
    return 0


def find_element(suche: str, hwnd=None) -> tuple[dict | None, list[dict], dict]:
    """Returns (Treffer, alle Kandidaten, Rohergebnis). Das Rohergebnis
    muss mitgereicht werden: steckt darin eine Absage des Waechters, darf
    der Aufrufer nicht "nicht gefunden" melden, sondern muss die Absage
    durchreichen."""
    res = elements(hwnd, limit=120)
    if not res.get("ok"):
        return (None, [], res)
    kandidaten = res.get("items", [])
    bewertet = [(_passt(e["name"], suche), e) for e in kandidaten]
    bewertet = [(p, e) for p, e in bewertet
                if p > 0 and e["aktiv"] and not e["gesperrt"]]
    if not bewertet:
        return (None, kandidaten, res)
    bewertet.sort(key=lambda x: -x[0])
    return (bewertet[0][1], kandidaten, res)


def click_element(suche: str, hwnd=None) -> dict:
    """Klickt das Element mit diesem Namen. Der Klick geht durch
    pc_desktop.click und damit durch denselben Waechter wie jeder andere."""
    if not _init():
        return {"ok": False, "out": fehlertext()}
    import pc_desktop
    treffer, alle, roh = find_element(suche, hwnd)
    if roh.get("blocked"):
        return roh
    if not treffer:
        namen = ", ".join(e["name"][:25] for e in alle[:8])
        return {"ok": False,
                "out": f"Kein bedienbares Element \"{suche}\" gefunden."
                       + (f" Da waere: {namen}" if namen else "")}
    rect = treffer["rect"]
    if rect and rect[2] > rect[0] and rect[3] > rect[1]:
        cx, cy = (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2
        bw, bh = pc_desktop.screen_size()
        if 0 <= cx < bw and 0 <= cy < bh:
            res = pc_desktop.click("left", cx, cy)
            if res.get("ok"):
                res["out"] = f"Geklickt: {treffer['typ']} \"{treffer['name'][:40]}\""
            return res
    # Nicht sichtbar oder ausserhalb des Schirms: ueber das Invoke-Muster.
    blocked = pc_desktop.guard("das")
    if blocked:
        return blocked
    try:
        muster = treffer["_el"].GetCurrentPattern(10000)  # InvokePattern
        if muster:
            muster.QueryInterface(_mod.IUIAutomationInvokePattern).Invoke()
            return {"ok": True,
                    "out": f"Ausgeloest: {treffer['typ']} \"{treffer['name'][:40]}\""}
    except Exception as e:
        return {"ok": False, "out": f"Element nicht ausloesbar: {e}"}
    return {"ok": False, "out": "Element ist nicht sichtbar und nicht ausloesbar."}


def read_focused() -> dict:
    """Was steht im Feld, in dem der Cursor gerade sitzt? Damit kann
    Murdock nachsehen, ob sein Diktat angekommen ist."""
    uia = _init()
    if not uia:
        return {"ok": False, "out": fehlertext()}
    import pc_desktop
    blocked = pc_desktop.guard("das")
    if blocked:
        return blocked
    try:
        el = uia.GetFocusedElement()
    except Exception as e:
        return {"ok": False, "out": f"Kein Fokus lesbar: {e}"}
    if el is None:
        return {"ok": False, "out": "Nichts hat gerade den Fokus."}
    name = (el.CurrentName or "").strip()
    wert = _wert(el)
    typ = CT.get(el.CurrentControlType, "Element")
    for probe in (name, wert):
        urteil, grund = pc_control.text_verdict(probe)
        if urteil != pc_control.ALLOW:
            return {"ok": False, "blocked": True,
                    "out": f"Nein — das Feld {grund}. Da lese ich nicht mit."}
    if not wert:
        return {"ok": True, "out": f"{typ} \"{name[:40]}\" ist leer."}
    return {"ok": True, "out": pc_control.redact(
        f"{typ} \"{name[:40]}\": {wert[:600]}")}


def read_element(suche: str, hwnd=None) -> dict:
    if not _init():
        return {"ok": False, "out": fehlertext()}
    treffer, alle, roh = find_element(suche, hwnd)
    if roh.get("blocked"):
        return roh
    if not treffer:
        return {"ok": False, "out": f"Kein Element \"{suche}\" gefunden."}
    wert = treffer["wert"]
    if not wert:
        return {"ok": True,
                "out": f"{treffer['typ']} \"{treffer['name'][:40]}\" hat keinen Inhalt."}
    return {"ok": True, "out": pc_control.redact(
        f"{treffer['name'][:40]}: {wert[:600]}")}


# ===========================================================================
# === Adressleiste — damit die Sperre auch Tabs sieht =======================
# ===========================================================================
_BROWSER_KLASSEN = ("Chrome_WidgetWin_1", "MozillaWindowClass",
                    "ApplicationFrameWindow", "Chrome_WidgetWin_0")
_ADRESSLEISTE = re.compile(
    r"adress|address|url|suchleiste|search bar|standortleiste", re.IGNORECASE)

_url_cache: dict = {"hwnd": None, "ts": 0.0, "url": ""}


def _klasse(hwnd) -> str:
    import ctypes
    import pc_desktop
    buf = ctypes.create_unicode_buffer(256)
    pc_desktop.user32.GetClassNameW(hwnd, buf, 256)
    return buf.value or ""


def browser_url(hwnd=None, max_alter: float = 1.5) -> str:
    """Adresse des Browserfensters, oder "" wenn es keins ist.

    Wird vor jeder Eingabe aufgerufen, deshalb ein kurzer Cache: der
    UIA-Durchlauf kostet sonst bei jedem Tastendruck Zeit."""
    uia = _init()
    if not uia:
        return ""
    import pc_desktop
    if hwnd is None:
        hwnd = pc_desktop.user32.GetForegroundWindow()
    jetzt = time.time()
    if (_url_cache["hwnd"] == hwnd
            and jetzt - _url_cache["ts"] < max_alter):
        return _url_cache["url"]
    url = ""
    try:
        if _klasse(hwnd) in _BROWSER_KLASSEN:
            wurzel = _element_fuer_fenster(hwnd)
            if wurzel is not None:
                cond = uia.CreatePropertyCondition(
                    UIA_ControlTypePropertyId, 50004)  # Textfeld
                treffer = wurzel.FindAll(TreeScope_Descendants, cond)
                for i in range(min(treffer.Length, 6)):
                    el = treffer.GetElement(i)
                    name = el.CurrentName or ""
                    if _ADRESSLEISTE.search(name):
                        url = _wert(el)
                        break
    except Exception:
        url = ""
    _url_cache.update({"hwnd": hwnd, "ts": jetzt, "url": url})
    return url


# ===========================================================================
# === Selbsttest ============================================================
# ===========================================================================
def self_check() -> list[str]:
    fehler = []
    if not verfuegbar():
        return [f"UI Automation laeuft nicht: {fehlertext()}"]

    import pc_desktop
    hwnd = pc_desktop.user32.GetForegroundWindow()
    res = elements(hwnd, limit=10)
    if not res.get("ok") and not res.get("blocked"):
        fehler.append(f"elements() scheitert: {res.get('out')}")

    if _passt("Speichern", "speichern") != 100:
        fehler.append("_passt: exakte Gleichheit nicht erkannt")
    if _passt("&Speichern", "speichern") < 90:
        fehler.append("_passt: Mnemonic-& nicht ignoriert")
    if _passt("Speichern unter", "speichern") < 60:
        fehler.append("_passt: Praefix nicht erkannt")
    if _passt("Unter Namen speichern", "speichern namen") < 40:
        fehler.append("_passt: Wortmenge nicht erkannt")
    if _passt("Abbrechen", "speichern") != 0:
        fehler.append("_passt: Fehltreffer akzeptiert")
    if _passt("Abbrechen", "") != 0:
        fehler.append("_passt: leere Suche akzeptiert")

    res = click_element("gibtsganzsicherniemals")
    if res.get("ok"):
        fehler.append("Klick auf nicht vorhandenes Element akzeptiert")

    # Elementweise Pruefung — der Fall, der beim Testen aufgefallen ist.
    for text, soll_gesperrt in (
            ("Melden Sie sich im Online-Banking an", True),
            ("KeePass - Datenbank", True),
            ("Kontoauszug_2026.pdf", True),
            ("https://banking.dkb.de/konto", True),
            ("altv.toml", False),
            ("Speichern", False),
            ("CitizenFX.ini", False)):
        urteil, _ = pc_control.text_verdict(text)
        ist = urteil != pc_control.ALLOW
        if ist != soll_gesperrt:
            fehler.append(f"text_verdict({text[:34]!r}): gesperrt={ist}, "
                          f"erwartet {soll_gesperrt}")
    if pc_control.mask_element("Online-Banking Login") != "(geschuetzter Inhalt)":
        fehler.append("mask_element verraet einen gesperrten Namen")
    if pc_control.mask_element("altv.toml") != "altv.toml":
        fehler.append("mask_element maskiert einen harmlosen Namen")

    return fehler


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    probleme = self_check()
    if not probleme:
        print("UI-Selbsttest: alles in Ordnung.")
    else:
        print(f"UI-Selbsttest: {len(probleme)} Problem(e):")
        for p in probleme:
            print("  -", p)
    print()
    import pc_desktop
    hwnd = pc_desktop.user32.GetForegroundWindow()
    print("Aktives Fenster:", pc_desktop._title_of(hwnd)[:60])
    print("Adresse:", browser_url(hwnd) or "(kein Browser)")
    print()
    print(elements(hwnd, limit=12)["out"][:1200])
