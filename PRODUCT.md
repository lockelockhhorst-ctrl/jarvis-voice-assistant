# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

Ein einziger direkter Bediener (Locke/Julian), per Sprache (Wake-Word "Murdock", Hotkey, Doppelklatschen) oder Web-UI. Zweite Interaktionsgruppe: Lockes Twitch-Chat (`#lockelockhorst`), der Murdock per `!murdock` triggert und dessen gesprochene/geschriebene Antworten live mitbekommt — Chat interagiert, bedient/konfiguriert Murdock aber nicht.

## Product Purpose

Murdock Dunkin ist ein persönlicher KI-Assistent mit Sprachsteuerung, Browser-Kontrolle und Twitch-Streaming-Sidekick-Funktion. Er übernimmt Alltagsassistenz (Aufgaben, Obsidian-Vault, Erinnerungen, Recherche, App-/OBS-Steuerung) und tritt während Lockes Twitch-Streams als eigenständiger Charakter auf: reagiert auf Channel-Points-Redemptions, Subs/Bits/Raids, moderiert Chat-Stimmung, postet Clip-Recaps.

## Positioning

Rein persönliches Tool ohne Marktanspruch — kein Wettbewerb, keine Zielgruppenwerbung, kein Plan zur Veröffentlichung. Besonderheit gegenüber generischen Voice-Assistant-Templates: ein durchgehender, konsistenter Charakter (Tony-Stark-Assistent-Vorbild, trockener britischer Witz, feste Anrede-Regeln) über Sprach-UI, Twitch-Chat und TTS hinweg, plus tiefe Eigen-Reflexion (Journal/Lessons/Goals in Obsidian).

## Operating Context

- Wird waehrend Locke zockt oder streamt aktiv genutzt (Twitch, OBS, RAGE Multiplayer u.a. Spiele im Hintergrund).
- Trigger-Wege parallel: pynput-Hotkey (Numpad 0), Win32 RegisterHotKey, Vosk-Wake-Word "Moinsen"/"Murdock", Doppelklatschen — Wake-Word ist Pflicht fuer Gaming-Sessions, da Hotkeys dort oft belegt sind.
- Integriert: OBS (Szenen, Replay-Buffer/Clip-Capture), Twitch (Chat-IRC, EventSub Channel-Points/Redemptions, Helix API), Obsidian-Vault (Notizen, Tasks, Journal), Spotify, n8n-Workflows, Notion.
- Frontend laeuft sowohl im Browser (localhost:8340) als auch eingebettet in einer eigenen Qt-WebEngine-Desktop-App (`desktop.py`), gestartet ueber `scripts/launch-session.ps1`.

## Capabilities and Constraints

- Nur auf Lockes Windows-Maschine lauffaehig, kein Multi-Device-Sync, kein Remote-Zugriff vorgesehen.
- Hybrid lokal/cloud: STT lokal (Whisper), TTS lokal-first (Piper/edge-tts, ElevenLabs als Fallback/Alternative), Kern-Intelligenz cloud (Claude Haiku via Anthropic API) — lokale LLMs auf der vorhandenen GPU (4060, 8GB VRAM) sind nicht praktikabel, da der Daily-Driver bereits 7GB belegt.
- Backend: Python/FastAPI (`server.py`), Frontend: Vanilla HTML/JS/CSS (`frontend/`), Browser-Steuerung via Playwright.
- Persistenz: SQLite (`conversations.db`), JSON-Dateien (Config, Reminders, Routinen, Trigger), Obsidian-Vault als Langzeitgedaechtnis.

## Brand Commitments

- Name: **Murdock Dunkin** (vormals "Jarvis" — umbenannt), inspiriert vom KI-Assistenten von Tony Stark, aber als eigenstaendiger Charakter mit Persoenlichkeit angelegt, nicht als reines Werkzeug.
- Spricht ausschliesslich Deutsch, duzt den User, feste Regel: niemals "Bro"/"Kumpel"/"Mann"/"Alter"/"Buddy" als Anrede — nur der Name oder keine Anrede.
- Charakterzug: warm, aufmerksam, trockener britischer Witz, opinionated statt neutral.
- Schreibstil (gilt fuer alle generierten deutschen Texte inkl. Chat/TTS): siehe `.claude/skills/vermenschlichen/SKILL.md` — vermeidet KI-typische Floskeln, aufgeblaehte Bedeutungssprache, mechanische Verbindungswoerter.

## Evidence on Hand

- Bestehende Codebasis: `server.py`, `frontend/`, `desktop.py`, `chat.py` u.a. — production-code, kein Prototyp.
- `CLAUDE.md` und `SETUP.md` dokumentieren Setup-Ablauf und Workspace-Struktur.
- Keine Marketing-Assets, Testimonials, Presse oder Kundenreferenzen vorhanden oder geplant — nicht erfinden.

## Product Principles

1. Ein Charakter, eine Stimme — Persoenlichkeit und Sprachregeln gelten identisch ueber Voice-UI, Twitch-Chat und TTS.
2. Lokal wo moeglich, cloud wo noetig — Latenz-kritische Pfade (STT/TTS/Wake-Word) laufen lokal, Kern-Reasoning cloud.
3. Redundante Trigger-Pfade statt Single-Point-of-Failure — Hotkey, Wake-Word und Klatschen laufen parallel, weil Gaming-Kontexte Hotkeys blockieren koennen.
4. Selbst-reflektierend statt statisch — Murdock fuehrt eigenes Journal/Lessons/Goals und passt Verhalten darauf an.
5. Kein Marktprodukt — Entscheidungen priorisieren Lockes tatsaechlichen Bedarf, nicht Verallgemeinerbarkeit.

## Accessibility & Inclusion

Kein spezifisches Accessibility-Requirement etabliert — Einzelnutzer-Tool ohne bekannten Bedarf.
