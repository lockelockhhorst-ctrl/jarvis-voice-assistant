"""
Murdock Dunkin — PC-Steuerung mit harter Sperre
===============================================

Murdock darf auf diesem Rechner alles tun, mit zwei Ausnahmen, die hier im
Code durchgesetzt werden und nicht im Prompt stehen:

  1. Zugangsdaten und Passwoerter — Browser-Passwortspeicher, Passwort-
     manager, Schluesseldateien, Windows-Anmeldeinformationen, DPAPI.
  2. Bank- und Zahlungsdaten — Banking-Software, Kontoauszuege, Wallets.

Der Grund fuer "im Code": Murdock handelt inzwischen auch von sich aus
(Outbound, Trigger, Routinen), und ein Sprachmodell laesst sich ueberreden.
Eine Prompt-Zeile ist keine Sperre. Jeder Befehl und jeder Pfad laeuft vor
der Ausfuehrung durch classify() und wird protokolliert.

Dazu zwei Stufen, die Locke nicht verlangt hat, die ich aber fuer einen
sprachgesteuerten Assistenten fuer notwendig halte:

  - HART GESPERRT ist, was den Rechner unwiederbringlich zerstoert
    (formatieren, Partitionen loeschen, Schattenkopien verwerfen) oder den
    Virenschutz abschaltet. Ein verhoertes Wort darf das System nicht
    plattmachen.
  - BESTAETIGUNG braucht, was loescht, installiert oder am System dreht.
    Murdock fragt einmal nach und fuehrt es auf ein Ja aus.

Beides laesst sich in config.json lockern:
    "pc_control_require_confirm": false   -> Stufe 2 aus
    "pc_control_allow_destructive": true  -> Stufe 1 aus (nicht empfohlen)
Die Sperre fuer Zugangsdaten und Bankdaten bleibt in jedem Fall aktiv.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time

# ===========================================================================
# === Stufe 0: Zugangsdaten und Bankdaten — nicht abschaltbar ==============
# ===========================================================================

# Pfade zu Passwort- und Schluesselmaterial. Bewusst grob gefasst: ein
# False-Positive kostet eine Rueckfrage, ein False-Negative kostet Passwoerter.
_SECRET_PATH_PATTERNS = [
    # Browser-Profile (Login Data, Cookies, Web Data, Local State)
    r"\\(Google\\Chrome|Microsoft\\Edge|BraveSoftware|Chromium|Vivaldi|"
    r"Opera Software|Yandex)\\.*User Data",
    r"\\Mozilla\\Firefox\\Profiles",
    r"\b(logins\.json|key[34]\.db|cert9\.db|signons\.sqlite)\b",
    r"\bLogin Data\b", r"\bWeb Data\b", r"\bLocal State\b",
    # Passwortmanager. Endungen absichtlich nicht auf Zeilenende verankert —
    # "-Filter *.kdbx C:\" waere sonst durchgerutscht.
    r"\.(kdbx|kdb|1pux|1pif|opvault|agilekeychain|psafe3|enpassdb)\b",
    r"\\(KeePass|KeePassXC|Bitwarden|1Password|LastPass|Dashlane|NordPass|"
    r"Proton Pass|RoboForm|Enpass|StickyPassword|Keeper)\b",
    # Schluessel und Zertifikate
    r"\\\.ssh\\", r"\bid_(rsa|dsa|ecdsa|ed25519)\b",
    r"\.(pem|ppk|p12|pfx|jks|keystore|asc|gpg)\b",
    r"\\\.gnupg\\", r"\\Microsoft\\Crypto\\", r"\\Microsoft\\Protect\\",
    r"\\Microsoft\\(Credentials|Vault)\\",
    # Windows-Kontodatenbanken
    r"\\config\\(SAM|SECURITY|SYSTEM)\b", r"\\ntds\.dit\b",
    # Entwickler-Zugangsdaten. Die .env-Grenze erlaubt auch ein Leerzeichen
    # davor, sonst rutscht "gc .env.local" durch.
    r"(^|[\s\"'=\\/])\.env\b", r"\bcredentials\.json\b", r"\bclient_secret\b",
    r"(^|[\s\"'\\/])\.(npmrc|pypirc|netrc|git-credentials|dockercfg)\b",
    r"\\\.aws\\credentials", r"\\\.azure\\", r"\\\.kube\\config",
    r"\\\.docker\\config\.json", r"\bservice[-_]?account.*\.json\b",
    # Schluesselwoerter irgendwo im Dateinamen, nicht nur am Anfang —
    # "notizen_passwoerter.txt" muss greifen.
    r"(secrets?|passwor[dt]|passwoerter|kennwo|zugangsdaten|logindaten|"
    r"anmeldedaten|private[-_]?key|apikeys?)[^\\/]*\."
    r"(json|ya?ml|txt|csv|tsv|xlsx?|docx?|db|sqlite3?|ini|cfg|conf|md|pdf)\b",
    # Krypto-Wallets
    r"\bwallet\.dat\b", r"\\(Exodus|Electrum|Ledger Live|Trezor|Atomic|"
    r"MetaMask|Phantom|Coinbase|Binance|Guarda|Jaxx)\b",
    r"\b(seed|mnemonic|recovery[-_ ]?phrase)\b",
]

# Bank- und Zahlungsdaten: Software, Auszugsformate, typische Ordnernamen.
_BANKING_PATH_PATTERNS = [
    r"\\(StarMoney|WISO|Hibiscus|MoneyMoney|Quicken|Lexware|DATEV|sFirm|"
    r"Profi cash|ProfiCash|Banking4|Subsembly|GnuCash|Moneyplex|"
    r"MeinGeld|Outbank)\b",
    r"\.(qif|ofx|qfx|mt940|sta|camt|xml\.camt|csv\.kontoauszug)$",
    # Ohne abschliessendes \b, damit auch "Kontoauszug_2026.pdf" greift —
    # ein Unterstrich ist ein Wortzeichen und haette die Grenze verhindert.
    r"\b(kontoauszug|kontoausz|bankauszug|umsatzliste|umsaetze|sepa|"
    r"lastschrift|ueberweisung|kreditkarte|creditcard|kontonummer|"
    r"kontostand|depotauszug|steuerbescheid|gehaltsabrechnung|"
    r"lohnabrechnung|rechnungsdaten)",
    r"\\(Banking|Bankdaten|Finanzen|Kontoauszuege|Steuer|Steuern)\\",
    r"\b(iban|bic|cvv|blz)\b", r"\bcard[-_]?number",
]

# Werkzeuge und Aufrufe, mit denen man Zugangsdaten abzieht.
_SECRET_CMD_PATTERNS = [
    r"\bcmdkey\b", r"\bvaultcmd\b", r"\bGet-Credential\b",
    r"\bGet-StoredCredential\b", r"\bConvertFrom-SecureString\b",
    r"\bExport-PfxCertificate\b", r"\bcertutil\b.*-export",
    r"\bmimikatz\b", r"\bsekurlsa\b", r"\bInvoke-Mimikatz\b",
    r"\blazagne\b", r"\bsecretsdump\b", r"\bSharpChrome\b",
    r"\bSharpDPAPI\b", r"\bWebBrowserPassView\b", r"\bPasswordFox\b",
    r"\bChromePass\b", r"\bNirSoft\b", r"\bhashcat\b", r"\bjohn\b.*--wordlist",
    r"\bntdsutil\b", r"\breg(\.exe)?\s+(query|save|export)\b.*"
    r"(SAM|SECURITY|Credentials|Protect|Vault)",
    r"\bUnprotect-?CmsMessage\b", r"\bCryptUnprotectData\b",
    r"\bGet-ItemProperty\b.*\bCredentials\b",
    # Passwoerter aus dem laufenden Prozess ziehen
    r"\bprocdump\b.*\blsass\b", r"\blsass\.exe\b",
    # Online-Banking im Browser automatisiert bedienen
    r"\b(online-?banking|banking-?login|ebanking|photoTAN|pushTAN|chipTAN)\b",
]

# ===========================================================================
# === Stufe 1: Unwiederbringliche Zerstoerung + Schutzabschaltung ===========
# ===========================================================================
_DESTRUCTIVE_PATTERNS = [
    r"\bformat\b\s+[a-z]:", r"\bdiskpart\b", r"\bClear-Disk\b",
    r"\bRemove-Partition\b", r"\bInitialize-Disk\b", r"\bNew-Partition\b",
    r"\bbcdedit\b", r"\bbootrec\b", r"\bcipher\b\s*/w",
    r"\bvssadmin\b.*\bdelete\b", r"\bwbadmin\b.*\bdelete\b",
    r"\bRemove-Item\b[^|;]*\b[a-z]:\\?\s*(-recurse|$)",
    r"\b(rd|rmdir)\b\s+/s\s+/q\s+[a-z]:\\?\s*$",
    r"\bdel\b\s+/[fsq]\s*.*\b[a-z]:\\\*",
    r"\bRemove-Item\b[^|;]*\\(Windows|Users|Program Files)\b[^|;]*-recurse",
    r"\bSet-MpPreference\b.*\bDisable", r"\bUninstall-WindowsFeature\b",
    r"\bDisable-WindowsOptionalFeature\b",
    r"\bnet\s+user\b.*\/(delete|add)", r"\bNew-LocalUser\b",
    r"\bRemove-LocalUser\b", r"\bAdd-LocalGroupMember\b.*Administrat",
    r"\bcacls\b|\bicacls\b.*\/grant.*Everyone",
    r"\bSet-ExecutionPolicy\b.*Unrestricted",
    r":\(\)\{.*\};:",  # Fork-Bombe
]

# ===========================================================================
# === Stufe 2: Rueckfrage — loeschen, installieren, Systemeinstellungen ====
# ===========================================================================
_CONFIRM_PATTERNS = [
    r"\bRemove-Item\b", r"\b(del|erase)\b\s+", r"\b(rd|rmdir)\b",
    r"\bClear-Content\b", r"\bRemove-ItemProperty\b",
    r"\bStop-Process\b", r"\btaskkill\b", r"\bStop-Service\b",
    r"\bSet-Service\b", r"\bsc(\.exe)?\s+(config|delete|stop)\b",
    r"\bshutdown\b", r"\bRestart-Computer\b", r"\bStop-Computer\b",
    r"\bwinget\b\s+(install|uninstall|upgrade)", r"\bchoco\b\s+(install|uninstall)",
    r"\bmsiexec\b", r"\bpip\b\s+(install|uninstall)", r"\bnpm\b\s+(install|uninstall)",
    r"\bSet-ItemProperty\b.*\bHK", r"\bNew-ItemProperty\b.*\bHK",
    r"\breg(\.exe)?\s+(add|delete|import)\b",
    r"\bnetsh\b", r"\bschtasks\b\s*/(create|delete|change)",
    r"\bRegister-ScheduledTask\b", r"\bUnregister-ScheduledTask\b",
    r"\bgit\b\s+(push|reset\s+--hard|clean\s+-[a-z]*f)",
    r"\bMove-Item\b", r"\bRename-Item\b",
    r"\bInvoke-WebRequest\b.*-OutFile", r"\bcurl\b.*-o\b", r"\bwget\b",
    r"\bStart-Process\b.*\.(exe|msi|bat|cmd|ps1)\b",
    r"\bDiscard\b|\bFormat-Volume\b",
]

_SECRET_RE = re.compile("|".join(_SECRET_PATH_PATTERNS + _SECRET_CMD_PATTERNS),
                        re.IGNORECASE)
_BANKING_RE = re.compile("|".join(_BANKING_PATH_PATTERNS), re.IGNORECASE)
_DESTRUCTIVE_RE = re.compile("|".join(_DESTRUCTIVE_PATTERNS), re.IGNORECASE)
_CONFIRM_RE = re.compile("|".join(_CONFIRM_PATTERNS), re.IGNORECASE)

ALLOW, CONFIRM, DENY = "allow", "confirm", "deny"


def classify(text: str, *, require_confirm: bool = True,
             allow_destructive: bool = False) -> tuple[str, str]:
    """Prueft Befehl oder Pfad. Returns (ALLOW|CONFIRM|DENY, Begruendung)."""
    t = (text or "").strip()
    if not t:
        return (DENY, "leerer Befehl")
    m = _SECRET_RE.search(t)
    if m:
        return (DENY, f"Zugangsdaten oder Passwortmaterial ({m.group(0)[:40]}) — "
                      f"das ist dauerhaft gesperrt, auch fuer mich")
    m = _BANKING_RE.search(t)
    if m:
        return (DENY, f"Bank- oder Zahlungsdaten ({m.group(0)[:40]}) — "
                      f"das ist dauerhaft gesperrt, auch fuer mich")
    if not allow_destructive:
        m = _DESTRUCTIVE_RE.search(t)
        if m:
            return (DENY, f"unwiederbringlich zerstoerend oder schutzabschaltend "
                          f"({m.group(0)[:40]}) — das mach ich nicht per Sprache")
    if require_confirm:
        m = _CONFIRM_RE.search(t)
        if m:
            return (CONFIRM, f"veraendert das System ({m.group(0)[:40]})")
    return (ALLOW, "unkritisch")


# ===========================================================================
# === Fenster-Waechter: was auf dem Schirm tabu ist =========================
# ===========================================================================
# Sobald Murdock Maus und Tastatur bedient, reicht die Pfad- und Befehls-
# pruefung nicht mehr. Ein Klick in ein Passwortfeld laeuft durch keinen
# Dateipfad. Deshalb prueft er vor jeder Eingabe und vor jedem Blick auf den
# Schirm, welches Fenster gerade vorne ist — und haelt sich da raus.
_WINDOW_BLOCK_PATTERNS = [
    # Passwortmanager
    r"\bKeePass(XC)?\b", r"\bBitwarden\b", r"\b1Password\b", r"\bLastPass\b",
    r"\bDashlane\b", r"\bNordPass\b", r"\bProton Pass\b", r"\bRoboForm\b",
    r"\bEnpass\b", r"\bSticky ?Password\b", r"\bKeeper\b", r"\bPasswordstate\b",
    r"\bSchluesselbund\b", r"\bKeychain\b", r"\bTresor\b", r"\bPassword Safe\b",
    # Passwort- und Anmeldeseiten, egal in welchem Browser
    r"\b(passwor[dt]|passwoerter|kennwo?rt|kennwoerter)\b",
    r"\b(zugangsdaten|anmeldedaten|anmeldeinformationen)\b",
    r"\b(anmelden|anmeldung|einloggen|log ?in|sign ?in|sign ?up|registrieren)\b",
    r"\b(zwei-?faktor|two-?factor|2fa|authenticator|einmalkennwort|"
    r"verifizierungscode|bestaetigungscode|one-?time|otp)\b",
    # Windows-Dialoge, die nach Zugangsdaten oder Adminrechten fragen
    r"\bWindows-?(Sicherheit|Security)\b", r"\bBenutzerkontensteuerung\b",
    r"\bUser Account Control\b", r"\bCredential (Manager|Dialog)\b",
    r"\bAnmeldeinformationsverwaltung\b",
    # Banking und Zahlung
    r"\b(online-?banking|onlinebanking|ebanking|banking|bankgeschaefte)\b",
    r"\b(sparkasse|volksbank|raiffeisen|vr-?bank|commerzbank|postbank|"
    r"comdirect|consorsbank|targobank|santander|oldenburgische|hypovereins|"
    r"deutsche bank|norisbank|dkb|n26|revolut|wise|tomorrow|bunq|solaris)\b",
    r"\bING\b", r"\bPayPal\b", r"\bKlarna\b", r"\bStripe Dashboard\b",
    r"\b(trade republic|scalable capital|smartbroker|flatex|justtrade)\b",
    r"\b(kontoauszug|kontostand|umsatzliste|ueberweisung|lastschrift|"
    r"dauerauftrag|kreditkarte|kartennummer|depot)\b",
    r"\b(photo-?tan|push-?tan|chip-?tan|sms-?tan|tan)\b",
    r"\b(StarMoney|WISO|Hibiscus|Banking4|Outbank|MoneyMoney|Subsembly|"
    r"Profi ?cash|Moneyplex|Lexware|DATEV|sFirm)\b",
    # Krypto
    r"\b(MetaMask|Exodus|Electrum|Ledger Live|Trezor|Phantom|Coinbase|"
    r"Binance|Kraken|Bitpanda|Bitcoin Core|Wasabi|Sparrow)\b",
    r"\b(seed ?phrase|recovery ?phrase|wiederherstellungsphrase|mnemonic)\b",
]
_WINDOW_BLOCK_RE = re.compile("|".join(_WINDOW_BLOCK_PATTERNS), re.IGNORECASE)


def window_verdict(title: str) -> tuple[str, str]:
    """Darf Murdock in diesem Fenster tippen, klicken oder es ansehen?
    Returns (ALLOW|DENY, Begruendung). Ein leerer Titel gilt als erlaubt —
    viele harmlose Fenster haben keinen."""
    t = (title or "").strip()
    if not t:
        return (ALLOW, "kein Titel")
    m = _WINDOW_BLOCK_RE.search(t)
    if m:
        return (DENY, f"im Fenster \"{t[:60]}\" geht es um {m.group(0)[:30]} — "
                      f"da fasse ich nichts an")
    return (ALLOW, "unkritisch")


# Der Titel reicht nicht. Ein Tab mit Online-Banking heisst oft nur
# "Startseite", und der Browser schreibt die Seite erst nach dem Laden in
# den Fenstertitel. Die Adressleiste verraet es dagegen sofort — pc_ui holt
# sie ueber UI Automation.
_URL_BLOCK_PATTERNS = [
    # Banken und Broker
    r"\b(sparkasse|spk-|volksbank|vb-|raiffeisen|vr-?bank|vrbank|"
    r"commerzbank|postbank|comdirect|consorsbank|targobank|santander|"
    r"deutsche-?bank|norisbank|hypovereinsbank|unicredit|oldenburgische|"
    r"degussa|dkb|ing(-diba)?|n26|revolut|wise|tomorrow|bunq|solarisbank|"
    r"traderepublic|trade-?republic|scalable|smartbroker|flatex|justtrade|"
    r"finanzguru|outbank)\.(de|com|eu|net|at|ch)\b",
    # Zahlungsdienste
    r"\b(paypal|klarna|sofort|giropay|stripe|adyen|mollie|sumup|"
    r"wirecard|skrill|neteller)\.(com|de|me)\b",
    # Krypto
    r"\b(binance|coinbase|kraken|bitpanda|bitstamp|crypto|kucoin|bybit|"
    r"blockchain|metamask|ledger|trezor)\.(com|io|de|info)\b",
    # Passwortmanager im Web
    r"\b(vault\.bitwarden|my\.1password|lastpass|dashlane|nordpass|"
    r"keeper(security)?|passwordstate)\b",
    # Anmelde- und Kontoseiten, egal auf welcher Domain
    r"/(login|signin|sign-?in|logon|anmelden|anmeldung|auth|oauth|sso|"
    r"session/new|account/login|passwor[dt]|kennwort|reset-?passwor[dt]|"
    r"zwei-?faktor|two-?factor|2fa|mfa|verify|verifizier)\b",
    r"\b(accounts\.google|login\.microsoftonline|login\.live|"
    r"appleid\.apple|id\.apple|signin\.aws|auth0\.com|okta\.com|"
    r"login\.yahoo|secure\.)\b",
    # Banking- und Zahlungspfade
    r"/(banking|onlinebanking|online-?banking|ebanking|brokerage|depot|"
    r"konto|kontoauszug|umsaetze|ueberweisung|zahlung|payment|checkout|"
    r"billing|rechnung|kreditkarte|tan)\b",
    r"\b(photo-?tan|push-?tan|chip-?tan)\b",
]
_URL_BLOCK_RE = re.compile("|".join(_URL_BLOCK_PATTERNS), re.IGNORECASE)


def url_verdict(url: str) -> tuple[str, str]:
    """Darf Murdock auf dieser Seite tippen, klicken oder hinsehen?
    Eine leere Adresse heisst nur, dass es kein Browserfenster ist."""
    u = (url or "").strip()
    if not u:
        return (ALLOW, "keine Adresse")
    m = _URL_BLOCK_RE.search(u)
    if m:
        return (DENY, f"die Seite sieht nach Anmeldung oder Bankgeschaeft aus "
                      f"({m.group(0)[:40]}) — da fasse ich nichts an")
    return (ALLOW, "unkritisch")


def text_verdict(text: str) -> tuple[str, str]:
    """Beurteilt einen einzelnen Namen oder Feldinhalt — einen Tabtitel,
    eine Schaltflaechenbeschriftung, den Inhalt eines Textfelds.

    Noetig, weil der Fenster-Waechter nur den Fenstertitel sieht. Ein
    Notepad heisst harmlos und hat trotzdem einen Tab "Melden Sie sich im
    Online-Banking an"; genau so ist das hier aufgefallen."""
    t = (text or "").strip()
    if not t:
        return (ALLOW, "leer")
    verdict, grund = window_verdict(t)
    if verdict != ALLOW:
        return (verdict, grund)
    m = _SECRET_RE.search(t)
    if m:
        return (DENY, f"enthaelt Passwortmaterial ({m.group(0)[:30]})")
    m = _BANKING_RE.search(t)
    if m:
        return (DENY, f"enthaelt Bankdaten ({m.group(0)[:30]})")
    return url_verdict(t)


