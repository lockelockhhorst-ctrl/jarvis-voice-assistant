"""Generiert eine PDF-Cheatsheet ALLER Murdock-Befehle (Sprache + Schrift).

Quellen:
- server.py (System-Prompt mit ACTION-Tabellen, Z. ~820-1070)
- desktop.py (WAKEWORDS)
- scripts/wakeword-trigger.py (Vosk Wake-Words)
- scripts/clap-trigger.py (Doppelklatschen)
- scripts/hotkey-daemon.py (Numpad 0)
- routines.json (Multi-Step-Sequenzen)
- faq.json (Auto-FAQ-Patterns)
"""

from datetime import date
from fpdf import FPDF

OUT = r"c:\Users\pasca\Documents\jarvis-voice-assistant\murdock-cheatsheet.pdf"


# ---------------------------------------------------------------------------
# A) WAKE-WORDS & PHYSISCHE TRIGGER
# ---------------------------------------------------------------------------
TRIGGERS = [
    ("Voice Wake-Words (Vosk offline, deutsch)", "Loest STT-Capture aus. Beide Listener laufen parallel.", [
        ("'Murdock' / 'Moerder' / 'Mördock' / 'Merdock'", "Aktiviert STT (Whisper) - alles danach wird transkribiert. Cooldown 30s gegen Re-Trigger durch eigene TTS"),
        ("'Moinsen' / 'Moin moin' / 'Moin'", "Startet KOMPLETTE Session: launch-session.ps1 (OBS, Spotify, Apps, UI)"),
    ]),
    ("Hotkey", "Funktioniert auch im Fullscreen-Game (pynput + Win32 RegisterHotKey).", [
        ("Numpad 0 (mit/ohne NumLock)", "Push-to-Talk: STT-Capture + Whisper medium (DE) + POST /utterance. Nimmt bis 12s auf, stoppt bei 1.2s Stille"),
    ]),
    ("Physisch", "Audio-Pattern-Detection ueber Mic.", [
        ("Doppelklatschen (innerhalb 1.2s)", "Startet launch-session.ps1. RMS-Threshold 0.15, Min-Gap 0.1s, Cooldown 3s nach Trigger"),
    ]),
]


