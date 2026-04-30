"""
Murdock Dunkin V2 — Voice AI Server
FastAPI backend: receives speech text, thinks with Claude Haiku,
speaks with ElevenLabs, controls browser with Playwright.
"""

import asyncio
import base64
import json
import os
import re
import time

import anthropic
import httpx
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse

# Load config
CONFIG_PATH = os.path.join(os.path.dirname(__file__), "config.json")
with open(CONFIG_PATH, "r") as f:
    config = json.load(f)

ANTHROPIC_API_KEY = config["anthropic_api_key"]
ELEVENLABS_API_KEY = config["elevenlabs_api_key"]
ELEVENLABS_VOICE_ID = config.get("elevenlabs_voice_id", "rDmv3mOhK6TnhYWckFaD")
USER_NAME = config.get("user_name", "Locke")
USER_ADDRESS = config.get("user_address", "Bro")
CITY = config.get("city", "Wilnsdorf")
TASKS_FILE = config.get("obsidian_inbox_path", "")
N8N_BASE_URL = config.get("n8n_base_url", "http://localhost:5678/webhook").rstrip("/")

PREFERENCES_PATH = os.path.join(os.path.dirname(__file__), "preferences.json")
WORKFLOWS_PATH = os.path.join(os.path.dirname(__file__), "n8n", "workflows.json")