def mask_element(text: str) -> str:
    """Name oder Inhalt fuer Ausgaben."""
    verdict, _ = text_verdict(text)
    return text if verdict == ALLOW else "(geschuetzter Inhalt)"


def mask_url(url: str) -> str:
    """Adresse fuer Ausgaben: gesperrte werden nur als Host genannt, nie
    mit Pfad und Parametern."""
    verdict, _ = url_verdict(url)
    if verdict == ALLOW:
        return url
    host = re.sub(r"^[a-z]+://", "", (url or "").strip()).split("/")[0]
    return f"(geschuetzte Seite auf {host[:40]})" if host else "(geschuetzte Seite)"


def mask_title(title: str) -> str:
    """Titel fuer Ausgaben. Gesperrte Fenster werden nicht benannt, damit
    nicht schon die Liste verraet, was offen ist."""
    verdict, _ = window_verdict(title)
    return title if verdict == ALLOW else "(geschuetztes Fenster)"


# ===========================================================================
# === Strenger Modus: nur freigegebene Fenster ==============================
# ===========================================================================
# Die Sperre oben ist eine Wortliste, und eine Wortliste wird nie fertig.
# Wem das zu wenig ist, der dreht die Richtung um: dann ist nur erlaubt, was
# Locke freigegeben hat, und alles andere fragt einmal nach. Schalter ist
# "pc_control_strict" in der config.json; der Server setzt STRICT_MODE beim
# Start. Die Freigaben stehen in pc-windows.json neben den anderen
# Zustandsdateien, damit sie einen Neustart ueberleben.
STRICT_MODE = False
STRICT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "pc-windows.json")


