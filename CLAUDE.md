# CLAUDE.md

Dieses Workspace ist **Murdock Dunkin** — ein persoenlicher KI-Assistent mit Sprachsteuerung, Browser-Kontrolle und Doppelklatschen-Trigger.

---

## Fuer Claude Code: Setup-Modus

Wenn der Nutzer nach dem Setup fragt oder "Richte Murdock Dunkin ein" sagt, folge den Anweisungen in `SETUP.md`. Frage den Nutzer nach seinem Namen, seiner Taetigkeit, und wie er angesprochen werden moechte — diese Infos muessen in den Systemprompt in `server.py` eingetragen werden (ersetze die aktuellen Platzhalter "Julian", "KI-Berater und Automatisierungsexperte", "Sir").

**WICHTIG — Pruefe und installiere zuerst alle Voraussetzungen:**

1. **Python**: Pruefe ob Python 3.10+ installiert ist (`python --version`). Falls nicht, installiere es:
   - Windows: `winget install Python.Python.3.12`
   - Warte bis die Installation abgeschlossen ist und pruefe erneut

2. **Google Chrome**: Pruefe ob Chrome installiert ist. Falls nicht, weise den Nutzer an Chrome von https://google.com/chrome zu installieren.

3. **pip Dependencies**: `pip install -r requirements.txt`

4. **Playwright Browser**: `playwright install chromium`

Erst NACHDEM alle Voraussetzungen installiert sind, fahre mit dem Setup in `SETUP.md` fort (API Keys abfragen, config.json erstellen, etc.).

---

## Workspace Structure

```
.
├── CLAUDE.md              # This file
├── SETUP.md               # Setup-Anleitung fuer Claude Code
├── config.json            # Persoenliche Config (gitignored)
├── pc-windows.json        # Freigegebene Fenster im strengen Modus (gitignored)
├── config.example.json    # Template mit Platzhaltern
├── requirements.txt       # Python Dependencies
├── server.py              # FastAPI Backend (Claude Haiku + Piper TTS)
├── desktop.py             # Qt-Shell: Orb-Fenster, Hotkey, Wake-Word, Barge-In
├── pc_control.py          # PC-Steuerung + die Sperre (Zugangsdaten, Bankdaten)
├── pc_desktop.py          # Maus, Tastatur, Fenster, Lautstaerke, Ablage
├── pc_ui.py               # UI Automation: Elemente benannt lesen und klicken
├── browser_tools.py       # Playwright Browser-Steuerung
├── screen_capture.py      # Screenshot + Claude Vision
├── frontend/
│   ├── index.html         # Murdock Dunkin Web-UI
│   ├── main.js            # Mikrofon (getUserMedia) + WebSocket + Audio-Wiedergabe
│   └── style.css          # Dark Theme mit Orb-Animation
└── scripts/
    ├── clap-trigger.py    # Doppelklatschen-Erkennung
    ├── wakeword-trigger.py # Vosk-Wake-Word (offline)
    ├── hotkey-daemon.py   # Globaler Hotkey
    ├── start-murdock.ps1  # Server + Qt-Fenster starten
    ├── stop-murdock.ps1   # Beides beenden, Port 8340 freigeben
    └── launch-session.ps1 # Startet alle Apps + Murdock Dunkin
```

Neustart nach Aenderungen an `server.py`:

```powershell
.\scripts\stop-murdock.ps1; .\scripts\start-murdock.ps1
```

Logs landen in `server-stdout.log` und `server-stderr.log` (beide gitignored).

---

## Zwei Dinge, die nicht umgebaut werden duerfen

### 1. Die Sperre steht im Code, nicht im Prompt

Murdock darf alles auf dem PC, **ausser Bankdaten und Passwoerter lesen**. Das
wird in `pc_control.py` durchgesetzt und nirgends sonst — nicht im Systemprompt.
Grund: ein Prompt laesst sich wegreden, und Murdock handelt ausserdem
selbststaendig, also ohne dass jemand mitliest. `window_verdict()`,
`url_verdict()` und `text_verdict()` pruefen vor **jeder** Eingabe und vor
**jedem** Blick auf den Bildschirm den Fenstertitel, die Adresszeile und jeden
einzelnen Elementnamen.