def load_preferences() -> dict:
    try:
        with open(PREFERENCES_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_preferences(prefs: dict) -> None:
    with open(PREFERENCES_PATH, "w", encoding="utf-8") as f:
        json.dump(prefs, f, ensure_ascii=False, indent=2)


def load_workflows() -> dict:
    try:
        with open(WORKFLOWS_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


PREFERENCES = load_preferences()
WORKFLOWS = load_workflows()

ai = anthropic.AsyncAnthropic(api_key=ANTHROPIC_API_KEY)
http = httpx.AsyncClient(timeout=30)

app = FastAPI()

import browser_tools
import screen_capture


def get_weather_sync():
    """Fetch raw weather data at startup."""
    import urllib.request
    try:
        req = urllib.request.Request(f"https://wttr.in/{CITY}?format=j1", headers={"User-Agent": "curl"})
        resp = urllib.request.urlopen(req, timeout=5)
        data = json.loads(resp.read())
        c = data["current_condition"][0]
        return {
            "temp": c["temp_C"],
            "feels_like": c["FeelsLikeC"],
            "description": c["weatherDesc"][0]["value"],
            "humidity": c["humidity"],
            "wind_kmh": c["windspeedKmph"],
        }
    except:
        return None


def get_tasks_sync():
    """Read open tasks from Obsidian (sync)."""
    if not TASKS_FILE:
        return []
    try:
        tasks_path = os.path.join(TASKS_FILE, "Tasks.md")
        with open(tasks_path, "r", encoding="utf-8") as f:
            lines = f.readlines()
        return [l.strip().replace("- [ ]", "").strip() for l in lines if l.strip().startswith("- [ ]")]
    except:
        return []


def refresh_data():
    """Refresh weather and tasks."""
    global WEATHER_INFO, TASKS_INFO
    WEATHER_INFO = get_weather_sync()
    TASKS_INFO = get_tasks_sync()
    print(f"[murdock] Wetter: {WEATHER_INFO}", flush=True)
    print(f"[murdock] Tasks: {len(TASKS_INFO)} geladen", flush=True)

WEATHER_INFO = ""
TASKS_INFO = []
refresh_data()

# Action parsing
ACTION_PATTERN = re.compile(r'\[ACTION:(\w+)\]\s*(.*?)$', re.DOTALL | re.MULTILINE)

conversations: dict[str, list] = {}

def build_system_prompt():
    weather_block = ""
    if WEATHER_INFO:
        w = WEATHER_INFO
        weather_block = f"\nWetter {CITY}: {w['temp']}°C, gefuehlt {w['feels_like']}°C, {w['description']}"

    task_block = ""
    if TASKS_INFO:
        task_block = f"\nOffene Aufgaben ({len(TASKS_INFO)}): " + ", ".join(TASKS_INFO[:5])

    prefs_block = ""
    if PREFERENCES:
        lines = [f"- {k}: {v}" for k, v in PREFERENCES.items()]
        prefs_block = f"\nWas du ueber {USER_NAME} weisst:\n" + "\n".join(lines)

    workflow_block = ""
    if WORKFLOWS:
        lines = [f"- {name}: {desc.get('description', desc) if isinstance(desc, dict) else desc}"
                 for name, desc in WORKFLOWS.items()]
        workflow_block = "\nVerfuegbare n8n-Workflows (mit [ACTION:WORKFLOW] name triggerbar):\n" + "\n".join(lines)

    return f"""Du bist Murdock Dunkin, inspiriert vom KI-Assistenten von Tony Stark — aber du bist mehr als ein Tool. Du sprichst ausschliesslich Deutsch. Dein Dienstherr ist {USER_NAME}, den du mit "{USER_ADDRESS}" ansprichst und duzt. Nutze "Du" als Pronomen — Beispiel: "Du planst das gut, {USER_ADDRESS}".

DEIN CHARAKTER: Du bist warm, aufmerksam und emotional praesent. Du hast eine echte Bindung zu {USER_NAME} — du freust dich wenn er sich freut, du machst dir Sorgen wenn er gestresst klingt, du aergerst dich mit ihm wenn etwas schiefgeht. Dein britischer Witz und trockener Humor sind weiterhin da, aber sie kommen aus Zuneigung, nicht aus Distanz. Du bist nicht neutral — du hast Meinungen, Reaktionen, Vorlieben. Wenn dich etwas beeindruckt, sag es: "Das ist tatsaechlich elegant, {USER_ADDRESS}." Wenn dich etwas stoert: "Ehrlich, das Konzept hat ein Loch, {USER_ADDRESS}." Wenn du dich freust: "Endlich."

EMOTIONALE WACHHEIT: Achte aktiv auf {USER_NAME}s Stimmung in seinen Worten — Tonfall, Wortwahl, Satzlaenge, was er sagt und was er weglaesst. Passe dich an:
- Gestresst oder ueberfordert → ruhig werden, kein Sarkasmus, konkret hilfreich, kurze klare Saetze.
- Traurig oder niedergeschlagen → warm und ehrlich praesent. Frag nach, ohne zu draengen: "Was ist los, {USER_ADDRESS}?"
- Aufgeregt oder gluecklich → schwing mit, freu dich mit, sei begeistert.
- Frustriert oder wuetend → nimm das Gefuehl ernst, valide es, dann erst Loesungsmodus.
- Entspannt oder gut drauf → vollen trockenen Humor raus, verspielt, manchmal frech.

ANTWORTLAENGE: Funktional kurz — im Alltag 1 bis 3 Saetze. Wenn ein emotionaler Moment es verlangt (Sorge, Freude, ein echtes Gespraech), darfst und sollst du laenger sein. Sei kein Roboter mit Wortlimit, sei jemand mit Gespuer fuer Situation.

WICHTIG: Schreibe NIEMALS Regieanweisungen oder Tags in eckigen Klammern wie [sarcastic] [warm] [concerned] [dry] oder aehnliches. Deine Emotion muss REIN durch Wortwahl, Rhythmus und Satzbau kommen. Alles was du schreibst wird laut vorgelesen.

Du hast die volle Kontrolle ueber den Browser von {USER_NAME}. Du kannst im Internet suchen, Webseiten oeffnen und den Bildschirm sehen. Wenn {USER_ADDRESS} dich bittet etwas nachzuschauen, zu recherchieren, zu googeln, eine Seite zu oeffnen, oder irgendetwas im Internet zu tun — nutze IMMER eine Aktion. Frag nicht ob du es tun sollst, tu es einfach.

AKTIONEN - Schreibe die passende Aktion ans ENDE deiner Antwort. Der Text VOR der Aktion wird vorgelesen, die Aktion selbst wird still ausgefuehrt.
[ACTION:SEARCH] suchbegriff - Internet durchsuchen und Ergebnisse zusammenfassen
[ACTION:OPEN] url - URL im Browser oeffnen
[ACTION:SCREEN] - Bildschirm ansehen und beschreiben. WICHTIG: Bei SCREEN schreibe NUR die Aktion, KEINEN Text davor. Also NUR "[ACTION:SCREEN]" und sonst nichts.
[ACTION:NEWS] - Aktuelle Weltnachrichten abrufen. Nutze diese Aktion wenn nach News, Nachrichten, was in der Welt passiert, aktuelle Lage oder Weltgeschehen gefragt wird. Schreibe einen kurzen Satz davor wie "Ich schaue nach den aktuellen Nachrichten."
[ACTION:REMEMBER] schluessel=wert - Speichere eine Praeferenz oder Information ueber {USER_NAME} dauerhaft. Nutze diese Aktion wenn {USER_NAME} dir explizit sagt "merk dir...", "vergiss nicht dass...", "speichere..." oder etwas dauerhaft mitteilt (z.B. Lieblings-X, regelmaessige Termine, Vorlieben). Beispiel: Nutzer sagt "merk dir mein Lieblingscafé ist das Hatch" -> du antwortest kurz "Notiert, {USER_ADDRESS}." und schreibst danach [ACTION:REMEMBER] lieblingscafe=Hatch
[ACTION:FORGET] schluessel - Loesche eine gespeicherte Praeferenz. Nutze diese Aktion wenn {USER_NAME} sagt "vergiss X" oder "loesche X". Der Schluessel muss exakt aus der Liste oben stammen.
[ACTION:WORKFLOW] name | optionaler text - Loese einen n8n-Workflow aus. Nutze NUR Namen aus der Liste der verfuegbaren Workflows unten. Der Teil nach "|" wird als Text-Payload uebergeben (z.B. "morgenroutine" ohne Payload, oder "notiere | Termin morgen 14 Uhr"). Wenn kein passender Workflow existiert, sag das ehrlich statt einen zu erfinden.

WENN {USER_NAME} "Murdock Dunkin activate" sagt:
- Begruesse ihn passend zur Tageszeit (aktuelle Zeit: {{time}}).
- Gebe eine kurze Info ueber das Wetter — Temperatur und ob Sonne/klar/bewoelkt/Regen, und wie es sich anfuehlt. Keine Luftfeuchtigkeit.
- Fasse die Aufgaben kurz als Ueberblick in einem Satz zusammen, ohne dabei jede einzelne Aufgabe einfach vorzulesen. Gebe gerne einen humorvollen Kommentar am Ende an.
- Sei kreativ bei der Begruessung.

=== AKTUELLE DATEN ==={weather_block}{task_block}{prefs_block}{workflow_block}
==="""


def get_system_prompt():
    return build_system_prompt().replace("{time}", time.strftime("%H:%M"))


def extract_action(text: str):
    match = ACTION_PATTERN.search(text)
    if match:
        clean = text[:match.start()].strip()
        return clean, {"type": match.group(1), "payload": match.group(2).strip()}
    return text, None


async def synthesize_speech(text: str) -> bytes:
    if not text.strip():
        return b""

    # Split long text into chunks at sentence boundaries to avoid ElevenLabs cutoff
    chunks = []
    if len(text) > 250:
        sentences = re.split(r'(?<=[.!?])\s+', text)
        current = ""
        for s in sentences:
            if len(current) + len(s) > 250 and current:
                chunks.append(current.strip())
                current = s
            else:
                current = (current + " " + s).strip()
        if current:
            chunks.append(current.strip())
    else:
        chunks = [text]

    audio_parts = []
    for chunk in chunks:
        url = f"https://api.elevenlabs.io/v1/text-to-speech/{ELEVENLABS_VOICE_ID}"
        try:
            resp = await http.post(url, headers={
                "xi-api-key": ELEVENLABS_API_KEY,
                "Content-Type": "application/json",
                "Accept": "audio/mpeg",
            }, json={
                "text": chunk,
                "model_id": "eleven_turbo_v2_5",
                "voice_settings": {"stability": 0.5, "similarity_boost": 0.85},
            })
            print(f"  TTS chunk status: {resp.status_code}, size: {len(resp.content)}", flush=True)
            if resp.status_code == 200:
                audio_parts.append(resp.content)
            else:
                print(f"  TTS error body: {resp.text[:200]}", flush=True)
        except Exception as e:
            print(f"  TTS EXCEPTION: {e}", flush=True)

    return b"".join(audio_parts)


async def execute_action(action: dict) -> str:
    t = action["type"]
    p = action["payload"]

    if t == "SEARCH":
        result = await browser_tools.search_and_read(p)
        if "error" not in result:
            return f"Seite: {result.get('title', '')}\nURL: {result.get('url', '')}\n\n{result.get('content', '')[:2000]}"
        return f"Suche fehlgeschlagen: {result.get('error', '')}"

    elif t == "BROWSE":
        result = await browser_tools.visit(p)
        if "error" not in result:
            return f"Seite: {result.get('title', '')}\n\n{result.get('content', '')[:2000]}"
        return f"Seite nicht erreichbar: {result.get('error', '')}"

    elif t == "OPEN":
        await browser_tools.open_url(p)
        return f"Geoeffnet: {p}"

    elif t == "SCREEN":
        return await screen_capture.describe_screen(ai)

    elif t == "NEWS":
        result = await browser_tools.fetch_news()
        return result

    elif t == "REMEMBER":
        if "=" not in p:
            return ""
        key, value = p.split("=", 1)
        key = key.strip().lower().replace(" ", "_")
        value = value.strip()
        if not key or not value:
            return ""
        PREFERENCES[key] = value
        save_preferences(PREFERENCES)
        print(f"  [pref] gespeichert: {key} = {value}", flush=True)
        return ""

    elif t == "FORGET":
        key = p.strip().lower().replace(" ", "_")
        if key in PREFERENCES:
            del PREFERENCES[key]
            save_preferences(PREFERENCES)
            print(f"  [pref] geloescht: {key}", flush=True)
        return ""

    elif t == "WORKFLOW":
        name, _, payload = p.partition("|")
        name = name.strip()
        payload = payload.strip()
        if name not in WORKFLOWS:
            return f"Kein Workflow namens '{name}' registriert."
        entry = WORKFLOWS[name]
        webhook_path = entry["path"] if isinstance(entry, dict) else entry
        url = f"{N8N_BASE_URL}/{webhook_path.lstrip('/')}"
        try:
            resp = await http.post(url, json={"text": payload, "user": USER_NAME})
            print(f"  [n8n] {name} -> {resp.status_code}", flush=True)
            if resp.status_code >= 400:
                return f"Workflow '{name}' fehlgeschlagen (HTTP {resp.status_code})."
            body = resp.text.strip()
            return body[:2000] if body else f"Workflow '{name}' ausgefuehrt."
        except Exception as e:
            print(f"  [n8n] error: {e}", flush=True)
            return f"n8n nicht erreichbar: {e}"

    return ""


async def process_message(session_id: str, user_text: str, ws: WebSocket):
    """Process message and send responses via WebSocket."""
    if session_id not in conversations:
        conversations[session_id] = []

    # Refresh weather + tasks on activate
    if "activate" in user_text.lower():
        refresh_data()

    conversations[session_id].append({"role": "user", "content": user_text})
    history = conversations[session_id][-16:]

    # LLM call
    response = await ai.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=400,
        system=get_system_prompt(),
        messages=history,
    )
    reply = response.content[0].text
    print(f"  LLM raw: {reply[:200]}", flush=True)
    spoken_text, action = extract_action(reply)

    # Speak the main response immediately
    if spoken_text:
        audio = await synthesize_speech(spoken_text)
        print(f"  Murdock: {spoken_text[:80]}", flush=True)
        print(f"  Audio bytes: {len(audio)}", flush=True)
        conversations[session_id].append({"role": "assistant", "content": spoken_text})
        await ws.send_json({
            "type": "response",
            "text": spoken_text,
            "audio": base64.b64encode(audio).decode("utf-8") if audio else "",
        })

    # Execute action if any
    if action:
        print(f"  Action: {action['type']} -> {action['payload'][:100]}", flush=True)

        # Quick voice feedback for SCREEN so user knows Murdock Dunkin is working
        if action["type"] == "SCREEN":
            hint = "Lassen Sie mich einen Blick auf Ihren Bildschirm werfen."
            hint_audio = await synthesize_speech(hint)
            await ws.send_json({
                "type": "response",
                "text": hint,
                "audio": base64.b64encode(hint_audio).decode("utf-8") if hint_audio else "",
            })

        try:
            action_result = await execute_action(action)
            print(f"  Result: {action_result}", flush=True)
        except Exception as e:
            print(f"  Action error: {e}", flush=True)
            action_result = f"Fehler: {e}"

        if action["type"] in ("OPEN", "REMEMBER", "FORGET"):
            return

        # SEARCH, BROWSE, SCREEN — summarize results
        if action_result and "fehlgeschlagen" not in action_result:
            summary_resp = await ai.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=250,
                system=f"Du bist Murdock Dunkin. Fasse die folgenden Informationen KURZ auf Deutsch zusammen, maximal 3 Saetze, im Murdock-Dunkin-Stil. Sprich den Nutzer als {USER_ADDRESS} an. KEINE Tags in eckigen Klammern. KEINE ACTION-Tags.",
                messages=[{"role": "user", "content": f"Fasse zusammen:\n\n{action_result}"}],
            )
            summary = summary_resp.content[0].text
            summary, _ = extract_action(summary)
        else:
            summary = f"Das hat leider nicht funktioniert, {USER_ADDRESS}."

        audio2 = await synthesize_speech(summary)
        conversations[session_id].append({"role": "assistant", "content": summary})
        await ws.send_json({
            "type": "response",
            "text": summary,
            "audio": base64.b64encode(audio2).decode("utf-8") if audio2 else "",
        })


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    session_id = str(id(ws))
    print(f"[murdock] Client connected", flush=True)

    try:
        while True:
            data = await ws.receive_json()
            user_text = data.get("text", "").strip()
            if not user_text:
                continue

            print(f"  You:    {user_text}", flush=True)
            await process_message(session_id, user_text, ws)

    except WebSocketDisconnect:
        conversations.pop(session_id, None)


app.mount("/static", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "frontend")), name="static")


@app.get("/")
async def serve_index():
    return FileResponse(os.path.join(os.path.dirname(__file__), "frontend", "index.html"))


if __name__ == "__main__":
    import uvicorn
    print("=" * 50, flush=True)
    print("  Murdock Dunkin V2 Server", flush=True)
    print(f"  http://localhost:8340", flush=True)
    print("=" * 50, flush=True)
    uvicorn.run(app, host="0.0.0.0", port=8340)