# ---------------------------------------------------------------------------
# B) VOICE-COMMANDS (gruppiert nach Domain)
# ---------------------------------------------------------------------------
# Format pro Eintrag: (Sprach-Trigger, ACTION-Tag, Beschreibung)
VOICE_COMMANDS = [
    ("Internet & Browser", "", [
        ("'Such mal X' / 'Google Y'", "[ACTION:SEARCH] X - Internet-Suche + Zusammenfassung"),
        ("'Oeffne https://...' / 'Geh auf X.com'", "[ACTION:OPEN] url - URL im Browser oeffnen"),
        ("'Was in der Welt los' / 'Aktuelle Nachrichten'", "[ACTION:NEWS] - Aktuelle Weltnachrichten"),
    ]),
    ("Bildschirm & Vision", "Claude-Vision auf aktuellen Screenshot.", [
        ("'Schau mal' / 'Was siehst du'", "[ACTION:SCREEN] - Screenshot beschreiben (NUR Action, kein Text davor)"),
        ("'Schau mit waehrend ich code'", "[ACTION:SCREEN_WATCH] start - Hintergrund-Watcher (60s Pixel-Diff, meldet nur Auffaelliges)"),
        ("'Reicht mit dem Mitschauen'", "[ACTION:SCREEN_WATCH] stop"),
        ("'Wachst du noch?'", "[ACTION:SCREEN_WATCH] status"),
        ("'Was spiel ich grad?' / 'Erkenn das Game'", "[ACTION:GAME_DETECT] - Spiel-Erkennung + Twitch-Titel-Vorschlag"),
        ("'Wie steht's bei mir im Game?' / 'HUD lesen'", "[ACTION:GAME_HUD] [monitor] - HUD lesen (HP, Geld, Wanted, Ort)"),
    ]),
    ("Vault / Obsidian / Notizen", "Murdock Development = persoenliches zweites Gehirn.", [
        ("'Notier mal X' / 'Halt fest...'", "[ACTION:JOURNAL] kategorie | text - Kategorien: moments, selbst, fehler, anpassen, verknuepfen, rp"),
        ("'Merk dir X = Y' (Praeferenz)", "[ACTION:REMEMBER] schluessel=wert - Persistente Preference (config)"),
        ("'Vergiss X'", "[ACTION:FORGET] schluessel"),
        ("'Suche X im Vault' / 'Was weiss ich ueber Y'", "[ACTION:VAULT_SEARCH] suchbegriff - Volltext"),
        ("'Lies Datei X' / 'Oeffne Notiz Y'", "[ACTION:NOTE_READ] pfad-oder-name"),
        ("'Edit Datei X: A wird zu B'", "[ACTION:VAULT_EDIT] pfad | alt >>> neu - Auto-Backup vor Edit"),
        ("'Was haben wir letztens zu X besprochen'", "[ACTION:RECALL] suchbegriff - SQLite FTS5 ueber alle Konversationen"),
        ("'Worueber haben wir heute geredet?'", "[ACTION:TRANSCRIPT] heute | woche | 24h | <minuten>"),
        ("'Notiz: Bug fixen'", "[ACTION:TASK] aufgabentext - Obsidian Tasks.md"),
        ("'Suche in Notion nach X'", "[ACTION:NOTION_SEARCH] X"),
        ("'Schreib das in Notion'", "[ACTION:NOTION_APPEND] text"),
    ]),
    ("Tagesjournal & Recall", "Tageslog + Datums-Lookup.", [
        ("'Halt fest: heute Bug gefixt'", "[ACTION:JOURNAL_NOTE] text - Eintrag im Tages-Log"),
        ("'Was hab ich heute gemacht?'", "[ACTION:JOURNAL_RECALL] today"),
        ("'Was war gestern?' / 'Notizen vom 1. Mai'", "[ACTION:JOURNAL_RECALL] yesterday | YYYY-MM-DD"),
        ("'Was haben wir letzte Woche zu X gesagt?'", "[ACTION:SEARCH_KNOWLEDGE] X - BM25 ueber Vault+Digests+Quotes+Notes"),
        ("'Lies das Vault neu ein'", "[ACTION:REINDEX_KNOWLEDGE] - Forciert Index-Rebuild (sonst alle 10 Min auto)"),
    ]),
    ("Mood, Stimmung & Tracker", "Tagesform + generischer Tracker.", [
        ("'Mir geht's heute 7 von 10, gut geschlafen'", "[ACTION:MOOD_LOG] level | notiz - 1-10 + Notiz in Mood.md"),
        ("'Wie war meine Stimmung diese Woche?'", "[ACTION:MOOD_PATTERN] - Wochentag-Verteilung + 7-Tage-Trend"),
        ("'50 Euro fuers Auto'", "[ACTION:LOG_INTO] geld | -50 Auto"),
        ("'Kapitel 3 von Atomic Habits durch'", "[ACTION:LOG_INTO] lese | Atomic Habits Kapitel 3"),
        ("'Bin heute fit'", "[ACTION:LOG_INTO] energy | fit"),
        ("'Geschenk-Idee fuer Mama: Buch X'", "[ACTION:LOG_INTO] geschenk-mama | Buch X"),
        ("'Zeig meine Energy-Streak'", "[ACTION:STREAK_HEATMAP] energy - 28-Tage ASCII-Heatmap"),
    ]),
    ("Timer & Reminder", "Kurzfristig + Langfristig + Recurring.", [
        ("'Stell 25 Min Pomodoro'", "[ACTION:TIMER] 25m | Pomodoro - Akustische Meldung bei Ablauf"),
        ("'Erinner mich in 10 Min an Wasser'", "[ACTION:TIMER] 10m | Wasser"),
        ("'Morgen 14 Uhr Friseur'", "[ACTION:REMINDER] morgen 14:00 Friseur - Persistent ueber Restart"),
        ("'Jeden Mittwoch 19 Uhr Yoga'", "[ACTION:REMINDER] jeden mittwoch 19:00 Yoga - Recurring"),
        ("'Erinner mich in 2h'", "[ACTION:REMINDER] in 2h ..."),
    ]),
    ("Berechnung", "Exakte Mathe statt LLM-Schaetzung.", [
        ("'Was ist 17 mal 23?'", "[ACTION:CALC] 17*23"),
        ("'850 geteilt durch 4'", "[ACTION:CALC] 850/4"),
    ]),
    ("Aussprache (TTS-Mapping)", "Persistente Word-Mapping fuer TTS in config.json.", [
        ("'Sprich Wilnsdorf als Wilensdorf aus'", "[ACTION:PRONOUNCE] Wilnsdorf | Wilensdorf"),
        ("'Anatolik wird wie Anatolick gesprochen'", "[ACTION:PRONOUNCE] Anatolik | Anatolick"),
    ]),
    ("OBS-Steuerung", "Stream-Deck-Ersatz. Default 127.0.0.1:4455. PFLICHT: kurze Sprach-Antwort + ACTION zusammen.", [
        ("'Mute mich' / 'Mikro stumm'", "[ACTION:OBS] mic mute"),
        ("'Unmute' / 'Schalt mich frei'", "[ACTION:OBS] mic unmute"),
        ("'Mikro toggle'", "[ACTION:OBS] mic toggle"),
        ("'Schalt auf Szene Brb'", "[ACTION:OBS] scene Brb"),
        ("'Welche Szenen gibt's?'", "[ACTION:OBS] scenes"),
        ("'Aufnahme starten/stoppen'", "[ACTION:OBS] record start | stop | toggle"),
        ("'Stream starten/stoppen'", "[ACTION:OBS] stream start | stop | toggle"),
        ("'Source NAME show/hide'", "[ACTION:OBS] source NAME show | hide | toggle"),
    ]),
    ("Musik-Steuerung", "Spotify oder Default-Mediaplayer.", [
        ("'Pausier die Musik'", "[ACTION:MUSIC] pause"),
        ("'Naechster Song' / 'Skip'", "[ACTION:MUSIC] skip"),
        ("'Vorheriger Song'", "[ACTION:MUSIC] prev"),
        ("'Stop'", "[ACTION:MUSIC] stop"),
        ("'Lauter [N]' / 'Leiser [N]'", "[ACTION:MUSIC] lauter|leiser N - System-Lautstaerke-Klicks"),
        ("'Stumm'", "[ACTION:MUSIC] mute"),
        ("'Spiel meine Stream-Playlist'", "[ACTION:MUSIC] track - Default aus config.spotify_track"),
        ("'Spiel was Ruhiges, Lo-Fi'", "[ACTION:MUSIC] track lo-fi chill"),
    ]),
    ("Twitch: Stream-Titel & Kategorie", "Helix API. Braucht twitch_helix_token + broadcaster_id + client_id.", [
        ("'Setz den Titel auf X'", "[ACTION:TWITCH_TITLE] title=X"),
        ("'Wechsel auf Just Chatting'", "[ACTION:TWITCH_TITLE] category=Just Chatting"),
        ("'Titel und Kategorie umstellen'", "[ACTION:TWITCH_TITLE] title=X; category=Y"),
        ("'Wieviele Viewer' / 'Stream-Zahlen'", "[ACTION:STREAM_STATS]"),
    ]),
    ("Twitch: Polls, Predictions, Schedule, Werbung", "Helix /polls, /predictions, /schedule, /commercial.", [
        ("'Mach ne Umfrage: Pizza oder Pasta'", "[ACTION:POLL] frage | option1 | option2 [| ...] - Default 120s, max 5 Optionen"),
        ("'Wette: schaff ich den Boss?'", "[ACTION:PREDICTION] frage | ja | nein"),
        ("'Naechster Stream Mittwoch 20 Uhr GTA V 3h'", "[ACTION:SCHEDULE] tag | HH:MM | minuten | titel"),
        ("'Werbe-Pause'", "[ACTION:COMMERCIAL] - Default 60s"),
        ("'90 Sekunden Werbung'", "[ACTION:COMMERCIAL] 90 - Werte: 30/60/90/120/150/180"),
    ]),
    ("Twitch: Clips & VOD", "OBS Replay + Helix Clips + VOD-Tools.", [
        ("'Clip' / 'Clipp'", "[ACTION:CLIP_TWITCH] - postet '!clip' im Chat"),
        ("'Clip das' / 'Schneid das raus'", "[ACTION:CLIP_LAST_N] [ACTION:CLIP_TWITCH] - OBS Replay UND Twitch-Clip"),
        ("'Clipp die letzten Sekunden'", "[ACTION:CLIP_LAST_N] - nur OBS Replay-Buffer-Save"),
        ("'Native Twitch-Clip'", "[ACTION:CLIP] - Helix /clips (letzte ~30s)"),
        ("'Marker hier' / 'Marker Boss-Fight'", "[ACTION:STREAM_MARKER] beschreibung - Helix /streams/markers, max 140 Zeichen"),
        ("'Mach mir die VOD-Description'", "[ACTION:VOD_DESCRIPTION] - Timestamp-Liste der Auto-Clip-Highlights"),
        ("'Stream-Highlights' / 'Was war heute geil'", "[ACTION:VOD_HIGHLIGHTS] - aktuelle Session (in-memory)"),
        ("'Wochen-Highlights' / 'Was lief diese Woche?'", "[ACTION:WEEK_HIGHLIGHTS] [tage] - Helix /clips letzte 7 Tage (default), sortiert by views, schreibt Vault Week-Highlights/<KW>.md. Optional: Anzahl Tage 1-60"),
        ("'Top-Clips letzte 14 Tage'", "[ACTION:WEEK_HIGHLIGHTS] 14"),
        ("'Tweet-Thread fuer den Stream'", "[ACTION:TWEET_THREAD]"),
        ("'Mach das Stream-Resumee'", "[ACTION:STREAM_SUMMARY] - Vault Stream-VODs/<datum>-digest.md"),
    ]),
    ("Twitch: Chat-Interaktion", "Liest aus Twitch-Chat-Buffer.", [
        ("'Was geht im Chat?' / 'Wie ist die Stimmung?'", "[ACTION:CHAT_MOOD]"),
        ("'Naechste Chatfrage' / 'Was wird gefragt?'", "[ACTION:CHAT_QUESTION] - Queue von '?'-Messages"),
    ]),
    ("Twitch: Subathon", "Eigener Counter; ON resettet, OFF loggt Bilanz in Moments.md.", [
        ("'Subathon laeuft' / 'Subathon an'", "[ACTION:SUBATHON] on"),
        ("'Subathon-Stand'", "[ACTION:SUBATHON] status"),
        ("'Subathon aus' / 'Subathon Ende'", "[ACTION:SUBATHON] off"),
    ]),
    ("Twitch: Stream-Brain & Fokus", "Auto-Modus mit proaktiven Nudges.", [
        ("'Stream-Brain an' / 'Pass im Stream auf'", "[ACTION:STREAM_BRAIN] on - 5 Min Polling, 10 Min Cooldown"),
        ("'Stream-Brain aus'", "[ACTION:STREAM_BRAIN] off"),
        ("'Wachst du noch?'", "[ACTION:STREAM_BRAIN] status"),
        ("'Fokus-Modus an'", "[ACTION:FOCUS_MODE] on - weniger Sprach-Output"),
        ("'Wieder aktiv sein'", "[ACTION:FOCUS_MODE] off"),
    ]),
    ("Twitch: Co-Streamer & Loyalty", "Community-Listen.", [
        ("'Add NAME zur Co-Streamer-Liste'", "[ACTION:CO_STREAM] add NAME"),
        ("'Remove NAME'", "[ACTION:CO_STREAM] remove NAME"),
        ("'Wer ist Co-Streamer?'", "[ACTION:CO_STREAM] list"),
        ("'Co-Streamer-Liste leeren'", "[ACTION:CO_STREAM] clear"),
        ("'Wer kommt am haeufigsten?'", "[ACTION:LOYALTY]"),
        ("'Top 5 Loyale'", "[ACTION:LOYALTY] 5"),
        ("'Zieh 3 Gewinner'", "[ACTION:WHEEL] 3 - Random aus letzten 5 Min Chattern"),
        ("'Zieh einen aus den letzten 10 Min'", "[ACTION:WHEEL] 1 | 10"),
    ]),
    ("Twitch: User-Memory", "Long-Term-Memory pro Chatter, max 20 Notes/User.", [
        ("'Merk dir zu @Anna dass sie umzieht'", "[ACTION:REMEMBER_USER] Anna | zieht gerade um"),
        ("'Was weiss ich ueber @Anna?'", "[ACTION:RECALL_USER] Anna - liest letzte 10 Notes"),
        ("'Vergiss alles ueber @X'", "[ACTION:FORGET_USER] X - NUR auf explizite Anweisung"),
    ]),
    ("Twitch: Quotes", "Chat-Highlights persistent. Speicher quotes.json.", [
        ("'Quote: <text> von <source>'", "[ACTION:QUOTE] add <text> | <source>"),
        ("'Lies Quote 5'", "[ACTION:QUOTE] get 5"),
        ("'Random Quote'", "[ACTION:QUOTE] random"),
        ("'Wieviele Quotes hab ich'", "[ACTION:QUOTE] count"),
    ]),
    ("Twitch: Mod-Aktionen", "ACHTUNG: nur auf explizite Anweisung. Helix /moderation.", [
        ("'Time-out @user 5 Min'", "[ACTION:MOD_TIMEOUT] user | 300 | grund"),
        ("'Ban @user wegen X'", "[ACTION:MOD_BAN] user | X"),
        ("'Unban @user'", "[ACTION:MOD_UNBAN] user"),
        ("'Mach NAME zum VIP'", "[ACTION:VIP_ADD] NAME"),
        ("'Nimm NAME VIP weg'", "[ACTION:VIP_REMOVE] NAME"),
        ("'Mach NAME zum Mod'", "[ACTION:MOD_ADD] NAME"),
        ("'Demote NAME'", "[ACTION:MOD_REMOVE] NAME"),
    ]),
    ("Persona, CBT, Conversation Modes", "Tonfall + temporaere Modi.", [
        ("'Sei mal formell'", "[ACTION:PERSONA] formal"),
        ("'Locker bleiben'", "[ACTION:PERSONA] casual"),
        ("'Murdock, CBT' / 'Lass uns reflektieren'", "[ACTION:CBT] start - 7-Schritt-Reflexion: Situation/Gedanke/Gefuehl/Pro/Contra/Ausgewogen/Action"),
        ("(innerhalb CBT)", "[ACTION:CBT] <antwort>"),
        ("'Mach mal Devil's Advocate'", "[ACTION:MODE] devil"),
        ("'Was waere wenn...?'", "[ACTION:MODE] wasware"),
        ("'Erklaer das wie 5'", "[ACTION:MODE] eli5"),
        ("'Bedtime Story'", "[ACTION:MODE] storytime"),
        ("'Frag mich was'", "[ACTION:MODE] memo"),
        ("'Lern-Modus'", "[ACTION:MODE] lern"),
        ("'Lass uns streiten'", "[ACTION:MODE] konflikt"),
        ("'Coach mich aus dem Journal'", "[ACTION:MODE] self-audit"),
        ("'Modus aus'", "[ACTION:MODE] off"),
    ]),
    ("Code & Git", "Diff-Erklaerung.", [
        ("'Erklaer mir den letzten Commit'", "[ACTION:GIT_DIFF] - HEAD~1..HEAD"),
        ("'Was steht in staged?'", "[ACTION:GIT_DIFF] --staged"),
        ("'Diff feature gegen main'", "[ACTION:GIT_DIFF] main..feature"),
    ]),
    ("System & Diagnose", "Self-Check + Skills/Routinen-Vorschlaege.", [
        ("'Wie stehst du?'", "[ACTION:STATUS] - Modul-Health (Stream-Brain, Reminders, OBS, Twitch, DB)"),
        ("'Was hast du heute gemacht?'", "[ACTION:STATUS] today"),
        ("'Erkennst du Muster bei mir?'", "[ACTION:ROUTINE_SUGGEST] - Analysiert 14 Tage Action-History"),
        ("'Welche Skills nutze ich am meisten?'", "[ACTION:SKILL_SUGGEST]"),
        ("'Erstell einen Skill X (Beschreibung)'", "[ACTION:CREATE_SKILL] name | beschreibung"),
        ("'Antworte automatisch auf X mit Y'", "[ACTION:CMD_BUILDER] pattern=X | answer=Y - FAQ erweitern"),
    ]),
    ("Skills & Workflows", "Plugin-Layer.", [
        ("(Skill-Name + Kontext)", "[ACTION:SKILL] name | kontext - Liste vorhandener Skills wird im System-Prompt eingeblendet"),
        ("(Workflow-Name)", "[ACTION:WORKFLOW] name | optional-payload - Triggert n8n-Webhook"),
        ("(Routine-Name)", "[ACTION:ROUTINE] name - Multi-Step aus routines.json"),
    ]),
    ("Pause / Resume", "Direkt-Hotwords (von Python geparst, kein LLM).", [
        ("'Pause' / 'Schluss' / 'Aus'", "Setzt _paused=True - Murdock dropped alle Messages still"),
        ("'Murdock activate'", "Resume + voller Greet (Wetter, Charakter-Kalibrierung)"),
    ]),
]


