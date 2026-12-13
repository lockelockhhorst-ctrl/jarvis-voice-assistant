"""Generiert eine PDF-Cheatsheet aller Twitch-/Stream-Befehle.
Sortiert nach: Was die Chatter koennen vs Was der Streamer (Sprach-Befehl an Murdock) kann."""

from fpdf import FPDF
from datetime import date

OUT = r"c:\Users\pasca\Documents\jarvis-voice-assistant\twitch-cheatsheet.pdf"

CHATTER = [
    ("Bot-Befehle (von Murdock direkt beantwortet)", "Murdock-Bot reagiert in Echtzeit auf folgende !-Befehle (5s Cooldown pro Befehl).", [
        ("!uptime", "Antwortet wie lange Stream schon laeuft (via Helix)"),
        ("!title", "Antwortet aktueller Stream-Titel + Kategorie"),
        ("!followage [@user]", "Antwortet wie lange der User schon folgt (eigener User wenn kein Argument)"),
        ("!song", "Antwortet aktueller Track (via Windows Media Controls, falls verfuegbar)"),
        ("!quote [N]", "N = Quote-Nummer; ohne Argument = Random Quote aus quotes.json"),
    ]),
    ("FAQ-Auto-Antworten", "Murdock antwortet automatisch im Chat auf bestimmte Fragen. Setup in faq.json.", [
        ("Welcher PC / GPU / Hardware / Setup", "Setup: Ryzen 7 5700X + RTX 4060 + 128 GB RAM. Mehr Details im !specs"),
        ("Welches Spiel / Game / Was spielst du", "Aktuell GTA V RP auf RageMP. Andere Games rotieren je nach Lust."),
        ("Wie/Wo Discord / Server", "Discord-Link in der Channel-Beschreibung - schau unten."),
    ]),
    ("Auto-Greet First-Time + Returning + Comeback", "Murdock erkennt First-Timer, Wiederkehrende (>6h), und Comeback-Chatter (>30 Tage Pause) und begruesst kontextbezogen.", [
        ("Erste Nachricht ueberhaupt", "Personalisierter First-Time-Greeter (Welcome-Pack)"),
        ("Nachricht nach 6h+ Pause", "Murdock referenziert die letzte Frage des Users"),
        ("Nachricht nach 30+ Tagen", "Besonders warmer Comeback-Tone ('schoen dich wieder zu sehen')"),
    ]),
    ("Loyalty-Tracking", "Pro Stream-Anwesenheit wird ein Counter hochgezaehlt (chat_users.stream_count). Streamer kann via 'Murdock, Top Loyalty' abrufen.", [
        ("(automatisch)", "Stream_count steigt 1x pro User pro Stream wenn er aktiv chattet"),
    ]),
    ("Chat-Frage-Queue", "Nachrichten mit '?' werden automatisch gesammelt. Streamer kann sie mit 'Murdock, naechste Frage' abrufen.", [
        ("Frage mit ?", "Wird in die Queue aufgenommen"),
    ]),
    ("Sub / Resub / Bits / Raid", "Murdock reagiert akustisch + visuell auf Twitch-Events.", [
        ("Sub", "Murdock dankt mit personalisiertem Satz im Chat + via Stimme"),
        ("Resub", "Wuerdigt Monatsanzahl, ggf. Easter Egg bei Meilensteinen (3/6/12 Monate)"),
        ("Bits / Cheer", "Reaktion abhaengig von Bits-Menge"),
        ("Raid", "Begruesst Raider mit Viewer-Count-spezifischer Reaktion + Auto-Shoutout (!so)"),
        ("Hype Train", "Nudge an Streamer ab Sub-Schwelle innerhalb Zeitfenster"),
    ]),
    ("Auto-Slow-Mode", "Bei zu hoher Chat-Rate aktiviert sich Slow-Mode automatisch (gated hinter Stream-Brain).", [
        ("(automatisch)", "Slow-Mode an wenn Rate >= Threshold, aus wenn wieder ruhig"),
    ]),
    ("Auto-Clip bei Mood-Spike", "Wenn viele Hype-Messages von verschiedenen Usern in kurzem Fenster: OBS-Replay + Twitch-Clip auto.", [
        ("(automatisch)", "Triggert ohne Streamer-Eingriff bei Chat-Eskalation"),
    ]),
    ("Discord-Live-Ping bei Stream-Start", "Wenn discord_live_webhook in config.json gesetzt ist: Murdock postet bei Stream-Start automatisch in den Discord-Channel.", [
        ("(automatisch)", "Pollt Helix /streams alle 60s, postet beim Live-Start"),
    ]),
    ("Auto-Summary bei Stream-Ende", "Wenn der Stream offline geht: Markdown-Digest mit Stats + Highlights wird in Vault Stream-VODs/<datum>-digest.md gespeichert.", [
        ("(automatisch)", "Triggert beim live -> offline Uebergang via Helix-Polling"),
    ]),
]