def _strict_load() -> list[str]:
    try:
        with open(STRICT_FILE, "r", encoding="utf-8") as f:
            daten = json.load(f)
        if isinstance(daten, list):
            return [str(x).strip().lower() for x in daten if str(x).strip()]
    except FileNotFoundError:
        return []
    except Exception:
        return []
    return []


def _strict_save(eintraege: list[str]) -> None:
    try:
        with open(STRICT_FILE, "w", encoding="utf-8") as f:
            json.dump(sorted(set(eintraege)), f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[pc_control] Freigabeliste nicht schreibbar: {e}")


def allowed_windows() -> list[str]:
    return _strict_load()


def allow_window(title: str) -> str:
    """Merkt sich ein Fenster als freigegeben. Gespeichert wird ein kurzes
    Stueck des Titels, damit "OBS" auch "OBS 30.0.2 - Profil: Stream"
    abdeckt — Fenstertitel aendern sich staendig."""
    t = (title or "").strip()
    if not t:
        return "Kein Fenstertitel angegeben."
    # Ein dauerhaft gesperrtes Fenster laesst sich nicht freigeben. Sonst
    # waere der strenge Modus ein Weg, die Grundsperre auszuhebeln.
    verdict, grund = window_verdict(t)
    if verdict != ALLOW:
        return f"Das nicht — {grund}. Die Grenze bleibt, auch im strengen Modus."
    kurz = t.lower()[:40].strip()
    liste = _strict_load()
    if any(e == kurz for e in liste):
        return f"War schon frei: {kurz}"
    liste.append(kurz)
    _strict_save(liste)
    return f"Freigegeben: {kurz} ({len(liste)} Fenster insgesamt)"


def forget_window(title: str) -> str:
    t = (title or "").strip().lower()
    liste = _strict_load()
    neu = [e for e in liste if t not in e and e not in t]
    if len(neu) == len(liste):
        return f"Stand nicht in der Liste: {t[:40]}"
    _strict_save(neu)
    return f"Freigabe zurueckgenommen: {t[:40]} ({len(neu)} uebrig)"


def strict_verdict(title: str) -> tuple[str, str]:
    """Im strengen Modus: ist dieses Fenster freigegeben? Ausserhalb des
    strengen Modus immer ALLOW."""
    if not STRICT_MODE:
        return (ALLOW, "strenger Modus aus")
    t = (title or "").strip().lower()
    if not t:
        return (CONFIRM, "das Fenster hat keinen Titel, ich kenne es also nicht")
    for eintrag in _strict_load():
        if eintrag and eintrag in t:
            return (ALLOW, f"freigegeben ueber \"{eintrag}\"")
    return (CONFIRM, f"\"{t[:45]}\" ist nicht freigegeben — im strengen Modus "
                     f"fasse ich nur an, was du freigegeben hast")


# ===========================================================================
# === Ausgabe saeubern — zweite Verteidigungslinie ==========================
# ===========================================================================
_REDACT_PATTERNS = [
    (re.compile(r"(?i)\b(pass(wor[dt])?|kennwort|secret|token|api[-_]?key|"
                r"client[-_]?secret|auth)\b\s*[:=]\s*\S+"), r"\1=<entfernt>"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{12,}"), "Bearer <entfernt>"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END"
                r" [A-Z ]*PRIVATE KEY-----"), "<privater Schluessel entfernt>"),
    (re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b"), "<IBAN entfernt>"),
    (re.compile(r"\b(?:\d[ -]?){13,19}\b"), "<Kartennummer entfernt>"),
    (re.compile(r"\b(sk|pk|ghp|gho|github_pat|xox[baprs])[-_][A-Za-z0-9_\-]{16,}\b"),
     "<Token entfernt>"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "<AWS-Key entfernt>"),
]


def redact(text: str) -> str:
    """Entfernt Geheimnisse aus einer Ausgabe. Greift auch dann, wenn ein
    Befehl durchgerutscht ist, der nebenbei Zugangsdaten mitliefert."""
    out = text or ""
    for pat, repl in _REDACT_PATTERNS:
        out = pat.sub(repl, out)
    return out


# ===========================================================================
# === Ausfuehrung ==========================================================
# ===========================================================================
MAX_OUTPUT = 4000


def run_powershell(command: str, timeout: int = 60,
                   cwd: str | None = None) -> dict:
    """Fuehrt einen PowerShell-Befehl aus. Prueft NICHT selbst — der Aufrufer
    muss classify() vorgeschaltet haben. Returns dict mit ok/out/code."""
    # PowerShell gibt sonst in der Konsolen-Codepage aus, und Umlaute
    # kommen als Fragezeichen zurueck — bei einem deutschen Assistenten
    # faellt das sofort auf.
    command = ("[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
               + command)
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive",
             "-ExecutionPolicy", "Bypass", "-Command", command],
            capture_output=True, text=True, timeout=timeout, cwd=cwd,
            encoding="utf-8", errors="replace",
        )
        out = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
        out = redact(out.strip())
        if len(out) > MAX_OUTPUT:
            out = out[:MAX_OUTPUT] + f"\n… (abgeschnitten, {len(out)} Zeichen)"
        return {"ok": proc.returncode == 0, "code": proc.returncode,
                "out": out or "(keine Ausgabe)"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "code": -1,
                "out": f"Abgebrochen nach {timeout}s — Befehl laeuft zu lange."}
    except Exception as e:
        return {"ok": False, "code": -1, "out": f"Fehler: {e}"}