# ---------------------------------------------------------------------------
# C) CHAT-!-COMMANDS (Twitch-Bot, 5s Cooldown pro Command)
# ---------------------------------------------------------------------------
CHAT_COMMANDS = [
    ("Bot-Befehle", "Murdock-Bot beantwortet direkt im Chat (kein LLM-Roundtrip).", [
        ("!uptime", "Wie lange laeuft der Stream (Helix /streams)"),
        ("!title", "Aktueller Stream-Titel + Kategorie"),
        ("!followage [@user]", "Wie lange folgt der User schon (Helix /users/follows)"),
        ("!song", "Aktueller Track via Windows Media Controls"),
        ("!quote [N]", "N = Quote-Nr; ohne Argument = Random aus quotes.json"),
    ]),
    ("Murdock-Trigger", "Anrede an den vollen Murdock-Flow.", [
        ("!murdock <text>", "Triggert Haiku-Antwort (Voice + Visual + optional Chat-Post). Cooldown 30s, konfigurierbar via chat_command/chat_cooldown_secs in config.json"),
    ]),
    ("FAQ-Auto-Antworten (faq.json)", "Regex-Match auf neue Chat-Messages, ohne LLM.", [
        ("Welcher PC / GPU / Setup", "Antwort: 'Setup: Ryzen 7 5700X + RTX 4060 + 128 GB RAM. Mehr Details im !specs'"),
        ("Welches Spiel / Game", "Antwort: 'Aktuell GTA V RP auf RageMP. Andere Games rotieren je nach Lust.'"),
        ("Wie/Wo Discord / Server", "Antwort: 'Discord-Link in der Channel-Beschreibung - schau unten.'"),
    ]),
]