STREAMER = [
    ("Clipping", "", [
        ("'Clip'", "ACTION:CLIP_TWITCH — postet !clip im Twitch-Chat"),
        ("'Clip das' / 'Schneid das raus'", "ACTION:CLIP_LAST_N + CLIP_TWITCH — OBS-Replay-Buffer + Twitch-Clip"),
    ]),
    ("Chat-Interaktion", "", [
        ("'Was geht im Chat?' / 'Wie ist die Stimmung?'", "ACTION:CHAT_MOOD — fasst Stimmung + Themen zusammen"),
        ("'Naechste Chatfrage' / 'Was fragen die'", "ACTION:CHAT_QUESTION — liest naechste Frage aus Queue"),
    ]),
    ("Stream-Brain (Auto-Modus)", "Murdock pollt alle 5 Min Twitch-Chat + Voice und nudgt proaktiv (Cooldown 10 Min).", [
        ("'Stream-Brain an' / 'Pass im Stream auf'", "ACTION:STREAM_BRAIN on"),
        ("'Stream-Brain aus'", "ACTION:STREAM_BRAIN off"),
        ("'Wachst du noch'", "ACTION:STREAM_BRAIN status"),
    ]),
    ("OBS-Steuerung", "Steuert OBS Studio per Sprache.", [
        ("'Schalt auf Szene Brb'", "ACTION:OBS scene Brb"),
        ("'Welche Szenen gibt's?'", "ACTION:OBS scenes"),
        ("'Aufnahme starten/stoppen'", "ACTION:OBS record start/stop/toggle"),
        ("'Stream starten/stoppen'", "ACTION:OBS stream start/stop/toggle"),
        ("'Mute mich' / 'Mikrofon stumm'", "ACTION:OBS mic mute"),
        ("'Unmute' / 'Mikrofon an'", "ACTION:OBS mic unmute"),
        ("'Source NAME show/hide'", "ACTION:OBS source NAME show|hide|toggle"),
    ]),
    ("Twitch-Title + Kategorie", "Aendert Stream-Titel/Spielkategorie via Helix API. Braucht twitch_helix_token + broadcaster_id + client_id in config.json.", [
        ("'Setz den Titel auf X'", "ACTION:TWITCH_TITLE title=X"),
        ("'Wechsel auf Just Chatting'", "ACTION:TWITCH_TITLE category=Just Chatting"),
        ("'Titel und Kategorie umstellen'", "ACTION:TWITCH_TITLE title=X; category=Y"),
    ]),
    ("Stream-Stats", "Twitch-Helix Live-Stats (Viewer, Follower, Subs).", [
        ("'Stream-Zahlen' / 'Wieviele Viewer'", "ACTION:STREAM_STATS"),
    ]),
    ("Game-Detection", "Vision-Call: erkennt aktuelles Spiel + schlaegt Twitch-Titel vor.", [
        ("'Was spiel ich grad?' / 'Erkenn das Game'", "ACTION:GAME_DETECT"),
    ]),
    ("Subathon-Modus", "Eigener Counter fuer Subs/Resubs/Gifts/Bits. ON resettet, OFF loggt Bilanz in Moments.md.", [
        ("'Subathon laeuft' / 'Subathon an'", "ACTION:SUBATHON on"),
        ("'Subathon-Stand'", "ACTION:SUBATHON status"),
        ("'Subathon aus' / 'Subathon Ende'", "ACTION:SUBATHON off"),
    ]),
    ("Co-Streamer-Liste", "Pflegt Liste von Mit-Streamern, die Murdock im Chat priorisiert behandelt.", [
        ("'Add NAME zur Co-Streamer-Liste'", "ACTION:CO_STREAM add NAME"),
        ("'Remove NAME'", "ACTION:CO_STREAM remove NAME"),
        ("'Wer ist Co-Streamer?'", "ACTION:CO_STREAM list"),
        ("'Co-Streamer-Liste leeren'", "ACTION:CO_STREAM clear"),
    ]),
    ("VOD-Tools", "", [
        ("'Mach mir die VOD-Description'", "ACTION:VOD_DESCRIPTION — generiert Timestamp-Liste der Auto-Clip-Highlights"),
        ("'Stream-Highlights' / 'Was war heute geil'", "ACTION:VOD_HIGHLIGHTS — Zusammenfassung der Mood-Spike-Momente"),
    ]),
    ("Tweet-Thread (Auto-Cross-Posting)", "", [
        ("'Tweet-Thread fuer den Stream'", "ACTION:TWEET_THREAD — generiert mehrteiligen Twitter-Thread aus VOD-Highlights"),
    ]),
    ("Streak-Heatmap", "ASCII-28-Tage-Mosaik der Stream-Aktivitaet aus trackers.json.", [
        ("'Zeig die Streak-Heatmap'", "ACTION:STREAK_HEATMAP"),
    ]),
    ("Musik-Steuerung (waehrend Stream)", "Steuert Spotify oder Default-Mediaplayer.", [
        ("'Pausier die Musik'", "ACTION:MUSIC pause"),
        ("'Naechster Song' / 'Skip'", "ACTION:MUSIC skip"),
        ("'Lauter [N]' / 'Leiser [N]'", "ACTION:MUSIC lauter|leiser N"),
        ("'Stumm'", "ACTION:MUSIC mute"),
        ("'Spiel meine Stream-Playlist'", "ACTION:MUSIC track (default aus config.spotify_track)"),
        ("'Spiel was Ruhiges, Lo-Fi'", "ACTION:MUSIC track lo-fi chill"),
    ]),
    ("CMD-Builder (FAQ erweitern)", "Du kannst Murdock per Sprache neue FAQ-Eintraege hinzufuegen lassen.", [
        ("'Antworte automatisch auf X mit Y'", "ACTION:CMD_BUILDER pattern=X | answer=Y"),
    ]),
    ("Stream-Marker (VOD-Bookmark)", "Setzt einen Bookmark in der laufenden VOD via Helix /streams/markers (max 140 Zeichen).", [
        ("'Marker hier' / 'Marker setzen'", "ACTION:STREAM_MARKER <description>"),
        ("'Murdock, Marker Boss-Fight'", "ACTION:STREAM_MARKER Boss-Fight"),
    ]),
    ("Werbung (Commercial)", "Startet Twitch-Werbe-Pause via Helix. 30-180s in 30s-Schritten.", [
        ("'Werbe-Pause'", "ACTION:COMMERCIAL (default 60s)"),
        ("'90 Sekunden Werbung'", "ACTION:COMMERCIAL 90"),
    ]),
    ("Mod-Aktionen (Voice mit Bestaetigung)", "Achtung: nur auf explizite Anweisung. Helix /moderation/bans.", [
        ("'Time-out @user 5 Minuten'", "ACTION:MOD_TIMEOUT user | 300 | grund"),
        ("'Ban @user wegen X'", "ACTION:MOD_BAN user | X"),
        ("'Unban @user'", "ACTION:MOD_UNBAN user"),
    ]),
    ("Stream-Summary-Digest", "Markdown-Digest mit Helix-Stats + Highlights + Tracker-Eintraegen. Speichert in Vault Stream-VODs/<datum>-digest.md.", [
        ("'Mach das Stream-Resumee'", "ACTION:STREAM_SUMMARY (auto bei Stream-Ende)"),
    ]),
    ("Quote-System", "Quote-Manager fuer Chat-Highlights. Speicher: quotes.json. Chatter koennen per !quote N oder !quote (random) abrufen.", [
        ("'Quote: <text> von <source>'", "ACTION:QUOTE add <text> | <source>"),
        ("'Random Quote'", "ACTION:QUOTE random"),
        ("'Lies Quote 5'", "ACTION:QUOTE get 5"),
        ("'Wie viele Quotes hab ich'", "ACTION:QUOTE count"),
    ]),
    ("Loyalty (Top-Chatter)", "Top-N Loyalty-Streak basierend auf stream_count + interaction_count.", [
        ("'Wer kommt am haeufigsten'", "ACTION:LOYALTY"),
        ("'Top 5 Loyale'", "ACTION:LOYALTY 5"),
    ]),
    ("Fokus / Lurker-Mode", "Murdock haelt sich zurueck (weniger Sprach-Output). Toggle.", [
        ("'Fokus-Mode an'", "ACTION:FOCUS_MODE on"),
        ("'Wieder voll dabei'", "ACTION:FOCUS_MODE off"),
    ]),
]