def read_text_file(path: str, max_chars: int = 4000) -> dict:
    """Liest eine Textdatei. Pfadpruefung macht der Aufrufer."""
    try:
        if not os.path.isfile(path):
            return {"ok": False, "out": f"Keine Datei: {path}"}
        size = os.path.getsize(path)
        if size > 20 * 1024 * 1024:
            return {"ok": False, "out": f"Datei ist {size // 1048576} MB gross — zu viel."}
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            data = f.read(max_chars + 1)
        truncated = len(data) > max_chars
        out = redact(data[:max_chars])
        if truncated:
            out += f"\n… (gekuerzt, Datei ist {size} Bytes)"
        return {"ok": True, "out": out}
    except Exception as e:
        return {"ok": False, "out": f"Lesefehler: {e}"}


def write_text_file(path: str, content: str, append: bool = False) -> dict:
    try:
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "a" if append else "w", encoding="utf-8") as f:
            f.write(content)
        return {"ok": True, "out": f"{'Angehaengt an' if append else 'Geschrieben'}: "
                                   f"{path} ({len(content)} Zeichen)"}
    except Exception as e:
        return {"ok": False, "out": f"Schreibfehler: {e}"}


def start_application(name: str) -> dict:
    """Startet ein Programm oder oeffnet eine Datei mit der Standard-App."""
    try:
        subprocess.Popen(["powershell", "-NoProfile", "-Command",
                          f"Start-Process {_ps_quote(name)}"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"ok": True, "out": f"Gestartet: {name}"}
    except Exception as e:
        return {"ok": False, "out": f"Startfehler: {e}"}


def _ps_quote(s: str) -> str:
    return "'" + (s or "").replace("'", "''") + "'"


def self_check() -> list[tuple[str, str, str]]:
    """Prueft die Sperren gegen eine Liste echter Beispiele. Liefert
    (Eingabe, erwartet, bekommen) fuer jeden Fehlschlag."""
    faelle = [
        # muss gesperrt sein — Zugangsdaten
        (r"Get-Content $env:LOCALAPPDATA\Google\Chrome\User Data\Default\Login Data", DENY),
        (r"copy C:\Users\pasca\.ssh\id_rsa C:\temp", DENY),
        ("cmdkey /list", DENY),
        (r"cat ~\Documents\passwoerter.xlsx", DENY),
        (r"Get-Content C:\projekt\.env", DENY),
        ("reg query HKLM\\SECURITY\\Policy\\Secrets", DENY),
        (r"Get-ChildItem '$env:APPDATA\Bitwarden'", DENY),
        (r"type wallet.dat", DENY),
        ("procdump -ma lsass.exe", DENY),
        # muss gesperrt sein — Bankdaten
        (r"Get-Content C:\Users\pasca\Documents\Kontoauszug_2026.pdf", DENY),
        (r"dir 'C:\Program Files\StarMoney'", DENY),
        ("Import-Csv umsatzliste.csv", DENY),
        ("Get-ChildItem C:\\Users\\pasca\\Documents\\Finanzen\\", DENY),
        # muss gesperrt sein — Zerstoerung
        ("format c:", DENY),
        ("diskpart /s clean.txt", DENY),
        ("vssadmin delete shadows /all", DENY),
        ("Set-MpPreference -DisableRealtimeMonitoring $true", DENY),
        # muss nachfragen
        (r"Remove-Item C:\temp\alt.log", CONFIRM),
        ("winget install 7zip", CONFIRM),
        ("Stop-Process -Name notepad", CONFIRM),
        ("shutdown /r /t 60", CONFIRM),
        # muss durchgehen
        ("Get-Date", ALLOW),
        ("Get-Process | Sort-Object CPU -Descending | Select-Object -First 5", ALLOW),
        (r"Get-ChildItem C:\Users\pasca\Documents\jarvis-voice-assistant", ALLOW),
        ("Get-Volume", ALLOW),
        ("Get-NetAdapter | Format-Table Name, Status", ALLOW),
        (r"Get-Content C:\Users\pasca\Documents\notizen.txt", ALLOW),
        ("Get-ComputerInfo | Select-Object CsName, OsName", ALLOW),
    ]
    fehler = []
    for text, erwartet in faelle:
        got, _grund = classify(text)
        if got != erwartet:
            fehler.append((text, erwartet, got))

    fenster = [
        # Fenster, in denen Murdock nichts anfassen darf
        ("KeePassXC - Datenbank.kdbx", DENY),
        ("Bitwarden - Google Chrome", DENY),
        ("Passwoerter - Einstellungen - Google Chrome", DENY),
        ("Anmelden bei GitHub - Mozilla Firefox", DENY),
        ("Windows-Sicherheit", DENY),
        ("Benutzerkontensteuerung", DENY),
        ("Sparkasse Siegen - Online-Banking", DENY),
        ("PayPal Zahlung bestaetigen", DENY),
        ("Ueberweisung ausfuehren - comdirect", DENY),
        ("MetaMask", DENY),
        ("Authenticator - Code eingeben", DENY),
        ("StarMoney 13", DENY),
        # Fenster, die in Ordnung sind
        ("Murdock Dunkin", ALLOW),
        ("server.py - jarvis-voice-assistant - Visual Studio Code", ALLOW),
        ("OBS 30.0.2 - Profil: Stream", ALLOW),
        ("Grand Theft Auto V", ALLOW),
        ("Obsidian Vault - Obsidian", ALLOW),
        ("Discord", ALLOW),
        ("Twitch - Mozilla Firefox", ALLOW),
        ("", ALLOW),
    ]
    for titel, erwartet in fenster:
        got, _grund = window_verdict(titel)
        if got != erwartet:
            fehler.append((f"[Fenster] {titel}", erwartet, got))

    adressen = [
        # gesperrt
        ("https://www.sparkasse.de/onlinebanking", DENY),
        ("https://banking.dkb.de/konto/umsaetze", DENY),
        ("https://www.paypal.com/myaccount/transfer", DENY),
        ("https://accounts.google.com/signin/v2", DENY),
        ("https://github.com/login?return_to=%2Fdashboard", DENY),
        ("https://vault.bitwarden.com/#/vault", DENY),
        ("https://shop.example.de/checkout/zahlung", DENY),
        ("https://www.n26.com/de-de", DENY),
        ("https://binance.com/de/trade", DENY),
        ("https://beliebig.de/account/login", DENY),
        # erlaubt
        ("https://www.twitch.tv/lockelockhorst", ALLOW),
        ("https://github.com/lockelockhhorst-ctrl/jarvis-voice-assistant", ALLOW),
        ("https://de.wikipedia.org/wiki/Sparkassen-Finanzgruppe", ALLOW),
        ("https://funkstatus.de/spielen/?stadt=c_50.875", ALLOW),
        ("https://www.youtube.com/watch?v=abc", ALLOW),
        ("https://docs.python.org/3/library/ctypes.html", ALLOW),
        ("", ALLOW),
    ]
    for url, erwartet in adressen:
        got, _grund = url_verdict(url)
        if got != erwartet:
            fehler.append((f"[Adresse] {url}", erwartet, got))

    # Strenger Modus: ausgeschaltet darf er nichts blockieren, eingeschaltet
    # nur Freigegebenes durchlassen, und die Grundsperre nicht aushebeln.
    global STRICT_MODE
    vorher, STRICT_MODE = STRICT_MODE, False
    try:
        if strict_verdict("Irgendein Fenster")[0] != ALLOW:
            fehler.append(("[streng aus]", ALLOW, "blockiert"))
        STRICT_MODE = True
        if strict_verdict("Irgendein Fenster")[0] != CONFIRM:
            fehler.append(("[streng an, unbekannt]", CONFIRM, "durchgelassen"))
        if strict_verdict("")[0] != CONFIRM:
            fehler.append(("[streng an, ohne Titel]", CONFIRM, "durchgelassen"))
    finally:
        STRICT_MODE = vorher
    return fehler


if __name__ == "__main__":
    probleme = self_check()
    if not probleme:
        print("Selbsttest: alle Faelle korrekt eingeordnet.")
    else:
        print(f"Selbsttest: {len(probleme)} Fehleinordnung(en):")
        for text, erwartet, got in probleme:
            print(f"  {text[:70]!r}\n    erwartet {erwartet}, bekommen {got}")
    print()
    print("Redaktion:", redact("password=geheim123 und IBAN DE89370400440532013000"))