# ---------------------------------------------------------------------------
# D) AUTO-TRIGGER (Reactive, ohne expliziten Befehl)
# ---------------------------------------------------------------------------
AUTO_TRIGGERS = [
    ("Twitch-Events (EventSub)", "Personalisierte Reaktionen via LLM (nicht Template).", [
        ("Sub / Erst-Sub", "Voice + Chat-Dank, Haiku-generiert"),
        ("Resub", "Wuerdigt Monatsanzahl, Easter Egg bei 3/6/12 Monate-Meilenstein"),
        ("Subgift", "Dank fuer Geschenk-Sub"),
        ("Bits / Cheer", "Reaktion abhaengig von Bits-Menge"),
        ("Raid", "Begruessung mit Viewer-Count + Auto-Shoutout (!so @raider, 60s Cooldown)"),
        ("Hype-Train (3+ Subs in 120s)", "Nudge an Streamer + Auto-Clip"),
    ]),
    ("Auto-Greet", "Erkennt First-Time, Returning, Comeback. 5s globaler Greet-Cooldown.", [
        ("Erste Nachricht ueberhaupt", "Personalisierter First-Time-Welcome (LLM-generiert)"),
        ("Nachricht nach 6h+ Pause", "Murdock referenziert die letzte Frage des Users"),
        ("Nachricht nach 30+ Tagen", "Besonders warmer Comeback-Tone"),
    ]),
    ("Auto-Clip bei Mood-Spike", "Triggert ohne Streamer-Eingriff.", [
        ("3+ Hype-Messages von verschiedenen Usern in <2 Min", "OBS Replay-Save + Twitch-Clip + Eintrag in Session-Highlights"),
    ]),
    ("Auto-Slow-Mode", "Nur aktiv wenn Stream-Brain ON. 60s Cooldown zwischen Aenderungen.", [
        ("Chat-Rate >= Threshold (~30/min)", "Sendet '/slow 120' (120s Slow-Mode)"),
        ("Chat-Rate wieder normal", "Sendet '/slowoff'"),
    ]),
    ("Discord Live-Ping", "Pollt Helix /streams alle 60s.", [
        ("Stream geht Live", "Embed in Discord-Channel mit Title + Thumbnail + Viewer-Count (braucht discord_live_webhook)"),
    ]),
    ("Auto-Summary bei Stream-Ende", "Live -> Offline Uebergang via Helix-Polling.", [
        ("Stream-Offline detected", "Markdown-Digest in Vault Stream-VODs/<datum>-digest.md"),
        ("Optional", "Discord-Post mit Digest"),
    ]),
    ("Loyalty-Tracking", "Kein expliziter Befehl noetig.", [
        ("(automatisch)", "stream_count steigt 1x pro User pro Stream wenn er aktiv chattet"),
    ]),
    ("Chat-Frage-Queue", "Sammelt fuer ACTION:CHAT_QUESTION.", [
        ("Nachricht mit '?'", "Wird in die Queue aufgenommen"),
    ]),
]