class PDF(FPDF):
    def header(self):
        self.set_font("Helvetica", "B", 16)
        self.set_text_color(40, 40, 40)
        self.cell(0, 10, "Murdock Twitch-Cheatsheet", new_x="LMARGIN", new_y="NEXT", align="L")
        self.set_font("Helvetica", "", 9)
        self.set_text_color(120, 120, 120)
        self.cell(0, 5, f"Stand: {date.today().isoformat()} - pucinhlocke", new_x="LMARGIN", new_y="NEXT")
        self.ln(2)

    def footer(self):
        self.set_y(-12)
        self.set_font("Helvetica", "I", 8)
        self.set_text_color(150, 150, 150)
        self.cell(0, 8, f"Seite {self.page_no()}", align="C")

    def section_title(self, txt, color):
        self.set_fill_color(*color)
        self.set_text_color(255, 255, 255)
        self.set_font("Helvetica", "B", 13)
        self.cell(0, 9, "  " + _ascii(txt), new_x="LMARGIN", new_y="NEXT", fill=True)
        self.ln(2)

    def subsection_title(self, txt, desc=""):
        self.set_text_color(20, 20, 20)
        self.set_font("Helvetica", "B", 11)
        self.cell(0, 7, _ascii(txt), new_x="LMARGIN", new_y="NEXT")
        if desc:
            self.set_font("Helvetica", "I", 8)
            self.set_text_color(90, 90, 90)
            self.multi_cell(0, 4, _ascii(desc))
        self.ln(1)

    def cmd_row(self, trigger, action):
        trigger = _ascii(trigger)
        action = _ascii(action)
        self.set_text_color(0, 80, 160)
        self.set_font("Helvetica", "B", 9)
        self.multi_cell(85, 5, trigger, new_x="RIGHT", new_y="LAST")
        self.set_text_color(50, 50, 50)
        self.set_font("Helvetica", "", 9)
        self.multi_cell(0, 5, action)
        self.ln(0.5)