Dauerhaft gesperrt und **nicht** ueber die Config abschaltbar: Passwortmanager,
Browser-Passwortspeicher, SSH- und Zertifikatsschluessel, `.env`-Dateien,
Windows-Anmeldeinformationsverwaltung, Krypto-Wallets, Banking-Software,
Kontoauszuege. Wer hier eine Ausnahme einbaut, hebt die Zusage auf, auf der das
ganze Feature beruht.

Es gibt zwei Schalter und eine Bremse:

- `pc_control_require_confirm` — Loeschen, Installieren, Systemaenderungen
  fragen nach (Default an).
- `pc_control_allow_destructive` — Formatieren, Schattenkopien loeschen,
  Virenschutz abschalten (Default aus).
- `pc_control_strict` — strenger Modus: Eingaben nur in Fenstern, die Locke per
  `[ACTION:PC_ALLOW_WINDOW]` freigegeben hat. Dauerhaft gesperrte Fenster lassen
  sich damit **nicht** freischalten, sonst waere der Modus ein Schlupfloch.
- `pc_control_max_per_minute` (20) und `pc_control_max_repeats` (3) — die
  Notbremse in `_pc_brake()`. Greift **vor** der Ausfuehrung, loest eine Minute
  lang aus und nur Locke loest sie via `[ACTION:PC_BRAKE] loesen`. Sie existiert,
  weil Murdock Maus und Tastatur bedient: verhoert er sich in einer Schleife,
  hielte ihn sonst nichts auf.

Die Selbsttests gehoeren dazu — `python pc_control.py`, `python pc_desktop.py`,
`python pc_ui.py` muessen gruen bleiben.

### 2. Die Reihenfolge der Systemprompt-Bloecke

`get_system_blocks()` liefert drei Bloecke, und zwar in dieser Reihenfolge:

1. **statisch** — Charakter und Action-Konventionen, gecacht
2. **stabil** (`STABLE_PARTS`) — Lessons, Merkzettel, Vorlieben, Aufgaben;
   aendert sich nur, wenn Locke oder Murdock etwas aendert. Gecacht.
3. **gerade jetzt** (`LIVE_PARTS`) — Zustandsmodell, Uhr, Chat, RAG-Treffer.
   Nicht gecacht.

Die Reihenfolge ist zweimal bindend:

- **Nach aussen**, weil Anthropic nach Praefix cacht. Rutscht etwas
  Fluechtiges vor die stabilen Teile, entwertet es sie bei jedem Aufruf.
  Vorher lag alles zusammen in einem Block: 13.000 Tokens frisch pro
  Aeusserung, nur weil der Minutenzaehler im Zustandsmodell tickte. Nach der
  Trennung sind es rund 1.500 — 0,006$ statt 0,017$ je Aeusserung.
- **Nach innen**, innerhalb von `LIVE_PARTS`. Das Zustandsmodell steht
  bewusst **vorn** und die RAG-Treffer **hinten**. Stand das Zustandsmodell am
  Schluss, also direkt vor der Frage, hat Murdock es auf "Was ist gerade im
  Vordergrund?" einfach vorgelesen ("cognitive load ist hoch, 227 recent
  actions") statt das Fenster nachzusehen — obwohl der Block selbst sagt, man
  duerfe ihn nie als Fakt zitieren.

`cache_control` gehoert nur an Bloecke ab `CACHE_MIN_CHARS`. Darunter legt die
API keinen Cache an, der Marker laeuft ins Leere.

Jeder Hauptaufruf protokolliert seinen Verbrauch ueber `_log_usage()` nach
`cost_log`. Wer einen neuen Aufrufpfad baut, haengt das dran — sonst ist er
unsichtbar, und genau das war er ueber sieben Monate lang.

## Agent skills

### Issue tracker

Issues leben in GitHub Issues des origin-Repos (`lockelockhhorst-ctrl/jarvis-voice-assistant`), verwaltet per `gh`-CLI. Siehe `docs/agents/issue-tracker.md`.

### Triage labels

Standard-Label-Vokabular: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`. Siehe `docs/agents/triage-labels.md`.

### Domain docs

Single-context: ein `CONTEXT.md` + `docs/adr/` am Repo-Root. Siehe `docs/agents/domain.md`.