# ---------------------------------------------------------------------------
# E) ROUTINEN (routines.json)
# ---------------------------------------------------------------------------
ROUTINES = [
    ("stream-start", "OBS Starting Soon + Musik pause", "Trigger: 'Stream startet' / 'Los geht's'"),
    ("stream-ende", "OBS Ending + Musik leiser 5", "Trigger: 'Schluss fuer heute' / 'Stream vorbei'"),
    ("fokus", "Stream-Brain off + Musik leiser 3 + Screen-Watch start", "Trigger: 'Fokus' / 'Konzentriert mich'"),
]


# ---------------------------------------------------------------------------
# F) SCHRIFTLICHE EINGABEWEGE / API
# ---------------------------------------------------------------------------
INPUT_PATHS = [
    ("WebSocket /ws", "Browser-WebUI -> JSON {text: '...'}. Selbe Pipeline wie Voice."),
    ("HTTP POST /utterance", "STT-Daemon (hotkey-daemon, desktop.py) -> JSON {text: '...'}"),
    ("HTTP POST /trigger", "Externer Hotkey-Daemon -> Browser zeigt Listening-Orb (visual feedback)"),
    ("Twitch IRC Chat", "!murdock <text> als Trigger fuer vollen Flow (chat_command in config)"),
]


# ---------------------------------------------------------------------------
# PDF-Generierung
# ---------------------------------------------------------------------------