def _ascii(s: str) -> str:
    return (s.replace("—", "-")
             .replace("–", "-")
             .replace("‘", "'")
             .replace("’", "'")
             .replace("“", '"')
             .replace("”", '"')
             .replace("…", "..."))


pdf = PDF(orientation="P", unit="mm", format="A4")
pdf.set_auto_page_break(auto=True, margin=15)
pdf.add_page()

# Chatter-Bereich
pdf.section_title("Was die Chatter koennen", (180, 60, 80))
for sub_title, sub_desc, cmds in CHATTER:
    pdf.subsection_title(sub_title, sub_desc)
    for trigger, action in cmds:
        pdf.cmd_row(trigger, action)
    pdf.ln(2)

pdf.ln(4)

# Streamer-Bereich
pdf.section_title("Was du (Streamer) per Stimme kannst", (60, 110, 180))
for sub_title, sub_desc, cmds in STREAMER:
    if pdf.get_y() > 250:
        pdf.add_page()
    pdf.subsection_title(sub_title, sub_desc)
    for trigger, action in cmds:
        pdf.cmd_row(trigger, action)
    pdf.ln(2)

# Footer Hinweis
pdf.ln(4)
pdf.set_text_color(120, 120, 120)
pdf.set_font("Helvetica", "I", 8)
pdf.multi_cell(0, 4, _ascii(
    "Hinweise: Streamer-Befehle sind Sprach-Trigger an Murdock - die ACTION:* sind interne Tags die der LLM emittiert. "
    "Helix-API-Befehle (TWITCH_TITLE, STREAM_STATS) brauchen twitch_helix_token + twitch_broadcaster_id + twitch_client_id "
    "in config.json. !clip wird vom Firebot-Bot in deinem Twitch-Chat verarbeitet, nicht von Murdock direkt."
))

pdf.output(OUT)
print(f"OK: {OUT}")