def _ascii(s: str) -> str:
    return (s.replace("—", "-")
             .replace("–", "-")
             .replace("‘", "'")
             .replace("’", "'")
             .replace("“", '"')
             .replace("”", '"')
             .replace("…", "...")
             .replace("ü", "ue")
             .replace("ö", "oe")
             .replace("ä", "ae")
             .replace("Ü", "Ue")
             .replace("Ö", "Oe")
             .replace("Ä", "Ae")
             .replace("ß", "ss"))


class PDF(FPDF):
    def header(self):
        self.set_font("Helvetica", "B", 16)
        self.set_text_color(40, 40, 40)
        self.cell(0, 10, "Murdock Dunkin - Komplett-Cheatsheet", new_x="LMARGIN", new_y="NEXT", align="L")
        self.set_font("Helvetica", "", 9)
        self.set_text_color(120, 120, 120)
        self.cell(0, 5, f"Stand: {date.today().isoformat()} - alle Sprach- und Schrift-Befehle", new_x="LMARGIN", new_y="NEXT")
        self.ln(2)

    def footer(self):
        self.set_y(-12)
        self.set_font("Helvetica", "I", 8)
        self.set_text_color(150, 150, 150)
        self.cell(0, 8, f"Seite {self.page_no()}", align="C")

    def section_title(self, txt, color):
        if self.get_y() > 250:
            self.add_page()
        self.set_fill_color(*color)
        self.set_text_color(255, 255, 255)
        self.set_font("Helvetica", "B", 13)
        self.cell(0, 9, "  " + _ascii(txt), new_x="LMARGIN", new_y="NEXT", fill=True)
        self.ln(2)

    def subsection_title(self, txt, desc=""):
        if self.get_y() > 260:
            self.add_page()
        self.set_text_color(20, 20, 20)
        self.set_font("Helvetica", "B", 11)
        self.cell(0, 7, _ascii(txt), new_x="LMARGIN", new_y="NEXT")
        if desc:
            self.set_font("Helvetica", "I", 8)
            self.set_text_color(90, 90, 90)
            self.multi_cell(0, 4, _ascii(desc))
        self.ln(1)

    def cmd_row(self, trigger, action):
        if self.get_y() > 275:
            self.add_page()
        self.set_x(self.l_margin)
        self.set_text_color(0, 80, 160)
        self.set_font("Helvetica", "B", 9)
        self.multi_cell(0, 5, _ascii(trigger))
        self.set_x(self.l_margin)
        self.set_text_color(50, 50, 50)
        self.set_font("Helvetica", "", 9)
        self.multi_cell(0, 4.5, "  " + _ascii(action))
        self.ln(1)

    def routine_row(self, name, steps, trigger):
        if self.get_y() > 265:
            self.add_page()
        self.set_x(self.l_margin)
        self.set_text_color(0, 80, 160)
        self.set_font("Helvetica", "B", 10)
        self.multi_cell(0, 5, _ascii(f"[ACTION:ROUTINE] {name}"))
        self.set_x(self.l_margin)
        self.set_text_color(50, 50, 50)
        self.set_font("Helvetica", "", 9)
        self.multi_cell(0, 5, _ascii(f"  Steps: {steps}"))
        self.set_x(self.l_margin)
        self.set_text_color(90, 90, 90)
        self.set_font("Helvetica", "I", 8)
        self.multi_cell(0, 4, _ascii(f"  {trigger}"))
        self.ln(1.5)


pdf = PDF(orientation="P", unit="mm", format="A4")
pdf.set_auto_page_break(auto=True, margin=15)
pdf.add_page()

# A) Wake-Words & Hotkeys
pdf.section_title("A) Wake-Words & Trigger", (90, 90, 110))
for sub_title, sub_desc, cmds in TRIGGERS:
    pdf.subsection_title(sub_title, sub_desc)
    for trig, act in cmds:
        pdf.cmd_row(trig, act)
    pdf.ln(2)

pdf.ln(2)

# B) Voice-Commands
pdf.section_title("B) Sprachbefehle (per Voice)", (60, 110, 180))
for sub_title, sub_desc, cmds in VOICE_COMMANDS:
    pdf.subsection_title(sub_title, sub_desc)
    for trig, act in cmds:
        pdf.cmd_row(trig, act)
    pdf.ln(2)

pdf.ln(2)

# C) Chat-!-Commands
pdf.section_title("C) Twitch-Chat-Befehle (geschrieben)", (180, 60, 80))
for sub_title, sub_desc, cmds in CHAT_COMMANDS:
    pdf.subsection_title(sub_title, sub_desc)
    for trig, act in cmds:
        pdf.cmd_row(trig, act)
    pdf.ln(2)

pdf.ln(2)

# D) Auto-Trigger
pdf.section_title("D) Auto-Trigger (reagieren ohne expliziten Befehl)", (180, 130, 60))
for sub_title, sub_desc, cmds in AUTO_TRIGGERS:
    pdf.subsection_title(sub_title, sub_desc)
    for trig, act in cmds:
        pdf.cmd_row(trig, act)
    pdf.ln(2)

pdf.ln(2)

# E) Routinen
pdf.section_title("E) Routinen (routines.json - Multi-Step)", (60, 140, 100))
for name, steps, trigger in ROUTINES:
    pdf.routine_row(name, steps, trigger)
pdf.ln(2)

# F) Eingabewege
pdf.section_title("F) Eingabewege / API-Endpoints", (110, 80, 140))
for path, desc in INPUT_PATHS:
    pdf.set_text_color(0, 80, 160)
    pdf.set_font("Helvetica", "B", 10)
    pdf.cell(0, 5, _ascii(path), new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(50, 50, 50)
    pdf.set_font("Helvetica", "", 9)
    pdf.multi_cell(0, 5, _ascii(desc))
    pdf.ln(1)

# Footer-Hinweis
pdf.ln(4)
pdf.set_text_color(120, 120, 120)
pdf.set_font("Helvetica", "I", 8)
pdf.multi_cell(0, 4, _ascii(
    "Hinweise: [ACTION:*] sind interne Tags die der LLM (Claude Haiku) emittiert; Python parst sie und fuehrt sie aus. "
    "Voice-Commands erwarten KEIN Markdown - der Sprach-Antwort-Teil wird vorgelesen, der ACTION-Teil still ausgefuehrt. "
    "Helix-Aktionen (TWITCH_TITLE, STREAM_STATS, POLL, COMMERCIAL, MOD_*) brauchen twitch_helix_token + twitch_broadcaster_id "
    "+ twitch_client_id in config.json. OBS-Aktionen brauchen WebSocket auf 127.0.0.1:4455 (OBS 28+). "
    "Notion-Aktionen brauchen notion_token + notion_inbox_page_id."
))

pdf.output(OUT)
print(f"OK: {OUT}")
