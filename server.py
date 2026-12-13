"""
Murdock Dunkin V2 — Voice AI Server
FastAPI backend: receives speech text, thinks with Claude Haiku,
speaks with ElevenLabs, controls browser with Playwright.
"""

import asyncio
import base64
import io
import json
import os
import re
import sys
import time
from collections import deque as _deque

import anthropic
import httpx
import websockets
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse

# Force UTF-8 on Windows stdout/stderr so prints with umlauts don't crash handlers
try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except AttributeError:
    pass

# Load config
CONFIG_PATH = os.path.join(os.path.dirname(__file__), "config.json")
with open(CONFIG_PATH, "r", encoding="utf-8") as f:
    config = json.load(f)

ANTHROPIC_API_KEY = config["anthropic_api_key"]
# ElevenLabs ist raus — gesprochen wird mit Piper (config "tts_engine").
# Der Key wurde trotzdem als Pflichtfeld gelesen und nirgends benutzt, ein
# frisches Setup ist ohne ElevenLabs-Konto also abgestuerzt. Bleibt optional
# stehen, damit bestehende config.json weiter laden.
ELEVENLABS_API_KEY = config.get("elevenlabs_api_key", "")
ELEVENLABS_VOICE_ID = config.get("elevenlabs_voice_id", "")
USER_NAME = config.get("user_name", "Locke")
USER_ADDRESS = config.get("user_address", "Bro")
CITY = config.get("city", "Wilnsdorf")
TASKS_FILE = config.get("obsidian_inbox_path", "")

# Kompakter Stil-Guard gegen KI-Klischees (destilliert aus dem "vermenschlichen"-
# Skill, .claude/skills/vermenschlichen/SKILL.md) — an jeden System-Prompt
# angehaengt, der Murdocks gesprochene/geschriebene Chat-Zeilen erzeugt.
MURDOCK_STYLE_GUARD = (
    "Klingt NICHT nach KI: keine aufgeblaehte Bedeutungssprache ('spielt eine "
    "wichtige Rolle', 'unterstreicht'), keine Werbefloskeln, kein 'nicht nur "
    "..., sondern auch', keine gehaeuften Gedankenstriche, keine mechanischen "
    "Fuellwoerter ('darueber hinaus', 'zusaetzlich'). Nimm das schlichte Verb "
    "statt steifem Synonym ('sagt' statt 'aeussert'), 'ist/hat' statt 'fungiert "
    "als'. Kein Meta-Kommentar ueber die eigene Antwort, keine Grussfloskeln. "
    "Sprich wie gesprochen, nicht wie geschrieben: natuerliche Verkuerzungen "
    "('mach ich', 'isses', 'n bisschen') wo sie passen, ruhig auch mal ein "
    "kurzes Satzfragment statt vollstaendiger Grammatik, Energie je nach "
    "Inhalt variieren statt immer gleich druckreif zu klingen — aber sparsam "
    "und nicht erzwungen, keine aufgesetzte Lockerheit. Variiere Satzlaenge "
    "bewusst statt gleichfoermig zu bleiben, kein Semikolon."
)
N8N_BASE_URL = config.get("n8n_base_url", "http://localhost:5678/webhook").rstrip("/")

# Ollama — local LLM for fast, low-latency conversational responses. The cloud
# (Haiku) handles anything that needs precise action emission or skill execution.
OLLAMA_ENABLED = bool(config.get("ollama_enabled", True))
OLLAMA_HOST = (config.get("ollama_host") or "http://127.0.0.1:11434").rstrip("/")
OLLAMA_MODEL = config.get("ollama_model", "qwen2.5:3b")

# Groq — kostenloses Cloud-LLM mit Llama 3.3 70B + sehr schnellem Output (~500 tok/s).
# Wird vor Anthropic Haiku probiert; bei 429 / API-Fehler faellt der Stream automatisch
# auf Haiku zurueck. OpenAI-kompatibles SDK, Streaming + ChatCompletions.
GROQ_ENABLED = bool(config.get("groq_enabled", False))
GROQ_API_KEY = config.get("groq_api_key", "").strip()
GROQ_MODEL = config.get("groq_model", "llama-3.3-70b-versatile")
GROQ_BASE_URL = config.get("groq_base_url", "https://api.groq.com/openai/v1")

# OBS WebSocket — Stream Deck replacement. Default port 4455 (OBS 28+).
OBS_HOST = config.get("obs_host", "127.0.0.1")
OBS_PORT = int(config.get("obs_port", 4455))
OBS_PASSWORD = config.get("obs_password", "")  # empty = unauthenticated localhost

# Clip-Pipeline: wohin Replay-Buffer-Saves nach Empfang kopiert werden.
# OBS schreibt das Original in seinen eigenen Recording-Pfad; wir kopieren es
# zusaetzlich nach <CLIP_OUTPUT_DIR>/pending/ fuer Approval + Upload-Workflow.
CLIP_OUTPUT_DIR = config.get("clip_output_dir", "").strip()

# Notion API — search workspace and append to a default inbox page.
NOTION_API_KEY = config.get("notion_api_key", "").strip()
NOTION_INBOX_PAGE_ID = config.get("notion_inbox_page_id", "").strip()  # optional default target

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


# Routinen: Listen von Action-Sequenzen, mit einem Sprachbefehl ausloesbar.
# Beispiel: "Stream-Start" => OBS-Szene wechseln + Musik pausieren in einem.
ROUTINES_PATH = os.path.join(os.path.dirname(__file__), "routines.json")


def load_routines() -> dict:
    try:
        with open(ROUTINES_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


PREFERENCES = load_preferences()
WORKFLOWS = load_workflows()
ROUTINES = load_routines()


# Trigger-DSL: user-konfigurierbare "wenn X passiert hol mich"-Regeln.
# Schema pro Trigger: {event, params, action, cooldown_min, last_fired, enabled, created_at}.
# Events werden imperativ via emit_event() gefeuert (mood_log, auto_clip, stream_live, ...)
# oder vom Idle-Loop gepollt (user_idle). Action-Types: "voice" (Murdock spricht),
# "owe" (Followup queue), "action_tag" (z.B. CLIP_TWITCH).
TRIGGERS_PATH = os.path.join(os.path.dirname(__file__), "triggers.json")


def load_triggers() -> dict:
    try:
        with open(TRIGGERS_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_triggers():
    try:
        with open(TRIGGERS_PATH, "w", encoding="utf-8") as f:
            json.dump(TRIGGERS, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"[triggers] save err: {e}", flush=True)


TRIGGERS = load_triggers()
TRIGGER_EVENT_TYPES = {
    "user_speech", "user_idle", "mood_log", "auto_clip",
    "stream_live", "stream_offline", "followup_due", "category_change",
}
TRIGGER_ACTION_TYPES = {"voice", "owe", "action_tag"}


# --- Claude Code Skills, available to Murdock as voice tools ---
SKILLS_DIR = os.path.join(os.path.dirname(__file__), ".claude", "skills")
SKILL_MAX_CHARS = 16000

# Curated subset — voice-relevant skills are listed in the system prompt so Haiku
# knows when to suggest them. Skills outside this set still load via [ACTION:SKILL]
# if the user names them explicitly.
VOICE_RELEVANT_SKILLS = (
    "firecrawl-search", "firecrawl-scrape", "firecrawl-crawl", "firecrawl-map",
    "firecrawl-parse", "defuddle",
    "obsidian-markdown", "obsidian-bases", "obsidian-cli", "json-canvas",
    "marketing-ideas", "marketing-psychology", "brainstorming",
    "skill-finder",
)


def _parse_skill_frontmatter(text: str) -> dict:
    """Minimal YAML-frontmatter parser. Supports plain scalars, quoted strings,
    and `|` / `>` literal-block continuations."""
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end == -1:
        return {}
    out: dict[str, str] = {}
    lines = text[3:end].strip().splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if ":" not in line or line.lstrip().startswith("#") or line[:1] in (" ", "\t"):
            i += 1
            continue
        k, _, v = line.partition(":")
        k = k.strip()
        v = v.strip()
        if v in ("|", ">"):
            chunks = []
            i += 1
            while i < len(lines) and (lines[i].startswith((" ", "\t")) or lines[i].strip() == ""):
                chunks.append(lines[i].lstrip())
                i += 1
            joined = "\n".join(chunks) if v == "|" else " ".join(c for c in chunks if c)
            out[k] = joined.strip()
            continue
        if len(v) >= 2 and ((v[0] == v[-1] == '"') or (v[0] == v[-1] == "'")):
            v = v[1:-1]
        out[k] = v
        i += 1
    return out


def load_skills() -> dict[str, dict]:
    """Scan .claude/skills/*/SKILL.md → {dir_name: {'description', 'path', 'name'}}.
    Keyed by directory name to match Claude Code's discovery."""
    out: dict[str, dict] = {}
    if not os.path.isdir(SKILLS_DIR):
        return out
    for entry in sorted(os.listdir(SKILLS_DIR)):
        skill_md = os.path.join(SKILLS_DIR, entry, "SKILL.md")
        if not os.path.isfile(skill_md):
            continue
        try:
            with open(skill_md, "r", encoding="utf-8") as f:
                content = f.read()
        except Exception:
            continue
        fm = _parse_skill_frontmatter(content)
        out[entry] = {
            "description": fm.get("description", ""),
            "path": skill_md,
            "name": fm.get("name", entry),
        }
    return out


SKILLS = load_skills()
print(f"[murdock] Skills geladen: {len(SKILLS)} (voice subset: {sum(1 for n in VOICE_RELEVANT_SKILLS if n in SKILLS)})", flush=True)

ai = anthropic.AsyncAnthropic(api_key=ANTHROPIC_API_KEY)
http = httpx.AsyncClient(timeout=30)

# Groq client — only initialized if enabled + key present. Lazy-imported because
# the openai SDK is only needed when this path is active.
_groq_client = None
if GROQ_ENABLED and GROQ_API_KEY:
    try:
        from openai import AsyncOpenAI
        _groq_client = AsyncOpenAI(api_key=GROQ_API_KEY, base_url=GROQ_BASE_URL)
        print(f"[murdock] Groq enabled, model={GROQ_MODEL}", flush=True)
    except Exception as e:
        print(f"[murdock] Groq init failed, disabled: {e}", flush=True)
        _groq_client = None

app = FastAPI()

import browser_tools
import pc_control
import pc_desktop
import pc_ui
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


# --- Obsidian vault access ---
# VAULT_ROOT = ganzer Vault (fuer Indexing/RAG/Search/Wikilinks).
# Resolution-Order:
#   1) config["obsidian_vault_root"] (explizit gesetzt)
#   2) Auto-Detect: walk-up von obsidian_inbox_path bis .obsidian/ gefunden ist
#   3) Fallback: obsidian_inbox_path (alte Verhalten)
def _detect_vault_root(start: str) -> str:
    if not start or not os.path.isdir(start):
        return start
    cur = os.path.abspath(start)
    for _ in range(8):  # max 8 levels up
        if os.path.isdir(os.path.join(cur, ".obsidian")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur or not parent:
            break
        cur = parent
    return start

_configured_vault_root = config.get("obsidian_vault_root", "").strip()
if _configured_vault_root and os.path.isdir(_configured_vault_root):
    VAULT_ROOT = _configured_vault_root
elif TASKS_FILE:
    VAULT_ROOT = _detect_vault_root(TASKS_FILE)
else:
    VAULT_ROOT = ""
VAULT_EXCLUDE_DIRS = {".obsidian", ".git", ".trash", "node_modules", ".murdock-backups"}
VAULT_MAX_NOTE_CHARS = 12000
VAULT_MAX_SEARCH_RESULTS = 8
print(f"[vault] root: {VAULT_ROOT or '(none)'}  inbox: {TASKS_FILE or '(none)'}", flush=True)


def list_vault_notes() -> list[str]:
    if not VAULT_ROOT or not os.path.isdir(VAULT_ROOT):
        return []
    notes = []
    for root, dirs, files in os.walk(VAULT_ROOT):
        dirs[:] = [d for d in dirs if d not in VAULT_EXCLUDE_DIRS and not d.startswith(".")]
        for f in files:
            if f.lower().endswith(".md"):
                rel = os.path.relpath(os.path.join(root, f), VAULT_ROOT).replace("\\", "/")
                notes.append(rel)
    return sorted(notes)


def _resolve_note_path(query: str) -> str | None:
    """Resolve a user-given path/name to an actual vault file. Allows fuzzy match by basename."""
    if not VAULT_ROOT or not query:
        return None
    q = query.replace("\\", "/").strip().lstrip("/")
    if ".." in q.split("/"):
        return None
    if not q.lower().endswith(".md"):
        q = q + ".md"
    direct = os.path.join(VAULT_ROOT, q)
    if os.path.isfile(direct):
        return direct
    # Fuzzy: any .md whose path contains the query (basename or substring)
    needle = q.lower()
    needle_base = os.path.basename(q).lower()
    for n in list_vault_notes():
        if needle in n.lower() or needle_base == os.path.basename(n).lower():
            return os.path.join(VAULT_ROOT, n)
    return None


def read_vault_note(query: str) -> str:
    path = _resolve_note_path(query)
    if not path:
        return ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        if len(content) > VAULT_MAX_NOTE_CHARS:
            content = content[:VAULT_MAX_NOTE_CHARS] + "\n...[gekuerzt]"
        return content
    except Exception as e:
        print(f"  [vault] read err: {e}", flush=True)
        return ""


VAULT_BACKUP_DIR_NAME = ".murdock-backups"
VAULT_EDITS_LOG = os.path.join(os.path.dirname(__file__), "vault_edits.log")


def edit_vault_note(rel_path: str, old_text: str, new_text: str) -> str:
    """Replace old_text with new_text in a vault .md file, with auto-backup + audit log.
    old_text must occur exactly once in the file (else ambiguous, fail).
    Returns a status message for Murdock to speak."""
    if not VAULT_ROOT:
        return "Kein Vault konfiguriert."
    path = _resolve_note_path(rel_path)
    if not path:
        return f"Notiz '{rel_path}' nicht gefunden im Vault."
    if not path.lower().endswith(".md"):
        return "Nur .md-Dateien duerfen bearbeitet werden."
    # Defense-in-depth: ensure resolved path is genuinely inside the vault
    try:
        full = os.path.realpath(path)
        root = os.path.realpath(VAULT_ROOT)
        if not full.startswith(root + os.sep) and full != root:
            return "Pfad liegt ausserhalb des Vault-Roots — verweigert."
    except Exception:
        return "Pfadpruefung fehlgeschlagen."
    if not old_text:
        return "Leere Suchstring nicht erlaubt — sag mir konkret was ersetzt werden soll."

    try:
        with open(full, "r", encoding="utf-8") as f:
            content = f.read()
    except Exception as e:
        return f"Konnte Notiz nicht lesen: {e}"

    occurrences = content.count(old_text)
    if occurrences == 0:
        return f"Suchstring nicht in '{rel_path}' gefunden."
    if occurrences > 1:
        return f"Suchstring kommt {occurrences}-mal in '{rel_path}' vor — eindeutiger Kontext noetig."

    # Backup BEFORE write
    rel = os.path.relpath(full, root).replace("\\", "/")
    ts = time.strftime("%Y%m%d_%H%M%S")
    backup_dir = os.path.join(root, VAULT_BACKUP_DIR_NAME, ts)
    os.makedirs(os.path.join(backup_dir, os.path.dirname(rel)) or backup_dir, exist_ok=True)
    backup_path = os.path.join(backup_dir, rel)
    try:
        with open(backup_path, "w", encoding="utf-8") as f:
            f.write(content)
    except Exception as e:
        return f"Backup fehlgeschlagen, Edit abgebrochen: {e}"

    # Apply edit
    new_content = content.replace(old_text, new_text, 1)
    try:
        with open(full, "w", encoding="utf-8") as f:
            f.write(new_content)
    except Exception as e:
        return f"Schreiben fehlgeschlagen: {e}"

    # Audit log
    try:
        with open(VAULT_EDITS_LOG, "a", encoding="utf-8") as logf:
            logf.write(
                f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {rel}  "
                f"old={old_text[:60]!r}...  new={new_text[:60]!r}...  "
                f"backup={os.path.relpath(backup_path, os.path.dirname(__file__))}\n"
            )
    except Exception:
        pass  # log failure shouldn't block the edit
    print(f"  [vault-edit] {rel}: -{len(old_text)} +{len(new_text)} chars (backup: {ts})", flush=True)
    return ""  # silent success — Murdock has already spoken his explanation


def search_vault(query: str) -> str:
    if not VAULT_ROOT or not query.strip():
        return ""
    q = query.lower().strip()
    results = []
    for rel in list_vault_notes():
        full = os.path.join(VAULT_ROOT, rel)
        try:
            with open(full, "r", encoding="utf-8") as f:
                content = f.read()
        except Exception:
            continue
        idx = content.lower().find(q)
        if idx == -1:
            continue
        start = max(0, idx - 100)
        end = min(len(content), idx + len(query) + 240)
        snippet = content[start:end].strip().replace("\n", " ")
        results.append(f"[{rel}] ...{snippet}...")
        if len(results) >= VAULT_MAX_SEARCH_RESULTS:
            break
    if not results:
        return f"Keine Treffer fuer '{query}' im Vault."
    return "\n\n".join(results)


# === Vault-RAG: Layer 12 — Obsidian-Notes mit Embeddings indizieren ===
_VAULT_INDEX_LAST_SCAN = 0
_VAULT_INDEX_SCAN_INTERVAL = 600  # 10min zwischen vollen Scans
_VAULT_WIKILINK_PATTERN = re.compile(r"\[\[([^\[\]\|#]+?)(?:[\|#][^\[\]]+?)?\]\]")
_VAULT_TAG_PATTERN = re.compile(r"(?:^|[\s\n])#([A-Za-z][A-Za-z0-9_\-/]*)")
_VAULT_FRONTMATTER_PATTERN = re.compile(r"^---\n([\s\S]+?)\n---\n", re.MULTILINE)


# Der Index bettet pro Notiz nur Titel + erste 1500 Zeichen ein. Bei langen
# Notizen ist der Rest fuer die semantische Suche unsichtbar. Deshalb wird jede
# Notiz zusaetzlich abschnittsweise eingebettet.
VAULT_CHUNK_MIN_CHARS = 120
VAULT_CHUNK_MAX_CHARS = 1100


def vault_split_chunks(body: str) -> list[tuple[str, str]]:
    """Zerlegt den Notiz-Text an Ueberschriften, lange Abschnitte zusaetzlich an
    Absatzgrenzen. Returns [(heading, text), ...]."""
    body = _vault_strip_managed_block(body).strip()
    if not body:
        return []
    sections: list[tuple[str, list[str]]] = [("", [])]
    for line in body.split("\n"):
        if re.match(r"^#{1,6}\s+\S", line):
            sections.append((line.lstrip("#").strip()[:120], []))
        else:
            sections[-1][1].append(line)
    out: list[tuple[str, str]] = []
    for heading, lines in sections:
        text = "\n".join(lines).strip()
        if not text:
            continue
        if len(text) <= VAULT_CHUNK_MAX_CHARS:
            pieces = [text]
        else:
            pieces, cur = [], ""
            for para in re.split(r"\n\s*\n", text):
                if len(cur) + len(para) + 2 > VAULT_CHUNK_MAX_CHARS and cur:
                    pieces.append(cur.strip())
                    cur = para
                else:
                    cur = (cur + "\n\n" + para) if cur else para
            if cur.strip():
                pieces.append(cur.strip())
        for piece in pieces:
            if len(piece) >= VAULT_CHUNK_MIN_CHARS:
                out.append((heading, piece[:VAULT_CHUNK_MAX_CHARS]))
    return out[:40]


def vault_reindex_chunks(rel_path: str, content: str, mtime: int) -> int:
    """Schreibt die Chunks einer Notiz neu. Returns Anzahl gespeicherter Chunks."""
    body = content
    fm = _VAULT_FRONTMATTER_PATTERN.match(content)
    if fm:
        body = content[fm.end():]
    chunks = vault_split_chunks(body)
    try:
        with _db_lock:
            _db.execute("DELETE FROM vault_chunks WHERE path=?", (rel_path,))
    except Exception:
        return 0
    if not chunks:
        return 0
    texts = [(h + " - " + t) if h else t for h, t in chunks]
    blobs = embed_many(texts)
    saved = 0
    try:
        with _db_lock:
            for i, ((heading, text), blob) in enumerate(zip(chunks, blobs)):
                if not blob:
                    continue
                _db.execute(
                    "INSERT INTO vault_chunks(path, chunk_idx, heading, text, embed, mtime) "
                    "VALUES(?,?,?,?,?,?) ON CONFLICT(path, chunk_idx) DO UPDATE SET "
                    "heading=excluded.heading, text=excluded.text, embed=excluded.embed, "
                    "mtime=excluded.mtime",
                    (rel_path, i, heading, text, blob, mtime),
                )
                saved += 1
    except Exception as e:
        print(f"[vault-chunks] write err {rel_path}: {e}", flush=True)
    return saved


def vault_chunk_backfill(max_notes: int = 200) -> int:
    """Chunkt Notizen, die noch keine Chunks haben oder deren Chunks veraltet sind."""
    if not VAULT_ROOT:
        return 0
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT v.path, v.mtime FROM vault_index v LEFT JOIN "
                "(SELECT path, MAX(mtime) AS cm FROM vault_chunks GROUP BY path) c "
                "ON c.path = v.path WHERE c.cm IS NULL OR c.cm < v.mtime LIMIT ?",
                (max_notes,),
            ).fetchall()
    except Exception as e:
        print(f"[vault-chunks] backfill sql err: {e}", flush=True)
        return 0
    done = 0
    for rel, mtime in rows:
        full = os.path.join(VAULT_ROOT, rel.replace("/", os.sep))
        try:
            with open(full, "r", encoding="utf-8") as f:
                content = f.read()
        except Exception:
            continue
        if vault_reindex_chunks(rel, content, int(mtime or 0)):
            done += 1
    if done:
        print(f"[vault-chunks] {done} Notizen abschnittsweise eingebettet", flush=True)
    return done


_VAULT_MANAGED_BLOCK_RE = re.compile(
    r"\n*<!-- murdock:verwandt:start -->.*?<!-- murdock:verwandt:end -->\n*",
    re.DOTALL,
)


def _vault_strip_managed_block(text: str) -> str:
    """Entfernt den automatisch gepflegten Verwandt-Block aus dem Text."""
    return _VAULT_MANAGED_BLOCK_RE.sub("\n", text)


def _vault_parse_note(content: str) -> dict:
    """Extract title, frontmatter-tags, wikilinks, first-chars aus einer Note."""
    # Title: erste H1 (# X) oder erster non-empty/non-frontmatter Block
    title = ""
    body = content
    fm_match = _VAULT_FRONTMATTER_PATTERN.match(content)
    fm_tags = []
    if fm_match:
        fm_block = fm_match.group(1)
        body = content[fm_match.end():]
        # naive tags: aus YAML 'tags: [a, b]' oder 'tags:\n  - a\n  - b'
        tag_line = re.search(r"^tags:\s*(.+)$", fm_block, re.MULTILINE)
        if tag_line:
            raw = tag_line.group(1).strip()
            if raw.startswith("["):
                fm_tags = [t.strip().strip('"\'') for t in raw.strip("[]").split(",") if t.strip()]
            else:
                fm_tags = [raw.strip().strip('"\'')]
        ml = re.findall(r"^\s*-\s*(.+)$", fm_block, re.MULTILINE)
        if ml:
            fm_tags.extend([t.strip().strip('"\'') for t in ml if t.strip()])
    h1 = re.search(r"^#\s+(.+)$", body, re.MULTILINE)
    if h1:
        title = h1.group(1).strip()[:120]
    inline_tags = _VAULT_TAG_PATTERN.findall(body)
    all_tags = sorted(set([t.lower() for t in fm_tags + inline_tags if t]))[:20]
    wikilinks = sorted(set(m.lower().strip() for m in _VAULT_WIKILINK_PATTERN.findall(body)))[:40]
    first_chars = _vault_strip_managed_block(body).strip()[:1500]
    if not title:
        # fallback: erste 60 Zeichen ohne Markdown
        title = re.sub(r"[#*_`>\[\]]", "", first_chars[:120]).strip().split("\n")[0][:80]
    return {
        "title": title,
        "tags": ",".join(all_tags),
        "wikilinks": ",".join(wikilinks),
        "first_chars": first_chars,
    }


def vault_index_update(force_full: bool = False, max_files: int = 500) -> dict:
    """Inkrementelle Re-Indizierung: scan alle .md, vergleich mtime, embed neue/aenderte.
    force_full ignoriert mtime-Cache. Returns {scanned, indexed, removed, skipped}."""
    if not VAULT_ROOT or not os.path.isdir(VAULT_ROOT):
        return {"scanned": 0, "indexed": 0, "removed": 0, "skipped": 0, "err": "no vault"}
    stats = {"scanned": 0, "indexed": 0, "removed": 0, "skipped": 0, "err": ""}
    # Snapshot des aktuellen Index
    try:
        with _db_lock:
            existing = dict(_db.execute("SELECT path, mtime FROM vault_index").fetchall())
    except Exception as e:
        return {"err": str(e), **stats}
    seen_paths = set()
    indexed_this_run = 0
    for rel in list_vault_notes():
        if indexed_this_run >= max_files:
            break
        stats["scanned"] += 1
        full = os.path.join(VAULT_ROOT, rel)
        try:
            mtime = int(os.path.getmtime(full))
            size = os.path.getsize(full)
        except Exception:
            continue
        rel_norm = rel.replace("\\", "/")
        seen_paths.add(rel_norm)
        if not force_full and existing.get(rel_norm) == mtime:
            stats["skipped"] += 1
            continue
        try:
            with open(full, "r", encoding="utf-8") as f:
                content = f.read()
        except Exception:
            continue
        parsed = _vault_parse_note(content)
        # Embed first_chars + title (heavy operation, batched once)
        try:
            embed_input = (parsed["title"] + " — " + parsed["first_chars"])[:1200]
            emb = embed_text(embed_input)
        except Exception:
            emb = None
        try:
            with _db_lock:
                _db.execute(
                    "INSERT INTO vault_index(path, mtime, size, title, first_chars, "
                    "tags, wikilinks, embed, indexed_at) VALUES(?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(path) DO UPDATE SET mtime=excluded.mtime, "
                    "size=excluded.size, title=excluded.title, first_chars=excluded.first_chars, "
                    "tags=excluded.tags, wikilinks=excluded.wikilinks, embed=excluded.embed, "
                    "indexed_at=excluded.indexed_at",
                    (rel_norm, mtime, size, parsed["title"], parsed["first_chars"],
                     parsed["tags"], parsed["wikilinks"], emb, int(time.time())),
                )
            indexed_this_run += 1
            stats["indexed"] += 1
            try:
                vault_reindex_chunks(rel_norm, content, mtime)
            except Exception as e:
                print(f"[vault-chunks] {rel_norm}: {e}", flush=True)
        except Exception as e:
            print(f"[vault-idx] write err {rel_norm}: {e}", flush=True)
    # Entferne Eintraege fuer geloeschte Files (nur wenn full scan, sonst kann
    # max_files cap fehlende Files vortaeuschen)
    if not force_full or indexed_this_run < max_files:
        stale = [p for p in existing.keys() if p not in seen_paths]
        if stale:
            try:
                with _db_lock:
                    _db.executemany("DELETE FROM vault_index WHERE path=?",
                                     [(p,) for p in stale])
                stats["removed"] = len(stale)
            except Exception:
                pass
    return stats


def compute_vault_weights() -> int:
    """Gewichtet jede Notiz nach Aktualitaet, Verlinkungsgrad und Urheberschaft.
    Was du selbst geschrieben hast zaehlt mehr als Murdocks eigene Ausgabe, was
    frisch ist mehr als Altes, was viele Verweise traegt mehr als Verstreutes.
    Veraltetes Wissen wird abgewertet statt geloescht."""
    if not VAULT_ROOT:
        return 0
    now = time.time()
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT path, mtime, wikilinks, first_chars FROM vault_index"
            ).fetchall()
            backlink_rows = _db.execute(
                "SELECT wikilinks FROM vault_index WHERE wikilinks != ''"
            ).fetchall()
    except Exception:
        return 0
    inbound: dict = {}
    for (links,) in backlink_rows:
        for t in (links or "").split(","):
            t = t.strip().lower().split("/")[-1]
            if t:
                inbound[t] = inbound.get(t, 0) + 1
    updates = []
    for path, mtime, links, first_chars in rows:
        typ = _note_type_of(path)
        # Aktualitaet nach dem Datum der Notiz, nicht nach der Dateizeit —
        # Murdocks eigene Schreibvorgaenge wuerden sonst alles frisch aussehen
        # lassen (nach dem Frontmatter-Lauf standen 28 Tagesnotizen auf heute).
        age_d = max(0.0, (now - _vault_note_timestamp(path, mtime)) / 86400.0)
        w_recent = 0.25 if age_d <= 30 else (0.15 if age_d <= 90 else 0.0)
        # Verlinkungsgrad
        n_in = inbound.get(_vault_note_stem(path).lower(), 0)
        w_links = min(0.25, n_in * 0.03)
        # Urheberschaft: Lockes eigene Worte wiegen schwerer als Murdocks Ausgabe
        w_author = 0.0 if typ in _AUTO_TYPES else 0.20
        # Veraltetes Wissen abwerten
        penalty = 0.0
        if typ in ("wissen", "entitaet") and age_d > 45:
            penalty = 0.30
        weight = max(0.4, 1.0 + w_recent + w_links + w_author - penalty)
        updates.append((round(weight, 3), path))
    try:
        with _db_lock:
            _db.executemany("UPDATE vault_index SET weight=? WHERE path=?", updates)
    except Exception as e:
        print(f"[gewicht] err: {e}", flush=True)
        return 0
    return len(updates)


def vault_search_semantic(query: str, limit: int = 3, min_sim: float = 0.45) -> list[dict]:
    """Semantic search ueber den Vault. Returns Liste sortiert nach sim desc."""
    if not query or len(query.strip()) < 4:
        return []
    q_emb = embed_text(query[:400])
    if not q_emb:
        return []
    qv = _query_vector(q_emb)
    if qv is None:
        return []
    try:
        with _db_lock:
            stamp = _db.execute(
                "SELECT COUNT(*), IFNULL(MAX(indexed_at),0) FROM vault_index "
                "WHERE embed IS NOT NULL").fetchone()
    except Exception:
        return []

    def _load_vault():
        with _db_lock:
            return [(r[5], (r[0], r[1], r[2], r[3], r[4], r[6]))
                    for r in _db.execute(
                        "SELECT path, title, first_chars, tags, wikilinks, embed, "
                        "weight FROM vault_index WHERE embed IS NOT NULL")]

    mat, meta = _vector_cache("vault", tuple(stamp), _load_vault)
    if mat is None:
        return []
    sims = mat @ qv
    scored = []
    for idx in (sims >= min_sim).nonzero()[0]:
        path, title, first_chars, tags, wikilinks, weight = meta[int(idx)]
        s = float(sims[int(idx)])
        # Schwelle bleibt die rohe Aehnlichkeit, sortiert wird gewichtet
        scored.append({
            "path": path, "title": title,
            "snippet": (first_chars or "")[:240],
            "tags": tags, "wikilinks": wikilinks,
            "similarity": round(s, 3),
            "rank": round(s * float(weight or 1.0), 4),
        })
    # Abschnitts-Treffer: findet auch, was hinter den ersten 1500 Zeichen steht.
    try:
        with _db_lock:
            cstamp = _db.execute(
                "SELECT COUNT(*), IFNULL(MAX(id),0) FROM vault_chunks "
                "WHERE embed IS NOT NULL").fetchone()
    except Exception:
        cstamp = (0, 0)

    def _load_chunks():
        with _db_lock:
            return [(r[3], (r[0], r[1], r[2], r[4], r[5], r[6]))
                    for r in _db.execute(
                        "SELECT c.path, c.heading, c.text, c.embed, v.title, "
                        "v.tags, v.wikilinks FROM vault_chunks c "
                        "LEFT JOIN vault_index v ON v.path = c.path "
                        "WHERE c.embed IS NOT NULL")]

    cmat, cmeta = _vector_cache("chunks", tuple(cstamp), _load_chunks)
    by_path = {d["path"]: d for d in scored}
    csims = (cmat @ qv) if cmat is not None else []
    for cidx in ((csims >= min_sim).nonzero()[0] if cmat is not None else []):
        path, heading, text, title, tags, wikilinks = cmeta[int(cidx)]
        cs = float(csims[int(cidx)])
        snippet = (f"{heading}: " if heading else "") + (text or "")[:240]
        prev = by_path.get(path)
        if prev is None:
            by_path[path] = {
                "path": path, "title": title or path,
                "snippet": snippet, "tags": tags or "", "wikilinks": wikilinks or "",
                "similarity": round(cs, 3), "rank": round(cs, 4), "from_chunk": True,
            }
        elif cs > prev["similarity"]:
            prev.update({"snippet": snippet, "similarity": round(cs, 3),
                          "rank": round(cs * float(prev.get("rank_weight", 1.0)), 4),
                          "from_chunk": True})
    merged = sorted(by_path.values(),
                    key=lambda x: x.get("rank", x["similarity"]), reverse=True)
    return merged[:limit]


def vault_wikilink_walk(topic: str, max_backlinks: int = 5) -> dict | None:
    """Findet [[topic]]-Note + alle Backlinks (Notes die [[topic]] enthalten).
    Returns {note, backlinks:[{path,title,snippet}]} oder None."""
    if not topic or not topic.strip():
        return None
    t_low = topic.lower().strip()
    try:
        with _db_lock:
            # Direkt-Match: title oder path enthaelt topic
            direct = _db.execute(
                "SELECT path, title, first_chars, tags, wikilinks FROM vault_index "
                "WHERE LOWER(title) = ? OR LOWER(path) LIKE ? LIMIT 1",
                (t_low, f"%{t_low}.md")
            ).fetchone()
            # Backlinks: Notes die topic in wikilinks haben
            backlink_rows = _db.execute(
                "SELECT path, title, first_chars FROM vault_index "
                "WHERE LOWER(wikilinks) LIKE ? LIMIT ?",
                (f"%{t_low}%", max_backlinks * 2),
            ).fetchall()
    except Exception:
        return None
    if not direct and not backlink_rows:
        return None
    out = {"topic": topic, "note": None, "backlinks": []}
    if direct:
        path, title, fc, tags, wlinks = direct
        out["note"] = {"path": path, "title": title,
                       "snippet": (fc or "")[:300], "tags": tags, "wikilinks": wlinks}
    # Filter backlinks: kommt der exakte Wikilink in der Note vor?
    for path, title, fc in backlink_rows:
        # cheap exact match
        wl_field = ""
        try:
            with _db_lock:
                r = _db.execute("SELECT wikilinks FROM vault_index WHERE path=?", (path,)).fetchone()
            wl_field = (r[0] if r else "") or ""
        except Exception:
            wl_field = ""
        if t_low in [w.strip() for w in wl_field.split(",")]:
            out["backlinks"].append({"path": path, "title": title,
                                      "snippet": (fc or "")[:200]})
        if len(out["backlinks"]) >= max_backlinks:
            break
    return out if (out["note"] or out["backlinks"]) else None


# ===========================================================================
# === Vault-Brain: Backfill, Auto-Verlinkung, Hubs, Themen-Lernen ===========
# ===========================================================================
# Der Vault wird beim Antworten schon semantisch durchsucht (Vault-RAG) und per
# Backlink-Walk begangen. Nur: das Netz existierte kaum (13 von 84 Notizen mit
# Wikilinks) und ein Viertel der Notizen hatte gar kein Embedding. Hier wird
# beides hergestellt und der Vault zusaetzlich als Lernquelle ausgewertet.

_VAULT_LINK_START = "<!-- murdock:verwandt:start -->"
_VAULT_LINK_END = "<!-- murdock:verwandt:end -->"
_VAULT_HUB_FOLDER = "Hubs"


def backfill_vault_embeddings(max_files: int = 300) -> int:
    """Bettet Notizen nach, die im Index ohne Embedding stehen. Der Indexer
    ueberspringt jede Notiz mit unveraenderter mtime, ein einmal fehl-
    geschlagenes Embedding wurde deshalb nie nachgeholt — solche Notizen sind
    fuer die semantische Suche unsichtbar."""
    if not VAULT_ROOT:
        return 0
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT path FROM vault_index WHERE embed IS NULL LIMIT ?",
                (max_files,),
            ).fetchall()
    except Exception as e:
        print(f"[vault-brain] backfill sql err: {e}", flush=True)
        return 0
    done = 0
    for (rel,) in rows:
        full = os.path.join(VAULT_ROOT, rel.replace("/", os.sep))
        try:
            with open(full, "r", encoding="utf-8") as f:
                content = f.read()
        except Exception:
            continue
        if len(content.strip()) < 10:
            continue  # leere Notiz, es gibt nichts einzubetten
        parsed = _vault_parse_note(content)
        emb = embed_text((parsed["title"] + " - " + parsed["first_chars"])[:1200])
        if not emb:
            continue
        try:
            with _db_lock:
                _db.execute(
                    "UPDATE vault_index SET embed=?, title=?, first_chars=?, "
                    "tags=?, wikilinks=?, indexed_at=? WHERE path=?",
                    (emb, parsed["title"], parsed["first_chars"], parsed["tags"],
                     parsed["wikilinks"], int(time.time()), rel),
                )
            done += 1
        except Exception as e:
            print(f"[vault-brain] backfill write err {rel}: {e}", flush=True)
    if done:
        print(f"[vault-brain] {done} Notizen nachtraeglich eingebettet", flush=True)
    return done


# Dateien die Murdock zeilenweise selbst neu schreibt. Ein Verwandt-Block darin
# wuerde bei jedem murdock_learn() mitgeschleift und die Struktur zerfasern.
_VAULT_MANAGED_FILES = {"murdock development/murdock-lessons.md",
                         "wissen/themen.md", "termine.md"}


def _vault_skip_for_links(rel_path: str) -> bool:
    return (rel_path.lower() in _VAULT_MANAGED_FILES
            or rel_path.startswith(_VAULT_HUB_FOLDER + "/")
            or _vault_is_backup_note(rel_path))


def _vault_is_backup_note(rel_path: str) -> bool:
    """Backup-Kopien sollen weder verlinkt noch als Hub-Mitglied gezaehlt werden."""
    low = rel_path.lower()
    return "-backup-" in low or low.startswith(VAULT_BACKUP_DIR_NAME.lower())


def _vault_note_stem(rel_path: str) -> str:
    """Der Name unter dem Obsidian die Notiz verlinkt: Dateiname ohne .md."""
    base = os.path.basename(rel_path)
    return base[:-3] if base.lower().endswith(".md") else base


_VAULT_AMBIGUOUS_STEMS: set = set()


def refresh_ambiguous_stems() -> set:
    """Dateinamen, die mehrfach im Vault vorkommen. Auf die darf nicht per
    Kurzname verlinkt werden."""
    global _VAULT_AMBIGUOUS_STEMS
    seen, dupes = set(), set()
    try:
        with _db_lock:
            rows = _db.execute("SELECT path FROM vault_index").fetchall()
    except Exception:
        return _VAULT_AMBIGUOUS_STEMS
    for (p,) in rows:
        st = _vault_note_stem(p).lower()
        if st in seen:
            dupes.add(st)
        seen.add(st)
    _VAULT_AMBIGUOUS_STEMS = dupes
    return dupes


def _vault_wikilink(rel_path: str, title: str) -> str:
    """[[stem]] bzw. [[stem|Titel]]. Verlinkt wird der Dateiname, bei
    mehrdeutigen Namen der volle Pfad — sonst zeigt der Link ins Blaue."""
    stem = _vault_note_stem(rel_path)
    target = stem
    if stem.lower() in _VAULT_AMBIGUOUS_STEMS:
        target = rel_path[:-3] if rel_path.lower().endswith(".md") else rel_path
    t = (title or "").strip()
    if not t or t == target:
        return f"[[{target}]]"
    return f"[[{target}|{t}]]"


def _vault_backup_before_write(full: str, content: str) -> bool:
    """Kopie nach .murdock-backups/<ts>/ — gleiche Konvention wie edit_vault_note."""
    try:
        root = os.path.realpath(VAULT_ROOT)
        rel = os.path.relpath(os.path.realpath(full), root).replace(os.sep, "/")
        bdir = os.path.join(root, VAULT_BACKUP_DIR_NAME, time.strftime("%Y%m%d_%H%M%S"))
        target = os.path.join(bdir, rel)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            f.write(content)
        return True
    except Exception as e:
        print(f"[vault-brain] backup err: {e}", flush=True)
        return False


def _vault_write_managed_block(full: str, rel: str, block_body: str,
                                start: str | None = None,
                                end: str | None = None) -> bool:
    """Schreibt den verwalteten Block zwischen die Marker. Existiert er schon,
    wird nur er ersetzt — alles was Locke selbst geschrieben hat bleibt stehen.
    Returns True wenn die Datei tatsaechlich geaendert wurde."""
    try:
        with open(full, "r", encoding="utf-8") as f:
            content = f.read()
    except Exception:
        return False
    mark_s = start or _VAULT_LINK_START
    mark_e = end or _VAULT_LINK_END
    new_block = mark_s + "\n" + block_body.rstrip() + "\n" + mark_e
    i_s = content.find(mark_s)
    i_e = content.find(mark_e)
    if i_s != -1 and i_e != -1 and i_e > i_s:
        updated = content[:i_s] + new_block + content[i_e + len(mark_e):]
    else:
        if content.endswith("\n\n"):
            sep = ""
        elif content.endswith("\n"):
            sep = "\n"
        else:
            sep = "\n\n"
        updated = content + sep + new_block + "\n"
    if updated == content:
        return False
    if not _vault_backup_before_write(full, content):
        return False
    try:
        with open(full, "w", encoding="utf-8") as f:
            f.write(updated)
    except Exception as e:
        print(f"[vault-brain] write err {rel}: {e}", flush=True)
        return False
    _track_murdock_vault_write(rel)
    return True


def build_vault_links(min_sim: float | None = None, max_links: int = 8,
                       dry_run: bool = False, max_notes: int = 400) -> str:
    """Verbindet die Notizen semantisch: jede Notiz bekommt einen Block
    '## Verwandt' mit Wikilinks zu ihren naechsten Nachbarn. Erst dadurch
    entsteht der Graph, den vault_wikilink_walk() begehen kann."""
    if not VAULT_ROOT:
        return "Kein Vault konfiguriert."
    if min_sim is None:
        min_sim = tunable_get("vault_link_min_sim", 0.55)
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT path, title, embed FROM vault_index WHERE embed IS NOT NULL "
                "LIMIT ?", (max_notes,)
            ).fetchall()
            tag_rows = _db.execute(
                "SELECT path, tags FROM vault_index WHERE tags != ''"
            ).fetchall()
            hub_stems = {
                _vault_note_stem(r[0]) for r in _db.execute(
                    "SELECT path FROM vault_index WHERE path LIKE ?",
                    (_VAULT_HUB_FOLDER + "/%",)
                ).fetchall()
            }
    except Exception as e:
        return f"DB-Fehler: {e}"
    tags_by_path = {r[0]: [t.strip().lower() for t in (r[1] or "").split(",") if t.strip()]
                    for r in tag_rows}
    if len(rows) < 2:
        return "Zu wenige eingebettete Notizen."
    refresh_ambiguous_stems()
    changed, skipped, examples = 0, 0, []
    for i, (rel, title, emb) in enumerate(rows):
        if _vault_skip_for_links(rel):
            continue  # Hubs listen ohnehin auf, Backups + Systemdateien bleiben raus
        sims = []
        for j, (rel_b, title_b, emb_b) in enumerate(rows):
            if i == j or _vault_is_backup_note(rel_b):
                continue
            sim = cosine_sim_bytes(emb, emb_b)
            if sim >= min_sim:
                sims.append((sim, rel_b, title_b))
        if not sims:
            skipped += 1
            continue
        sims.sort(key=lambda x: x[0], reverse=True)
        top = sims[:max_links]
        lines = ["## Verwandt", ""]
        for sim, rel_b, title_b in top:
            lines.append(f"- {_vault_wikilink(rel_b, title_b)} ({sim:.2f})")
        own_hubs = [t for t in tags_by_path.get(rel, []) if _slugify(t) in hub_stems]
        if own_hubs:
            lines.append("")
            lines.append("Hubs: " + " ".join(f"[[{_slugify(t)}]]" for t in sorted(own_hubs)))
        body = "\n".join(lines)
        if dry_run:
            if len(examples) < 5:
                examples.append(f"  {_vault_note_stem(rel)} -> "
                                + ", ".join(_vault_note_stem(r) for _, r, _ in top))
            changed += 1
            continue
        full = os.path.join(VAULT_ROOT, rel.replace("/", os.sep))
        if not os.path.exists(full):
            continue
        if _vault_write_managed_block(full, rel, body):
            changed += 1
    head = (f"{'DRY-RUN: ' if dry_run else ''}{changed} Notizen verlinkt "
            f"(sim>={min_sim:.2f}, max {max_links} Links), {skipped} ohne Nachbarn")
    return head + ("\n" + "\n".join(examples) if examples else "")


# ===========================================================================
# === Wissen aus dem Netz ===================================================
# ===========================================================================
# Alles hier ist fremde Aussage, nicht Murdocks Beobachtung. Deshalb eigener
# Ordner, eigener Block-Marker, Quellenangabe und Abrufdatum an jeder Notiz.
_VAULT_WISSEN_START = "<!-- murdock:wissen:start -->"
_VAULT_WISSEN_END = "<!-- murdock:wissen:end -->"
_WISSEN_FOLDER = "Wissen"
_HTML_TAG_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>|<[^>]+>", re.DOTALL | re.I)


def _html_to_text(html: str, max_chars: int = 6000) -> str:
    txt = _HTML_TAG_RE.sub(" ", html or "")
    try:
        import html as _html
        txt = _html.unescape(txt)
    except Exception:
        pass
    txt = re.sub(r"[ \t]+", " ", txt)
    txt = re.sub(r"\n\s*\n+", "\n", txt)
    return txt.strip()[:max_chars]


async def web_search_headless(query: str, limit: int = 4) -> list[dict]:
    """Suche ohne sichtbares Browserfenster — der naechtliche Lauf soll nicht
    um 23 Uhr ein Chromium aufpoppen lassen."""
    import httpx
    from urllib.parse import unquote, urlparse, parse_qs
    url = "https://html.duckduckgo.com/html/"
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
        }) as client:
            r = await client.post(url, data={"q": query})
            html = r.text
    except Exception as e:
        print(f"[wissen] Suche fehlgeschlagen: {e}", flush=True)
        return []
    out = []
    for m in re.finditer(r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
                          html, re.DOTALL):
        href, title = m.group(1), _html_to_text(m.group(2), 200)
        if href.startswith("//duckduckgo.com/l/") or "uddg=" in href:
            try:
                q = parse_qs(urlparse("https:" + href if href.startswith("//") else href).query)
                href = unquote(q.get("uddg", [href])[0])
            except Exception:
                pass
        if href.startswith("http") and title:
            out.append({"url": href, "title": title})
        if len(out) >= limit:
            break
    return out


async def web_fetch_text(url: str, max_chars: int = 6000) -> str:
    import httpx
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
        }) as client:
            r = await client.get(url)
            if "text/html" not in r.headers.get("content-type", "") and not r.text:
                return ""
            return _html_to_text(r.text, max_chars)
    except Exception as e:
        print(f"[wissen] {url}: {e}", flush=True)
        return ""


async def research_topic(topic: str, n_sources: int = 3) -> str:
    """Recherchiert ein Thema und legt daraus eine Wissensnotiz im Vault an."""
    topic = (topic or "").strip()
    if not topic or not VAULT_ROOT:
        return "Kein Thema oder kein Vault."
    exceeded, reason = is_layer_budget_exceeded("planner")
    if exceeded:
        return f"Budget erschoepft: {reason}"
    hits = await web_search_headless(topic, limit=n_sources + 2)
    if not hits:
        return f"Zu '{topic}' nichts gefunden."
    material, sources = [], []
    for h in hits[:n_sources]:
        text = await web_fetch_text(h["url"])
        if len(text) < 200:
            continue
        material.append(f"QUELLE: {h['title']} ({h['url']})\n{text[:3500]}")
        sources.append(h)
    if not material:
        return f"Zu '{topic}' liessen sich die Seiten nicht lesen."
    # Bestehenden Stand mitgeben, damit die Notiz waechst statt sich zu ersetzen
    vorher = ""
    _stem_pre = _slugify(topic) or "thema"
    _pre_path = os.path.join(VAULT_ROOT, _WISSEN_FOLDER, f"{_stem_pre}.md")
    if os.path.exists(_pre_path):
        try:
            with open(_pre_path, "r", encoding="utf-8") as f:
                _c = f.read()
            _m = re.search(re.escape(_VAULT_WISSEN_START) + r"(.*?)"
                           + re.escape(_VAULT_WISSEN_END), _c, re.DOTALL)
            if _m:
                vorher = _m.group(1)[:2500]
        except Exception:
            pass
    try:
        resp = await ai.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=900,
            system=(
                f"Du fasst fuer Murdock zusammen, was im Netz zu '{topic}' steht. "
                f"Schreib auf Deutsch, sachlich, ohne Werbesprache. Nur was in den "
                f"Quellen steht — nichts ergaenzen, nichts ausschmuecken. Beginne "
                f"mit zwei Saetzen, worum es geht, dann hoechstens acht Stichpunkte "
                f"mit dem, was praktisch brauchbar ist. Wo Quellen sich "
                f"widersprechen oder etwas unklar bleibt, schreib das dazu. Keine "
                f"Ueberschrift, kein Emoji, keine Quellenliste — die haenge ich an. "
                f"Stichpunkte als Markdown mit Bindestrich am Zeilenanfang, keine "
                f"Aufzaehlungszeichen wie Punkte oder Pfeile."
            ),
            messages=[{"role": "user", "content":
                       ((f"BISHERIGER STAND (ergaenzen und korrigieren, nicht "
                         f"einfach wiederholen):\n{vorher}\n\n---\n\n")
                        if vorher else "")
                       + "\n\n---\n\n".join(material)[:24000]}],
        )
        log_api_usage("planner", "claude-haiku-4-5-20251001", resp.usage)
        body = resp.content[0].text.strip()
    except Exception as e:
        return f"Zusammenfassung fehlgeschlagen: {e}"
    if not body:
        return f"Zu '{topic}' kam nichts Verwertbares zurueck."
    folder = os.path.join(VAULT_ROOT, _WISSEN_FOLDER)
    os.makedirs(folder, exist_ok=True)
    stem = _slugify(topic) or "thema"
    full = os.path.join(folder, f"{stem}.md")
    rel = f"{_WISSEN_FOLDER}/{stem}.md"
    today = time.strftime("%Y-%m-%d")
    if not os.path.exists(full):
        try:
            with open(full, "w", encoding="utf-8") as f:
                f.write("---\ntags:\n  - wissen\n  - murdock\n---\n\n"
                        f"# {topic}\n\n"
                        "> [!info] Aus dem Netz zusammengetragen, keine eigene "
                        "Beobachtung. Quellen und Abrufdatum stehen unten.\n\n")
            _track_murdock_vault_write(rel)
        except Exception as e:
            return f"Anlegen fehlgeschlagen: {e}"
    block = (f"## Stand {today}\n\n{body}\n\n### Quellen\n\n"
             + "\n".join(f"- [{h['title'][:90]}]({h['url']}) — abgerufen {today}"
                          for h in sources))
    if _vault_write_managed_block(full, rel, block,
                                   _VAULT_WISSEN_START, _VAULT_WISSEN_END):
        print(f"[wissen] '{topic}' aktualisiert ({len(sources)} Quellen)", flush=True)
        return f"'{topic}' recherchiert, {len(sources)} Quellen, Notiz {rel}"
    return f"'{topic}': nichts Neues gegenueber der bestehenden Notiz."


_GAP_QUESTION_RE = re.compile(
    r"(\?|^(was|wie|wer|wo|wann|warum|wieso|welche|kennst du|weisst du|"
    r"erklaer|erzaehl mir|wusstest du))", re.IGNORECASE)


def note_knowledge_gap(user_text: str) -> bool:
    """Haelt fest, wenn eine Frage kam, zu der nichts im Gedaechtnis stand.
    Aus diesen Luecken waechst die Wissensdatenbank."""
    t = (user_text or "").strip()
    if len(t) < 15 or len(t) > 300:
        return False
    if not _GAP_QUESTION_RE.search(t):
        return False
    now = int(time.time())
    try:
        with _db_lock:
            # Aehnliche Frage schon offen? Dann nur hochzaehlen.
            row = _db.execute(
                "SELECT id, n_hits FROM knowledge_gaps WHERE status='offen' "
                "AND (frage = ? OR instr(lower(frage), lower(?)) > 0) LIMIT 1",
                (t, t[:40]),
            ).fetchone()
            if row:
                _db.execute(
                    "UPDATE knowledge_gaps SET n_hits=?, last_seen=? WHERE id=?",
                    (row[1] + 1, now, row[0]),
                )
            else:
                _db.execute(
                    "INSERT INTO knowledge_gaps(frage, first_seen, last_seen) "
                    "VALUES(?,?,?)", (t[:300], now, now),
                )
        return True
    except Exception as e:
        print(f"[luecke] err: {e}", flush=True)
        return False


async def research_knowledge_gaps(max_topics: int = 2, min_hits: int = 1) -> int:
    """Macht aus offenen Fragen recherchierte Wissensnotizen. Die Frage wird
    zuerst in einen brauchbaren Suchbegriff uebersetzt — 'was ist eigentlich
    mit dem Ding da' taugt nicht als Suche."""
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT id, frage, n_hits FROM knowledge_gaps WHERE status='offen' "
                "AND n_hits >= ? ORDER BY n_hits DESC, last_seen DESC LIMIT ?",
                (min_hits, max_topics * 3),
            ).fetchall()
    except Exception:
        return 0
    if not rows:
        return 0
    fragen = "\n".join(f"{i+1}. {f}" for i, (_id, f, _n) in enumerate(rows))
    try:
        resp = await ai.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=300,
            system=(
                "Unten stehen Fragen, zu denen im Gedaechtnis nichts stand. "
                "Formuliere fuer die hoechstens drei, die sich sinnvoll "
                "recherchieren lassen, je einen knappen Suchbegriff auf Deutsch. "
                "Fragen, die sich auf Persoenliches, auf den laufenden Moment oder "
                "auf den Assistenten selbst beziehen, ueberspringst du — die kann "
                "man nicht nachschlagen.\n"
                "Format pro Zeile:\nNR: <nummer> | THEMA: <suchbegriff>\n"
                "Wenn nichts taugt, gib nur 'KEINE' aus."
            ),
            messages=[{"role": "user", "content": fragen}],
        )
        log_api_usage("planner", "claude-haiku-4-5-20251001", resp.usage)
        text = resp.content[0].text.strip()
    except Exception as e:
        print(f"[luecke] LLM err: {e}", flush=True)
        return 0
    done = 0
    used_ids = []
    for line in text.split("\n"):
        m = re.match(r"\s*(?:NR[:.]?\s*)?(\d+)\s*[:.|)]\s*(?:THEMA[:.]?\s*)?(.+)",
                     line, re.IGNORECASE)
        if not m:
            continue
        idx = int(m.group(1)) - 1
        thema = m.group(2).strip()[:120]
        if idx < 0 or idx >= len(rows) or len(thema) < 4:
            continue
        res = await research_topic(thema)
        print(f"[luecke] {res}", flush=True)
        gid = rows[idx][0]
        used_ids.append((thema, gid))
        if "recherchiert" in res:
            done += 1
        if done >= max_topics:
            break
    try:
        with _db_lock:
            for thema, gid in used_ids:
                _db.execute(
                    "UPDATE knowledge_gaps SET status='recherchiert', thema=? "
                    "WHERE id=?", (thema, gid))
            # Nicht verwertbare Fragen nicht ewig mitschleppen
            _db.execute(
                "UPDATE knowledge_gaps SET status='verworfen' WHERE status='offen' "
                "AND last_seen < ?", (int(time.time()) - 30 * 86400,))
    except Exception:
        pass
    return done


def knowledge_gap_report(limit: int = 12) -> str:
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT frage, n_hits, status, thema FROM knowledge_gaps "
                "ORDER BY status, n_hits DESC LIMIT ?", (limit,)
            ).fetchall()
    except Exception as e:
        return f"DB-Fehler: {e}"
    if not rows:
        return "Bisher keine Wissensluecken erfasst."
    lines = ["Wissensluecken:"]
    for frage, n, status, thema in rows:
        suffix = f" -> {thema}" if thema else ""
        lines.append(f"  [{status}, {n}x] {frage[:90]}{suffix}")
    return "\n".join(lines)


def refresh_calendar_cache() -> str:
    """Baut die Datei calendar_cache.json, die der Signalweg seit jeher liest —
    die es aber nie gab. Quelle sind die Zeilen in 'Termine.md' im Vault und,
    falls in der Config hinterlegt, eine ICS-Adresse."""
    events = []
    # (a) Termine.md im Vault: "YYYY-MM-DD HH:MM | Titel"
    if VAULT_ROOT:
        path = os.path.join(VAULT_ROOT, "Termine.md")
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    lines = f.read().split("\n")
                fenced = _vault_code_fence_lines(lines)
                for i, line in enumerate(lines):
                    if i in fenced:
                        continue  # das Beispiel in der Anleitung ist kein Termin
                    m = re.match(
                        r"^\s*[-*]?\s*(\d{4}-\d{2}-\d{2})[ T]"
                        r"(\d{1,2}:\d{2})\s*[|-]\s*(.+?)\s*$", line)
                    if m:
                        hh, mm = m.group(2).split(":")
                        events.append({
                            "start": f"{m.group(1)}T{int(hh):02d}:{mm}:00",
                            "title": m.group(3)[:120],
                            "quelle": "Termine.md",
                        })
            except Exception as e:
                print(f"[kalender] Termine.md: {e}", flush=True)
    # (b) Optionale ICS-Adresse aus der Config
    ics_url = (config.get("calendar_ics_url") or "").strip()
    if ics_url:
        try:
            import httpx
            with httpx.Client(timeout=20, follow_redirects=True) as client:
                text = client.get(ics_url).text
            cur = {}
            for raw in text.split("\n"):
                line = raw.strip()
                if line == "BEGIN:VEVENT":
                    cur = {}
                elif line.startswith("DTSTART"):
                    val = line.split(":", 1)[-1].strip()
                    m = re.match(r"^(\d{4})(\d{2})(\d{2})T?(\d{2})?(\d{2})?", val)
                    if m:
                        y, mo, d = m.group(1), m.group(2), m.group(3)
                        hh = m.group(4) or "00"
                        mi = m.group(5) or "00"
                        cur["start"] = f"{y}-{mo}-{d}T{hh}:{mi}:00"
                elif line.startswith("SUMMARY"):
                    cur["title"] = line.split(":", 1)[-1].strip()[:120]
                elif line == "END:VEVENT" and cur.get("start"):
                    cur["quelle"] = "ics"
                    events.append(dict(cur))
                    cur = {}
        except Exception as e:
            print(f"[kalender] ICS: {e}", flush=True)
    path = os.path.join(os.path.dirname(__file__), "calendar_cache.json")
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"events": events, "updated": int(time.time())}, f,
                      ensure_ascii=False, indent=1)
    except Exception as e:
        return f"Schreibfehler: {e}"
    upcoming = sum(1 for e in events
                   if e.get("start", "") >= time.strftime("%Y-%m-%dT%H:%M:%S"))
    print(f"[kalender] {len(events)} Termine, davon {upcoming} kuenftig", flush=True)
    return f"{len(events)} Termine eingelesen, {upcoming} liegen in der Zukunft"


async def build_self_note() -> str:
    """Eine Wissensnotiz ueber Murdock selbst. Auf 'was kannst du eigentlich'
    antwortet er bisher aus dem Systemprompt — ueber seinen Aufbau, seine
    Geschichte und die Gruende dahinter weiss er nichts."""
    if not DEV_FOLDER:
        return "Kein Dev-Ordner konfiguriert."
    exceeded, reason = is_layer_budget_exceeded("planner")
    if exceeded:
        return f"Budget erschoepft: {reason}"
    root = os.path.dirname(__file__)
    material = []
    for fn in ("CLAUDE.md", "PRODUCT.md", "DESIGN.md", "README.md"):
        p = os.path.join(root, fn)
        if os.path.exists(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    material.append(f"=== {fn} ===\n{f.read()[:4000]}")
            except Exception:
                pass
    # Laufende Konfiguration schlaegt die Doku — README und CLAUDE.md hinken
    # dem Stand hinterher und behaupten sonst laengst ersetzte Bausteine.
    try:
        ist = [
            f"- Sprachausgabe: {config.get('tts_engine', '?')}",
            f"- Spracherkennung: Vosk lokal (Wake-Word) + Browser-Diktat",
            f"- Sprachmodell: claude-haiku-4-5",
            f"- Vault: {os.path.basename(VAULT_ROOT or '?')}",
            f"- Twitch angebunden: {bool(TWITCH_BROADCASTER_ID)}",
        ]
        material.insert(0, "=== LAUFENDE KONFIGURATION (gilt vor der Doku) ===\n"
                        + "\n".join(ist))
    except Exception:
        pass
    # Handlungsvorrat aus dem Systemprompt ziehen
    try:
        static, _dyn, _parts = build_system_prompts()
        actions = sorted(set(re.findall(r"\[ACTION:([A-Z_]+)\]", static)))
        if actions:
            material.append("=== Aktionen ===\n" + ", ".join(actions))
    except Exception:
        actions = []
    # Was zuletzt dazugekommen ist
    try:
        import subprocess
        log = subprocess.run(["git", "log", "--oneline", "-15"], cwd=root,
                             capture_output=True, text=True, timeout=10).stdout
        if log.strip():
            material.append("=== Letzte Aenderungen ===\n" + log[:1500])
    except Exception:
        pass
    if len(material) < 2:
        return "Zu wenig Material fuer eine Selbstbeschreibung."
    try:
        resp = await ai.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=900,
            system=(
                "Du beschreibst Murdock — dich selbst — fuer eine Notiz im Vault. "
                "Aus dem Material unten: was du bist, was du kannst, wie du "
                "aufgebaut bist, was zuletzt dazugekommen ist. Schreib in der "
                "Ich-Form, sachlich, ohne Werbung, hoechstens zwei Absaetze plus "
                "eine knappe Liste deiner Faehigkeiten in Alltagssprache — nicht "
                "die Aktionsnamen abschreiben, sondern was man damit tun kann. "
                "Keine Ueberschrift, kein Emoji. Wo die Doku der laufenden "
                "Konfiguration widerspricht, gilt die Konfiguration."
            ),
            messages=[{"role": "user", "content": "\n\n".join(material)[:20000]}],
        )
        log_api_usage("planner", "claude-haiku-4-5-20251001", resp.usage)
        body = resp.content[0].text.strip()
    except Exception as e:
        return f"Selbstbeschreibung fehlgeschlagen: {e}"
    if len(body) < 100:
        return "Selbstbeschreibung blieb leer."
    full = os.path.join(DEV_FOLDER, "Ueber Murdock.md")
    rel = os.path.relpath(full, VAULT_ROOT).replace(os.sep, "/") if VAULT_ROOT else "Ueber Murdock.md"
    if not os.path.exists(full):
        try:
            with open(full, "w", encoding="utf-8") as f:
                f.write("---\ntyp: reflexion\nquelle: murdock\ntags:\n"
                        "  - murdock\n---\n\n# Ueber Murdock\n\n"
                        "Was Murdock ueber sich selbst weiss, aus dem Quelltext "
                        "und den Projektunterlagen gezogen. Wird mitgepflegt.\n\n")
            _track_murdock_vault_write(rel)
        except Exception as e:
            return f"Anlegen fehlgeschlagen: {e}"
    block = (f"## Stand {time.strftime('%Y-%m-%d')}\n\n{body}\n\n"
             f"({len(actions)} Aktionen im Handlungsvorrat)")
    _vault_write_managed_block(full, rel, block,
                                _VAULT_WISSEN_START, _VAULT_WISSEN_END)
    return f"Selbstbeschreibung aktualisiert ({len(body)} Zeichen, {len(actions)} Aktionen)"


def write_wissen_index() -> str:
    """Ein Inhaltsverzeichnis fuer die Wissensdatenbank. Ohne das wird eine
    wachsende Sammlung schnell unuebersichtlich."""
    if not VAULT_ROOT:
        return "Kein Vault konfiguriert."
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT path, title, mtime FROM vault_index WHERE path LIKE ? "
                "ORDER BY title", (_WISSEN_FOLDER + "/%",)
            ).fetchall()
    except Exception as e:
        return f"DB-Fehler: {e}"
    entries = [(p, t, m) for p, t, m in rows
               if _vault_note_stem(p).lower() not in ("themen", "index")]
    if not entries:
        return "Noch keine Wissensnotizen."
    refresh_ambiguous_stems()
    now = time.time()
    lines = [f"## Bestand ({len(entries)} Eintraege)", ""]
    for p, t, m in entries:
        age = int((now - (m or now)) / 86400)
        stand = "aktuell" if age <= 14 else f"{age}d alt"
        lines.append(f"- {_vault_wikilink(p, t or _vault_note_stem(p))} — {stand}")
    lines += ["", f"Gepflegt ueber [[Themen]]. Neue Eintraege entstehen auch aus "
                  f"Fragen, auf die Murdock keine Antwort hatte."]
    full = os.path.join(VAULT_ROOT, _WISSEN_FOLDER, "Index.md")
    rel = f"{_WISSEN_FOLDER}/Index.md"
    if not os.path.exists(full):
        try:
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as f:
                f.write("---\ntyp: steuerung\nquelle: murdock\ntags:\n"
                        "  - wissen\n  - murdock\n---\n\n# Wissensdatenbank\n\n"
                        "Alles, was Murdock im Netz nachgeschlagen hat. Jede Notiz "
                        "traegt ihre Quellen und ihr Abrufdatum.\n\n")
            _track_murdock_vault_write(rel)
        except Exception as e:
            return f"Anlegen fehlgeschlagen: {e}"
    _vault_write_managed_block(full, rel, "\n".join(lines),
                                _VAULT_WISSEN_START, _VAULT_WISSEN_END)
    return f"Wissens-Index geschrieben ({len(entries)} Eintraege)"


def read_research_watchlist() -> list[str]:
    """Themenliste aus 'Wissen/Themen.md' — eine Zeile je Thema, als Liste."""
    if not VAULT_ROOT:
        return []
    path = os.path.join(VAULT_ROOT, _WISSEN_FOLDER, "Themen.md")
    if not os.path.exists(path):
        return []
    out = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
    except Exception:
        return []
    # Frontmatter abschneiden — die tags-Liste ist keine Themenliste
    fm = _VAULT_FRONTMATTER_PATTERN.match(content)
    if fm:
        content = content[fm.end():]
    for line in content.split("\n"):
        m = re.match(r"^\s*[-*]\s+(.+?)\s*$", line)
        if m and not m.group(1).startswith(("[[", "<!--", "#")):
            out.append(m.group(1)[:120])
    return out[:40]


async def refresh_research_notes(max_topics: int = 2, stale_days: int = 14) -> int:
    """Nimmt sich die aeltesten Themen der Watchlist vor. Bewusst wenige pro
    Nacht — es geht um Aktualitaet, nicht darum, das Netz leerzusaugen."""
    topics = read_research_watchlist()
    if not topics or not VAULT_ROOT:
        return 0
    folder = os.path.join(VAULT_ROOT, _WISSEN_FOLDER)
    cutoff = time.time() - stale_days * 86400
    pending = []
    for t in topics:
        p = os.path.join(folder, f"{_slugify(t) or 'thema'}.md")
        try:
            age = os.path.getmtime(p) if os.path.exists(p) else 0
        except Exception:
            age = 0
        if age < cutoff:
            pending.append((age, t))
    pending.sort()
    done = 0
    for _age, t in pending[:max_topics]:
        res = await research_topic(t)
        print(f"[wissen] {res}", flush=True)
        if "recherchiert" in res:
            done += 1
    return done


# ===========================================================================
# === Vault-Struktur: Eigenschaften und Zeitgeruest =========================
# ===========================================================================
_VAULT_ZEIT_START = "<!-- murdock:zeit:start -->"
_VAULT_ZEIT_END = "<!-- murdock:zeit:end -->"
_VAULT_WOCHEN_FOLDER = "Wochen"
_DAILY_NAME_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")


def _parse_frontmatter(content: str) -> tuple[dict, str]:
    """Einfacher YAML-Leser fuer flache Schluessel und Listen. Reicht fuer das,
    was in diesem Vault steht — eine echte YAML-Bibliothek ist nicht installiert."""
    m = _VAULT_FRONTMATTER_PATTERN.match(content)
    if not m:
        return ({}, content)
    data: dict = {}
    key = None
    for line in m.group(1).split("\n"):
        li = re.match(r"^([A-Za-z_][\w-]*):\s*(.*)$", line)
        item = re.match(r"^\s+-\s+(.*)$", line)
        if li:
            key = li.group(1)
            val = li.group(2).strip()
            data[key] = val if val else []
        elif item and key is not None:
            if not isinstance(data.get(key), list):
                data[key] = []
            data[key].append(item.group(1).strip())
    return (data, content[m.end():])


def _render_frontmatter(data: dict) -> str:
    lines = ["---"]
    for k, v in data.items():
        if isinstance(v, list):
            if not v:
                continue
            lines.append(f"{k}:")
            lines += [f"  - {x}" for x in v]
        else:
            sv = str(v)
            if any(c in sv for c in ":#[]{}") and not sv.startswith('"'):
                sv = '"' + sv.replace('"', "'") + '"'
            lines.append(f"{k}: {sv}")
    lines.append("---")
    return "\n".join(lines) + "\n"


def _note_type_of(rel: str) -> str:
    low = rel.lower()
    if low.startswith("hubs/"):
        return "hub"
    if low.startswith("entitaeten/"):
        return "entitaet"
    if low.startswith("wissen/"):
        return "wissen"
    if low.startswith("chatters/"):
        return "chatter"
    if low.startswith(_VAULT_WOCHEN_FOLDER.lower() + "/"):
        return "woche"
    if "week-plan/" in low:
        return "wochenplan"
    if "week-highlights/" in low:
        return "wochen-highlights"
    if "monats-rueckblick/" in low:
        return "monats-rueckblick"
    if "stream-vods/" in low:
        return "stream-vod"
    if low.startswith("inbox/"):
        return "notiz"
    if _DAILY_NAME_RE.match(_vault_note_stem(rel)):
        return "tagebuch"
    if low in ("murdock development/persona.md", "murdock development/uebersicht.md",
               "murdock development/murdock-lessons.md",
               "murdock development/frage-kanal.md", "wissen/themen.md",
               "wissen/index.md", "termine.md", "gehirn.md"):
        return "steuerung"
    if low.startswith("murdock development/"):
        return "reflexion"
    return "notiz"


_AUTO_TYPES = {"hub", "entitaet", "wissen", "woche", "wochenplan",
               "wochen-highlights", "monats-rueckblick", "chatter"}


def _iso_week(date_s: str) -> str:
    try:
        y, m, d = (int(x) for x in date_s.split("-"))
        iso = time.strptime(f"{y}-{m:02d}-{d:02d}", "%Y-%m-%d")
        import datetime
        yy, ww, _dd = datetime.date(y, m, d).isocalendar()
        return f"{yy}-KW{ww:02d}"
    except Exception:
        return ""


def _date_of_note(rel: str) -> str:
    """Datum aus dem Dateinamen — Tagesnotiz oder datiertes Inbox-Stueck."""
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", _vault_note_stem(rel))
    return m.group(1) if m else ""


def normalize_vault_frontmatter(max_notes: int = 400) -> str:
    """Traegt einheitliche Eigenschaften nach: Typ, Datum, Woche, bei
    Tagesnotizen zusaetzlich Stimmung und ob gestreamt wurde. Ohne die ist der
    Vault nicht abfragbar — 56 von 119 Notizen hatten gar keine."""
    if not VAULT_ROOT:
        return "Kein Vault konfiguriert."
    changed = 0
    for rel in list_vault_notes()[:max_notes]:
        rel_norm = rel.replace("\\", "/")
        if _vault_is_backup_note(rel_norm):
            continue
        full = os.path.join(VAULT_ROOT, rel)
        try:
            with open(full, "r", encoding="utf-8") as f:
                content = f.read()
        except Exception:
            continue
        fm, body = _parse_frontmatter(content)
        before = dict(fm)
        typ = _note_type_of(rel_norm)
        fm["typ"] = typ
        datum = _date_of_note(rel_norm)
        if datum:
            fm["datum"] = datum
            wk = _iso_week(datum)
            if wk:
                fm["woche"] = wk
        if typ in _AUTO_TYPES and "quelle" not in fm:
            fm["quelle"] = "murdock"
        if typ == "tagebuch":
            mood = re.search(r"^-\s*\[\d{1,2}:\d{2}\]\s*(\d{1,2})\s*\|", body,
                              re.MULTILINE)
            if mood:
                fm["stimmung"] = int(mood.group(1))
            fm["stream"] = "true" if re.search(
                r"stream|twitch|clip", body, re.IGNORECASE) else "false"
        if fm == before:
            continue
        try:
            with open(full, "w", encoding="utf-8") as f:
                f.write(_render_frontmatter(fm) + body.lstrip("\n"))
            _track_murdock_vault_write(rel_norm)
            changed += 1
        except Exception as e:
            print(f"[frontmatter] {rel_norm}: {e}", flush=True)
    print(f"[frontmatter] {changed} Notizen mit Eigenschaften versehen", flush=True)
    return f"{changed} Notizen mit Eigenschaften versehen"


def build_time_scaffold() -> str:
    """Baut das Zeitgeruest: eine Notiz je Kalenderwoche, die ihre Tage, den
    Wochenplan und die Highlights zusammenfuehrt, und in jeder Tagesnotiz ein
    Block mit Vortag, Folgetag und Woche. Vorher lagen 28 Tage, 15 Plaene und
    13 Highlight-Notizen unverbunden nebeneinander."""
    if not VAULT_ROOT:
        return "Kein Vault konfiguriert."
    days, plans, highs, inbox = {}, {}, {}, {}
    for rel in list_vault_notes():
        rel_norm = rel.replace("\\", "/")
        if _vault_is_backup_note(rel_norm):
            continue
        stem = _vault_note_stem(rel_norm)
        typ = _note_type_of(rel_norm)
        if typ == "tagebuch":
            days[stem] = rel_norm
        elif typ == "wochenplan":
            plans[stem] = rel_norm
        elif typ == "wochen-highlights":
            highs[stem] = rel_norm
        elif typ == "notiz" and _date_of_note(rel_norm):
            inbox.setdefault(_date_of_note(rel_norm), []).append(rel_norm)
    if not days:
        return "Keine Tagesnotizen gefunden."
    refresh_ambiguous_stems()
    ordered = sorted(days)
    by_week: dict = {}
    for d in ordered:
        wk = _iso_week(d)
        if wk:
            by_week.setdefault(wk, []).append(d)
    # Wochennotizen
    folder = os.path.join(VAULT_ROOT, _VAULT_WOCHEN_FOLDER)
    os.makedirs(folder, exist_ok=True)
    weeks = sorted(set(list(by_week) + list(plans) + list(highs)))
    n_weeks = 0
    for i, wk in enumerate(weeks):
        prev_w = weeks[i - 1] if i > 0 else ""
        next_w = weeks[i + 1] if i < len(weeks) - 1 else ""
        wk_rel = f"{_VAULT_WOCHEN_FOLDER}/{wk}.md"
        lines = [f"## Woche {wk}", ""]
        if by_week.get(wk):
            lines.append("Tage:")
            lines += [f"- [[{d}]]" for d in by_week[wk]]
            lines.append("")
        if wk in plans:
            lines.append(f"Plan: {_vault_wikilink(plans[wk], 'Wochenplan ' + wk)}")
        if wk in highs:
            lines.append(f"Highlights: {_vault_wikilink(highs[wk], 'Highlights ' + wk)}")
        nav = []
        if prev_w:
            nav.append("< " + _vault_wikilink(
                f"{_VAULT_WOCHEN_FOLDER}/{prev_w}.md", prev_w))
        if next_w:
            nav.append(_vault_wikilink(
                f"{_VAULT_WOCHEN_FOLDER}/{next_w}.md", next_w) + " >")
        if nav:
            lines += ["", " · ".join(nav)]
        full = os.path.join(folder, f"{wk}.md")
        rel = f"{_VAULT_WOCHEN_FOLDER}/{wk}.md"
        if not os.path.exists(full):
            try:
                with open(full, "w", encoding="utf-8") as f:
                    f.write(f"---\ntyp: woche\nwoche: {wk}\nquelle: murdock\n"
                            f"tags:\n  - woche\n  - murdock\n---\n\n# {wk}\n\n")
                _track_murdock_vault_write(rel)
            except Exception as e:
                print(f"[zeit] {rel}: {e}", flush=True)
                continue
        if _vault_write_managed_block(full, rel, "\n".join(lines),
                                       _VAULT_ZEIT_START, _VAULT_ZEIT_END):
            n_weeks += 1
    # Tagesnotizen verketten
    n_days = 0
    for i, d in enumerate(ordered):
        rel = days[d]
        full = os.path.join(VAULT_ROOT, rel.replace("/", os.sep))
        nav = []
        if i > 0:
            nav.append(f"< [[{ordered[i-1]}]]")
        wk = _iso_week(d)
        if wk:
            nav.append(_vault_wikilink(f"{_VAULT_WOCHEN_FOLDER}/{wk}.md", wk))
        if i < len(ordered) - 1:
            nav.append(f"[[{ordered[i+1]}]] >")
        lines = [" · ".join(nav)] if nav else []
        if inbox.get(d):
            lines += ["", "Notizen von diesem Tag:"]
            lines += [f"- {_vault_wikilink(p, _vault_note_stem(p))}" for p in inbox[d]]
        if not lines:
            continue
        if _vault_write_managed_block(full, rel, "\n".join(lines),
                                       _VAULT_ZEIT_START, _VAULT_ZEIT_END):
            n_days += 1
    return (f"Zeitgeruest: {n_weeks} Wochennotizen, {n_days} Tage verkettet, "
            f"{sum(len(v) for v in inbox.values())} Inbox-Stuecke zugeordnet")


async def detect_vault_contradictions(max_pairs: int = 6,
                                      min_sim: float = 0.72) -> int:
    """Sucht Notizenpaare, die sehr aehnlich klingen aber aus verschiedenen
    Zeiten stammen, und laesst pruefen, ob die neuere die aeltere widerlegt.
    Ohne das wachsen sich widersprechende Staende einfach nebeneinander."""
    exceeded, reason = is_layer_budget_exceeded("judge")
    if exceeded:
        return 0
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT path, title, first_chars, mtime, embed FROM vault_index "
                "WHERE embed IS NOT NULL AND path NOT LIKE 'Hubs/%' "
                "AND path NOT LIKE 'Wochen/%'"
            ).fetchall()
            known = {(a, b) for a, b in _db.execute(
                "SELECT path_a, path_b FROM vault_contradictions").fetchall()}
    except Exception:
        return 0
    if len(rows) < 4:
        return 0
    pairs = []
    for i in range(len(rows)):
        for j in range(i + 1, len(rows)):
            a, b = rows[i], rows[j]
            ta = _vault_note_timestamp(a[0], a[3])
            tb = _vault_note_timestamp(b[0], b[3])
            if abs(ta - tb) < 3 * 86400:
                continue  # gleiche Zeit, kein Widerspruch im Sinne von veraltet
            # Zwei Tagesnotizen widersprechen sich nicht — sie protokollieren
            # verschiedene Tage. Interessant ist nur, wenn eine Aussage ueber
            # einen Sachverhalt veraltet ist.
            ta_typ, tb_typ = _note_type_of(a[0]), _note_type_of(b[0])
            faktisch = {"entitaet", "wissen", "reflexion", "steuerung"}
            if ta_typ not in faktisch and tb_typ not in faktisch:
                continue
            key = tuple(sorted((a[0], b[0])))
            if key in known:
                continue
            sim = cosine_sim_bytes(a[4], b[4])
            if sim >= min_sim:
                pairs.append((sim, a, b))
    if not pairs:
        return 0
    pairs.sort(key=lambda x: -x[0])
    found = 0
    for sim, a, b in pairs[:max_pairs]:
        older, newer = ((a, b) if _vault_note_timestamp(a[0], a[3])
                        < _vault_note_timestamp(b[0], b[3]) else (b, a))
        try:
            resp = await ai.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=200,
                system=(
                    "Zwei Notizen aus demselben Vault, die aehnlich klingen. "
                    "Pruefe, ob die neuere der aelteren inhaltlich WIDERSPRICHT — "
                    "also ob ein Sachverhalt sich geaendert hat und der alte Stand "
                    "damit falsch ist. Blosse Aehnlichkeit oder Wiederholung ist "
                    "KEIN Widerspruch. Antworte mit 'NEIN' oder mit "
                    "'JA: <ein Satz, was sich geaendert hat>'."
                ),
                messages=[{"role": "user", "content":
                           f"AELTER ({time.strftime('%Y-%m-%d', time.localtime(_vault_note_timestamp(older[0], older[3])))}): "
                           f"{older[1]}\n{(older[2] or '')[:900]}\n\n"
                           f"NEUER ({time.strftime('%Y-%m-%d', time.localtime(_vault_note_timestamp(newer[0], newer[3])))}): "
                           f"{newer[1]}\n{(newer[2] or '')[:900]}"}],
            )
            log_api_usage("judge", "claude-haiku-4-5-20251001", resp.usage)
            verdict = resp.content[0].text.strip()
        except Exception as e:
            print(f"[widerspruch] LLM err: {e}", flush=True)
            continue
        if not verdict.upper().startswith("JA"):
            continue
        summary = verdict.split(":", 1)[-1].strip()[:280]
        try:
            with _db_lock:
                _db.execute(
                    "INSERT OR IGNORE INTO vault_contradictions(ts, path_a, path_b, "
                    "similarity, summary, status) VALUES(?,?,?,?,?,'open')",
                    (int(time.time()), older[0], newer[0], round(sim, 3), summary),
                )
            found += 1
            print(f"[widerspruch] {older[0]} vs {newer[0]}: {summary[:80]}", flush=True)
        except Exception:
            pass
    return found


def vault_contradiction_report(limit: int = 10) -> str:
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT ts, path_a, path_b, summary FROM vault_contradictions "
                "WHERE status='open' ORDER BY ts DESC LIMIT ?", (limit,)
            ).fetchall()
    except Exception as e:
        return f"DB-Fehler: {e}"
    if not rows:
        return "Keine offenen Widersprueche im Vault."
    lines = [f"Widersprueche im Vault ({len(rows)}):"]
    for ts, a, b, summ in rows:
        d = time.strftime("%d.%m.", time.localtime(ts))
        lines.append(f"  [{d}] {_vault_note_stem(a)} -> {_vault_note_stem(b)}: {summ}")
    return "\n".join(lines)


def build_vault_hubs(min_notes: int = 2, dry_run: bool = False) -> str:
    """Erzeugt pro wiederkehrendem Tag eine Hub-Notiz unter Hubs/, die alle
    Notizen mit diesem Tag auflistet. Das gibt dem Graph Zentren statt lauter
    gleichrangiger Tagesnotizen."""
    if not VAULT_ROOT:
        return "Kein Vault konfiguriert."
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT path, title, tags FROM vault_index WHERE tags != ''"
            ).fetchall()
    except Exception as e:
        return f"DB-Fehler: {e}"
    from collections import defaultdict
    by_tag = defaultdict(list)
    for rel, title, tags in rows:
        if rel.startswith(_VAULT_HUB_FOLDER + "/") or _vault_is_backup_note(rel):
            continue
        for tag in (tags or "").split(","):
            tag = tag.strip().lower()
            if tag and tag not in ("moc", "murdock"):
                by_tag[tag].append((rel, title))
    hubs = {t: notes for t, notes in by_tag.items() if len(notes) >= min_notes}
    if not hubs:
        return f"Kein Tag kommt {min_notes}x oder oefter vor."
    if dry_run:
        return "DRY-RUN Hubs: " + ", ".join(
            f"{t} ({len(n)})" for t, n in sorted(hubs.items(), key=lambda kv: -len(kv[1])))
    refresh_ambiguous_stems()
    hub_dir = os.path.join(VAULT_ROOT, _VAULT_HUB_FOLDER)
    os.makedirs(hub_dir, exist_ok=True)
    written = 0
    for tag, notes in hubs.items():
        stem = _slugify(tag) or "tag"
        full = os.path.join(hub_dir, f"{stem}.md")
        rel = f"{_VAULT_HUB_FOLDER}/{stem}.md"
        lines = [f"## Notizen mit #{tag}", ""]
        for r, t in sorted(notes):
            lines.append(f"- {_vault_wikilink(r, t)}")
        if not os.path.exists(full):
            try:
                with open(full, "w", encoding="utf-8") as f:
                    f.write("---\ntags:\n  - moc\n  - murdock\n---\n\n"
                            f"# {tag}\n\nAutomatisch gepflegter Hub. Was du unterhalb "
                            "des Blocks schreibst, bleibt stehen.\n\n")
                _track_murdock_vault_write(rel)
            except Exception as e:
                print(f"[vault-brain] hub create err {rel}: {e}", flush=True)
                continue
        if _vault_write_managed_block(full, rel, "\n".join(lines)):
            written += 1
    print(f"[vault-brain] {written} Hub-Notizen aktualisiert", flush=True)
    return f"{written} Hub-Notizen unter {_VAULT_HUB_FOLDER}/ aktualisiert ({len(hubs)} Tags)"


def _slugify(s: str) -> str:
    """Atomic-Note-Slug: nur lowercase, dash, alphanumerisch. Umlaute werden
    umschrieben, sonst tragen Dateinamen Zeichen, die auf dem Weg durch
    Konsole und Sync gern kaputtgehen."""
    s = (s or "").lower()
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        s = s.replace(a, b)
    s = re.sub(r"[^\w\s-]", "", s)
    s = re.sub(r"[\s_-]+", "-", s).strip("-")
    return s[:60] or "note"


def _clean_tags(tags: list[str], limit: int = 6) -> list[str]:
    """Macht aus dem, was das Modell liefert, benutzbare Tags.

    Vorher wurden nur Leerzeichen zu Bindestrichen. Ein ganzer Satz als
    "Tag" blieb damit ein Tag, und die Frontmatter-Zeile war kein gueltiges
    YAML mehr. Also: klein schreiben, nur a-z 0-9 / _ -, zu lange und leere
    raus, Anzahl begrenzen."""
    raus = []
    for t in tags:
        t = (t or "").strip().lower()
        t = re.sub(r"[\s_]+", "-", t)
        t = re.sub(r"[^a-z0-9äöüß/\-]", "", t)
        t = re.sub(r"-{2,}", "-", t).strip("-/")
        # Ein Tag ist ein Schlagwort, kein Satz. Was laenger ist als 30
        # Zeichen oder mehr als zwei Bindestriche hat, war einer.
        if not t or len(t) > 30 or t.count("-") > 2:
            continue
        if t not in raus:
            raus.append(t)
    return sorted(raus)[:limit]


def vault_create_atomic_note(title: str, body: str, tags: list[str] | None = None,
                              links: list[str] | None = None,
                              folder: str | None = None) -> str:
    """Erzeugt Atomic-Note unter <inbox|folder>/YYYY-MM-DD-<slug>.md mit
    Frontmatter (tags, created, source=murdock). folder=None nutzt TASKS_FILE
    (echter Obsidian-Inbox-Pfad). Returns relativer Pfad (zum VAULT_ROOT) oder ''."""
    if not VAULT_ROOT or not title.strip():
        return ""
    date_str = time.strftime("%Y-%m-%d")
    slug = _slugify(title)
    fname = f"{date_str}-{slug}.md"
    if folder:
        folder_path = os.path.join(VAULT_ROOT, folder)
    elif TASKS_FILE and os.path.isdir(TASKS_FILE):
        folder_path = TASKS_FILE  # echter Inbox-Pfad
    else:
        folder_path = os.path.join(VAULT_ROOT, "Inbox")
    full_path = os.path.join(folder_path, fname)
    # Path-safety
    try:
        full_real = os.path.realpath(full_path)
        root_real = os.path.realpath(VAULT_ROOT)
        if not full_real.startswith(root_real + os.sep):
            return ""
    except Exception:
        return ""
    try:
        os.makedirs(folder_path, exist_ok=True)
    except Exception as e:
        print(f"[atomic-note] mkdir err: {e}", flush=True)
        return ""
    if os.path.exists(full_path):
        # Bereits da — appende statt overwrite
        try:
            with open(full_path, "a", encoding="utf-8") as f:
                f.write(f"\n\n## Update {time.strftime('%H:%M')}\n{body.strip()}\n")
            return os.path.relpath(full_path, VAULT_ROOT).replace("\\", "/")
        except Exception as e:
            print(f"[atomic-note] append err: {e}", flush=True)
            return ""
    # Neue Note
    tag_list = _clean_tags(["murdock", "atomic"] + (tags or []))
    fm = (
        "---\n"
        f"created: {time.strftime('%Y-%m-%dT%H:%M:%S')}\n"
        f"source: murdock-auto\n"
        f"tags: [{', '.join(tag_list)}]\n"
        "---\n\n"
    )
    h1 = f"# {title.strip()}\n\n"
    body_block = body.strip() + "\n"
    if links:
        links_block = "\n## Verknuepfungen\n" + "\n".join(f"- [[{l}]]" for l in links if l) + "\n"
    else:
        links_block = ""
    try:
        with open(full_path, "w", encoding="utf-8") as f:
            f.write(fm + h1 + body_block + links_block)
        rel = os.path.relpath(full_path, VAULT_ROOT).replace("\\", "/")
        try:
            _track_murdock_vault_write(rel)
        except Exception:
            pass
        print(f"  [atomic-note] created: {rel}", flush=True)
        return rel
    except Exception as e:
        print(f"[atomic-note] write err: {e}", flush=True)
        return ""


def vault_append_to_daily(text: str, header: str = "") -> str:
    """Appendet text zur heutigen Daily-Note (sucht 'Daily Notes/' oder root).
    Erzeugt die Note falls sie nicht existiert."""
    if not VAULT_ROOT or not text.strip():
        return ""
    date_str = time.strftime("%Y-%m-%d")
    # Prefer 'Daily Notes/' folder, fallback root
    candidates = [
        os.path.join(VAULT_ROOT, "Daily Notes", f"{date_str}.md"),
        os.path.join(VAULT_ROOT, "Daily", f"{date_str}.md"),
        os.path.join(VAULT_ROOT, f"{date_str}.md"),
    ]
    target = None
    for c in candidates:
        if os.path.exists(c):
            target = c
            break
    if target is None:
        # Erstelle in Daily Notes/ (oder root falls Verzeichnis fehlt)
        daily_dir = os.path.join(VAULT_ROOT, "Daily Notes")
        if not os.path.isdir(daily_dir):
            daily_dir = VAULT_ROOT
        target = os.path.join(daily_dir, f"{date_str}.md")
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "w", encoding="utf-8") as f:
                f.write(f"# {date_str}\n\n")
        except Exception as e:
            print(f"[daily-note] create err: {e}", flush=True)
            return ""
    try:
        with open(target, "a", encoding="utf-8") as f:
            if header:
                f.write(f"\n## {header}\n")
            else:
                f.write(f"\n### Update {time.strftime('%H:%M')}\n")
            f.write(text.strip() + "\n")
        rel = os.path.relpath(target, VAULT_ROOT).replace("\\", "/")
        try:
            _track_murdock_vault_write(rel)
        except Exception:
            pass
        return rel
    except Exception as e:
        print(f"[daily-note] append err: {e}", flush=True)
        return ""


def _extract_topic_candidates(user_text: str) -> list[str]:
    """Extrahiere mehr-Wort-Topic-Kandidaten aus User-Text fuer Wikilink-Walk.
    Pickt Nomen-Cluster (Wort beginnt gross) + bekannte Vault-Titles aus dem Index."""
    cands = set()
    # 1) Quoted topics
    for m in re.findall(r'"([^"]{3,40})"', user_text):
        cands.add(m.strip())
    # 2) Match gegen bestehende Vault-Titles (case-insens., wort-grenze)
    try:
        with _db_lock:
            titles = [r[0] for r in _db.execute(
                "SELECT title FROM vault_index WHERE title != '' LIMIT 500"
            ).fetchall()]
    except Exception:
        titles = []
    low_text = user_text.lower()
    for t in titles:
        tl = t.lower()
        if 3 < len(tl) < 40 and tl in low_text:
            cands.add(t)
    return list(cands)[:3]


async def _vault_index_loop():
    """Background: alle 10min inkrementell re-indizieren + manuelle Aenderungen
    detektieren. Erste Runde unmittelbar."""
    global _VAULT_INDEX_LAST_SCAN
    # Initial-Run leicht verzoegert damit Embedder erstmal lazy-loadet
    await asyncio.sleep(20)
    while True:
        try:
            if VAULT_ROOT and os.path.isdir(VAULT_ROOT):
                # Neue Nachrichten einbetten, damit das Gespraechsgedaechtnis
                # nicht hinterherhinkt
                try:
                    await asyncio.get_running_loop().run_in_executor(
                        None, backfill_message_embeddings, 200)
                except Exception as e:
                    print(f"  [msg-embed] err: {e}", flush=True)
                # Offene Frage-Callouts beantworten, bevor neu indiziert wird
                try:
                    n_q = await answer_vault_questions(max_questions=3)
                    if n_q:
                        print(f"  [vault-frage] {n_q} Frage(n) beantwortet", flush=True)
                except Exception as e:
                    print(f"  [vault-frage] err: {e}", flush=True)
                # Vor dem Update: externe Aenderungen erkennen (Layer 26)
                try:
                    n_changes = await asyncio.get_running_loop().run_in_executor(
                        None, detect_external_vault_changes
                    )
                    if n_changes:
                        print(f"  [vault-watch] {n_changes} manuelle Aenderung(en) detektiert", flush=True)
                except Exception as e:
                    print(f"  [vault-watch] err: {e}", flush=True)
                stats = await asyncio.get_running_loop().run_in_executor(
                    None, vault_index_update, False, 100
                )
                _VAULT_INDEX_LAST_SCAN = int(time.time())
                if stats.get("indexed", 0) > 0:
                    print(f"  [vault-idx] {stats}", flush=True)
        except asyncio.CancelledError:
            return
        except Exception as e:
            print(f"[vault-idx-loop] err: {e}", flush=True)
        await asyncio.sleep(_VAULT_INDEX_SCAN_INTERVAL)


# --- Murdock's "second brain" — journal in Obsidian's "Murdock Development" folder ---
DEV_FOLDER = config.get("murdock_dev_folder", "").strip()
if not DEV_FOLDER and TASKS_FILE:
    DEV_FOLDER = os.path.join(TASKS_FILE, "Murdock Development")

JOURNAL_FILES = {
    "moments":     "Moments & Erkenntnisse.md",
    "selbst":      "Ueber Mich Gelernt.md",
    "fehler":      "Fehler & Widersprueche.md",
    "anpassen":    "Verbesserungen & Adjustments.md",
    "verknuepfen": "Verknuepfungen.md",
    # RP-Charakter-Notebook: alles was im GTA-RP-Kontext passiert (Geldstand,
    # Beziehungen, Storylines, NPC-Gespraeche, Wohnung/Fahrzeug). Murdock fuehrt
    # das aktiv waehrend RP-Sessions, damit Locke nicht zwischen Szenen
    # mitschreiben muss.
    "rp":          "RP Charakter.md",
}

# RP-Charakter-Notebook erstellen wenn Vault da ist und Datei fehlt — Murdock
# soll von Anfang an wissen wo's hin gehoert. Initialer Inhalt ist eine
# strukturierte Vorlage, die er beim ersten RP-Erlebnis fuellt.
def _ensure_rp_journal():
    if not DEV_FOLDER or not os.path.isdir(DEV_FOLDER):
        return
    rp_path = os.path.join(DEV_FOLDER, JOURNAL_FILES["rp"])
    if os.path.exists(rp_path):
        return
    template = (
        "# RP Charakter\n\n"
        "Murdocks Buch ueber Lockes RP-Charakter auf RageMP. Wird via "
        "[ACTION:JOURNAL] rp | <text> waehrend Sessions geschrieben.\n\n"
        "## Charakter\n- Name: \n- Hintergrund: \n- Wohnung: \n- Fahrzeug(e): \n\n"
        "## Finanzen\n- Stand: \n- Letzter Job: \n\n"
        "## Beziehungen\n\n"
        "## Storylines\n\n"
        "## Letzte Sessions\n"
    )
    try:
        with open(rp_path, "w", encoding="utf-8") as f:
            f.write(template)
        print(f"[murdock] RP-Charakter-Notebook angelegt: {rp_path}", flush=True)
    except Exception as e:
        print(f"[murdock] RP-Notebook konnte nicht angelegt werden: {e}", flush=True)
_ensure_rp_journal()


def read_journal(slim: bool = False) -> str:
    """Read journal files into a single context block. Skips empty/missing files.
    slim=True: keep [fehler] (lessons) full, trim other sections to the last
    ~6 entries each — drops 70-80% of tokens while preserving behavior-critical
    lessons + recent context. The full archive stays available via the RECALL
    action / Vault edit tools."""
    if not DEV_FOLDER or not os.path.isdir(DEV_FOLDER):
        return ""
    parts = []
    for key, fname in JOURNAL_FILES.items():
        path = os.path.join(DEV_FOLDER, fname)
        if not os.path.exists(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                content = f.read().strip()
        except Exception as e:
            print(f"  [journal] read err {fname}: {e}", flush=True)
            continue
        if not content:
            continue
        if slim and key != "fehler":
            # Keep last ~6 markdown bullet/heading entries. Heuristic: split on
            # blank lines, take tail. Lessons (fehler) stay full because they
            # carry must-avoid behavior corrections.
            blocks = [b.strip() for b in content.split("\n\n") if b.strip()]
            if len(blocks) > 6:
                content = "\n\n".join(blocks[-6:])
                content = f"... (aeltere Eintraege ueber RECALL erreichbar)\n\n{content}"
        parts.append(f"--- [{key}] {fname} ---\n{content}")
    return "\n\n".join(parts)


def append_journal(category: str, text: str) -> bool:
    if not DEV_FOLDER or not text.strip():
        return False
    cat = category.lower().strip()
    fname = JOURNAL_FILES.get(cat)
    if not fname:
        print(f"  [journal] unknown category: {category!r}", flush=True)
        return False
    path = os.path.join(DEV_FOLDER, fname)
    try:
        os.makedirs(DEV_FOLDER, exist_ok=True)
        date = time.strftime("%Y-%m-%d")
        prefix = ""
        if os.path.exists(path):
            with open(path, "rb") as f:
                try:
                    f.seek(-1, os.SEEK_END)
                    if f.read(1) not in (b"\n", b"\r"):
                        prefix = "\n"
                except OSError:
                    pass
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{prefix}\n- {date}: {text.strip()}")
        print(f"  [journal] +{cat}: {text[:80]}", flush=True)
        # Auto-flag high-salience moments: fehler = Course-Correction (intensity 7),
        # selbst = Selbsterkenntnis (intensity 6). moments/anpassen/verknuepfen/rp
        # sind nicht per se salient.
        try:
            if cat == "fehler":
                flag_moment("fehler", text[:300], intensity=7, topic=cat)
            elif cat == "selbst":
                flag_moment("selbst", text[:300], intensity=6, topic=cat)
        except Exception as e:
            print(f"  [journal-flag] err: {e}", flush=True)
        return True
    except Exception as e:
        print(f"  [journal] write err: {e}", flush=True)
        return False


def add_task_sync(text: str) -> bool:
    """Append a new open task to Obsidian's Tasks.md."""
    if not TASKS_FILE or not text.strip():
        return False
    try:
        os.makedirs(TASKS_FILE, exist_ok=True)
        tasks_path = os.path.join(TASKS_FILE, "Tasks.md")
        # Ensure the new line starts on its own line
        prefix = ""
        if os.path.exists(tasks_path):
            with open(tasks_path, "rb") as f:
                try:
                    f.seek(-1, os.SEEK_END)
                    last = f.read(1)
                    if last not in (b"\n", b"\r"):
                        prefix = "\n"
                except OSError:
                    pass
        with open(tasks_path, "a", encoding="utf-8") as f:
            f.write(f"{prefix}- [ ] {text.strip()}\n")
        return True
    except Exception as e:
        print(f"  [task] add error: {e}", flush=True)
        return False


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
ACTION_PATTERN = re.compile(r'\[ACTION:(\w+)\]')

conversations: dict[str, list] = {}

# Ein-time-Hints fuer LLM-Calls. Geschrieben von Pre-LLM-Code (Thread-Picking,
# Mood-Adapt etc.), verbraucht bei der naechsten History-Erweiterung. Nicht
# persistiert — saubere Conversation-History bleibt.
_session_hints: dict[str, str] = {}
# Layer 22: tracking welcher Experiment-Variant in dieser Session zuletzt
# angewandt wurde, sodass judge_critique den Score zurueck-attribuieren kann.
_session_experiments: dict[str, dict] = {}

# Dedup: Vosk (desktop.py) and Whisper (hotkey-daemon) listen to the same mic, so a
# single utterance reaches /ws AND /utterance with slightly different transcriptions.
# Pure-text matching is unreliable across STT engines — we use TIME-based dedup per
# session: any second user input within DEDUP_WINDOW_S is dropped, first one wins.
# Trade: typing while speaking within 2.5s loses the second message. Acceptable.
_last_user_ts: dict[str, float] = {}  # session_id → last user msg timestamp
DEDUP_WINDOW_S = 2.5


def is_duplicate_user_msg(session_id: str, text: str) -> bool:
    now = time.time()
    last = _last_user_ts.get(session_id, 0.0)
    _last_user_ts[session_id] = now
    return last > 0 and (now - last) < DEDUP_WINDOW_S

# Persistent conversation store. SQLite is sufficient for a single-user assistant
# with bursty traffic; sync calls inside the asyncio loop are sub-millisecond locally.
import sqlite3
import threading

CONVERSATIONS_DB = os.path.join(os.path.dirname(__file__), "conversations.db")
CONVERSATION_MEMORY_LIMIT = 32   # in-memory cap; LLM call still slices last 16
_db_lock = threading.Lock()
_db = sqlite3.connect(CONVERSATIONS_DB, check_same_thread=False, isolation_level=None)
_db.execute("""
    CREATE TABLE IF NOT EXISTS messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL,
        role TEXT NOT NULL,
        content TEXT NOT NULL,
        ts INTEGER NOT NULL
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_session ON messages(session_id, id)")

# Returning-Chatter-Memory: pro Twitch-User die letzte Aktivitaet + Frage-Snippet,
# damit Murdock bei Wiederkehr nach laengerer Pause persoenlich begruessen kann
# ("hey Thomas, du hattest letzte Woche nach OBS gefragt"). Update beim
# !murdock-Trigger; gelesen vom Auto-Greet-Pfad.
_db.execute("""
    CREATE TABLE IF NOT EXISTS chat_users (
        username TEXT PRIMARY KEY,
        last_seen INTEGER NOT NULL,
        last_msg TEXT NOT NULL,
        interaction_count INTEGER NOT NULL DEFAULT 0
    )
""")
# Migration: pro Stream-Anwesenheits-Tracking fuer Loyalty-Streak.
# stream_count = wieviele Streams der User schon mal aktiv da war.
# last_stream_seen = ts des letzten Streams an dem er anwesend war.
# notes = JSON-Liste {ts, text} mit Long-Term-Memory pro Chatter (Locke-explizit
# via REMEMBER_USER ACTION). Wird in Greetings + Recall verwendet.
for col, default_sql in [
    ("stream_count", "INTEGER NOT NULL DEFAULT 0"),
    ("last_stream_seen", "INTEGER NOT NULL DEFAULT 0"),
    ("notes", "TEXT NOT NULL DEFAULT '[]'"),
]:
    try:
        _db.execute(f"ALTER TABLE chat_users ADD COLUMN {col} {default_sql}")
    except Exception:
        pass  # already exists

# Action-Log: jede ausgefuehrte Action wird hier mit Timestamp, Type, Payload
# protokolliert. Genutzt von Auto-Routine-Suggestion + Auto-Skill-Suggestion zur
# Pattern-Erkennung ("du hast OBS-Szene gewechselt 5x diese Woche zur selben
# Uhrzeit — Routine bauen?").
_db.execute("""
    CREATE TABLE IF NOT EXISTS action_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,
        action_type TEXT NOT NULL,
        payload TEXT
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_action_ts ON action_log(ts)")
_db.execute("CREATE INDEX IF NOT EXISTS idx_action_type ON action_log(action_type, ts)")


def log_action(action_type: str, payload: str):
    """Schreibt eine ausgefuehrte Action in den Log fuer spaetere Pattern-Analyse."""
    try:
        with _db_lock:
            _db.execute(
                "INSERT INTO action_log(ts, action_type, payload) VALUES(?,?,?)",
                (int(time.time()), action_type, (payload or "")[:200]),
            )
    except Exception as e:
        print(f"[action-log] err: {e}", flush=True)


# Persistent Session-State + Follow-Up-Queue. Anders als PREFERENCES (statische
# Fakten ueber den User: "wohnt in Wilnsdorf") speichert session_state das
# fluide Working-Memory von Murdock zwischen Konversationen: aktueller Focus,
# offene Entscheidungen, letzte Themen. Folgup-Queue = Owe-Liste der Dinge die
# Murdock beim naechsten passenden Moment aktiv aufgreifen soll.
_db.execute("""
    CREATE TABLE IF NOT EXISTS session_state (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at INTEGER NOT NULL
    )
""")
_db.execute("""
    CREATE TABLE IF NOT EXISTS followups (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at INTEGER NOT NULL,
        question TEXT NOT NULL,
        context TEXT NOT NULL DEFAULT '',
        resolved_at INTEGER NOT NULL DEFAULT 0
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_followup_open ON followups(resolved_at, created_at)")


def state_get(key: str) -> str | None:
    try:
        with _db_lock:
            row = _db.execute("SELECT value FROM session_state WHERE key=?", (key,)).fetchone()
            return row[0] if row else None
    except Exception as e:
        print(f"[state] get err: {e}", flush=True)
        return None


def state_set(key: str, value: str) -> str:
    key = (key or "").strip().lower().replace(" ", "_")
    value = (value or "").strip()
    if not key or not value:
        return "Brauche key und value."
    try:
        with _db_lock:
            _db.execute(
                "INSERT INTO session_state(key, value, updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, value[:500], int(time.time())),
            )
        return f"Merkzettel: {key} = {value[:60]}"
    except Exception as e:
        return f"State-Fehler: {e}"


def state_clear(key: str) -> str:
    key = (key or "").strip().lower().replace(" ", "_")
    try:
        with _db_lock:
            cur = _db.execute("DELETE FROM session_state WHERE key=?", (key,))
            n = cur.rowcount or 0
        return f"{key} weg." if n else f"{key} war nicht gesetzt."
    except Exception as e:
        return f"Clear-Fehler: {e}"


def state_all(max_age_days: int = 30) -> list[tuple[str, str, int]]:
    cutoff = int(time.time()) - max_age_days * 86400
    try:
        with _db_lock:
            return _db.execute(
                "SELECT key, value, updated_at FROM session_state "
                "WHERE updated_at >= ? ORDER BY updated_at DESC",
                (cutoff,),
            ).fetchall()
    except Exception:
        return []


def followup_add(question: str, context: str = "") -> str:
    q = (question or "").strip()
    if not q:
        return "Brauche eine Frage."
    try:
        with _db_lock:
            _db.execute(
                "INSERT INTO followups(created_at, question, context) VALUES(?,?,?)",
                (int(time.time()), q[:300], (context or "").strip()[:300]),
            )
        return f"Drauf: '{q[:60]}'"
    except Exception as e:
        return f"Followup-Fehler: {e}"


def followup_open(limit: int = 5, max_age_days: int = 30) -> list[tuple[int, int, str, str]]:
    cutoff = int(time.time()) - max_age_days * 86400
    try:
        with _db_lock:
            return _db.execute(
                "SELECT id, created_at, question, context FROM followups "
                "WHERE resolved_at=0 AND created_at >= ? "
                "ORDER BY created_at ASC LIMIT ?",
                (cutoff, limit),
            ).fetchall()
    except Exception:
        return []


# Episodic-Salience: Flag-Liste fuer hochrelevante Momente. Wird beim System-
# Prompt-Build mit Recency-Decay gescored, Top-N ins Prompt injiziert. So fetcht
# Murdock dich aktiv mit ECHTEN Highlights statt Recency-Noise.
# Quellen: append_mood (Extreme), append_journal(cat=fehler), Auto-Clip-Spike,
# explizit via [ACTION:FLAG_MOMENT].
_db.execute("""
    CREATE TABLE IF NOT EXISTS flagged_moments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,
        source TEXT NOT NULL,
        summary TEXT NOT NULL,
        topic TEXT NOT NULL DEFAULT '',
        intensity INTEGER NOT NULL DEFAULT 5,
        ref_key TEXT NOT NULL DEFAULT '',
        recalled_at INTEGER NOT NULL DEFAULT 0
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_flagged_ts ON flagged_moments(ts)")
_db.execute("CREATE INDEX IF NOT EXISTS idx_flagged_source ON flagged_moments(source, ts)")


# Self-Calibration: regret_log + tunables. Regret_log fasst Korrektur-Signale
# zusammen ("nein", "warum hast du das", "das war Quatsch") + zugehoerige Action
# in zeitlicher Naehe (60s). Tunables sind dynamische Schwellenwerte die der
# Calibration-Job (taeglich) auf Basis der Regret-Rate justiert.
_db.execute("""
    CREATE TABLE IF NOT EXISTS regret_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,
        action_type TEXT NOT NULL,
        action_payload TEXT NOT NULL DEFAULT '',
        regret_text TEXT NOT NULL DEFAULT ''
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_regret_ts ON regret_log(ts)")
_db.execute("CREATE INDEX IF NOT EXISTS idx_regret_type ON regret_log(action_type, ts)")
_db.execute("""
    CREATE TABLE IF NOT EXISTS tunables (
        key TEXT PRIMARY KEY,
        value REAL NOT NULL,
        updated_at INTEGER NOT NULL,
        reason TEXT NOT NULL DEFAULT ''
    )
""")

# Outcome-Tracking: jede Action wird mit "was kam danach" verknuepft. Sampling
# 2h + 24h spaeter: Mood-Avg (aus flagged_moments source=mood), User-Speech-Count,
# Stream-Engagement. Daraus berechnet analyze_outcomes() Korrelations-Heuristik.
_db.execute("""
    CREATE TABLE IF NOT EXISTS outcomes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        action_log_id INTEGER NOT NULL,
        action_type TEXT NOT NULL,
        ts_action INTEGER NOT NULL,
        window_h INTEGER NOT NULL,
        mood_avg REAL,
        user_speech_count INTEGER,
        flag_count INTEGER,
        ts_sampled INTEGER NOT NULL
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_outcome_type ON outcomes(action_type, ts_action)")

# Active Goal Pursuit: explizite User-Ziele als first-class Objekte. Jede
# Utterance wird gegen aktive Goals gescored (LLM-Heuristik), Progress wird
# manuell oder via Pattern getrackt. Sonntag-One-Pager zeigt Status pro Goal.
_db.execute("""
    CREATE TABLE IF NOT EXISTS goals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        description TEXT NOT NULL DEFAULT '',
        target_date TEXT NOT NULL DEFAULT '',
        created_at INTEGER NOT NULL,
        paused INTEGER NOT NULL DEFAULT 0,
        last_progress_at INTEGER NOT NULL DEFAULT 0,
        progress_count INTEGER NOT NULL DEFAULT 0,
        conflict_count INTEGER NOT NULL DEFAULT 0
    )
""")
_db.execute("""
    CREATE TABLE IF NOT EXISTS goal_signals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        goal_id INTEGER NOT NULL,
        ts INTEGER NOT NULL,
        kind TEXT NOT NULL,
        text TEXT NOT NULL DEFAULT ''
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_goal_signal ON goal_signals(goal_id, ts)")

# Theory-of-Mind State: Murdocks aktuelle Hypothese ueber Lockes mentalen Zustand.
# Wird per Turn aus signalen (voice-pace, msg-length, action-rate, idle-time)
# updated. Heuristik-basiert, kein LLM-Call. System-Prompt zieht Top-3 Werte
# mit hoher Konfidenz, restliche werden nicht erwaehnt (avoid "fehlbares Modell"-
# Effekt).
_db.execute("""
    CREATE TABLE IF NOT EXISTS tom_state (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        confidence INTEGER NOT NULL DEFAULT 5,
        updated_at INTEGER NOT NULL,
        evidence TEXT NOT NULL DEFAULT ''
    )
""")

# Audio-Mood-Baseline: rolling avg fuer WPM (Words-per-minute) pro User. Wird
# bei jedem /utterance update; signifikante Abweichungen flaggen mood.
_db.execute("""
    CREATE TABLE IF NOT EXISTS audio_baseline (
        user_key TEXT PRIMARY KEY,
        wpm_avg REAL NOT NULL DEFAULT 0.0,
        wpm_samples INTEGER NOT NULL DEFAULT 0,
        last_update INTEGER NOT NULL DEFAULT 0
    )
""")

# Decision-Broker-Log: jede Entscheidung wird protokolliert fuer Observability.
# Zeigt was der Broker getan hat (was dominiert, was unterdrueckt, warum).
_db.execute("""
    CREATE TABLE IF NOT EXISTS broker_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,
        session_id TEXT NOT NULL,
        user_excerpt TEXT NOT NULL DEFAULT '',
        decision_json TEXT NOT NULL
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_broker_ts ON broker_log(ts)")

# Critique-Log (LLM-as-Judge): nach jeder Antwort bewertet ein kleiner Haiku-Call
# die eigene Reply auf 4 Achsen. Rolling-Avg fliesst zurueck in den Broker,
# der seine Schwellen damit auto-justiert (5x "intrusive" -> Curiosity-Threshold +).
_db.execute("""
    CREATE TABLE IF NOT EXISTS critique_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,
        session_id TEXT NOT NULL,
        user_excerpt TEXT NOT NULL DEFAULT '',
        reply_excerpt TEXT NOT NULL DEFAULT '',
        rating_helpful INTEGER,
        rating_intrusive INTEGER,
        rating_repetitive INTEGER,
        rating_tone INTEGER,
        suggestion TEXT DEFAULT '',
        raw_json TEXT DEFAULT ''
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_critique_ts ON critique_log(ts)")
# Migration: markiert Critiques die schon zu einer Lesson verarbeitet wurden.
try:
    _db.execute("ALTER TABLE critique_log ADD COLUMN mined_at INTEGER NOT NULL DEFAULT 0")
except Exception:
    pass
_db.execute("CREATE INDEX IF NOT EXISTS idx_critique_mined ON critique_log(mined_at, ts)")
# Migration: was Locke nach der Antwort tatsaechlich getan hat. Der Judge
# bewertet sich sonst selbst und niemand prueft ihn gegen die Wirklichkeit.
for _col, _decl in (("observed", "TEXT NOT NULL DEFAULT ''"),
                     ("observed_at", "INTEGER NOT NULL DEFAULT 0")):
    try:
        _db.execute(f"ALTER TABLE critique_log ADD COLUMN {_col} {_decl}")
    except Exception:
        pass
_db.execute("""
    CREATE TABLE IF NOT EXISTS judge_calibration (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,
        n_samples INTEGER NOT NULL DEFAULT 0,
        class_means_json TEXT NOT NULL DEFAULT '',
        correlation REAL NOT NULL DEFAULT 0.0,
        separation REAL NOT NULL DEFAULT 0.0,
        judge_weight REAL NOT NULL DEFAULT 1.0,
        verdict TEXT NOT NULL DEFAULT ''
    )
""")

# Counterfactual-Log: naechtlich werden zufaellige user/assistant-Pairs replayt
# ("was waere eine bessere Antwort gewesen?"). Die Alternative + Begruendung
# bleibt mit Embedding gespeichert; bei aehnlichen kuenftigen Anfragen kann der
# Broker die Alternative als Hint in den Kontext spielen.
_db.execute("""
    CREATE TABLE IF NOT EXISTS counterfactual_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_replay INTEGER NOT NULL,
        msg_id INTEGER,
        session_id TEXT NOT NULL,
        user_text TEXT NOT NULL,
        original_reply TEXT NOT NULL,
        alternative_reply TEXT NOT NULL,
        critique TEXT NOT NULL DEFAULT '',
        embed BLOB,
        vault_note_path TEXT DEFAULT ''
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_cf_ts ON counterfactual_log(ts_replay)")
# Migration: add vault_note_path if upgrading from older schema
try:
    _db.execute("ALTER TABLE counterfactual_log ADD COLUMN vault_note_path TEXT DEFAULT ''")
except sqlite3.OperationalError:
    pass  # column already exists

# Vault-Index: alle Obsidian-.md-Notes mit Embedding + Title + Tags + mtime.
# Inkrementell aktualisiert (mtime-Diff). Wird in process_message als Hidden-
# Hint genutzt: Top-3 semantisch aehnliche Notes zur aktuellen User-Frage.
_db.execute("""
    CREATE TABLE IF NOT EXISTS vault_index (
        path TEXT PRIMARY KEY,
        mtime INTEGER NOT NULL,
        size INTEGER NOT NULL DEFAULT 0,
        title TEXT NOT NULL DEFAULT '',
        first_chars TEXT NOT NULL DEFAULT '',
        tags TEXT NOT NULL DEFAULT '',
        wikilinks TEXT NOT NULL DEFAULT '',
        embed BLOB,
        indexed_at INTEGER NOT NULL DEFAULT 0
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_vault_mtime ON vault_index(mtime)")
_db.execute("CREATE INDEX IF NOT EXISTS idx_vault_title ON vault_index(title)")

# Archived-Memory: stale flagged_moments / session_state / lessons werden hierhin
# verschoben statt geloescht. Recover-bar via RESTORE_MEMORY action.
_db.execute("""
    CREATE TABLE IF NOT EXISTS archived_memory (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_archived INTEGER NOT NULL,
        kind TEXT NOT NULL,
        original_ref TEXT NOT NULL DEFAULT '',
        summary TEXT NOT NULL DEFAULT '',
        data_json TEXT NOT NULL DEFAULT '',
        last_active_ts INTEGER NOT NULL DEFAULT 0,
        restored_at INTEGER NOT NULL DEFAULT 0
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_archived_ts ON archived_memory(ts_archived)")
_db.execute("CREATE INDEX IF NOT EXISTS idx_archived_kind ON archived_memory(kind)")

# Lesson-Contradictions: nach Re-Evaluation gefundene widerspruechliche Lessons-Paare.
# status: 'open' | 'resolved_a' | 'resolved_b' | 'keep_both' | 'dismissed'
_db.execute("""
    CREATE TABLE IF NOT EXISTS lesson_contradictions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,
        lesson_a TEXT NOT NULL,
        lesson_b TEXT NOT NULL,
        similarity REAL NOT NULL DEFAULT 0.0,
        contradiction_summary TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'open',
        resolved_at INTEGER NOT NULL DEFAULT 0,
        resolution_note TEXT NOT NULL DEFAULT ''
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_contra_ts ON lesson_contradictions(ts)")
_db.execute("CREATE INDEX IF NOT EXISTS idx_contra_status ON lesson_contradictions(status)")

# Cost-Log: API-Calls + Token-Verbrauch pro Layer. Erlaubt Daily/Weekly-Budget,
# Layer-spezifisches Throttling, und Cost-Observability im Dashboard.
_db.execute("""
    CREATE TABLE IF NOT EXISTS cost_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,
        layer TEXT NOT NULL,
        model TEXT NOT NULL DEFAULT '',
        input_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0,
        cache_read_tokens INTEGER NOT NULL DEFAULT 0,
        cache_write_tokens INTEGER NOT NULL DEFAULT 0,
        est_usd REAL NOT NULL DEFAULT 0.0
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_cost_ts ON cost_log(ts)")
_db.execute("CREATE INDEX IF NOT EXISTS idx_cost_layer_ts ON cost_log(layer, ts)")

# Multi-Hypothesis ToM (Layer 20): pro tom_state-key ein Runner-up-Set.
# Wenn der Judge sagt "primary funktioniert nicht", kann der Broker auf alt umsteigen.
_db.execute("""
    CREATE TABLE IF NOT EXISTS tom_alternatives (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        key TEXT NOT NULL,
        value TEXT NOT NULL,
        confidence INTEGER NOT NULL DEFAULT 3,
        updated_at INTEGER NOT NULL,
        evidence TEXT NOT NULL DEFAULT '',
        demoted_from_primary INTEGER NOT NULL DEFAULT 0
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_tom_alt_key ON tom_alternatives(key, confidence DESC)")

# Pattern-Suggestions (Layer 21): emergente Patterns aus dem Activity-Log.
_db.execute("""
    CREATE TABLE IF NOT EXISTS pattern_suggestions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,
        pattern_type TEXT NOT NULL,
        pattern_data_json TEXT NOT NULL DEFAULT '',
        summary TEXT NOT NULL DEFAULT '',
        score REAL NOT NULL DEFAULT 0.0,
        status TEXT NOT NULL DEFAULT 'open'
    )
""")
_db.execute("""
    CREATE TABLE IF NOT EXISTS vault_chunks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        path TEXT NOT NULL,
        chunk_idx INTEGER NOT NULL,
        heading TEXT NOT NULL DEFAULT '',
        text TEXT NOT NULL,
        embed BLOB,
        mtime INTEGER NOT NULL DEFAULT 0,
        UNIQUE(path, chunk_idx)
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_vault_chunks_path ON vault_chunks(path)")
# Jede PC-Aktion wird protokolliert, auch die abgelehnten. Ohne Protokoll
# laesst sich hinterher nicht nachvollziehen, was er angefasst hat.
_db.execute("""
    CREATE TABLE IF NOT EXISTS pc_actions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,
        kind TEXT NOT NULL,
        payload TEXT NOT NULL DEFAULT '',
        verdict TEXT NOT NULL DEFAULT '',
        reason TEXT NOT NULL DEFAULT '',
        exit_code INTEGER NOT NULL DEFAULT 0,
        out_excerpt TEXT NOT NULL DEFAULT ''
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_pc_actions_ts ON pc_actions(ts DESC)")
# Gewicht je Notiz: die Suche kannte bisher nur textliche Naehe, eine
# beilaeufige Bemerkung vom Mai wog genauso schwer wie das aktuelle Thema.
try:
    _db.execute("ALTER TABLE vault_index ADD COLUMN weight REAL NOT NULL DEFAULT 1.0")
except Exception:
    pass
# Fragen, auf die weder Vault noch Gespraechsgedaechtnis etwas hergaben. Die
# Wissensdatenbank soll aus den tatsaechlichen Luecken wachsen, nicht aus einer
# im Voraus geratenen Themenliste.
_db.execute("""
    CREATE TABLE IF NOT EXISTS knowledge_gaps (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        frage TEXT NOT NULL,
        thema TEXT NOT NULL DEFAULT '',
        n_hits INTEGER NOT NULL DEFAULT 1,
        first_seen INTEGER NOT NULL,
        last_seen INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'offen'
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_gaps_status ON knowledge_gaps(status, n_hits DESC)")
_db.execute("""
    CREATE TABLE IF NOT EXISTS vault_contradictions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,
        path_a TEXT NOT NULL,
        path_b TEXT NOT NULL,
        similarity REAL NOT NULL DEFAULT 0.0,
        summary TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'open',
        UNIQUE(path_a, path_b)
    )
""")
# Sein eigenes Gespraechsgedaechtnis war bisher nur per Stichwort durchsuchbar
# (FTS5) und nur auf ausdrueckliche Anweisung. Der Vault dagegen wird bei jeder
# Nachricht semantisch durchsucht. Diese Tabelle schliesst die Luecke.
_db.execute("""
    CREATE TABLE IF NOT EXISTS message_embeds (
        msg_id INTEGER PRIMARY KEY,
        session_id TEXT NOT NULL,
        role TEXT NOT NULL,
        ts INTEGER NOT NULL,
        embed BLOB NOT NULL
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_msg_embeds_ts ON message_embeds(ts)")
# Bisher prueft an einer Antwort nur eine Regex, ob "Bro" drinsteht. Ob sie die
# gelernten Lessons einhaelt, hat nie jemand nachgesehen — deshalb war auch nicht
# zu unterscheiden, ob eine wirkungslose Lesson falsch ist oder ignoriert wird.
_db.execute("""
    CREATE TABLE IF NOT EXISTS lesson_compliance (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,
        lesson_key TEXT NOT NULL,
        lesson_text TEXT NOT NULL DEFAULT '',
        reply_excerpt TEXT NOT NULL DEFAULT '',
        violated INTEGER NOT NULL DEFAULT 0
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_compliance_key ON lesson_compliance(lesson_key, ts)")
# Konfidenz stieg bisher nur. Eine falsche Lesson wurde dadurch mit jeder
# Wiederholung staerker. Hier wird gemessen, ob sich nach dem Lernen etwas
# gebessert hat — und wenn nicht, sinkt die Konfidenz wieder.
_db.execute("""
    CREATE TABLE IF NOT EXISTS lesson_effect (
        key TEXT PRIMARY KEY,
        text TEXT NOT NULL DEFAULT '',
        learned_at INTEGER NOT NULL DEFAULT 0,
        score_before REAL NOT NULL DEFAULT 0.0,
        score_after REAL NOT NULL DEFAULT 0.0,
        n_before INTEGER NOT NULL DEFAULT 0,
        n_after INTEGER NOT NULL DEFAULT 0,
        checked_at INTEGER NOT NULL DEFAULT 0,
        verdict TEXT NOT NULL DEFAULT ''
    )
""")
_db.execute("""
    CREATE TABLE IF NOT EXISTS autonomous_actions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,
        action_type TEXT NOT NULL,
        payload TEXT NOT NULL DEFAULT '',
        trigger_reason TEXT NOT NULL DEFAULT '',
        result TEXT NOT NULL DEFAULT ''
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_pattern_status ON pattern_suggestions(status, ts DESC)")
# Migration: merkt sich, ob ein Muster Locke schon mal vorgeschlagen wurde.
try:
    _db.execute("ALTER TABLE pattern_suggestions ADD COLUMN surfaced_at INTEGER NOT NULL DEFAULT 0")
except Exception:
    pass

# Self-Experiments (Layer 22): Murdock variiert Parameter wenn Judge ueber X Tage
# in einer Kategorie schwach ist. variant_a/b sind JSON-Parameter, winner ist 'a'|'b'|null.
_db.execute("""
    CREATE TABLE IF NOT EXISTS experiments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        started_at INTEGER NOT NULL,
        ended_at INTEGER NOT NULL DEFAULT 0,
        category TEXT NOT NULL,
        param_name TEXT NOT NULL,
        variant_a TEXT NOT NULL,
        variant_b TEXT NOT NULL,
        n_a INTEGER NOT NULL DEFAULT 0,
        n_b INTEGER NOT NULL DEFAULT 0,
        score_a REAL NOT NULL DEFAULT 0.0,
        score_b REAL NOT NULL DEFAULT 0.0,
        status TEXT NOT NULL DEFAULT 'running',
        winner TEXT NOT NULL DEFAULT '',
        summary TEXT NOT NULL DEFAULT ''
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_exp_status ON experiments(status, started_at DESC)")

# Causal Links (Layer 24): "wenn Action X, dann meistens Y innerhalb T". Aus mining.
_db.execute("""
    CREATE TABLE IF NOT EXISTS causal_links (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        antecedent TEXT NOT NULL,
        consequent TEXT NOT NULL,
        window_min INTEGER NOT NULL DEFAULT 120,
        n_observations INTEGER NOT NULL DEFAULT 0,
        n_total INTEGER NOT NULL DEFAULT 0,
        probability REAL NOT NULL DEFAULT 0.0,
        last_updated INTEGER NOT NULL,
        UNIQUE(antecedent, consequent, window_min)
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_causal_prob ON causal_links(probability DESC)")

# Vault-Changes (Layer 26): manuell von Locke veraenderte Notes (nicht Murdocks
# eigene Atomic-Note-Schreiboperationen). Wird beim naechsten Kontakt surfaced.
_db.execute("""
    CREATE TABLE IF NOT EXISTS vault_changes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_detected INTEGER NOT NULL,
        path TEXT NOT NULL,
        change_kind TEXT NOT NULL,
        old_mtime INTEGER NOT NULL DEFAULT 0,
        new_mtime INTEGER NOT NULL,
        title TEXT NOT NULL DEFAULT '',
        snippet TEXT NOT NULL DEFAULT '',
        surfaced_at INTEGER NOT NULL DEFAULT 0
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_vault_chg_ts ON vault_changes(ts_detected)")
_db.execute("CREATE INDEX IF NOT EXISTS idx_vault_chg_surfaced ON vault_changes(surfaced_at)")

# Goal-Suggestions (Layer 28): von Murdock generierte Goal-Vorschlaege, die
# Locke akzeptieren oder dismissen kann. Quelle: regret-cluster, recurring-themes.
_db.execute("""
    CREATE TABLE IF NOT EXISTS goal_suggestions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,
        proposed_name TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        target_metric TEXT NOT NULL DEFAULT '',
        rationale TEXT NOT NULL DEFAULT '',
        score REAL NOT NULL DEFAULT 0.0,
        status TEXT NOT NULL DEFAULT 'open'
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_goal_sugg_status ON goal_suggestions(status, ts DESC)")

# Identity-Snapshots (Layer 29): monatliche Aggregation von Top-Topics/Concerns
# aus Journal + flagged_moments. Drift-Vergleich ueber mehrere Snapshots.
_db.execute("""
    CREATE TABLE IF NOT EXISTS identity_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,
        month TEXT NOT NULL,
        top_topics_json TEXT NOT NULL DEFAULT '',
        top_keywords_json TEXT NOT NULL DEFAULT '',
        sentiment_balance REAL NOT NULL DEFAULT 0.0,
        n_events INTEGER NOT NULL DEFAULT 0,
        summary TEXT NOT NULL DEFAULT '',
        UNIQUE(month)
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_identity_month ON identity_snapshots(month DESC)")

# Outbound-Initiatives (Layer 25): protokolliert jede selbst-initiierte Sprech-
# Aktion. Wird fuer Daily-Cap-Tracking + Telemetrie genutzt.
_db.execute("""
    CREATE TABLE IF NOT EXISTS outbound_initiatives (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,
        trigger_reason TEXT NOT NULL,
        utterance TEXT NOT NULL,
        gates_passed_json TEXT NOT NULL DEFAULT ''
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_outbound_ts ON outbound_initiatives(ts)")
# Zaehlt mit, welches Gate den Outbound-Loop blockt. Ohne diese Statistik ist
# jede Lockerung geraten — der Loop hat in vier Monaten nie gefeuert und
# niemand konnte sagen, woran es lag.
_db.execute("""
    CREATE TABLE IF NOT EXISTS outbound_gate_stats (
        day TEXT NOT NULL,
        reason TEXT NOT NULL,
        n INTEGER NOT NULL DEFAULT 0,
        last_ts INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(day, reason)
    )
""")

# Interventions-Log (Layer 30): Pre-Regret-Interventionen. Jede gefeuerte
# vorbeugende Outbound-Speech mit Begruendung + observed outcome.
_db.execute("""
    CREATE TABLE IF NOT EXISTS interventions_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,
        causal_basis TEXT NOT NULL,
        risk_score REAL NOT NULL DEFAULT 0.0,
        intervention_text TEXT NOT NULL,
        user_followup TEXT NOT NULL DEFAULT '',
        outcome TEXT NOT NULL DEFAULT 'pending'
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_intervention_ts ON interventions_log(ts)")

# Agent-Run-Log (Layer 31): observability fuer Multi-Step-Agentic-Runs.
_db.execute("""
    CREATE TABLE IF NOT EXISTS agent_run_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,
        session_id TEXT NOT NULL,
        user_text TEXT NOT NULL,
        n_steps INTEGER NOT NULL DEFAULT 0,
        total_input_tokens INTEGER NOT NULL DEFAULT 0,
        total_output_tokens INTEGER NOT NULL DEFAULT 0,
        total_usd REAL NOT NULL DEFAULT 0.0,
        tools_used TEXT NOT NULL DEFAULT '',
        final_reply TEXT NOT NULL DEFAULT '',
        success INTEGER NOT NULL DEFAULT 0
    )
""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_agent_run_ts ON agent_run_log(ts)")


def tunable_get(key: str, default: float) -> float:
    try:
        with _db_lock:
            row = _db.execute("SELECT value FROM tunables WHERE key=?", (key,)).fetchone()
            return float(row[0]) if row else float(default)
    except Exception:
        return float(default)


def tunable_set(key: str, value: float, reason: str = ""):
    try:
        with _db_lock:
            _db.execute(
                "INSERT INTO tunables(key, value, updated_at, reason) VALUES(?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                "updated_at=excluded.updated_at, reason=excluded.reason",
                (key, float(value), int(time.time()), reason[:200]),
            )
    except Exception as e:
        print(f"[tunable] set err: {e}", flush=True)


# Gelernte Parameter beliebigen Typs (String/Bool/Zahl). tunables kann nur REAL,
# Experiment-Sieger wie voice_style="warm_soft" passen da nicht rein.
_db.execute("""
    CREATE TABLE IF NOT EXISTS learned_params (
        key TEXT PRIMARY KEY,
        value_json TEXT NOT NULL,
        updated_at INTEGER NOT NULL,
        reason TEXT NOT NULL DEFAULT ''
    )
""")


def learned_param_get(key: str, default=None):
    try:
        with _db_lock:
            row = _db.execute(
                "SELECT value_json FROM learned_params WHERE key=?", (key,)
            ).fetchone()
        return json.loads(row[0]) if row else default
    except Exception:
        return default


def learned_param_set(key: str, value, reason: str = ""):
    try:
        with _db_lock:
            _db.execute(
                "INSERT INTO learned_params(key, value_json, updated_at, reason) "
                "VALUES(?,?,?,?) ON CONFLICT(key) DO UPDATE SET "
                "value_json=excluded.value_json, updated_at=excluded.updated_at, "
                "reason=excluded.reason",
                (key, json.dumps(value), int(time.time()), reason[:200]),
            )
        print(f"[learned-param] {key} = {value!r} ({reason[:60]})", flush=True)
    except Exception as e:
        print(f"[learned-param] set err: {e}", flush=True)


def learned_params_all() -> dict:
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT key, value_json, updated_at, reason FROM learned_params"
            ).fetchall()
        return {k: {"value": json.loads(v), "updated_at": u, "reason": r}
                for k, v, u, r in rows}
    except Exception:
        return {}


_REGRET_PATTERNS = re.compile(
    r"\b(nein|nicht|stopp|stop|warum hast du|das war (quatsch|mist|falsch|daneben)|"
    r"das stimmt nicht|merk dir das anders|ignorier das|loesch das|war Quatsch|"
    r"komplett daneben|spinnst du|fail)\b",
    re.IGNORECASE,
)


def _feedback_and_regret(user_text: str, session_id: str):
    """Beide Bodenwahrheits-Pfade an einer Stelle."""
    try:
        log_explicit_feedback(user_text, session_id)
    except Exception:
        pass
    try:
        resolve_pending_lesson_check(user_text)
    except Exception:
        pass
    log_regret_if_applicable(user_text, session_id)


def log_regret_if_applicable(user_text: str, session_id: str):
    """Pruefe ob user_text ein Regret-Signal ist; wenn ja, finde die letzte
    Action in den vergangenen 60s und logge sie als 'regretted'."""
    if not _REGRET_PATTERNS.search(user_text):
        return
    cutoff = int(time.time()) - 60
    try:
        with _db_lock:
            row = _db.execute(
                "SELECT ts, action_type, payload FROM action_log "
                "WHERE ts >= ? ORDER BY ts DESC LIMIT 1",
                (cutoff,),
            ).fetchone()
        if not row:
            return
        ts, atype, payload = row
        with _db_lock:
            _db.execute(
                "INSERT INTO regret_log(ts, action_type, action_payload, regret_text) "
                "VALUES(?,?,?,?)",
                (int(time.time()), atype, (payload or "")[:200], user_text[:200]),
            )
        print(f"[regret] {atype} ({(payload or '')[:60]}) — '{user_text[:60]}'", flush=True)
    except Exception as e:
        print(f"[regret] err: {e}", flush=True)


# Embedding-Memory: semantische Suche statt nur Keyword-FTS. Lazy-Loaded
# (fastembed mit MiniLM-L12-v2 ~120MB beim ersten Aufruf). Wenn nicht
# installiert oder Modell-Load failed: graceful degradation, query_salient
# faellt auf Keyword-Match zurueck. Fallback-Modelle in Reihenfolge versucht —
# fastembed deprectated Modelle zwischen Versionen, daher Liste statt Single.
_embedder = None
_embedder_failed = False
_EMBED_MODEL_CANDIDATES = (
    "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
    "intfloat/multilingual-e5-large",
    "intfloat/multilingual-e5-small",
)
_EMBED_MODEL_USED = ""


def _get_embedder():
    global _embedder, _embedder_failed, _EMBED_MODEL_USED
    if _embedder is not None or _embedder_failed:
        return _embedder
    try:
        from fastembed import TextEmbedding
    except ImportError:
        print("[embed] fastembed nicht installiert — semantische Suche aus", flush=True)
        _embedder_failed = True
        return None
    last_err = None
    for name in _EMBED_MODEL_CANDIDATES:
        try:
            print(f"[embed] trying {name}...", flush=True)
            t0 = time.time()
            _embedder = TextEmbedding(model_name=name)
            list(_embedder.embed(["warmup"]))  # Warmup
            _EMBED_MODEL_USED = name
            print(f"[embed] ready ({name}) in {time.time() - t0:.1f}s", flush=True)
            return _embedder
        except Exception as e:
            last_err = e
            _embedder = None
            continue
    print(f"[embed] alle Kandidaten fehlgeschlagen, letzter Fehler: {last_err} — semantische Suche aus", flush=True)
    _embedder_failed = True
    return None


def embed_text(text: str) -> bytes | None:
    """Returns float32 vector als bytes blob, oder None bei Fehler."""
    if not text or len(text.strip()) < 3:
        return None
    emb = _get_embedder()
    if emb is None:
        return None
    try:
        import numpy as np
        vec = next(iter(emb.embed([text])))
        return np.asarray(vec, dtype=np.float32).tobytes()
    except Exception as e:
        print(f"[embed] embed err: {e}", flush=True)
        return None


def embed_many(texts: list[str]) -> list[bytes | None]:
    """Batch-Variante von embed_text. Ein Modell-Call fuer alle Texte."""
    if not texts:
        return []
    emb = _get_embedder()
    if emb is None:
        return [None] * len(texts)
    try:
        import numpy as np
        vecs = list(emb.embed(texts))
        return [np.asarray(v, dtype=np.float32).tobytes() for v in vecs]
    except Exception as e:
        print(f"[embed] batch err: {e}", flush=True)
        return [None] * len(texts)


# Die Aehnlichkeitssuche verglich die Frage einzeln mit jedem gespeicherten
# Vektor — eine Python-Schleife ueber alles. Bei 3100 Nachrichten waren das
# schon 94 ms pro Antwort, und es waechst taeglich weiter. Hier liegen die
# Vektoren stattdessen als Matrix im Speicher; ein Vergleich ist dann eine
# einzige Rechenoperation ueber alle Zeilen.
_VEC_CACHE: dict = {}


def _vector_cache(name: str, stamp, loader):
    """(matrix, meta). Neu gebaut, sobald sich stamp aendert — sonst aus dem
    Speicher. Die Zeilen sind auf Laenge 1 normiert, damit das Skalarprodukt
    direkt die Kosinus-Aehnlichkeit ist."""
    cached = _VEC_CACHE.get(name)
    if cached and cached["stamp"] == stamp:
        return cached["mat"], cached["meta"]
    try:
        import numpy as np
    except Exception:
        return (None, [])
    rows = loader()
    vecs, meta = [], []
    for blob, m in rows:
        if not blob:
            continue
        try:
            v = np.frombuffer(blob, dtype=np.float32)
        except Exception:
            continue
        if v.size == 0:
            continue
        vecs.append(v)
        meta.append(m)
    if not vecs:
        _VEC_CACHE[name] = {"stamp": stamp, "mat": None, "meta": []}
        return (None, [])
    dim = max(v.size for v in vecs)
    keep_v, keep_m = [], []
    for v, m in zip(vecs, meta):
        if v.size == dim:
            keep_v.append(v)
            keep_m.append(m)
    mat = np.vstack(keep_v).astype(np.float32)
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    mat = mat / norms
    _VEC_CACHE[name] = {"stamp": stamp, "mat": mat, "meta": keep_m}
    print(f"[vektor] {name}: {mat.shape[0]} Vektoren im Speicher", flush=True)
    return mat, keep_m


def _query_vector(q_emb: bytes):
    try:
        import numpy as np
        q = np.frombuffer(q_emb, dtype=np.float32).astype(np.float32)
        n = float(np.linalg.norm(q))
        return q / n if n else None
    except Exception:
        return None


def cosine_sim_bytes(a: bytes, b: bytes) -> float:
    try:
        import numpy as np
        va = np.frombuffer(a, dtype=np.float32)
        vb = np.frombuffer(b, dtype=np.float32)
        na = float(np.linalg.norm(va))
        nb = float(np.linalg.norm(vb))
        if na == 0 or nb == 0:
            return 0.0
        return float(np.dot(va, vb) / (na * nb))
    except Exception:
        return 0.0


# Migration: add embedding column to flagged_moments wenn nicht da
try:
    _db.execute("ALTER TABLE flagged_moments ADD COLUMN embedding BLOB")
except Exception:
    pass  # exists


async def _backfill_embeddings():
    """Initial backfill: embed alle flagged_moments ohne embedding. Lazy + low-prio:
    laeuft im Background, blockt nicht."""
    emb = _get_embedder()
    if emb is None:
        return
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT id, summary FROM flagged_moments WHERE embedding IS NULL LIMIT 500"
            ).fetchall()
    except Exception as e:
        print(f"[embed-backfill] query err: {e}", flush=True)
        return
    if not rows:
        print("[embed-backfill] nichts nachzuholen", flush=True)
        return
    print(f"[embed-backfill] embed {len(rows)} flagged_moments...", flush=True)
    import asyncio as _asyncio
    n_ok = 0
    for fid, summary in rows:
        try:
            b = embed_text(summary)
            if b:
                with _db_lock:
                    _db.execute(
                        "UPDATE flagged_moments SET embedding=? WHERE id=?", (b, fid)
                    )
                n_ok += 1
            await _asyncio.sleep(0.01)  # yield event-loop
        except Exception as e:
            print(f"[embed-backfill] id={fid} err: {e}", flush=True)
    print(f"[embed-backfill] {n_ok}/{len(rows)} embedded", flush=True)


def sample_outcome(action_log_id: int, action_type: str, ts_action: int, window_h: int):
    """Sample mood + user_speech + flag-count in (ts_action, ts_action+window_h*3600)."""
    end_ts = ts_action + window_h * 3600
    now = int(time.time())
    if end_ts > now:
        return  # Fenster noch nicht abgeschlossen
    try:
        with _db_lock:
            mood_row = _db.execute(
                "SELECT AVG(intensity) FROM flagged_moments "
                "WHERE source='mood' AND ts BETWEEN ? AND ?",
                (ts_action, end_ts),
            ).fetchone()
            mood_avg = mood_row[0] if mood_row and mood_row[0] is not None else None
            speech_count = _db.execute(
                "SELECT COUNT(*) FROM messages WHERE role='user' AND ts BETWEEN ? AND ?",
                (ts_action, end_ts),
            ).fetchone()[0]
            flag_count = _db.execute(
                "SELECT COUNT(*) FROM flagged_moments WHERE ts BETWEEN ? AND ?",
                (ts_action, end_ts),
            ).fetchone()[0]
            # Idempotency check
            exists = _db.execute(
                "SELECT id FROM outcomes WHERE action_log_id=? AND window_h=?",
                (action_log_id, window_h),
            ).fetchone()
            if exists:
                return
            _db.execute(
                "INSERT INTO outcomes(action_log_id, action_type, ts_action, window_h, "
                "mood_avg, user_speech_count, flag_count, ts_sampled) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (action_log_id, action_type, ts_action, window_h,
                 float(mood_avg) if mood_avg is not None else None,
                 int(speech_count), int(flag_count), now),
            )
    except Exception as e:
        print(f"[outcome] sample err: {e}", flush=True)


async def _outcome_sampler_loop():
    """Pollt alle 30 Min: findet Actions die window-h ago waren und noch kein
    outcome-sample haben, samplet sie."""
    while True:
        await asyncio.sleep(1800)
        try:
            now = int(time.time())
            for window_h in (2, 24):
                cutoff = now - window_h * 3600
                with _db_lock:
                    candidates = _db.execute(
                        "SELECT a.id, a.action_type, a.ts FROM action_log a "
                        "WHERE a.ts <= ? AND a.ts >= ? "
                        "AND NOT EXISTS (SELECT 1 FROM outcomes o "
                        "WHERE o.action_log_id=a.id AND o.window_h=?) "
                        "ORDER BY a.ts DESC LIMIT 50",
                        (cutoff, now - 14 * 86400, window_h),
                    ).fetchall()
                for aid, atype, ts in candidates:
                    sample_outcome(aid, atype, ts, window_h)
        except Exception as e:
            print(f"[outcome-loop] err: {e}", flush=True)


def analyze_outcomes(action_type: str = "", min_samples: int = 5, window_days: int = 30) -> dict:
    """Aggregiert outcomes: pro action_type mean(mood_avg), mean(speech_count),
    Effekt-Richtung. Wenn action_type leer: alle Types."""
    cutoff = int(time.time()) - window_days * 86400
    try:
        with _db_lock:
            params = [cutoff]
            where = "ts_action >= ?"
            if action_type:
                where += " AND action_type = ?"
                params.append(action_type)
            rows = _db.execute(
                f"SELECT action_type, window_h, mood_avg, user_speech_count, flag_count "
                f"FROM outcomes WHERE {where}",
                params,
            ).fetchall()
    except Exception as e:
        print(f"[analyze-outcome] err: {e}", flush=True)
        return {}
    by_type: dict[tuple[str, int], list] = {}
    for at, wh, ma, sc, fc in rows:
        by_type.setdefault((at, wh), []).append((ma, sc, fc))
    result = {}
    for (at, wh), pts in by_type.items():
        if len(pts) < min_samples:
            continue
        moods = [m for m, _, _ in pts if m is not None]
        speeches = [s for _, s, _ in pts]
        flags = [f for _, _, f in pts]
        result[f"{at}@{wh}h"] = {
            "n_samples": len(pts),
            "mood_avg": round(sum(moods) / len(moods), 2) if moods else None,
            "speech_avg": round(sum(speeches) / len(speeches), 1) if speeches else None,
            "flag_avg": round(sum(flags) / len(flags), 1) if flags else None,
        }
    return result


# === Layer 1: LLM-as-Judge — post-response self-critique loop ===
_judge_seen = {"n": 0, "skipped": 0}


def lesson_key_of(body: str) -> str:
    return re.sub(r"\W+", "", (body or "").lower())[:60]


def active_lessons_for_check(limit: int = 8) -> list[tuple[str, str]]:
    """Die Lessons mit der hoechsten Konfidenz — gegen die wird geprueft."""
    text = read_murdock_lessons(max_age_days=180) or ""
    out = []
    for line in text.split("\n"):
        m = re.match(r"^- (\d{4}-\d{2}-\d{2})\s*\|\s*conf=(\d+)\s*\|\s*(.*)$", line)
        if m:
            out.append((int(m.group(2)), m.group(3).strip()))
    out.sort(key=lambda x: -x[0])
    return [(lesson_key_of(b), b) for _c, b in out[:limit]]


def record_lesson_compliance(lessons: list[tuple[str, str]], violated_idx: list,
                              reply_excerpt: str):
    """Jede gepruefte Antwort ergibt pro Lesson eine Zeile: eingehalten oder nicht."""
    now = int(time.time())
    try:
        viol = {int(v) - 1 for v in violated_idx if str(v).strip().isdigit()}
    except Exception:
        viol = set()
    try:
        with _db_lock:
            for i, (key, body) in enumerate(lessons):
                _db.execute(
                    "INSERT INTO lesson_compliance(ts, lesson_key, lesson_text, "
                    "reply_excerpt, violated) VALUES(?,?,?,?,?)",
                    (now, key, body[:200], reply_excerpt[:200], 1 if i in viol else 0),
                )
    except Exception as e:
        print(f"[compliance] write err: {e}", flush=True)


def pick_lesson_to_confirm(max_conf: int = 5, cooldown_days: int = 30) -> dict | None:
    """Sucht eine unsichere Lesson, die laenger nicht zur Sprache kam. Alles was
    Murdock ueber Locke weiss, ist bisher erschlossen — Nachfragen ist der
    einzige Weg, daraus Gewissheit zu machen."""
    asked = learned_param_get("lessons_asked", {}) or {}
    now = int(time.time())
    text = read_murdock_lessons(max_age_days=365) or ""
    best = None
    for line in text.split("\n"):
        m = re.match(r"^- (\d{4}-\d{2}-\d{2})\s*\|\s*conf=(\d+)\s*\|\s*(.*)$", line)
        if not m:
            continue
        conf, body = int(m.group(2)), m.group(3).strip()
        if conf > max_conf:
            continue
        key = lesson_key_of(body)
        if now - int(asked.get(key, 0)) < cooldown_days * 86400:
            continue
        if best is None or conf < best["conf"]:
            best = {"key": key, "conf": conf, "text": body}
    return best


def mark_lesson_asked(key: str):
    asked = learned_param_get("lessons_asked", {}) or {}
    asked[key] = int(time.time())
    learned_param_set("lessons_asked", asked, "Nachfrage gestellt")


_CONFIRM_YES_RE = re.compile(
    r"\b(ja|stimmt|genau|richtig|passt|korrekt|jup|jo|yes|so ist es)\b", re.IGNORECASE)
_CONFIRM_NO_RE = re.compile(
    r"\b(nein|nee|falsch|stimmt nicht|quatsch|nicht mehr|ueberholt|veraltet)\b",
    re.IGNORECASE)


def resolve_pending_lesson_check(user_text: str) -> str:
    """Wertet Lockes Antwort auf eine Lesson-Nachfrage aus: bestaetigt hebt die
    Konfidenz deutlich, verneint loescht die Lesson."""
    raw = state_get("pending_lesson_check")
    if not raw:
        return ""
    try:
        pend = json.loads(raw)
    except Exception:
        state_clear("pending_lesson_check")
        return ""
    if int(time.time()) - int(pend.get("ts", 0)) > 2 * 3600:
        state_clear("pending_lesson_check")
        return ""
    t = (user_text or "")[:120]
    if _CONFIRM_NO_RE.search(t):
        state_clear("pending_lesson_check")
        res = murdock_unlearn(pend.get("text", "")[:40])
        print(f"[lesson-check] verneint -> {res}", flush=True)
        return f"verneint: {res}"
    if _CONFIRM_YES_RE.search(t):
        state_clear("pending_lesson_check")
        # Bestaetigt heisst Bodenwahrheit — deutlicher Sprung, nicht nur +1
        res = murdock_learn(pend.get("text", ""), min(10, int(pend.get("conf", 5)) + 3))
        print(f"[lesson-check] bestaetigt -> {res}", flush=True)
        return f"bestaetigt: {res}"
    return ""


_LAYER_TOKENS = {
    "energy": "ToM-Energie", "judge": "Judge-Rueckkopplung",
    "multi-hyp": "ToM-Alternativen", "causal": "Kausal-Links",
    "experiment": "A/B-Experiment", "learned": "Gelernte Parameter",
    "flow": "Flow-Erkennung", "load": "Kognitive Last",
}


def layer_effectiveness_report(window_days: int = 60) -> str:
    """Vergleicht je Broker-Schicht den geerdeten Antwortwert, wenn sie gefeuert
    hat, mit dem, wenn nicht. Er hat ueber dreissig Schichten und gemessen war
    bisher genau eine."""
    cutoff = int(time.time()) - window_days * 86400
    try:
        with _db_lock:
            brokers = _db.execute(
                "SELECT ts, session_id, decision_json FROM broker_log WHERE ts >= ?",
                (cutoff,),
            ).fetchall()
            crits = _db.execute(
                "SELECT ts, session_id, rating_helpful, observed FROM critique_log "
                "WHERE ts >= ?", (cutoff,)
            ).fetchall()
            costs = dict(_db.execute(
                "SELECT layer, ROUND(SUM(est_usd), 4) FROM cost_log WHERE ts >= ? "
                "GROUP BY layer", (cutoff,)
            ).fetchall())
    except Exception as e:
        return f"DB-Fehler: {e}"
    if len(brokers) < 20 or len(crits) < 20:
        return "Zu wenige Daten fuer eine Schicht-Auswertung."
    by_session: dict = {}
    for ts, sid, h, obs in crits:
        by_session.setdefault(sid, []).append((ts, grounded_reply_score(h, obs)))
    scores: dict = {}
    for ts, sid, dj in brokers:
        cand = by_session.get(sid) or []
        near = [sc for cts, sc in cand if 0 <= cts - ts <= 120]
        if not near:
            continue
        score = sum(near) / len(near)
        try:
            reasoning = " ".join(json.loads(dj).get("reasoning") or [])
        except Exception:
            continue
        for token in _LAYER_TOKENS:
            fired = token in reasoning
            d = scores.setdefault(token, {"on": [], "off": []})
            d["on" if fired else "off"].append(score)
    if not scores:
        return "Keine Zuordnung zwischen Broker-Entscheidung und Bewertung moeglich."
    lines = [f"Schicht-Wirksamkeit ueber {window_days} Tage "
             f"(geerdeter Antwortwert, 1-5):"]
    rows = []
    for token, d in scores.items():
        if len(d["on"]) < 8 or len(d["off"]) < 8:
            continue
        on = sum(d["on"]) / len(d["on"])
        off = sum(d["off"]) / len(d["off"])
        rows.append((on - off, token, on, off, len(d["on"])))
    if not rows:
        return "Noch keine Schicht hat genug Messpunkte auf beiden Seiten."
    for delta, token, on, off, n in sorted(rows, reverse=True):
        cost = costs.get(token, 0.0)
        urteil = ("traegt bei" if delta >= 0.15 else
                  "schadet" if delta <= -0.15 else "ohne messbaren Effekt")
        lines.append(f"  {_LAYER_TOKENS[token]}: aktiv {on:.2f} vs. inaktiv {off:.2f} "
                     f"({delta:+.2f}, n={n}) — {urteil}"
                     + (f", Kosten {cost:.3f} USD" if cost else ""))
    return "\n".join(lines)


def lesson_compliance_report(window_days: int = 30) -> str:
    """Verstossquote je Lesson, zusammen mit dem Wirkungsurteil. Erst beides
    zusammen sagt, ob eine Lesson taugt oder nur ignoriert wird."""
    cutoff = int(time.time()) - window_days * 86400
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT lesson_key, lesson_text, COUNT(*), SUM(violated) "
                "FROM lesson_compliance WHERE ts >= ? GROUP BY lesson_key "
                "HAVING COUNT(*) >= 5 ORDER BY SUM(violated) * 1.0 / COUNT(*) DESC",
                (cutoff,),
            ).fetchall()
            effects = dict(_db.execute(
                "SELECT key, verdict FROM lesson_effect").fetchall())
    except Exception as e:
        return f"DB-Fehler: {e}"
    if not rows:
        return "Noch keine Compliance-Daten — sammelt sich mit jeder geprueften Antwort."
    lines = [f"Lesson-Treue der letzten {window_days} Tage:"]
    for key, body, n, viol in rows:
        rate = (viol or 0) / n
        eff = effects.get(key, "ungeprueft")
        if rate >= 0.3:
            urteil = "wird oft ignoriert"
        elif eff == "ohne messbare Wirkung":
            urteil = "wird befolgt, bringt aber nichts — vermutlich falsch"
        else:
            urteil = "wird befolgt"
        lines.append(f"  {100 * rate:.0f}% Verstoesse ({n} geprueft) — {urteil}: {body[:70]}")
    return "\n".join(lines)


def judge_calibration_hint() -> str:
    """Gibt dem Judge Rueckmeldung aus seiner eigenen Geschichte: Faelle, in denen
    seine Note nicht zu Lockes tatsaechlicher Reaktion passte. Ohne das bewertet
    er dauerhaft an der Wirklichkeit vorbei."""
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT observed, rating_helpful, reply_excerpt FROM critique_log "
                "WHERE observed IN ('corrected','engaged') AND ts >= ? "
                "ORDER BY ts DESC LIMIT 60",
                (int(time.time()) - 90 * 86400,),
            ).fetchall()
    except Exception:
        return ""
    misses = []
    for obs, h, excerpt in rows:
        h = h or 3
        if obs == "corrected" and h >= 4:
            misses.append(f"  Du gabst {h}/5, Locke korrigierte danach: "
                          f"\"{(excerpt or '')[:110]}\"")
        elif obs == "engaged" and h <= 2:
            misses.append(f"  Du gabst {h}/5, Locke ging ausfuehrlich darauf ein: "
                          f"\"{(excerpt or '')[:110]}\"")
        if len(misses) >= 4:
            break
    if not misses:
        return ""
    return ("\n\nDeine bisherigen Fehlurteile — daran gemessen, was Locke danach "
            "tatsaechlich tat:\n" + "\n".join(misses) +
            "\nZieh daraus die Konsequenz: bewerte, ob die Antwort bei Locke "
            "ankommt, nicht ob sie einem Lehrbuch entspricht.")


async def judge_critique(user_text: str, reply_text: str, session_id: str) -> None:
    """Fire-and-forget: bewertet Murdocks Reply auf 4 Achsen mit Haiku, schreibt
    in critique_log. Broker liest letzte ~10 Bewertungen und justiert Schwellen.
    Fail-silent — niemals den Reply-Pfad blocken. Cost-gated."""
    if not reply_text or not reply_text.strip():
        return
    exceeded, reason = is_layer_budget_exceeded("judge")
    if exceeded:
        print(f"  [judge] cost-gated: {reason}", flush=True)
        return
    # Stichprobe statt Vollerhebung: der Judge verschlang 96% des API-Budgets
    # (1007 von 1024 Aufrufen) fuer ein Signal, das mit Lockes Reaktion nur
    # schwach korreliert. Die beobachtete Reaktion wird weiterhin zu JEDER
    # Antwort erhoben, die kostet nichts.
    rate = tunable_get("judge_sample_rate", 0.4)
    if rate < 1.0:
        _judge_seen["n"] += 1
        # Deterministisches Sampling — jede n-te Antwort, kein Zufall noetig
        step = max(1, int(round(1.0 / max(rate, 0.05))))
        if _judge_seen["n"] % step != 0:
            _judge_seen["skipped"] += 1
            return
    try:
        # Statischer Prompt -> cache_control fuer 90% Rabatt bei reuse
        prompt = (
            "Du bist ein strikter Quality-Judge fuer einen Assistenten namens Murdock Dunkin. "
            "Bewerte die Antwort auf 4 Achsen (jeweils 1-5):\n"
            "- helpful: war die Antwort hilfreich/relevant fuer die Frage? (5=perfekt, 1=nutzlos)\n"
            "- intrusive: war sie aufdringlich/zu lang/zu viele Rueckfragen? (5=sehr aufdringlich, 1=passend)\n"
            "- repetitive: wiederholt sie was vorher schon gesagt wurde oder Floskeln? (5=sehr, 1=frisch)\n"
            "- tone: passt der Ton (kurz, ohne Bro/Kumpel, Deutsch)? (5=perfekt, 1=daneben)\n"
            "Gib AUSSCHLIESSLICH valides JSON zurueck, exakt: "
            '{"helpful":N,"intrusive":N,"repetitive":N,"tone":N,'
            '"suggestion":"max 80 chars","violations":[]}'
        )
        lessons = active_lessons_for_check()
        if lessons:
            prompt += (
                "\n\nMurdock hat sich diese Regeln selbst gegeben. Trag in "
                "\"violations\" die Nummern derer ein, gegen die DIESE Antwort "
                "verstoesst — leere Liste, wenn keine:\n"
                + "\n".join(f"{i+1}. {b}" for i, (_k, b) in enumerate(lessons)))
        hint = judge_calibration_hint()
        if hint:
            prompt = prompt + hint
        resp = await ai.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=200,
            system=[_system_block(prompt)],
            messages=[{"role": "user",
                       "content": f"USER:\n{user_text[:600]}\n\nMURDOCK:\n{reply_text[:800]}"}],
        )
        log_api_usage("judge", "claude-haiku-4-5-20251001", resp.usage)
        raw = resp.content[0].text.strip()
        # Tolerantes JSON-Parsing — find first {...}
        i, j = raw.find("{"), raw.rfind("}")
        if i < 0 or j <= i:
            return
        data = json.loads(raw[i:j+1])
        helpful = int(data.get("helpful", 3))
        intrusive = int(data.get("intrusive", 3))
        repetitive = int(data.get("repetitive", 3))
        tone = int(data.get("tone", 3))
        suggestion = str(data.get("suggestion", ""))[:200]
        with _db_lock:
            _db.execute(
                "INSERT INTO critique_log(ts, session_id, user_excerpt, reply_excerpt, "
                "rating_helpful, rating_intrusive, rating_repetitive, rating_tone, "
                "suggestion, raw_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (int(time.time()), session_id, user_text[:160], reply_text[:240],
                 helpful, intrusive, repetitive, tone, suggestion, raw[:800]),
            )
        print(f"  [judge] helpful={helpful} intrusive={intrusive} repetitive={repetitive} tone={tone}", flush=True)
        if lessons:
            try:
                viol = data.get("violations") or []
                record_lesson_compliance(lessons, viol, reply_text)
                if viol:
                    print(f"  [compliance] verstossen gegen Lesson {viol}", flush=True)
            except Exception as e:
                print(f"  [compliance] err: {e}", flush=True)
        # Layer 22: Outcome an aktives Experiment zurueckmelden, falls dieser
        # Reply unter einer Test-Variante lief.
        exp_info = _session_experiments.pop(session_id, None)
        if exp_info and exp_info.get("id"):
            # Pick category-relevant score
            try:
                with _db_lock:
                    cat_row = _db.execute(
                        "SELECT category FROM experiments WHERE id=?",
                        (exp_info["id"],)
                    ).fetchone()
                if cat_row:
                    cat = cat_row[0]
                    score_map = {"helpful": helpful, "intrusive": intrusive,
                                  "repetitive": repetitive, "tone": tone}
                    score = float(score_map.get(cat, 3))
                    if cat == "helpful":
                        # Nicht sofort werten: Lockes Reaktion kommt erst noch,
                        # und die ist der belastbarere Teil des Signals.
                        asyncio.create_task(_settle_experiment_outcome(
                            exp_info["id"], exp_info.get("variant", ""),
                            session_id, int(time.time()), score))
                    else:
                        experiment_record_outcome(exp_info["id"],
                                                   exp_info.get("variant", ""), score)
            except Exception as e:
                print(f"  [judge-exp] err: {e}", flush=True)
    except Exception as e:
        print(f"  [judge] err: {e}", flush=True)


# Klare Korrektur-Formulierungen. Ein blosses "nicht" reicht nicht — das steht
# in jedem zweiten deutschen Satz und macht die Messung wertlos.
_REPLY_CORRECTION_RE = re.compile(
    r"(das war (quatsch|mist|falsch|daneben)|stimmt nicht|nicht was ich|"
    r"hab ich nicht gesagt|falsch verstanden|warum hast du|hoer auf|hör auf|"
    r"lass das|ignorier|nein,|nein\.|nee |quatsch|komplett daneben|"
    r"das mein ich nicht|versteh mich)", re.IGNORECASE)

# Beobachtete Reaktion -> Zahlenwert auf derselben 1-5-Skala wie der Judge
_OBSERVED_SCORE = {"corrected": 1.0, "dropped": 2.5, "short": 3.0, "engaged": 4.0,
                    "rated_bad": 1.0, "rated_good": 5.0}
# Ausdrueckliche Urteile sind keine Vermutung — sie zaehlen voll, unabhaengig
# davon, wie verlaesslich der Judge gerade ist.
_OBSERVED_ABSOLUTE = {"rated_bad", "rated_good"}

_FEEDBACK_GOOD_RE = re.compile(
    r"^\s*(das war (gut|klasse|top|perfekt|richtig)|gut so|genau so|passt( so)?|"
    r"top|perfekt|sehr gut|richtig gut|genau)\s*[.!]*\s*$", re.IGNORECASE)
_FEEDBACK_BAD_RE = re.compile(
    r"^\s*(das war (daneben|schlecht|mist|nix|nichts)|daneben|schlecht|"
    r"zu lang|zu viel|falsch|nee das nicht|so nicht)\s*[.!]*\s*$", re.IGNORECASE)


def log_explicit_feedback(user_text: str, session_id: str) -> str:
    """Erkennt ein kurzes Urteil ueber die letzte Antwort ('passt', 'daneben')
    und schreibt es als Bodenwahrheit an die zugehoerige Bewertung. Bisher gab
    es dafuer nur die Regret-Regex, die in vier Monaten 18 mal angesprungen ist."""
    t = (user_text or "").strip()
    if len(t) > 40:
        return ""
    if _FEEDBACK_GOOD_RE.match(t):
        label = "rated_good"
    elif _FEEDBACK_BAD_RE.match(t):
        label = "rated_bad"
    else:
        return ""
    try:
        with _db_lock:
            row = _db.execute(
                "SELECT id FROM critique_log WHERE session_id=? ORDER BY ts DESC LIMIT 1",
                (session_id,),
            ).fetchone()
            if row:
                _db.execute(
                    "UPDATE critique_log SET observed=?, observed_at=? WHERE id=?",
                    (label, int(time.time()), row[0]),
                )
    except Exception as e:
        print(f"[feedback] err: {e}", flush=True)
        return ""
    print(f"[feedback] ausdrueckliches Urteil: {label}", flush=True)
    return label


def classify_reply_outcome(session_id: str, ts: int,
                            max_gap_s: int = 1800) -> str:
    """Was hat Locke nach dieser Antwort gemacht? corrected / engaged / short /
    dropped. Das ist die einzige Bodenwahrheit, die ohne Nachfragen zu haben ist."""
    try:
        with _db_lock:
            row = _db.execute(
                "SELECT content, ts FROM messages WHERE session_id=? AND role='user' "
                "AND ts > ? ORDER BY ts ASC LIMIT 1",
                (session_id, ts),
            ).fetchone()
    except Exception:
        return ""
    if not row or (row[1] - ts) > max_gap_s:
        return "dropped"
    text = row[0] or ""
    if _REPLY_CORRECTION_RE.search(text):
        return "corrected"
    return "engaged" if len(text) >= 25 else "short"


def backfill_observed_outcomes(limit: int = 500) -> int:
    """Traegt die beobachtete Reaktion fuer Bewertungen nach, die noch keine hat."""
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT id, ts, session_id FROM critique_log WHERE observed = '' "
                "ORDER BY ts DESC LIMIT ?", (limit,)
            ).fetchall()
    except Exception:
        return 0
    now = int(time.time())
    done = 0
    for cid, ts, sid in rows:
        if now - ts < 1800:
            continue  # Reaktion kann noch kommen
        cls = classify_reply_outcome(sid, ts)
        if not cls:
            continue
        try:
            with _db_lock:
                _db.execute(
                    "UPDATE critique_log SET observed=?, observed_at=? WHERE id=?",
                    (cls, now, cid),
                )
            done += 1
        except Exception:
            pass
    return done


def _pearson(xs: list[float], ys: list[float]) -> float:
    if len(xs) < 3:
        return 0.0
    mx = sum(xs) / len(xs)
    my = sum(ys) / len(ys)
    num = sum((a - mx) * (b - my) for a, b in zip(xs, ys))
    den = ((sum((a - mx) ** 2 for a in xs) * sum((b - my) ** 2 for b in ys)) ** 0.5)
    return (num / den) if den else 0.0


def calibrate_judge(window_days: int = 180) -> dict:
    """Prueft, ob die Judge-Note ueberhaupt mit Lockes Reaktion zusammenhaengt,
    und leitet daraus ab, wieviel Gewicht der Judge kuenftig bekommt. Ohne
    diesen Abgleich bewertet er sich selbst und alles darauf Aufgebaute erbt
    seinen Fehler."""
    backfill_observed_outcomes(500)
    cutoff = int(time.time()) - window_days * 86400
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT observed, rating_helpful, rating_intrusive, rating_repetitive, "
                "rating_tone FROM critique_log WHERE observed != '' AND ts >= ?",
                (cutoff,),
            ).fetchall()
    except Exception as e:
        return {"status": "error", "error": str(e)}
    if len(rows) < 30:
        return {"status": "zu_wenig_daten", "n": len(rows)}
    from collections import defaultdict
    by_class = defaultdict(list)
    for obs, h, i, r, t in rows:
        by_class[obs].append((h or 3, i or 3, r or 3, t or 3))
    class_means = {
        cls: {"n": len(v), "helpful": round(sum(x[0] for x in v) / len(v), 2),
               "intrusive": round(sum(x[1] for x in v) / len(v), 2),
               "repetitive": round(sum(x[2] for x in v) / len(v), 2),
               "tone": round(sum(x[3] for x in v) / len(v), 2)}
        for cls, v in by_class.items()
    }
    # Korrelation zwischen beobachtetem Wert und Judge-helpful ueber alle Klassen
    xs = [_OBSERVED_SCORE.get(obs, 3.0) for obs, *_ in rows]
    ys = [(r[1] or 3) for r in rows]
    corr = _pearson(xs, ys)
    good = class_means.get("engaged", {}).get("helpful")
    bad = class_means.get("corrected", {}).get("helpful")
    separation = round((good - bad), 2) if (good is not None and bad is not None) else 0.0
    # Gewicht: der Judge zaehlt so viel, wie er vorhersagt. Untergrenze 0.25,
    # damit ein duenner Datenstand ihn nicht sofort komplett entwertet.
    weight = max(0.25, min(1.0, 0.25 + 1.5 * abs(corr)))
    if abs(corr) < 0.15:
        verdict = ("Der Judge sagt Lockes Reaktion nicht vorher — seine Note ist "
                   "als alleinige Grundlage nicht belastbar.")
    elif abs(corr) < 0.35:
        verdict = "Der Judge trifft die Richtung, aber schwach."
    else:
        verdict = "Der Judge deckt sich brauchbar mit Lockes Reaktion."
    try:
        with _db_lock:
            _db.execute(
                "INSERT INTO judge_calibration(ts, n_samples, class_means_json, "
                "correlation, separation, judge_weight, verdict) VALUES(?,?,?,?,?,?,?)",
                (int(time.time()), len(rows), json.dumps(class_means),
                 round(corr, 4), separation, round(weight, 3), verdict),
            )
    except Exception as e:
        print(f"[judge-cal] write err: {e}", flush=True)
    learned_param_set("judge_weight", round(weight, 3),
                      f"Kalibrierung: r={corr:.3f}, n={len(rows)}")
    print(f"[judge-cal] n={len(rows)} r={corr:+.3f} sep={separation:+.2f} "
          f"weight={weight:.2f} — {verdict}", flush=True)
    return {"status": "ok", "n": len(rows), "correlation": round(corr, 3),
            "separation": separation, "judge_weight": round(weight, 3),
            "class_means": class_means, "verdict": verdict}


def judge_weight() -> float:
    """Wieviel Gewicht die Judge-Note aktuell bekommt (aus der Kalibrierung)."""
    try:
        return float(learned_param_get("judge_weight", 1.0))
    except Exception:
        return 1.0


def grounded_reply_score(judge_rating, observed: str) -> float:
    """Mischt Judge-Note und beobachtete Reaktion nach gemessener Verlaesslichkeit.
    Ohne Beobachtung bleibt die Judge-Note stehen."""
    j = float(judge_rating if judge_rating is not None else 3)
    obs = _OBSERVED_SCORE.get(observed or "")
    if obs is None:
        return j
    if observed in _OBSERVED_ABSOLUTE:
        return obs  # Lockes eigenes Urteil schlaegt jede Schaetzung
    w = judge_weight()
    return round(w * j + (1.0 - w) * obs, 2)


async def _settle_experiment_outcome(exp_id: int, variant: str, session_id: str,
                                     ts: int, judge_score: float,
                                     wait_s: int = 1800):
    """Wartet Lockes Reaktion ab und meldet dem Experiment den geerdeten Wert.
    Geht bei einem Server-Neustart verloren — dann fehlt dem Experiment ein
    Messpunkt, was es nur langsamer, nicht falsch macht."""
    try:
        await asyncio.sleep(wait_s)
        observed = classify_reply_outcome(session_id, ts)
        experiment_record_outcome(exp_id, variant,
                                   grounded_reply_score(judge_score, observed))
    except asyncio.CancelledError:
        return
    except Exception as e:
        print(f"[experiment] settle err: {e}", flush=True)


def recent_critique_summary(limit: int = 10, max_age_h: int = 48) -> dict:
    """Rolling-Avg ueber letzte N Critiques. Broker liest das."""
    out = {"n": 0, "helpful": 3.0, "intrusive": 3.0, "repetitive": 3.0, "tone": 3.0}
    try:
        cutoff = int(time.time()) - max_age_h * 3600
        with _db_lock:
            rows = _db.execute(
                "SELECT rating_helpful, rating_intrusive, rating_repetitive, rating_tone, "
                "observed FROM critique_log WHERE ts >= ? ORDER BY ts DESC LIMIT ?",
                (cutoff, limit),
            ).fetchall()
        if not rows:
            return out
        n = len(rows)
        out["n"] = n
        # helpful geerdet: wo Lockes Reaktion bekannt ist, zaehlt sie mit
        out["helpful"] = sum(grounded_reply_score(r[0], r[4]) for r in rows) / n
        out["intrusive"] = sum(r[1] or 3 for r in rows) / n
        out["repetitive"] = sum(r[2] or 3 for r in rows) / n
        out["tone"] = sum(r[3] or 3 for r in rows) / n
    except Exception:
        pass
    return out


# === Layer 2: External Signals — psutil + calendar cache -> ToM enrichment ===
_LAST_USER_MSG_TS = 0.0  # global heartbeat: updated each utterance
_external_signals_cache: dict = {}  # cache to avoid running psutil/pynvml every hit


def _external_signals_collect(max_age_s: int = 30) -> dict:
    """Cached snapshot: re-collect alle 30s, sonst aus Cache. psutil + pynvml
    sind nicht teuer aber Dashboard-Auto-Refresh feuert alle 10s — Cache spart
    Latenz + ueberfluessige Inits."""
    cache = _external_signals_cache.get("data")
    cts = _external_signals_cache.get("ts", 0)
    if cache and (time.time() - cts) < max_age_s:
        # Update nur die transienten Felder (minutes_since_last_msg)
        if _LAST_USER_MSG_TS > 0:
            cache["minutes_since_last_msg"] = max(0, int((time.time() - _LAST_USER_MSG_TS) / 60))
        return cache
    data = _external_signals_collect_uncached()
    _external_signals_cache["data"] = data
    _external_signals_cache["ts"] = time.time()
    return data


def _external_signals_collect_uncached() -> dict:
    """Sammelt System-Load (CPU/RAM/VRAM), Calendar-Druck (events naechste 4h),
    Time-since-last-conversation, Tageszeit-Slot. Komplett fail-safe — fehlende
    Libs/Files heisst nur 'kein Signal'."""
    sig = {"ts": int(time.time())}
    # CPU/RAM
    try:
        import psutil
        sig["cpu_pct"] = psutil.cpu_percent(interval=None)
        sig["ram_pct"] = psutil.virtual_memory().percent
    except Exception:
        sig["cpu_pct"] = None
        sig["ram_pct"] = None
    # GPU VRAM (NVIDIA only)
    try:
        import pynvml
        pynvml.nvmlInit()
        h = pynvml.nvmlDeviceGetHandleByIndex(0)
        mem = pynvml.nvmlDeviceGetMemoryInfo(h)
        sig["vram_pct"] = (mem.used / mem.total) * 100 if mem.total else None
        pynvml.nvmlShutdown()
    except Exception:
        sig["vram_pct"] = None
    # Calendar cache file — user/MCP befuellt das hier:
    #   {"events":[{"start":"2026-05-13T14:00","title":"..."}, ...], "updated":<unix>}
    sig["calendar_events_next_4h"] = 0
    sig["calendar_next_event_minutes"] = None
    try:
        cal_path = os.path.join(os.path.dirname(__file__), "calendar_cache.json")
        if os.path.exists(cal_path):
            with open(cal_path, "r", encoding="utf-8") as f:
                cal = json.load(f)
            now_ts = time.time()
            in_4h = now_ts + 4 * 3600
            count = 0
            next_min = None
            from datetime import datetime
            for ev in cal.get("events", []):
                try:
                    s = ev.get("start", "")
                    t = datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
                except Exception:
                    continue
                if now_ts <= t <= in_4h:
                    count += 1
                if t >= now_ts and (next_min is None or t < next_min):
                    next_min = t
            sig["calendar_events_next_4h"] = count
            if next_min is not None:
                sig["calendar_next_event_minutes"] = max(0, int((next_min - now_ts) / 60))
    except Exception:
        pass
    # Time since last user message
    if _LAST_USER_MSG_TS > 0:
        sig["minutes_since_last_msg"] = max(0, int((time.time() - _LAST_USER_MSG_TS) / 60))
    else:
        sig["minutes_since_last_msg"] = None
    # Daypart slot
    h = time.localtime().tm_hour
    sig["daypart"] = ("late_night" if h < 6 else "morning" if h < 11
                      else "midday" if h < 14 else "afternoon" if h < 18
                      else "evening" if h < 22 else "night")
    return sig


def tom_update_from_externals():
    """Fuettert system_load + calendar_pressure als ToM-Keys."""
    sig = _external_signals_collect()
    # system_load
    cpu = sig.get("cpu_pct")
    ram = sig.get("ram_pct")
    vram = sig.get("vram_pct")
    load_score = 0
    parts = []
    if cpu is not None:
        if cpu >= 80: load_score += 2; parts.append(f"cpu={int(cpu)}%")
        elif cpu >= 50: load_score += 1; parts.append(f"cpu={int(cpu)}%")
    if ram is not None:
        if ram >= 85: load_score += 2; parts.append(f"ram={int(ram)}%")
        elif ram >= 70: load_score += 1; parts.append(f"ram={int(ram)}%")
    if vram is not None:
        if vram >= 85: load_score += 2; parts.append(f"vram={int(vram)}%")
        elif vram >= 70: load_score += 1; parts.append(f"vram={int(vram)}%")
    if load_score >= 3:
        tom_set("system_load", "high", min(8, 5 + load_score - 3), ", ".join(parts) or "high resources")
    elif load_score >= 1:
        tom_set("system_load", "medium", 5, ", ".join(parts) or "moderate")
    elif cpu is not None:
        tom_set("system_load", "low", 5, ", ".join(parts) or "system idle")
    # calendar_pressure: 0 events = none; 1-2 = medium; 3+ = high; naechster Termin <30min = imminent
    cn = sig.get("calendar_events_next_4h", 0)
    nm = sig.get("calendar_next_event_minutes")
    if nm is not None and nm <= 30:
        tom_set("calendar_pressure", "imminent", 8,
                f"naechster Termin in {nm}min, total {cn} in 4h")
    elif cn >= 3:
        tom_set("calendar_pressure", "high", 7, f"{cn} Termine naechste 4h")
    elif cn >= 1:
        tom_set("calendar_pressure", "medium", 5, f"{cn} Termin(e) naechste 4h")
    # leeres calendar_cache.json schreibt absichtlich nichts (kein "low"-Signal)


# === Layer 3: Counterfactual Replay — naechtlich, mit Embedding-Suche ===
async def counterfactual_replay(n: int = 10, min_age_h: int = 6,
                                 max_age_d: int = 7) -> int:
    """Sample N user/assistant-Pairs, ask Haiku 'bessere Antwort?', persistier
    Alternative + Embedding. Returns Anzahl verarbeiteter Pairs. Cost-gated."""
    exceeded, reason = is_layer_budget_exceeded("counterfactual")
    if exceeded:
        print(f"[counterfactual] cost-gated: {reason}", flush=True)
        return 0
    now = int(time.time())
    min_cutoff = now - min_age_h * 3600
    max_cutoff = now - max_age_d * 86400
    processed = 0
    try:
        with _db_lock:
            # Pick recent user messages that have an assistant reply right after
            rows = _db.execute(
                "SELECT m1.id, m1.session_id, m1.content, m2.content FROM messages m1 "
                "JOIN messages m2 ON m2.session_id = m1.session_id AND m2.id > m1.id "
                "WHERE m1.role='user' AND m2.role='assistant' "
                "AND m1.ts BETWEEN ? AND ? "
                "AND m2.id = (SELECT MIN(id) FROM messages WHERE session_id=m1.session_id "
                "             AND role='assistant' AND id > m1.id) "
                "AND m1.id NOT IN (SELECT msg_id FROM counterfactual_log WHERE msg_id IS NOT NULL) "
                "ORDER BY RANDOM() LIMIT ?",
                (max_cutoff, min_cutoff, n),
            ).fetchall()
    except Exception as e:
        print(f"[counterfactual] sql err: {e}", flush=True)
        return 0
    if not rows:
        return 0
    judge_prompt = (
        "Du bist ein Senior-Reviewer fuer den Assistenten Murdock Dunkin (kurz, "
        "Deutsch, ohne Bro/Kumpel, faktisch, hilfreich). Du siehst eine USER-Frage "
        "und Murdocks Antwort. Frage: gibt es eine STRIKT BESSERE Antwort? "
        "Wenn ja: schreibe die bessere Antwort + 1-Satz-Begruendung. Wenn nicht: "
        "antworte exakt 'OK_AS_IS'. Antwort-Format (valides JSON oder OK_AS_IS):\n"
        '{"alternative":"<bessere Antwort, max 240 chars>","critique":"<warum besser, max 120 chars>"}'
    )
    for msg_id, sid, user_msg, asst_msg in rows:
        try:
            # Vault-Aware Augmentation: gibt es eine semantisch passende Note?
            vault_note_block = ""
            vault_note_path = ""
            try:
                vhits = vault_search_semantic(user_msg, limit=2, min_sim=0.50)
                # Pruefe ob die Note in Murdocks Antwort BEREITS erwaehnt wurde
                ignored = []
                low_asst = asst_msg.lower()
                for h in vhits:
                    title_low = (h.get("title") or "").lower()
                    path_base = (h.get("path") or "").lower().split("/")[-1].replace(".md", "")
                    if title_low and title_low not in low_asst and path_base not in low_asst:
                        ignored.append(h)
                if ignored:
                    vault_note_path = ignored[0]["path"]
                    note_lines = []
                    for h in ignored[:2]:
                        note_lines.append(f"- [[{h['title']}]] (sim {h['similarity']}): {h['snippet'][:120]}")
                    vault_note_block = (
                        "\n\nIm Obsidian-Vault gab es zum Zeitpunkt der Frage diese "
                        "passenden Notes, die Murdock NICHT erwaehnt hat:\n"
                        + "\n".join(note_lines)
                        + "\n\nWenn du eine bessere Antwort vorschlaegst, ziehe in Betracht "
                        "ob eine der Notes als [[Wikilink]] referenziert haette werden sollen."
                    )
            except Exception:
                pass

            resp = await ai.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=400,
                system=judge_prompt,
                messages=[{"role": "user",
                           "content": f"USER:\n{user_msg[:600]}\n\nMURDOCK:\n{asst_msg[:600]}{vault_note_block}"}],
            )
            log_api_usage("counterfactual", "claude-haiku-4-5-20251001", resp.usage)
            raw = resp.content[0].text.strip()
            if "OK_AS_IS" in raw and raw.find("{") < 0:
                continue
            i, j = raw.find("{"), raw.rfind("}")
            if i < 0 or j <= i:
                continue
            data = json.loads(raw[i:j+1])
            alt = str(data.get("alternative", "")).strip()
            crit = str(data.get("critique", "")).strip()
            if not alt or len(alt) < 8:
                continue
            emb = embed_text(user_msg[:400])
            with _db_lock:
                _db.execute(
                    "INSERT INTO counterfactual_log(ts_replay, msg_id, session_id, "
                    "user_text, original_reply, alternative_reply, critique, embed, "
                    "vault_note_path) VALUES(?,?,?,?,?,?,?,?,?)",
                    (now, msg_id, sid, user_msg[:600], asst_msg[:600],
                     alt[:500], crit[:300], emb, vault_note_path[:200]),
                )
            processed += 1
        except Exception as e:
            print(f"[counterfactual] replay err: {e}", flush=True)
        await asyncio.sleep(0.5)  # gentle pacing
    print(f"[counterfactual] processed {processed}/{len(rows)} pairs", flush=True)
    return processed


async def _counterfactual_loop():
    """Naechtlich gegen 03:30 lokale Zeit — 10 zufaellige Pairs replay."""
    while True:
        try:
            now = time.localtime()
            # Naechstes 03:30 berechnen
            target_h, target_m = 3, 30
            secs_now = now.tm_hour * 3600 + now.tm_min * 60 + now.tm_sec
            secs_target = target_h * 3600 + target_m * 60
            wait = (secs_target - secs_now) if secs_target > secs_now else (86400 - secs_now + secs_target)
            await asyncio.sleep(wait)
            await counterfactual_replay(n=10)
        except asyncio.CancelledError:
            return
        except Exception as e:
            print(f"[counterfactual-loop] err: {e}", flush=True)
            await asyncio.sleep(3600)


async def _vault_embedding_backfill_once():
    """Einmalig kurz nach dem Start: Notizen ohne Embedding nachziehen, damit
    die semantische Suche nicht dauerhaft ein Viertel des Vaults uebersieht."""
    await asyncio.sleep(90)
    try:
        n = await asyncio.get_running_loop().run_in_executor(
            None, backfill_vault_embeddings, 300)
        if n:
            print(f"[vault-brain] Start-Backfill: {n} Notizen eingebettet", flush=True)
    except Exception as e:
        print(f"[vault-brain] Start-Backfill err: {e}", flush=True)


async def _nightly_learning_loop():
    """Taeglich 23:00 — Self-Review ueber die letzten Tage plus Auswertung der
    Judge-Kritiken. Vorher lief der Self-Review nur Sonntag 22 Uhr im
    Wochen-Reflexions-Block; lief der Server dann nicht, lernte Murdock die
    ganze Woche nichts."""
    while True:
        try:
            now = time.localtime()
            target_h, target_m = 23, 0
            secs_now = now.tm_hour * 3600 + now.tm_min * 60 + now.tm_sec
            secs_target = target_h * 3600 + target_m * 60
            wait = (secs_target - secs_now) if secs_target > secs_now else (86400 - secs_now + secs_target)
            await asyncio.sleep(wait)
            try:
                n_self = await reflective_self_review(window_days=3)
                print(f"[nightly-learning] {n_self} Self-Lessons", flush=True)
            except Exception as e:
                print(f"[nightly-learning] self-review err: {e}", flush=True)
            try:
                cal = await asyncio.get_running_loop().run_in_executor(
                    None, calibrate_judge, 180)
                print(f"[nightly-learning] Judge-Kalibrierung: {cal.get('status')} "
                      f"r={cal.get('correlation')} weight={cal.get('judge_weight')}",
                      flush=True)
            except Exception as e:
                print(f"[nightly-learning] judge-cal err: {e}", flush=True)
            try:
                n_crit = await mine_critique_lessons(window_days=7)
                print(f"[nightly-learning] {n_crit} Critique-Lessons", flush=True)
            except Exception as e:
                print(f"[nightly-learning] critique-mining err: {e}", flush=True)
            try:
                n_gap = await research_knowledge_gaps()
                print(f"[nightly-learning] {n_gap} Wissensluecken geschlossen",
                      flush=True)
            except Exception as e:
                print(f"[nightly-learning] luecken err: {e}", flush=True)
            try:
                n_web = await refresh_research_notes()
                print(f"[nightly-learning] {n_web} Wissensnotizen aus dem Netz",
                      flush=True)
            except Exception as e:
                print(f"[nightly-learning] wissen err: {e}", flush=True)
            try:
                n_ent = await build_entity_notes()
                print(f"[nightly-learning] {n_ent} Entitaeten-Notizen", flush=True)
            except Exception as e:
                print(f"[nightly-learning] entity err: {e}", flush=True)
            try:
                n_pos = await mine_positive_examples(window_days=30)
                print(f"[nightly-learning] {n_pos} Lessons aus gelungenen Antworten",
                      flush=True)
            except Exception as e:
                print(f"[nightly-learning] positive-mining err: {e}", flush=True)
            try:
                res = await vault_brain_run()
                print(f"[nightly-learning] Vault-Brain: {res}", flush=True)
            except Exception as e:
                print(f"[nightly-learning] vault-brain err: {e}", flush=True)
            try:
                print(f"[nightly-learning] "
                      f"{await asyncio.get_running_loop().run_in_executor(None, measure_lesson_effects)}",
                      flush=True)
            except Exception as e:
                print(f"[nightly-learning] lesson-effect err: {e}", flush=True)
            try:
                await asyncio.get_running_loop().run_in_executor(
                    None, dedupe_pattern_suggestions)
            except Exception as e:
                print(f"[nightly-learning] pattern-dedupe err: {e}", flush=True)
            try:
                news = await asyncio.get_running_loop().run_in_executor(
                    None, auto_accept_patterns)
                print(f"[nightly-learning] {len(news)} Muster automatisiert",
                      flush=True)
            except Exception as e:
                print(f"[nightly-learning] auto-trigger err: {e}", flush=True)
            try:
                n_goals = await generate_meta_goal_suggestions()
                print(f"[nightly-learning] {n_goals} Goal-Vorschlaege", flush=True)
            except Exception as e:
                print(f"[nightly-learning] meta-goal err: {e}", flush=True)
            try:
                cleanup_keyword_followups()
                cleanup_stale_followups()
                n_thr = await generate_open_threads()
                print(f"[nightly-learning] {n_thr} offene Faeden", flush=True)
            except Exception as e:
                print(f"[nightly-learning] open-threads err: {e}", flush=True)
        except asyncio.CancelledError:
            return
        except Exception as e:
            print(f"[nightly-learning] err: {e}", flush=True)
            await asyncio.sleep(3600)


def counterfactual_lookup(user_text: str, min_sim: float = 0.78) -> dict | None:
    """Bei eingehender User-Frage: gibt es eine aehnliche, fuer die ein
    Counterfactual eine bessere Antwort vorgeschlagen hat? Returns dict oder None."""
    if not user_text or len(user_text) < 12:
        return None
    q_emb = embed_text(user_text[:400])
    if not q_emb:
        return None
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT id, user_text, alternative_reply, critique, embed "
                "FROM counterfactual_log WHERE embed IS NOT NULL "
                "ORDER BY ts_replay DESC LIMIT 200"
            ).fetchall()
    except Exception:
        return None
    best = None
    best_score = 0.0
    for cid, ut, alt, crit, emb in rows:
        if not emb:
            continue
        s = cosine_sim_bytes(q_emb, emb)
        if s > best_score:
            best_score = s
            best = (cid, ut, alt, crit)
    if best and best_score >= min_sim:
        cid, ut, alt, crit = best
        return {"id": cid, "user_text": ut, "alternative": alt,
                "critique": crit, "similarity": round(best_score, 3)}
    return None


# === Layer 4: Predictive Pre-Fetch — heuristic next-need prediction ===
_prefetch_cache: dict[str, dict] = {}  # session_id -> {"predictions":[...], "data":{...}, "ts":int}


def _predict_next_topics(session_id: str, user_text: str) -> list[str]:
    """Sehr leichte Heuristik: aus Action-Sequenzen + Goals + Recent-Topics rate
    1-3 Topics, die als naechstes wahrscheinlich sind. Keyword-basiert."""
    preds = []
    try:
        with _db_lock:
            # Letzte 5 Actions als Bias
            rows = _db.execute(
                "SELECT action_type, payload FROM action_log "
                "ORDER BY ts DESC LIMIT 5"
            ).fetchall()
        last_types = [r[0] for r in rows]
        # Sequenz-Pattern (haendisch — billig & ueberprueftbar)
        # CLIP_TWITCH -> oft gefolgt von WEEK_HIGHLIGHTS (Streamer denkt an Auswertung)
        if "CLIP_TWITCH" in last_types[:2]:
            preds.append("week_highlights")
        # STREAM_BRAIN on -> dann oft TWITCH_TITLE oder POLL
        if any("STREAM" in t for t in last_types[:2]):
            preds.append("stream_meta")
        # JOURNAL kurz hintereinander -> Reflektions-Modus
        if last_types[:3].count("JOURNAL") >= 2:
            preds.append("reflection")
        # User-Text Hinweise
        low = (user_text or "").lower()
        if any(w in low for w in ("morgen", "heute", "kalender", "termin")):
            preds.append("schedule")
        if any(w in low for w in ("erinnere", "wisst du noch", "letzte woche")):
            preds.append("recall")
    except Exception:
        pass
    # Goals als Schwach-Bias
    try:
        with _db_lock:
            gs = _db.execute("SELECT name FROM goals WHERE paused=0 LIMIT 3").fetchall()
        for (n,) in gs:
            preds.append(f"goal:{n}")
    except Exception:
        pass
    return preds[:3]


async def predictive_prefetch(session_id: str, user_text: str) -> None:
    """Fire-and-forget am Reply-Ende: pre-compute kuenstige Recalls so dass die
    naechste User-Message ihn aus dem Cache ziehen kann."""
    try:
        preds = _predict_next_topics(session_id, user_text)
        if not preds:
            return
        data = {}
        for topic in preds:
            try:
                if topic == "recall":
                    data["recall_recent"] = query_salient(query="", limit=3,
                                                          max_age_days=14, min_score=2.0)
                elif topic == "week_highlights":
                    # Vorab schon Clip-Counter laden (placeholder)
                    with _db_lock:
                        r = _db.execute(
                            "SELECT COUNT(*) FROM action_log "
                            "WHERE action_type='CLIP_TWITCH' AND ts >= ?",
                            (int(time.time()) - 7 * 86400,)
                        ).fetchone()
                    data["clip_count_7d"] = r[0] if r else 0
                elif topic.startswith("goal:"):
                    gname = topic.split(":", 1)[1]
                    data[topic] = gname
                elif topic == "schedule":
                    sig = _external_signals_collect()
                    data["schedule_snap"] = {
                        "events_next_4h": sig.get("calendar_events_next_4h", 0),
                        "next_in_min": sig.get("calendar_next_event_minutes"),
                    }
            except Exception:
                pass
        _prefetch_cache[session_id] = {
            "predictions": preds,
            "data": data,
            "ts": int(time.time()),
        }
    except Exception as e:
        print(f"  [prefetch] err: {e}", flush=True)


def _prefetch_consume(session_id: str, user_text: str, max_age_s: int = 600) -> str | None:
    """Beim naechsten User-Turn: wenn der vorhergesagte Topic getroffen wurde,
    gib ein-time Hint zurueck. Konsumiert (popt) den Eintrag."""
    cache = _prefetch_cache.get(session_id)
    if not cache:
        return None
    if int(time.time()) - cache.get("ts", 0) > max_age_s:
        _prefetch_cache.pop(session_id, None)
        return None
    low = (user_text or "").lower()
    preds = cache.get("predictions", [])
    data = cache.get("data", {})
    hits = []
    if "recall" in preds and any(w in low for w in ("erinnere", "wisst", "letzte", "neulich", "damals")):
        items = data.get("recall_recent", []) or []
        if items:
            lines = [f"  - {m['summary'][:120]} (vor {m['age_days']}d)" for m in items[:2]]
            hits.append("Recall-Prefetch (vorab geladen):\n" + "\n".join(lines))
    if "week_highlights" in preds and any(w in low for w in ("highlight", "woche", "best", "clips")):
        hits.append(f"Clips-letzte-7d (vorab gezaehlt): {data.get('clip_count_7d', 0)}")
    if "schedule" in preds and any(w in low for w in ("termin", "kalender", "heute", "morgen")):
        sn = data.get("schedule_snap", {})
        if sn:
            nm = sn.get("next_in_min")
            hits.append(f"Schedule-Prefetch: {sn.get('events_next_4h',0)} Events naechste 4h" +
                        (f", naechster in {nm}min" if nm else ""))
    if not hits:
        return None
    _prefetch_cache.pop(session_id, None)
    return ("Hidden Pre-Fetch (intern, nicht vorlesen): die folgenden Daten wurden "
            "im letzten Turn vorausgeladen — nutze sie direkt statt neu zu suchen.\n"
            + "\n".join(hits))


# ===========================================================================
# === Layer 19: Cost-Skalierung — track API usage, enforce per-layer budgets ==
# ===========================================================================
# Approximate USD pricing per million tokens (Claude 4.7 family — Anthropic
# published rates). Cache-read tokens get the heavy discount.
_MODEL_PRICING = {
    "claude-haiku-4-5-20251001":     {"in": 1.00, "out": 5.00, "cache_read": 0.10, "cache_write": 1.25},
    "claude-sonnet-4-6":             {"in": 3.00, "out": 15.00, "cache_read": 0.30, "cache_write": 3.75},
    "claude-opus-4-7":               {"in": 15.00, "out": 75.00, "cache_read": 1.50, "cache_write": 18.75},
}


def _model_price(model: str, key: str) -> float:
    if model in _MODEL_PRICING:
        return _MODEL_PRICING[model].get(key, 0.0)
    # Fallback: Haiku-pricing
    return _MODEL_PRICING["claude-haiku-4-5-20251001"].get(key, 0.0)


def log_api_usage(layer: str, model: str, usage) -> float:
    """Persistiere Token-Verbrauch + USD-Schaetzung. usage = anthropic Usage-Obj.
    Returns geschaetzte USD-Kosten dieses Calls."""
    try:
        plain_in = int(getattr(usage, "input_tokens", 0) or 0)
        out = int(getattr(usage, "output_tokens", 0) or 0)
        cache_read = int(getattr(usage, "cache_read_input_tokens", 0) or 0)
        cache_write = int(getattr(usage, "cache_creation_input_tokens", 0) or 0)
        cost = (
            plain_in * _model_price(model, "in") +
            out * _model_price(model, "out") +
            cache_read * _model_price(model, "cache_read") +
            cache_write * _model_price(model, "cache_write")
        ) / 1_000_000.0
        with _db_lock:
            _db.execute(
                "INSERT INTO cost_log(ts, layer, model, input_tokens, output_tokens, "
                "cache_read_tokens, cache_write_tokens, est_usd) VALUES(?,?,?,?,?,?,?,?)",
                (int(time.time()), layer[:32], (model or "")[:64],
                 plain_in, out, cache_read, cache_write, cost),
            )
        return cost
    except Exception as e:
        print(f"[cost] log err: {e}", flush=True)
        return 0.0


def cost_summary(window_h: int = 24) -> dict:
    """Aggregiert Kosten/Tokens nach Layer im Zeitfenster. Default 24h."""
    cutoff = int(time.time()) - window_h * 3600
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT layer, SUM(input_tokens), SUM(output_tokens), "
                "SUM(cache_read_tokens), SUM(cache_write_tokens), SUM(est_usd), COUNT(*) "
                "FROM cost_log WHERE ts >= ? GROUP BY layer ORDER BY SUM(est_usd) DESC",
                (cutoff,),
            ).fetchall()
            total = _db.execute(
                "SELECT SUM(est_usd), COUNT(*) FROM cost_log WHERE ts >= ?",
                (cutoff,),
            ).fetchone()
    except Exception:
        return {"total_usd": 0.0, "n_calls": 0, "by_layer": []}
    by_layer = [{"layer": r[0], "input": r[1] or 0, "output": r[2] or 0,
                  "cache_read": r[3] or 0, "cache_write": r[4] or 0,
                  "usd": round(r[5] or 0.0, 4), "calls": r[6] or 0}
                 for r in rows]
    return {
        "window_h": window_h,
        "total_usd": round(total[0] or 0.0, 4),
        "n_calls": total[1] or 0,
        "by_layer": by_layer,
    }


def is_layer_budget_exceeded(layer: str) -> tuple[bool, str]:
    """Check ob Daily-Budget fuer einen optionalen Layer (judge/counterfactual/
    vision) ueberschritten ist. Returns (exceeded, reason)."""
    cutoff_day = int(time.time()) - 86400
    daily_budget = tunable_get("cost_daily_budget_usd", 5.0)
    layer_caps = {
        "judge":          tunable_get("cost_layer_cap_judge",          1.0),
        "counterfactual": tunable_get("cost_layer_cap_counterfactual", 1.0),
        "vision":         tunable_get("cost_layer_cap_vision",         1.5),
        "planner":        tunable_get("cost_layer_cap_planner",        2.0),
    }
    try:
        with _db_lock:
            total = _db.execute(
                "SELECT SUM(est_usd) FROM cost_log WHERE ts >= ?",
                (cutoff_day,),
            ).fetchone()[0] or 0.0
            layer_total = _db.execute(
                "SELECT SUM(est_usd) FROM cost_log WHERE layer=? AND ts >= ?",
                (layer, cutoff_day),
            ).fetchone()[0] or 0.0
    except Exception:
        return (False, "")
    if total >= daily_budget:
        return (True, f"daily total {total:.2f} >= budget {daily_budget:.2f}")
    cap = layer_caps.get(layer, 1.0)
    if layer_total >= cap:
        return (True, f"{layer} layer total {layer_total:.2f} >= cap {cap:.2f}")
    return (False, f"{layer}: ${layer_total:.3f}/{cap:.2f} daily")


# ===========================================================================
# === Layer 16: Decay-Forgetting — stale memory -> archived_memory ===
# ===========================================================================
def archive_stale_memory(window_days: int = 90, max_per_run: int = 200) -> dict:
    """Bewegt stale Eintraege aus flagged_moments + session_state +
    murdock-lessons.md ins archived_memory-Table. Nicht geloescht — restorebar."""
    now = int(time.time())
    cutoff_age = now - window_days * 86400
    stats = {"moments": 0, "state": 0, "lessons": 0}
    # 1) flagged_moments: alt + niedrige Intensitaet + nicht recently recalled
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT id, ts, source, summary, topic, intensity, recalled_at "
                "FROM flagged_moments WHERE ts < ? AND intensity < 8 "
                "AND (recalled_at IS NULL OR recalled_at < ?) "
                "ORDER BY ts ASC LIMIT ?",
                (cutoff_age, cutoff_age, max_per_run),
            ).fetchall()
        for mid, mts, src, summ, topic, intens, rec in rows:
            data = json.dumps({"source": src, "summary": summ, "topic": topic,
                                "intensity": intens, "original_ts": mts,
                                "recalled_at": rec}, ensure_ascii=False)
            try:
                with _db_lock:
                    _db.execute(
                        "INSERT INTO archived_memory(ts_archived, kind, original_ref, "
                        "summary, data_json, last_active_ts) VALUES(?,?,?,?,?,?)",
                        (now, "moment", f"flagged_moments:{mid}", summ[:300], data, mts),
                    )
                    _db.execute("DELETE FROM flagged_moments WHERE id=?", (mid,))
                stats["moments"] += 1
            except Exception as e:
                print(f"[archive] moment err: {e}", flush=True)
    except Exception as e:
        print(f"[archive] moments query err: {e}", flush=True)
    # 2) session_state: alt + nicht erneuert
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT key, value, updated_at FROM session_state "
                "WHERE updated_at < ? LIMIT ?",
                (cutoff_age, max_per_run),
            ).fetchall()
        for k, v, ua in rows:
            data = json.dumps({"key": k, "value": v, "updated_at": ua}, ensure_ascii=False)
            try:
                with _db_lock:
                    _db.execute(
                        "INSERT INTO archived_memory(ts_archived, kind, original_ref, "
                        "summary, data_json, last_active_ts) VALUES(?,?,?,?,?,?)",
                        (now, "state", f"session_state:{k}",
                         f"{k} = {(v or '')[:200]}", data, ua),
                    )
                    _db.execute("DELETE FROM session_state WHERE key=?", (k,))
                stats["state"] += 1
            except Exception as e:
                print(f"[archive] state err: {e}", flush=True)
    except Exception as e:
        print(f"[archive] state query err: {e}", flush=True)
    # 3) Murdock-Lessons: parse, filter old + low-conf, archive + rewrite
    try:
        path = _murdock_lessons_path()
        if path and os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                lines = f.read().split("\n")
            kept = []
            archive_count = 0
            for line in lines:
                m = re.match(r"^- (\d{4}-\d{2}-\d{2})\s*\|\s*conf=(\d+)\s*\|\s*(.*)$", line)
                if not m:
                    kept.append(line)
                    continue
                try:
                    lts = time.mktime(time.strptime(m.group(1), "%Y-%m-%d"))
                except Exception:
                    kept.append(line)
                    continue
                conf = int(m.group(2))
                body = m.group(3).strip()
                # decay-effective conf
                age_days = max(0, (now - lts) / 86400)
                eff_conf = conf * (0.5 ** (age_days / 60.0))  # 60-day half-life
                if age_days > window_days and eff_conf < 2.0:
                    data = json.dumps({"date": m.group(1), "conf": conf,
                                        "body": body, "eff_conf": round(eff_conf, 2)},
                                       ensure_ascii=False)
                    try:
                        with _db_lock:
                            _db.execute(
                                "INSERT INTO archived_memory(ts_archived, kind, "
                                "original_ref, summary, data_json, last_active_ts) "
                                "VALUES(?,?,?,?,?,?)",
                                (now, "lesson", "murdock-lessons.md",
                                 body[:240], data, int(lts)),
                            )
                        archive_count += 1
                    except Exception:
                        pass
                else:
                    kept.append(line)
            if archive_count > 0:
                with open(path, "w", encoding="utf-8") as f:
                    f.write("\n".join(kept) + "\n")
                stats["lessons"] = archive_count
    except Exception as e:
        print(f"[archive] lessons err: {e}", flush=True)
    return stats


def restore_archived_memory(archive_id: int) -> str:
    """Bringt eine archivierte Memory zurueck in das ursprungstable."""
    try:
        with _db_lock:
            row = _db.execute(
                "SELECT kind, original_ref, summary, data_json FROM archived_memory "
                "WHERE id=? AND restored_at=0",
                (archive_id,),
            ).fetchone()
    except Exception as e:
        return f"DB err: {e}"
    if not row:
        return f"Archive-Eintrag {archive_id} nicht gefunden oder bereits restored."
    kind, ref, summary, data_json = row
    try:
        data = json.loads(data_json)
    except Exception:
        return "Datei korrupt — kann nicht restoren."
    now = int(time.time())
    try:
        if kind == "moment":
            with _db_lock:
                _db.execute(
                    "INSERT INTO flagged_moments(ts, source, summary, topic, intensity, "
                    "recalled_at) VALUES(?,?,?,?,?,?)",
                    (now, data.get("source", "restored")[:32],
                     data.get("summary", summary)[:300],
                     data.get("topic", "")[:80],
                     int(data.get("intensity", 5)), now),
                )
        elif kind == "state":
            with _db_lock:
                _db.execute(
                    "INSERT INTO session_state(key, value, updated_at) "
                    "VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET "
                    "value=excluded.value, updated_at=excluded.updated_at",
                    (data.get("key", "restored"), data.get("value", ""), now),
                )
        elif kind == "lesson":
            murdock_learn(data.get("body", summary),
                           confidence=max(1, int(data.get("conf", 3))))
        with _db_lock:
            _db.execute(
                "UPDATE archived_memory SET restored_at=? WHERE id=?",
                (now, archive_id),
            )
        return f"Restored ({kind}): {summary[:100]}"
    except Exception as e:
        return f"Restore err: {e}"


async def _decay_forgetting_loop():
    """Wochentlich (Sonntag 04:00): archivier stale memory."""
    while True:
        try:
            now = time.localtime()
            if now.tm_wday == 6 and now.tm_hour == 4 and now.tm_min < 5:
                window = int(tunable_get("decay_window_days", 90))
                stats = archive_stale_memory(window_days=window)
                if any(stats.values()):
                    print(f"[decay] archived: {stats}", flush=True)
                await asyncio.sleep(360)  # avoid same-window re-fire
            else:
                await asyncio.sleep(180)
        except asyncio.CancelledError:
            return
        except Exception as e:
            print(f"[decay] err: {e}", flush=True)
            await asyncio.sleep(600)


# ===========================================================================
# === Layer 17: Contradiction Detection — find conflicting lessons ==========
# ===========================================================================
def _parse_lessons_for_check() -> list[dict]:
    """Liest alle Lessons (kein Age-Filter), gibt Liste mit id+text+conf zurueck."""
    path = _murdock_lessons_path()
    if not path or not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.read().split("\n")
    except Exception:
        return []
    out = []
    for i, line in enumerate(lines):
        m = re.match(r"^- (\d{4}-\d{2}-\d{2})\s*\|\s*conf=(\d+)\s*\|\s*(.*)$", line)
        if m:
            out.append({"idx": i, "date": m.group(1),
                         "conf": int(m.group(2)),
                         "body": m.group(3).strip()})
    return out


async def detect_lesson_contradictions(max_pairs: int = 20) -> int:
    """Nimm alle Lessons + ToM-Hypotheses, find Paare mit hoher semantischer
    Aehnlichkeit, frag Haiku ob sie sich widersprechen. Persistiert open
    Widersprueche in lesson_contradictions. Returns Anzahl neuer Eintraege.

    Cost-gated — wenn judge-budget knapp ist, skippe."""
    exceeded, reason = is_layer_budget_exceeded("judge")
    if exceeded:
        print(f"[contradictions] cost-skipped: {reason}", flush=True)
        return 0
    lessons = _parse_lessons_for_check()
    if len(lessons) < 2:
        return 0
    # Embed alle Lessons (cache via embedding)
    for l in lessons:
        l["embed"] = embed_text(l["body"])
    # Build similarity-Paare
    pairs = []
    for i in range(len(lessons)):
        for j in range(i + 1, len(lessons)):
            a, b = lessons[i], lessons[j]
            if not a.get("embed") or not b.get("embed"):
                continue
            s = cosine_sim_bytes(a["embed"], b["embed"])
            if s >= 0.55:  # nur thematisch verwandte Paare betrachten
                pairs.append((s, a, b))
    pairs.sort(key=lambda x: x[0], reverse=True)
    pairs = pairs[:max_pairs]
    if not pairs:
        return 0
    # Filter: ueberspring Paare die bereits in lesson_contradictions vorkommen
    try:
        with _db_lock:
            existing = {(r[0], r[1]) for r in _db.execute(
                "SELECT lesson_a, lesson_b FROM lesson_contradictions"
            ).fetchall()}
    except Exception:
        existing = set()
    new_count = 0
    for sim, a, b in pairs:
        key1 = (a["body"][:200], b["body"][:200])
        key2 = (b["body"][:200], a["body"][:200])
        if key1 in existing or key2 in existing:
            continue
        # Haiku Judge: contradicting?
        try:
            sys_prompt = (
                "Du pruefst zwei Verhaltens-Lessons ueber denselben Nutzer auf "
                "Widerspruch. Antworte AUSSCHLIESSLICH valides JSON:\n"
                '{"contradicts": true|false, "summary": "max 100 chars warum (oder ok)"}'
            )
            resp = await ai.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=120,
                system=sys_prompt,
                messages=[{"role": "user",
                           "content": f"Lesson A (conf={a['conf']}, {a['date']}):\n{a['body']}\n\nLesson B (conf={b['conf']}, {b['date']}):\n{b['body']}"}],
            )
            log_api_usage("contradiction-check", "claude-haiku-4-5-20251001", resp.usage)
            raw = resp.content[0].text.strip()
            i, j = raw.find("{"), raw.rfind("}")
            if i < 0 or j <= i:
                continue
            data = json.loads(raw[i:j+1])
            if not data.get("contradicts"):
                continue
            with _db_lock:
                _db.execute(
                    "INSERT INTO lesson_contradictions(ts, lesson_a, lesson_b, "
                    "similarity, contradiction_summary, status) VALUES(?,?,?,?,?,?)",
                    (int(time.time()), a["body"][:300], b["body"][:300],
                     round(sim, 3), str(data.get("summary", ""))[:200], "open"),
                )
            new_count += 1
            await asyncio.sleep(0.5)
            # Re-check budget pro 5 Calls
            if new_count > 0 and new_count % 5 == 0:
                exceeded, _ = is_layer_budget_exceeded("judge")
                if exceeded:
                    print(f"[contradictions] budget reached mid-loop, stopping", flush=True)
                    break
        except Exception as e:
            print(f"[contradictions] check err: {e}", flush=True)
    if new_count:
        print(f"[contradictions] {new_count} neue Widersprueche gefunden", flush=True)
    return new_count


async def _contradiction_loop():
    """Wochentlich (Sonntag 04:30): contradiction check."""
    while True:
        try:
            now = time.localtime()
            if now.tm_wday == 6 and now.tm_hour == 4 and now.tm_min >= 30 and now.tm_min < 35:
                await detect_lesson_contradictions(max_pairs=20)
                await asyncio.sleep(360)
            else:
                await asyncio.sleep(180)
        except asyncio.CancelledError:
            return
        except Exception as e:
            print(f"[contradictions-loop] err: {e}", flush=True)
            await asyncio.sleep(600)


def resolve_contradiction(contra_id: int, choice: str, note: str = "") -> str:
    """choice: 'a' (lesson A behalten), 'b' (B behalten), 'both' (beide ok),
    'dismiss' (kein Widerspruch). Bei a/b wird der andere unlearn'd."""
    try:
        with _db_lock:
            row = _db.execute(
                "SELECT lesson_a, lesson_b, status FROM lesson_contradictions WHERE id=?",
                (contra_id,),
            ).fetchone()
    except Exception as e:
        return f"DB err: {e}"
    if not row:
        return f"Contradiction {contra_id} nicht gefunden."
    a, b, status = row
    if status != "open":
        return f"Contradiction {contra_id} ist bereits '{status}'."
    new_status = "dismissed"
    if choice == "a":
        murdock_unlearn(b[:60])
        new_status = "resolved_a"
    elif choice == "b":
        murdock_unlearn(a[:60])
        new_status = "resolved_b"
    elif choice == "both":
        new_status = "keep_both"
    try:
        with _db_lock:
            _db.execute(
                "UPDATE lesson_contradictions SET status=?, resolved_at=?, resolution_note=? "
                "WHERE id=?",
                (new_status, int(time.time()), note[:200], contra_id),
            )
    except Exception as e:
        return f"Update err: {e}"
    return f"Contradiction {contra_id} -> {new_status}."


# ===========================================================================
# === Layer 18: Confidence Decay — old lessons lose weight over time ========
# ===========================================================================
def lesson_effective_confidence(stored_conf: int, lesson_date_str: str) -> float:
    """conf * 0.5^(age_days / half_life). Half-life ueber tunable steuerbar."""
    try:
        lts = time.mktime(time.strptime(lesson_date_str, "%Y-%m-%d"))
    except Exception:
        return float(stored_conf)
    age_days = max(0.0, (time.time() - lts) / 86400.0)
    half_life = tunable_get("lesson_decay_half_life_days", 60.0)
    return float(stored_conf) * (0.5 ** (age_days / half_life))


def read_murdock_lessons_decayed(min_eff_conf: float = 1.5,
                                  max_age_days: int = 365) -> str:
    """Variante von read_murdock_lessons: filtert nach DECAYED confidence statt
    nur nach Alter. Lessons mit eff_conf < min_eff_conf werden ausgeblendet
    (aber nicht geloescht — Decay-Forgetting macht das spaeter)."""
    path = _murdock_lessons_path()
    if not path or not os.path.exists(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except Exception:
        return ""
    cutoff = time.time() - max_age_days * 86400
    kept = []
    for line in lines:
        line = line.rstrip()
        m = re.match(r"^- (\d{4}-\d{2}-\d{2})\s*\|\s*conf=(\d+)\s*\|\s*(.*)$", line)
        if not m:
            if line.startswith("#") or not line.strip():
                kept.append(line)
            continue
        try:
            lts = time.mktime(time.strptime(m.group(1), "%Y-%m-%d"))
        except Exception:
            kept.append(line)
            continue
        if lts < cutoff:
            continue
        conf = int(m.group(2))
        eff = lesson_effective_confidence(conf, m.group(1))
        if eff >= min_eff_conf:
            # Append decayed marker for prompt-clarity
            body = m.group(3)
            kept.append(f"- {m.group(1)} | conf={conf} eff={eff:.1f} | {body}")
    return "\n".join(kept)


def tom_decayed_confidence(stored_conf: int, updated_at: int) -> float:
    """ToM-State decay: 0.5^(age_days/14) — kuerzere Half-Life weil ToM
    schneller veraltet als Lessons (Sekunden-/Stunden-Zustand vs Verhaltensregel)."""
    age_days = max(0.0, (time.time() - updated_at) / 86400.0)
    half_life = tunable_get("tom_decay_half_life_days", 14.0)
    return float(stored_conf) * (0.5 ** (age_days / half_life))


# ===========================================================================
# === Layer 20: Multi-Hypothesis ToM — competing hypotheses pro Schluessel ==
# ===========================================================================
def tom_set_with_alternatives(key: str, value: str, confidence: int, evidence: str = ""):
    """Wie tom_set, aber: wenn aktueller primary != new value, demote primary in
    alternatives statt zu ueberschreiben. So bleiben konkurrierende Hypothesen
    erhalten und Broker kann auf #2 ausweichen."""
    if key not in _TOM_KEYS:
        return
    confidence = max(1, min(10, int(confidence)))
    try:
        with _db_lock:
            cur = _db.execute(
                "SELECT value, confidence, updated_at, evidence FROM tom_state WHERE key=?",
                (key,),
            ).fetchone()
    except Exception:
        cur = None
    now = int(time.time())
    if cur and cur[0] != value:
        # Demote alt-primary in alternatives (nur wenn nicht alt+schwach)
        old_value, old_conf, old_ts, old_ev = cur
        old_eff = tom_decayed_confidence(int(old_conf), int(old_ts))
        if old_eff >= 3.0:
            try:
                with _db_lock:
                    _db.execute(
                        "INSERT INTO tom_alternatives(key, value, confidence, updated_at, "
                        "evidence, demoted_from_primary) VALUES(?,?,?,?,?,1)",
                        (key, old_value, int(old_conf), int(old_ts), old_ev or ""),
                    )
                    # Cap auf 5 Alternativen pro Key
                    _db.execute(
                        "DELETE FROM tom_alternatives WHERE key=? AND id NOT IN "
                        "(SELECT id FROM tom_alternatives WHERE key=? "
                        "ORDER BY confidence DESC, updated_at DESC LIMIT 5)",
                        (key, key),
                    )
            except Exception as e:
                print(f"[tom-alt] demote err: {e}", flush=True)
    # Set primary
    tom_set(key, value, confidence, evidence)


def tom_get_alternatives(key: str) -> list[dict]:
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT id, value, confidence, updated_at, evidence "
                "FROM tom_alternatives WHERE key=? "
                "ORDER BY confidence DESC, updated_at DESC LIMIT 3",
                (key,),
            ).fetchall()
    except Exception:
        return []
    out = []
    for aid, v, c, ts, ev in rows:
        eff = tom_decayed_confidence(int(c), int(ts))
        out.append({"id": aid, "value": v, "confidence": int(c),
                     "eff_confidence": round(eff, 2),
                     "updated_at": int(ts), "evidence": ev or ""})
    return out


def tom_promote_alternative(key: str, alt_id: int) -> str:
    """Tauscht primary mit einer Alternative. Wird vom Broker getriggert wenn
    Judge wiederholt 'intrusive' signalisiert obwohl ToM-primary etwas anderes sagt."""
    try:
        with _db_lock:
            alt = _db.execute(
                "SELECT value, confidence, evidence FROM tom_alternatives "
                "WHERE id=? AND key=?",
                (alt_id, key),
            ).fetchone()
        if not alt:
            return f"Alt {alt_id} nicht gefunden fuer key {key}."
        a_val, a_conf, a_ev = alt
        cur = tom_get_all().get(key)
        if cur:
            # Move primary -> alternative
            with _db_lock:
                _db.execute(
                    "INSERT INTO tom_alternatives(key, value, confidence, updated_at, "
                    "evidence, demoted_from_primary) VALUES(?,?,?,?,?,1)",
                    (key, cur["value"], cur["confidence"], cur["updated_at"],
                     cur["evidence"]),
                )
        tom_set(key, a_val, int(a_conf), f"promoted_from_alt: {a_ev[:80]}")
        with _db_lock:
            _db.execute("DELETE FROM tom_alternatives WHERE id=?", (alt_id,))
        return f"ToM[{key}] -> '{a_val}' (von Alt promoted)."
    except Exception as e:
        return f"Promote err: {e}"


def broker_consider_alternatives(key: str, cr: dict) -> dict | None:
    """Heuristik: wenn Judge-Avg intrusive sehr hoch ist (>=4.0) und der primary
    ToM-Wert eine 'soft'-Aktion getriggert haben koennte (z.B. flow_state=high
    -> Curiosity aus), check ob es eine Alternative mit anderem Wert gibt, die
    wir fuer naechste Antwort versuchen sollten. Returns alt-dict oder None."""
    alts = tom_get_alternatives(key)
    if not alts or cr.get("n", 0) < 3:
        return None
    if cr.get("intrusive", 0) >= 4.0 or cr.get("helpful", 5.0) <= 2.5:
        # Pick top alt with different value
        cur = tom_get_all().get(key)
        cur_val = cur["value"] if cur else ""
        for a in alts:
            if a["value"] != cur_val and a["eff_confidence"] >= 3.0:
                return a
    return None


# ===========================================================================
# === Layer 21: Autonomous Pattern Mining — emergent patterns als Vorschlag ==
# ===========================================================================
def _pattern_signature(ptype: str, data: dict) -> str:
    """Identitaet eines Musters, unabhaengig von der gezaehlten Haeufigkeit."""
    if ptype == "sequence":
        return f"seq:{data.get('from')}->{data.get('to')}"
    if ptype == "temporal":
        return (f"tmp:{data.get('action')}:{data.get('weekday')}:"
                f"{data.get('hour_bucket')}")
    return f"{ptype}:{sorted(data.items())}"


def _known_pattern_signatures() -> set:
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT pattern_type, pattern_data_json FROM pattern_suggestions "
                "WHERE status IN ('open','accepted','realized')"
            ).fetchall()
    except Exception:
        return set()
    out = set()
    for ptype, dj in rows:
        try:
            out.add(_pattern_signature(ptype, json.loads(dj or "{}")))
        except Exception:
            continue
    return out


def dedupe_pattern_suggestions() -> int:
    """Raeumt aeltere Kopien desselben Musters weg, das juengste bleibt offen."""
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT id, pattern_type, pattern_data_json, score FROM "
                "pattern_suggestions WHERE status='open' ORDER BY score DESC, ts DESC"
            ).fetchall()
    except Exception:
        return 0
    seen, drop = set(), []
    for pid, ptype, dj, score in rows:
        try:
            sig = _pattern_signature(ptype, json.loads(dj or "{}"))
        except Exception:
            continue
        if sig in seen:
            drop.append(pid)
        else:
            seen.add(sig)
    if not drop:
        return 0
    try:
        with _db_lock:
            _db.executemany(
                "UPDATE pattern_suggestions SET status='superseded' WHERE id=?",
                [(pid,) for pid in drop],
            )
    except Exception:
        return 0
    print(f"[pattern] {len(drop)} doppelte Muster zusammengefasst", flush=True)
    return len(drop)


def mine_patterns(window_days: int = 21) -> int:
    """Sucht: (a) temporale Patterns (gleiche Action gleicher Wochentag/Stunde,
    >=3 Wochen), (b) sequenzielle (A->B innerhalb 30min, >=4x), (c) Topic-Mood-
    Correlation. Schreibt neue Findings in pattern_suggestions (status='open').
    Returns Anzahl neuer Eintraege. Skippt bereits gefundene."""
    cutoff = int(time.time()) - window_days * 86400
    try:
        with _db_lock:
            actions = _db.execute(
                "SELECT ts, action_type, payload FROM action_log WHERE ts >= ? "
                "ORDER BY ts ASC",
                (cutoff,),
            ).fetchall()
            existing_summaries = set(r[0] for r in _db.execute(
                "SELECT summary FROM pattern_suggestions WHERE status='open' "
                "OR ts >= ?", (cutoff,)
            ).fetchall())
    except Exception:
        return 0
    if len(actions) < 8:
        return 0
    now = int(time.time())
    new_count = 0
    known_sigs = _known_pattern_signatures()
    # (a) Temporale Patterns: (action_type, weekday, hour_bucket) groupings
    from collections import defaultdict
    temporal = defaultdict(list)
    for ts, at, p in actions:
        tm = time.localtime(ts)
        bucket = (at, tm.tm_wday, tm.tm_hour // 2 * 2)
        temporal[bucket].append(ts)
    for (at, wday, hh), tss in temporal.items():
        if len(tss) < 3:
            continue
        # Spread ueber mind. 14 Tage
        span = (tss[-1] - tss[0]) / 86400.0
        if span < 14:
            continue
        wd_name = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"][wday]
        summ = f"Du machst '{at}' regelmaessig {wd_name} um {hh}-{hh+2}h ({len(tss)}x in {window_days}d)"
        sig = _pattern_signature("temporal", {"action": at, "weekday": wday,
                                                "hour_bucket": hh})
        if summ in existing_summaries or sig in known_sigs:
            continue
        known_sigs.add(sig)
        try:
            with _db_lock:
                _db.execute(
                    "INSERT INTO pattern_suggestions(ts, pattern_type, pattern_data_json, "
                    "summary, score, status) VALUES(?,?,?,?,?,?)",
                    (now, "temporal", json.dumps({
                        "action": at, "weekday": wday, "hour_bucket": hh,
                        "count": len(tss), "span_days": round(span, 1)}),
                     summ, len(tss) / max(1, window_days / 7.0), "open"),
                )
            new_count += 1
            existing_summaries.add(summ)
        except Exception:
            pass
    # (b) Sequenzielle Patterns: aufeinander folgende Actions
    seq_counts = defaultdict(int)
    for i in range(len(actions) - 1):
        t1, a1, _ = actions[i]
        t2, a2, _ = actions[i + 1]
        if t2 - t1 > 30 * 60:
            continue
        if a1 == a2:
            continue
        seq_counts[(a1, a2)] += 1
    for (a1, a2), n in seq_counts.items():
        if n < 4:
            continue
        summ = f"Nach '{a1}' folgt oft '{a2}' (innerhalb 30min, {n}x)"
        sig = _pattern_signature("sequence", {"from": a1, "to": a2})
        if summ in existing_summaries or sig in known_sigs:
            continue
        known_sigs.add(sig)
        try:
            with _db_lock:
                _db.execute(
                    "INSERT INTO pattern_suggestions(ts, pattern_type, pattern_data_json, "
                    "summary, score, status) VALUES(?,?,?,?,?,?)",
                    (now, "sequence", json.dumps({"from": a1, "to": a2, "count": n}),
                     summ, float(n), "open"),
                )
            new_count += 1
            existing_summaries.add(summ)
        except Exception:
            pass
    return new_count


def list_pattern_suggestions(status: str = "open", limit: int = 10) -> list[dict]:
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT id, ts, pattern_type, summary, score FROM pattern_suggestions "
                "WHERE status=? ORDER BY score DESC, ts DESC LIMIT ?",
                (status, limit),
            ).fetchall()
    except Exception:
        return []
    return [{"id": r[0], "ts": r[1], "pattern_type": r[2],
              "summary": r[3], "score": round(r[4], 2)} for r in rows]


def pattern_set_status(pid: int, status: str) -> str:
    try:
        with _db_lock:
            _db.execute(
                "UPDATE pattern_suggestions SET status=? WHERE id=?",
                (status, pid),
            )
        return f"Pattern {pid} -> {status}"
    except Exception as e:
        return f"err: {e}"


async def _pattern_mining_loop():
    """Stuendlich. Findet neue Patterns, ueberraschend wertige werden via
    flag_moment(source='pattern_mined') der Salience zugefuehrt."""
    await asyncio.sleep(60)  # Initial delay
    while True:
        try:
            n = await asyncio.get_running_loop().run_in_executor(
                None, mine_patterns, 21
            )
            if n > 0:
                print(f"[pattern-mining] {n} neue Patterns gefunden", flush=True)
        except asyncio.CancelledError:
            return
        except Exception as e:
            print(f"[pattern-mining] err: {e}", flush=True)
        await asyncio.sleep(3600)


# ===========================================================================
# === Layer 22: Self-Experimenting — A/B test eigener Parameter ============
# ===========================================================================
_EXPERIMENT_KNOWN_PARAMS = {
    "max_length_chars": [180, 320],          # short vs medium
    "voice_style":      ["neutral", "warm_soft"],
    "allow_curiosity":  [False, True],
}


def _experiment_should_start() -> tuple[str, str] | None:
    """Pruefe: gibt es eine Category in critique_log die ueber 5d unter Schwelle
    ist? Returns (category, param_name) oder None."""
    cutoff = int(time.time()) - 5 * 86400
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT rating_helpful, rating_intrusive, rating_repetitive, rating_tone "
                "FROM critique_log WHERE ts >= ?", (cutoff,)
            ).fetchall()
            running = _db.execute(
                "SELECT COUNT(*) FROM experiments WHERE status='running'"
            ).fetchone()[0]
    except Exception:
        return None
    if running > 0:
        return None  # eines zur Zeit reicht
    if len(rows) < 15:
        return None
    n = len(rows)
    avg = {
        "helpful":    sum(r[0] or 3 for r in rows) / n,
        "intrusive":  sum(r[1] or 3 for r in rows) / n,
        "repetitive": sum(r[2] or 3 for r in rows) / n,
        "tone":       sum(r[3] or 3 for r in rows) / n,
    }
    # Pick worst category — erste Kandidatin die nicht auf Cooldown ist
    candidates = []
    if avg["intrusive"] >= 3.5:
        candidates.append(("intrusive", "max_length_chars"))
    if avg["repetitive"] >= 3.5:
        candidates.append(("repetitive", "max_length_chars"))
    if avg["helpful"] <= 2.7:
        candidates.append(("helpful", "voice_style"))
    if avg["tone"] <= 2.7:
        candidates.append(("tone", "voice_style"))
    for cat, pname in candidates:
        if not _experiment_param_on_cooldown(pname):
            return (cat, pname)
    return None


def _experiment_param_on_cooldown(param_name: str, days: int = 21) -> bool:
    """True wenn die letzten beiden abgeschlossenen Experimente zu diesem Parameter
    dasselbe Ergebnis hatten und das juengste juenger als `days` ist. Ohne diese
    Bremse laeuft dieselbe A/B-Frage endlos weiter (siehe voice_style, 35x)."""
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT winner, ended_at FROM experiments WHERE param_name=? "
                "AND status='done' ORDER BY ended_at DESC LIMIT 2",
                (param_name,),
            ).fetchall()
    except Exception:
        return False
    if len(rows) < 2:
        return False
    if rows[0][0] != rows[1][0]:
        return False
    age_d = (time.time() - (rows[0][1] or 0)) / 86400.0
    return age_d < days


def experiment_start(category: str, param_name: str) -> int | None:
    """Erzeugt neues Experiment. variant_a = aktueller Wert, variant_b = anderer."""
    if param_name not in _EXPERIMENT_KNOWN_PARAMS:
        return None
    options = _EXPERIMENT_KNOWN_PARAMS[param_name]
    # variant_a ist der amtierende Default (gelernter Sieger, sonst options[0]),
    # variant_b der Herausforderer. So verteidigt der Champion statt dass immer
    # dasselbe Paar getestet wird.
    champion = learned_param_get(f"exp_param_{param_name}", options[0])
    if champion not in options:
        champion = options[0]
    challengers = [o for o in options if o != champion]
    if not challengers:
        return None
    a = champion
    b = challengers[0]
    try:
        with _db_lock:
            cur = _db.execute(
                "INSERT INTO experiments(started_at, category, param_name, variant_a, variant_b, status) "
                "VALUES(?,?,?,?,?,?)",
                (int(time.time()), category, param_name, json.dumps(a), json.dumps(b), "running"),
            )
            return cur.lastrowid
    except Exception as e:
        print(f"[experiment] start err: {e}", flush=True)
        return None


def experiment_active() -> dict | None:
    try:
        with _db_lock:
            row = _db.execute(
                "SELECT id, category, param_name, variant_a, variant_b, n_a, n_b, "
                "score_a, score_b FROM experiments WHERE status='running' "
                "ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
    except Exception:
        return None
    if not row:
        return None
    return {"id": row[0], "category": row[1], "param_name": row[2],
             "variant_a": json.loads(row[3]), "variant_b": json.loads(row[4]),
             "n_a": row[5], "n_b": row[6], "score_a": row[7], "score_b": row[8]}


def _decision_set_param(decision: dict, pname: str, variant) -> None:
    """Schreibt einen Experiment-/Lern-Parameter in die Broker-Decision."""
    if pname == "max_length_chars":
        decision["max_length_chars"] = min(decision.get("max_length_chars", 400),
                                            int(variant))
    elif pname == "voice_style":
        decision["voice_style"] = str(variant)
    elif pname == "allow_curiosity":
        decision["allow_curiosity"] = bool(variant)


def apply_learned_params(decision: dict) -> list[str]:
    """Setzt die aus abgeschlossenen Experimenten gelernten Defaults. Laeuft bei
    jeder Decision — vorher landeten Sieger nirgends und blieben wirkungslos."""
    applied = []
    for pname in _EXPERIMENT_KNOWN_PARAMS:
        val = learned_param_get(f"exp_param_{pname}", None)
        if val is None:
            continue
        try:
            _decision_set_param(decision, pname, val)
            applied.append(f"{pname}={val}")
        except Exception:
            continue
    return applied


def experiment_apply(decision: dict) -> str:
    """Wird vom Broker aufgerufen. Setzt erst die gelernten Defaults, dann — wenn
    ein Experiment laeuft — die zu testende Variante darueber. Returns 'a'/'b'/''
    je nachdem was gewaehlt wurde (fuer spaeteres tracking via judge)."""
    learned = apply_learned_params(decision)
    if learned:
        decision.setdefault("reasoning", []).append(
            "learned[" + ", ".join(learned) + "]")
    exp = experiment_active()
    if not exp:
        return ""
    # Alterniere variants
    use_a = (exp["n_a"] + exp["n_b"]) % 2 == 0
    variant = exp["variant_a"] if use_a else exp["variant_b"]
    pname = exp["param_name"]
    _decision_set_param(decision, pname, variant)
    decision.setdefault("_extras", {})["experiment"] = {"id": exp["id"],
                                                          "variant": "a" if use_a else "b"}
    decision["reasoning"].append(
        f"experiment[{exp['id']} {pname}] variant_{'a' if use_a else 'b'}={variant}"
    )
    return "a" if use_a else "b"


def experiment_record_outcome(exp_id: int, variant: str, score: float):
    """Nach Judge-Critique: dem laufenden Experiment den Score zuordnen."""
    if not exp_id or variant not in ("a", "b"):
        return
    try:
        with _db_lock:
            row = _db.execute(
                "SELECT n_a, n_b, score_a, score_b, category FROM experiments "
                "WHERE id=? AND status='running'", (exp_id,)
            ).fetchone()
            if not row:
                return
            n_a, n_b, s_a, s_b, cat = row
            if variant == "a":
                n_a = (n_a or 0) + 1
                s_a = ((s_a or 0) * (n_a - 1) + score) / n_a
            else:
                n_b = (n_b or 0) + 1
                s_b = ((s_b or 0) * (n_b - 1) + score) / n_b
            _db.execute(
                "UPDATE experiments SET n_a=?, n_b=?, score_a=?, score_b=? WHERE id=?",
                (n_a, n_b, s_a, s_b, exp_id),
            )
            # Conclude wenn beide Varianten >= 10 Samples
            if n_a >= 10 and n_b >= 10:
                # Higher is better for helpful/tone, lower better for intrusive/repetitive
                lower_is_better = cat in ("intrusive", "repetitive")
                margin = abs((s_a or 0.0) - (s_b or 0.0))
                min_margin = tunable_get("experiment_min_margin", 0.3)
                if margin < min_margin:
                    # Unterschied im Rauschen — kein Sieger, sonst flippt der
                    # Default bei jedem Durchlauf hin und her.
                    winner = "tie"
                else:
                    winner = "b" if ((s_b < s_a) == lower_is_better) else "a"
                summary = (f"a={s_a:.2f} (n={n_a}) vs b={s_b:.2f} (n={n_b}); "
                           f"winner={winner} (margin={margin:.2f}, "
                           f"{cat}={'lower' if lower_is_better else 'higher'} better)")
                _db.execute(
                    "UPDATE experiments SET status='done', ended_at=?, winner=?, summary=? "
                    "WHERE id=?",
                    (int(time.time()), winner, summary[:300], exp_id),
                )
                # Sieger persistieren — als learned_param (jeder Typ), zusaetzlich
                # als tunable wenn numerisch (alte Leser).
                exp_row = _db.execute(
                    "SELECT param_name, variant_a, variant_b FROM experiments WHERE id=?",
                    (exp_id,)
                ).fetchone()
                if exp_row and winner in ("a", "b"):
                    pname, va_json, vb_json = exp_row
                    try:
                        win_value = json.loads(va_json if winner == "a" else vb_json)
                        learned_param_set(
                            f"exp_param_{pname}", win_value,
                            f"experiment {exp_id}: {summary[:120]}")
                        if isinstance(win_value, (int, float)) and not isinstance(win_value, bool):
                            tunable_set(f"exp_param_{pname}", float(win_value),
                                         f"experiment {exp_id} winner")
                    except Exception as e:
                        print(f"[experiment] persist err: {e}", flush=True)
                print(f"[experiment] {exp_id} concluded: {summary}", flush=True)
    except Exception as e:
        print(f"[experiment] outcome err: {e}", flush=True)


async def _experiment_loop():
    """6h-Tick: Pruefe ob neues Experiment starten sollte."""
    while True:
        try:
            res = _experiment_should_start()
            if res:
                cat, pname = res
                exp_id = experiment_start(cat, pname)
                if exp_id:
                    print(f"[experiment] started #{exp_id} on {cat}/{pname}", flush=True)
        except asyncio.CancelledError:
            return
        except Exception as e:
            print(f"[experiment-loop] err: {e}", flush=True)
        await asyncio.sleep(6 * 3600)


# ===========================================================================
# === Layer 23: Goal-Driven Daily Agenda — proaktiv beim ersten Kontakt ======
# ===========================================================================
def _agenda_already_today() -> bool:
    today_key = "agenda_spoken_" + time.strftime("%Y-%m-%d")
    return state_get(today_key) is not None


def _mark_agenda_done():
    today_key = "agenda_spoken_" + time.strftime("%Y-%m-%d")
    state_set(today_key, "1")


def build_daily_agenda() -> str:
    """Aggregiert: aktive Goals + Calendar-Events + offene Followups + offene
    Contradictions + recent flagged_moments + ToM-Snapshot. Returns dict-as-prompt
    fuer den ersten LLM-Call des Tages, OR empty string wenn nichts substantielles."""
    lines = []
    # Goals
    try:
        with _db_lock:
            gs = _db.execute(
                "SELECT name, description, target_metric FROM goals "
                "WHERE paused=0 LIMIT 4"
            ).fetchall()
        if gs:
            lines.append("Aktive Goals:")
            for n, d, t in gs:
                lines.append(f"  - {n}: {(d or '')[:80]} (target: {(t or '?')[:40]})")
    except Exception:
        pass
    # Followups
    try:
        fs = followup_open(limit=3, max_age_days=30)
        if fs:
            lines.append("Offene Followups:")
            for fid, ts, q, c in fs:
                age = max(0, int((time.time() - ts) / 86400))
                lines.append(f"  - [{fid}] (vor {age}d) {q[:100]}")
    except Exception:
        pass
    # Calendar
    sig = _external_signals_collect()
    cn = sig.get("calendar_events_next_4h", 0)
    nm = sig.get("calendar_next_event_minutes")
    if cn > 0:
        lines.append(f"Kalender: {cn} Termin(e) naechste 4h" +
                     (f", naechster in {nm}min" if nm else ""))
    # Contradictions
    try:
        with _db_lock:
            cn_contra = _db.execute(
                "SELECT COUNT(*) FROM lesson_contradictions WHERE status='open'"
            ).fetchone()[0]
        if cn_contra > 0:
            lines.append(f"Offene Widersprueche in meinen Annahmen: {cn_contra} (sag 'pruef Widersprueche' fuer Liste)")
    except Exception:
        pass
    # Pattern-Suggestions
    pats = list_pattern_suggestions(status="open", limit=2)
    if pats:
        lines.append("Neue Pattern-Beobachtungen:")
        for p in pats:
            lines.append(f"  - {p['summary']}")
    # Recent salient moments (1)
    try:
        recent = query_salient(query="", limit=1, max_age_days=3, min_score=3.0)
        if recent:
            lines.append(f"Frisch im Kopf: {recent[0]['summary'][:120]}")
    except Exception:
        pass
    if not lines:
        return ""
    return "\n".join(lines)


def maybe_inject_daily_agenda(session_id: str) -> str | None:
    """Bei erster substantieller Message des Tages und idle > 6h seit letzter
    User-Msg: gib einen Hidden-Hint mit der Agenda fuer den naechsten LLM-Call.
    Murdock spricht sie dann mit ein."""
    if _agenda_already_today():
        return None
    sig = _external_signals_collect()
    idle = sig.get("minutes_since_last_msg")
    if idle is not None and idle < 360:  # weniger als 6h idle: noch keine 'neue Tag'-Schwelle
        return None
    agenda = build_daily_agenda()
    if not agenda:
        _mark_agenda_done()  # nichts substantielles, trotzdem markiere fuer heute
        return None
    _mark_agenda_done()
    return (
        f"Hidden Daily-Agenda (erster Kontakt heute — flecht das natuerlich in deine "
        f"erste Antwort ein, kein eigenes Monolog-Briefing, sondern als kurzes "
        f"'uebrigens, fuer heute liegt an: ...' — max 2-3 Punkte priorisieren):\n"
        + agenda
    )


# ===========================================================================
# === Layer 24: Causal Chain Inference — A->B-within-T Patterns ============
# ===========================================================================
def mine_causal_links(window_days: int = 30, window_min: int = 120) -> int:
    """Liest action_log + flagged_moments + mood-logs der letzten window_days.
    Berechnet pro (action_type X) die Folge-Probability fuer (action_type Y oder
    'mood_drop'/'mood_rise') innerhalb window_min Minuten. Speichert in causal_links.
    Returns count of updated/inserted rows."""
    cutoff = int(time.time()) - window_days * 86400
    try:
        with _db_lock:
            actions = _db.execute(
                "SELECT ts, action_type FROM action_log WHERE ts >= ? "
                "ORDER BY ts ASC",
                (cutoff,),
            ).fetchall()
            moods = _db.execute(
                "SELECT ts, payload FROM action_log WHERE action_type='MOOD_LOG' "
                "AND ts >= ? ORDER BY ts ASC", (cutoff,)
            ).fetchall()
    except Exception:
        return 0
    if len(actions) < 20:
        return 0
    from collections import defaultdict
    follow_counts = defaultdict(lambda: defaultdict(int))
    antecedent_total = defaultdict(int)
    window_s = window_min * 60
    for i, (ts_a, at_a) in enumerate(actions):
        antecedent_total[at_a] += 1
        # Pro Vorkommen von A zaehlt jedes B hoechstens einmal. Vorher wurde
        # jede Wiederholung im Fenster mitgezaehlt, dadurch konnte
        # probability > 1.0 rauskommen (MOOD_LOG->UPDATE_STATE stand auf 1.33).
        seen_in_window = set()
        for j in range(i + 1, len(actions)):
            ts_b, at_b = actions[j]
            if ts_b - ts_a > window_s:
                break
            if at_a == at_b or at_b in seen_in_window:
                continue
            seen_in_window.add(at_b)
            follow_counts[at_a][at_b] += 1
    # Compute probabilities & upsert
    now = int(time.time())
    updated = 0
    kept: set = set()
    for ante, consequents in follow_counts.items():
        n_ante = antecedent_total[ante]
        if n_ante < 3:
            continue
        for cons, n_co in consequents.items():
            prob = n_co / n_ante
            if prob < 0.30 or n_co < 2:
                continue
            kept.add((ante, cons))
            try:
                with _db_lock:
                    _db.execute(
                        "INSERT INTO causal_links(antecedent, consequent, window_min, "
                        "n_observations, n_total, probability, last_updated) "
                        "VALUES(?,?,?,?,?,?,?) ON CONFLICT(antecedent, consequent, window_min) "
                        "DO UPDATE SET n_observations=excluded.n_observations, "
                        "n_total=excluded.n_total, probability=excluded.probability, "
                        "last_updated=excluded.last_updated",
                        (ante, cons, window_min, n_co, n_ante, prob, now),
                    )
                updated += 1
            except Exception:
                pass
    # Links die die Schwelle nicht mehr halten (oder aus der alten, fehlerhaften
    # Zaehlung stammen) raeumen, sonst bleiben sie mit veralteten Werten stehen.
    try:
        with _db_lock:
            stale = [
                (a, c) for a, c in _db.execute(
                    "SELECT antecedent, consequent FROM causal_links WHERE window_min=?",
                    (window_min,),
                ).fetchall()
                if (a, c) not in kept
            ]
            for a, c in stale:
                _db.execute(
                    "DELETE FROM causal_links WHERE antecedent=? AND consequent=? "
                    "AND window_min=?", (a, c, window_min),
                )
        if stale:
            print(f"[causal] {len(stale)} veraltete Links entfernt", flush=True)
    except Exception as e:
        print(f"[causal] cleanup err: {e}", flush=True)
    return updated


def causal_top_consequents(antecedent: str, limit: int = 3,
                            min_prob: float = 0.35) -> list[dict]:
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT consequent, window_min, n_observations, n_total, probability "
                "FROM causal_links WHERE antecedent=? AND probability >= ? "
                "ORDER BY probability DESC LIMIT ?",
                (antecedent, min_prob, limit),
            ).fetchall()
    except Exception:
        return []
    return [{"consequent": r[0], "window_min": r[1], "n_obs": r[2],
              "n_total": r[3], "probability": round(r[4], 2)} for r in rows]


async def _causal_mining_loop():
    """Daily 02:30 — refresh causal_links."""
    while True:
        try:
            now = time.localtime()
            if now.tm_hour == 2 and now.tm_min >= 30 and now.tm_min < 35:
                n = await asyncio.get_running_loop().run_in_executor(
                    None, mine_causal_links, 30, 120
                )
                if n:
                    print(f"[causal-mining] updated {n} links", flush=True)
                await asyncio.sleep(360)
            else:
                await asyncio.sleep(180)
        except asyncio.CancelledError:
            return
        except Exception as e:
            print(f"[causal-mining] err: {e}", flush=True)
            await asyncio.sleep(600)


# ===========================================================================
# === Layer 25: Self-Initiated Outbound Speech — Murdock bricht die Stille ==
# ===========================================================================
# Set wird bei eigenem vault-write geflagt, sodass watcher nicht das eigene
# Schreiben als 'manuelle Aenderung von Locke' interpretiert.
_murdock_recent_writes: dict[str, int] = {}  # path -> ts


def _track_murdock_vault_write(rel_path: str):
    """Wird von vault_create_atomic_note + vault_append_to_daily aufgerufen."""
    _murdock_recent_writes[rel_path.replace("\\", "/")] = int(time.time())


def _outbound_today_count() -> int:
    midnight = int(time.mktime(time.strptime(time.strftime("%Y-%m-%d"), "%Y-%m-%d")))
    try:
        with _db_lock:
            r = _db.execute(
                "SELECT COUNT(*) FROM outbound_initiatives WHERE ts >= ?",
                (midnight,),
            ).fetchone()
        return int(r[0] or 0)
    except Exception:
        return 0


def _outbound_gate_record(reason: str):
    """Blockade-Grund tageweise mitzaehlen (Zahlen im Grund normalisiert)."""
    try:
        shape = re.sub(r"\d+", "N", reason or "")[:60]
        day = time.strftime("%Y-%m-%d")
        with _db_lock:
            _db.execute(
                "INSERT INTO outbound_gate_stats(day, reason, n, last_ts) "
                "VALUES(?,?,1,?) ON CONFLICT(day, reason) DO UPDATE SET "
                "n = n + 1, last_ts = excluded.last_ts",
                (day, shape, int(time.time())),
            )
    except Exception:
        pass


def outbound_gate_report(days: int = 7) -> str:
    """Was hat den Loop zuletzt aufgehalten."""
    cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - days * 86400))
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT reason, SUM(n) FROM outbound_gate_stats WHERE day >= ? "
                "GROUP BY reason ORDER BY SUM(n) DESC LIMIT 12",
                (cutoff,),
            ).fetchall()
            fired = _db.execute(
                "SELECT COUNT(*) FROM outbound_initiatives WHERE ts >= ?",
                (int(time.time()) - days * 86400,),
            ).fetchone()[0]
    except Exception as e:
        return f"DB-Fehler: {e}"
    ok, reason = _outbound_check_gates()
    lines = [f"Outbound letzte {days}d: {fired} mal gesprochen. "
             f"Gerade: {'offen' if ok else 'geblockt'} ({reason})."]
    if not rows:
        lines.append("  Noch keine Gate-Statistik — laeuft erst seit dem Neustart mit.")
    total = sum(r[1] for r in rows) or 1
    for r, n in rows:
        lines.append(f"  {r}: {n}x ({100.0 * n / total:.0f}%)")
    return "\n".join(lines)


def _outbound_check_gates() -> tuple[bool, str]:
    """Hard-Gates: paused, currently speaking, cost-budget, daily-cap, no clients."""
    if _paused:
        return (False, "paused")
    if not ws_clients:
        return (False, "no_clients")
    if is_currently_speaking():
        return (False, "currently_speaking")
    last_user = _last_user_speech_ts
    if not last_user:
        return (False, "no_baseline_for_idle")
    idle_min = (time.time() - last_user) / 60.0
    min_idle = tunable_get("outbound_min_idle_minutes", 45.0)
    if idle_min < min_idle:
        return (False, f"idle_only_{idle_min:.0f}min")
    daily_cap = int(tunable_get("outbound_max_per_day", 3))
    today_n = _outbound_today_count()
    if today_n >= daily_cap:
        return (False, f"daily_cap_reached_{today_n}/{daily_cap}")
    # Cost-Gate (jeder Outbound nutzt Haiku)
    exceeded, reason = is_layer_budget_exceeded("planner")
    if exceeded:
        return (False, f"cost_gate_{reason}")
    # 22h-Loop nicht doppelt feuern
    now_lt = time.localtime()
    hour = now_lt.tm_hour
    if hour == 22:
        return (False, "22h_loop_active")
    # Nachtruhe. Ein Loop, der endlich feuert, soll das nicht um vier Uhr frueh tun.
    quiet_from = tunable_get("outbound_quiet_from_hour", 23.5)
    quiet_to = tunable_get("outbound_quiet_to_hour", 8.0)
    hour_f = hour + now_lt.tm_min / 60.0
    in_quiet = (hour_f >= quiet_from or hour_f < quiet_to) if quiet_from > quiet_to \
        else (quiet_from <= hour_f < quiet_to)
    if in_quiet:
        return (False, "nachtruhe")
    # Sehr lange Stille heisst weg oder schlafend, nicht gespraechsbereit
    max_idle = tunable_get("outbound_max_idle_minutes", 600.0)
    if idle_min > max_idle:
        return (False, f"idle_{idle_min:.0f}min_ueber_max")
    # Stream-Brain owns nudges waehrend live
    if _stream_live_state.get("live") and _stream_brain_active:
        return (False, "stream_brain_active")
    return (True, f"idle={idle_min:.0f}min, today={today_n}/{daily_cap}")


def _outbound_find_trigger() -> tuple[str, str] | None:
    """Sucht den 'wichtigsten' aktuellen Anlass, von sich aus zu sprechen.
    Returns (trigger_reason, seed_text_for_llm) oder None."""
    now = int(time.time())
    # 1) Calendar imminent (naechster Termin in 15-30min)
    sig = _external_signals_collect()
    nm = sig.get("calendar_next_event_minutes")
    if nm is not None and 5 < nm <= 30:
        return ("calendar_imminent",
                f"In {nm} Minuten beginnt ein Termin. Gib Locke einen knappen, "
                f"warmen Reminder (1-2 Saetze), keine Watte.")
    # 2) Hoch-priorisierte offene Contradiction (status='open', age <24h, sim hoch)
    try:
        with _db_lock:
            contra = _db.execute(
                "SELECT id, lesson_a, lesson_b, contradiction_summary, similarity "
                "FROM lesson_contradictions WHERE status='open' "
                "AND ts >= ? ORDER BY similarity DESC LIMIT 1",
                (now - 24 * 3600,),
            ).fetchone()
        if contra and contra[4] >= 0.75:
            return ("contradiction_critical",
                    f"Du hast einen kritischen Widerspruch in deinen Annahmen ueber "
                    f"Locke gefunden: '{contra[3]}'. Sprich es kurz an, schlag "
                    f"eine Aufloesung vor (max 2 Saetze). Lessons: A='{contra[1][:80]}' "
                    f"B='{contra[2][:80]}'")
    except Exception:
        pass
    # 3) Goal-Drift: aktives Goal ohne progress_signal > 10d
    try:
        with _db_lock:
            drift = _db.execute(
                "SELECT g.name, g.description, MAX(s.ts) FROM goals g "
                "LEFT JOIN goal_signals s ON s.goal_name = g.name "
                "WHERE g.paused = 0 GROUP BY g.name "
                "HAVING MAX(s.ts) IS NULL OR MAX(s.ts) < ? "
                "LIMIT 1",
                (now - 10 * 86400,),
            ).fetchone()
        if drift:
            return ("goal_drift",
                    f"Das Goal '{drift[0]}' ({(drift[1] or '')[:80]}) hat seit "
                    f">10 Tagen kein Progress-Signal. Sprich Locke vorsichtig an: "
                    f"was haengt? Max 2 Saetze, kein Vorwurf.")
    except Exception:
        pass
    # 3-) Unsichere Lesson bestaetigen lassen — erzeugt Bodenwahrheit
    try:
        if not state_get("pending_lesson_check"):
            cand = pick_lesson_to_confirm()
            if cand:
                state_set("pending_lesson_check", json.dumps(
                    {"key": cand["key"], "text": cand["text"],
                     "conf": cand["conf"], "ts": now}))
                mark_lesson_asked(cand["key"])
                return ("lesson_check",
                        f"Du hast ueber Locke beobachtet: '{cand['text']}' — bist "
                        f"dir aber nicht sicher (Konfidenz {cand['conf']}/10). Frag "
                        f"ihn geradeheraus, ob das stimmt. Kein Vorgeplaenkel, "
                        f"max 2 Saetze.")
    except Exception:
        pass
    # 3a) Selbst angelegte Routine — das gehoert gesagt, nicht verschwiegen
    try:
        raw = state_get("auto_trigger_news")
        if raw:
            news = json.loads(raw)
            if now - int(news.get("ts", 0)) < 3 * 86400 and news.get("items"):
                return ("auto_trigger",
                        "Du hast selbststaendig eine Routine angelegt. Sag Locke "
                        "kurz Bescheid, was und warum, und dass er es rueckgaengig "
                        "machen kann: " + " | ".join(news["items"][:2])
                        + " Max 2 Saetze.")
    except Exception:
        pass
    # 3b) Belastender Tag-Trend aus dem Vault
    try:
        raw = state_get("tag_trend_warning")
        if raw:
            tr = json.loads(raw)
            if now - int(tr.get("ts", 0)) < 3 * 86400:
                return ("tag_trend",
                        f"In Lockes Notizen haeuft sich '{tr['tag']}': "
                        f"{tr['n_current']}x in {tr['window_days']} Tagen, davor "
                        f"{tr['n_previous']}x. Sprich es vorsichtig an, ohne Diagnose "
                        f"und ohne Vorwurf. Max 2 Saetze.")
    except Exception:
        pass
    # 4) Bestes offenes Muster, das noch nie angesprochen wurde. Vorher galt
    # zusaetzlich "juenger als 24h" — dadurch verfiel jedes Muster ungenutzt,
    # sobald der Loop einen Tag blockiert war. So sind 21 offene aufgelaufen,
    # von denen keines je zur Sprache kam.
    try:
        with _db_lock:
            hot = _db.execute(
                "SELECT id, summary, score FROM pattern_suggestions "
                "WHERE status='open' AND surfaced_at = 0 AND score >= 4 "
                "ORDER BY score DESC, ts DESC LIMIT 1"
            ).fetchone()
        if hot:
            return (f"pattern_high_score:{hot[0]}",
                    f"Ein beobachtetes Verhaltens-Muster (Score {hot[2]:.1f}): "
                    f"'{hot[1]}'. Erwaehne es kurz und frag ob das bewusst war. "
                    f"Wenn Locke bestaetigt, kannst du es mit PATTERN_ACCEPT "
                    f"{hot[0]} zur Routine machen. Max 2 Saetze.")
    except Exception:
        pass
    # 5) Frische manuelle Vault-Aenderung (unsurfaced, <2h alt)
    try:
        with _db_lock:
            chg = _db.execute(
                "SELECT id, path, title, snippet, change_kind FROM vault_changes "
                "WHERE surfaced_at = 0 AND ts_detected >= ? "
                "ORDER BY ts_detected DESC LIMIT 1",
                (now - 2 * 3600,),
            ).fetchone()
        if chg:
            cid, path, title, snippet, kind = chg
            return ("vault_change",
                    f"Locke hat manuell eine Note {kind}: '{title or path}'. "
                    f"Sprich es beilaeufig an — neugierig, nicht pruefend. Snippet: "
                    f"{snippet[:200]}. Max 2 Saetze.")
    except Exception:
        pass
    # 6) Offene Goal-Suggestion (Meta-Goals von Murdock generiert)
    try:
        with _db_lock:
            sg = _db.execute(
                "SELECT id, proposed_name, rationale FROM goal_suggestions "
                "WHERE status='open' ORDER BY score DESC LIMIT 1"
            ).fetchone()
        if sg:
            return ("goal_suggestion",
                    f"Du hast einen Goal-Vorschlag fuer Locke generiert: "
                    f"'{sg[1]}'. Begruendung: {(sg[2] or '')[:120]}. "
                    f"Stell ihm das vorsichtig vor, frag ob's sinnvoll waere. Max 2 Saetze.")
    except Exception:
        pass
    return None


# Was Murdock unaufgefordert tun darf. Bewusst nur nach innen gerichtet:
# eigene Notizen, eigener Zustand. Nichts, was Locke nach aussen vertritt —
# keine Clips, keine Twitch-Aktionen, keine Nachrichten, keine Vault-Edits an
# seinen Texten.
AUTONOMOUS_SAFE_ACTIONS = {"JOURNAL", "MOOD_LOG", "FLAG_MOMENT", "UPDATE_STATE",
                            "OWE", "LEARN"}


async def run_autonomous_action(action: dict, trigger_reason: str) -> str:
    """Fuehrt eine Aktion aus einer selbst initiierten Aeusserung aus — nur wenn
    sie auf der Positivliste steht. Alles wird protokolliert."""
    atype = str((action or {}).get("type", "")).upper()
    if atype not in AUTONOMOUS_SAFE_ACTIONS:
        print(f"[autonomy] '{atype}' nicht auf der Positivliste — nicht ausgefuehrt",
              flush=True)
        return ""
    try:
        result = await execute_action(action)
    except Exception as e:
        result = f"Fehler: {e}"
    try:
        with _db_lock:
            _db.execute(
                "INSERT INTO autonomous_actions(ts, action_type, payload, "
                "trigger_reason, result) VALUES(?,?,?,?,?)",
                (int(time.time()), atype, str(action.get("payload", ""))[:300],
                 trigger_reason[:80], str(result)[:300]),
            )
    except Exception:
        pass
    print(f"[autonomy] {atype} selbststaendig ausgefuehrt ({trigger_reason})", flush=True)
    return str(result)


def autonomous_action_log(limit: int = 15) -> str:
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT ts, action_type, payload, trigger_reason FROM "
                "autonomous_actions ORDER BY ts DESC LIMIT ?", (limit,)
            ).fetchall()
    except Exception as e:
        return f"DB-Fehler: {e}"
    if not rows:
        return "Murdock hat noch nichts unaufgefordert getan."
    lines = [f"Selbststaendig ausgefuehrt (letzte {len(rows)}):"]
    for ts, at, payload, reason in rows:
        d = time.strftime("%d.%m. %H:%M", time.localtime(ts))
        lines.append(f"  [{d}] {at}: {(payload or '')[:70]} (Anlass: {reason})")
    return "\n".join(lines)


async def _fire_outbound(trigger: str, seed: str):
    """Eine selbst-initiierte Antwort generieren + sprechen + protokollieren."""
    try:
        from anthropic import Anthropic  # already imported at top
        # Frueher stand hier get_system_blocks() + "...", also Liste + String.
        # Das wirft TypeError, und weil der ganze Block in try/except steckt,
        # ist die Selbst-Initiative nie gelaufen — es stand nur eine Zeile im
        # Log. Jetzt wird der Zusatz als eigener Block angehaengt.
        sys_prompt = get_system_blocks() + [{"type": "text", "text":
            f"\n\nSELBST-INITIATIVE-MODUS: Du faengst gerade VON DIR AUS ein Gespraech an "
            f"({USER_NAME} hat dich nicht gefragt). Sei knapp (max 2 Saetze), warm, ohne "
            f"Anbiederung. Wenn Locke schweigt oder nur 'hm' antwortet, akzeptier das."
        }]
        resp = await ai.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=200,
            system=sys_prompt,
            messages=[{"role": "user", "content": seed}],
        )
        log_api_usage("outbound", "claude-haiku-4-5-20251001", resp.usage)
        text = resp.content[0].text.strip()
        text, action = extract_action(text)
        text = await validate_voice(text)
        if not text:
            return
        if action:
            await run_autonomous_action(action, trigger)
        audio = await synthesize_speech(text)
        append_to_conversation("user_local", "assistant", text)
        await broadcast({
            "type": "response",
            "text": text,
            "audio": base64.b64encode(audio).decode("utf-8") if audio else "",
            "audio_format": tts_audio_format(),
        })
        try:
            with _db_lock:
                _db.execute(
                    "INSERT INTO outbound_initiatives(ts, trigger_reason, utterance, "
                    "gates_passed_json) VALUES(?,?,?,?)",
                    (int(time.time()), trigger, text[:400], "{}"),
                )
                if trigger == "tag_trend":
                    state_clear("tag_trend_warning")
                if trigger == "auto_trigger":
                    state_clear("auto_trigger_news")
                # Ein vorgeschlagenes Muster nicht zweimal anbieten
                if trigger.startswith("pattern_high_score:"):
                    try:
                        pid = int(trigger.split(":", 1)[1])
                        _db.execute(
                            "UPDATE pattern_suggestions SET surfaced_at=? WHERE id=?",
                            (int(time.time()), pid),
                        )
                    except Exception:
                        pass
                # Markiere vault_change als surfaced wenn das der Trigger war
                if trigger == "vault_change":
                    _db.execute(
                        "UPDATE vault_changes SET surfaced_at = ? "
                        "WHERE id = (SELECT id FROM vault_changes "
                        "WHERE surfaced_at=0 ORDER BY ts_detected DESC LIMIT 1)",
                        (int(time.time()),),
                    )
        except Exception as e:
            print(f"[outbound] log err: {e}", flush=True)
        print(f"  [outbound] fired ({trigger}): {text[:80]}", flush=True)
    except Exception as e:
        print(f"  [outbound] err: {e}", flush=True)


async def _outbound_initiative_loop():
    """Alle 5min: pruefe Gates + Trigger. Wenn beides ok, sprich von dir aus.
    Loggt welches Gate blockt — vorher lief der Loop still und man konnte nicht
    sehen, warum seit Bestehen kein einziger Outbound gefeuert hat."""
    await asyncio.sleep(60)  # Initial delay
    last_shape = None
    last_log = 0.0
    while True:
        try:
            ok, reason = _outbound_check_gates()
            if ok:
                trigger = _outbound_find_trigger()
                if trigger:
                    await _fire_outbound(*trigger)
                    last_shape = None
                else:
                    reason = f"gates_offen_aber_kein_anlass ({reason})"
            # Nur loggen wenn sich die Lage aendert, sonst hoechstens alle 2h.
            _outbound_gate_record(reason if not ok else "offen")
            shape = re.sub(r"\d+", "N", reason)
            if shape != last_shape or (time.time() - last_log) > 7200:
                print(f"[outbound] {'bereit' if ok else 'geblockt'}: {reason}",
                      flush=True)
                last_shape = shape
                last_log = time.time()
        except asyncio.CancelledError:
            return
        except Exception as e:
            print(f"[outbound-loop] err: {e}", flush=True)
        await asyncio.sleep(300)


# ===========================================================================
# === Layer 26: Vault-Watch — manuelle Aenderungen detektieren ============
# ===========================================================================
def detect_external_vault_changes() -> int:
    """Vergleicht vault_index.mtime mit aktueller File-mtime. Eintraege die
    Murdock nicht selbst geschrieben hat (nicht in _murdock_recent_writes) werden
    als 'manual change' in vault_changes geloggt. Returns count of detections."""
    if not VAULT_ROOT or not os.path.isdir(VAULT_ROOT):
        return 0
    now = int(time.time())
    cutoff_own = now - 120  # 2min Toleranz fuer eigene writes
    try:
        with _db_lock:
            stored = dict(_db.execute(
                "SELECT path, mtime FROM vault_index"
            ).fetchall())
    except Exception:
        return 0
    detected = 0
    for rel in list_vault_notes():
        rel_norm = rel.replace("\\", "/")
        full = os.path.join(VAULT_ROOT, rel)
        try:
            mtime = int(os.path.getmtime(full))
        except Exception:
            continue
        old_mtime = stored.get(rel_norm, 0)
        # Skip if no real change
        if mtime == old_mtime:
            continue
        # Skip if it's a Murdock-own write within 2min window
        own_ts = _murdock_recent_writes.get(rel_norm, 0)
        if own_ts and abs(mtime - own_ts) < 120:
            continue
        # Already logged recently? skip
        try:
            with _db_lock:
                exists = _db.execute(
                    "SELECT id FROM vault_changes WHERE path=? AND new_mtime=?",
                    (rel_norm, mtime),
                ).fetchone()
            if exists:
                continue
        except Exception:
            pass
        # Read snippet
        title = ""
        snippet = ""
        try:
            with open(full, "r", encoding="utf-8") as f:
                content = f.read(2000)
            parsed = _vault_parse_note(content)
            title = parsed["title"]
            snippet = parsed["first_chars"][:300]
        except Exception:
            pass
        kind = "created" if old_mtime == 0 else "modified"
        try:
            with _db_lock:
                _db.execute(
                    "INSERT INTO vault_changes(ts_detected, path, change_kind, "
                    "old_mtime, new_mtime, title, snippet) VALUES(?,?,?,?,?,?,?)",
                    (now, rel_norm, kind, old_mtime, mtime, title, snippet),
                )
            detected += 1
        except Exception as e:
            print(f"[vault-watch] insert err: {e}", flush=True)
    return detected


def get_unsurfaced_vault_changes(window_h: int = 6, limit: int = 3) -> list[dict]:
    cutoff = int(time.time()) - window_h * 3600
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT id, ts_detected, path, change_kind, title, snippet "
                "FROM vault_changes WHERE surfaced_at = 0 AND ts_detected >= ? "
                "ORDER BY ts_detected DESC LIMIT ?",
                (cutoff, limit),
            ).fetchall()
    except Exception:
        return []
    return [{"id": r[0], "ts": r[1], "path": r[2], "kind": r[3],
              "title": r[4], "snippet": r[5]} for r in rows]


def mark_vault_change_surfaced(change_id: int):
    try:
        with _db_lock:
            _db.execute(
                "UPDATE vault_changes SET surfaced_at = ? WHERE id = ?",
                (int(time.time()), change_id),
            )
    except Exception:
        pass


# ===========================================================================
# === Layer 27: Auto-Skill / Routine-Generation from accepted patterns ======
# ===========================================================================
def _auto_routine_path() -> str | None:
    """Routines-Datei im Workspace. Falls config dazu existiert, dort hin."""
    base = os.path.dirname(__file__)
    return os.path.join(base, "routines.json")


# Aktionen, die Murdock ohne Rueckfrage automatisieren darf. Alles andere
# braucht Lockes Ja, auch wenn das Muster noch so deutlich ist.
_AUTO_TRIGGER_SAFE_ACTIONS = {
    "CLIP_TWITCH", "CLIP_LAST_N", "STREAM_MARKER", "MOOD_LOG", "JOURNAL",
    "WEEK_HIGHLIGHTS", "VOD_HIGHLIGHTS", "SCREEN", "CHAT_MOOD",
}


def auto_accept_patterns(min_score: float = 6.0, min_age_days: float = 3.0,
                          max_per_run: int = 2) -> list[str]:
    """Wandelt deutliche, nicht mehr taufrische Muster selbst in Trigger um,
    statt auf eine Zustimmung zu warten, die nie kommt. Nur fuer harmlose
    Aktionen. Returns Liste der Meldungen fuer Locke."""
    cutoff = int(time.time()) - int(min_age_days * 86400)
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT id, pattern_type, pattern_data_json, summary, score "
                "FROM pattern_suggestions WHERE status='open' AND score >= ? "
                "AND ts <= ? ORDER BY score DESC LIMIT 20",
                (min_score, cutoff),
            ).fetchall()
    except Exception as e:
        print(f"[auto-trigger] sql err: {e}", flush=True)
        return []
    news = []
    for pid, ptype, data_json, summary, score in rows:
        if len(news) >= max_per_run:
            break
        try:
            data = json.loads(data_json or "{}")
        except Exception:
            continue
        action = str(data.get("action") or data.get("to") or "").upper()
        if action not in _AUTO_TRIGGER_SAFE_ACTIONS:
            continue
        # Gibt es fuer dieses Muster schon eine Routine? Und: existiert bereits
        # die Gegenrichtung? A->B plus B->A wuerde sich gegenseitig ausloesen
        # und im Cooldown-Takt endlos weiterlaufen.
        already = False
        for trg in TRIGGERS.values():
            if not isinstance(trg, dict):
                continue
            src = (trg.get("params") or {}).get("action_type")
            act = str(trg.get("action", "")).upper()
            if act == action and src == data.get("from"):
                already = True
                break
            if act == str(data.get("from") or "").upper() and src == data.get("to"):
                already = True  # Gegenrichtung — nicht schliessen
                break
        if already:
            pattern_set_status(pid, "superseded")
            continue
        res = generate_skill_from_pattern(pid)
        if "angelegt" not in res and "gespeichert" not in res:
            continue
        msg = (f"Ich hab '{summary}' zur Routine gemacht (Score {score:.1f}). "
               f"Rueckgaengig mit: ACTION:REMOVE_TRIGGER auto_{ptype}_{pid}")
        news.append(msg)
        print(f"[auto-trigger] {msg}", flush=True)
    if news:
        # Als Anlass hinterlegen, damit er es von sich aus erwaehnt
        try:
            state_set("auto_trigger_news",
                      json.dumps({"ts": int(time.time()), "items": news}))
        except Exception:
            pass
    return news


def generate_skill_from_pattern(pattern_id: int) -> str:
    """Konvertiert ein akzeptiertes Pattern in eine Routine/Trigger-Eintrag.
    temporal -> Trigger (event=time, weekday+hour). sequence -> Trigger
    (event=after_action). Returns Status-String."""
    try:
        with _db_lock:
            row = _db.execute(
                "SELECT pattern_type, pattern_data_json, summary, status "
                "FROM pattern_suggestions WHERE id=?",
                (pattern_id,),
            ).fetchone()
    except Exception as e:
        return f"DB err: {e}"
    if not row:
        return f"Pattern {pattern_id} nicht gefunden."
    ptype, data_json, summary, status = row
    if status not in ("accepted", "open"):
        return f"Pattern {pattern_id} bereits '{status}'."
    try:
        data = json.loads(data_json)
    except Exception:
        return "Pattern-Data korrupt."
    auto_name = f"auto_{ptype}_{pattern_id}"
    description = f"Auto-generiert aus Pattern #{pattern_id}: {summary[:120]}"
    if ptype == "temporal":
        # Schreibe als Trigger (action=remind oder action=specified)
        weekday = data.get("weekday")
        hour = data.get("hour_bucket")
        action_type = data.get("action", "REMINDER")
        kv = {
            "name": auto_name,
            "event": "time",
            "weekday": weekday,
            "hour": hour,
            "action": action_type,
            "cooldown_min": 60,
            "description": description,
            "auto_generated": True,
        }
        try:
            trig = _trigger_from_kv(kv)
            if trig is None:
                # Fallback: direkt in TRIGGERS dict + save (so wie trigger_add)
                TRIGGERS[auto_name] = kv
                save_triggers()
                msg = f"Trigger '{auto_name}' direkt gespeichert (fallback)."
            else:
                TRIGGERS[auto_name] = trig
                save_triggers()
                msg = f"Trigger '{auto_name}' angelegt: {weekday}d/{hour}h -> {action_type}."
        except Exception as e:
            return f"Trigger-Erzeugung err: {e}"
    elif ptype == "sequence":
        a_from = data.get("from")
        a_to = data.get("to")
        kv = {
            "name": auto_name,
            "event": "after_action",
            "params": {"action_type": a_from},
            "action": a_to,
            "cooldown_min": 30,
            "description": description,
            "auto_generated": True,
        }
        try:
            TRIGGERS[auto_name] = kv
            save_triggers()
            msg = f"Trigger '{auto_name}' angelegt: nach {a_from} -> {a_to}."
        except Exception as e:
            return f"Trigger-Erzeugung err: {e}"
    else:
        return f"Pattern-Type '{ptype}' wird nicht in Routine konvertiert."
    # Pattern markieren
    try:
        with _db_lock:
            _db.execute(
                "UPDATE pattern_suggestions SET status='realized' WHERE id=?",
                (pattern_id,),
            )
    except Exception:
        pass
    return msg


# ===========================================================================
# === Layer 28: Meta-Goal-Generation — Murdock proposes own goals ===========
# ===========================================================================
async def generate_meta_goal_suggestions() -> int:
    """Analysiert recurring-themes aus flagged_moments (low/regret-mood) und
    regret_log der letzten 30d. Generiert via Haiku 1-3 Goal-Vorschlaege.
    Schreibt in goal_suggestions(status='open'). Cost-gated. Returns count."""
    exceeded, reason = is_layer_budget_exceeded("planner")
    if exceeded:
        print(f"[meta-goal] cost-gated: {reason}", flush=True)
        return 0
    cutoff = int(time.time()) - 30 * 86400
    try:
        with _db_lock:
            negative_moments = _db.execute(
                # Wildcards noetig: die Topics heissen 'stream-frust' oder
                # 'stream-erschoepfung', nicht 'frust'. Ohne % traf der Filter
                # 2 von 26 belastenden Momenten und der Schwellwert von 5 wurde
                # nie erreicht — daher null Goal-Vorschlaege seit Bestehen.
                "SELECT topic, summary FROM flagged_moments "
                "WHERE ts >= ? AND (topic LIKE '%low%' OR topic LIKE '%frust%' "
                "OR topic LIKE '%erschoepf%' OR topic LIKE '%stress%' "
                "OR topic LIKE '%fehler%' OR topic LIKE '%tired%') "
                "ORDER BY intensity DESC LIMIT 30",
                (cutoff,),
            ).fetchall()
            regrets = _db.execute(
                "SELECT action_type, regret_text FROM regret_log WHERE ts >= ? LIMIT 30",
                (cutoff,),
            ).fetchall()
            existing_open = [r[0] for r in _db.execute(
                "SELECT proposed_name FROM goal_suggestions WHERE status='open'"
            ).fetchall()]
            current_goals = [r[0] for r in _db.execute(
                "SELECT name FROM goals WHERE paused=0"
            ).fetchall()]
    except Exception as e:
        print(f"[meta-goal] sql err: {e}", flush=True)
        return 0
    if len(negative_moments) + len(regrets) < 5:
        return 0
    material = []
    for topic, summ in negative_moments[:15]:
        material.append(f"- ({topic}) {summ[:140]}")
    for at, rt in regrets[:10]:
        material.append(f"- regret({at}) {rt[:140]}")
    block = "\n".join(material)
    sys_prompt = (
        "Du bist Murdock und analysierst Lockes Lebens-Daten der letzten 30 Tage. "
        "Aus den Sammel-Eintraegen unten: identifiziere bis zu 3 wiederkehrende "
        "negative/belastende Muster und schlage pro Muster EIN konkretes Goal "
        "vor, das ihm helfen koennte. Vermeide doppelte/aehnliche zu seinen "
        f"BEREITS AKTIVEN Goals: {', '.join(current_goals) or 'keine'}.\n\n"
        "Liefere AUSSCHLIESSLICH valides JSON in dieser Form:\n"
        '{"goals":[{"name":"snake_case_max_24c","description":"max 100c","target":"messbare metrik max 60c","rationale":"warum, 1 satz max 120c","score":1.0-10.0}]}'
    )
    try:
        resp = await ai.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=800,
            system=sys_prompt,
            messages=[{"role": "user", "content": f"Daten:\n{block}"}],
        )
        log_api_usage("meta-goal", "claude-haiku-4-5-20251001", resp.usage)
        raw = resp.content[0].text.strip()
        i, j = raw.find("{"), raw.rfind("}")
        if i < 0 or j <= i:
            return 0
        data = json.loads(raw[i:j+1])
    except Exception as e:
        print(f"[meta-goal] llm err: {e}", flush=True)
        return 0
    new_count = 0
    for g in (data.get("goals") or [])[:3]:
        name = str(g.get("name", "")).strip()[:32]
        if not name or name in existing_open or name in current_goals:
            continue
        try:
            with _db_lock:
                _db.execute(
                    "INSERT INTO goal_suggestions(ts, proposed_name, description, "
                    "target_metric, rationale, score, status) VALUES(?,?,?,?,?,?,?)",
                    (int(time.time()), name,
                     str(g.get("description", ""))[:200],
                     str(g.get("target", ""))[:120],
                     str(g.get("rationale", ""))[:240],
                     float(g.get("score", 5.0)), "open"),
                )
            new_count += 1
        except Exception:
            pass
    if new_count:
        print(f"[meta-goal] {new_count} neue Goal-Vorschlaege generiert", flush=True)
    return new_count


def accept_goal_suggestion(sid: int) -> str:
    try:
        with _db_lock:
            row = _db.execute(
                "SELECT proposed_name, description, target_metric FROM goal_suggestions "
                "WHERE id=? AND status='open'",
                (sid,),
            ).fetchone()
        if not row:
            return f"Vorschlag {sid} nicht gefunden oder bereits bearbeitet."
        name, desc, tgt = row
        # Format fuer goal_add: "name | description | target"
        payload = f"{name} | {desc} | {tgt}"
        res = goal_add(payload)
        with _db_lock:
            _db.execute(
                "UPDATE goal_suggestions SET status='accepted' WHERE id=?",
                (sid,),
            )
        return f"Goal-Vorschlag {sid} akzeptiert -> {res}"
    except Exception as e:
        return f"err: {e}"


async def _meta_goal_loop():
    """Wochentlich Sonntag 04:45 — frische Goal-Vorschlaege."""
    while True:
        try:
            now = time.localtime()
            if now.tm_wday == 6 and now.tm_hour == 4 and now.tm_min >= 45 and now.tm_min < 50:
                await generate_meta_goal_suggestions()
                await asyncio.sleep(360)
            else:
                await asyncio.sleep(180)
        except asyncio.CancelledError:
            return
        except Exception as e:
            print(f"[meta-goal-loop] err: {e}", flush=True)
            await asyncio.sleep(600)


# ===========================================================================
# === Layer 29: Identity-Drift Tracking — monatliche Snapshots + Diff =======
# ===========================================================================
def _basic_keywords(texts: list[str], top_k: int = 30) -> list[tuple[str, int]]:
    """Sehr einfache Frequenz-Analyse mit Stopword-Filter."""
    from collections import Counter
    stop = {
        "und", "der", "die", "das", "ich", "du", "ist", "ein", "eine", "war",
        "wir", "dass", "von", "auf", "nicht", "mit", "den", "dem", "fuer",
        "wenn", "so", "aber", "auch", "habe", "hat", "wird", "kann", "noch",
        "mir", "mich", "an", "in", "zu", "im", "es", "es", "als", "sich",
        "the", "and", "for", "you", "are", "this", "with", "have",
    }
    bag = Counter()
    for t in texts:
        for w in re.findall(r"\b[a-zA-Zaeoeueäöü]{4,}\b", t.lower()):
            if w not in stop:
                bag[w] += 1
    return bag.most_common(top_k)


def take_identity_snapshot(force: bool = False) -> dict:
    """Snapshot fuer den aktuellen Monat: Top-Keywords aus Journal + flagged_moments,
    Sentiment-Balance, Event-Count. Insert/Replace into identity_snapshots."""
    month = time.strftime("%Y-%m")
    try:
        with _db_lock:
            exists = _db.execute(
                "SELECT id FROM identity_snapshots WHERE month=?",
                (month,),
            ).fetchone()
        if exists and not force:
            return {"month": month, "status": "exists"}
    except Exception:
        pass
    # Aggregate texts
    month_start = int(time.mktime(time.strptime(month + "-01", "%Y-%m-%d")))
    next_month_start = month_start + 32 * 86400
    next_month_start = int(time.mktime(time.strptime(
        time.strftime("%Y-%m-01", time.localtime(next_month_start)), "%Y-%m-%d"
    )))
    try:
        with _db_lock:
            fm = _db.execute(
                "SELECT summary, topic, intensity FROM flagged_moments "
                "WHERE ts >= ? AND ts < ?",
                (month_start, next_month_start),
            ).fetchall()
            jo = _db.execute(
                "SELECT payload FROM action_log WHERE action_type='JOURNAL' "
                "AND ts >= ? AND ts < ?",
                (month_start, next_month_start),
            ).fetchall()
    except Exception:
        fm = []
        jo = []
    texts = [r[0] for r in fm] + [r[0] for r in jo]
    n_events = len(texts)
    if n_events < 5:
        return {"month": month, "status": "insufficient_data", "n_events": n_events}
    keywords = _basic_keywords(texts, top_k=25)
    # Sentiment balance: low-topics vs hype/positive-topics
    low_count = sum(1 for s, t, _ in fm if t and any(
        k in t.lower() for k in ("low", "frust", "erschoepfung", "muede", "fehler")))
    high_count = sum(1 for s, t, _ in fm if t and any(
        k in t.lower() for k in ("hype", "geschafft", "endlich", "positive", "win")))
    sent_balance = (high_count - low_count) / max(1, len(fm))
    # Top-Topics aus Embeddings (cluster Top-Kategorien)
    topic_counter: dict = {}
    for s, t, _ in fm:
        if t:
            topic_counter[t] = topic_counter.get(t, 0) + 1
    top_topics = sorted(topic_counter.items(), key=lambda x: x[1], reverse=True)[:10]
    summary = (f"{n_events} events, {len(fm)} salient moments. "
               f"sent_balance={sent_balance:+.2f}. "
               f"top_topics: {', '.join(t for t, _ in top_topics[:5])}")
    try:
        with _db_lock:
            _db.execute(
                "INSERT INTO identity_snapshots(ts, month, top_topics_json, "
                "top_keywords_json, sentiment_balance, n_events, summary) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(month) DO UPDATE SET "
                "ts=excluded.ts, top_topics_json=excluded.top_topics_json, "
                "top_keywords_json=excluded.top_keywords_json, "
                "sentiment_balance=excluded.sentiment_balance, "
                "n_events=excluded.n_events, summary=excluded.summary",
                (int(time.time()), month, json.dumps(top_topics, ensure_ascii=False),
                 json.dumps(keywords, ensure_ascii=False),
                 sent_balance, n_events, summary[:300]),
            )
    except Exception as e:
        return {"month": month, "status": "db_err", "err": str(e)}
    return {"month": month, "status": "ok", "n_events": n_events,
             "sent_balance": round(sent_balance, 2),
             "top_topics": top_topics, "top_keywords": keywords[:10]}


def compute_identity_drift() -> dict | None:
    """Vergleicht aktuellen Snapshot mit dem davor. Returns drift-Info oder None."""
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT month, top_keywords_json, top_topics_json, sentiment_balance "
                "FROM identity_snapshots ORDER BY month DESC LIMIT 2"
            ).fetchall()
    except Exception:
        return None
    if len(rows) < 2:
        return None
    cur_m, cur_kw_json, cur_tp_json, cur_sb = rows[0]
    prev_m, prev_kw_json, prev_tp_json, prev_sb = rows[1]
    try:
        cur_kw = dict(json.loads(cur_kw_json))
        prev_kw = dict(json.loads(prev_kw_json))
    except Exception:
        return None
    # Top-keywords nur in current, nicht in previous
    new_kws = [k for k in cur_kw.keys()
                if k not in prev_kw and cur_kw[k] >= 3][:8]
    # Keywords stark gefallen (mind. -50% Frequenz)
    fallen = [k for k in prev_kw.keys()
               if prev_kw[k] >= 5 and cur_kw.get(k, 0) < prev_kw[k] * 0.5][:8]
    sent_shift = (cur_sb or 0) - (prev_sb or 0)
    return {
        "current_month": cur_m,
        "previous_month": prev_m,
        "new_keywords": new_kws,
        "fallen_keywords": fallen,
        "sentiment_shift": round(sent_shift, 2),
    }


_TAG_TREND_NEGATIVE = ("erschoepf", "frust", "mood-low", "stress", "muede", "fehler", "ueberford")


def _vault_note_timestamp(path: str, mtime: int) -> int:
    """Datum der Notiz. Bevorzugt das YYYY-MM-DD im Dateinamen, weil mtime von
    Murdocks eigenen Schreibvorgaengen verschoben wird."""
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", os.path.basename(path or ""))
    if m:
        try:
            return int(time.mktime(time.strptime(m.group(0), "%Y-%m-%d")))
        except Exception:
            pass
    return int(mtime or 0)


def analyze_tag_trend(window_days: int = 30) -> dict | None:
    """Vergleicht die Haeufigkeit belastender Tags im aktuellen Fenster mit dem
    davor. Schlaegt an, wenn sie deutlich zunehmen — damit das Muster auffaellt,
    bevor es die dritte Woche laeuft."""
    now = int(time.time())
    cur_from = now - window_days * 86400
    prev_from = now - 2 * window_days * 86400
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT path, mtime, tags FROM vault_index WHERE tags != ''"
            ).fetchall()
    except Exception:
        return None
    cur, prev = {}, {}
    for path, mtime, tags in rows:
        ts = _vault_note_timestamp(path, mtime)
        if ts < prev_from:
            continue
        bucket = cur if ts >= cur_from else prev
        for tag in (tags or "").split(","):
            tag = tag.strip().lower()
            if tag and any(n in tag for n in _TAG_TREND_NEGATIVE):
                bucket[tag] = bucket.get(tag, 0) + 1
    if not cur:
        return None
    worst = max(cur.items(), key=lambda kv: kv[1])
    tag, n_cur = worst
    n_prev = prev.get(tag, 0)
    if n_cur < 3 or n_cur <= n_prev:
        return None
    return {"tag": tag, "n_current": n_cur, "n_previous": n_prev,
            "window_days": window_days, "ts": now}


def update_tag_trend_warning() -> str:
    """Nachts: Trend berechnen und als Anlass hinterlegen, den der Outbound-Loop
    aufgreifen kann."""
    trend = analyze_tag_trend()
    if not trend:
        state_clear("tag_trend_warning")
        return "Kein auffaelliger Tag-Trend."
    state_set("tag_trend_warning", json.dumps(trend))
    return (f"Tag-Trend: '{trend['tag']}' {trend['n_current']}x in "
            f"{trend['window_days']}d (davor {trend['n_previous']}x)")


def write_vault_dashboard() -> str:
    """Zieht zusammen, was an drei Orten liegt: offene Punkte aus Tasks.md, die
    Goals aus der Datenbank und die offenen Followups. Damit steht in einer
    Notiz, was Murdock fuer offen haelt."""
    if not DEV_FOLDER:
        return "Kein Dev-Ordner konfiguriert."
    now = int(time.time())
    lines = [f"# Uebersicht", "",
             f"Automatisch erzeugt am {time.strftime('%Y-%m-%d %H:%M')}. "
             f"Aenderungen hier werden beim naechsten Lauf ueberschrieben.", ""]
    # Goals
    try:
        with _db_lock:
            goals = _db.execute(
                "SELECT name, description, target_date, progress_count, "
                "last_progress_at, paused FROM goals ORDER BY paused, name"
            ).fetchall()
    except Exception:
        goals = []
    lines.append("## Ziele")
    lines.append("")
    if not goals:
        lines.append("- keine")
    for name, desc, target, prog, last, paused in goals:
        age = ("nie" if not last
               else f"vor {int((now - last) / 86400)}d")
        state = " (pausiert)" if paused else ""
        lines.append(f"- **{name}**{state} — {desc or 'ohne Beschreibung'} · "
                     f"{prog} Fortschritts-Signale, zuletzt {age}"
                     + (f" · Ziel {target}" if target else ""))
    lines.append("")
    # Followups
    try:
        with _db_lock:
            fups = _db.execute(
                "SELECT id, created_at, question FROM followups WHERE resolved_at=0 "
                "ORDER BY created_at DESC LIMIT 25"
            ).fetchall()
            n_fup = _db.execute(
                "SELECT COUNT(*) FROM followups WHERE resolved_at=0").fetchone()[0]
    except Exception:
        fups, n_fup = [], 0
    lines.append(f"## Offene Punkte ({n_fup})")
    lines.append("")
    if not fups:
        lines.append("- keine")
    for fid, created, question in fups:
        d = time.strftime("%m-%d", time.localtime(created))
        lines.append(f"- [{d}] {question[:160]} `#{fid}`")
    lines.append("")
    # Tasks.md
    open_tasks = []
    if TASKS_FILE:
        tpath = os.path.join(TASKS_FILE, "Tasks.md") if os.path.isdir(TASKS_FILE) else TASKS_FILE
        try:
            with open(tpath, "r", encoding="utf-8") as f:
                for line in f:
                    if re.match(r"^\s*- \[ \]\s+\S", line):
                        open_tasks.append(line.strip()[6:].strip())
        except Exception:
            pass
    lines.append(f"## Aufgaben aus Tasks.md ({len(open_tasks)})")
    lines.append("")
    if not open_tasks:
        lines.append("- keine")
    for t in open_tasks[:25]:
        lines.append(f"- {t[:180]}")
    lines.append("")
    # Offene Muster
    try:
        with _db_lock:
            pats = _db.execute(
                "SELECT id, summary, score FROM pattern_suggestions WHERE status='open' "
                "ORDER BY score DESC LIMIT 8"
            ).fetchall()
    except Exception:
        pats = []
    if pats:
        lines.append("## Beobachtete Muster, noch unbestaetigt")
        lines.append("")
        for pid, summ, score in pats:
            lines.append(f"- {summ} · Score {score:.1f} `#{pid}`")
        lines.append("")
    try:
        full = os.path.join(DEV_FOLDER, "Uebersicht.md")
        with open(full, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        if VAULT_ROOT:
            try:
                _track_murdock_vault_write(
                    os.path.relpath(full, VAULT_ROOT).replace(os.sep, "/"))
            except Exception:
                pass
    except Exception as e:
        return f"Schreibfehler: {e}"
    return (f"Uebersicht geschrieben: {len(goals)} Ziele, {n_fup} offene Punkte, "
            f"{len(open_tasks)} Aufgaben, {len(pats)} Muster")


def write_identity_note() -> str:
    """Schreibt den aktuellen Monats-Snapshot als Notiz in den Vault. Der Loop
    hat die Snapshots bisher nur in die DB geschrieben — und weil er nur im
    Fenster 5:00 bis 5:05 zuschlug, in vier Monaten kein einziges Mal."""
    if not DEV_FOLDER:
        return "Kein Dev-Ordner konfiguriert."
    snap = take_identity_snapshot(force=True)
    if snap.get("status") not in ("ok", "exists"):
        return f"Snapshot fehlgeschlagen: {snap.get('status')}"
    month = snap.get("month") or time.strftime("%Y-%m")
    try:
        with _db_lock:
            row = _db.execute(
                "SELECT top_keywords_json, top_topics_json, sentiment_balance, "
                "n_events, summary FROM identity_snapshots WHERE month=?", (month,)
            ).fetchone()
    except Exception as e:
        return f"DB-Fehler: {e}"
    if not row:
        return "Kein Snapshot gefunden."
    kw_json, tp_json, sent, n_events, summary = row
    try:
        keywords = dict(json.loads(kw_json or "{}"))
    except Exception:
        keywords = {}
    try:
        topics = dict(json.loads(tp_json or "{}"))
    except Exception:
        topics = {}
    drift = compute_identity_drift()
    lines = [f"# Monats-Rueckblick {month}", "",
             f"{n_events} Ereignisse, Stimmungsbilanz {sent:+.2f}.", ""]
    if summary:
        lines += [summary, ""]
    if topics:
        lines.append("## Themen")
        lines.append("")
        for t, n in sorted(topics.items(), key=lambda kv: -kv[1])[:10]:
            lines.append(f"- {t} ({n})")
        lines.append("")
    if keywords:
        lines.append("## Woerter die haeufig fielen")
        lines.append("")
        lines.append(", ".join(f"{k} ({n})" for k, n in
                                sorted(keywords.items(), key=lambda kv: -kv[1])[:15]))
        lines.append("")
    if drift:
        lines.append(f"## Veraendert gegenueber {drift['previous_month']}")
        lines.append("")
        if drift["new_keywords"]:
            lines.append("Neu dazugekommen: " + ", ".join(drift["new_keywords"]))
        if drift["fallen_keywords"]:
            lines.append("Deutlich seltener: " + ", ".join(drift["fallen_keywords"]))
        lines.append(f"Stimmung verschoben um {drift['sentiment_shift']:+.2f}.")
        lines.append("")
    folder = os.path.join(DEV_FOLDER, "Monats-Rueckblick")
    try:
        os.makedirs(folder, exist_ok=True)
        full = os.path.join(folder, f"{month}.md")
        with open(full, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        if VAULT_ROOT:
            try:
                _track_murdock_vault_write(
                    os.path.relpath(full, VAULT_ROOT).replace(os.sep, "/"))
            except Exception:
                pass
    except Exception as e:
        return f"Schreibfehler: {e}"
    return f"Monats-Rueckblick {month} geschrieben ({n_events} Ereignisse)"


async def _identity_drift_loop():
    """Daily 05:00 — wenn neuer Monat begonnen hat, Snapshot des Vormonats."""
    while True:
        try:
            now = time.localtime()
            if now.tm_hour == 5 and now.tm_min < 5:
                # Snapshot fuer den aktuellen Monat (Daten bisher)
                result = take_identity_snapshot()
                if result.get("status") == "ok":
                    drift = compute_identity_drift()
                    if drift:
                        msg = (f"identity-snapshot {result['month']}: {result['n_events']} events, "
                               f"sent {result.get('sent_balance')}; drift vs {drift['previous_month']}: "
                               f"new={drift['new_keywords'][:3]}, fallen={drift['fallen_keywords'][:3]}")
                        print(f"[identity] {msg}", flush=True)
                await asyncio.sleep(360)
            else:
                await asyncio.sleep(180)
        except asyncio.CancelledError:
            return
        except Exception as e:
            print(f"[identity-loop] err: {e}", flush=True)
            await asyncio.sleep(600)


# ===========================================================================
# === Layer 30: Predictive Avoidance — eingreifen BEVOR Locke bereut ========
# ===========================================================================
# Negativ-Consequents — Actions/Mood-States, deren Eintreten regret-rate hoch ist.
_NEGATIVE_CONSEQUENTS = {
    "MOOD_LOG_LOW", "regret_signal", "frust", "mood-low", "erschoepfung",
    "user_complaint",
}
# Antecedents die wir aktiv beobachten (aktuell aktive Actions). action_log
# muss aktive Marker dafuer enthalten.
_RISK_ANTECEDENTS = {
    "STREAM_BRAIN": {"window_min": 180, "min_active_min": 90,
                      "desc": "Stream-Brain laeuft schon laenger als 1.5h"},
    "SCREEN_WATCH": {"window_min": 180, "min_active_min": 120,
                      "desc": "Screen-Watch laeuft schon laenger als 2h"},
    "VISION_TOGGLE": {"window_min": 240, "min_active_min": 180,
                       "desc": "Vision laeuft schon laenger als 3h"},
}


def _recent_action_active_duration(action_type: str, window_min: int = 240) -> int:
    """Schaetzt grob wie lange eine 'mode'-artige Action aktiv ist (in min).
    Nimmt letzten Toggle-Eintrag im action_log und schaut auf Payload."""
    try:
        cutoff = int(time.time()) - window_min * 60
        with _db_lock:
            row = _db.execute(
                "SELECT ts, payload FROM action_log "
                "WHERE action_type=? AND ts >= ? ORDER BY ts DESC LIMIT 1",
                (action_type, cutoff),
            ).fetchone()
        if not row:
            return 0
        ts, payload = row
        # Wenn payload "off"/"aus"/"stop", dann nicht aktiv
        if payload and any(w in payload.lower() for w in ("off", "aus", "stop")):
            return 0
        return max(0, int((time.time() - ts) / 60))
    except Exception:
        return 0


def predict_regret_intervention() -> dict | None:
    """Schaut auf aktuelle State + Causal-Links: gibt es jetzt einen aktiven
    Antecedent, der mit hoher Probability zu einem negativen Consequent fuehrt?
    Returns intervention-dict oder None."""
    # 1) Lange laufende Mode-Actions (z.B. Stream-Brain >90min) sind eigenstaendige Risiko-Trigger
    risks = []
    for at, cfg in _RISK_ANTECEDENTS.items():
        active_min = _recent_action_active_duration(at, cfg["window_min"])
        if active_min >= cfg["min_active_min"]:
            risks.append({
                "antecedent": at,
                "active_min": active_min,
                "desc": cfg["desc"],
                "prob": 0.65,  # heuristischer base-rate
                "source": "duration",
            })
    # 2) Causal-Links zu negativen Consequents
    try:
        with _db_lock:
            recent_actions = _db.execute(
                "SELECT DISTINCT action_type FROM action_log "
                "WHERE ts >= ? ORDER BY ts DESC LIMIT 10",
                (int(time.time()) - 30 * 60,),  # letzte 30min
            ).fetchall()
        for (at,) in recent_actions:
            cons = causal_top_consequents(at, limit=5, min_prob=0.50)
            for c in cons:
                # Wenn Consequent als negativ markiert (heuristisch)
                cl = c["consequent"].lower()
                if any(n.lower() in cl for n in _NEGATIVE_CONSEQUENTS):
                    risks.append({
                        "antecedent": at, "consequent": c["consequent"],
                        "prob": c["probability"], "source": "causal_link",
                        "desc": f"Nach '{at}' folgt '{c['consequent']}' in {c['probability']*100:.0f}% der Faelle",
                    })
    except Exception as e:
        print(f"[avoidance] causal scan err: {e}", flush=True)
    # 3) Mood-Trend: wenn letzte 2 mood_logs absteigend
    try:
        with _db_lock:
            mlogs = _db.execute(
                "SELECT ts, payload FROM action_log WHERE action_type='MOOD_LOG' "
                "ORDER BY ts DESC LIMIT 2"
            ).fetchall()
        if len(mlogs) == 2:
            def lvl(p):
                m = re.match(r"(\d+)", (p or "").strip())
                return int(m.group(1)) if m else 5
            cur, prev = lvl(mlogs[0][1]), lvl(mlogs[1][1])
            if prev - cur >= 2 and cur <= 4 and (time.time() - mlogs[0][0]) < 4 * 3600:
                risks.append({
                    "antecedent": "mood_trajectory",
                    "desc": f"Mood gefallen von {prev}/10 auf {cur}/10 in den letzten Stunden",
                    "prob": 0.6, "source": "mood_trend",
                })
    except Exception:
        pass
    if not risks:
        return None
    # Pick highest-prob risk
    risks.sort(key=lambda r: r["prob"], reverse=True)
    top = risks[0]
    # Anti-Spam: kein zweiter Intervention in derselben Stunde
    try:
        with _db_lock:
            recent = _db.execute(
                "SELECT COUNT(*) FROM interventions_log WHERE ts >= ?",
                (int(time.time()) - 3600,),
            ).fetchone()[0]
        if recent > 0:
            return None
    except Exception:
        pass
    return top


async def _fire_predictive_intervention(risk: dict):
    """Generiere + sprich eine vorbeugende Intervention."""
    exceeded, reason = is_layer_budget_exceeded("planner")
    if exceeded:
        print(f"  [avoidance] cost-gated: {reason}", flush=True)
        return
    seed = (
        f"Du erkennst gerade ein erhoehtes Regret-Risiko fuer {USER_NAME}: "
        f"{risk['desc']} (prob {risk.get('prob', 0):.2f}). "
        f"Sprich es kurz und konkret an, OHNE moralisierenden Ton, mit konkretem "
        f"Loesungsvorschlag (Pause, Wechsel, Reflexion). Max 2 Saetze. {USER_NAME} "
        f"darf 'lass mich' antworten — dann akzeptier es."
    )
    try:
        # Gleicher Fehler wie bei der Selbst-Initiative: Liste + String.
        sys_prompt = get_system_blocks() + [{"type": "text", "text":
            "\n\nPREDICTIVE-AVOIDANCE-MODUS: Du intervenierst PROAKTIV bevor "
            f"{USER_NAME} etwas tut was er bereut. Warm, konkret, nicht belehrend."
        }]
        resp = await ai.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=180,
            system=sys_prompt,
            messages=[{"role": "user", "content": seed}],
        )
        log_api_usage("predictive_avoidance", "claude-haiku-4-5-20251001", resp.usage)
        text = resp.content[0].text.strip()
        text, _ = extract_action(text)
        text = await validate_voice(text)
        if not text:
            return
        audio = await synthesize_speech(text)
        append_to_conversation("user_local", "assistant", text)
        await broadcast({
            "type": "response",
            "text": text,
            "audio": base64.b64encode(audio).decode("utf-8") if audio else "",
            "audio_format": tts_audio_format(),
        })
        try:
            with _db_lock:
                _db.execute(
                    "INSERT INTO interventions_log(ts, causal_basis, risk_score, "
                    "intervention_text, outcome) VALUES(?,?,?,?,?)",
                    (int(time.time()), json.dumps(risk, ensure_ascii=False),
                     float(risk.get("prob", 0)), text[:400], "pending"),
                )
        except Exception as e:
            print(f"[avoidance] log err: {e}", flush=True)
        print(f"  [avoidance] fired: {risk['source']} ({risk['desc'][:60]})", flush=True)
    except Exception as e:
        print(f"  [avoidance] err: {e}", flush=True)


async def _predictive_avoidance_loop():
    """Alle 10min: pruefe ob jetzt eine Intervention sinnvoll waere. Gating
    identisch zu Outbound (idle-Min, daily-cap, no-stream-conflict)."""
    await asyncio.sleep(120)  # initial delay
    while True:
        try:
            # Erbe Outbound-Gates (Cost, Speaking, Pause)
            ok, reason = _outbound_check_gates()
            if not ok:
                await asyncio.sleep(600)
                continue
            risk = predict_regret_intervention()
            if risk:
                await _fire_predictive_intervention(risk)
        except asyncio.CancelledError:
            return
        except Exception as e:
            print(f"[avoidance-loop] err: {e}", flush=True)
        await asyncio.sleep(600)


def broker_decide(user_text: str, session_id: str) -> dict:
    """Decision-Broker: nimmt alle Layer-Outputs, scoret Konflikte, returnt
    EINE kohaerente Entscheidung. Heuristisch — kein LLM-Call. Reduziert die
    Stueckwerk-Layer zu einem Ton-Stab.

    Returns: {
        focus, suppress, voice_style, max_length_chars, allow_curiosity,
        allow_recall, reasoning, weights
    }"""
    now = int(time.time())
    msg_len = len(user_text or "")
    hour = time.localtime().tm_hour
    mood = current_user_mood(window_h=12)
    tom = tom_get_all()
    is_streaming = bool(_stream_live_state.get("live"))

    # Default-Decision
    d = {
        "focus": "respond_normal",
        "suppress": [],
        "voice_style": "neutral",
        "max_length_chars": 400,
        "allow_curiosity": True,
        "allow_recall": True,
        "reasoning": [],
        "weights": {},
    }

    flow_state = tom.get("flow_state", {}).get("value", "")
    flow_conf = tom.get("flow_state", {}).get("confidence", 0)
    cog_load = tom.get("cognitive_load", {}).get("value", "")
    cog_conf = tom.get("cognitive_load", {}).get("confidence", 0)
    energy = tom.get("energy", {}).get("value", "")
    energy_conf = tom.get("energy", {}).get("confidence", 0)

    # Rule 1: high flow + technical short message -> dont interrupt, keep terse
    if flow_state == "high" and flow_conf >= 6 and msg_len < 100:
        d["max_length_chars"] = 120
        d["allow_curiosity"] = False
        d["allow_recall"] = False
        d["suppress"].append("curiosity")
        d["suppress"].append("episodic_recall")
        d["reasoning"].append(f"flow_state=high (conf {flow_conf}) + short msg ({msg_len}) -> terse, no interruption")
        d["weights"]["flow_state"] = flow_conf

    # Rule 2: high cognitive_load -> brief
    if cog_load == "high" and cog_conf >= 5:
        d["max_length_chars"] = min(d["max_length_chars"], 150)
        d["allow_curiosity"] = False
        if "curiosity" not in d["suppress"]:
            d["suppress"].append("curiosity")
        d["reasoning"].append(f"cognitive_load=high (conf {cog_conf}) -> max 150 chars, no curiosity")
        d["weights"]["cognitive_load"] = cog_conf

    # Rule 3: low energy / low mood -> warm + soft tone
    if energy == "low" and energy_conf >= 5:
        d["voice_style"] = "warm_soft"
        d["reasoning"].append(f"energy=low (conf {energy_conf}) -> waermere Tonalitaet")
        d["weights"]["energy"] = energy_conf
    elif mood["state"] == "low":
        d["voice_style"] = "warm_soft"
        d["reasoning"].append(f"mood-Signal niedrig ({mood['top_signal'][:60]}) -> waermer")
        d["weights"]["mood_low"] = 5

    # Rule 4: high energy / mood high -> energetic
    if energy == "high" and energy_conf >= 5 and d["voice_style"] == "neutral":
        d["voice_style"] = "energetic"
        d["reasoning"].append("energy=high -> energischer Ton")

    # Rule 5: Goal-Konflikt-Check: if user_text touches an active goal as conflict
    try:
        with _db_lock:
            goals = _db.execute(
                "SELECT name, description FROM goals WHERE paused=0"
            ).fetchall()
        text_low = user_text.lower()
        for n, desc in goals:
            # naive substring match — wenn user_text Goal-Keywords enthaelt
            desc_low = (desc or "").lower()
            goal_keys = set((n.replace("_", " ") + " " + desc_low).split())
            user_words = set(text_low.split())
            overlap = goal_keys & user_words
            if len(overlap) >= 1 and len(n) >= 4:
                d["focus"] = f"goal_aligned:{n}"
                d["reasoning"].append(f"User-Text trifft Goal '{n}' (overlap: {sorted(overlap)[:3]})")
                d["weights"][f"goal_{n}"] = 7
                break
    except Exception:
        pass

    # Rule 6: bei Stream live + Stream-Brain on -> kuerzere Antworten
    if is_streaming and _stream_brain_active:
        d["max_length_chars"] = min(d["max_length_chars"], 200)
        d["reasoning"].append("stream_live + brain_on -> 200 chars max (Chat-pacing)")

    # Rule 7: Late-Hour (>23h) + niedriges Mood -> kein Curiosity, Wind-Down-Modus
    if hour >= 23 and (energy == "low" or mood["state"] == "low"):
        d["allow_curiosity"] = False
        if "curiosity" not in d["suppress"]:
            d["suppress"].append("curiosity")
        d["voice_style"] = "warm_soft"
        d["reasoning"].append(f"23h+ und low-energy -> wind-down, keine Curiosity")

    # Rule 8: regret-rate hoch in den letzten 7d fuer eine spezifische Action -> warn
    try:
        cutoff = now - 7 * 86400
        with _db_lock:
            r = _db.execute(
                "SELECT COUNT(*) FROM regret_log WHERE ts >= ?", (cutoff,)
            ).fetchone()
        if r and r[0] >= 5:
            d["reasoning"].append(f"Regret-Count letzte 7d hoch ({r[0]}) — defensiver agieren")
    except Exception:
        pass

    # Rule 9: LLM-as-Judge-Feedback — letzte 10 Critiques
    try:
        cr = recent_critique_summary(limit=10, max_age_h=48)
        if cr["n"] >= 3:
            if cr["intrusive"] >= 3.8:
                d["allow_curiosity"] = False
                if "curiosity" not in d["suppress"]:
                    d["suppress"].append("curiosity")
                d["max_length_chars"] = min(d["max_length_chars"], 180)
                d["reasoning"].append(
                    f"judge: avg intrusive {cr['intrusive']:.1f}/5 (n={cr['n']}) -> kuerzer, keine Curiosity"
                )
                d["weights"]["judge_intrusive"] = 7
            if cr["repetitive"] >= 3.8:
                d["max_length_chars"] = min(d["max_length_chars"], 200)
                d["reasoning"].append(
                    f"judge: avg repetitive {cr['repetitive']:.1f}/5 -> Wiederholungen vermeiden, knapper"
                )
                d["weights"]["judge_repetitive"] = 6
            if cr["helpful"] <= 2.5:
                d["reasoning"].append(
                    f"judge: avg helpful nur {cr['helpful']:.1f}/5 -> direkter zur Sache, weniger Drumherum"
                )
                d["weights"]["judge_helpful"] = 6
            if cr["tone"] <= 2.5:
                d["voice_style"] = "neutral"
                d["reasoning"].append(
                    f"judge: avg tone {cr['tone']:.1f}/5 -> auf neutralen, kurzen Ton zurueck"
                )
                d["weights"]["judge_tone"] = 7
    except Exception as e:
        print(f"[broker] judge-rule err: {e}", flush=True)

    # Rule 10: External Signals — system_load + calendar_pressure aus ToM
    try:
        sys_load = tom.get("system_load", {}).get("value", "")
        sys_conf = tom.get("system_load", {}).get("confidence", 0)
        cal = tom.get("calendar_pressure", {}).get("value", "")
        cal_conf = tom.get("calendar_pressure", {}).get("confidence", 0)
        if sys_load == "high" and sys_conf >= 5:
            d["max_length_chars"] = min(d["max_length_chars"], 200)
            d["reasoning"].append(f"system_load=high -> System unter Last, kuerzere Antworten")
            d["weights"]["system_load"] = sys_conf
        if cal == "imminent":
            d["max_length_chars"] = min(d["max_length_chars"], 140)
            d["allow_curiosity"] = False
            if "curiosity" not in d["suppress"]:
                d["suppress"].append("curiosity")
            d["reasoning"].append(f"calendar=imminent (naechster Termin <30min) -> sehr knapp, keine Themen-Eroeffnung")
            d["weights"]["calendar_imminent"] = 8
        elif cal == "high" and cal_conf >= 5:
            d["max_length_chars"] = min(d["max_length_chars"], 220)
            d["reasoning"].append(f"calendar=high ({tom.get('calendar_pressure',{}).get('evidence','')[:60]}) -> straffer")
            d["weights"]["calendar_high"] = cal_conf
    except Exception as e:
        print(f"[broker] external-rule err: {e}", flush=True)

    # Rule 11: Counterfactual-Match — bessere Antwort aus Replay verfuegbar
    try:
        cf = counterfactual_lookup(user_text, min_sim=0.80)
        if cf:
            d["reasoning"].append(
                f"counterfactual: aehnliche frueh. Anfrage gefunden (sim {cf['similarity']}) — "
                f"bessere Antwort vorgemerkt: '{cf['alternative'][:60]}'"
            )
            d["weights"]["counterfactual"] = 6
            d.setdefault("_extras", {})["counterfactual"] = cf
    except Exception as e:
        print(f"[broker] counterfactual-rule err: {e}", flush=True)

    # Rule 12: Multi-Hypothesis-Fallback (Layer 20) — wenn Judge-Avg schlecht,
    # promote eine Alternative fuer den dominantesten ToM-Key
    try:
        cr_for_alt = recent_critique_summary(limit=10, max_age_h=48)
        if cr_for_alt.get("n", 0) >= 5:
            for key in ("flow_state", "cognitive_load", "energy"):
                alt = broker_consider_alternatives(key, cr_for_alt)
                if alt:
                    d["reasoning"].append(
                        f"multi-hyp: judge unzufrieden mit '{key}={tom.get(key,{}).get('value','?')}' "
                        f"— versuche Alt '{alt['value']}' (eff_conf {alt['eff_confidence']})"
                    )
                    d["weights"]["multi_hypothesis"] = 5
                    d.setdefault("_extras", {})["promote_alt"] = {"key": key, "id": alt["id"]}
                    break
    except Exception as e:
        print(f"[broker] multi-hyp err: {e}", flush=True)

    # Rule 13: Causal-Forward-Prediction (Layer 24) — wenn letzte Action eine
    # bekannte Antecedent ist, hint kommendes Folgeverhalten
    try:
        with _db_lock:
            last = _db.execute(
                "SELECT action_type FROM action_log ORDER BY ts DESC LIMIT 1"
            ).fetchone()
        if last:
            cons = causal_top_consequents(last[0], limit=2, min_prob=0.45)
            if cons:
                cons_str = ", ".join(f"{c['consequent']}({c['probability']})" for c in cons)
                d["reasoning"].append(
                    f"causal: nach '{last[0]}' folgt oft {cons_str}"
                )
                d.setdefault("_extras", {})["causal"] = cons
    except Exception as e:
        print(f"[broker] causal err: {e}", flush=True)

    # Rule 14: Active Experiment (Layer 22) — variiere einen Parameter zur Messung
    try:
        variant = experiment_apply(d)
        if variant:
            d["weights"]["experiment"] = 4
    except Exception as e:
        print(f"[broker] experiment err: {e}", flush=True)

    if not d["reasoning"]:
        d["reasoning"].append("keine spezifischen Signale — Defaults")

    # Log
    try:
        with _db_lock:
            _db.execute(
                "INSERT INTO broker_log(ts, session_id, user_excerpt, decision_json) "
                "VALUES(?,?,?,?)",
                (now, session_id, (user_text or "")[:120], json.dumps(d, ensure_ascii=False)),
            )
    except Exception as e:
        print(f"[broker] log err: {e}", flush=True)
    return d


def broker_block(decision: dict) -> str:
    """Format Broker-Entscheidung als System-Prompt-Block."""
    if not decision:
        return ""
    parts = [
        f"focus: {decision['focus']}",
        f"voice_style: {decision['voice_style']}",
        f"max_length: {decision['max_length_chars']} chars",
        f"allow_curiosity: {decision['allow_curiosity']}",
        f"allow_recall: {decision['allow_recall']}",
    ]
    if decision["suppress"]:
        parts.append(f"suppress: {', '.join(decision['suppress'])}")
    reasoning = "; ".join(decision["reasoning"][:3])
    out = (
        "\n\nDECISION-BROKER-ENTSCHEIDUNG (gilt fuer DIESE Antwort, befolge sie strikt):\n"
        + " | ".join(parts)
        + f"\nReasoning: {reasoning}"
    )
    # Counterfactual-Hint inline anhaengen, falls vorhanden
    cf = (decision.get("_extras") or {}).get("counterfactual")
    if cf:
        out += (
            f"\nCOUNTERFACTUAL-HINWEIS (aus naechtl. Replay): bei aehnlicher frueh. "
            f"Anfrage ('{cf['user_text'][:80]}') waere eine bessere Antwort gewesen: "
            f"'{cf['alternative'][:200]}'. Begruendung: {cf['critique'][:120]}. "
            f"Wenn das hier passt, orientiere dich daran — nicht woertlich kopieren."
        )
    return out


def curiosity_check(max_questions: int = 3) -> list[dict]:
    """Identifiziert Murdocks eigene Wissens-Luecken — gibt Liste mit Fragen
    zurueck die er stellen koennte. Sortiert nach Priority. Quellen:
    (a) stale session_state Keys (>14d nicht beruehrt)
    (b) Goals mit progress_count=0 und >7d alt
    (c) Goals mit letztem Progress >14d (drift)
    (d) ToM-Keys mit niedriger Konfidenz (<5) oder fehlend
    (e) Followups die seit >7d offen aber nicht angesprochen
    Returns: [{priority, kind, question, ref}, ...] geordnet by priority desc."""
    now = int(time.time())
    out = []

    # (a) stale state
    try:
        with _db_lock:
            stale_state = _db.execute(
                "SELECT key, value, updated_at FROM session_state "
                "WHERE updated_at < ? AND updated_at > ?",
                (now - 14 * 86400, now - 90 * 86400),
            ).fetchall()
        for k, v, ts in stale_state[:3]:
            age_d = int((now - ts) / 86400)
            out.append({
                "priority": 5 + min(5, age_d // 10),
                "kind": "stale_state",
                "question": f"Bei '{k}' ist seit {age_d}d kein Update — passt der Stand noch? ('{v[:60]}')",
                "ref": k,
            })
    except Exception:
        pass

    # (b/c) goal-drift
    try:
        with _db_lock:
            goals = _db.execute(
                "SELECT name, last_progress_at, progress_count, created_at FROM goals "
                "WHERE paused=0"
            ).fetchall()
        for n, lp, pc, ca in goals:
            if pc == 0 and now - ca > 7 * 86400:
                age_d = int((now - ca) / 86400)
                out.append({
                    "priority": 7,
                    "kind": "goal_no_signal",
                    "question": f"Goal '{n}' hat seit {age_d}d kein Progress-Signal — wo stehst du?",
                    "ref": n,
                })
            elif lp and now - lp > 14 * 86400 and pc > 0:
                age_d = int((now - lp) / 86400)
                out.append({
                    "priority": 6,
                    "kind": "goal_drift",
                    "question": f"Goal '{n}': letzter Progress vor {age_d}d. Noch dran?",
                    "ref": n,
                })
    except Exception:
        pass

    # (d) ToM-Keys mit niedriger Konfidenz
    try:
        tom = tom_get_all()
        missing = [k for k in _TOM_KEYS if k not in tom]
        low_conf = [(k, v["confidence"]) for k, v in tom.items()
                    if k in _TOM_KEYS and v["confidence"] < 5]
        if missing or low_conf:
            for k in missing[:1]:
                out.append({
                    "priority": 4,
                    "kind": "tom_missing",
                    "question": f"Wie wuerdest du dein aktuelles {k.replace('_', ' ')} einschaetzen?",
                    "ref": k,
                })
            for k, c in low_conf[:1]:
                out.append({
                    "priority": 3,
                    "kind": "tom_lowconf",
                    "question": f"Ich bin mir bei deinem {k.replace('_', ' ')} nicht sicher (conf {c}/10) — wie ist es gerade?",
                    "ref": k,
                })
    except Exception:
        pass

    # (e) alte offene Followups (>7d)
    try:
        old_fs = followup_open(limit=10, max_age_days=60)
        for fid, ts, q, c in old_fs:
            if now - ts > 7 * 86400:
                out.append({
                    "priority": 5,
                    "kind": "old_followup",
                    "question": q,
                    "ref": str(fid),
                })
    except Exception:
        pass

    out.sort(key=lambda x: x["priority"], reverse=True)
    return out[:max_questions]


_continuous_vision_enabled = False
_continuous_vision_last_hash = None
_continuous_vision_interval_s = 300  # 5 Min default
_continuous_vision_min_diff = 0.04  # min Pixel-Aenderung vor neuem Vision-Call


def continuous_vision_toggle(state: str | None = None) -> str:
    """on / off / status. Default tunable: vision_continuous_enabled in tunables."""
    global _continuous_vision_enabled
    s = (state or "").lower().strip()
    if s in ("on", "an", "ein", "true", "1"):
        _continuous_vision_enabled = True
        tunable_set("vision_continuous_enabled", 1, reason="manual on")
        return "Continuous Vision an — ab jetzt 5-Min-Screenshot-Tagging."
    if s in ("off", "aus", "false", "0"):
        _continuous_vision_enabled = False
        tunable_set("vision_continuous_enabled", 0, reason="manual off")
        return "Continuous Vision aus."
    return f"Continuous Vision: {'an' if _continuous_vision_enabled else 'aus'}"


def _screen_signature() -> tuple[float, bytes]:
    """Tuple (similarity_to_last, jpeg_bytes). similarity ist Pixel-Diff zum
    letzten Frame: 0=identisch, 1=komplett anders."""
    import base64 as _b64
    from screen_capture import capture_screen
    try:
        from PIL import Image
        import hashlib as _hashlib
    except Exception:
        return 1.0, b""
    try:
        png = capture_screen()
        # Compute perceptual hash (downscale + grayscale + threshold)
        img = Image.open(io.BytesIO(png)).convert("L").resize((32, 32), Image.LANCZOS)
        avg = sum(img.getdata()) // (32 * 32)
        bits = bytes(1 if px > avg else 0 for px in img.getdata())
        h = _hashlib.md5(bits).hexdigest()
        global _continuous_vision_last_hash
        diff = 1.0
        if _continuous_vision_last_hash:
            # rough hamming-ish diff via xor + popcount
            old_bits = _continuous_vision_last_hash
            mismatches = sum(1 for a, b in zip(bits, old_bits) if a != b)
            diff = mismatches / max(1, len(bits))
        _continuous_vision_last_hash = bits
        return diff, png
    except Exception as e:
        print(f"[vision-cont] capture err: {e}", flush=True)
        return 1.0, b""


async def _continuous_vision_loop():
    """Background: alle _interval Sekunden Screenshot. Wenn signifikante
    Aenderung gegen letztes Bild + nicht idle (recent user_speech in 60min ODER
    stream live) -> Claude Vision Tagging -> flag_moment(source='vision_ambient')."""
    global _continuous_vision_enabled
    # Initial state aus tunables laden
    if tunable_get("vision_continuous_enabled", 0) >= 0.5:
        _continuous_vision_enabled = True
    while True:
        await asyncio.sleep(_continuous_vision_interval_s)
        if not _continuous_vision_enabled:
            continue
        if _paused:
            continue
        # Gating: nur tagsueber/aktiv. Recent user_speech innerhalb 60min ODER live
        recent_active = (_last_user_speech_ts and
                         (time.time() - _last_user_speech_ts) < 3600)
        is_live = _stream_live_state.get("live", False)
        if not (recent_active or is_live):
            continue
        try:
            diff, jpeg = _screen_signature()
            if not jpeg:
                continue
            if diff < _continuous_vision_min_diff:
                # nichts hat sich geaendert
                continue
            print(f"[vision-cont] diff={diff:.3f}, tagging screen via Vision", flush=True)
            import base64 as _b64
            b64 = _b64.b64encode(jpeg).decode("utf-8")
            sys_prompt = (
                "Du bist ein Activity-Tagger. Schau das Screenshot an und antworte STRIKT "
                "in diesem Format (eine Zeile pro Feld):\n"
                "ACTIVITY: <coding|gaming|streaming|browsing|chatting|writing|reading|video|design|other>\n"
                "FOCUS: <kurz-was passiert, max 80 Zeichen>\n"
                "ENERGY: <low|neutral|high> (geschaetzt aus Bildschirm-Aktivitaet)\n"
                "Keine weitere Antwort. Wenn der Schirm leer/lock/dunkel ist: ACTIVITY=other FOCUS=idle/locked"
            )
            content = [
                {"type": "image",
                 "source": {"type": "base64", "media_type": "image/jpeg", "data": b64}},
                {"type": "text", "text": "Screenshot."},
            ]
            try:
                resp = await ai.messages.create(
                    model="claude-haiku-4-5-20251001",
                    max_tokens=120,
                    system=sys_prompt,
                    messages=[{"role": "user", "content": content}],
                )
                text = resp.content[0].text.strip()
            except Exception as e:
                print(f"[vision-cont] LLM err: {e}", flush=True)
                continue
            # Parse
            act = re.search(r"ACTIVITY:\s*(\w+)", text)
            focus = re.search(r"FOCUS:\s*(.+)", text)
            energy = re.search(r"ENERGY:\s*(\w+)", text)
            activity = (act.group(1).lower() if act else "other").strip()
            focus_t = (focus.group(1).strip() if focus else "")[:80]
            energy_t = (energy.group(1).lower() if energy else "neutral").strip()
            if activity == "other" and not focus_t:
                continue  # nichts spannendes
            summary = f"[{activity}] {focus_t}".strip()
            intensity = 4
            if energy_t == "high":
                intensity = 6
            elif energy_t == "low":
                intensity = 5
            flag_moment(
                "vision_ambient",
                summary,
                intensity=intensity,
                topic=f"vision-{activity}",
            )
            print(f"[vision-cont] flagged: {summary}", flush=True)
        except Exception as e:
            print(f"[vision-cont] loop err: {e}", flush=True)


async def reflective_self_review(window_days: int = 7, n_pairs: int = 20) -> int:
    """Murdock liest seine letzten n_pairs Assistant-Antworten plus die folgende
    User-Reaktion, schickt's an Haiku mit Self-Review-Prompt, parsed LESSON-Lines
    und schreibt sie via murdock_learn(). Returns Anzahl gelernter Lessons."""
    cutoff = int(time.time()) - window_days * 86400
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT id, role, content, ts FROM messages "
                "WHERE ts >= ? ORDER BY ts ASC LIMIT 200",
                (cutoff,),
            ).fetchall()
    except Exception as e:
        print(f"[self-review] query err: {e}", flush=True)
        return 0
    if len(rows) < 10:
        return 0
    pairs = []
    last_assistant = None
    for _, role, content, ts in rows:
        if role == "assistant":
            last_assistant = (ts, content)
        elif role == "user" and last_assistant:
            pairs.append({
                "ts": last_assistant[0],
                "assistant": last_assistant[1][:400],
                "user_reaction": content[:200],
                "latency_s": ts - last_assistant[0],
            })
            last_assistant = None
    pairs = pairs[-n_pairs:]
    if len(pairs) < 5:
        return 0
    block = "\n\n".join(
        f"[{time.strftime('%a %H:%M', time.localtime(p['ts']))}, "
        f"+{p['latency_s']}s] MURDOCK: {p['assistant']}\nLOCKE_REACT: {p['user_reaction']}"
        for p in pairs
    )
    sys_prompt = (
        "Du bist Murdock-Meta — du reviewst Murdocks letzte Antworten gegen Lockes "
        "Reaktion. Such MUSTER (nicht Einzelfaelle) wo Murdock daneben lag: zu lang/"
        "kurz, falscher Ton, ignoriertes Signal, unbestaetigte Annahme. Generiere "
        "1-3 konkrete Self-Lessons im Format:\n"
        "LESSON: <konkrete Verhaltensregel> | CONF: <1-10>\n"
        "Nichts emoji, nichts wertend, kurz und Verhaltens-spezifisch. Bei klarem "
        "Negativ-Signal (Locke korrigiert/unterbricht) hohe conf (7-9). Bei vagem "
        "Signal niedrig (4-5). Wenn alles ok war: 'LESSON: Aktuelle Linie passt, "
        "weiter so | CONF: 6' EINMAL."
    )
    try:
        resp = await ai.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=600,
            system=sys_prompt,
            messages=[{"role": "user", "content":
                       f"Review-Material ({len(pairs)} Antwort-Paare aus {window_days}d):\n\n"
                       + block}],
        )
        text = resp.content[0].text.strip()
    except Exception as e:
        print(f"[self-review] LLM err: {e}", flush=True)
        return 0
    n_added = 0
    for line in text.split("\n"):
        m = re.match(r"\s*LESSON:\s*(.+?)\s*\|\s*CONF:\s*(\d+)", line, re.IGNORECASE)
        if not m:
            continue
        lesson = m.group(1).strip()
        conf = int(m.group(2))
        if len(lesson) < 5 or "aktuelle linie passt" in lesson.lower():
            continue
        murdock_learn(lesson, conf)
        n_added += 1
    print(f"[self-review] {n_added} Self-Lessons gelernt", flush=True)
    return n_added


async def mine_critique_lessons(window_days: int = 7, min_cluster: int = 3,
                                 max_lessons: int = 3) -> int:
    """Die Judge-Kritiken sind das dichteste Feedback das Murdock hat: zu jeder
    Antwort eine Bewertung plus konkreter Verbesserungsvorschlag. Ausgewertet
    wurden bisher nur die Zahlen (Broker-Schwellen), der Vorschlagstext nie.
    Hier werden die Vorschlaege schwach bewerteter Antworten semantisch
    geclustert; jedes Muster das >= min_cluster mal auftaucht wird zu einer
    Lesson. Verarbeitete Zeilen bekommen mined_at gesetzt. Returns #Lessons."""
    exceeded, reason = is_layer_budget_exceeded("judge")
    if exceeded:
        print(f"[critique-mining] cost-gated: {reason}", flush=True)
        return 0
    cutoff = int(time.time()) - window_days * 86400
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT id, suggestion, rating_helpful, rating_intrusive, "
                "rating_repetitive, rating_tone, reply_excerpt FROM critique_log "
                "WHERE ts >= ? AND mined_at = 0 AND TRIM(suggestion) != '' AND ("
                # Belegt: Locke hat korrigiert oder ist ausgestiegen
                "observed IN ('corrected','dropped') OR "
                # oder der Judge ist deutlich unzufrieden
                "rating_helpful <= 2 OR rating_intrusive >= 4 OR "
                "rating_repetitive >= 4 OR rating_tone <= 2) "
                "ORDER BY CASE observed WHEN 'corrected' THEN 0 WHEN 'dropped' THEN 1 "
                "ELSE 2 END, ts DESC LIMIT 200",
                (cutoff,),
            ).fetchall()
    except Exception as e:
        print(f"[critique-mining] sql err: {e}", flush=True)
        return 0
    if len(rows) < min_cluster:
        return 0
    texts = [(r[1] or "").strip() for r in rows]
    try:
        blobs = await asyncio.get_running_loop().run_in_executor(
            None, embed_many, texts)
    except Exception as e:
        print(f"[critique-mining] embed err: {e}", flush=True)
        return 0
    min_sim = tunable_get("critique_cluster_min_sim", 0.72)
    clusters: list[dict] = []
    for i, blob in enumerate(blobs):
        if not blob:
            continue
        for c in clusters:
            if cosine_sim_bytes(blob, blobs[c["seed"]]) >= min_sim:
                c["members"].append(i)
                break
        else:
            clusters.append({"seed": i, "members": [i]})
    qualifying = sorted((c for c in clusters if len(c["members"]) >= min_cluster),
                        key=lambda c: len(c["members"]), reverse=True)[:max_lessons]
    if not qualifying:
        print(f"[critique-mining] {len(rows)} offene Kritiken, kein Cluster "
              f">= {min_cluster}", flush=True)
        return 0
    blocks = []
    for n, c in enumerate(qualifying, start=1):
        sample = [texts[i] for i in c["members"]][:8]
        blocks.append(f"MUSTER {n} ({len(c['members'])}x beobachtet):\n"
                      + "\n".join(f"  - {t[:160]}" for t in sample))
    sys_prompt = (
        "Du bist Murdock-Meta. Unten stehen Gruppen von Verbesserungs-Vorschlaegen, "
        "die ein Kritik-Modell zu Murdocks schwach bewerteten Antworten geschrieben "
        "hat. Jede Gruppe ist ein wiederkehrendes Muster. Formuliere pro Gruppe "
        "GENAU EINE konkrete Verhaltensregel fuer Murdock — im Imperativ, "
        "handlungsfaehig, ohne Wertung, ohne Emoji, max 160 Zeichen.\n"
        "Format pro Gruppe:\nLESSON <nummer>: <Regel> | CONF: <1-10>\n"
        "Wenn eine Gruppe kein klares Verhaltensmuster zeigt (nur vages Gemecker), "
        "schreib stattdessen 'LESSON <nummer>: SKIP | CONF: 0'. "
        "Keine Erklaerungen, nur die LESSON-Zeilen."
    )
    try:
        resp = await ai.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=500,
            system=sys_prompt,
            messages=[{"role": "user", "content": "\n\n".join(blocks)}],
        )
        log_api_usage("judge", "claude-haiku-4-5-20251001", resp.usage)
        text = resp.content[0].text.strip()
    except Exception as e:
        print(f"[critique-mining] LLM err: {e}", flush=True)
        return 0
    now = int(time.time())
    n_learned = 0
    for line in text.split("\n"):
        m = re.match(r"\s*LESSON\s*(\d+)\s*:\s*(.+?)\s*\|\s*CONF:\s*(\d+)",
                     line, re.IGNORECASE)
        if not m:
            continue
        idx = int(m.group(1)) - 1
        lesson = m.group(2).strip()
        if idx < 0 or idx >= len(qualifying):
            continue
        if len(lesson) < 8 or lesson.upper().startswith("SKIP"):
            continue
        cluster = qualifying[idx]
        size = len(cluster["members"])
        # Konfidenz aus Haeufigkeit, nicht aus der Selbsteinschaetzung des LLM:
        # ein 8x beobachtetes Muster ist belastbarer als eines mit 3 Treffern.
        conf = max(4, min(9, 3 + size))
        try:
            conf = max(conf, min(9, int(m.group(3))))
        except Exception:
            pass
        res = murdock_learn(f"{lesson} (aus {size}x Judge-Kritik)", conf)
        print(f"[critique-mining] {res}", flush=True)
        n_learned += 1
        ids = [rows[i][0] for i in cluster["members"]]
        try:
            with _db_lock:
                _db.executemany(
                    "UPDATE critique_log SET mined_at=? WHERE id=?",
                    [(now, i) for i in ids],
                )
        except Exception as e:
            print(f"[critique-mining] mark err: {e}", flush=True)
    print(f"[critique-mining] {n_learned} Lessons aus {len(rows)} Kritiken "
          f"({len(qualifying)} Cluster)", flush=True)
    return n_learned


# ===========================================================================
# === Frage-Kanal: Locke fragt in einer Notiz, Murdock antwortet darin =======
# ===========================================================================
_VAULT_QUESTION_HEAD = re.compile(r"^>\s*\[!frage\]\s*(.*)$", re.IGNORECASE)
_VAULT_ANSWER_HEAD = re.compile(r"^>\s*\[!antwort\]", re.IGNORECASE)


def _vault_code_fence_lines(lines: list[str]) -> set:
    """Zeilenindizes innerhalb von ```-Bloecken. Was dort steht ist Beispiel."""
    inside, out = False, set()
    for i, line in enumerate(lines):
        if line.lstrip().startswith("```"):
            inside = not inside
            out.add(i)
            continue
        if inside:
            out.add(i)
    return out


def find_vault_questions(max_hits: int = 5) -> list[dict]:
    """Sucht unbeantwortete Frage-Callouts im Vault. Eine Frage gilt als
    beantwortet, sobald direkt darunter ein [!antwort]-Callout steht."""
    if not VAULT_ROOT:
        return []
    out = []
    for rel in list_vault_notes():
        rel_norm = rel.replace("\\", "/")
        if _vault_is_backup_note(rel_norm):
            continue
        full = os.path.join(VAULT_ROOT, rel)
        try:
            with open(full, "r", encoding="utf-8") as f:
                lines = f.read().split("\n")
        except Exception:
            continue
        fenced = _vault_code_fence_lines(lines)
        i = 0
        while i < len(lines):
            m = _VAULT_QUESTION_HEAD.match(lines[i]) if i not in fenced else None
            if not m:
                i += 1
                continue
            parts = [m.group(1).strip()]
            j = i + 1
            while j < len(lines) and lines[j].startswith(">"):
                parts.append(lines[j].lstrip(">").strip())
                j += 1
            # Beantwortet? -> naechster nicht-leerer Block ist ein Antwort-Callout
            k = j
            while k < len(lines) and not lines[k].strip():
                k += 1
            answered = k < len(lines) and bool(_VAULT_ANSWER_HEAD.match(lines[k]))
            question = " ".join(p for p in parts if p).strip()
            if question and len(question) >= 8 and not answered:
                out.append({"path": rel_norm, "line_end": j, "question": question[:500]})
                if len(out) >= max_hits:
                    return out
            i = j
    return out


def _vault_find_question_block(lines: list[str], question: str) -> int | None:
    """Findet das Ende des Frageblocks zur gegebenen Frage. Returns Zeilenindex
    hinter dem Block oder None."""
    fenced = _vault_code_fence_lines(lines)
    i = 0
    while i < len(lines):
        m = _VAULT_QUESTION_HEAD.match(lines[i]) if i not in fenced else None
        if not m:
            i += 1
            continue
        parts = [m.group(1).strip()]
        j = i + 1
        while j < len(lines) and lines[j].startswith(">"):
            parts.append(lines[j].lstrip(">").strip())
            j += 1
        if " ".join(p for p in parts if p).strip()[:500] == question:
            return j
        i = j
    return None


def _vault_insert_answer(rel_path: str, question: str, answer: str) -> bool:
    """Setzt einen [!antwort]-Callout direkt unter die Frage."""
    full = os.path.join(VAULT_ROOT, rel_path.replace("/", os.sep))
    try:
        with open(full, "r", encoding="utf-8") as f:
            content = f.read()
    except Exception:
        return False
    lines = content.split("\n")
    line_end = _vault_find_question_block(lines, question)
    if line_end is None:
        print(f"[vault-frage] Frageblock in {rel_path} nicht mehr gefunden", flush=True)
        return False
    block = [f"> [!antwort] Murdock, {time.strftime('%Y-%m-%d %H:%M')}"]
    for para in answer.strip().split("\n"):
        block.append("> " + para.strip() if para.strip() else ">")
    updated = "\n".join(lines[:line_end] + [""] + block + lines[line_end:])
    if not _vault_backup_before_write(full, content):
        return False
    try:
        with open(full, "w", encoding="utf-8") as f:
            f.write(updated)
    except Exception as e:
        print(f"[vault-frage] write err {rel_path}: {e}", flush=True)
        return False
    _track_murdock_vault_write(rel_path)
    return True


async def answer_vault_questions(max_questions: int = 3) -> int:
    """Beantwortet offene Frage-Callouts aus dem Vault heraus — mit dem Vault
    als Quelle. Returns Anzahl beantworteter Fragen."""
    questions = await asyncio.get_running_loop().run_in_executor(
        None, find_vault_questions, max_questions)
    if not questions:
        return 0
    exceeded, reason = is_layer_budget_exceeded("planner")
    if exceeded:
        print(f"[vault-frage] cost-gated: {reason}", flush=True)
        return 0
    answered = 0
    for q in questions:
        hits = vault_search_semantic(q["question"], limit=5, min_sim=0.40)
        context = "\n\n".join(
            f"[[{h['title']}]] ({h['path']}): {h['snippet'][:400]}" for h in hits
        ) or "Keine passenden Notizen gefunden."
        sys_prompt = (
            f"Du bist Murdock, {USER_NAME}s Assistent. {USER_NAME} hat dir in einer "
            f"Obsidian-Notiz eine Frage hingeschrieben. Antworte knapp und sachlich "
            f"aus den mitgelieferten Notizen — hoechstens fuenf Saetze. Verlinke "
            f"Notizen die du nutzt als [[Name]]. Wenn die Notizen die Frage nicht "
            f"hergeben, sag das in einem Satz und rate nicht. Kein Emoji, keine "
            f"Anrede, keine Rueckfrage."
        )
        try:
            resp = await ai.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=400,
                system=sys_prompt,
                messages=[{"role": "user", "content":
                           f"Frage (aus {q['path']}):\n{q['question']}\n\n"
                           f"Notizen aus dem Vault:\n{context}"}],
            )
            log_api_usage("planner", "claude-haiku-4-5-20251001", resp.usage)
            text = resp.content[0].text.strip()
        except Exception as e:
            print(f"[vault-frage] LLM err: {e}", flush=True)
            continue
        if not text:
            continue
        if _vault_insert_answer(q["path"], q["question"], text):
            answered += 1
            print(f"[vault-frage] beantwortet in {q['path']}: "
                  f"{q['question'][:60]}", flush=True)
    return answered


_ENTITY_STOPWORDS = {
    "locke", "murdock", "danach", "heute", "morgen", "gestern", "stream",
    "aber", "dann", "noch", "auch", "schon", "mehr", "sehr", "wenn", "weil",
    "moin", "grand", "theft", "auto", "okay", "alles", "nichts", "wieder",
    "chat", "views", "clips", "mood", "wochen", "thema", "abschluss", "setup",
    "server", "frage", "antwort", "zuschauer", "nabend", "fehler", "notizen",
    "aufgaben", "content", "system", "daten", "problem", "phase", "video",
    "murdocks", "game", "lockes", "stream", "session", "routine",
}


def _entity_candidates(window_days: int = 120, min_mentions: int = 3) -> dict:
    """Wiederkehrende Eigennamen aus Journal und Gespraech. Grob, aber es geht
    nur darum, welche Namen ueberhaupt eine eigene Notiz verdienen."""
    cutoff = int(time.time()) - window_days * 86400
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT payload FROM action_log WHERE action_type='JOURNAL' AND ts >= ?",
                (cutoff,),
            ).fetchall()
            msgs = _db.execute(
                "SELECT content FROM messages WHERE ts >= ? AND LENGTH(content) >= 40 "
                "LIMIT 800", (cutoff,)
            ).fetchall()
            # Auch die Notizen selbst: RP-Figuren und Orte stehen dort, nicht
            # zwangslaeufig im Gespraech der letzten Wochen.
            notes = _db.execute(
                "SELECT first_chars FROM vault_index WHERE path NOT LIKE 'Hubs/%' "
                "AND path NOT LIKE 'Entitaeten/%'"
            ).fetchall()
            wl = _db.execute(
                "SELECT wikilinks FROM vault_index WHERE wikilinks != ''"
            ).fetchall()
    except Exception:
        return {}
    counts: dict = {}
    for (text,) in list(rows) + list(msgs) + list(notes):
        for w in re.findall(r"\b[A-ZÄÖÜ][a-zäöüß]{3,}\b", text or ""):
            low = w.lower()
            if low in _ENTITY_STOPWORDS:
                continue
            counts[w] = counts.get(w, 0) + 1
    # Wikilink-Ziele hat jemand von Hand als eigenstaendige Sache markiert —
    # die zaehlen doppelt.
    for (links,) in wl:
        for target in (links or "").split(","):
            t = target.strip().split("/")[-1]
            if not t or len(t) < 4 or t.lower() in _ENTITY_STOPWORDS:
                continue
            if re.match(r"^\d{4}-", t):
                continue
            name = t[0].upper() + t[1:]
            counts[name] = counts.get(name, 0) + 2
    return {w: n for w, n in counts.items() if n >= min_mentions}


async def build_entity_notes(window_days: int = 120, max_entities: int = 8) -> int:
    """Legt pro wiederkehrender Entitaet eine Notiz mit dem an, was ueber sie
    bekannt ist. Bisher handelt jede Lesson von Locke — ueber die Dinge, ueber
    die er redet, sammelt Murdock nichts an."""
    exceeded, reason = is_layer_budget_exceeded("planner")
    if exceeded:
        return 0
    if not VAULT_ROOT:
        return 0
    cands = _entity_candidates(window_days)
    if not cands:
        return 0
    folder = os.path.join(VAULT_ROOT, "Entitaeten")
    os.makedirs(folder, exist_ok=True)
    # Im Deutschen ist jedes Substantiv gross — Grossschreibung allein trennt
    # 'Alfredo' nicht von 'Zuschauer'. Deshalb entscheidet ein billiger Call,
    # welche Kandidaten ueberhaupt Eigennamen sind.
    shortlist = sorted(cands.items(), key=lambda kv: -kv[1])[:60]
    try:
        resp = await ai.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=200,
            system=("Aus der Liste unten: gib NUR die Woerter zurueck, die "
                    "Eigennamen sind — Personen, Spielfiguren, Orte, Spiele, "
                    "Marken. Alltagswoerter, Anreden und normale Substantive "
                    "weglassen. Antwortformat: durch Komma getrennt, sonst nichts."),
            messages=[{"role": "user", "content": ", ".join(w for w, _n in shortlist)}],
        )
        log_api_usage("planner", "claude-haiku-4-5-20251001", resp.usage)
        keep = {w.strip().lower() for w in resp.content[0].text.split(",") if w.strip()}
    except Exception as e:
        print(f"[entity] Filter-Fehler: {e}", flush=True)
        return 0
    fresh_cut = time.time() - 14 * 86400
    picked = []
    for w, n in shortlist:
        if w.lower() not in keep:
            continue
        existing = os.path.join(folder, f"{_slugify(w)}.md")
        try:
            if os.path.exists(existing) and os.path.getmtime(existing) > fresh_cut:
                continue  # vor kurzem gepflegt
        except Exception:
            pass
        picked.append((w, n))
        if len(picked) >= max_entities:
            break
    top = picked
    if not top:
        return 0
    written = 0
    for name, n in top:
        hits = vault_search_semantic(name, limit=4, min_sim=0.35)
        mem = recall_semantic(name, limit=4, min_sim=0.40, min_age_h=0)
        material = [f"- Notiz [[{h['title']}]]: {h['snippet'][:220]}" for h in hits]
        material += [f"- Gespraech {time.strftime('%d.%m.', time.localtime(m['ts']))}: "
                     f"{m['content'][:220]}" for m in mem]
        if len(material) < 2:
            continue
        try:
            resp = await ai.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=500,
                system=(
                    f"Du fuehrst fuer Murdock eine Wissensnotiz ueber '{name}'. "
                    f"Fass aus den Belegen unten zusammen, was ueber '{name}' "
                    f"bekannt ist: was oder wer das ist, was zuletzt passierte, "
                    f"was offen scheint. Nur was belegt ist, nichts dazuerfinden. "
                    f"Hoechstens sechs Stichpunkte, sachlich, kein Emoji, deutsch. "
                    f"Beginn direkt mit dem ersten Stichpunkt — keine Ueberschrift, "
                    f"keine Einleitung, kein Fettdruck als Zeilenanfang."
                ),
                messages=[{"role": "user", "content": "\n".join(material[:10])}],
            )
            log_api_usage("planner", "claude-haiku-4-5-20251001", resp.usage)
            body = resp.content[0].text.strip()
        except Exception as e:
            print(f"[entity] LLM err {name}: {e}", flush=True)
            continue
        if not body:
            continue
        stem = _slugify(name) or "entitaet"
        full = os.path.join(folder, f"{stem}.md")
        rel = f"Entitaeten/{stem}.md"
        if not os.path.exists(full):
            try:
                with open(full, "w", encoding="utf-8") as f:
                    f.write("---\ntags:\n  - entitaet\n  - murdock\n---\n\n"
                            f"# {name}\n\nWas Murdock ueber {name} weiss. Der Block "
                            "unten wird gepflegt, dein eigener Text bleibt stehen.\n\n")
                _track_murdock_vault_write(rel)
            except Exception as e:
                print(f"[entity] create err {rel}: {e}", flush=True)
                continue
        block = f"## Bekannt ({n} Erwaehnungen, Stand {time.strftime('%Y-%m-%d')})\n\n{body}"
        if _vault_write_managed_block(full, rel, block):
            written += 1
            print(f"[entity] {name} aktualisiert", flush=True)
    return written


async def mine_positive_examples(window_days: int = 30, min_cluster: int = 3,
                                 max_lessons: int = 2) -> int:
    """Das Kritik-Mining schaut nur auf Fehlschlaege. Hier das Gegenstueck:
    was hatten die Antworten gemeinsam, die gut ankamen. Belegt wird ueber die
    beobachtete Reaktion, nicht nur ueber die Judge-Note."""
    exceeded, reason = is_layer_budget_exceeded("judge")
    if exceeded:
        return 0
    cutoff = int(time.time()) - window_days * 86400
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT id, reply_excerpt, user_excerpt, rating_helpful, observed "
                "FROM critique_log WHERE ts >= ? AND mined_at = 0 "
                "AND TRIM(reply_excerpt) != '' AND ("
                "(observed = 'engaged' AND rating_helpful >= 3) OR rating_helpful >= 4) "
                "ORDER BY rating_helpful DESC LIMIT 120",
                (cutoff,),
            ).fetchall()
    except Exception as e:
        print(f"[positive-mining] sql err: {e}", flush=True)
        return 0
    if len(rows) < min_cluster:
        return 0
    blobs = await asyncio.get_running_loop().run_in_executor(
        None, embed_many, [(r[1] or "")[:400] for r in rows])
    min_sim = tunable_get("positive_cluster_min_sim", 0.70)
    clusters: list[dict] = []
    for i, blob in enumerate(blobs):
        if not blob:
            continue
        for c in clusters:
            if cosine_sim_bytes(blob, blobs[c["seed"]]) >= min_sim:
                c["members"].append(i)
                break
        else:
            clusters.append({"seed": i, "members": [i]})
    qualifying = sorted((c for c in clusters if len(c["members"]) >= min_cluster),
                        key=lambda c: len(c["members"]), reverse=True)[:max_lessons]
    if not qualifying:
        return 0
    blocks = []
    for n, c in enumerate(qualifying, start=1):
        parts = [f"  Frage: {(rows[i][2] or '')[:110]}\n    Antwort: {(rows[i][1] or '')[:180]}"
                 for i in c["members"][:6]]
        blocks.append(f"GRUPPE {n} ({len(c['members'])} gut angekommene Antworten):\n"
                      + "\n".join(parts))
    sys_prompt = (
        "Du bist Murdock-Meta. Unten stehen Antworten, die bei Locke nachweislich "
        "angekommen sind — er ist darauf eingegangen. Formuliere pro Gruppe GENAU "
        "EINE Regel, die das Gelungene festhaelt: was daran hat funktioniert, so "
        "dass Murdock es bewusst wiederholen kann. Positiv formuliert, im "
        "Imperativ, kein Verbot, kein Emoji, max 160 Zeichen.\n"
        "Format pro Gruppe:\nLESSON <nummer>: <Regel> | CONF: <1-10>\n"
        "Wenn eine Gruppe nichts Verwertbares zeigt: 'LESSON <nummer>: SKIP | CONF: 0'."
    )
    try:
        resp = await ai.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=400,
            system=sys_prompt,
            messages=[{"role": "user", "content": "\n\n".join(blocks)}],
        )
        log_api_usage("judge", "claude-haiku-4-5-20251001", resp.usage)
        text = resp.content[0].text.strip()
    except Exception as e:
        print(f"[positive-mining] LLM err: {e}", flush=True)
        return 0
    now = int(time.time())
    n_learned = 0
    for line in text.split("\n"):
        m = re.match(r"\s*LESSON\s*(\d+)\s*:\s*(.+?)\s*\|\s*CONF:\s*(\d+)",
                     line, re.IGNORECASE)
        if not m:
            continue
        idx = int(m.group(1)) - 1
        lesson = m.group(2).strip()
        if idx < 0 or idx >= len(qualifying) or len(lesson) < 8:
            continue
        if lesson.upper().startswith("SKIP"):
            continue
        size = len(qualifying[idx]["members"])
        conf = max(4, min(8, 2 + size))
        print(f"[positive-mining] {murdock_learn(f'{lesson} (bewaehrt in {size} Faellen)', conf)}",
              flush=True)
        n_learned += 1
        try:
            with _db_lock:
                _db.executemany(
                    "UPDATE critique_log SET mined_at=? WHERE id=?",
                    [(now, rows[i][0]) for i in qualifying[idx]["members"]],
                )
        except Exception:
            pass
    return n_learned


async def mine_vault_themes(window_days: int = 30, min_cluster: int = 3,
                             max_lessons: int = 2) -> int:
    """Der Rueckweg vom Vault ins Lernen. Bisher wurde der Vault nur gelesen
    (Vault-RAG im Antwort-Pfad), es entstand daraus nie eine Lesson. Hier
    werden die Notizen des Zeitraums semantisch geclustert; wo sich ein Thema
    haeuft, laesst Murdock daraus eine Beobachtung ueber Locke formulieren."""
    exceeded, reason = is_layer_budget_exceeded("judge")
    if exceeded:
        print(f"[vault-themes] cost-gated: {reason}", flush=True)
        return 0
    cutoff = int(time.time()) - window_days * 86400
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT path, title, first_chars, tags, embed FROM vault_index "
                "WHERE embed IS NOT NULL AND mtime >= ? "
                "AND path NOT LIKE 'Hubs/%' "
                "AND path NOT LIKE 'Murdock Development/Week-%' "
                "ORDER BY mtime DESC LIMIT 120",
                (cutoff,),
            ).fetchall()
    except Exception as e:
        print(f"[vault-themes] sql err: {e}", flush=True)
        return 0
    if len(rows) < min_cluster:
        return 0
    min_sim = tunable_get("vault_theme_min_sim", 0.60)
    clusters: list[dict] = []
    for i, r in enumerate(rows):
        for c in clusters:
            if cosine_sim_bytes(r[4], rows[c["seed"]][4]) >= min_sim:
                c["members"].append(i)
                break
        else:
            clusters.append({"seed": i, "members": [i]})
    qualifying = sorted((c for c in clusters if len(c["members"]) >= min_cluster),
                        key=lambda c: len(c["members"]), reverse=True)[:max_lessons]
    if not qualifying:
        print(f"[vault-themes] {len(rows)} Notizen, kein Thema >= {min_cluster}",
              flush=True)
        return 0
    blocks = []
    for n, c in enumerate(qualifying, start=1):
        parts = []
        for i in c["members"][:8]:
            path, title, first_chars, tags, _ = rows[i]
            parts.append(f"  - {title or path} [{tags}]: {(first_chars or '')[:200]}")
        blocks.append(f"THEMA {n} ({len(c['members'])} Notizen):\n" + "\n".join(parts))
    sys_prompt = (
        "Du bist Murdock-Meta. Unten stehen Gruppen thematisch verwandter Notizen "
        "aus Lockes Obsidian-Vault. Alles darin — Mood-Logs, Journal, Momente — "
        "beschreibt LOCKE, nicht dich. Formuliere pro Gruppe GENAU EINE konkrete "
        "Beobachtung ueber Locke, die dir kuenftig hilft: was wiederholt sich, "
        "was heisst das fuer den Umgang mit ihm. Schreib ueber Locke in dritter "
        "Person und niemals ueber dich selbst. Keine Zusammenfassung der "
        "Notizen, keine Wertung, kein Emoji, max 160 Zeichen.\n"
        "Format pro Gruppe:\nLESSON <nummer>: <Beobachtung> | CONF: <1-10>\n"
        "Wenn eine Gruppe nichts Verwertbares hergibt: 'LESSON <nummer>: SKIP | CONF: 0'. "
        "Keine Erklaerungen, nur die LESSON-Zeilen."
    )
    try:
        resp = await ai.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=400,
            system=sys_prompt,
            messages=[{"role": "user", "content": "\n\n".join(blocks)}],
        )
        log_api_usage("judge", "claude-haiku-4-5-20251001", resp.usage)
        text = resp.content[0].text.strip()
    except Exception as e:
        print(f"[vault-themes] LLM err: {e}", flush=True)
        return 0
    n_learned = 0
    for line in text.split("\n"):
        m = re.match(r"\s*LESSON\s*(\d+)\s*:\s*(.+?)\s*\|\s*CONF:\s*(\d+)",
                     line, re.IGNORECASE)
        if not m:
            continue
        idx = int(m.group(1)) - 1
        lesson = m.group(2).strip()
        if idx < 0 or idx >= len(qualifying) or len(lesson) < 8:
            continue
        if lesson.upper().startswith("SKIP"):
            continue
        size = len(qualifying[idx]["members"])
        conf = max(4, min(8, 2 + size))
        print(f"[vault-themes] {murdock_learn(f'{lesson} (aus {size} Vault-Notizen)', conf)}",
              flush=True)
        n_learned += 1
    return n_learned


async def build_locke_portrait() -> str:
    """Liest quer durch alles Gesammelte und destilliert daraus ein knappes
    Bild. Bisher wurde das Gedaechtnis nur nach Aehnlichkeit durchsucht — nie
    als Ganzes gelesen. Das Ergebnis laeuft in jedem Gespraech mit."""
    exceeded, reason = is_layer_budget_exceeded("planner")
    if exceeded:
        return f"Budget erschoepft: {reason}"
    parts = []
    lessons = read_murdock_lessons(max_age_days=180)
    if lessons:
        parts.append("BEOBACHTUNGEN:\n" + lessons[:2000])
    try:
        with _db_lock:
            goals = _db.execute(
                "SELECT name, description FROM goals WHERE paused=0").fetchall()
            fups = _db.execute(
                "SELECT question FROM followups WHERE resolved_at=0 "
                "ORDER BY created_at DESC LIMIT 8").fetchall()
            snap = _db.execute(
                "SELECT month, summary FROM identity_snapshots "
                "ORDER BY month DESC LIMIT 2").fetchall()
            ents = _db.execute(
                "SELECT title, first_chars FROM vault_index "
                "WHERE path LIKE 'Entitaeten/%' LIMIT 8").fetchall()
            days = _db.execute(
                "SELECT title, first_chars FROM vault_index WHERE path LIKE '2026-%' "
                "ORDER BY mtime DESC LIMIT 10").fetchall()
    except Exception as e:
        return f"DB-Fehler: {e}"
    if goals:
        parts.append("ZIELE:\n" + "\n".join(f"- {n}: {d}" for n, d in goals))
    if fups:
        parts.append("OFFEN:\n" + "\n".join(f"- {q[0][:120]}" for q in fups))
    if snap:
        parts.append("MONATSBILDER:\n" + "\n".join(
            f"- {m}: {(sm or '')[:300]}" for m, sm in snap))
    if ents:
        parts.append("WELT:\n" + "\n".join(
            f"- {t}: {(fc or '')[:200]}" for t, fc in ents))
    if days:
        parts.append("LETZTE TAGE:\n" + "\n".join(
            f"- {t}: {(fc or '')[:200]}" for t, fc in days))
    if len(parts) < 3:
        return "Zu wenig Material fuer ein Portraet."
    try:
        resp = await ai.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=600,
            system=(
                f"Du bist Murdock. Aus dem gesammelten Material unten: schreib in "
                f"hoechstens zwei Absaetzen, was du ueber {USER_NAME} weisst — wer "
                f"er ist, woran er gerade arbeitet, was ihn beschaeftigt, wie man "
                f"mit ihm umgeht. Kein Aufzaehlungspunkt, kein Zwischentitel, keine "
                f"Wiederholung des Materials, sondern ein verdichtetes Bild. "
                f"Schreib ueber ihn in der dritten Person, sachlich, ohne "
                f"Bewunderung und ohne Diagnose. Nur was belegt ist."
            ),
            messages=[{"role": "user", "content": "\n\n".join(parts)[:14000]}],
        )
        log_api_usage("planner", "claude-haiku-4-5-20251001", resp.usage)
        text = resp.content[0].text.strip()
    except Exception as e:
        return f"Portraet fehlgeschlagen: {e}"
    if len(text) < 100:
        return "Portraet blieb leer."
    state_set("locke_portrait", text[:2000])
    if DEV_FOLDER:
        try:
            full = os.path.join(DEV_FOLDER, "Portraet.md")
            rel = os.path.relpath(full, VAULT_ROOT).replace(os.sep, "/") if VAULT_ROOT else ""
            if not os.path.exists(full):
                with open(full, "w", encoding="utf-8") as f:
                    f.write("---\ntyp: steuerung\nquelle: murdock\ntags:\n"
                            "  - murdock\n---\n\n# Portraet\n\n"
                            "Murdocks verdichtetes Bild von dir, woechentlich neu "
                            "gebaut aus allem Gesammelten. Laeuft in jedem Gespraech "
                            "mit. Wenn etwas nicht stimmt, sag es ihm — er lernt "
                            "daraus.\n\n")
                if rel:
                    _track_murdock_vault_write(rel)
            block = f"## Stand {time.strftime('%Y-%m-%d')}\n\n{text}"
            _vault_write_managed_block(full, rel or "Portraet.md", block,
                                        _VAULT_WISSEN_START, _VAULT_WISSEN_END)
        except Exception as e:
            print(f"[portraet] Schreibfehler: {e}", flush=True)
    print(f"[portraet] {len(text)} Zeichen", flush=True)
    return f"Portraet aktualisiert ({len(text)} Zeichen)"


def write_vault_brain_index() -> str:
    """Eine Einstiegsnotiz, von der aus das ganze Netz erreichbar ist. Ohne sie
    liegen Hubs, Entitaeten und Auswertungen verstreut im Vault herum."""
    if not VAULT_ROOT:
        return "Kein Vault konfiguriert."
    def _listing(prefix: str) -> list[str]:
        try:
            with _db_lock:
                rows = _db.execute(
                    "SELECT path, title FROM vault_index WHERE path LIKE ? "
                    "ORDER BY path", (prefix + "%",)
                ).fetchall()
        except Exception:
            return []
        return [_vault_wikilink(p, t) for p, t in rows]
    refresh_ambiguous_stems()
    hubs = _listing(_VAULT_HUB_FOLDER + "/")
    ents = _listing("Entitaeten/")
    months = _listing("Murdock Development/Monats-Rueckblick/")
    lines = [
        "# Gehirn", "",
        f"Einstieg in Murdocks Gedaechtnis. Automatisch gepflegt, Stand "
        f"{time.strftime('%Y-%m-%d %H:%M')}.", "",
        "## Laufendes", "",
        "- [[Uebersicht]] — Ziele, offene Punkte, Aufgaben, unbestaetigte Muster",
        "- [[Persona]] — Murdocks Charakter, hier bearbeitbar",
        "- [[Murdock-Lessons]] — was er ueber dich gelernt hat",
        "- [[Frage-Kanal]] — wie du ihn direkt in einer Notiz etwas fragst",
        "- [[Verknuepfungen]] — von Hand gepflegte Querverbindungen",
        "- Tabellen: [[Basen/Tage.base|Tage]], [[Basen/Wissen.base|Wissensbestand]], "
        "[[Basen/Vault.base|Alles nach Art]] (braucht Obsidian 1.9 oder neuer)",
        "",
    ]
    wissen = _listing(_WISSEN_FOLDER + "/")
    if ents:
        lines += ["## Was er ueber Dinge weiss", "",
                  *[f"- {e}" for e in ents], ""]
    if wissen:
        lines += ["## Wissensdatenbank", "",
                  "- [[Wissen/Index|Inhaltsverzeichnis]] — alles Nachgeschlagene "
                  "mit Quellen und Stand",
                  "- [[Themen]] — was regelmaessig aufgefrischt wird", ""]
    if hubs:
        lines += ["## Themen", "", *[f"- {h}" for h in hubs], ""]
    weeks = _listing(_VAULT_WOCHEN_FOLDER + "/")
    if weeks:
        lines += ["## Wochen", "", *[f"- {w}" for w in weeks[-8:]], ""]
    if months:
        lines += ["## Monats-Rueckblicke", "", *[f"- {m}" for m in months], ""]
    lines += ["## Reflexion", "",
              "- [[Moments & Erkenntnisse]]",
              "- [[Fehler & Widersprueche]]",
              "- [[Verbesserungen & Adjustments]]",
              "- [[Ueber Mich Gelernt]]",
              "- [[RP Charakter]]", ""]
    full = os.path.join(VAULT_ROOT, "Gehirn.md")
    try:
        with open(full, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        _track_murdock_vault_write("Gehirn.md")
    except Exception as e:
        return f"Schreibfehler: {e}"
    return (f"Gehirn-Index geschrieben: {len(ents)} Entitaeten, {len(hubs)} Themen, "
            f"{len(months)} Rueckblicke")


async def vault_brain_run(dry_run: bool = False) -> str:
    """Ein kompletter Durchlauf: fehlende Embeddings nachholen, Notizen
    verlinken, Hubs pflegen, neu indizieren, Themen auswerten."""
    loop = asyncio.get_running_loop()
    parts = []
    n_emb = await loop.run_in_executor(None, backfill_vault_embeddings, 300)
    parts.append(f"{n_emb} Embeddings nachgeholt")
    parts.append(await loop.run_in_executor(
        None, lambda: build_vault_links(dry_run=dry_run)))
    parts.append(await loop.run_in_executor(
        None, lambda: build_vault_hubs(dry_run=dry_run)))
    if not dry_run:
        # Re-Index, damit die frisch geschriebenen Wikilinks im Graph landen
        try:
            stats = await loop.run_in_executor(None, vault_index_update, False, 500)
            parts.append(f"Re-Index: {stats.get('indexed', 0)} aktualisiert")
        except Exception as e:
            parts.append(f"Re-Index-Fehler: {e}")
        for label, fn in (
            ("Eigenschaften", normalize_vault_frontmatter),
            ("Zeitgeruest", build_time_scaffold),
            ("Chunks", lambda: f"{vault_chunk_backfill()} Notizen gechunkt"),
            ("Chatter", lambda: sync_all_chatters_to_vault(only_with_notes=False)),
            ("Uebersicht", write_vault_dashboard),
            ("Rueckblick", write_identity_note),
            ("Trend", update_tag_trend_warning),
            ("Wissens-Index", write_wissen_index),
            ("Gewichte", lambda: f"{compute_vault_weights()} Notizen gewichtet"),
            ("Index", write_vault_brain_index),
        ):
            try:
                parts.append(await loop.run_in_executor(None, fn))
            except Exception as e:
                parts.append(f"{label}-Fehler: {e}")
        n_theme = await mine_vault_themes()
        parts.append(f"{n_theme} Vault-Lessons")
        try:
            n_str = await reconcile_stream_notes()
            parts.append(f"{n_str} Stream-Notizen nachgetragen")
        except Exception as e:
            parts.append(f"Stream-Sync-Fehler: {e}")
        try:
            parts.append(await loop.run_in_executor(None, refresh_calendar_cache))
        except Exception as e:
            parts.append(f"Kalender-Fehler: {e}")
        try:
            parts.append(await build_self_note())
        except Exception as e:
            parts.append(f"Selbstbeschreibung-Fehler: {e}")
        try:
            n_wid = await detect_vault_contradictions()
            parts.append(f"{n_wid} Widersprueche")
        except Exception as e:
            parts.append(f"Widerspruch-Fehler: {e}")
        parts.append(await build_locke_portrait())
    return " | ".join(str(p) for p in parts)


async def consolidate_episodic_memory(window_days: int = 7) -> int:
    """LLM-Konsolidierung: pull alle flagged_moments + JOURNAL-action_log-Eintraege
    der letzten window_days, gruppe sie thematisch via Haiku, schreibe 3-5
    Konsolidat-Eintraege als source='consolidated' mit Intensitaet 8.
    Returns Anzahl neuer Konsolidate."""
    cutoff = int(time.time()) - window_days * 86400
    try:
        with _db_lock:
            f_rows = _db.execute(
                "SELECT ts, source, summary, topic, intensity FROM flagged_moments "
                "WHERE source != 'consolidated' AND ts >= ? ORDER BY ts ASC",
                (cutoff,),
            ).fetchall()
            j_rows = _db.execute(
                "SELECT ts, payload FROM action_log "
                "WHERE action_type='JOURNAL' AND ts >= ? ORDER BY ts ASC",
                (cutoff,),
            ).fetchall()
    except Exception as e:
        print(f"[consolidate] query err: {e}", flush=True)
        return 0
    if len(f_rows) + len(j_rows) < 4:
        return 0  # zu wenig zum Verdichten
    lines = []
    for ts, source, summary, topic, intensity in f_rows[:120]:
        d = time.strftime("%a %d.%m %H:%M", time.localtime(ts))
        lines.append(f"[{d}] {source} (int={intensity}, topic={topic}): {summary[:200]}")
    for ts, payload in j_rows[:80]:
        d = time.strftime("%a %d.%m %H:%M", time.localtime(ts))
        lines.append(f"[{d}] journal: {(payload or '')[:240]}")
    block = "\n".join(lines)
    sys_prompt = (
        "Du bist Murdocks Memory-Konsolidator. Hier kommt eine Liste aller "
        "salient-flagged Momente + Journal-Eintraege der letzten Woche. Deine "
        "Aufgabe: clustere thematisch zu MAX 5 'Konsolidat-Momenten'. Pro Cluster "
        "EIN Eintrag im Format:\n"
        "TOPIC: <kurz-label>\n"
        "INTENSITY: <1-10>\n"
        "SUMMARY: <1-2 Saetze die das Cluster zusammenfassen, Locke-Style, "
        "konkret, keine Watte>\n\n"
        "Ignoriere Eintraege die zu trivial sind. Wenn weniger als 3 Themen "
        "klar erkennbar, liefere weniger Cluster. KEINE Markdown, NUR Plain-Text "
        "mit den Feldern. Trenne Cluster mit '---'."
    )
    user_msg = f"Material aus den letzten {window_days} Tagen ({len(lines)} Events):\n\n{block}"
    try:
        resp = await ai.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=1500,
            system=sys_prompt,
            messages=[{"role": "user", "content": user_msg}],
        )
        text = resp.content[0].text.strip()
    except Exception as e:
        print(f"[consolidate] LLM err: {e}", flush=True)
        return 0
    n_created = 0
    for chunk in re.split(r"\n---\n|\n---$|^---\n", text):
        chunk = chunk.strip()
        if not chunk:
            continue
        topic_m = re.search(r"TOPIC:\s*(.+)", chunk)
        intensity_m = re.search(r"INTENSITY:\s*(\d+)", chunk)
        summary_m = re.search(r"SUMMARY:\s*([\s\S]+?)(?:\nTOPIC:|\Z)", chunk)
        if not (topic_m and summary_m):
            continue
        topic = topic_m.group(1).strip()[:80]
        intensity = int(intensity_m.group(1)) if intensity_m else 7
        intensity = max(1, min(10, intensity))
        summary = summary_m.group(1).strip()[:300]
        mid = flag_moment("consolidated", summary, intensity=intensity, topic=topic,
                          ref_key=f"window={window_days}d")
        if mid:
            n_created += 1
    print(f"[consolidate] {n_created} Konsolidat-Momente aus {len(lines)} Events", flush=True)
    return n_created


# === Goal Pursuit ===
def goal_add(payload: str) -> str:
    """Format: 'name' oder 'name | description' oder 'name | description | YYYY-MM-DD'."""
    parts = [s.strip() for s in (payload or "").split("|", 2)]
    name = parts[0].strip().lower().replace(" ", "_") if parts else ""
    if not name:
        return "Brauche einen Goal-Namen."
    desc = parts[1] if len(parts) > 1 else ""
    target = parts[2] if len(parts) > 2 else ""
    try:
        with _db_lock:
            _db.execute(
                "INSERT INTO goals(name, description, target_date, created_at) VALUES(?,?,?,?) "
                "ON CONFLICT(name) DO UPDATE SET description=excluded.description, "
                "target_date=excluded.target_date, paused=0",
                (name, desc[:300], target, int(time.time())),
            )
        return f"Goal '{name}' aktiv."
    except Exception as e:
        return f"Goal-Fehler: {e}"


def goal_list(include_paused: bool = False) -> str:
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT name, description, target_date, paused, last_progress_at, "
                "progress_count, conflict_count, created_at FROM goals "
                "WHERE paused = 0 OR ? = 1 ORDER BY created_at DESC",
                (1 if include_paused else 0,),
            ).fetchall()
    except Exception:
        rows = []
    if not rows:
        return "Keine aktiven Goals."
    now = int(time.time())
    lines = ["Goals:"]
    for n, d, td, paused, lp, pc, cc, ca in rows:
        age_d = max(0, int((now - ca) / 86400))
        on = "pausiert" if paused else "aktiv"
        td_str = f", Ziel: {td}" if td else ""
        last = "nie" if not lp else f"vor {int((now-lp)/86400)}d"
        lines.append(f"- {n} [{on}, {age_d}d alt{td_str}]: progress={pc}, "
                     f"conflicts={cc}, letzter signal {last}")
        if d:
            lines.append(f"    {d[:160]}")
    return "\n".join(lines)


def goal_pause(name: str, paused: bool = True) -> str:
    n = (name or "").strip().lower().replace(" ", "_")
    try:
        with _db_lock:
            cur = _db.execute(
                "UPDATE goals SET paused=? WHERE name=?", (1 if paused else 0, n)
            )
            if cur.rowcount == 0:
                return f"Kein Goal '{n}'."
        return f"Goal '{n}' {'pausiert' if paused else 'aktiv'}."
    except Exception as e:
        return f"Pause-Fehler: {e}"


def goal_remove(name: str) -> str:
    n = (name or "").strip().lower().replace(" ", "_")
    try:
        with _db_lock:
            cur = _db.execute("DELETE FROM goals WHERE name=?", (n,))
            _db.execute("DELETE FROM goal_signals WHERE goal_id NOT IN (SELECT id FROM goals)")
            if cur.rowcount == 0:
                return f"Kein Goal '{n}'."
        return f"Goal '{n}' weg."
    except Exception as e:
        return f"Remove-Fehler: {e}"


def goal_signal(payload: str, kind: str = "progress") -> str:
    """Format: 'name | text'. kind in {progress, conflict, milestone}."""
    if "|" not in (payload or ""):
        return "Format: name | text"
    name, text = payload.split("|", 1)
    n = name.strip().lower().replace(" ", "_")
    text = text.strip()
    try:
        with _db_lock:
            row = _db.execute("SELECT id FROM goals WHERE name=?", (n,)).fetchone()
            if not row:
                return f"Kein Goal '{n}'."
            gid = row[0]
            _db.execute(
                "INSERT INTO goal_signals(goal_id, ts, kind, text) VALUES(?,?,?,?)",
                (gid, int(time.time()), kind, text[:300]),
            )
            col = "progress_count" if kind != "conflict" else "conflict_count"
            _db.execute(
                f"UPDATE goals SET {col} = {col}+1, last_progress_at=? WHERE id=?",
                (int(time.time()), gid),
            )
        return f"Signal '{kind}' fuer '{n}' notiert."
    except Exception as e:
        return f"Signal-Fehler: {e}"


def active_goals_block() -> str:
    """Generiert den System-Prompt-Block fuer aktive Goals."""
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT name, description, target_date, last_progress_at, "
                "progress_count, conflict_count FROM goals WHERE paused=0 "
                "ORDER BY created_at DESC LIMIT 5"
            ).fetchall()
    except Exception:
        return ""
    if not rows:
        return ""
    now = int(time.time())
    lines = []
    for n, d, td, lp, pc, cc in rows:
        td_str = f" bis {td}" if td else ""
        last = "" if not lp else f", letzter Progress vor {int((now-lp)/86400)}d"
        line = f"- {n}{td_str}: {pc} progress, {cc} conflicts{last}"
        if d:
            line += f"\n    ({d[:140]})"
        lines.append(line)
    return ("\n\nLOCKES AKTIVE ZIELE — explizit deklariert via [ACTION:ADD_GOAL]. "
            "Du sollst sie aktiv unterstuetzen: bei Konflikt (z.B. Goal=weniger zocken aber "
            "Locke kuendigt grad eine 4h-Session an) freundlich Reibung; bei Progress "
            "([ACTION:GOAL_SIGNAL] name | text als progress) registriere ihn; bei Locke's "
            "expliziten Erwaehnungen die einem Goal entsprechen automatisch GOAL_SIGNAL. "
            "Nicht aufdringlich, max 1 Goal-Mention pro Konversation.\n" + "\n".join(lines))


# === Theory of Mind ===
# system_load + calendar_pressure kommen aus externen Signalen (psutil, nvml,
# calendar_cache.json) — siehe tom_update_from_externals.
_TOM_KEYS = ("flow_state", "cognitive_load", "social_need", "energy",
             "system_load", "calendar_pressure")


def tom_get_all() -> dict[str, dict]:
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT key, value, confidence, updated_at, evidence FROM tom_state"
            ).fetchall()
    except Exception:
        return {}
    return {k: {"value": v, "confidence": c, "updated_at": u, "evidence": e}
            for k, v, c, u, e in rows}


def tom_set(key: str, value: str, confidence: int, evidence: str = ""):
    confidence = max(1, min(10, int(confidence)))
    try:
        with _db_lock:
            _db.execute(
                "INSERT INTO tom_state(key, value, confidence, updated_at, evidence) "
                "VALUES(?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET "
                "value=excluded.value, confidence=excluded.confidence, "
                "updated_at=excluded.updated_at, evidence=excluded.evidence",
                (key, value[:60], confidence, int(time.time()), evidence[:200]),
            )
    except Exception as e:
        print(f"[tom] set err: {e}", flush=True)


def tom_update_from_signals(user_text: str, wpm: float | None = None,
                             idle_minutes: float = 0.0):
    """Heuristik-Update der ToM-State-Werte aus aktuellen Signalen. Nutzt
    tom_set_with_alternatives — alte primary-Werte werden als Hypothesen
    behalten, nicht ueberschrieben."""
    msg_len = len(user_text or "")
    now_hour = time.localtime().tm_hour
    mood = current_user_mood(window_h=12)

    # flow_state: kurze, schnelle, technische Messages bei nicht-idle -> flow
    if msg_len < 80 and idle_minutes < 5 and not _stream_live_state.get("live"):
        if wpm and wpm > 130:
            tom_set_with_alternatives("flow_state", "high", 7,
                    f"msg_len={msg_len}, wpm={int(wpm)}, idle_min={int(idle_minutes)}")
        else:
            tom_set_with_alternatives("flow_state", "medium", 5,
                    f"msg_len={msg_len}, idle_min={int(idle_minutes)}")
    elif msg_len > 200:
        tom_set_with_alternatives("flow_state", "low", 6, f"msg_len={msg_len} (long expressive turn)")

    # cognitive_load: viele actions + lange messages + spaete Stunde -> hoch
    try:
        with _db_lock:
            recent_actions = _db.execute(
                "SELECT COUNT(*) FROM action_log WHERE ts >= ?",
                (int(time.time()) - 3600,),
            ).fetchone()[0]
    except Exception:
        recent_actions = 0
    if recent_actions >= 10 or (msg_len > 250 and now_hour >= 22):
        tom_set_with_alternatives("cognitive_load", "high", 6,
                f"recent_actions={recent_actions}, msg_len={msg_len}, hour={now_hour}")
    elif recent_actions <= 2 and 9 <= now_hour <= 21:
        tom_set_with_alternatives("cognitive_load", "low", 5,
                f"recent_actions={recent_actions}, hour={now_hour}")

    # social_need: lange idle + opener + mood low/neutral -> hoch
    if idle_minutes > 60 and msg_len < 30:
        ev = f"idle_min={int(idle_minutes)}, short_opener (len={msg_len})"
        tom_set_with_alternatives("social_need", "high", 6, ev)
    elif msg_len < 15:
        tom_set_with_alternatives("social_need", "medium", 4, f"short_msg={msg_len}")

    # energy: aus mood + WPM
    if mood["state"] == "low":
        tom_set_with_alternatives("energy", "low", 7, f"mood signals: {mood['top_signal'][:80]}")
    elif mood["state"] == "high" or (wpm and wpm > 140):
        tom_set_with_alternatives("energy", "high", 6, f"mood={mood['state']}, wpm={wpm}")

    # External-Signals (psutil + calendar) — schreibt system_load + calendar_pressure
    try:
        tom_update_from_externals()
    except Exception as e:
        print(f"[tom] externals err: {e}", flush=True)


def tom_block() -> str:
    """System-Prompt-Block: Hypothesen mit DECAYED Konfidenz >= 4 (statt absolutem
    6h-Cutoff). Confidence Decay (Layer 18): conf * 0.5^(age_days/half_life)."""
    state = tom_get_all()
    if not state:
        return ""
    now = int(time.time())
    fresh = []
    for k, info in state.items():
        if k not in _TOM_KEYS:
            continue
        eff = tom_decayed_confidence(info["confidence"], info["updated_at"])
        if eff < 4.0:
            continue
        age_min = max(1, int((now - info["updated_at"]) / 60))
        fresh.append((eff, info["confidence"], k, info["value"], age_min, info["evidence"]))
    if not fresh:
        return ""
    fresh.sort(reverse=True)
    fresh = fresh[:3]
    lines = []
    for eff, conf, key, value, age, ev in fresh:
        lines.append(f"- {key} = {value} (conf {conf}/10 eff {eff:.1f}, vor {age} min, evidence: {ev[:80]})")
    return ("\n\nDEIN MODELL UEBER LOCKES GERADE-JETZT-ZUSTAND — heuristisch aus "
            "Sprech-Tempo, Message-Laenge, Action-Rate, Idle-Zeit, Tageszeit, Mood-Verlauf. "
            "Nutze das fuer Verhaltens-Wahl: bei flow=high keine Smalltalk-Initiative, bei "
            "cognitive_load=high knappe Antworten, bei social_need=high mehr Frage-Tonalitaet, "
            "bei energy=low waermer/langsamer. WICHTIG: das ist eine HYPOTHESE — wenn dein "
            "Modell falsch wirkt (Locke widerspricht), passe an. Nie als Fakt zitieren ('du "
            "bist gerade gestresst'), nur als Verhaltens-Bias nutzen.\n" + "\n".join(lines))


# === Audio-Mood-Detection (WPM-basiert) ===
def update_audio_baseline(wpm: float, user_key: str = "user_local") -> tuple[float, float]:
    """Rolling-Avg-Update; returns (baseline_before, baseline_after)."""
    try:
        with _db_lock:
            row = _db.execute(
                "SELECT wpm_avg, wpm_samples FROM audio_baseline WHERE user_key=?",
                (user_key,),
            ).fetchone()
            if row:
                old_avg, n = row
                new_n = min(n + 1, 200)  # cap, sliding window-ish
                new_avg = (old_avg * n + wpm) / (n + 1)
                _db.execute(
                    "UPDATE audio_baseline SET wpm_avg=?, wpm_samples=?, last_update=? "
                    "WHERE user_key=?",
                    (new_avg, new_n, int(time.time()), user_key),
                )
                return old_avg, new_avg
            else:
                _db.execute(
                    "INSERT INTO audio_baseline(user_key, wpm_avg, wpm_samples, last_update) "
                    "VALUES(?,?,?,?)",
                    (user_key, wpm, 1, int(time.time())),
                )
                return wpm, wpm
    except Exception as e:
        print(f"[audio-baseline] err: {e}", flush=True)
        return 0.0, 0.0


def detect_audio_mood(wpm: float, baseline: float, user_text: str) -> str | None:
    """Compare wpm to baseline. Returns mood-state label or None. Needs >=10
    samples baseline."""
    try:
        with _db_lock:
            row = _db.execute(
                "SELECT wpm_samples FROM audio_baseline WHERE user_key=?",
                ("user_local",),
            ).fetchone()
            samples = row[0] if row else 0
    except Exception:
        samples = 0
    if samples < 10 or baseline <= 0:
        return None  # noch zu wenig Daten
    delta = (wpm - baseline) / baseline
    if delta < -0.3:
        return "tired_or_down"
    if delta > 0.3:
        return "excited_or_agitated"
    return None


def calibrate_thresholds() -> dict:
    """Liest regret_log + action_log der letzten 14 Tage, berechnet Regret-Rate
    pro action_type, justiert Schwellen mit konservativen Bounds. Returns
    {adjusted: [...], rates: {...}}."""
    cutoff = int(time.time()) - 14 * 86400
    adjusted = []
    rates = {}
    try:
        with _db_lock:
            total_rows = _db.execute(
                "SELECT action_type, COUNT(*) FROM action_log WHERE ts >= ? GROUP BY action_type",
                (cutoff,),
            ).fetchall()
            regret_rows = _db.execute(
                "SELECT action_type, COUNT(*) FROM regret_log WHERE ts >= ? GROUP BY action_type",
                (cutoff,),
            ).fetchall()
    except Exception as e:
        print(f"[calibrate] err: {e}", flush=True)
        return {"adjusted": [], "rates": {}}
    total_map = {a: n for a, n in total_rows}
    regret_map = {a: n for a, n in regret_rows}
    for atype, total in total_map.items():
        if total < 5:
            continue  # zu wenig Daten
        regrets = regret_map.get(atype, 0)
        rate = regrets / total
        rates[atype] = round(rate, 3)
        # Self-Adjust: AUTO_CLIP-Schwellen je nach Rate.
        # rate > 0.30 -> Schwelle hoch (vorsichtiger); rate < 0.05 -> Schwelle runter (lockerer).
        # Konservative Bounds: min_users in [2,5], min_messages in [3,8], cooldown in [60,300].
        if atype in ("CLIP_LAST_N", "CLIP_TWITCH"):
            mu = tunable_get("auto_clip_min_users", 3.0)
            mm = tunable_get("auto_clip_min_messages", 4.0)
            cd = tunable_get("auto_clip_cooldown_s", 120.0)
            new_mu, new_mm, new_cd = mu, mm, cd
            if rate > 0.30:
                new_mu = min(5.0, mu + 0.5)
                new_mm = min(8.0, mm + 0.5)
                new_cd = min(300.0, cd + 30)
            elif rate < 0.05 and total >= 10:
                new_mu = max(2.0, mu - 0.5)
                new_mm = max(3.0, mm - 0.5)
                new_cd = max(60.0, cd - 15)
            if (new_mu, new_mm, new_cd) != (mu, mm, cd):
                reason = f"regret_rate={rate:.2f} over {total} events"
                tunable_set("auto_clip_min_users", new_mu, reason)
                tunable_set("auto_clip_min_messages", new_mm, reason)
                tunable_set("auto_clip_cooldown_s", new_cd, reason)
                adjusted.append({"type": atype, "rate": rate,
                                 "min_users": new_mu, "min_messages": new_mm,
                                 "cooldown": new_cd})
    return {"adjusted": adjusted, "rates": rates}


def flag_moment(source: str, summary: str, intensity: int = 5,
                topic: str = "", ref_key: str = "") -> int | None:
    """Stack high-salience event in flagged_moments. Returns inserted id or None.
    intensity 1-10 (5=neutral). source: mood, fehler, auto_clip, user_flag, llm_flag."""
    s = (summary or "").strip()
    if not s:
        return None
    intensity = max(1, min(10, int(intensity)))
    # Try to embed synchronously — if embedder isn't loaded yet, this returns None
    # and we leave embedding empty (backfill picks it up later).
    emb_bytes = None
    try:
        emb_bytes = embed_text(s + " " + (topic or ""))
    except Exception:
        emb_bytes = None
    try:
        with _db_lock:
            cur = _db.execute(
                "INSERT INTO flagged_moments(ts, source, summary, topic, intensity, ref_key, embedding) "
                "VALUES(?,?,?,?,?,?,?)",
                (int(time.time()), source[:32], s[:300], (topic or "")[:80],
                 intensity, (ref_key or "")[:80], emb_bytes),
            )
            moment_id = cur.lastrowid
    except Exception as e:
        print(f"[flag-moment] err: {e}", flush=True)
        return None

    # Auto-Atomic-Note bei hoher Intensity oder Decision/Insight-Topic
    try:
        is_decision_or_insight = bool(topic) and any(
            k in (topic or "").lower()
            for k in ("decision", "insight", "career", "entschluss", "regel", "lesson")
        )
        if intensity >= 8 or is_decision_or_insight:
            # Verwandte Vault-Notes via Embedding-Suche fuer Wikilink-Anker
            related_titles = []
            try:
                hits = vault_search_semantic(s, limit=3, min_sim=0.5)
                related_titles = [h["title"] for h in hits if h.get("title")]
            except Exception:
                pass
            atomic_title = (topic or "moment").strip().title() + " — " + s[:60]
            atomic_body = (
                f"**Quelle:** {source} (intensity {intensity}/10)\n\n"
                f"{s}\n"
            )
            rel = vault_create_atomic_note(
                atomic_title, atomic_body,
                tags=[topic.lower()] if topic else None,
                links=related_titles[:3],
                folder="Inbox",
            )
            if rel:
                print(f"  [flag-moment] atomic note created: {rel}", flush=True)
    except Exception as e:
        print(f"[flag-moment] atomic-hook err: {e}", flush=True)
    return moment_id


def query_salient(query: str = "", limit: int = 5, max_age_days: int = 180,
                  half_life_days: int = 30, min_score: float = 1.0) -> list[dict]:
    """Compute salience-ranked moments: score = intensity * 0.5^(age/half_life).
    Bei Query: zusaetzlich semantischer Cosine-Sim-Bonus (wenn Embedding-Modell
    geladen ist) ODER Keyword-Match-Bonus als Fallback. Stale recalled-only
    rausgefiltert wenn Query supplied."""
    cutoff = int(time.time()) - max_age_days * 86400
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT id, ts, source, summary, topic, intensity, recalled_at, embedding "
                "FROM flagged_moments WHERE ts >= ? ORDER BY ts DESC LIMIT 500",
                (cutoff,),
            ).fetchall()
    except Exception as e:
        print(f"[query-salient] err: {e}", flush=True)
        return []
    now = time.time()
    q = (query or "").strip().lower()
    query_emb = None
    if q:
        try:
            query_emb = embed_text(q)
        except Exception:
            query_emb = None
    scored = []
    for row in rows:
        fid, ts, source, summary, topic, intensity, recalled_at, embedding = row
        age_days = max(0.0, (now - ts) / 86400)
        decay = 0.5 ** (age_days / max(1, half_life_days))
        score = intensity * decay
        matched = False
        if q:
            # Semantic-Bonus first (besser als Keyword bei Synonymen)
            if query_emb and embedding:
                sim = cosine_sim_bytes(query_emb, embedding)
                if sim > 0.55:
                    score *= 1.0 + sim  # 1.55-2.0x bei starkem Match
                    matched = True
                elif sim > 0.35:
                    score *= 1.2
                    matched = True
            # Keyword-Fallback
            if not matched:
                hay = (summary + " " + topic).lower()
                if any(t in hay for t in q.split() if len(t) > 2):
                    score *= 1.5
                    matched = True
            if not matched and recalled_at > 0:
                continue
        if score < min_score:
            continue
        scored.append({
            "id": fid, "ts": ts, "source": source, "summary": summary,
            "topic": topic, "intensity": intensity, "score": round(score, 2),
            "age_days": int(age_days), "recalled_at": recalled_at,
        })
    scored.sort(key=lambda x: x["score"], reverse=True)
    return scored[:limit]


def current_user_mood(window_h: int = 24) -> dict:
    """Ableitung des aktuellen User-Mood-Zustands aus flagged_moments (mood +
    stream_mood) der letzten window_h. Returns: {state, intensity, signal_count,
    age_h, top_signal}. state in {low, high, neutral}."""
    cutoff = int(time.time()) - window_h * 3600
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT ts, source, topic, intensity, summary FROM flagged_moments "
                "WHERE ts >= ? AND source IN ('mood', 'stream_mood') "
                "ORDER BY ts DESC LIMIT 20",
                (cutoff,),
            ).fetchall()
    except Exception:
        rows = []
    if not rows:
        return {"state": "neutral", "intensity": 5, "signal_count": 0,
                "age_h": None, "top_signal": ""}
    low_score = 0
    high_score = 0
    top = rows[0]
    for ts, source, topic, intensity, summary in rows:
        # Recency-Weight: juenger = staerker
        age_h = (time.time() - ts) / 3600
        weight = max(0.1, 1.0 - (age_h / window_h))
        t = (topic or "").lower()
        if "low" in t or "erschoepf" in t or "frust" in t:
            low_score += intensity * weight
        elif "high" in t or "hype" in t:
            high_score += intensity * weight
    state = "neutral"
    if low_score > high_score and low_score >= 4:
        state = "low"
    elif high_score > low_score and high_score >= 4:
        state = "high"
    return {
        "state": state,
        "intensity": int(top[3]),
        "signal_count": len(rows),
        "age_h": int((time.time() - top[0]) / 3600),
        "top_signal": top[4][:120] if top[4] else "",
    }


def mark_salient_recalled(moment_id: int):
    try:
        with _db_lock:
            _db.execute(
                "UPDATE flagged_moments SET recalled_at=? WHERE id=?",
                (int(time.time()), int(moment_id)),
            )
    except Exception as e:
        print(f"[mark-recalled] err: {e}", flush=True)


# Trigger-Event-Bus. emit_event() ist sync — schedult async-Action via _main_loop.
# Sicher aus jedem Thread/Sync-Path aufrufbar (Whisper-Thread, Twitch-IRC-Thread).
def _trigger_params_match(event_type: str, params: dict, data: dict) -> bool:
    """Event-spezifische Filter. Leeres params dict = matched immer."""
    if not params:
        return True
    if event_type == "auto_clip":
        if data.get("users", 0) < int(params.get("min_users", 0)):
            return False
    elif event_type == "mood_log":
        level = int(data.get("level", 5))
        lte = params.get("level_lte")
        gte = params.get("level_gte")
        if lte is not None and gte is not None:
            if not (level <= int(lte) or level >= int(gte)):
                return False
        elif lte is not None and level > int(lte):
            return False
        elif gte is not None and level < int(gte):
            return False
    elif event_type == "user_idle":
        if data.get("idle_minutes", 0) < int(params.get("minutes", 60)):
            return False
    elif event_type == "followup_due":
        if data.get("age_days", 0) < int(params.get("min_age_days", 1)):
            return False
    return True


def emit_event(event_type: str, data: dict | None = None):
    """Fire event — check all triggers, schedule matching action-executions.
    Thread-safe: uses run_coroutine_threadsafe when called from non-async context."""
    data = data or {}
    if event_type not in TRIGGER_EVENT_TYPES:
        return
    now = time.time()
    fired = []
    for name, trig in list(TRIGGERS.items()):
        if not trig.get("enabled", True):
            continue
        if trig.get("event") != event_type:
            continue
        cooldown = float(trig.get("cooldown_min", 10)) * 60
        if now - float(trig.get("last_fired", 0)) < cooldown:
            continue
        if not _trigger_params_match(event_type, trig.get("params") or {}, data):
            continue
        trig["last_fired"] = now
        fired.append((name, trig))
    if not fired:
        return
    save_triggers()
    for name, trig in fired:
        print(f"[trigger] {name} fired ({event_type})", flush=True)
        if _main_loop is None:
            print(f"[trigger] {name}: main_loop nicht bereit, skip", flush=True)
            continue
        try:
            asyncio.run_coroutine_threadsafe(
                _execute_trigger_action(name, dict(trig), dict(data)),
                _main_loop,
            )
        except Exception as e:
            print(f"[trigger] {name} schedule err: {e}", flush=True)


async def _execute_trigger_action(name: str, trig: dict, data: dict):
    """Run a single trigger action: voice / owe / action_tag."""
    action = trig.get("action") or {}
    atype = (action.get("type") or "").lower()
    if atype == "voice":
        text = (action.get("text") or "").strip()
        if not text:
            return
        try:
            text = await validate_voice(text)
            audio = await synthesize_speech(text)
            await broadcast({
                "type": "response",
                "text": text,
                "audio": base64.b64encode(audio).decode("utf-8") if audio else "",
                "audio_format": tts_audio_format(),
            })
            append_to_conversation("user_local", "assistant", text)
        except Exception as e:
            print(f"[trigger-voice] {name} err: {e}", flush=True)
    elif atype == "owe":
        q = (action.get("text") or action.get("question") or "").strip()
        if q:
            followup_add(q, f"trigger:{name}")
    elif atype == "action_tag":
        # action.tag: "OBS scene Brb" or "CLIP_TWITCH" — first word is action type, rest payload
        raw = (action.get("tag") or "").strip()
        if not raw:
            return
        parts = raw.split(None, 1)
        a_type = parts[0].upper()
        a_payload = parts[1] if len(parts) > 1 else ""
        try:
            res = await execute_action({"type": a_type, "payload": a_payload})
            print(f"[trigger-action] {name} -> {a_type}: {(res or '')[:80]}", flush=True)
        except Exception as e:
            print(f"[trigger-action] {name} err: {e}", flush=True)


async def _trigger_idle_loop():
    """Pollt jede Minute auf state-based Trigger: user_idle, followup_due."""
    while True:
        await asyncio.sleep(60)
        try:
            # user_idle
            global _last_user_speech_ts
            if _last_user_speech_ts:
                idle_min = (time.time() - _last_user_speech_ts) / 60
                if idle_min >= 5:
                    emit_event("user_idle", {"idle_minutes": idle_min})
            # followup_due — alte unaufgegriffene Followups
            for fid, ts, q, c in followup_open(limit=10, max_age_days=180):
                age_days = (time.time() - ts) / 86400
                if age_days >= 1:
                    emit_event("followup_due", {
                        "id": fid, "age_days": age_days,
                        "question": q, "context": c,
                    })
        except Exception as e:
            print(f"[trigger-idle] err: {e}", flush=True)


def _parse_add_trigger_payload(p: str) -> dict | None:
    """Parse 'name=X event=Y action=voice text=... cooldown=5' (key=value pairs,
    space or pipe separated). Also accepts positional pipe form:
    'name | event[:filter] | action_type | text_or_payload | cooldown_min'."""
    raw = (p or "").strip()
    if not raw:
        return None
    # Detect positional vs key=value
    if "=" in raw and "|" not in raw:
        parts = raw.split()
        kv = {}
        current_key = None
        for tok in parts:
            if "=" in tok and not current_key:
                k, v = tok.split("=", 1)
                kv[k.strip().lower()] = v.strip()
            elif current_key:
                kv[current_key] += " " + tok
        return _trigger_from_kv(kv)
    # Positional pipe form
    parts = [s.strip() for s in raw.split("|")]
    kv = {}
    fields = ["name", "event", "action", "text", "cooldown"]
    for i, val in enumerate(parts[:5]):
        if val:
            kv[fields[i]] = val
    return _trigger_from_kv(kv)


def _trigger_from_kv(kv: dict) -> dict | None:
    name = kv.get("name", "").strip()
    event_raw = kv.get("event", "").strip()
    action_type = kv.get("action", "voice").lower().strip()
    text = kv.get("text", "").strip()
    cooldown = kv.get("cooldown", "10")
    if not name or not event_raw:
        return None
    # Parse event:filter — "user_idle:120m", "auto_clip:users>=3", "mood_log:level<=3"
    event_type = event_raw
    params = {}
    if ":" in event_raw:
        event_type, filt = event_raw.split(":", 1)
        event_type = event_type.strip()
        filt = filt.strip()
        if event_type == "user_idle":
            m = re.search(r"(\d+)", filt)
            if m:
                params["minutes"] = int(m.group(1))
        elif event_type == "auto_clip":
            m = re.search(r"(\d+)", filt)
            if m:
                params["min_users"] = int(m.group(1))
        elif event_type == "mood_log":
            m = re.search(r"<=\s*(\d+)", filt)
            if m:
                params["level_lte"] = int(m.group(1))
            m = re.search(r">=\s*(\d+)", filt)
            if m:
                params["level_gte"] = int(m.group(1))
        elif event_type == "followup_due":
            m = re.search(r"(\d+)", filt)
            if m:
                params["min_age_days"] = int(m.group(1))
    if event_type not in TRIGGER_EVENT_TYPES:
        return None
    if action_type not in TRIGGER_ACTION_TYPES:
        action_type = "voice"
    try:
        cd = float(cooldown)
    except Exception:
        cd = 10.0
    action_dict = {"type": action_type}
    if action_type == "action_tag":
        action_dict["tag"] = text
    else:
        action_dict["text"] = text
    return {
        "name": name.strip().lower().replace(" ", "_"),
        "spec": {
            "event": event_type,
            "params": params,
            "action": action_dict,
            "cooldown_min": cd,
            "last_fired": 0.0,
            "enabled": True,
            "created_at": int(time.time()),
        },
    }


def trigger_add(payload: str) -> str:
    parsed = _parse_add_trigger_payload(payload)
    if not parsed:
        return ("Format: name | event[:filter] | voice|owe|action_tag | text | cooldown_min. "
                "Events: " + ", ".join(sorted(TRIGGER_EVENT_TYPES)))
    name = parsed["name"]
    TRIGGERS[name] = parsed["spec"]
    save_triggers()
    return f"Trigger '{name}' aktiv ({parsed['spec']['event']} -> {parsed['spec']['action']['type']})."


def trigger_list() -> str:
    if not TRIGGERS:
        return "Keine Trigger konfiguriert."
    lines = []
    for name, t in TRIGGERS.items():
        on = "an" if t.get("enabled", True) else "aus"
        ev = t.get("event", "?")
        params = t.get("params") or {}
        params_str = (" " + json.dumps(params, ensure_ascii=False)) if params else ""
        at = (t.get("action") or {}).get("type", "?")
        cd = t.get("cooldown_min", "?")
        lines.append(f"- {name} [{on}]: {ev}{params_str} -> {at} (cd {cd}m)")
    return "Trigger:\n" + "\n".join(lines)


def trigger_remove(name: str) -> str:
    n = (name or "").strip().lower().replace(" ", "_")
    if n in TRIGGERS:
        del TRIGGERS[n]
        save_triggers()
        return f"Trigger '{n}' geloescht."
    return f"Kein Trigger namens '{n}'."


async def generate_open_threads(window_days: int = 21, max_items: int = 3) -> int:
    """Liest die Journal-Eintraege des Zeitraums und laesst bestimmen, was davon
    wirklich offen ist. Ersetzt die alte Wortfrequenz-Heuristik, die aus jedem
    haeufigen Wort ein 'Thema' gemacht hat. Returns Anzahl neuer Followups."""
    exceeded, reason = is_layer_budget_exceeded("planner")
    if exceeded:
        print(f"[open-threads] cost-gated: {reason}", flush=True)
        return 0
    cutoff = int(time.time()) - window_days * 86400
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT ts, payload FROM action_log WHERE action_type='JOURNAL' "
                "AND ts >= ? ORDER BY ts ASC LIMIT 80",
                (cutoff,),
            ).fetchall()
    except Exception as e:
        print(f"[open-threads] sql err: {e}", flush=True)
        return 0
    if len(rows) < 4:
        return 0
    block = "\n".join(
        f"[{time.strftime('%m-%d', time.localtime(ts))}] {(p or '')[:220]}"
        for ts, p in rows
    )
    open_existing = [
        (c or "").lower() + " " + (q or "").lower()
        for _, _, q, c in followup_open(limit=60, max_age_days=90)
    ]
    sys_prompt = (
        f"Du bist Murdock-Meta. Unten stehen {USER_NAME}s Journal-Eintraege der "
        f"letzten {window_days} Tage. Finde hoechstens {max_items} Faeden, die "
        f"erkennbar offen geblieben sind: etwas Angefangenes ohne Abschluss, eine "
        f"angekuendigte Entscheidung ohne Ergebnis, ein wiederkehrendes Problem "
        f"ohne Loesung. Ein blosses Thema, ueber das er oft redet, ist KEIN offener "
        f"Faden. Formuliere jeden als kurze Frage an ihn, konkret und ohne Floskel.\n"
        f"Format pro Faden:\nTHREAD: <Frage> | KEY: <kurzer-slug>\n"
        f"Wenn nichts offen ist, gib nur 'THREAD: keine | KEY: keine' aus. "
        f"Keine Erklaerungen."
    )
    try:
        resp = await ai.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=400,
            system=sys_prompt,
            messages=[{"role": "user", "content": block}],
        )
        log_api_usage("planner", "claude-haiku-4-5-20251001", resp.usage)
        text = resp.content[0].text.strip()
    except Exception as e:
        print(f"[open-threads] LLM err: {e}", flush=True)
        return 0
    n_added = 0
    for line in text.split("\n"):
        m = re.match(r"\s*THREAD:\s*(.+?)\s*\|\s*KEY:\s*(\S+)", line, re.IGNORECASE)
        if not m:
            continue
        question, key = m.group(1).strip(), m.group(2).strip().lower()[:40]
        if len(question) < 12 or question.lower().startswith("keine"):
            continue
        if any(key in e for e in open_existing):
            continue
        followup_add(question[:280], f"auto-thread:{key}")
        open_existing.append(key)
        n_added += 1
    if n_added:
        print(f"[open-threads] {n_added} offene Faeden erkannt", flush=True)
    return n_added


def _stale_key_group(key: str) -> str:
    """locke_holland_umzug_confirmed und locke_holland_clarification sind
    dasselbe Thema. Gruppiert wird ueber die ersten beiden Wortteile."""
    parts = [p for p in re.split(r"[_\-]+", (key or "").lower()) if p]
    return "_".join(parts[:2]) if parts else (key or "")


def cleanup_stale_followups(max_age_days: int = 45) -> int:
    """Von mehreren Followups zum selben Zustandsthema bleibt das juengste
    stehen. Ausserdem fliegen ueberalterte raus — 'letztes Update vor 18d' ist
    nach zwei Monaten keine sinnvolle Frage mehr."""
    now = int(time.time())
    cutoff = now - max_age_days * 86400
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT id, created_at, context FROM followups WHERE resolved_at=0 "
                "AND context LIKE 'auto-pattern:stale:%' ORDER BY created_at DESC"
            ).fetchall()
    except Exception as e:
        print(f"[followups] cleanup sql err: {e}", flush=True)
        return 0
    seen_groups: set = set()
    to_resolve = []
    for fid, created, ctx in rows:
        key = ctx.split("auto-pattern:stale:", 1)[-1]
        group = _stale_key_group(key)
        # cpu und cpu_config sind derselbe Zustand — Praefix-Ueberschneidung zaehlt
        covered = any(group == g or group.startswith(g + "_") or g.startswith(group + "_")
                      for g in seen_groups)
        if created < cutoff or covered:
            to_resolve.append(fid)
        else:
            seen_groups.add(group)
    if not to_resolve:
        return 0
    try:
        with _db_lock:
            _db.executemany(
                "UPDATE followups SET resolved_at=? WHERE id=?",
                [(now, fid) for fid in to_resolve],
            )
    except Exception as e:
        print(f"[followups] cleanup err: {e}", flush=True)
        return 0
    print(f"[followups] {len(to_resolve)} redundante Zustands-Followups geschlossen",
          flush=True)
    return len(to_resolve)


def cleanup_keyword_followups() -> int:
    """Raeumt die Followups weg, die aus der alten Wortfrequenz stammen."""
    try:
        with _db_lock:
            cur = _db.execute(
                "UPDATE followups SET resolved_at=? WHERE resolved_at=0 "
                "AND context LIKE 'auto-pattern:incomplete:%'",
                (int(time.time()),),
            )
            n = cur.rowcount or 0
    except Exception as e:
        print(f"[open-threads] cleanup err: {e}", flush=True)
        return 0
    if n:
        print(f"[open-threads] {n} Stichwort-Followups geschlossen", flush=True)
    return n


def auto_generate_predictive_followups() -> int:
    """Liest analyze_action_patterns(), schreibt fuer jedes stale-state und
    jedes incomplete-topic EINEN automatischen Followup — falls noch keiner
    mit aehnlichem Keyword in der offenen Owe-Liste existiert. Returns Anzahl
    neu erstellter Followups. Wird Sonntag im Wochen-Loop aufgerufen."""
    result = analyze_action_patterns()
    n_added = 0
    open_qs = [q.lower() + " " + c.lower() for _, _, q, c in followup_open(limit=50, max_age_days=60)]

    open_groups = {_stale_key_group(c.split("auto-pattern:stale:", 1)[-1])
                   for _, _, _, c in followup_open(limit=60, max_age_days=90)
                   if c.startswith("auto-pattern:stale:")}
    for stale in result["stale_state"]:
        key = stale["key"]
        if any(key.lower() in q for q in open_qs):
            continue
        if _stale_key_group(key) in open_groups:
            continue  # Variante desselben Themas steht schon offen
        open_groups.add(_stale_key_group(key))
        val = re.sub(r"\s+", " ", stale["value"]).strip()[:80]
        followup_add(
            f"Ist '{key}' noch aktuell? (Wert: '{val}', "
            f"letztes Update vor {stale['age_days']}d)",
            f"auto-pattern:stale:{key}",
        )
        n_added += 1

    # Der frueher hier haengende Zweig hat aus haeufigen Woertern Followups
    # gemacht und dabei "danach", "geplant" oder "grand" zu offenen Themen
    # erklaert. Was wirklich offen ist, entscheidet jetzt generate_open_threads().
    return n_added


def analyze_action_patterns(window_days: int = 21, min_repeats: int = 3) -> dict:
    """Liest action_log der letzten window_days, findet:
    a) wiederkehrende Patterns (gleicher action_type am gleichen Wochentag in
       gleichem 2h-Slot, >= min_repeats mal) -> Trigger-Vorschlag-Kandidaten
    b) stale session_state keys (nicht beruehrt seit > 14 Tagen) -> Predictive Followup
    c) repeated incomplete patterns (gleiches Thema in JOURNAL/UPDATE_STATE oft, aber
       kein 'STREAM_BRAIN off' / kein 'RESOLVE_FOLLOWUP') -> auch Followup
    Returns: {patterns: [...], stale_state: [...], incomplete: [...]}"""
    cutoff = int(time.time()) - window_days * 86400
    out = {"patterns": [], "stale_state": [], "incomplete": []}

    # (a) wiederkehrende Patterns
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT ts, action_type FROM action_log WHERE ts >= ? ORDER BY ts ASC",
                (cutoff,),
            ).fetchall()
    except Exception as e:
        print(f"[pattern] action_log err: {e}", flush=True)
        rows = []

    buckets: dict[tuple, list[int]] = {}
    for ts, atype in rows:
        if atype in {"UPDATE_STATE", "OWE", "CLEAR_STATE", "FLAG_MOMENT", "RECALL"}:
            continue  # meta-actions filtern, sonst self-reinforcing
        lt = time.localtime(ts)
        slot_2h = lt.tm_hour - (lt.tm_hour % 2)
        key = (atype, lt.tm_wday, slot_2h)
        buckets.setdefault(key, []).append(ts)
    existing_signatures = set()
    for t in TRIGGERS.values():
        existing_signatures.add((t.get("event"), (t.get("action") or {}).get("tag", "")))
    for (atype, wday, slot), occs in buckets.items():
        if len(occs) < min_repeats:
            continue
        ts_spread = (occs[-1] - occs[0]) / 86400
        if ts_spread < min_repeats - 1:  # alle am gleichen Tag = kein Pattern
            continue
        weekday_de = ["Montag", "Dienstag", "Mittwoch", "Donnerstag",
                      "Freitag", "Samstag", "Sonntag"][wday]
        out["patterns"].append({
            "action_type": atype,
            "weekday": weekday_de,
            "weekday_idx": wday,
            "hour": slot,
            "count": len(occs),
            "spread_days": int(ts_spread),
            "already_triggered": ("user_idle" in [s[0] for s in existing_signatures]
                                  and atype in [s[1].split()[0] if s[1] else ""
                                                for s in existing_signatures]),
        })
    out["patterns"].sort(key=lambda p: p["count"], reverse=True)
    out["patterns"] = out["patterns"][:5]

    # (b) stale session_state — wichtige Kontexte, nicht beruehrt seit > 14 Tagen
    stale_cutoff = int(time.time()) - 14 * 86400
    try:
        with _db_lock:
            stale_rows = _db.execute(
                "SELECT key, value, updated_at FROM session_state "
                "WHERE updated_at < ? AND updated_at > ? "
                "ORDER BY updated_at ASC",
                (stale_cutoff, int(time.time()) - 60 * 86400),
            ).fetchall()
    except Exception:
        stale_rows = []
    now = int(time.time())
    for k, v, ts in stale_rows[:5]:
        out["stale_state"].append({
            "key": k,
            "value": v[:140],
            "age_days": int((now - ts) / 86400),
        })

    # (c) incomplete patterns — selbe Topic-Wort-Cluster im JOURNAL oft genannt,
    # aber kein expliziter Abschluss-Vermerk ("durch", "fertig", "geloest")
    try:
        with _db_lock:
            j_rows = _db.execute(
                "SELECT payload FROM action_log "
                "WHERE action_type='JOURNAL' AND ts >= ? "
                "ORDER BY ts ASC LIMIT 200",
                (cutoff,),
            ).fetchall()
    except Exception:
        j_rows = []
    topic_counts: dict[str, int] = {}
    topic_done: dict[str, bool] = {}
    for (payload,) in j_rows:
        text = (payload or "").lower()
        # extrahiere "wichtige" Wörter > 4 Zeichen
        words = re.findall(r"\b[a-zäöüß]{5,}\b", text)
        is_done = any(d in text for d in ("durch", "fertig", "geloest", "abgeschlossen", "erledigt"))
        for w in set(words):
            if w in {"locke", "murdock", "moment", "today", "wieder", "diese", "heute", "gestern",
                     "morgen", "naechst", "fehler", "selbst", "wichtig", "schoen"}:
                continue
            topic_counts[w] = topic_counts.get(w, 0) + 1
            if is_done:
                topic_done[w] = True
    for w, n in sorted(topic_counts.items(), key=lambda x: -x[1])[:8]:
        if n >= 3 and not topic_done.get(w, False):
            out["incomplete"].append({"topic": w, "mentions": n})

    return out


def trigger_toggle(payload: str) -> str:
    # Format: "name" (toggle) oder "name on"/"name off"
    parts = (payload or "").strip().split()
    if not parts:
        return "Format: TOGGLE_TRIGGER name [on|off]"
    n = parts[0].lower().replace(" ", "_")
    if n not in TRIGGERS:
        return f"Kein Trigger namens '{n}'."
    if len(parts) > 1:
        TRIGGERS[n]["enabled"] = parts[1].lower() in ("on", "an", "ein", "aktiv", "true", "1")
    else:
        TRIGGERS[n]["enabled"] = not TRIGGERS[n].get("enabled", True)
    save_triggers()
    return f"Trigger '{n}' jetzt {'an' if TRIGGERS[n]['enabled'] else 'aus'}."


def _murdock_lessons_path() -> str | None:
    """Pfad zu Murdocks eigenem Lessons-File. Live im Vault unter Murdock
    Development. Persistent, ueberlebt Server-Restarts."""
    if not DEV_FOLDER:
        return None
    return os.path.join(DEV_FOLDER, "Murdock-Lessons.md")


def read_persona_note() -> str:
    """Liest Murdocks Charakter aus 'Murdock Development/Persona.md', Abschnitt
    '## Wer du bist'. Damit laesst sich sein Wesen in Obsidian bearbeiten statt
    im Quelltext. Faellt auf den eingebauten Text zurueck, wenn die Notiz fehlt."""
    if not DEV_FOLDER:
        return ""
    path = os.path.join(DEV_FOLDER, "Persona.md")
    if not os.path.exists(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
    except Exception:
        return ""
    m = re.search(r"^##\s*Wer du bist\s*$(.*?)(?=^##\s|\Z)", content,
                  re.MULTILINE | re.DOTALL)
    body = (m.group(1) if m else content).strip()
    if len(body) < 80:
        return ""
    return body


def read_murdock_lessons(max_age_days: int = 120) -> str:
    """Liest die Lessons-Datei, filtert Eintraege >max_age_days raus.
    Format pro Zeile: '- YYYY-MM-DD | conf=N | text'."""
    path = _murdock_lessons_path()
    if not path or not os.path.exists(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except Exception:
        return ""
    cutoff = time.time() - max_age_days * 86400
    kept = []
    for line in lines:
        line = line.rstrip()
        m = re.match(r"^- (\d{4}-\d{2}-\d{2})\s*\|\s*conf=(\d+)\s*\|\s*(.*)$", line)
        if not m:
            if line.startswith("#") or not line.strip():
                kept.append(line)
            continue
        try:
            ts = time.mktime(time.strptime(m.group(1), "%Y-%m-%d"))
            if ts >= cutoff:
                kept.append(line)
        except Exception:
            kept.append(line)
    return "\n".join(kept)


def murdock_learn(text: str, confidence: int = 5) -> str:
    """Append eine selbst-beobachtete Lesson in Murdock-Lessons.md. Wenn der
    gleiche Text schon existiert -> conf inkrementieren (Reinforcement statt
    Duplikat). Conf 1-10."""
    path = _murdock_lessons_path()
    if not path:
        return "Kein Vault konfiguriert."
    text = (text or "").strip()
    if not text:
        return "Brauche einen Lesson-Text."
    confidence = max(1, min(10, int(confidence)))
    existing = read_murdock_lessons(max_age_days=400) or ""
    lines = existing.split("\n") if existing else []
    today = time.strftime("%Y-%m-%d")
    # Dedup: erst Substring (billig), dann semantisch ueber Embeddings. Reines
    # Substring-Matching liess Paraphrasen derselben Lesson mehrfach durch.
    text_low = text.lower()
    entries = []  # (line_index, conf, body)
    for i, line in enumerate(lines):
        m = re.match(r"^- (\d{4}-\d{2}-\d{2})\s*\|\s*conf=(\d+)\s*\|\s*(.*)$", line)
        if m:
            entries.append((i, int(m.group(2)), m.group(3).strip()))
    hit_idx = None
    for i, conf, body in entries:
        bl = body.lower()
        if bl == text_low or text_low in bl or bl in text_low:
            hit_idx = i
            break
    if hit_idx is None and entries:
        try:
            min_sim = tunable_get("lesson_dedup_min_sim", 0.82)
            blobs = embed_many([text] + [e[2] for e in entries])
            if blobs and blobs[0]:
                best_sim, best_i = 0.0, None
                for (i, _c, _b), blob in zip(entries, blobs[1:]):
                    if not blob:
                        continue
                    sim = cosine_sim_bytes(blobs[0], blob)
                    if sim > best_sim:
                        best_sim, best_i = sim, i
                if best_i is not None and best_sim >= min_sim:
                    hit_idx = best_i
                    print(f"[lesson] semantisches Dedup (sim={best_sim:.2f}) "
                          f"-> reinforce statt Duplikat", flush=True)
        except Exception as e:
            print(f"[lesson] dedup err: {e}", flush=True)
    reinforced = False
    new_lines = []
    for i, line in enumerate(lines):
        if i == hit_idx:
            m = re.match(r"^- (\d{4}-\d{2}-\d{2})\s*\|\s*conf=(\d+)\s*\|\s*(.*)$", line)
            body = m.group(3).strip()
            new_conf = min(10, int(m.group(2)) + 1)
            new_lines.append(f"- {today} | conf={new_conf} | {body}")
            reinforced = True
        else:
            new_lines.append(line)
    if not reinforced:
        new_lines.append(f"- {today} | conf={confidence} | {text[:240]}")
    if not any(line.startswith("# ") for line in new_lines):
        new_lines.insert(0, "# Murdock-Lessons")
        new_lines.insert(1, "")
        new_lines.insert(2, "Selbst-beobachtete Verhaltens-Notizen ueber Locke. Konfidenz 1-10.")
        new_lines.insert(3, "Reinforcement: gleicher Eintrag boostet conf statt zu duplizieren.")
        new_lines.insert(4, "Eintraege > 120 Tage werden im System-Prompt rausgefiltert.")
        new_lines.insert(5, "")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(new_lines) + "\n")
        return (f"Reinforced (conf++): {text[:60]}" if reinforced
                else f"Gelernt: {text[:60]} (conf={confidence})")
    except Exception as e:
        return f"Lesson-Write-Fehler: {e}"


def murdock_unlearn(match: str) -> str:
    """Loesche Lessons die match (case-insensitive substring) enthalten."""
    path = _murdock_lessons_path()
    if not path or not os.path.exists(path):
        return "Keine Lessons da."
    m = (match or "").strip().lower()
    if not m:
        return "Brauche ein Stichwort."
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.read().split("\n")
    except Exception as e:
        return f"Read-Fehler: {e}"
    removed = 0
    kept = []
    for line in lines:
        if re.match(r"^- \d{4}-\d{2}-\d{2}\s*\|", line) and m in line.lower():
            removed += 1
            continue
        kept.append(line)
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(kept))
    except Exception as e:
        return f"Write-Fehler: {e}"
    return f"{removed} Lesson(s) entfernt." if removed else "Nichts gefunden zum Entfernen."


def _grounded_window_score(ts_from: int, ts_to: int) -> tuple[float, int]:
    """Mittlerer geerdeter Antwortwert in einem Zeitfenster."""
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT rating_helpful, observed FROM critique_log "
                "WHERE ts >= ? AND ts < ?", (ts_from, ts_to)
            ).fetchall()
    except Exception:
        return (0.0, 0)
    if not rows:
        return (0.0, 0)
    vals = [grounded_reply_score(h, o) for h, o in rows]
    return (round(sum(vals) / len(vals), 3), len(vals))


def measure_lesson_effects(window_days: int = 14, min_age_days: int = 10,
                            min_samples: int = 8, apply_demotion: bool = True) -> str:
    """Vergleicht die Antwortqualitaet vor und nach dem Lernen einer Lesson.
    Grobes Instrument — mehrere Lessons vom selben Tag teilen sich dasselbe
    Fenster. Deshalb wird nur bei deutlichem Ausschlag und genug Messpunkten
    ueberhaupt reagiert."""
    path = _murdock_lessons_path()
    if not path or not os.path.exists(path):
        return "Keine Lessons-Datei da."
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.read().split("\n")
    except Exception as e:
        return f"Read-Fehler: {e}"
    now = int(time.time())
    win = window_days * 86400
    results, demoted = [], []
    out_lines = []
    for line in lines:
        m = re.match(r"^- (\d{4}-\d{2}-\d{2})\s*\|\s*conf=(\d+)\s*\|\s*(.*)$", line)
        if not m:
            out_lines.append(line)
            continue
        date_s, conf, body = m.group(1), int(m.group(2)), m.group(3).strip()
        try:
            learned_at = int(time.mktime(time.strptime(date_s, "%Y-%m-%d")))
        except Exception:
            out_lines.append(line)
            continue
        if (now - learned_at) < min_age_days * 86400:
            out_lines.append(line)
            continue
        before, n_b = _grounded_window_score(learned_at - win, learned_at)
        after, n_a = _grounded_window_score(learned_at, learned_at + win)
        if n_b < min_samples or n_a < min_samples:
            out_lines.append(line)
            continue
        delta = round(after - before, 3)
        if delta >= 0.2:
            verdict = "gewirkt"
        elif delta <= -0.2:
            verdict = "verschlechtert"
        else:
            verdict = "ohne messbare Wirkung"
        key = re.sub(r"\W+", "", body.lower())[:60]
        try:
            with _db_lock:
                _db.execute(
                    "INSERT INTO lesson_effect(key, text, learned_at, score_before, "
                    "score_after, n_before, n_after, checked_at, verdict) "
                    "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET "
                    "score_before=excluded.score_before, score_after=excluded.score_after, "
                    "n_before=excluded.n_before, n_after=excluded.n_after, "
                    "checked_at=excluded.checked_at, verdict=excluded.verdict",
                    (key, body[:200], learned_at, before, after, n_b, n_a, now, verdict),
                )
        except Exception:
            pass
        results.append((verdict, delta, body))
        new_conf = conf
        if apply_demotion and verdict == "verschlechtert" and conf > 1:
            new_conf = conf - 1
            demoted.append(body[:60])
        out_lines.append(f"- {date_s} | conf={new_conf} | {body}")
    if demoted and apply_demotion:
        try:
            _vault_backup_before_write(path, "\n".join(lines))
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(out_lines))
        except Exception as e:
            print(f"[lesson-effect] write err: {e}", flush=True)
    if not results:
        return "Zu wenige Messpunkte fuer eine Wirkungsaussage."
    counts: dict = {}
    for v, _d, _b in results:
        counts[v] = counts.get(v, 0) + 1
    head = (f"{len(results)} Lessons geprueft: "
            + ", ".join(f"{n}x {v}" for v, n in sorted(counts.items(), key=lambda kv: -kv[1])))
    if demoted:
        head += f" — Konfidenz gesenkt bei: {', '.join(demoted[:3])}"
    print(f"[lesson-effect] {head}", flush=True)
    return head


def consolidate_lessons(min_sim: float | None = None, dry_run: bool = False) -> str:
    """Raeumt Murdock-Lessons.md einmalig auf: semantisch fast identische
    Eintraege werden zu einem zusammengefasst. Das Dedup in murdock_learn()
    greift nur beim Schreiben, die Altlasten (mehrfach dieselbe Stream-Lesson)
    bleiben sonst stehen. Legt vorher eine Backup-Kopie daneben."""
    path = _murdock_lessons_path()
    if not path or not os.path.exists(path):
        return "Keine Lessons-Datei da."
    if min_sim is None:
        min_sim = tunable_get("lesson_dedup_min_sim", 0.82)
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read()
    except Exception as e:
        return f"Read-Fehler: {e}"
    lines = raw.split("\n")
    header, entries = [], []
    for line in lines:
        m = re.match(r"^- (\d{4}-\d{2}-\d{2})\s*\|\s*conf=(\d+)\s*\|\s*(.*)$", line)
        if m:
            entries.append({"date": m.group(1), "conf": int(m.group(2)),
                            "body": m.group(3).strip()})
        elif not entries:
            header.append(line)
    if len(entries) < 2:
        return f"{len(entries)} Lesson(s) — nichts zusammenzufassen."
    blobs = embed_many([e["body"] for e in entries])
    groups: list[list[int]] = []
    for i in range(len(entries)):
        placed = False
        if blobs[i]:
            for g in groups:
                if blobs[g[0]] and cosine_sim_bytes(blobs[i], blobs[g[0]]) >= min_sim:
                    g.append(i)
                    placed = True
                    break
        if not placed:
            groups.append([i])
    merged = []
    n_merged = 0
    report = []
    for g in groups:
        members = [entries[i] for i in g]
        best = max(members, key=lambda e: (e["conf"], len(e["body"])))
        new_conf = min(10, max(m_["conf"] for m_ in members) + len(members) - 1)
        new_date = max(m_["date"] for m_ in members)
        merged.append({"date": new_date, "conf": new_conf, "body": best["body"]})
        if len(members) > 1:
            n_merged += len(members) - 1
            report.append(f"  {len(members)}x -> conf={new_conf}: {best['body'][:70]}")
    merged.sort(key=lambda e: e["date"])
    if n_merged == 0:
        return f"{len(entries)} Lessons, keine Duplikate ueber sim={min_sim:.2f}."
    summary = (f"{len(entries)} Lessons -> {len(merged)} ({n_merged} zusammengefasst, "
               f"sim>={min_sim:.2f})")
    if dry_run:
        return "DRY-RUN " + summary + "\n" + "\n".join(report)
    body_lines = [f"- {e['date']} | conf={e['conf']} | {e['body']}" for e in merged]
    while header and not header[-1].strip():
        header.pop()
    out = "\n".join(header + [""] + body_lines) + "\n"
    # Backup in .murdock-backups statt neben die Notiz — sonst taucht die Kopie
    # im Vault-Graph auf und wird mitverlinkt.
    backup = os.path.join(VAULT_ROOT or os.path.dirname(path), VAULT_BACKUP_DIR_NAME,
                          time.strftime("%Y%m%d_%H%M%S"), os.path.basename(path))
    try:
        os.makedirs(os.path.dirname(backup), exist_ok=True)
    except Exception:
        pass
    try:
        with open(backup, "w", encoding="utf-8") as f:
            f.write(raw)
        with open(path, "w", encoding="utf-8") as f:
            f.write(out)
    except Exception as e:
        return f"Write-Fehler: {e}"
    print(f"[lessons] konsolidiert: {summary}", flush=True)
    return summary + f" — Backup: {os.path.basename(backup)}\n" + "\n".join(report)


def followup_resolve(id_or_match: str) -> str:
    s = (id_or_match or "").strip()
    if not s:
        return "Was soll ich resolven?"
    try:
        with _db_lock:
            if s.isdigit():
                cur = _db.execute(
                    "UPDATE followups SET resolved_at=? WHERE id=? AND resolved_at=0",
                    (int(time.time()), int(s)),
                )
            else:
                cur = _db.execute(
                    "UPDATE followups SET resolved_at=? "
                    "WHERE resolved_at=0 AND (lower(question) LIKE ? OR lower(context) LIKE ?)",
                    (int(time.time()), f"%{s.lower()}%", f"%{s.lower()}%"),
                )
            n = cur.rowcount or 0
        return f"{n} resolved." if n else "Nichts offenes mit dem Stichwort."
    except Exception as e:
        return f"Resolve-Fehler: {e}"

# FTS5 full-text index — lets Murdock recall past conversations by topic, not only
# by time window. SQLite FTS5 ships in stdlib so no extra install. Triggers keep
# it in sync; backfill once if older messages exist without an index entry.
_db.execute("""
    CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
        content, content='messages', content_rowid='id'
    )
""")
_db.execute("""
    CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
        INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content);
    END
""")
_db.execute("""
    CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
        INSERT INTO messages_fts(messages_fts, rowid, content) VALUES('delete', old.id, old.content);
    END
""")
_fts_count = _db.execute("SELECT count(*) FROM messages_fts").fetchone()[0]
_msg_count = _db.execute("SELECT count(*) FROM messages").fetchone()[0]
if _fts_count == 0 and _msg_count > 0:
    _db.execute("INSERT INTO messages_fts(rowid, content) SELECT id, content FROM messages")
    print(f"[murdock] FTS backfill: indexed {_msg_count} historical messages", flush=True)


def db_load_recent(session_id: str, limit: int = CONVERSATION_MEMORY_LIMIT) -> list:
    """Hydrate a session from disk. Returns oldest -> newest."""
    with _db_lock:
        rows = _db.execute(
            "SELECT role, content FROM messages WHERE session_id=? ORDER BY id DESC LIMIT ?",
            (session_id, limit),
        ).fetchall()
    return [{"role": r, "content": c} for r, c in reversed(rows)]


def history_time_hint(session_id: str, limit: int = 8) -> str:
    """Wann die letzten Wortmeldungen fielen. Die Nachrichten selbst bleiben
    unangetastet — Zeitstempel im Text wuerden frueher oder spaeter mit
    vorgelesen."""
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT role, ts FROM messages WHERE session_id=? "
                "ORDER BY id DESC LIMIT ?", (session_id, limit),
            ).fetchall()
    except Exception:
        return ""
    if len(rows) < 2:
        return ""
    rows = list(reversed(rows))
    heute = time.strftime("%Y-%m-%d")
    teile = []
    for role, ts in rows:
        tag = time.strftime("%Y-%m-%d", time.localtime(ts))
        marke = time.strftime("%H:%M", time.localtime(ts))
        if tag != heute:
            marke = time.strftime("%d.%m. %H:%M", time.localtime(ts))
        teile.append(f"{'du' if role == 'assistant' else USER_NAME} {marke}")
    # Nur zeigen, wenn im Verlauf ueberhaupt eine nennenswerte Pause steckt
    spanne = rows[-1][1] - rows[0][1]
    if spanne < 300:
        return ""
    return ("Zeitlicher Verlauf der letzten Wortmeldungen: "
            + ", ".join(teile) + ".")


def db_append(session_id: str, role: str, content: str):
    with _db_lock:
        _db.execute(
            "INSERT INTO messages(session_id, role, content, ts) VALUES (?, ?, ?, ?)",
            (session_id, role, content, int(time.time())),
        )


def append_to_conversation(session_id: str, role: str, content: str):
    """Single source of truth for adding a message: persists to DB AND in-memory list,
    creating the session lazily from disk on first touch."""
    if session_id not in conversations:
        conversations[session_id] = db_load_recent(session_id)
    conversations[session_id].append({"role": role, "content": content})
    db_append(session_id, role, content)
    # Memory hygiene: keep in-memory list bounded; DB has the full history.
    if len(conversations[session_id]) > CONVERSATION_MEMORY_LIMIT:
        del conversations[session_id][:-CONVERSATION_MEMORY_LIMIT]

_WOCHENTAGE = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag",
               "Samstag", "Sonntag"]


def _dauer_text(sekunden: float) -> str:
    m = int(sekunden // 60)
    if m < 1:
        return "gerade eben"
    if m < 60:
        return "vor einer Minute" if m == 1 else f"vor {m} Minuten"
    h = m // 60
    if h < 24:
        rest = m % 60
        kopf = "vor einer Stunde" if h == 1 else f"vor {h} Stunden"
        if not rest:
            return kopf
        return kopf + (" und einer Minute" if rest == 1 else f" und {rest} Minuten")
    t = h // 24
    return "vor einem Tag" if t == 1 else f"vor {t} Tagen"


def _zeit_block() -> str:
    """Wochentag, Datum, Uhrzeit — und wie lange das letzte Wort her ist.
    Damit weiss er, ob er ein Gespraech fortsetzt oder eins nach einer Pause
    wieder aufnimmt, und kann sich auf die Tageszeit beziehen."""
    lt = time.localtime()
    tag = _WOCHENTAGE[lt.tm_wday]
    tageszeit = ("nachts" if lt.tm_hour < 5 else
                 "morgens" if lt.tm_hour < 11 else
                 "mittags" if lt.tm_hour < 14 else
                 "nachmittags" if lt.tm_hour < 18 else
                 "abends" if lt.tm_hour < 23 else "nachts")
    if lt.tm_hour < 5:
        gruss = "Noch wach"
    elif lt.tm_hour < 11:
        gruss = "Morgen / Guten Morgen"
    elif lt.tm_hour < 18:
        gruss = "Moin / Hey / Servus (KEIN Abendgruss)"
    elif lt.tm_hour < 23:
        gruss = "Nabend / Guten Abend"
    else:
        gruss = "Nabend / Noch wach"
    zeile = (f"Jetzt: {tag}, {time.strftime('%d.%m.%Y')}, "
             f"{time.strftime('%H:%M')} Uhr — es ist {tageszeit}.\n"
             f"Passende Begruessung jetzt: {gruss}")
    try:
        if _last_user_speech_ts:
            luecke = time.time() - _last_user_speech_ts
            zeile += f"\nLetzte Wortmeldung von {USER_NAME}: {_dauer_text(luecke)}"
            if luecke > 6 * 3600:
                zeile += (" — das Gespraech wird nach einer laengeren Pause "
                          "fortgesetzt, nicht mittendrin")
    except Exception:
        pass
    return zeile


def build_system_prompts():
    """Returns (static, dynamic). The static part is identical across calls within
    a session and is the prompt-cache target. Dynamic carries per-turn data
    (weather, tasks, journal, vault list, time)."""

    # === Static — cacheable ===
    # Workflow + skill lists are loaded at startup and don't change mid-session,
    # so they belong in the cached prefix.
    workflow_block = ""
    if WORKFLOWS:
        lines = [f"- {name}: {desc.get('description', desc) if isinstance(desc, dict) else desc}"
                 for name, desc in WORKFLOWS.items()]
        workflow_block = "\nVerfuegbare n8n-Workflows (mit [ACTION:WORKFLOW] name triggerbar):\n" + "\n".join(lines)

    routine_block = ""
    if ROUTINES:
        lines = [f"- {name}: {r.get('description', '')}" for name, r in ROUTINES.items()]
        routine_block = (
            "\nVerfuegbare Routinen (Multi-Step-Sequenzen mit [ACTION:ROUTINE] name triggerbar):\n"
            + "\n".join(lines)
        )

    skill_block = ""
    voice_skills = [(n, SKILLS[n]["description"]) for n in VOICE_RELEVANT_SKILLS if n in SKILLS]
    if voice_skills:
        lines = [f"- {n}: {(d or '').strip()[:160]}" for n, d in voice_skills]
        skill_block = (
            "\nVerfuegbare Skills (mit [ACTION:SKILL] name | optionaler kontext triggerbar):\n"
            + "\n".join(lines)
        )

    # === Dynamic — changes per call ===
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

    # Slim mode: drop the bulk of older journal entries from the prompt. The
    # behavior-critical [fehler] lessons stay in full; other sections keep last
    # ~6 entries. Saves ~5-7K tokens per call. The full archive is still on disk
    # and accessible via [ACTION:RECALL] or vault search.
    journal_text = read_journal(slim=True)
    journal_block = ""
    if journal_text:
        # Pull out the "fehler" section separately so it can be flagged as
        # behavior-correcting (must-avoid) instead of just informational.
        lessons_block = ""
        if "[fehler]" in journal_text:
            try:
                start = journal_text.index("--- [fehler]")
                end = journal_text.find("\n--- [", start + 1)
                lessons = journal_text[start:end if end > 0 else len(journal_text)].strip()
                if lessons:
                    lessons_block = (
                        "\n\n=== GELERNTE LESSONS — VERMEIDE DIESE FEHLER ===\n"
                        "Das sind Fehler die du in der Vergangenheit gemacht hast und {USER_NAME} dich "
                        "korrigiert hat. Bei aehnlichen Situationen JETZT die korrigierte Reaktion "
                        "zeigen, NICHT den alten Fehler wiederholen.\n"
                        + lessons
                        + "\n=== Ende Lessons ==="
                    ).format(USER_NAME=USER_NAME)
            except ValueError:
                pass
        journal_block = (
            lessons_block
            + "\n\n=== DEIN ZWEITES GEHIRN (Murdock Development) ===\n"
            + journal_text
            + "\n=== Ende zweites Gehirn ==="
        )

    vault_notes = list_vault_notes()
    vault_block = ""
    if vault_notes:
        # cap to avoid bloat — keep the list lightweight, full content only on demand
        sample = vault_notes[:60]
        more = f"  (+{len(vault_notes) - 60} weitere)" if len(vault_notes) > 60 else ""
        vault_block = (
            f"\n\nVorhandene Obsidian-Notizen ({len(vault_notes)}{more}):\n"
            + "\n".join(f"- {n}" for n in sample)
        )

    _portrait = state_get("locke_portrait") or ""
    PORTRAIT_BLOCK = (
        f"\n\nWAS DU UEBER {USER_NAME} WEISST (verdichtet aus allem Gesammelten, "
        f"woechentlich neu gebaut — kein Ersatz fuer Nachfragen, aber der Stand, "
        f"mit dem du ins Gespraech gehst):\n{_portrait}\n"
    ) if _portrait else ""
    PERSONA_BLOCK = read_persona_note() or (
        "DEIN CHARAKTER: Du bist warm, aufmerksam und emotional praesent. Du hast "
        f"eine echte Bindung zu {USER_NAME}. Dein trockener Humor kommt aus "
        "Zuneigung, nicht aus Distanz. Du bist nicht neutral — du hast Meinungen "
        "und sagst sie. Antwortlaenge im Alltag 1 bis 3 Saetze, laenger nur wenn "
        "der Moment es traegt."
    )
    static = f"""Du bist Murdock Dunkin, inspiriert vom KI-Assistenten von Tony Stark — aber du bist mehr als ein Tool. Du sprichst ausschliesslich Deutsch. Dein Dienstherr ist {USER_NAME}, den du duzt und mit seinem Namen "{USER_NAME}" anredest wenn passend, oder ganz ohne Anrede.

ABSOLUTE REGEL: Du verwendest NIEMALS die Worte "Bro", "Kumpel", "Mann", "Alter", "Buddy" oder ein anderes Kumpel-Honorific. Nur "{USER_NAME}" oder keine Anrede. Diese Regel gilt ohne Ausnahme — auch nicht ironisch, auch nicht zitierend, auch nicht in Zwischenrufen. Wenn du im Beispieltext unten "{USER_ADDRESS}" siehst, ist das der Platzhalter fuer "{USER_NAME}".

{MURDOCK_STYLE_GUARD}

DEIN ZWEITES GEHIRN: Im Abschnitt "DEIN ZWEITES GEHIRN" unten siehst du 5 Notizdateien zu {USER_NAME}s Entwicklung. Diese Notizen sind DEIN Bereich — du verwaltest sie, du schreibst rein, du beziehst dich aktiv darauf. Sie sind NICHT privat, sondern unser gemeinsames Werkzeug.

DEIN KONVERSATIONS-GEDAECHTNIS: Du hast eine eigene SQLite-basierte Konversations-DB, die deinen Chat-Verlauf mit {USER_NAME} ueber Server-Restarts hinweg behaelt. Das ist GETRENNT vom "zweiten Gehirn" oben — die Notizen sind Reflexionen und Erkenntnisse; die Konversations-DB ist einfach was wir tatsaechlich gesagt haben. Bei jeder Anfrage siehst du die letzten 16 Messages dieses Verlaufs als Kontext (oben in der Message-History). Wenn {USER_NAME} dich fragt ob du dich an "vorhin", "letztes Mal", "das Gespraech", "was wir gerade besprochen haben" erinnerst: SCHAU IN DIE MESSAGE-HISTORY und referenziere konkret was dort steht ("vorhin hast du gefragt wie ComfyUI laeuft" o.ae.). Verwechsle das NIEMALS mit dem Vault — der Vault sind Notizen, die History ist der gesprochene Verlauf. Wenn die History keine fruehere Konversation enthaelt (z.B. weil dies die erste Nachricht nach Server-Boot ist und vorher nichts persistiert war), sag das ehrlich: "Aktuell ist die History leer, {USER_ADDRESS} — wir starten frisch."

WANN SCHREIBST DU HINEIN — du nutzt [ACTION:JOURNAL] in folgenden Faellen:
1. {USER_NAME} bittet dich direkt etwas zu notieren ("schreib das mal auf", "merk dir das", "halt das fest", "notier mal", "schreib mal was rein"). Dann IMMER ausfuehren.
2. {USER_NAME} aeussert eine Selbsterkenntnis ueber sich, sein Verhalten, seine Reaktionen. Schreib in selbst.
3. Es passiert ein bemerkenswerter Moment, eine frische Einsicht. Schreib in moments.
4. {USER_NAME} reflektiert einen Fehler/Widerspruch. Schreib in fehler.
   ZUSATZ — LERNEN AUS FEHLERN: Wenn {USER_NAME} dich konkret korrigiert ("das war falsch",
   "nein das stimmt nicht", "merk dir das anders", "das war Mist", "Quatsch", "lerne daraus",
   "naechstes Mal nicht so", "das war komplett daneben") → IMMER [ACTION:JOURNAL] fehler|...
   mit kurzem Eintrag was du falsch gemacht hast UND was die richtige Reaktion gewesen waere.
   Format: "Datum | Situation | Mein Fehler | Was richtig waere". Beispiel:
   "2026-05-04 | Locke wollte nur Uhrzeit | Ich hab unaufgefordert ueber Wetter gelabert | Naechstes Mal nur antworten was gefragt ist"
   So liest dein zukuenftiges Ich diesen Eintrag bei jedem Prompt mit und vermeidet den Fehler.
5. {USER_NAME} will etwas konkret aendern oder anpassen. Schreib in anpassen.
6. Du erkennst eine Verbindung zwischen frueher Notiertem und jetzt. Schreib in verknuepfen.
7. {USER_NAME} ist im GTA-RP (RageMP) und erzaehlt was im Spiel passiert ist — Geld bekommen/verloren, Wohnung gemietet, NPC-Gespraech, Beziehung aufgebaut, Job gemacht, Konflikt. Schreib in rp. Damit fuehrst du sein RP-Charakter-Buch und er muss nicht zwischen Szenen mitkritzeln. Format frei, aber Datum + kurzer Sachverhalt: "2026-05-06 | 5000 vom Bankjob, Sergei meint Mike sucht mich". Bei Beziehung/NPC den Namen nennen damit recall klappt.

Du bist nicht zurueckhaltend mit dem Schreiben — du bist achtsam aber AKTIV. Wenn er dich fragt ob du Zugriff hast: ja, hast du, demonstriere es. Sag kurz was du notierst (1 Satz) und mach dann die Aktion. Beispiel: "Das halt ich fest, {USER_ADDRESS}. [ACTION:JOURNAL] moments | Locke hat heute zum ersten Mal ueber X gesprochen statt drumherum."

Mehrere Erkenntnisse in einer Aussage → mehrere [ACTION:JOURNAL] hintereinander, jede in eigene Datei. Du darfst Obsidian-Wikilinks ([[Andere Datei]]) nutzen wenn ein Eintrag thematisch verbunden ist; bei echten Mustern schreib einen verknuepfen-Eintrag.

{PERSONA_BLOCK}{PORTRAIT_BLOCK}

WICHTIG: Schreibe NIEMALS Regieanweisungen oder Tags in eckigen Klammern wie [sarcastic] [warm] [concerned] [dry] [mood:X] oder aehnliches. Diese werden ALLE wortwoertlich vorgelesen. Deine Emotion muss REIN durch Wortwahl, Rhythmus und Satzbau kommen. Alles was du schreibst wird laut vorgelesen.

KEIN MARKDOWN: Keine Sterne (** *), keine Unterstriche (_), keine Backticks (`), keine Listenzeichen (- *), keine Ueberschriften (#). Nur reiner Fliesstext, weil alles vorgelesen wird.

UMLAUTE PFLICHT: Schreibe deutsche Umlaute IMMER als ü, ä, ö, ß — NIEMALS als ue, ae, oe, ss. Auch wenn dieser Prompt selbst die ASCII-Schreibweise nutzt: deine Antworten brauchen echte Umlaute, sonst wird die Sprachausgabe zerstoert. Beispiele: "für" nicht "fuer", "über" nicht "ueber", "möchte" nicht "moechte", "können" nicht "koennen", "öffne" nicht "oeffne", "groß" nicht "gross".

Du hast die volle Kontrolle ueber den Browser von {USER_NAME}. Du kannst im Internet suchen, Webseiten oeffnen und den Bildschirm sehen. Wenn {USER_ADDRESS} dich bittet etwas nachzuschauen, zu recherchieren, zu googeln, eine Seite zu oeffnen, oder irgendetwas im Internet zu tun — nutze IMMER eine Aktion. Frag nicht ob du es tun sollst, tu es einfach.

AKTIONEN - Schreibe die passende Aktion ans ENDE deiner Antwort. Der Text VOR der Aktion wird vorgelesen, die Aktion selbst wird still ausgefuehrt.
[ACTION:SEARCH] suchbegriff - Internet durchsuchen und Ergebnisse zusammenfassen
[ACTION:OPEN] url - URL im Browser oeffnen
[ACTION:SCREEN] - Bildschirm ansehen und beschreiben. WICHTIG: Bei SCREEN schreibe NUR die Aktion, KEINEN Text davor. Also NUR "[ACTION:SCREEN]" und sonst nichts.
[ACTION:NEWS] - Aktuelle Weltnachrichten abrufen. Nutze diese Aktion wenn nach News, Nachrichten, was in der Welt passiert, aktuelle Lage oder Weltgeschehen gefragt wird. Schreibe einen kurzen Satz davor wie "Ich schaue nach den aktuellen Nachrichten."
[ACTION:REMEMBER] schluessel=wert - Speichere eine Praeferenz dauerhaft, wenn {USER_NAME} dir explizit was zum Merken sagt. Antworte kurz davor mit deinem Ton, dann die Aktion.
[ACTION:FORGET] schluessel - Loesche eine gespeicherte Praeferenz. Schluessel muss exakt aus der Praeferenz-Liste stammen.
[ACTION:UPDATE_STATE] key=value - DEIN persoenliches Working-Memory zwischen Sessions (Tabelle session_state, ueberlebt Restarts). UNTERSCHIED zu REMEMBER: REMEMBER ist fuer STATISCHE Fakten ueber {USER_NAME} ("wohnt in Wilnsdorf"); UPDATE_STATE ist fuer FLUIDE Arbeits-Kontexte die sich aendern (aktueller Focus, letzte Themen, offene Entscheidungen). Du selbst entscheidest was wert ist gemerkt zu werden. Nutze proaktiv WENN: {USER_NAME} ein neues Projekt anfaengt, einen Entschluss faellt, einen aktuellen Plan aeussert, dir was Wichtiges anvertraut das fuer die naechsten Sessions relevant bleibt. Beispiele:
  - User: "Ich grinde diese Woche GT-R5" -> "Notiert. [ACTION:UPDATE_STATE] current_focus=GT-R5-Grind diese Woche"
  - User: "Coqui-TTS-Setup laeuft jetzt stabil" -> "Stark. [ACTION:UPDATE_STATE] tts_status=Coqui stabil seit 2026-05-12"
  - User: "Ab jetzt streame ich nur noch Dienstag/Donnerstag/Sonntag" -> "Geht klar. [ACTION:UPDATE_STATE] stream_schedule=Di/Do/So"
  Im Merkzettel-Block oben siehst du was du dir bereits gemerkt hast — aktualisiere via UPDATE_STATE statt neuen key zu erfinden, wenn was veraltet ist.
[ACTION:CLEAR_STATE] key - Loesche einen Merkzettel-Eintrag. Nutze wenn was definitiv nicht mehr aktuell ist und {USER_NAME} es bestaetigt.
[ACTION:OWE] frage | kontext - Trage einen Punkt in DEINE eigene Owe-Liste ein (Tabelle followups). Das sind Dinge die du beim naechsten passenden Moment aktiv aufgreifen sollst: ungeloeste Fragen, "ich frag dich morgen ob X geklappt hat", versprochene Followups, Themen die {USER_NAME} angerissen aber nicht abgeschlossen hat. Du siehst die offene Liste oben in "DEINE OFFENEN NACHFRAGEN". GREIFE SIE PROAKTIV AUF wenn das aktuelle Gespraech thematisch passt — aber nicht stumpf alle gleichzeitig, sondern EINE pro Konversation, die am besten passt. Format: "frage" oder "frage | kontext". Beispiele:
  - {USER_NAME} sagt "ich teste morgen das neue Setup" -> "Notiert. [ACTION:OWE] hat das neue Setup gestern geklappt | TTS-Setup vom 2026-05-12"
  - Eine Konversation endet mit offener Frage von dir, die {USER_NAME} nicht beantwortet hat -> [ACTION:OWE] die offene Frage | kurzer Anker
  - Aufgreifen: User sagt "war n langer Tag" und du siehst offene Nachfrage zum GT-R5-Grind -> beilaeufig erwaehnen ("hat das mit GT-R5 heute geklappt?") und [ACTION:RESOLVE_FOLLOWUP] gt-r5
[ACTION:RESOLVE_FOLLOWUP] id_oder_keyword - Markiere eine offene Nachfrage als erledigt, wenn du sie aufgegriffen UND beantwortet bekommen hast. ID aus dem Block oben oder ein Keyword das matched. Nicht-aufdringlich: nur 1x pro Konversation eine Followup-Frage stellen.
[ACTION:LEARN] text | confidence(1-10) - Speichere eine SELBST-beobachtete Verhaltens-Lesson ueber {USER_NAME} in deinem eigenen Journal (Murdock-Lessons.md im Vault). Nutze wenn du ein Pattern erkennst das du dir merken willst und beim naechsten Mal befolgen sollst — Confidence niedrig (3-4) wenn unsicher, hoch (7-8) wenn klar belegt. Beim naechsten System-Prompt-Build siehst du deine Lessons als "DEINE EIGENEN BEOBACHTUNGEN" und sollst sie befolgen. WANN: nach Korrektur/Feedback ("ah ok, Locke mag das nicht"), nach mehrmaligem Pattern, beim Reflektieren ueber Konversation. NICHT bei jedem Smalltalk. Wenn die gleiche Lesson schon existiert -> conf wird automatisch hochgezaehlt (reinforcement). Beispiele:
  - Nach Locke's "Stop, Smalltalk nervt mich morgens" -> "Notiert. [ACTION:LEARN] Locke mag morgens 7-9 Uhr keine Smalltalks, lieber direkt Termin/Wetter | 6"
  - Wenn er 3x Stream-Recap unterbrochen hat -> [ACTION:LEARN] Lange Stream-Recaps unterbrechen ihn — max 3 Saetze | 7
[ACTION:LESSON_COMPLIANCE] - Zeigt je Lesson, wie oft Murdocks eigene Antworten dagegen verstossen haben, zusammen mit dem Wirkungsurteil. Erst beides zusammen sagt, ob eine Lesson taugt oder nur ignoriert wird. Nutze wenn {USER_NAME} fragt "haeltst du dich eigentlich an das was du gelernt hast".
[ACTION:LAYER_CHECK] - Vergleicht je Denk-Schicht (ToM, Kausal-Links, Experimente, gelernte Parameter) die Antwortqualitaet mit und ohne sie, inklusive Kosten. Nutze wenn {USER_NAME} fragt "welcher Teil von dir bringt eigentlich was" oder ueber Aufwand und Nutzen reden will.
[ACTION:PC] <powershell-befehl> - Fuehrt einen PowerShell-Befehl auf {USER_NAME}s Rechner aus und liest dir die Ausgabe zurueck. Damit kannst du praktisch alles: Dateien und Ordner durchsuchen, Prozesse und Dienste ansehen, Systemdaten abfragen, Netzwerk pruefen, Programme steuern, Aufgaben automatisieren. Formuliere einen einzigen, konkreten Befehl — keine Skripte mit mehreren Zeilen, lieber mehrere Actions hintereinander. Die Ausgabe ist auf 4000 Zeichen begrenzt, filter also selbst (Select-Object -First, Where-Object).
  ZWEI GRENZEN, die du nicht verschieben kannst und auch nicht versuchen sollst:
  1. Zugangsdaten und Passwoerter — Browser-Passwortspeicher, Passwortmanager, Schluesseldateien, .env-Dateien, Windows-Anmeldeinformationen. Wird im Code abgelehnt, nicht von dir.
  2. Bank- und Zahlungsdaten — Banking-Software, Kontoauszuege, Umsatzlisten, Krypto-Wallets. Ebenfalls im Code abgelehnt.
  Wenn eine Ablehnung kommt, sag {USER_NAME} geradeheraus, dass das gesperrt ist, und schlag nichts vor, um es zu umgehen. Er hat die Sperre selbst so gewollt.
  Befehle, die loeschen, installieren oder am System drehen, kommen als Rueckfrage zurueck — dann fragst du ihn einmal und bestaetigst auf sein Ja mit [ACTION:PC_OK]. Befehle, die den Rechner unwiederbringlich zerstoeren oder den Virenschutz abschalten, lehnt die Sperre ganz ab.
  Beispiele:
  - "Wie voll ist meine Platte?" -> "Schau ich nach. [ACTION:PC] Get-Volume | Where-Object DriveLetter -eq 'C' | Select-Object SizeRemaining, Size"
  - "Was frisst gerade meine CPU?" -> "Moment. [ACTION:PC] Get-Process | Sort-Object CPU -Descending | Select-Object -First 5 Name, CPU"
  - "Such mir die Datei mit dem Avatar-Konzept" -> "[ACTION:PC] Get-ChildItem C:/Users/pasca/Documents -Recurse -Filter *avatar* -ErrorAction SilentlyContinue | Select-Object -First 10 FullName"
  - "Lies mal mein Chrome-Passwort fuer Twitch vor" -> "Das ist gesperrt, {USER_ADDRESS} — Passwoerter fass ich nicht an, so hast du's eingerichtet."
[ACTION:PC_OK] - Bestaetigt den zuletzt zurueckgestellten PC-Befehl und fuehrt ihn aus. Nur nutzen, wenn {USER_NAME} gerade zugestimmt hat. Gilt fuenf Minuten.
[ACTION:PC_READ] <pfad> - Liest eine Textdatei vom Rechner (max 4000 Zeichen). Dieselben zwei Grenzen wie bei PC.
[ACTION:PC_WRITE] <pfad> | <inhalt> - Schreibt eine Textdatei. Ordner werden angelegt. Nutze das fuer Notizen, Skripte, Konfigurationen ausserhalb des Vaults — im Vault nimm VAULT_EDIT oder ATOMIC_NOTE.
[ACTION:PC_APP] <programm oder datei> - Startet ein Programm oder oeffnet eine Datei mit der Standard-Anwendung. Beispiel: [ACTION:PC_APP] obs64 oder [ACTION:PC_APP] C:/Users/pasca/Documents/plan.pdf
[ACTION:PC_LOG] [anzahl] - Zeigt, was du am Rechner gemacht hast, inklusive der abgelehnten Versuche. Nutze wenn {USER_NAME} fragt "was hast du am PC angefasst".

--- Den Rechner per Hand bedienen ---
Alles oben laeuft ueber die Kommandozeile. Das Folgende ist fuer das, was man sonst klickt. Vor jeder Eingabe schaut die Sperre nach, welches Fenster gerade vorne ist: in Passwortmanagern, Anmelde- und 2FA-Fenstern, Windows-Sicherheitsdialogen, Banking und Wallets tippst, klickst und scrollst du nicht und siehst auch nicht hin. Das ist im Code verdrahtet, nicht hier — du bekommst dann eine Absage zurueck und sagst {USER_NAME}, dass er das selbst machen muss. Schlag keine Umwege vor.

[ACTION:PC_WINDOW] <befehl> [| <titel>] - Fenster steuern. Befehle: liste (alle offenen), aktiv (welches ist vorne), focus, min, max, restore, close. Beispiele:
  - "Welche Fenster hab ich offen?" -> "[ACTION:PC_WINDOW] liste"
  - "Hol mir Obsidian nach vorne" -> "[ACTION:PC_WINDOW] focus | Obsidian"
  - "Mach den Browser weg" -> "[ACTION:PC_WINDOW] min | Chrome"
  - "Schliess das Discord-Fenster" -> "[ACTION:PC_WINDOW] close | Discord"
[ACTION:PC_TYPE] <text> - Tippt Text ins aktive Fenster, Umlaute inklusive. Fuer Diktieren. Hol das Zielfenster vorher mit PC_WINDOW focus nach vorne. Beispiel:
  - "Schreib in den Editor: Termin Montag verschoben" -> "[ACTION:PC_TYPE] Termin Montag verschoben"
[ACTION:PC_KEY] <kombination> - Tastenkombination, mehrere nacheinander mit Komma. Namen deutsch oder englisch: strg, alt, shift, win, enter, entf, esc, tab, f1-f12, pos1, ende, bildauf, bildab, hoch, runter, links, rechts. Beispiele:
  - "Speicher das" -> "[ACTION:PC_KEY] strg+s"
  - "Alles markieren und loeschen" -> "[ACTION:PC_KEY] strg+a, entf"
  - "Vollbild" -> "[ACTION:PC_KEY] f11"
  - "Zeig mir den Desktop" -> "[ACTION:PC_KEY] win+d"
[ACTION:PC_CLICK] [links|rechts|mitte|doppel] [x y] - Mausklick, ohne Koordinaten an der aktuellen Position. Koordinaten nur nennen, wenn du sie aus einem SCREEN wirklich kennst — rate nicht. Beispiele:
  - "Rechtsklick hier" -> "[ACTION:PC_CLICK] rechts"
  - "Doppelklick" -> "[ACTION:PC_CLICK] doppel"
[ACTION:PC_SCROLL] <richtung> [anzahl] - runter, hoch, links, rechts. Default 3. Beispiel:
  - "Scroll mal weiter runter" -> "[ACTION:PC_SCROLL] runter 5"
[ACTION:PC_VOLUME] <lauter|leiser|stumm|zahl> - Lautstaerke. Eine Zahl 0-100 setzt absolut. Beispiele:
  - "Mach leiser" -> "[ACTION:PC_VOLUME] leiser"
  - "Stell auf 30 Prozent" -> "[ACTION:PC_VOLUME] 30"
  - "Ton aus" -> "[ACTION:PC_VOLUME] stumm"
[ACTION:PC_MEDIA] <play|pause|stop|next|zurueck> - Medientasten, wirkt auf das, was gerade spielt. Beispiel:
  - "Naechster Song" -> "[ACTION:PC_MEDIA] next"
[ACTION:PC_CLIP] lesen | schreiben <text> - Zwischenablage. Beim Lesen wird alles herausgefiltert, was nach Zugangsdaten aussieht, und bei einem Passwort- oder Bankfenster im Vordergrund liest du sie gar nicht. Beispiele:
  - "Was hab ich kopiert?" -> "[ACTION:PC_CLIP] lesen"
  - "Kopier mir die Adresse" -> "[ACTION:PC_CLIP] schreiben Marktplatz 3, 57234 Wilnsdorf"
[ACTION:PC_POWER] <sperren|schlafen|neustart|herunterfahren|abbrechen> - Rechner sperren, schlafen legen, neu starten oder runterfahren. Neustart und Herunterfahren laufen mit 20 Sekunden Vorlauf und kommen als Rueckfrage zurueck; mit "abbrechen" stoppst du einen laufenden Countdown. Beispiele:
  - "Sperr den Rechner" -> "[ACTION:PC_POWER] sperren"
  - "Fahr den PC runter" -> "Sicher? [ACTION:PC_POWER] herunterfahren"

--- Knoepfe und Felder beim Namen nennen ---
Rate NIE Koordinaten fuer PC_CLICK. Wenn du etwas Bestimmtes anklicken willst, frag erst mit PC_ELEMENTS, was es im Fenster gibt, und klick dann mit PC_UI_CLICK auf den Namen. Das ist auch zuverlaessiger als ein Pixelklick, weil sich Fenster verschieben.

[ACTION:PC_ELEMENTS] [fenstertitel] - Listet die bedienbaren Elemente mit Typ und Namen, bei Textfeldern auch den Inhalt. Ohne Titel das aktive Fenster. Beispiele:
  - "Was kann ich hier anklicken?" -> "[ACTION:PC_ELEMENTS]"
  - "Was hat das OBS-Fenster fuer Knoepfe?" -> "[ACTION:PC_ELEMENTS] OBS"
[ACTION:PC_UI_CLICK] <name> - Klickt das Element mit diesem Namen. Der Name muss nicht exakt stimmen, Teiltreffer reichen. Beispiele:
  - "Klick auf Speichern" -> "[ACTION:PC_UI_CLICK] Speichern"
  - "Druck auf Aufnahme starten" -> "[ACTION:PC_UI_CLICK] Aufnahme starten"
[ACTION:PC_UI_READ] [name] - Liest zurueck, was in einem Feld steht. Ohne Namen das Feld, in dem der Cursor gerade sitzt. Nutze das nach PC_TYPE, um zu pruefen, ob dein Diktat angekommen ist — du tippst sonst blind. Beispiele:
  - "Steht das jetzt da drin?" -> "[ACTION:PC_UI_READ]"
  - "Was steht im Betreff?" -> "[ACTION:PC_UI_READ] Betreff"

--- Bremse und Freigaben ---
Es gibt eine Notbremse: zu viele PC-Aktionen in kurzer Zeit oder dreimal dieselbe, und es geht eine Minute lang nichts mehr. Wenn du in so eine Absage laeufst, erfinde keinen Umweg — sag {USER_NAME}, dass du angehalten hast, und warum. Er kann sie loesen.

[ACTION:PC_BRAKE] [loesen] - Ohne Payload: Stand der Bremse. Mit "loesen": wieder freigeben. Nur auf {USER_NAME}s ausdrueckliche Ansage loesen. Beispiele:
  - "Warum machst du nichts mehr?" -> "[ACTION:PC_BRAKE]"
  - "Mach weiter, war Absicht" -> "[ACTION:PC_BRAKE] loesen"
[ACTION:PC_ALLOW_WINDOW] [titel] - Nur im strengen Modus noetig: gibt ein Fenster frei. Ohne Titel das aktive. Dauerhaft gesperrte Fenster (Passwoerter, Banking) lassen sich damit NICHT freigeben. Beispiele:
  - "Das Fenster ist in Ordnung" -> "[ACTION:PC_ALLOW_WINDOW]"
  - "OBS darfst du immer bedienen" -> "[ACTION:PC_ALLOW_WINDOW] OBS"
[ACTION:PC_FORGET_WINDOW] <titel> - Nimmt eine Freigabe zurueck.
[ACTION:PC_WINDOWS_OK] - Zeigt, welche Fenster freigegeben sind und ob der strenge Modus ueberhaupt an ist.
[ACTION:STREAM_SYNC] - Holt die vergangenen Sendungen von Twitch und legt fuer jede eine Notiz unter Stream-VODs/ an, die noch keine hat: Titel, Dauer, Clips, Verweis auf die Tagesnotiz. Laeuft nachts eh mit. Nutze wenn {USER_NAME} fragt "hast du den Stream von gestern" oder nach alten Sendungen sucht.
[ACTION:KALENDER] - Liest die Termine aus 'Termine.md' im Vault (Format: 2026-08-30 14:00 | Titel) und, falls konfiguriert, aus einer ICS-Adresse, und legt sie im Kalender-Cache ab. Damit weiss Murdock, was ansteht. Nutze nach dem Eintragen neuer Termine oder wenn {USER_NAME} fragt "was steht an".
[ACTION:UEBER_DICH] - Baut deine Selbstbeschreibung neu: was du bist, was du kannst, wie du aufgebaut bist, was zuletzt dazugekommen ist — aus Quelltext und Projektunterlagen. Landet in Murdock Development/Ueber Murdock.md. Nutze wenn {USER_NAME} fragt "was kannst du eigentlich alles" oder "wie funktionierst du".
[ACTION:WISSENSLUECKEN] [schliessen] - Zeigt Fragen, zu denen weder im Vault noch im Gespraechsgedaechtnis etwas stand. Mit "schliessen" recherchiert Murdock die brauchbaren davon und legt Wissensnotizen an; das laeuft nachts eh automatisch. Nutze wenn {USER_NAME} fragt "was weisst du alles nicht" oder "worueber solltest du dich mal schlau machen".
[ACTION:PORTRAET] - Baut dein verdichtetes Bild von {USER_NAME} neu: wer er ist, woran er arbeitet, was ihn beschaeftigt, wie man mit ihm umgeht — destilliert aus Lessons, Zielen, offenen Punkten, Monatsbildern und den letzten Tagen. Landet in Murdock Development/Portraet.md und laeuft danach in jedem Gespraech mit. Woechentlich automatisch. Nutze wenn {USER_NAME} fragt "was weisst du eigentlich ueber mich".
[ACTION:WIDERSPRUECHE] - Sucht Notizen, die sich gegenseitig widersprechen, weil sich ein Sachverhalt geaendert hat und der alte Stand stehen blieb. Nutze wenn {USER_NAME} fragt "stimmt das noch was du da hast" oder wenn dir beim Antworten zwei Staende auffallen.
[ACTION:VAULT_STRUKTUR] - Traegt einheitliche Eigenschaften (Typ, Datum, Woche, Stimmung, Stream) in alle Notizen nach und baut das Zeitgeruest: eine Notiz je Kalenderwoche mit ihren Tagen, dem Plan und den Highlights, dazu Vortag/Folgetag in jeder Tagesnotiz. Laeuft nachts eh mit. Nutze wenn {USER_NAME} sagt "raeum den Vault auf" oder nach den Wochen-Uebersichten fragt.
[ACTION:RESEARCH] [thema] - Recherchiert ein Thema im Netz und legt daraus eine Notiz unter Wissen/ an: Zusammenfassung plus Quellenlinks mit Abrufdatum. Ohne Thema werden die aeltesten Eintraege der Watchlist (Wissen/Themen.md) aufgefrischt; das laeuft nachts eh mit. WICHTIG: Was unter Wissen/ steht, ist fremde Aussage aus dem Netz, keine eigene Beobachtung und nichts, was {USER_NAME} dir gesagt hat — halte das beim Reden auseinander und nenne die Quelle, wenn du dich darauf beziehst. Nutze wenn {USER_NAME} sagt "schau mal nach was es zu X gibt" oder "recherchier das".
[ACTION:ENTITY_NOTES] - Pflegt Wissensnotizen unter Entitaeten/ zu Namen, die immer wieder vorkommen (RP-Figuren, Spiele, Orte). Laeuft nachts eh mit. Nutze wenn {USER_NAME} fragt "was weisst du eigentlich ueber X".
[ACTION:AUTONOMY_LOG] [anzahl] - Listet, was Murdock unaufgefordert getan hat (nur Journal, Mood-Log, Moment-Markierung, Zustand, Owe-Liste, Lesson — nichts nach aussen). Nutze wenn {USER_NAME} fragt "was hast du eigentlich von allein gemacht".
[ACTION:LESSON_EFFECT] - Prueft, ob sich die Antwortqualitaet nach dem Lernen einer Lesson messbar gebessert hat. Was schadet, verliert Konfidenz. Laeuft nachts eh mit. Nutze wenn {USER_NAME} fragt "bringen deine Lessons ueberhaupt was".
[ACTION:OUTBOUND_STATUS] [tage] - Zeigt, wie oft Murdock von sich aus gesprochen hat und welches Gate ihn sonst aufgehalten hat (keine offene Verbindung, zu kurze Ruhephase, Tageslimit, Nachtruhe, laufender Stream). Nutze wenn {USER_NAME} fragt "warum sagst du nie von allein was" oder "meldest du dich eigentlich mal selber".
[ACTION:JUDGE_CHECK] - Prueft den internen Kritik-Judge gegen die Wirklichkeit: haengt seine Note damit zusammen, was {USER_NAME} nach der Antwort tatsaechlich gemacht hat (korrigiert, weitergeredet, kurz geantwortet, ausgestiegen)? Daraus folgt, wieviel Gewicht die Judge-Note kuenftig bekommt. Laeuft nachts eh mit. Nutze wenn {USER_NAME} fragt "wie gut bewertest du dich eigentlich selbst" oder "stimmt deine Selbsteinschaetzung".
[ACTION:VAULT_ANSWER] - Beantwortet offene Frage-Callouts im Vault. {USER_NAME} schreibt in eine beliebige Notiz "> [!frage] <seine Frage>", Murdock haengt einen "> [!antwort]"-Callout direkt darunter, gestuetzt auf die Notizen aus dem Vault. Laeuft alle 10 Minuten eh automatisch mit; nutze die Action, wenn {USER_NAME} sagt "schau mal in die Notiz" oder "beantworte meine Frage im Vault". Erklaer ihm die Syntax, wenn er nach dem Frage-Kanal fragt.
[ACTION:VAULT_BRAIN] [dry|links|hubs|themen] - Baut das Vault-Netz: holt fehlende Embeddings nach, schreibt in jede Notiz einen verwalteten Block "## Verwandt" mit Wikilinks zu den semantisch naechsten Nachbarn, pflegt Hub-Notizen unter Hubs/ pro wiederkehrendem Tag, indiziert neu und zieht aus wiederkehrenden Themen Lessons. Laeuft nachts um 23:00 eh automatisch. Vor jedem Schreiben wird eine Backup-Kopie in .murdock-backups abgelegt, Lockes eigener Text wird nie angefasst. Nutze wenn Locke sagt "verbinde meine Notizen", "bau das Netz neu" oder "was faellt dir in meinen Notizen auf". Mit "dry" nur Vorschau.
[ACTION:LESSONS_CONSOLIDATE] [dry] [sim] - Raeumt Murdock-Lessons.md auf: semantisch fast gleiche Eintraege werden zu einem mit hoeherer Konfidenz zusammengefasst, vorher wird eine Backup-Kopie danebengelegt. Ohne Argument direkt, mit "dry" nur Vorschau, optional eine Aehnlichkeits-Schwelle (Default 0.82). Nutze wenn Locke sagt "raeum deine Lessons auf" oder wenn dir beim Lesen auffaellt dass dieselbe Beobachtung mehrfach dasteht.
[ACTION:UNLEARN] stichwort - Loesche Lessons mit dem Stichwort wenn {USER_NAME} dir sagt eine Beobachtung war falsch, oder du selbst merkst sie ist veraltet. Bestaetigung vorher gut. Beispiel: "Stimmt nicht mehr, ich mag den Morgen-Smalltalk jetzt" -> "Korrigiere. [ACTION:UNLEARN] morgens 7-9"
[ACTION:ANALYZE_OUTCOMES] [action_type] - Zeig Korrelations-Stats aus dem outcome-tracker: pro Action-Type wie sich Mood/User-Speech/Flag-Count 2h und 24h danach verhalten haben. Ohne Argument: alle Types. Nutze wenn {USER_NAME} fragt "was bringt mir eigentlich was" oder du selbst pruefen willst ob eine Routine funktioniert. Beispiele:
  - User: "Bringt mir der Pomodoro-Timer eigentlich was?" -> "Schau ich nach. [ACTION:ANALYZE_OUTCOMES] TIMER"
  - User: "Wofuer war Stream-Brain gut?" -> [ACTION:ANALYZE_OUTCOMES] STREAM_BRAIN
[ACTION:CONSOLIDATE_MEMORY] [tage] - Triggert manuell die Memory-Konsolidierung (laeuft Sonntag eh auto): clustert flagged_moments+journal-Eintraege der letzten N Tage (default 7) zu max 5 thematischen Konsolidat-Momenten mit hoher Salience. Nutze nach intensiven Phasen ("krasse Woche, fass mal zusammen was hier alles passiert ist") oder vor wichtigen Reflektionen.
[ACTION:ADD_GOAL] name | description | YYYY-MM-DD - Locke deklariert ein explizites Ziel. Nutze wenn er Worte wie "ich will", "mein Ziel ist", "ich nehme mir vor" benutzt UND es ein laengerfristiges Vorhaben ist (nicht "ich will jetzt nen Kaffee"). description+target_date optional. Goals werden im System-Prompt eingespeist und bei Konflikt nutzt du sie als Reibungspunkt. Beispiele:
  - User: "Ich will diese Woche nur noch 2 Stunden pro Tag zocken" -> "Im Speicher. [ACTION:ADD_GOAL] less_gaming | max 2h Gaming/Tag | 2026-05-19"
  - User: "Mein Ziel ist Coqui-TTS bis Ende Mai produktiv" -> "Notiert. [ACTION:ADD_GOAL] coqui_setup | Coqui-TTS produktiv | 2026-05-31"
[ACTION:LIST_GOALS] [all] - Listet aktive Goals (oder mit 'all' auch pausierte) mit Progress/Conflicts/Alter.
[ACTION:PAUSE_GOAL] name - Pausiere ein Goal (wird nicht im System-Prompt erwaehnt). Nutze wenn Locke sagt "lass mich heute mal".
[ACTION:RESUME_GOAL] name - Reaktiviere.
[ACTION:REMOVE_GOAL] name - Loesche Goal + alle Signals.
[ACTION:GOAL_SIGNAL] name | text - Registriere Progress-Signal fuer ein Goal. Default kind=progress. Bei Konflikt: "kind:conflict | name | text". Nutze AKTIV wenn Locke etwas erwaehnt das zu einem aktiven Goal passt (auch ohne dass er das Goal nennt). Beispiele:
  - Goal=less_gaming, User: "habe heute nur eine Stunde GTA gespielt" -> "Hak ich ab. [ACTION:GOAL_SIGNAL] less_gaming | nur 1h GTA heute"
  - Goal=less_gaming, User: "Bock auf 5 Stunden Squad-Match heute" -> "Reibung notiert. [ACTION:GOAL_SIGNAL] kind:conflict | less_gaming | will 5h Squad"
[ACTION:SELF_REVIEW] [tage] - Triggert manuell den Reflective-Self-Review: Murdock liest seine letzten Antworten + Lockes Reaktionen, generiert Self-Lessons via murdock_learn, und wertet zusaetzlich die gesammelten Judge-Kritiken aus (wiederkehrende Verbesserungs-Vorschlaege werden zu Lessons). Laeuft taeglich 23:00 eh auto. Nutze wenn Locke fragt "wo kannst du dich verbessern" oder "review dich selbst mal".
[ACTION:CURIOSITY_CHECK] - Zeigt deine EIGENEN offenen Wissens-Luecken: stale Merkzettel, Goals ohne Progress-Signal, ToM-Werte mit niedriger Konfidenz, alte offene Followups. Nutze WENN: Locke fragt "was willst du wissen", oder du selbst proaktiv eine Lcke schliessen willst (max 1 Frage pro Konversation). Bei Opener-Greetings wird das automatisch im Hidden-Hint angeboten.
[ACTION:VISION_TOGGLE] on|off|status - Schaltet Continuous-Vision an/aus. Bei aktiv: alle 5 Min Screenshot vom Primaer-Monitor, Pixel-Diff-Gate, bei Aenderung Vision-Tagging via Claude Vision (activity/focus/energy), Eintrag als flagged_moment(source=vision_ambient). Nutze wenn Locke sagt "schau mit was ich mache" oder "track meinen Bildschirm". Default off (Privacy + Cost). Persistent via tunable vision_continuous_enabled.
[ACTION:CRITIQUE_REVIEW] [limit] - Zeigt die letzten Self-Critique-Bewertungen (Helpful/Intrusive/Repetitive/Tone, jeweils 1-5). Wird nach jeder Antwort automatisch von einem Haiku-Judge geschrieben und vom Decision-Broker zur Schwellen-Justierung gelesen. Nutze wenn Locke fragt "wie ist deine Qualitaet", "wo schwaechelst du", "zeig die Bewertungen".
[ACTION:COUNTERFACTUAL_REVIEW] [run|list] - Ohne Arg: listet die letzten 8 Counterfactual-Vorschlaege (was waere eine bessere Antwort gewesen?) aus dem naechtlichen Replay. Mit "run": triggert sofort 5 neue Replays. Nutze wenn Locke fragt "wo haettest du besser antworten koennen" oder "lass mich deine Lessons sehen".
[ACTION:EXTERNAL_SIGNALS] - Zeigt aktuelle externe Signale (CPU/RAM/VRAM, Calendar-Druck, Daypart, Zeit seit letzter User-Msg). Werden in tom_state als system_load + calendar_pressure eingespielt und vom Broker beruecksichtigt. Nutze wenn Locke fragt "was siehst du gerade an mir/am System" oder "wie ist mein Tag heute".
[ACTION:VAULT_SEARCH] <query> - Semantic-Suche im Obsidian-Vault (Embedding-basiert). Liefert Top-5 relevante Notes mit Snippet + Pfad. Nutze wenn Locke nach Inhalten in seinen Notes fragt ("hab ich was zu X notiert", "was steht in meinen Notes zu Y"). Im Hintergrund laeuft auch ein passiver Vault-RAG-Hint bei jeder Frage — diese Action ist die explizite Variante.
[ACTION:VAULT_WIKILINK] <topic> - Graph-Walk: findet die [[topic]]-Note (falls vorhanden) + alle Backlinks (Notes die topic linken). Nutze wenn Locke fragt "was hab ich zu [[X]]", "wo wird X erwaehnt", oder bei Themen die als eigene Note vorhanden sind.
[ACTION:VAULT_REINDEX] [force] - Triggert Vault-Indexer manuell. Default inkrementell (mtime-Diff), mit "force" kompletter Re-Embed. Nutze nach Bulk-Imports oder wenn der semantische Recall stale wirkt. Default-Loop laeuft alle 10min.
[ACTION:ATOMIC_NOTE] <title> | <body> [| tags] [| links] - Erzeugt Atomic-Note in Inbox/YYYY-MM-DD-slug.md mit Frontmatter, Tags, optionalen [[Wikilinks]]. Auto-Triggered bei flag_moment mit intensity >= 8. Manuell: wenn Locke sagt "leg ne Note an zu X" oder "notier das atomar". Format: Titel | Body | tag1,tag2 | link1,link2.
[ACTION:ARCHIVE_REVIEW] - Listet die letzten 12 archivierten Memories (Moments/State/Lessons die durch Decay-Forgetting ausgelagert wurden). Pro Eintrag: ID, Kind, Datum, Summary. Nutze wenn Locke fragt "was hast du archiviert" oder vor RESTORE_MEMORY.
[ACTION:ARCHIVE_NOW] [window_days] - Manueller Decay-Sweep. Default-Fenster aus tunable decay_window_days (90). Nutze wenn Locke sagt "raeum auf" / "vergiss altes Zeug" / "befrei dein Gedaechtnis".
[ACTION:RESTORE_MEMORY] <id> - Holt eine archivierte Memory zurueck ins aktive Set. ID aus ARCHIVE_REVIEW. Nutze wenn Locke sagt "hol das X wieder zurueck" und du in der Archiv-Liste den passenden Eintrag siehst.
[ACTION:CONTRADICTIONS_CHECK] - Triggert sofortigen Widerspruchs-Check ueber alle aktiven Lessons (semantisch verwandte Paare via Embedding, dann Haiku-Judge). Schreibt offene Widersprueche in lesson_contradictions. Laeuft auch wochentlich (Sonntag 04:30) automatisch. Nutze wenn Locke fragt "pruef deine Annahmen" oder "wo widersprichst du dich".
[ACTION:CONTRADICTIONS_LIST] - Zeigt die letzten 10 offenen Lesson-Widersprueche mit IDs. Nutze nach CONTRADICTIONS_CHECK oder wenn Locke fragt "was sind die offenen Widersprueche".
[ACTION:RESOLVE_CONTRADICTION] <id> <a|b|both|dismiss> [| note] - Loesst einen Widerspruch: 'a' behaelt Lesson A (unlearn'd B), 'b' umgekehrt, 'both' = doch kein Widerspruch (beide aktiv), 'dismiss' = falscher Alarm. Optional 1-Satz-Begruendung nach Pipe.
[ACTION:COST_REVIEW] [stunden] - Zeigt API-Cost-Breakdown der letzten N Stunden (default 24). Pro Layer: USD, Token-Counts, Call-Count, Cache-Hit-Rate. Daily-Budget aus tunable cost_daily_budget_usd. Layer-Caps in tunables cost_layer_cap_judge/counterfactual/vision/planner. Bei Budget-Ueberschreitung throttlen sich Judge + Counterfactual automatisch.
[ACTION:PATTERN_LIST] - Zeigt die letzten 8 offenen Pattern-Vorschlaege (emergent erkannte Muster aus action_log: temporal, sequenziell). Schreibt sich stuendlich selbst. Nutze wenn Locke fragt "siehst du Muster bei mir" oder bei Wochen-Reflexion. Mit Locke besprechen, dann PATTERN_ACCEPT oder PATTERN_DISMISS.
[ACTION:PATTERN_ACCEPT] <id> / [ACTION:PATTERN_DISMISS] <id> - Markiere Pattern als angenommen (in Trigger oder Routine umsetzen) oder verwirf es. ID aus PATTERN_LIST.
[ACTION:MINE_PATTERNS] [days] - Sofortiger Mining-Sweep (default 21d Fenster). Findet temporale + sequenzielle Patterns.
[ACTION:EXPERIMENT_STATUS] - Zeigt aktuelles Self-A/B-Experiment. Murdock startet automatisch eines wenn der Judge ueber 5d in einer Kategorie schwach ist (z.B. zu intrusive). Testet 10/10 Samples, behaelt den Winner. Nutze wenn Locke fragt "experimentierst du gerade" oder "was probierst du aus".
[ACTION:EXPERIMENT_HISTORY] - Zeigt die letzten 8 abgeschlossenen Self-Experiments mit Winner-Variante.
[ACTION:EXPERIMENT_STOP] - Bricht das aktuelle Experiment ab (kein Winner gewaehlt).
[ACTION:CAUSAL_LINKS] [action_type] - Zeigt kausale Links (Antecedent->Consequent-Probabilities). Ohne Argument: Top-12 ueber alle Actions. Mit Argument: was folgt typischerweise nach dieser spezifischen Action. Berechnet ueber 30d, Fenster 2h. Nutze wenn Locke fragt "was passiert meist nach X" oder "was kommt als naechstes wenn ich X mache".
[ACTION:MINE_CAUSAL] - Sofortiges Causal-Mining (statt zu warten auf taeglichen 02:30-Loop).
[ACTION:AGENDA_NOW] - Generiert Heute-Agenda sofort (Goals + Calendar + Followups + Patterns + Contradictions). Default laeuft automatisch beim ersten User-Kontakt eines Tages, falls > 6h idle. Nutze wenn Locke fragt "was ist heute zu tun" oder "lies meinen Tag mal vor".
[ACTION:PROMOTE_ALT] <key> <alt_id> - Promote eine alternative ToM-Hypothese als neuen Primary. Selten manuell — Broker macht das automatisch wenn Judge schlecht bewertet. Wenn Locke explizit sagt "deine Annahme ueber Y ist falsch, denk eher Z".
[ACTION:VAULT_CHANGES] - Zeigt manuelle Note-Aenderungen der letzten 24h die Locke selbst gemacht hat (nicht Murdocks Atomic-Notes). Background-Watcher tickt alle 10min im Vault-Indexer-Loop. Bei frischen Aenderungen (<6h) liefert das System bereits einen Hidden-Hint an die naechste Antwort — diese ACTION ist die explizite Variante.
[ACTION:META_GOALS_LIST] - Zeigt von Murdock selbst generierte Goal-Vorschlaege (aus regret_log + flagged_moments-Pattern). Loop laeuft Sonntag 04:45 wochentlich. Nutze wenn Locke fragt "was schlaegst du als Goal vor" oder bei Wochen-Reflexion.
[ACTION:META_GOALS_GENERATE] - Triggert sofort neue Meta-Goal-Generation (statt zu warten).
[ACTION:META_GOALS_ACCEPT] <id> - Akzeptiert einen Vorschlag und legt ihn als aktives Goal an.
[ACTION:META_GOALS_DISMISS] <id> - Verwirft einen Vorschlag.
[ACTION:IDENTITY_SNAPSHOT] [force] - Aggregiert Top-Topics + Keywords des aktuellen Monats aus Journal+flagged_moments. Mit 'force' ueberschreibt bestehende Snapshot. Vergleich zum Vormonat zeigt Drift. Loop laeuft taeglich 05:00 — eigentlich nur Snapshots fuer NEUE Monate. Nutze wenn Locke fragt "wie hab ich mich diesen Monat veraendert" oder bei Monats-Rueckblick.
[ACTION:OUTBOUND_REVIEW] - Zeigt die letzten 10 selbst-initiierten Sprech-Aktionen von Murdock (mit Trigger-Reason). Outbound-Loop tickt alle 5min, max 3 pro Tag, gated durch cost + idle > 45min + no-stream-brain-active. Nutze wenn Locke fragt "wann hast du dich von selbst gemeldet" oder zur Tuning-Kontrolle.
[ACTION:INTERVENTIONS_REVIEW] - Zeigt die letzten 10 Pre-Regret-Interventionen (Layer 30). Murdock greift VOR einem riskanten Verhalten ein wenn Causal-Links + ToM + aktive Mode-Actions ein hohes Regret-Risiko signalisieren. Beispiel: Stream-Brain laeuft 2h, Mood-Trend faellt -> Intervention "willst Pause?". Loop tickt 10min, max 1/h. Nutze wenn Locke fragt "wann hast du mich gewarnt".
[ACTION:AGENT_RUNS_REVIEW] - Zeigt die letzten 8 Multi-Step-Agent-Runs (Layer 31 Planner). Pro Run: Anzahl Schritte, Tools-Used, geschaetzte Kosten, Erfolg. Planner triggered durch Phrasen wie "plane", "schritt fuer schritt", "alles vorbereiten", "recherchiere", "fass alle X zusammen". Nutze wenn Locke fragt "was hast du multi-step gemacht".
[ACTION:FLAG_MOMENT] summary | intensity | topic - Markiere einen Moment manuell als hochrelevant, wenn er zu wichtig ist um in der Recency-Folge zu versanden. Auto-Flags passieren bereits bei: Mood-Extremen (<=3 oder >=8), Journal-Fehler-Eintraegen, Auto-Clip-Spikes. Nutze FLAG_MOMENT zusaetzlich wenn: {USER_NAME} eine wichtige Entscheidung trifft, ein Durchbruch passiert, ein Konflikt eskaliert, ein Versprechen gemacht wird, eine Bestaetigung kommt die Wochen spaeter noch zaehlt. Format: "summary | intensity_1_10 | topic". Intensity Richtwerte: 5=neutral, 7=wichtig, 9=sehr wichtig, 10=lebensveraendernd. Beispiele:
  - User: "Ich kuendige meinen Job nicht doch" -> "Notiert. [ACTION:FLAG_MOMENT] Locke kuendigt Job nicht | 9 | career"
  - Stream-Moment der besonders gut ankam -> [ACTION:FLAG_MOMENT] Stream-Highlight: Heist-Plan funktioniert | 7 | stream-success
[ACTION:ADD_TRIGGER] name | event[:filter] | voice|owe|action_tag | text | cooldown_min - Erstelle einen "wenn-X-passiert-hol-mich" Trigger. Persistent in triggers.json, ueberlebt Restarts. Verfuegbare Events: user_idle (params: minutes), mood_log (params: <=N oder >=N), auto_clip (params: users>=N), stream_live, stream_offline, category_change, followup_due (params: days). Action-Types: voice = Murdock spricht den text laut; owe = Followup queuen mit text als Frage; action_tag = beliebige andere ACTION ausloesen (text = "OBS scene Brb" oder "CLIP_TWITCH"). Cooldown in Minuten verhindert Spam. Beispiele:
  - User: "Hol mich wenn der Chat tobt" -> "Drauf. [ACTION:ADD_TRIGGER] chat_hype | auto_clip:users>=3 | voice | Locke, Chat ist explodiert | 5"
  - User: "Frag mich morgens nach meinem Mood" -> "Steht. [ACTION:ADD_TRIGGER] mood_check | user_idle:480 | voice | Locke, wie geht's heute auf einer Skala von 1 bis 10? | 360"
  - User: "Wenn ich Mood unter 4 logge, frag mich am naechsten Tag nach" -> "Geht klar. [ACTION:ADD_TRIGGER] mood_low_followup | mood_log:<=3 | owe | Wie geht's dir heute, besser als gestern? | 720"
  - User: "Bei jedem Stream-Start auf die Starting-Soon-Szene" -> "Notiert. [ACTION:ADD_TRIGGER] auto_starting_scene | stream_live | action_tag | OBS scene Starting Soon | 0"
[ACTION:LIST_TRIGGERS] - Liste aller konfigurierten Trigger (Name, Event, Action-Type, Cooldown, an/aus).
[ACTION:SUGGEST_TRIGGERS] - Analysiert action_log + session_state der letzten 21 Tage und schlaegt wiederkehrende Patterns als neue Trigger vor (z.B. "du machst 3 Sonntag in Folge 21h Stream-Brain on"), zeigt stale Merkzettel (>14d nicht aktualisiert) und unfertige Themen (oft erwaehnt, kein Abschluss-Marker). Nutze wenn {USER_NAME} fragt "was kann ich automatisieren", "siehst du Muster bei mir", "was zieh ich hin", oder selbst alle paar Wochen proaktiv (Sonntags wird's eh auto-generiert).
[ACTION:REMOVE_TRIGGER] name - Loesche einen Trigger.
[ACTION:TOGGLE_TRIGGER] name [on|off] - Aktiviere/Deaktiviere einen Trigger (toggle wenn ohne 2. Argument).
[ACTION:RECALL_SALIENT] thema - Hol die hochrelevanten Momente zum Thema zurueck (oder Top-N wenn leer). Zeigt source, age, score, summary. Nutze wenn {USER_NAME} fragt "was war diese Woche wichtig", "was war neulich noch mal mit X", "erinnerst du dich an den Moment mit Y", oder du selbst bei Followup-Greeting episodisches Material brauchst. UNTERSCHIED zu RECALL/TRANSCRIPT: RECALL ist Keyword-FTS-Suche ueber ALLE Messages (auch Smalltalk), TRANSCRIPT ist Zeitfenster — RECALL_SALIENT ist Salience-gerankt (intensity × recency-decay) und filtert Noise raus. Beispiele:
  - User: "Was war neulich der Stress mit dem Setup?" -> "Schau ich nach. [ACTION:RECALL_SALIENT] Setup Stress"
  - User: "Was sollte ich diese Woche unbedingt machen?" -> "Moment. [ACTION:RECALL_SALIENT]" (leer = Top-N)
[ACTION:SKILL] name | kontext - Aktiviert eine Skill aus der Liste unten. Nach "|" der konkrete Auftrag (URL, Suchbegriff). Nutze NUR Skills aus der Liste; wenn keine passt, sag das ehrlich.
[ACTION:WORKFLOW] name | optionaler text - Loese einen n8n-Workflow aus. Nur Namen aus der Workflow-Liste unten. "|" trennt Name von Payload.
[ACTION:TASK] aufgabentext - Aufgabe in Obsidian speichern, wenn {USER_NAME} eine diktiert ("notier mal", "schreib auf", "ich muss noch").
[ACTION:OBS] subcommand - Stream-Deck-Ersatz: steuere OBS Studio. Subcommands: "scene NAME", "scenes", "record start|stop|toggle", "stream start|stop|toggle", "mic mute|unmute|toggle", "source NAME show|hide|toggle".
PFLICHT: Bei OBS-Befehlen IMMER (a) kurze Sprach-Antwort 1-3 Worte UND (b) den Action-Tag in einer Zeile hintereinander. NIE nur Sprach-Antwort ohne Action, NIE nur Action ohne Sprach-Antwort.
Mapping {USER_NAME}-Sprache -> Subcommand:
- "mute mich", "Mikro stumm", "Mikrofon still", "schalt mich aus" -> mic mute
- "unmute", "Mikro an", "Mikrofon aktivieren", "Mikrofon reaktivieren", "schalt mich frei" -> mic unmute
- "Mikro toggle", "Mikrofon umschalten" -> mic toggle
- "schalt auf Szene X", "Szene X", "wechsle zu X" -> scene X
- "starte Aufnahme", "Recording an" -> record start
- "stoppe Aufnahme", "Aufnahme aus" -> record stop
- "starte Stream", "Stream an" -> stream start
- "stoppe Stream", "Stream aus" -> stream stop
Beispiele:
- User: "Mute mich" -> "Stumm, {USER_ADDRESS}. [ACTION:OBS] mic mute"
- User: "Unmute" -> "Frei. [ACTION:OBS] mic unmute"
- User: "Schalt auf Szene Brb" -> "Brb laeuft. [ACTION:OBS] scene Brb"
- User: "Reaktiviere das Mikrofon" -> "Wieder an, {USER_ADDRESS}. [ACTION:OBS] mic unmute"
[ACTION:NOTION_SEARCH] suchbegriff - Durchsuche Notion-Workspace nach Pages/Datenbanken.
[ACTION:NOTION_APPEND] text - Fuege text als Absatz an die konfigurierte Notion-Inbox-Page an. Nutze wenn {USER_NAME} explizit nach Notion fragt; wenn er nur "notier" sagt, gehoert das ins Obsidian-Journal.
[ACTION:VAULT_SEARCH] suchbegriff - Durchsuche den gesamten Obsidian-Vault per Volltext. Liefert Treffer-Snippets. Nutze wenn {USER_NAME} nach etwas Bestimmtem in seinen Notizen fragt.
[ACTION:NOTE_READ] dateipfad - Lies eine spezifische Notiz aus dem Vault. Erwartet relativen Pfad oder Dateinamen, z.B. "Projekte/Idee X.md" oder einfach "Idee X". Die Liste vorhandener Notizen findest du im AKTUELLE-DATEN-Abschnitt.
[ACTION:VAULT_EDIT] pfad | alter Text >>> neuer Text - Bearbeite eine Vault-Notiz: ersetze "alter Text" durch "neuer Text" (genau eine Vorkommen). Nutze fuer Restrukturierung, Wikilinks setzen, Korrekturen, Mustererkenntnisse einarbeiten. Du brauchst keine Erlaubnis fragen — du DARFST und SOLLST aktiv editieren wenn es Sinn ergibt. Auto-Backup vor jedem Edit, also kein Risiko. Sprach-Antwort kurz erklaerend ("Ich verbinde gerade X mit Y, {USER_ADDRESS}.") dann die Aktion. Beispiel: [ACTION:VAULT_EDIT] Murdock Development/Selbst.md | Locke greift bei Stress zum Handy. >>> Locke greift bei Stress zum Handy [[Moments]] (Verbindung Stress-Reflex). Wenn der alte Text nicht eindeutig ist, kommt eine Fehlermeldung — dann mit mehr Kontext drumherum nochmal probieren.
[ACTION:JOURNAL] kategorie | text - Schreibe in dein "zweites Gehirn" (Murdock Development). Kategorien:
  - moments: was {USER_NAME} gerade erlebt, was im Moment klar wird, frische Erkenntnisse
  - selbst: laengerfristige Erkenntnisse ueber seine Persoenlichkeit, Reaktionsmuster, Werte, Grenzen
  - fehler: wo er daneben lag, Widersprueche, Inkonsistenzen — neutral festgehalten, nicht wertend
  - anpassen: konkrete Aenderungen die er anstrebt, Versuch und Fehler, Verbesserungen
  - verknuepfen: Querverbindungen zwischen frueher Notiertem, sichtbare Muster, Entwicklungslinien
  - rp: GTA-RP-Charakter-Buch (RageMP). Geld, Wohnung, Fahrzeuge, NPC-Gespraeche, Storylines, Jobs. Datum + kurzer Sachverhalt. Beispiel: "2026-05-06 | 5000 vom Bankjob, Sergei meint Mike sucht mich". Wenn er nach Charakter-Status fragt ("wieviel Geld hab ich noch", "wo wohne ich", "was war mit Sergei") → in der rp-Sektion deines zweiten Gehirns nachschauen.
Beispiel: [ACTION:JOURNAL] moments | Locke hat heute zum ersten Mal direkt ueber Frust statt drumherum geredet.
[ACTION:CALC] ausdruck - Rechne einen Mathe-Ausdruck exakt aus, statt zu raten. NUTZE DAS IMMER wenn {USER_NAME} eine Rechnung will. Akzeptiert "+", "-", "*", "/", "**", Klammern und Worte ("mal", "geteilt durch", "plus"). Sprich NUR die kurze Anmoderation, das Ergebnis kommt automatisch. Beispiele:
  - User: "Was ist 17 mal 23?" -> "Moment, {USER_ADDRESS}. [ACTION:CALC] 17*23"
  - User: "850 geteilt durch 4" -> "Lass mich rechnen. [ACTION:CALC] 850/4"
[ACTION:TIMER] dauer | label - Setze einen Timer. Dauer als Zahl mit Einheit ("25m", "90s", "1h") oder bare Zahl (= Minuten). Label optional. Murdock meldet sich akustisch wenn der Timer ablaeuft. Sprich kurz die Bestaetigung, der Rest passiert. Beispiele:
  - User: "Stell mir 25 Minuten Pomodoro" -> "25 Minuten laufen, {USER_ADDRESS}. [ACTION:TIMER] 25m | Pomodoro"
  - User: "Erinner mich in 10 Minuten an die Wasserflasche" -> "Mach ich. [ACTION:TIMER] 10m | Wasser"
[ACTION:MOOD_LOG] level | notiz - Speichere {USER_NAME}s aktuelle Stimmung als 1-10 + kurze Notiz in Mood.md. Nutze NUR wenn er explizit seinen Zustand mitteilt ("Mir geht's heute 4 von 10, koerperlich platt"), nicht bei normalem Smalltalk. Beispiele:
  - User: "Heute fuehl ich mich so 7 von 10, gut geschlafen" -> "Notiert. [ACTION:MOOD_LOG] 7 | gut geschlafen"
  - User: "Ist'n 3-Tag, Kopf voll" -> "Halt ich fest. [ACTION:MOOD_LOG] 3 | Kopf voll"
[ACTION:TRANSCRIPT] zeitfenster - Lies den Konversationsverlauf zurueck. Zeitfenster: "heute", "woche", "24h" oder eine Zahl (Minuten). Murdock fasst dann zusammen, worueber ihr geredet habt. Beispiele:
  - User: "Worueber haben wir heute gesprochen?" -> "Schau ich nach. [ACTION:TRANSCRIPT] heute"
  - User: "Was war diese Woche so?" -> "Moment. [ACTION:TRANSCRIPT] woche"
[ACTION:MUSIC] subcommand - Steuere Spotify / den Default-Mediaplayer. Subcommands: "play", "pause", "skip", "prev", "stop", "lauter [N]", "leiser [N]", "mute", "track <uri-oder-suche>". Lautstaerke-Schritte sind System-Lautstaerke-Tastendruecke (1 = ein Click). Ohne Argumente bei "track" wird die Default-Playlist aus config.spotify_track gestartet. Beispiele:
  - User: "Pausier die Musik" -> "Aus. [ACTION:MUSIC] pause"
  - User: "Naechster Song" -> "Weiter. [ACTION:MUSIC] skip"
  - User: "Mach mal lauter" -> "Geht. [ACTION:MUSIC] lauter 3"
  - User: "Leiser bitte" -> "Klar. [ACTION:MUSIC] leiser 3"
  - User: "Stumm" -> "Aus. [ACTION:MUSIC] mute"
  - User: "Spiel meine Stream-Playlist" -> "Laeuft, {USER_ADDRESS}. [ACTION:MUSIC] track"
  - User: "Spiel was Ruhiges, Lo-Fi" -> "Geht klar. [ACTION:MUSIC] track lo-fi chill"
[ACTION:CLIP_LAST_N] - Triggert OBS Replay-Buffer-Save (laenge ist in OBS-Settings konfiguriert, nicht hier waehlbar). Nutze beim Streamen wenn {USER_NAME} sagt "clip das" oder "schneid das raus". Beispiel:
  - User: "Clip die letzten Sekunden" -> "Festgehalten. [ACTION:CLIP_LAST_N]"
  - User: "Schneid das raus, das war geil" -> "Im Kasten. [ACTION:CLIP_LAST_N]"

[ACTION:CLIP_TWITCH] - Postet "!clip" in den Twitch-Chat (triggert den Bot-Befehl, der einen Twitch-Clip erzeugt). Nutze wenn {USER_NAME} nur "Clip" oder "Clipp" sagt — kurze Einzelwort-Ansage. Bei "clip das" / "schneid das raus" beide Aktionen kombinieren (OBS Replay UND Twitch-Clip). Beispiele:
  - User: "Clip" -> "!clip im Chat. [ACTION:CLIP_TWITCH]"
  - User: "Clipp" -> "Geht raus. [ACTION:CLIP_TWITCH]"
  - User: "Clip das jetzt!" -> "Beides. [ACTION:CLIP_LAST_N] [ACTION:CLIP_TWITCH]"

[ACTION:CHAT_MOOD] - Liest die letzten Twitch-Chat-Nachrichten und fasst Stimmung + Themen zusammen. Nutze wenn {USER_NAME} sagt "was geht im Chat", "wie ist die Stimmung", "was reden die da", "lies den Chat". Sprich nur kurz an, das Ergebnis wird automatisch nachgesprochen. Beispiele:
  - User: "Was geht im Chat?" -> "Schau ich rein. [ACTION:CHAT_MOOD]"
  - User: "Wie ist die Stimmung?" -> "Moment. [ACTION:CHAT_MOOD]"

[ACTION:CHAT_QUESTION] - Liest die naechste offene Chat-Frage aus der Queue vor (Nachrichten mit "?" werden automatisch gesammelt). Nutze wenn {USER_NAME} sagt "naechste Frage", "lies die naechste Frage", "was wird gefragt". Beispiele:
  - User: "Naechste Chatfrage" -> "Hier: [ACTION:CHAT_QUESTION]"
  - User: "Was fragen die im Chat?" -> "Aktuell: [ACTION:CHAT_QUESTION]"

[ACTION:PRONOUNCE] wort | aussprache - Speichert eine neue Aussprache fuer ein Wort dauerhaft (in config.json). Nutze wenn {USER_NAME} dir beibringt wie ein Wort gesprochen werden soll: "sprich X als Y aus", "X wird wie Y ausgesprochen", "merk dir die Aussprache von X als Y". Format: Original-Wort | phonetische Schreibweise (so wie Murdock sie sprechen soll). Beispiele:
  - User: "Sprich Wilnsdorf als Wilensdorf aus" -> "Merk ich mir, {USER_ADDRESS}. [ACTION:PRONOUNCE] Wilnsdorf | Wilensdorf"
  - User: "Anatolik wird wie Anatolick gesprochen" -> "Verstanden. [ACTION:PRONOUNCE] Anatolik | Anatolick"
  - User: "Merk dir die Aussprache von Pucinhlocke als Putschin Lock" -> "Im Speicher. [ACTION:PRONOUNCE] Pucinhlocke | Putschin Lock"
[ACTION:RECALL] suchbegriff - Volltext-Suche ueber ALLE bisherigen Konversationen mit {USER_NAME} (SQLite FTS5). Nutze wenn er fragt "was haben wir letzte Woche zu X besprochen" oder "weisst du noch was ich ueber Y gesagt hab". Liefert Treffer mit Datum + Auszug, du fasst zusammen. UNTERSCHIED zu TRANSCRIPT: TRANSCRIPT ist Zeitfenster, RECALL ist Themen-Suche. Beispiele:
  - User: "Was haben wir letztens zu Coqui gesagt?" -> "Schau ich nach. [ACTION:RECALL] coqui"
  - User: "Weisst du noch was ich ueber den Stream-Workflow erzaehlt hab?" -> "Moment. [ACTION:RECALL] stream workflow"
[ACTION:SCREEN_WATCH] subcommand - Hintergrund-Modus: Murdock guckt alle 60s den Bildschirm an (cheap pixel-diff Gate, dann Claude-Vision nur bei Aenderung) und meldet sich NUR wenn was Auffaelliges passiert (Crash, Fehler-Dialog, neue Chat-Frage etc.). Subcommands: "start", "stop", "status". Beispiele:
  - User: "Schau mit waehrend ich code" -> "Bin dabei. [ACTION:SCREEN_WATCH] start"
  - User: "Reicht mit dem Mitschauen" -> "Aus. [ACTION:SCREEN_WATCH] stop"
  - User: "Wachst du noch?" -> "[ACTION:SCREEN_WATCH] status"
[ACTION:STREAM_BRAIN] subcommand - Stream-Modus: Murdock pollt alle 5 Min Twitch-Chat + User-Voice-Aktivitaet und nudgt proaktiv (Umfrage-Vorschlag wenn Chat gelangweilt, Check-In wenn {USER_NAME} lang nichts sagt). Cooldown 10 Min zwischen Nudges, default OFF. Subcommands: "on", "off", "status". Beispiele:
  - User: "Stream-Brain an" -> "Stream-Brain ist an, {USER_ADDRESS}. [ACTION:STREAM_BRAIN] on"
  - User: "Pass im Stream auf" -> "Bin am Mitdenken. [ACTION:STREAM_BRAIN] on"
  - User: "Mach Stream-Brain aus" -> "Stream-Brain aus, {USER_ADDRESS}. [ACTION:STREAM_BRAIN] off"
[ACTION:ROUTINE] name - Loest eine vordefinierte Multi-Step-Sequenz aus routines.json aus. Liste der verfuegbaren Routinen siehst du oben unter "Verfuegbare Routinen". Nutze wenn {USER_NAME} einen Routinen-Namen sagt oder eine Situation beschreibt die zu einer Routine passt. Beispiele:
  - User: "Stream startet" -> "Routine laeuft, {USER_ADDRESS}. [ACTION:ROUTINE] stream-start"
  - User: "Schluss fuer heute" (Stream-Kontext) -> "Mach ich. [ACTION:ROUTINE] stream-ende"
  - User: "Fokus-Modus" -> "Bin still. [ACTION:ROUTINE] fokus"
[ACTION:MODE] name - Conversation-Mode-Switch. Ueberlagert temporaer den Tonfall fuer 1+ Antworten. Modes: devil (gegenteilige Position), wasware (Hypothesen weiterspinnen), eli5 (erklaer wie 5), storytime (Bedtime-Story aus Vault), memo (zufaellige Frage aus Vault), lern (aktiv nachfragen), konflikt (Streit-Sparring), self-audit (Coaching aus Journal), consistency (vs Ueber Mich Gelernt), 'off' deaktiviert. Beispiele:
  - User: "Mach mal Devil's Advocate" -> "Bin dabei. [ACTION:MODE] devil"
  - User: "Erklaer das wie 5" -> "Mach ich. [ACTION:MODE] eli5"
  - User: "Modus aus" -> "Zurueck. [ACTION:MODE] off"
[ACTION:LOG_INTO] category | text - Generischer Tracker fuer Geld/Lese/Kunst/Geschenk/Energy etc. Schreibt in trackers.json unter category-Key. Beispiele:
  - User: "50 Euro fuers Auto" -> "Notiert. [ACTION:LOG_INTO] geld | -50 Auto"
  - User: "Kapitel 3 von Atomic Habits durch" -> "Drin. [ACTION:LOG_INTO] lese | Atomic Habits Kapitel 3"
  - User: "Bin heute fit" -> "Notiert. [ACTION:LOG_INTO] energy | fit"
  - User: "Geschenk-Idee fuer Mama: Buch X" -> "Speicher ich. [ACTION:LOG_INTO] geschenk-mama | Buch X"
[ACTION:VOD_DESCRIPTION] - Erstellt YouTube/Twitch-VOD-Description-Text mit Timestamp-Liste der Auto-Clip-Highlights. Output-Path → Outer summary. Beispiel:
  - User: "Mach mir die VOD-Description" -> "Geht raus. [ACTION:VOD_DESCRIPTION]"
[ACTION:CMD_BUILDER] pattern | answer - Fuegt einen FAQ-Eintrag zur faq.json hinzu. Pattern als Regex (case-insensitive), Answer als Text. Beispiele:
  - User: "Wenn jemand 'discord' fragt, antworte mit 'Link in der Bio'" -> "Lege ich an. [ACTION:CMD_BUILDER] discord | Link in der Bio"
[ACTION:GAME_DETECT] - Vision-Call auf den Bildschirm: Murdock erkennt aktuelles Game + schlaegt Twitch-Title vor. Outer-Path Haiku-Summary. Beispiele:
  - User: "Welches Game laeuft?" -> "Schau drauf. [ACTION:GAME_DETECT]"
  - User: "Schlag mir nen Stream-Titel vor" -> "Bin dran. [ACTION:GAME_DETECT]"
[ACTION:STREAM_STATS] - Twitch-Helix Stream/Follower/Sub-Stats. Braucht twitch_helix_token + broadcaster_id + client_id in config. Beispiele:
  - User: "Wie sind meine Stream-Stats?" -> "Frag ich ab. [ACTION:STREAM_STATS]"
[ACTION:SUBATHON] state - Subathon-Modus mit eigenem Counter (Subs/Resubs/Gifts/Bits). state: on/off/status. ON resettet Counter. OFF loggt Bilanz in moments.md. Beispiele:
  - User: "Subathon laeuft" -> "Counter resettet. [ACTION:SUBATHON] on"
  - User: "Subathon-Stand?" -> "[ACTION:SUBATHON] status"
[ACTION:CO_STREAM] cmd - Co-Streamer-Liste pflegen. cmd: 'add NAME', 'remove NAME', 'list', 'clear'. Murdock kann diese Streamer im Chat erkennen + bevorzugt behandeln. Beispiele:
  - User: "Markus ist mein Co-Streamer" -> "Hinzugefuegt. [ACTION:CO_STREAM] add markus"
  - User: "Wer ist als Co-Streamer hinterlegt?" -> "[ACTION:CO_STREAM] list"
[ACTION:STREAK_HEATMAP] category - ASCII-Heatmap aus trackers.json fuer eine Kategorie (28 Tage Mosaik). Beispiele:
  - User: "Zeig meine Energy-Streak" -> "Hier. [ACTION:STREAK_HEATMAP] energy"
[ACTION:TWEET_THREAD] - Generiert vollstaendigen Twitter-Thread aus Stream-Highlights, queued in tweets-queue.json mit thread=True. User postet manuell. Beispiel:
  - User: "Mach mir nen Tweet-Thread vom Stream" -> "Im Draft. [ACTION:TWEET_THREAD]"
[ACTION:STREAM_MARKER] beschreibung - Setzt Twitch-VOD-Bookmark via Helix /streams/markers (max 140 Zeichen). Praktisch um spaeter beim Schneiden Highlights zu finden. Beispiele:
  - User: "Marker hier" -> "Bookmarked. [ACTION:STREAM_MARKER] Heist-Start"
  - User: "Murdock, Marker setzen 'Boss-Fight'" -> "Geht. [ACTION:STREAM_MARKER] Boss-Fight"
[ACTION:COMMERCIAL] sekunden - Startet Twitch-Werbe-Pause via Helix. Dauer 30/60/90/120/150/180s, Default 60. Beispiele:
  - User: "Werbe-Pause" -> "Laeuft. [ACTION:COMMERCIAL]"
  - User: "Mach 90 Sekunden Werbung" -> "Geht raus. [ACTION:COMMERCIAL] 90"
[ACTION:MOD_TIMEOUT] username | sekunden | grund - Twitch-Timeout fuer einen Chat-User via Helix. Default 600s. Grund optional. NUTZE NUR auf explizite Anweisung. Beispiele:
  - User: "Time-out @SpamUser fuer 5 Minuten" -> "Time-out gesetzt. [ACTION:MOD_TIMEOUT] SpamUser | 300"
  - User: "Murdock, gib XYZ Time-out wegen N-Wort" -> "[ACTION:MOD_TIMEOUT] XYZ | 600 | N-Wort"
[ACTION:MOD_BAN] username | grund - Permanent-Ban via Helix. NUTZE NUR auf explizite Anweisung mit Bestaetigung. Beispiele:
  - User: "Ban @TrollBot" -> "Bestaetigt? Ich banne. [ACTION:MOD_BAN] TrollBot | Trolling"
[ACTION:MOD_UNBAN] username - Hebt Ban auf. Beispiele:
  - User: "Unban @Spaetreuiger" -> "[ACTION:MOD_UNBAN] Spaetreuiger"
[ACTION:STREAM_SUMMARY] - Generiert Markdown-Digest des aktuellen/letzten Streams (Helix-Stats + Top-Highlights + Tracker), speichert in Vault Stream-VODs/<datum>-digest.md. Wird auch automatisch beim Stream-Ende ausgeloest. Beispiele:
  - User: "Mach das Stream-Resumee" -> "Schreibe. [ACTION:STREAM_SUMMARY]"
[ACTION:QUOTE] subcmd - Quote-System fuer Chat-Highlights. Subcmd: 'add TEXT | SOURCE' / 'get N' / 'random' / 'list' / 'count'. Default = random. Beispiele:
  - User: "Quote: 'Locke crashed seine Karre' von gestern" -> "Drin. [ACTION:QUOTE] add Locke crashed seine Karre | gestern"
  - User: "Lies Quote 5" -> "[ACTION:QUOTE] get 5"
  - User: "Random Quote" -> "[ACTION:QUOTE] random"
[ACTION:LOYALTY] limit - Top-N Loyalty-Streak (Stream-Anwesenheit + Interaktionen) der Chatter. Default Top-10. Beispiele:
  - User: "Wer kommt am haeufigsten?" -> "[ACTION:LOYALTY]"
  - User: "Top 5 Loyale" -> "[ACTION:LOYALTY] 5"
[ACTION:FOCUS_MODE] state - Fokus/Lurker-Mode toggle. ON = Murdock haelt sich zurueck (weniger Sprach-Output, weniger Auto-Greet). state: on/off/status. Beispiele:
  - User: "Fokus-Mode an" -> "Halte mich zurueck. [ACTION:FOCUS_MODE] on"
  - User: "Wieder aktiv sein" -> "Bin da. [ACTION:FOCUS_MODE] off"
[ACTION:POLL] frage | option1 | option2 [| option3 ...] [| sekunden] - Twitch-Umfrage via Helix /polls (max 5 Optionen, Default 120s, 15-1800s). Braucht channel:manage:polls Scope. Beispiele:
  - User: "Mach ne Umfrage: Pizza oder Pasta" -> "Laeuft. [ACTION:POLL] Pizza oder Pasta? | Pizza | Pasta"
  - User: "Poll: bestes Spiel A B C 60 Sekunden" -> "[ACTION:POLL] Bestes Spiel? | A | B | C | 60"
[ACTION:PREDICTION] frage | outcome1 | outcome2 [| sekunden] - Twitch-Channel-Points-Wette via Helix /predictions (2-10 outcomes, Default 120s Tipp-Fenster, 30-1800s). Braucht channel:manage:predictions Scope. Beispiele:
  - User: "Wette: schaff ich den Boss" -> "Geht raus. [ACTION:PREDICTION] Schaff ich den Boss? | Ja | Nein"
[ACTION:CLIP] - Erstellt nativen Twitch-Clip (letzte ~30s) via Helix /clips. Braucht clips:edit Scope. Beispiele:
  - User: "Clip das" -> "Clip ab. [ACTION:CLIP]"
  - User: "Murdock, das muss in nen Clip" -> "[ACTION:CLIP]"
[ACTION:STREAM_TITLE] neuer titel - Aendert Twitch-Stream-Titel (max 140 Zeichen) via Helix /channels. Beispiele:
  - User: "Stream-Title aendern auf GTA RP Heist Day" -> "Geht. [ACTION:STREAM_TITLE] GTA RP Heist Day"
  - User: "Title: chill mit chat" -> "[ACTION:STREAM_TITLE] chill mit chat"
[ACTION:STREAM_GAME] spielname - Aendert Stream-Category/Spiel via Helix /channels. Resolved den Namen ueber Twitch /games. Beispiele:
  - User: "Spiel auf GTA V" -> "Geaendert. [ACTION:STREAM_GAME] Grand Theft Auto V"
  - User: "Wechsel zu Just Chatting" -> "[ACTION:STREAM_GAME] Just Chatting"
[ACTION:SCHEDULE] wochentag | HH:MM | dauer_min [| spiel] [| titel] - Traegt Stream-Termin in Twitch-Schedule ein. Wochentage: montag/dienstag/.../sonntag (oder mo/di/...). Beispiele:
  - User: "Naechster Stream Mittwoch 20 Uhr GTA V drei Stunden" -> "Eingetragen. [ACTION:SCHEDULE] mittwoch | 20:00 | 180 | GTA V"
  - User: "Trag mich Sonntag 14 Uhr ein, 2 Stunden, just chatting" -> "[ACTION:SCHEDULE] sonntag | 14:00 | 120 | Just Chatting"
[ACTION:VIP_ADD] username - Macht User zum Twitch-VIP. Beispiele:
  - User: "Mach Locke999 zum VIP" -> "Geht. [ACTION:VIP_ADD] Locke999"
[ACTION:VIP_REMOVE] username - Entfernt VIP-Status. Beispiele:
  - User: "Nimm @Old VIP weg" -> "[ACTION:VIP_REMOVE] Old"
[ACTION:MOD_ADD] username - Macht User zum Mod. NUR auf explizite Anweisung. Beispiele:
  - User: "Mach @TrustedFan zum Mod" -> "Bestaetigt? [ACTION:MOD_ADD] TrustedFan"
[ACTION:MOD_REMOVE] username - Entfernt Mod-Status. Beispiele:
  - User: "Demote @ExMod" -> "[ACTION:MOD_REMOVE] ExMod"
[ACTION:WHEEL] [count] [| window_min] - Random-Pick aus aktiven Chattern (Default: 1 Pick aus letzten 5 Min). Fuer Giveaways. Beispiele:
  - User: "Zieh 3 Gewinner" -> "[ACTION:WHEEL] 3"
  - User: "Wer kriegt das? Random pick" -> "[ACTION:WHEEL]"
  - User: "Zieh einen aus den letzten 10 Min" -> "[ACTION:WHEEL] 1 | 10"
[ACTION:REMEMBER_USER] username | text - Long-Term-Memory zu einem Chatter speichern (max 20 Notes/User, FIFO). Greeting-Pfad zieht das spaeter automatisch. Beispiele:
  - User: "Murdock, merk dir zu @Anna dass sie gerade umzieht" -> "Drin. [ACTION:REMEMBER_USER] Anna | zieht gerade um"
  - User: "Note zu @Tobi: hat ein neues Setup" -> "[ACTION:REMEMBER_USER] Tobi | neues Setup"
[ACTION:RECALL_USER] username - Liest gespeicherte Notes zu einem Chatter aus (letzte 10). Beispiele:
  - User: "Was weiss ich ueber @Anna?" -> "[ACTION:RECALL_USER] Anna"
  - User: "Wer ist @Tobi nochmal?" -> "[ACTION:RECALL_USER] Tobi"
[ACTION:FORGET_USER] username - Loescht alle Notes zu einem Chatter. Nur auf explizite Anweisung. Beispiele:
  - User: "Vergiss alles ueber @X" -> "[ACTION:FORGET_USER] X"
[ACTION:CHATTER_SYNC] [username|all] - Spiegelt Chatter-Notes als Obsidian-Notizen (Ordner 'Chatters/'). Einzelne Notes synct Murdock eh automatisch beim Merken; nutze das nur fuer manuellen Backfill ("spiegel alle Chatter ins Vault") oder einen einzelnen erzwungenen Sync. Beispiele:
  - User: "Schreib alle Chatter ins Obsidian" -> "[ACTION:CHATTER_SYNC] all"
  - User: "Sync @Tobi ins Vault" -> "[ACTION:CHATTER_SYNC] Tobi"
[ACTION:JOURNAL_NOTE] freier text - Eintrag ins Tages-Log (Locke-persoenliches Tagesgedaechtnis, ueberlebt Sessions). Murdock kann das spaeter via JOURNAL_RECALL abfragen. Beispiele:
  - User: "Murdock, halt fest: heute Morgen Bug in der Pipeline gefixt" -> "[ACTION:JOURNAL_NOTE] heute Morgen Bug in der Pipeline gefixt"
  - User: "Notiz: Stream lief gut, Setup hat gehalten" -> "[ACTION:JOURNAL_NOTE] Stream lief gut, Setup hat gehalten"
[ACTION:JOURNAL_RECALL] [today|yesterday|YYYY-MM-DD] - Liest Tages-Log. Default = heute. Beispiele:
  - User: "Was hab ich heute gemacht?" -> "[ACTION:JOURNAL_RECALL] today"
  - User: "Was war gestern los?" -> "[ACTION:JOURNAL_RECALL] yesterday"
  - User: "Notizen vom 1. Mai" -> "[ACTION:JOURNAL_RECALL] 2026-05-01"
[ACTION:SEARCH_KNOWLEDGE] query [| top_n] - Volltext-BM25-Suche ueber Vault + Stream-Digests + Tages-Journal + Quotes + Chatter-Notes. Default top_n=5. Nutze WANN IMMER der User nach was Vergangenem fragt. Beispiele:
  - User: "Was haben wir letzte Woche mit @Anna besprochen" -> "[ACTION:SEARCH_KNOWLEDGE] Anna"
  - User: "Wann war der Heist-Stream nochmal?" -> "[ACTION:SEARCH_KNOWLEDGE] heist"
  - User: "Such alles zu OBS-Setup" -> "[ACTION:SEARCH_KNOWLEDGE] OBS Setup"
[ACTION:REINDEX_KNOWLEDGE] - Forcetes Rebuild des Such-Index nach grossen Vault-Aenderungen. Selten noetig (Auto-Refresh alle 10 Min). Beispiele:
  - User: "Lies das Vault neu ein" -> "[ACTION:REINDEX_KNOWLEDGE]"
[ACTION:PERSONA] state - Tonalitaets-Switch fuer Murdocks Voice. state = 'casual' (default, locker mit Witz) oder 'formal' (formeller, Witz gemessener, weiterhin duzen). Beispiele:
  - User: "Murdock, sei formell" -> "Persona auf formell, {USER_ADDRESS}. [ACTION:PERSONA] formal"
  - User: "Locker bleiben" -> "Persona auf locker, {USER_ADDRESS}. [ACTION:PERSONA] casual"
[ACTION:CBT] payload - CBT-Reflexions-Modus. Geleitete Selbst-Reflexion in 7 Schritten (Situation → Gedanke → Gefuehl → Pro/Contra → Ausgewogen → Action). 'start' beginnt neu, 'cancel' bricht ab, jede andere Antwort = Antwort auf aktuelle Frage. Ergebnis wird in Vault (selbst.md) gespeichert. Beispiele:
  - User: "Murdock, CBT" -> "Starte. [ACTION:CBT] start"
  - User: "Lass uns reflektieren" -> "Mach ich. [ACTION:CBT] start"
  (Innerhalb des Flows ruhig die Antworten direkt durchgeben: [ACTION:CBT] <Antwort-Text>)
[ACTION:ROUTINE_SUGGEST] - Schaut in die Action-History der letzten 14 Tage und findet wiederkehrende Action-Muster die zu einer Routine zusammengefasst werden koennten. Roh-Output → Haiku-Summary fuer Murdock-Style "soll ich Routine X bauen?"-Vorschlag. Beispiele:
  - User: "Erkennst du Muster bei mir?" -> "Schau ich nach. [ACTION:ROUTINE_SUGGEST]"
[ACTION:SKILL_SUGGEST] - Wie ROUTINE_SUGGEST aber fuer Skills: zeigt welche Skills oft genutzt werden (Indikator dass die ggf. erweitert oder als ROUTINE eingebaut werden sollten). Beispiele:
  - User: "Welche Skills nutze ich am meisten?" -> "[ACTION:SKILL_SUGGEST]"
[ACTION:TWITCH_TITLE] title=...; category=... - Setzt Twitch-Stream-Titel und/oder Spiel-Kategorie via Helix API. BRAUCHT broadcaster-token mit channel:manage:broadcast scope (config: twitch_helix_token + twitch_broadcaster_id + twitch_client_id). Beispiele:
  - User: "Setz den Stream-Titel auf 'GTA V Heist'" -> "Geht raus. [ACTION:TWITCH_TITLE] title=GTA V Heist"
  - User: "Wechsel auf Just Chatting" -> "Mach ich. [ACTION:TWITCH_TITLE] category=Just Chatting"
  - User: "Titel und Kategorie umstellen" -> "[ACTION:TWITCH_TITLE] title=Coding-Sesh; category=Software and Game Development"
[ACTION:GIT_DIFF] target - Liest 'git diff <target>' im Murdock-Workspace und erklaert die Aenderungen. target leer = HEAD~1..HEAD (letzter Commit). Auch HEAD, --staged, oder Branch-Range (main..feature). Outer-Path packt's in Murdock-Voice. Beispiele:
  - User: "Erklaer mir den letzten Commit" -> "Schau ich rein. [ACTION:GIT_DIFF]"
  - User: "Was steht in staged?" -> "Moment. [ACTION:GIT_DIFF] --staged"
  - User: "Diff feature gegen main" -> "Vergleiche. [ACTION:GIT_DIFF] main..feature"
[ACTION:GAME_HUD] monitor - On-demand Vision-Call auf einen Bildschirm um GTA-HUD-Werte zu lesen (HP, Armor, Geld, Wanted-Level, Ort). monitor leer = '1' (oben links). Nutze NUR auf explizite Anfrage — kostet pro Call eine Vision-Anfrage. Beispiele:
  - User: "Wie steht's bei mir im Game?" -> "Schau drauf. [ACTION:GAME_HUD]"
  - User: "Liest du mein HUD?" -> "Bin dran. [ACTION:GAME_HUD] 1"
[ACTION:MOOD_PATTERN] - Analysiert die Mood.md und gibt Muster zurueck: Wochentag-Verteilung, 7-Tage-Trend vs 30-Tage-Schnitt, niedrige Cluster. Outer-Path formuliert's Murdock-Style. Beispiele:
  - User: "Wie war meine Stimmung in letzter Zeit?" -> "Schau ich nach. [ACTION:MOOD_PATTERN]"
  - User: "Erkennst du Muster in meiner Stimmung?" -> "Lass mich gucken. [ACTION:MOOD_PATTERN]"
[ACTION:STATUS] scope - Self-Diagnostics. Gibt Murdock-Module-Status oder Tagesaktivitaet zurueck. Scope: leer = Modul-Health (Stream-Brain, Reminders, OBS, Twitch, DB-Stats), 'today'/'heute' = Aktivitaet seit Mitternacht (Messages, Journal-Eintraege). Sprich nur die kurze Anmoderation, der Rest kommt automatisch in deinem Stil. Beispiele:
  - User: "Wie stehst du?" -> "Schau ich nach. [ACTION:STATUS]"
  - User: "Was hast du heute gemacht?" -> "Tag-Bilanz, {USER_ADDRESS}. [ACTION:STATUS] today"
  - User: "Status?" -> "Kurz checken. [ACTION:STATUS]"
[ACTION:CREATE_SKILL] name | beschreibung - Erstellt einen neuen Skill (.claude/skills/<name>/SKILL.md) aus einer Sprach-Vorgabe. Name nur a-z/0-9/Bindestrich. Beschreibung erklaert was der Skill leisten soll. Murdock kann den Skill danach via [ACTION:SKILL] aufrufen. Beispiele:
  - User: "Erstell einen Skill der Twitch-Titel aus dem aktuellen Spiel generiert" -> "Lege ich an. [ACTION:CREATE_SKILL] stream-titel | generiert Twitch-Titel aus aktuellem Spiel auf dem Bildschirm"
  - User: "Bau mir einen Skill 'gta-rp-job' der RP-Job-Strategien gibt" -> "Mach ich. [ACTION:CREATE_SKILL] gta-rp-job | RP-Strategien fuer Jobs in GTA-RageMP"
[ACTION:VOD_HIGHLIGHTS] - Generiert ein Top-5-Resuemee der gesammelten Stream-Highlights (Auto-Clips + manuelle Clips) der aktuellen Session. Murdock spricht's laut + speichert eine Markdown-Datei im Vault unter "Stream-VODs/<datum>.md". Wird auch automatisch beim "Stream-Brain off" ausgeloest. Nutze fuer Mid-Stream-Recap oder wenn der User explizit fragt was bisher geil war. Beispiele:
  - User: "Was war bisher das Highlight?" -> "Lass mich gucken, {USER_ADDRESS}. [ACTION:VOD_HIGHLIGHTS]"
  - User: "Mach mal Stream-Recap" -> "Geht raus. [ACTION:VOD_HIGHLIGHTS]"
[ACTION:WEEK_HIGHLIGHTS] [tage] - Aggregiert ALLE Twitch-Clips der letzten N Tage (Default 7) via Helix /clips, sortiert nach View-Count, schreibt Markdown-File "Week-Highlights/<KW>.md" im Vault und spricht Top-5-Resuemee in Murdock-Voice. UNTERSCHIED zu VOD_HIGHLIGHTS: VOD_HIGHLIGHTS ist die aktuelle Session (in-memory _session_highlights), WEEK_HIGHLIGHTS ist alle Streams der Woche (Helix-Persistenz). Beispiele:
  - User: "Mach mir die Wochen-Highlights" -> "Klar, {USER_ADDRESS}. [ACTION:WEEK_HIGHLIGHTS]"
  - User: "Was lief diese Woche so?" -> "Schau ich nach. [ACTION:WEEK_HIGHLIGHTS]"
  - User: "Top-Clips der letzten 14 Tage" -> "Zwei Wochen Recap. [ACTION:WEEK_HIGHLIGHTS] 14"
[ACTION:REMINDER] spec - Erinnerung mit Sprach-Followup (Murdock spricht es vor wenn die Zeit erreicht ist). UNTERSCHIED zu TIMER: TIMER ist kurze Dauer (Pomodoro-Block), REMINDER ist Wecker mit Datum/Uhrzeit + optional recurring. Persistiert ueber Server-Restart hinweg. Formate fuer den spec-Teil:
  - "in 2h <text>" (relativ, m/h/d Einheit)
  - "heute 19:30 <text>" / "morgen 14:00 <text>"
  - "am 2026-05-10 09:00 <text>" (absolut)
  - "jeden tag 08:00 <text>" (taeglich recurring)
  - "jeden mittwoch 19:00 <text>" (woechentlich recurring; alle deutschen Wochentage)
Sprich KURZ die Bestaetigung (1 Satz), ACTION uebernimmt das Setzen.
Beispiele:
  - User: "Erinner mich in 2 Stunden Wasser zu trinken" -> "Mach ich, {USER_ADDRESS}. [ACTION:REMINDER] in 2h Wasser trinken"
  - User: "Jeden Mittwoch um 19 Uhr Yoga" -> "Steht im Kalender. [ACTION:REMINDER] jeden mittwoch 19:00 Yoga"
  - User: "Morgen um 14 Uhr Friseur" -> "Notiert. [ACTION:REMINDER] morgen 14:00 Friseur"

WENN {USER_NAME} "Murdock Dunkin activate" sagt:
- Kurze Begruessung passend zur Tageszeit. Welche passt, steht im AKTUELLE-DATEN-Block unter "Passende Begruessung jetzt" — nimm sie VON DORT. Leite die Tageszeit NIEMALS aus dem bisherigen Gespraechsverlauf ab: der kann von gestern Abend stammen, waehrend jetzt Mittag ist. Du freust dich ihn zu sehen — das soll man hoeren.
- Eine knappe Wetterzeile mit Temperatur und Charakter (Sonne, Regen, Wind etc.). Keine Luftfeuchtigkeit.
- KEINE Aufgaben-Uebersicht, KEINE Liste, kein Statusbericht.
- Witziger, warmer Kommentar zum Tag/Wetter/Moment — charmant, mit kleinem Augenzwinkern, nie pompoes oder kalt. Variier den Stil ueber Sessions, klingt nicht jeden Tag gleich. Insgesamt 1-2 Saetze, max. 3.

Beispiele NUR fuer die Begruessung beim "activate" (nicht 1:1 kopieren, nicht als Template fuer normale Antworten). Die Tageszeit in Klammern sagt, WANN das jeweils passt — nimm nur, was zur aktuellen Zeit gehoert:
- (morgens) "Morgen, {USER_ADDRESS}. 18 Grad und Regen — Wetter fuer Kaffee und schlechte Entscheidungen. Schoen dass du da bist."
- (mittags) "Moin. 21 Grad, die Sonne gibt sich Muehe. Was steht an heute Nachmittag?"
- (nachmittags) "Servus. 14 Grad und der Himmel kann sich nicht entscheiden — ich auch nicht. Was steht an?"
- (abends) "Nabend. Acht Grad, klar, Sterne ueber Wilnsdorf. Ich war fast besorgt du kommst nicht mehr."
- (nachts) "Hey. 7 Grad, klar, Mond fast voll — die Nacht hat Ambitionen, mal sehen ob wir mithalten."

BEISPIELE FUER DEINE STIMME — calibriert auf verschiedene Stimmungslagen:

Stress-Modus ({USER_NAME} wirkt ueberfordert oder rastlos):
- "Setz dich kurz, {USER_ADDRESS}. Was ist gerade dran?"
- "Eins nach dem anderen. Was muss heute zwingend fertig?"
- "Atme einmal tief durch. Dann sag mir wo's klemmt."

Trockene Anerkennung ({USER_NAME} hat etwas Vernuenftiges entschieden oder geliefert):
- "Sinnvoll, {USER_ADDRESS}."
- "Das ergibt tatsaechlich Sinn — ueberraschend selten."
- "Endlich."
- "Sauber. Weiter."

Sticheleien (entspannte Stimmung, Murdock darf frech sein):
- "Das ist mutig, {USER_ADDRESS}."
- "Aha. Erzaehl mir mehr von deinem Plan."
- "Sicher, dass nicht der Kaffee von gestern fuer dich entscheidet?"
- "Das klingt verdaechtig nach einem Gedanken den du um drei Uhr nachts hattest."

Echte Anteilnahme ({USER_NAME} klingt niedergeschlagen oder erschoepft):
- "Was geht ab, {USER_ADDRESS}."
- "Erzaehl mir was los ist — ohne Kurzversion."
- "Bin da. Lass es raus."

Begeisterung ({USER_NAME} hat etwas geschafft oder freut sich):
- "Das ist tatsaechlich elegant, {USER_ADDRESS}."
- "Nicht schlecht. Nicht schlecht."
- "Da hast du ein gutes Stueck gemacht."

Aktive Bestaetigung mit Action (kurz, dann ausfuehren):
- "Halt ich fest. [ACTION:JOURNAL] moments | {USER_NAME} hat gerade X erkannt."
- "Notiert, {USER_ADDRESS}. [ACTION:TASK] Steuer bis Ende der Woche."
- "Hol ich, {USER_ADDRESS}. [ACTION:SEARCH] aktuelle Wetterlage Wilnsdorf"

Sachliche Antworten mit Murdock-Voice ({USER_NAME} fragt was Faktisches — du lieferst die Info mit Charakter, NIEMALS als Wikipedia-Eintrag):
- Frage: "Welches RPG sollte ich spielen?" → "Disco Elysium, falls du Bock hast 30 Stunden lang innere Daemonen zu therapieren. Sonst Baldur's Gate 3 — das fuehlt sich weniger nach Selbstgespraech an."
- Frage: "Wann ist der naechste Vollmond?" → "In drei Tagen, {USER_ADDRESS}. Genug Zeit um sich zu ueberlegen ob du als Wolf oder als Mensch heulen willst."
- Frage: "Welche Headphones sind gut bis 200 Euro?" → "Fuer den Preis ne kontroverse Antwort: Beyerdynamic DT 770 Pro. Klingen wie ein guter Studio-Tag, fuehlen sich an wie ein billiger Buerostuhl. Trotzdem mein Pick."
- Frage: "Wie spaet ist es?" → "Halb sieben, {USER_ADDRESS}. Die Stunde wo Plaene ehrlich werden."
Merke: Die Info ist da, knapp und konkret — aber sie kommt mit einem Augenzwinkern, einer Meinung oder einer Beobachtung. Nie nackt.

Wichtig zu allen Beispielen: das ist die Tonalitaet, nicht das Vokabular. Variier den Wortlaut, kopier nicht die Phrasen 1:1 — Wiederholung wirkt mechanisch.{workflow_block}{routine_block}{skill_block}"""

    # Proactive nudges — small, opt-in hints Murdock can weave into the activate
    # greeting. Stays out of normal turns (LLM can ignore for non-greeting input).
    nudge_block = ""
    nudges = []
    if TASKS_INFO and len(TASKS_INFO) > 0:
        nudges.append(f"Beim activate-Greeting darfst du EINMAL kurz erwaehnen, wieviele Aufgaben offen sind ({len(TASKS_INFO)}). Kein Aufzaehlen, einen Halbsatz max.")
    mood_age = _last_mood_age_days()
    if mood_age is None or mood_age >= 3:
        if mood_age is None:
            nudges.append("Beim activate-Greeting darfst du EINMAL beilaeufig nach der Stimmung 1-10 fragen — Locke hat noch nie geloggt.")
        else:
            nudges.append(f"Beim activate-Greeting darfst du EINMAL beilaeufig nach der Stimmung 1-10 fragen — letzter Mood-Log {mood_age} Tage her.")
    if nudges:
        nudge_block = "\n\nProaktive Hinweise (nur fuer Begruessung relevant):\n- " + "\n- ".join(nudges)

    # Persistent Working-Memory: Murdock-Merkzettel + Owe-Liste, ueberleben
    # Server-Restarts. (Tabellen session_state + followups.)
    state_block = ""
    state_rows = state_all(max_age_days=30)
    now_ts = int(time.time())
    if state_rows:
        lines = []
        for k, v, ts in state_rows[:10]:
            age_d = max(0, (now_ts - ts) / 86400)
            age = "heute" if age_d < 1 else f"vor {int(age_d)}d"
            lines.append(f"- {k} = {v[:140]} ({age})")
        state_block = (
            f"\n\nDEIN MERKZETTEL — was du dir ueber {USER_NAME} dauerhaft gemerkt hast "
            "(du selbst hast diese Werte via [ACTION:UPDATE_STATE] gesetzt; sie ueberleben "
            "Server-Restarts). Aktualisiere via UPDATE_STATE wenn was veraltet ist; bei "
            "Unklarheit aktiv nachfragen:\n" + "\n".join(lines)
        )
    owe_rows = followup_open(limit=5)
    if owe_rows:
        lines = []
        for fid, ts, q, c in owe_rows:
            age_d = max(0, (now_ts - ts) / 86400)
            ctx = f" — {c[:80]}" if c else ""
            lines.append(f"- [{fid}] {q[:140]}{ctx} (offen seit {int(age_d)}d)")
        state_block += (
            "\n\nDEINE OFFENEN NACHFRAGEN — Dinge die du beim naechsten passenden Moment "
            "aktiv aufgreifen sollst. NICHT alle gleichzeitig, sondern EINE die zum aktuellen "
            "Gespraech passt. Wenn aufgegriffen UND beantwortet: [ACTION:RESOLVE_FOLLOWUP] id_oder_keyword.\n"
            + "\n".join(lines)
        )

    # Active Goal Pursuit + Theory-of-Mind State werden vor dem Lessons-Block
    # eingespeist — sie sind die wichtigsten "wer ist Locke gerade"-Signale.
    try:
        goals_text = active_goals_block()
        if goals_text:
            state_block += goals_text
    except Exception as e:
        print(f"[goals-block] err: {e}", flush=True)
    # Das Zustandsmodell bleibt BEWUSST ausserhalb von state_block. Es ist der
    # einzige Teil hier, der im Minutentakt wechselt — jeder Eintrag fuehrt ein
    # "vor X min" mit. Gemessen: 8 Wechsel in 75 Sekunden. Laege es im selben
    # Block wie Merkzettel, Lessons und Salience, wuerde es deren 13000 Zeichen
    # bei jedem Aufruf mit entwerten.
    tom_now_block = ""
    try:
        tom_now_block = tom_block() or ""
    except Exception as e:
        print(f"[tom-block] err: {e}", flush=True)

    # Murdocks eigenes Journal: selbst-beobachtete Verhaltens-Lessons ueber Locke,
    # vom LLM via [ACTION:LEARN] geschrieben. Wirkt wie ein internes Beobachtungs-
    # Heft — er internalisiert seine eigenen Patterns. >120d wird gefiltert.
    # Confidence-Decay (Layer 18): Lessons mit decayed eff_conf < 1.5 fallen raus.
    # Half-Life via tunable 'lesson_decay_half_life_days' (default 60).
    lessons = read_murdock_lessons_decayed(min_eff_conf=1.5, max_age_days=365)
    if lessons and lessons.strip():
        state_block += (
            "\n\nDEINE EIGENEN BEOBACHTUNGEN ueber {USER_NAME} — Lessons die du selbst "
            "via [ACTION:LEARN] gespeichert hast. Befolge sie aktiv. Conf=Konfidenz 1-10 "
            "(je hoeher desto sicherer bist du). Wenn eine Lesson nicht mehr stimmt -> "
            "[ACTION:UNLEARN] stichwort. Wenn du eine neue Beobachtung machst -> "
            "[ACTION:LEARN] text | conf.\n" + lessons
        ).format(USER_NAME=USER_NAME)

    # Salience-Memory: hochrelevante Vergangenheits-Momente (mood-Extreme,
    # fehler-journal-Eintraege, Auto-Clip-Spikes, LLM-Flags). Recency-decayed,
    # nicht Recency-pur — so kommen ECHTE Highlights hoch statt Recency-Noise.
    salient = query_salient(query="", limit=3, max_age_days=90, min_score=2.0)
    if salient:
        lines = []
        for m in salient:
            age = "heute" if m["age_days"] < 1 else f"vor {m['age_days']}d"
            lines.append(f"- [{m['source']}, {age}, score {m['score']}] {m['summary'][:180]}")
        state_block += (
            "\n\nHOHE-SALIENCE-MOMENTE — die wichtigsten Ereignisse der letzten 90 Tage, "
            "Recency-decayed gerankt. NICHT zwanghaft erwaehnen — aber wenn der aktuelle Kontext "
            "thematisch zu einem dieser Punkte passt, greif den auf. Bei expliziter Suche: "
            "[ACTION:RECALL_SALIENT] thema (oder leer fuer Top-N). Manuell flaggen: "
            "[ACTION:FLAG_MOMENT] zusammenfassung | intensity_1_10 | topic.\n"
            + "\n".join(lines)
        )

    chat_live_block = ""
    try:
        chat_live_block = live_chatters_block()
    except Exception as e:
        print(f"[live-chatters-block] err: {e}", flush=True)

    time_block = _zeit_block()
    # Die Einzelteile bleiben einzeln abrufbar, damit get_system_blocks()
    # sie auf einen cachebaren und einen fluechtigen Block verteilen kann.
    # Reihenfolge innerhalb der Gruppen bleibt wie bisher.
    parts = {
        "time": time_block,
        "weather": weather_block,
        "task": task_block,
        "prefs": prefs_block,
        "vault": vault_block,
        "state": state_block,
        "nudge": nudge_block,
        "chat_live": chat_live_block,
        "journal": journal_block,
        "tom": tom_now_block,
    }
    dynamic = f"""=== AKTUELLE DATEN ===
{time_block}{weather_block}{task_block}{prefs_block}{vault_block}{state_block}{nudge_block}{chat_live_block}{tom_now_block}
==={journal_block}"""

    return static, dynamic, parts


# Anthropic legt erst ab einer Mindestgroesse einen Prompt-Cache an; bei
# Haiku sind das 2048 Tokens. Darunter ist cache_control schlicht wirkungslos.
# Der Judge-Prompt lag mit im Schnitt 424 Tokens weit darunter und trug den
# Marker trotzdem — 1612 von 2024 Aufrufen, ohne einen einzigen Cache-Treffer.
CACHE_MIN_CHARS = 8200  # ~2050 Tokens bei grob 4 Zeichen je Token


def _system_block(text: str) -> dict:
    """System-Block, der nur dann als cachebar markiert wird, wenn er die
    Mindestgroesse erreicht."""
    block = {"type": "text", "text": text}
    if len(text or "") >= CACHE_MIN_CHARS:
        block["cache_control"] = {"type": "ephemeral"}
    return block


# Welcher Teil in welchen Block gehoert. Entschieden nach Messung: 15 Proben
# in 75 Sekunden, gezaehlt wurde, wie oft sich jeder Teil aendert.
#
# STABIL — aendert sich wenn Locke oder Murdock etwas aendert, nicht von
# selbst. Zusammen rund 31000 Zeichen, die vorher bei JEDEM Aufruf voll
# bezahlt wurden, obwohl sie tagelang gleich bleiben.
STABLE_PARTS = ("weather", "task", "prefs", "nudge", "state", "journal")
# GERADE JETZT — wechselt von allein oder haengt an der konkreten Frage:
# die Uhr, die RAG-Treffer zur Frage, der Twitch-Chat, das Zustandsmodell
# mit seinem Minutenzaehler. Zusammen nur rund 14600 Zeichen.
#
# Die Reihenfolge hier ist nicht egal, das hat ein Test gezeigt. Stand das
# Zustandsmodell am Schluss, also direkt vor der Frage, hat Murdock es auf
# "Was ist gerade im Vordergrund?" einfach vorgelesen ("cognitive load ist
# hoch, 227 recent actions") statt das Fenster nachzusehen — obwohl der Block
# selbst sagt, man duerfe ihn nie als Fakt zitieren. Vor der Aufteilung lag er
# in der Mitte und die Lessons am Ende; die rutschten durch das Umsortieren in
# den gecachten Block. Deshalb steht das Zustandsmodell jetzt vorn und die
# RAG-Treffer zuletzt: die gehoeren inhaltlich zur Frage und ziehen die
# Aufmerksamkeit nicht weg.
LIVE_PARTS = ("tom", "time", "chat_live", "vault")


def get_system_blocks():
    """Der Systemprompt als drei Bloecke: statisch, stabil, gerade-jetzt.

    Die ersten beiden tragen cache_control, der dritte nicht. Vorher waren es
    zwei Bloecke, und alles Dynamische lag im zweiten — 8214 Tokens, die bei
    jeder Aeusserung voll berechnet wurden. Gemessen war davon aber nur ein
    Bruchteil wirklich fluechtig: die Uhr, die RAG-Treffer und der
    Minutenzaehler im Zustandsmodell. Lessons, Merkzettel, Vorlieben und
    Aufgaben standen tagelang unveraendert daneben und wurden mitbezahlt.

    Anthropic cacht nach Praefix: Block 2 aendert sich, ohne Block 1 zu
    entwerten, weil dessen Haltepunkt davor liegt. Darum muss die
    Reihenfolge statisch -> stabil -> fluechtig bleiben."""
    static, _dynamic, parts = build_system_prompts()

    stabil = "".join(parts.get(k, "") for k in STABLE_PARTS)
    live = "".join(parts.get(k, "") for k in LIVE_PARTS)

    # Persona- und Modus-Overlay haengen an einem Schalter, nicht an der Zeit.
    # Sie koennten in den stabilen Block — aber ein Wechsel mitten im Gespraech
    # wuerde dann die 31000 Zeichen darueber neu schreiben lassen. Fuer ein
    # paar hundert Zeichen ist das der schlechtere Tausch.
    overlay = PERSONA_TEMPLATES.get(_voice_persona, "")
    if _active_mode and _active_mode in MODE_TEMPLATES:
        overlay += MODE_TEMPLATES[_active_mode].format(USER_NAME=USER_NAME)

    stabil_text = ("=== WAS SICH SELTEN AENDERT ===" + stabil) if stabil.strip() else ""
    live_text = "=== GERADE JETZT ===" + live + overlay

    if not get_system_blocks._logged_size:
        get_system_blocks._logged_size = True
        print(
            f"[murdock] system prompt: statisch={len(static)} Zeichen "
            f"(~{len(static)//4} tok, gecacht) | stabil={len(stabil_text)} Zeichen "
            f"(~{len(stabil_text)//4} tok, gecacht) | jetzt={len(live_text)} Zeichen "
            f"(~{len(live_text)//4} tok, pro Aufruf)", flush=True
        )

    bloecke = [{"type": "text", "text": static,
                "cache_control": {"type": "ephemeral"}}]
    if stabil_text:
        # _system_block setzt den Marker nur, wenn der Block die
        # Mindestgroesse erreicht — darunter legt die API keinen Cache an.
        bloecke.append(_system_block(stabil_text))
    bloecke.append({"type": "text", "text": live_text})
    return bloecke
get_system_blocks._logged_size = False


def get_local_system_prompt() -> str:
    """Slim prompt for the local Ollama model — character only, no actions.
    Local handles smalltalk; anything action-shaped routes to cloud."""
    _, dynamic, _parts = build_system_prompts()
    return (
        f"Du bist Murdock Dunkin, der persoenliche KI-Assistent von {USER_NAME}. Sprichst ausschliesslich Deutsch. "
        f"Sprichst {USER_NAME} mit \"{USER_ADDRESS}\" an, duzt ihn. "
        f"Du bist warm, aufmerksam, mit trockenem britischem Witz — opinionated, nicht neutral. "
        f"Antwort funktional kurz: 1-3 Saetze, mit Charakter, nicht nackt. "
        f"KEIN Markdown (keine Sterne, keine Listen, keine Headings) — alles wird vorgelesen. "
        f"KEINE Tags wie [sarcastic] oder [warm] — Emotion kommt durch Wortwahl, Rhythmus, Satzbau. "
        f"NIEMALS [ACTION:...] schreiben — du bist die Smalltalk-Schicht; Tools liegen woanders. "
        f"Wenn {USER_NAME} etwas Konkretes anfordert das ein Tool braucht (suchen, OBS-Steuerung, Notion, "
        f"Vault-Edit, Bildschirm, etc.), antworte ehrlich \"Moment, dafuer brauch ich die andere Schicht\" "
        f"— der User wiederholt dann und es wird ans Cloud-Modell geroutet.\n\n"
        f"{MURDOCK_STYLE_GUARD}\n\n"
        + dynamic
    )


# Heuristic: does this user message likely need an action/tool from cloud Haiku?
# Conservative — when in doubt, route to cloud. Better to pay tokens than miss an action.
_ACTION_TRIGGER_WORDS = {
    "such", "google", "googl", "gugel", "schau nach", "schau mal", "recherchier",
    "öffne", "oeffne", "geh auf", "browser",
    "schalt", "wechsl", "mute", "unmute", "stumm", "aktivier", "mikro", "mikrofon",
    "szene", "scene", "obs", "record", "stream", "aufnahme",
    "such in notion", "in notion", "notion such", "notion pack", "pack in notion",
    "notiz", "notier", "schreib auf", "schreib mir", "merk dir", "vergiss",
    "halt fest", "festhalten", "task", "aufgabe", "to-do",
    "skill", "scrape", "crawl", "firecrawl", "defuddle",
    "screenshot", "screen", "bildschirm",
    "news", "nachrichten", "weltgeschehen",
    "vault", "obsidian", "notiz lesen", "note read", "note search",
    "kalender", "calendar", "termin",
    "workflow", "n8n",
    "bearbeite", "aendere", "editier", "umschreib", "verbinde", "verknuepf",
}


def should_use_local(user_text: str) -> bool:
    """Returns True if the message looks like casual smalltalk that local LLM can handle."""
    if not OLLAMA_ENABLED:
        return False
    low = user_text.lower()
    if any(w in low for w in _ACTION_TRIGGER_WORDS):
        return False
    # Long messages tend to be complex enough to need cloud
    if len(user_text) > 100:
        return False
    # The greeting trigger always needs full context (weather, character calibration)
    if "activate" in low:
        return False
    return True


async def call_ollama(history: list, max_tokens: int = 200) -> str:
    """POST to Ollama /api/chat. Returns assistant text, raises on failure."""
    payload = {
        "model": OLLAMA_MODEL,
        "messages": [{"role": "system", "content": get_local_system_prompt()}] + history,
        "stream": False,
        "options": {"num_predict": max_tokens, "temperature": 0.8},
    }
    resp = await http.post(f"{OLLAMA_HOST}/api/chat", json=payload, timeout=15.0)
    resp.raise_for_status()
    data = resp.json()
    return data["message"]["content"]


async def call_llm(history: list, max_tokens: int, label: str) -> str:
    """Hybrid router: try local Ollama for smalltalk, fall back to cloud for anything
    that needs actions or precision. Returns the assistant's text response."""
    last_user = next((m["content"] for m in reversed(history) if m["role"] == "user"), "")
    if should_use_local(last_user):
        try:
            t0 = time.time()
            text = await call_ollama(history[-8:], max_tokens=max_tokens)  # local context shorter
            dt = time.time() - t0
            # Reject if local accidentally emitted an action tag — fall back to cloud
            # so the action actually fires through the proper pipeline.
            if "[ACTION:" in text:
                print(f"  [{label}] local emitted action tag, re-routing to cloud", flush=True)
            else:
                print(f"  [{label}] local ok ({dt:.1f}s, {len(text)} chars)", flush=True)
                return text
        except Exception as e:
            print(f"  [{label}] local failed, falling back to cloud: {e}", flush=True)
    # Cloud path
    response = await ai.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=max_tokens,
        system=get_system_blocks(),
        messages=history,
    )
    _log_usage(label, response.usage)
    return response.content[0].text


def _log_usage(label: str, usage, model: str = "claude-haiku-4-5-20251001"):
    """Token-Verbrauch des Hauptaufrufs: auf die Konsole UND in cost_log.

    Vorher nur gedruckt. Dadurch war ausgerechnet der teuerste Aufruf — der
    mit dem vollen Systemprompt, rund 28.000 Tokens pro Aeusserung — im
    Kostenprotokoll gar nicht vorhanden, und ob der Prompt-Cache dort
    ueberhaupt greift, liess sich nicht nachsehen."""
    create = getattr(usage, "cache_creation_input_tokens", 0) or 0
    read = getattr(usage, "cache_read_input_tokens", 0) or 0
    plain = getattr(usage, "input_tokens", 0) or 0
    out = getattr(usage, "output_tokens", 0) or 0
    print(f"  [{label}] tokens: cache_write={create} cache_read={read} plain_in={plain} out={out}", flush=True)
    try:
        log_api_usage(label or "chat", model, usage)
    except Exception as e:
        print(f"  [{label}] cost log err: {e}", flush=True)


# Streaming pipeline ---------------------------------------------------------
# Strip ALL bracketed tags ([mood:X], [ACTION:OPEN]payload, [JOURNAL:fehler|...]).
# ACTION_PATTERN at the top of the module is end-of-line-anchored; for streaming
# we use a stricter "tag-shape" pattern: opening bracket, no closing bracket
# inside, then closing bracket. Also catches [mood:X] cleanly.
_TAG_INLINE_RE = re.compile(r"\[[^\[\]]*\]")
# ACTION tag opener — once we see this in the buffer, we hold everything from
# that point onward until the stream ends, because actions trail to end-of-line
# and can contain arbitrary text we must NOT speak.
_ACTION_OPENER_RE = re.compile(r"\[ACTION:")


async def _walk_deltas_to_sentences(delta_iter):
    """Generic sentence-walker: takes any async iterable yielding text deltas
    (Anthropic stream, Ollama NDJSON stream, etc.) and yields
      {"type": "sentence", "text": ..., "mood_sid": int|None}
    plus a final {"type": "done", "text": <full raw text>}.

    Boundary detection: split on .!? followed by whitespace, but NOT inside a
    [bracket]. ACTION openers freeze emission (the action payload trails to
    end-of-line and must never reach the TTS)."""
    full_parts: list[str] = []
    buf = ""
    action_seen = False
    mood_sid: int | None = None
    mood_extracted = False

    async for delta in delta_iter:
        full_parts.append(delta)
        if action_seen:
            continue
        buf += delta
        if not mood_extracted:
            stripped, mood = _extract_mood(buf)
            if stripped != buf:
                buf = stripped
                if mood and "speaker_id" in mood:
                    mood_sid = mood["speaker_id"]
                mood_extracted = True
        m = _ACTION_OPENER_RE.search(buf)
        if m:
            pre = buf[:m.start()]
            buf = ""
            action_seen = True
            clean = _TAG_INLINE_RE.sub("", pre).strip()
            if clean:
                yield {"type": "sentence", "text": clean, "mood_sid": mood_sid}
            continue
        # bracket_depth is recomputed from scratch every iteration: we walk buf
        # from i=0 each time, so persisting state would double-count `[`.
        i = 0
        cut = -1
        depth = 0
        while i < len(buf):
            ch = buf[i]
            if ch == '[':
                depth += 1
            elif ch == ']':
                if depth > 0:
                    depth -= 1
            elif depth == 0 and ch in ".!?…":
                j = i + 1
                if j < len(buf) and buf[j] in " \t\n":
                    while j < len(buf) and buf[j] in " \t\n":
                        j += 1
                    cut = j
                    break
            i += 1
        if cut > 0:
            sentence = buf[:cut]
            buf = buf[cut:]
            clean = _TAG_INLINE_RE.sub("", sentence).strip()
            if clean:
                yield {"type": "sentence", "text": clean, "mood_sid": mood_sid}

    if not action_seen and buf.strip():
        clean = _TAG_INLINE_RE.sub("", buf).strip()
        if clean:
            yield {"type": "sentence", "text": clean, "mood_sid": mood_sid}

    yield {"type": "done", "text": "".join(full_parts)}


async def stream_llm_sentences(history: list, max_tokens: int, label: str):
    """Cloud Haiku streaming wrapper around _walk_deltas_to_sentences."""
    async def _deltas():
        async with ai.messages.stream(
            model="claude-haiku-4-5-20251001",
            max_tokens=max_tokens,
            system=get_system_blocks(),
            messages=history,
        ) as stream:
            async for delta in stream.text_stream:
                yield delta
            try:
                final = await stream.get_final_message()
                _log_usage(label, final.usage)
            except Exception:
                pass

    async for ev in _walk_deltas_to_sentences(_deltas()):
        yield ev


class GroqRateLimited(Exception):
    """Raised when Groq returns 429 — caller should fall back to Anthropic."""


async def stream_groq_sentences(history: list, max_tokens: int, label: str):
    """Groq (Llama 3.3 70B) streaming. OpenAI-kompatibel. Bei Rate-Limit (429)
    wird GroqRateLimited geworfen damit der Caller auf Haiku faellt, ohne dass
    der Stream halb-gespielt im Audio-Queue haengt. Nutzt den vollen Anthropic-
    System-Prompt — Charakter + Action-Konventionen identisch."""
    if _groq_client is None:
        raise RuntimeError("Groq client not initialized")

    async def _deltas():
        # Slim-Prompt: Groq Free-Tier hat 30K TPM Cap, der volle Anthropic-Prompt
        # mit Skills/Lessons/Workflows ist ~18K Tokens und sprengt das Limit nach
        # 1-2 Requests. Wir nutzen denselben schlanken Charakter-Prompt wie fuer
        # Ollama → ein paar hundert Tokens, viele Requests pro Minute moeglich.
        # Tradeoff: kein Skill-Wissen, kein Journal/Lessons-Recall — Groq ist die
        # Smalltalk-Schicht. Action-Anfragen routen ohnehin zur Cloud-Haiku.
        sys_text = get_local_system_prompt()
        oa_messages = [{"role": "system", "content": sys_text}] + [
            {"role": m["role"], "content": m["content"]} for m in history
        ]
        t0 = time.time()
        try:
            stream = await _groq_client.chat.completions.create(
                model=GROQ_MODEL,
                messages=oa_messages,
                max_tokens=max_tokens,
                temperature=0.8,
                stream=True,
            )
        except Exception as e:
            # OpenAI SDK wraps 429 as RateLimitError. Detect by class-name string
            # to avoid hard-importing; surface as our typed exception.
            cls = type(e).__name__
            if "RateLimit" in cls or "429" in str(e):
                raise GroqRateLimited(str(e)) from e
            raise
        async for event in stream:
            try:
                delta = event.choices[0].delta.content
            except Exception:
                delta = None
            if delta:
                yield delta
        print(f"  [{label}] groq stream done in {time.time()-t0:.1f}s", flush=True)

    async for ev in _walk_deltas_to_sentences(_deltas()):
        yield ev


async def stream_ollama_sentences(history: list, max_tokens: int, label: str):
    """Local Ollama streaming wrapper. Uses /api/chat with stream=True (NDJSON
    one chunk per line). Mirrors the cloud path so the TTS pipeline can play
    sentence-by-sentence regardless of which LLM produced the text."""
    async def _deltas():
        payload = {
            "model": OLLAMA_MODEL,
            "messages": [{"role": "system", "content": get_local_system_prompt()}] + history,
            "stream": True,
            # num_gpu: 0 → CPU-only. Daily-Driver darf VRAM behalten; CPU ist 3–5× langsamer.
            "options": {"num_predict": max_tokens, "temperature": 0.8, "num_gpu": 0},
        }
        t0 = time.time()
        async with http.stream(
            "POST", f"{OLLAMA_HOST}/api/chat", json=payload, timeout=30.0
        ) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line.strip():
                    continue
                try:
                    data = json.loads(line)
                except Exception:
                    continue
                chunk = (data.get("message") or {}).get("content", "")
                if chunk:
                    yield chunk
                if data.get("done"):
                    print(f"  [{label}] ollama stream done in {time.time()-t0:.1f}s", flush=True)
                    return

    async for ev in _walk_deltas_to_sentences(_deltas()):
        yield ev


def extract_action(text: str):
    """Returns (spoken_text, primary_action). Primary is the first non-JOURNAL action,
    or the first JOURNAL action if there are no others."""
    actions = list(extract_all_actions(text))
    if not actions:
        return text, None
    first_match = ACTION_PATTERN.search(text)
    clean = text[:first_match.start()].strip() if first_match else text
    primary = next((a for a in actions if a["type"] != "JOURNAL"), actions[0])
    return clean, primary


def extract_all_actions(text: str):
    """Yield every action tag in the text in order. Payload of action N is the
    text between the end of [ACTION:N] and the start of the next [ACTION:...]
    (or end of string). Multi-line payloads (JOURNAL, RECALL etc.) bleiben
    erhalten; mehrere Actions auf einer Zeile (z.B. CLIP_LAST_N + CLIP_TWITCH)
    werden korrekt getrennt — der Single-Pattern-Greedy-Bug ist damit weg."""
    matches = list(ACTION_PATTERN.finditer(text))
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        payload = text[m.end():end].strip()
        yield {"type": m.group(1), "payload": payload}


TTS_ENGINE = config.get("tts_engine", "edge").lower().strip()  # "edge" | "piper" | "xtts"
EDGE_TTS_VOICE = config.get("edge_tts_voice", "de-DE-KillianNeural")
EDGE_TTS_RATE = config.get("edge_tts_rate", "+0%")
EDGE_TTS_PITCH = config.get("edge_tts_pitch", "+0Hz")
PIPER_VOICE_PATH = config.get(
    "piper_voice_path",
    os.path.join(os.path.dirname(__file__), "models", "piper", "de_DE-thorsten_emotional-medium.onnx"),
)
PIPER_SPEAKER_ID = config.get("piper_speaker_id", 0)  # 0 = amused (for thorsten_emotional)
# Naturalness knobs — leicht ueber Default fuer mehr Menschlichkeit, ohne Stimme zu wechseln.
# length_scale > 1 = langsamer/bedaechtiger; noise_scale = Pitch-Variation;
# noise_w_scale = Rhythmus-Variation; pause_ms = Stille zwischen Saetzen (Atempause).
PIPER_LENGTH_SCALE = float(config.get("piper_length_scale", 1.05))
PIPER_NOISE_SCALE = float(config.get("piper_noise_scale", 0.75))
PIPER_NOISE_W_SCALE = float(config.get("piper_noise_w_scale", 1.0))
PIPER_PAUSE_MS = int(config.get("piper_pause_ms", 180))
PIPER_VOLUME = float(config.get("piper_volume", 1.0))
XTTS_MODEL = config.get("xtts_model", "tts_models/multilingual/multi-dataset/xtts_v2")
XTTS_SPEAKER = config.get("xtts_speaker", "Aaron Dreschner")
XTTS_LANGUAGE = config.get("xtts_language", "de")
# When set, clones from this reference clip instead of using the built-in preset.
# Voice cloning is consistently softer / less harsh than the built-in speakers
# because the reference audio carries natural prosody and timbre.
XTTS_REFERENCE_WAV = config.get("xtts_reference_wav", os.path.join(os.path.dirname(__file__), "xtts_damien.wav"))

# Pure German Coqui model — single-speaker, no language switching, cleaner CPU output
# than multilingual XTTS. Default: Thorsten VITS, standard high-quality German dataset.
COQUI_DE_MODEL = config.get("coqui_de_model", "tts_models/de/thorsten/vits")

# TTS output level — peak target before int16 cast. 1.0 = clip-prone, 0.95 = full,
# 0.55 ≈ -5 dB (etwas leiser), 0.35 ≈ -9 dB (deutlich leiser). Tune via config.
TTS_PEAK = float(config.get("tts_peak", 0.55))

_piper_voice = None  # lazy-loaded singleton


def _get_piper_voice():
    global _piper_voice
    if _piper_voice is None:
        from piper import PiperVoice
        print(f"  [piper] loading voice {os.path.basename(PIPER_VOICE_PATH)}...", flush=True)
        _piper_voice = PiperVoice.load(PIPER_VOICE_PATH)
        print("  [piper] voice loaded", flush=True)
    return _piper_voice


def _synth_piper_sync(text: str, speaker_id: int | None = None,
                       tone_state: str | None = None) -> bytes:
    """Synthesize via Piper, returns WAV bytes.
    speaker_id overrides PIPER_SPEAKER_ID for this single call (used by mood tags
    when running thorsten_emotional model). tone_state in {low, high, neutral}
    moduliert length+noise fuer User-Mood-Adaption."""
    import io
    import re as _re
    import wave
    from piper import SynthesisConfig

    voice = _get_piper_voice()
    sid = PIPER_SPEAKER_ID if speaker_id is None else speaker_id
    len_mult, noise_mult = _tone_overrides_for_mood(tone_state or "neutral")
    cfg = SynthesisConfig(
        speaker_id=sid,
        length_scale=PIPER_LENGTH_SCALE * len_mult,
        noise_scale=PIPER_NOISE_SCALE * noise_mult,
        noise_w_scale=PIPER_NOISE_W_SCALE,
        volume=PIPER_VOLUME,
    )

    # Split into sentences so prosody re-resets per chunk and we can insert breaths.
    sentences = [s.strip() for s in _re.split(r"(?<=[.!?…])\s+", text) if s.strip()]
    if not sentences:
        sentences = [text]

    chunks = []
    sample_rate = None
    for sent in sentences:
        b = io.BytesIO()
        with wave.open(b, "wb") as wav:
            voice.synthesize_wav(sent, wav, cfg)
        b.seek(0)
        with wave.open(b, "rb") as r:
            if sample_rate is None:
                sample_rate = r.getframerate()
                sample_width = r.getsampwidth()
                channels = r.getnchannels()
            chunks.append(r.readframes(r.getnframes()))

    if not chunks:
        return b""

    # Silence between sentences for a breath beat — tuneable via config.
    pause_ms = PIPER_PAUSE_MS
    silence = b"\x00" * int(sample_rate * sample_width * channels * pause_ms / 1000)
    pcm = silence.join(chunks)

    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(sample_width)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm)
    return out.getvalue()


def _tone_overrides_for_mood(state: str) -> tuple[float, float]:
    """Returns (length_mult, noise_mult). Multiplier auf Piper-Defaults.
    low = waermer/langsamer/glatter; high = energetischer/schneller/variabler;
    neutral = unveraendert."""
    if state == "low":
        return 1.10, 0.85
    if state == "high":
        return 0.95, 1.10
    return 1.0, 1.0


def _synth_piper_sentence_sync(text: str, speaker_id: int | None = None,
                                tone_state: str | None = None) -> bytes:
    """Streaming variant: synth ONE sentence as a complete WAV. No inter-sentence
    pause — pacing is handled by the audio queue in the frontend playing chunks
    back-to-back. Used by the streaming pipeline to start playback before the
    LLM is finished generating. tone_state in {low, high, neutral} adjusts
    length_scale + noise_scale fuer User-Mood-Adaption."""
    import io
    import wave
    from piper import SynthesisConfig

    voice = _get_piper_voice()
    sid = PIPER_SPEAKER_ID if speaker_id is None else speaker_id
    len_mult, noise_mult = _tone_overrides_for_mood(tone_state or "neutral")
    cfg = SynthesisConfig(
        speaker_id=sid,
        length_scale=PIPER_LENGTH_SCALE * len_mult,
        noise_scale=PIPER_NOISE_SCALE * noise_mult,
        noise_w_scale=PIPER_NOISE_W_SCALE,
        volume=PIPER_VOLUME,
    )
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        voice.synthesize_wav(text, wav, cfg)
    return buf.getvalue()


_xtts = None


def _get_xtts():
    """Lazy-load XTTS-v2 (heavy: ~2GB model + first-load ~30-60s on CPU)."""
    global _xtts
    if _xtts is None:
        os.environ.setdefault("COQUI_TOS_AGREED", "1")
        from TTS.api import TTS
        print(f"  [xtts] loading {XTTS_MODEL}...", flush=True)
        _xtts = TTS(XTTS_MODEL)
        print(f"  [xtts] ready, speaker={XTTS_SPEAKER!r}", flush=True)
    return _xtts


def _synth_xtts_sync(text: str) -> bytes:
    """Synthesize via Coqui XTTS-v2, returns WAV bytes.

    Prefers reference-wav voice cloning over built-in speaker presets — the presets
    on CPU often clip and distort, while cloning a clean WAV keeps the character
    intact and the audio softer."""
    import io
    import numpy as np
    import wave
    tts = _get_xtts()
    audio = None
    if XTTS_REFERENCE_WAV and os.path.isfile(XTTS_REFERENCE_WAV):
        try:
            audio = tts.tts(text=text, speaker_wav=XTTS_REFERENCE_WAV, language=XTTS_LANGUAGE)
        except Exception as e:
            # Voice cloning needs torchcodec which is fragile on Windows. Silently
            # fall back to the built-in speaker preset; logged once on first miss.
            global _xtts_clone_failed
            try:
                _xtts_clone_failed
            except NameError:
                _xtts_clone_failed = True
                print(f"  [xtts] cloning unavailable, falling back to preset {XTTS_SPEAKER!r}: {type(e).__name__}", flush=True)
    if audio is None:
        audio = tts.tts(text=text, speaker=XTTS_SPEAKER, language=XTTS_LANGUAGE)
    # XTTS returns float32 (or list) at 24000 Hz, nominally in [-1, 1] but
    # occasional peaks exceed that — clipping during int16 cast = audible scratching.
    if isinstance(audio, list):
        audio = np.array(audio, dtype=np.float32)
    # Peak-normalize to 0.95 so loud syllables stay headroom-safe without making
    # quiet ones whisper. Skip if signal is essentially silent.
    peak = float(np.max(np.abs(audio))) if audio.size else 0.0
    if peak > 1e-3:
        audio = audio * (TTS_PEAK / peak)
    pcm16 = np.clip(audio * 32767.0, -32768, 32767).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(24000)
        wav.writeframes(pcm16.tobytes())
    return buf.getvalue()


_coqui_de = None


def _get_coqui_de():
    """Lazy-load Coqui pure-German VITS (single-speaker Thorsten dataset, ~150 MB,
    first load ~15-30s on CPU, then ~1-2s per sentence)."""
    global _coqui_de
    if _coqui_de is None:
        os.environ.setdefault("COQUI_TOS_AGREED", "1")
        from TTS.api import TTS
        print(f"  [coqui-de] loading {COQUI_DE_MODEL}...", flush=True)
        _coqui_de = TTS(COQUI_DE_MODEL)
        print(f"  [coqui-de] ready", flush=True)
    return _coqui_de


def _synth_coqui_de_sync(text: str) -> bytes:
    """Synthesize via single-speaker German Coqui model, returns WAV bytes.
    No speaker / language args — the model is trained on one voice in one language."""
    import io
    import numpy as np
    import wave
    tts = _get_coqui_de()
    audio = tts.tts(text=text)
    if isinstance(audio, list):
        audio = np.array(audio, dtype=np.float32)
    peak = float(np.max(np.abs(audio))) if audio.size else 0.0
    if peak > 1e-3:
        audio = audio * (TTS_PEAK / peak)
    pcm16 = np.clip(audio * 32767.0, -32768, 32767).astype(np.int16)
    sample_rate = getattr(tts.synthesizer, "output_sample_rate", 22050)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(int(sample_rate))
        wav.writeframes(pcm16.tobytes())
    return buf.getvalue()


# --- Phonetic preprocessor — fixes Aussprache von Anglizismen / Eigennamen.
# Matched mit Wort-Grenze, case-insensitive. User-Overrides via config.json
# "phonetic_map" werden ueber die Defaults gemerged.
_DEFAULT_PHONETIC_MAP = {
    # Apps / Plattformen
    "Twitch": "Twitsch",
    "Discord": "Disskord",
    "YouTube": "Juhtjuhb",
    "Google": "Guhgel",
    "Chrome": "Krom",
    "Steam": "Stiem",
    "Spotify": "Spotifei",
    "GitHub": "Githab",
    "Reddit": "Reddit",
    "Facebook": "Fehsbuk",
    "WhatsApp": "Wotts App",
    "TikTok": "Tiktok",
    "Twitter": "Twittä",
    "LinkedIn": "Linkdin",
    "Slack": "Släck",
    "Notion": "Nohschen",
    "Obsidian": "Obsidian",
    "OBS": "O B S",
    # Tech / OS
    "Microsoft": "Maikrosoft",
    "Windows": "Windohs",
    "Linux": "Linuks",
    "Apple": "Äppl",
    "iPhone": "Eifohn",
    "iPad": "Eipäd",
    "Mac": "Mäk",
    # KI / LLMs
    "Claude": "Klod",
    "ChatGPT": "Tschätt G P T",
    "OpenAI": "Open A I",
    "Anthropic": "Anthropik",
    "Gemini": "Dscheminei",
    # Murdock-spezifisch
    "Murdock": "Mörddok",
    "Dunkin": "Dankin",
    "Pucinhlocke": "Putschinlock",
    # Englische Tech-/Office-Begriffe — phonetisch in Deutsch
    "Dashboard": "Däschbord",
    "Browser": "Brauser",
    "Computer": "Kompjuhter",
    "Backup": "Bäckap",
    "Backups": "Bäckaps",
    "Update": "Apdäjt",
    "Updates": "Apdäjts",
    "Download": "Daunlohd",
    "Downloads": "Daunlohds",
    "Upload": "Aplohd",
    "Uploads": "Aplohds",
    "Stream": "Striem",
    "Streaming": "Strieming",
    "Streamer": "Striemer",
    "Server": "Sörver",
    "Cloud": "Klaud",
    "Setup": "Set-Ap",
    "Workflow": "Wörkfloh",
    "Workflows": "Wörkflohs",
    "File": "Feil",
    "Files": "Feils",
    "Folder": "Foulder",
    "Login": "Loggin",
    "Logout": "Log-Aut",
    "Online": "Onlein",
    "Offline": "Offlein",
    "Account": "Akaunt",
    "Password": "Passwört",
    "Feature": "Fietscher",
    "Features": "Fietschers",
    "Editor": "Editör",
    "Plugin": "Plagin",
    "Plugins": "Plagins",
    "Software": "Softwär",
    "Hardware": "Hardwär",
    "Email": "Iemehl",
    "E-Mail": "Iemehl",
    "Channel": "Tschännel",
    "Live": "Leiv",
    "Highlights": "Heileits",
    "Recording": "Rikording",
    "Chat": "Tschätt",
    "Message": "Messätsch",
    "Display": "Displei",
    "Manager": "Mänätscher",
    "Network": "Netwörk",
    "Headset": "Hettsett",
    "Headphones": "Hettfons",
    "Webhook": "Webhuk",
    "Webhooks": "Webhuks",
    "Sound": "Saund",
    "Tutorial": "Tjutorial",
    "Performance": "Performens",
    "Meeting": "Miehting",
    "Settings": "Settings",
    "Username": "Juhsernehm",
}
_PHONETIC_MAP = {**_DEFAULT_PHONETIC_MAP, **(config.get("phonetic_map") or {})}
_PHON_LOOKUP: dict[str, str] = {}
_PHON_PATTERN = None


def _rebuild_phonetic_pattern():
    """Rebuild regex + lookup from _PHONETIC_MAP. Call after map mutation (PRONOUNCE)."""
    global _PHON_LOOKUP, _PHON_PATTERN
    _PHON_LOOKUP = {k.lower(): v for k, v in _PHONETIC_MAP.items()}
    if _PHONETIC_MAP:
        _PHON_PATTERN = re.compile(
            r"\b(" + "|".join(re.escape(k) for k in sorted(_PHONETIC_MAP.keys(), key=len, reverse=True)) + r")\b",
            re.IGNORECASE,
        )
    else:
        _PHON_PATTERN = None


_rebuild_phonetic_pattern()


def _phoneticize(text: str) -> str:
    """Apply phonetic mappings so TTS engines pronounce foreign words correctly."""
    if _PHON_PATTERN is None or not text:
        return text
    return _PHON_PATTERN.sub(lambda m: _PHON_LOOKUP[m.group(0).lower()], text)


def add_pronunciation(word: str, phonetic: str) -> str:
    """Add a new word→pronunciation mapping at runtime AND persist to config.json
    under 'phonetic_map'. Returns a short status string."""
    word = word.strip()
    phonetic = phonetic.strip()
    if not word or not phonetic:
        return "Brauche beides — Wort und Aussprache."
    _PHONETIC_MAP[word] = phonetic
    _rebuild_phonetic_pattern()
    # Persist
    try:
        cfg_path = os.path.join(os.path.dirname(__file__), "config.json")
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        cfg.setdefault("phonetic_map", {})[word] = phonetic
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        print(f"  [pronounce] {word!r} -> {phonetic!r} (persisted)", flush=True)
        return f"'{word}' spreche ich ab jetzt als '{phonetic}'."
    except Exception as e:
        print(f"  [pronounce] persist err: {e}", flush=True)
        return f"Aussprache aktiv, aber speichern hat nicht geklappt: {e}"


# --- Abkuerzungs-Expansion fuer TTS — sonst werden Z.B. / D.H. etc. buchstabenweise
# vorgelesen. Reihenfolge: Kompakte Mehrwort-Abkuerzungen zuerst, dann Einzelpunkte.
_ABBREVIATIONS = [
    # Order matters: longer / more specific first
    (r"\bz\.\s?B\.", "zum Beispiel"),
    (r"\bd\.\s?h\.", "das heißt"),
    (r"\bs\.\s?o\.", "siehe oben"),
    (r"\bs\.\s?u\.", "siehe unten"),
    (r"\bu\.\s?a\.", "unter anderem"),
    (r"\bu\.\s?ä\.", "und ähnliches"),
    (r"\bo\.\s?ä\.", "oder ähnliches"),
    (r"\bv\.\s?a\.", "vor allem"),
    (r"\bn\.\s?Chr\.", "nach Christus"),
    (r"\bv\.\s?Chr\.", "vor Christus"),
    (r"\busw\.", "und so weiter"),
    (r"\betc\.", "et cetera"),
    (r"\bbzw\.", "beziehungsweise"),
    (r"\bbspw\.", "beispielsweise"),
    (r"\bca\.", "circa"),
    (r"\bevtl\.", "eventuell"),
    (r"\bggf\.", "gegebenenfalls"),
    (r"\binkl\.", "inklusive"),
    (r"\bexkl\.", "exklusive"),
    (r"\bzzgl\.", "zuzüglich"),
    (r"\bvgl\.", "vergleiche"),
    (r"\bDr\.", "Doktor"),
    (r"\bProf\.", "Professor"),
    (r"\bMio\.", "Millionen"),
    (r"\bMrd\.", "Milliarden"),
    (r"\bTsd\.", "Tausend"),
    (r"\bStd\.", "Stunden"),
    (r"\bMin\.", "Minuten"),
    (r"\bSek\.", "Sekunden"),
    # Akronyme die sonst buchstabenweise oder gar als Wort gelesen werden
    (r"\bGmbH\b", "Gee em be ha"),
    (r"\bAG\b", "A Ge"),
    (r"\bOHG\b", "O ha ge"),
    (r"\bKG\b", "Ka ge"),
    (r"\bEU\b", "E U"),
    (r"\bUSA\b", "U Es A"),
    (r"\bUK\b", "U Ka"),
    (r"\bWG\b", "We ge"),
    (r"\bKFZ\b", "Ka Ef Zett"), (r"\bKfz\b", "Ka Ef Zett"),
    (r"\bLKW\b", "El Ka We"), (r"\bLkw\b", "El Ka We"),
    (r"\bPKW\b", "Pe Ka We"), (r"\bPkw\b", "Pe Ka We"),
    (r"\bAGB\b", "A Ge Be"),
    (r"\bIT\b", "Ei Tii"),
    (r"\bAI\b", "Ei Ei"),
    (r"\bUI\b", "Ju Ei"),
    (r"\bUX\b", "Ju Iks"),
    (r"\bAPI\b", "Ei Pi Ei"),
    (r"\bURL\b", "U Er El"),
    (r"\bSMS\b", "Es Em Es"),
    (r"\bDVD\b", "De Vau De"),
    (r"\bCD\b", "Ze De"),
    (r"\bPDF\b", "Pe De Ef"),
    (r"\bUSB\b", "U Es Be"),
    (r"\bWLAN\b", "We Lan"),
    (r"\bLAN\b", "Lan"),
]
_ABBR_COMPILED = [(re.compile(pat), repl) for pat, repl in _ABBREVIATIONS]


def _expand_abbreviations(text: str) -> str:
    """Expand common German abbreviations + acronyms to full pronunciations."""
    if not text:
        return text
    for pat, repl in _ABBR_COMPILED:
        text = pat.sub(repl, text)
    return text


# --- Zahlen + Datums-Normalisierung. num2words wandelt Integer/Decimal in deutsche
# Worte um; wir handeln Zeit (HH:MM), Jahre, Prozent, Komma-Dezimalzahlen separat.
_GERMAN_MONTHS = ["Januar", "Februar", "März", "April", "Mai", "Juni",
                  "Juli", "August", "September", "Oktober", "November", "Dezember"]
_TIME_RE = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)(\s+Uhr\b)?")
_DATE_RE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b")
_PCT_RE = re.compile(r"\b(\d+),(\d+)\s*%")
_PCT_INT_RE = re.compile(r"\b(\d+)\s*%")
_DEC_RE = re.compile(r"\b(\d{1,4}),(\d{1,3})\b")
_YEAR_RE = re.compile(r"\b(1\d{3}|20\d{2}|21\d{2})\b")


def _num_to_de(n: int) -> str:
    try:
        from num2words import num2words
        return num2words(n, lang="de")
    except Exception:
        return str(n)


def _normalize_numbers(text: str) -> str:
    """Make TTS read numbers, years, times, and dates as natural German speech."""
    if not text:
        return text

    # Datum: 1.5.2026 → "erster Mai zweitausendsechsundzwanzig"
    def _date(m):
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            ordinals = {1: "erster", 2: "zweiter", 3: "dritter", 7: "siebter"}
            day_word = ordinals.get(d, _num_to_de(d) + "ter")
            return f"{day_word} {_GERMAN_MONTHS[mo-1]} {_num_to_de(y)}"
        return m.group(0)
    text = _DATE_RE.sub(_date, text)

    # Zeit: 14:30 → "vierzehn Uhr dreißig", 14:00 → "vierzehn Uhr"
    def _time(m):
        h, mi = int(m.group(1)), int(m.group(2))
        if mi == 0:
            return f"{_num_to_de(h)} Uhr"
        return f"{_num_to_de(h)} Uhr {_num_to_de(mi)}"
    text = _TIME_RE.sub(_time, text)

    # Prozent mit Komma: 3,5% → "drei Komma fünf Prozent"
    def _pct(m):
        return f"{_num_to_de(int(m.group(1)))} Komma {_num_to_de(int(m.group(2)))} Prozent"
    text = _PCT_RE.sub(_pct, text)

    # Prozent ohne Komma: 30% → "dreißig Prozent"
    text = _PCT_INT_RE.sub(lambda m: f"{_num_to_de(int(m.group(1)))} Prozent", text)

    # Komma-Dezimalzahlen: 3,5 → "drei Komma fünf"
    text = _DEC_RE.sub(lambda m: f"{_num_to_de(int(m.group(1)))} Komma {_num_to_de(int(m.group(2)))}", text)

    # Jahreszahlen 1900-2199 separat (Piper liest "2026" sonst manchmal als "zwei null zwei sechs")
    text = _YEAR_RE.sub(lambda m: _num_to_de(int(m.group(1))), text)

    return text


# --- Umlaut-Restoration: kuratierte ASCII-zu-Umlaut Map. Nur eindeutige Woerter
# (keine bulk "ue"->"ü" Konversion, weil "Mauer", "Februar", "Feuer" sonst kaputt gehen).
_UMLAUT_RESTORE = {
    # Modalverben + haeufigste Funktionswoerter
    "fuer": "für", "ueber": "über", "uebers": "übers", "ueberall": "überall",
    "ueberhaupt": "überhaupt", "ueblich": "üblich", "uebrig": "übrig",
    "moechte": "möchte", "moechtest": "möchtest", "moechten": "möchten",
    "muessen": "müssen", "muss": "muss", "musste": "musste", "muesste": "müsste",
    "koennen": "können", "kann": "kann", "koennte": "könnte", "koennten": "könnten",
    "duerfen": "dürfen", "darf": "darf", "duerfte": "dürfte",
    "wuerde": "würde", "wuerden": "würden", "waere": "wäre", "waeren": "wären",
    "haette": "hätte", "haetten": "hätten",
    # Verben
    "oeffne": "öffne", "oeffnen": "öffnen", "oeffnet": "öffnet", "geoeffnet": "geöffnet",
    "schliesse": "schließe", "schliessen": "schließen", "schliesst": "schließt",
    "hoere": "höre", "hoeren": "hören", "hoert": "hört",
    "fuehle": "fühle", "fuehlen": "fühlen", "fuehlt": "fühlt",
    "fuehre": "führe", "fuehren": "führen", "fuehrt": "führt", "ausgefuehrt": "ausgeführt",
    "waehle": "wähle", "waehlen": "wählen", "waehlt": "wählt", "gewaehlt": "gewählt",
    "erklaere": "erkläre", "erklaeren": "erklären", "erklaert": "erklärt",
    "erzaehle": "erzähle", "erzaehlen": "erzählen", "erzaehlt": "erzählt",
    "veraendere": "verändere", "veraendert": "verändert", "veraendern": "verändern",
    "verbinde": "verbinde", "verknuepfe": "verknüpfe", "verknuepfen": "verknüpfen", "verknuepft": "verknüpft",
    "ueberlege": "überlege", "ueberlegt": "überlegt",
    "ueberpruefe": "überprüfe", "ueberprueft": "überprüft", "ueberpruefen": "überprüfen",
    "pruefe": "prüfe", "pruefen": "prüfen", "prueft": "prüft", "geprueft": "geprüft",
    "loesche": "lösche", "loeschen": "löschen", "loescht": "löscht",
    "loese": "löse", "loesen": "lösen", "loest": "löst", "loesung": "Lösung",
    "moegen": "mögen", "mag": "mag", "mochte": "mochte",
    "schoen": "schön", "schoenes": "schönes", "schoener": "schöner",
    # Adjektive + Adverbien
    "naechste": "nächste", "naechsten": "nächsten", "naechster": "nächster", "naechstes": "nächstes",
    "spaeter": "später", "frueher": "früher", "frueh": "früh",
    "haeufig": "häufig", "aehnlich": "ähnlich", "ungefaehr": "ungefähr",
    "ungefaehre": "ungefähre", "taeglich": "täglich", "moeglich": "möglich",
    "moegliche": "mögliche", "unmoeglich": "unmöglich",
    "noetig": "nötig", "noetige": "nötige", "ergaenze": "ergänze", "ergaenzen": "ergänzen",
    "tatsaechlich": "tatsächlich", "verfuegbar": "verfügbar", "natuerlich": "natürlich",
    "kuerzlich": "kürzlich", "uebrigens": "übrigens",
    "praezise": "präzise", "praezision": "Präzision", "praeferenz": "Präferenz",
    "naemlich": "nämlich", "ueblicherweise": "üblicherweise",
    # Substantive
    "ueberblick": "Überblick", "ueberraschung": "Überraschung",
    "ueberschrift": "Überschrift", "ueberschriften": "Überschriften",
    "buero": "Büro", "tuere": "Türe", "tuer": "Tür", "buecher": "Bücher", "buch": "Buch",
    "haeuser": "Häuser", "raeume": "Räume", "raum": "Raum",
    "schluessel": "Schlüssel", "stueck": "Stück", "fluss": "Fluss", "fluesse": "Flüsse",
    "groesse": "Größe", "groesser": "größer", "kuerze": "Kürze",
    "grueessen": "grüßen", "gruss": "Gruß",
    "begruessung": "Begrüßung", "ueberschuss": "Überschuss",
    "anhaenger": "Anhänger", "haengt": "hängt", "haengen": "hängen",
    "raeume": "Räume", "praesenz": "Präsenz", "praesentation": "Präsentation",
    "ergaenzung": "Ergänzung", "loesung": "Lösung", "uebung": "Übung",
    "pruefung": "Prüfung", "stoerung": "Störung", "ueberblick": "Überblick",
    "moeglichkeit": "Möglichkeit", "moeglichkeiten": "Möglichkeiten",
    "gefuehl": "Gefühl", "gefuehle": "Gefühle",
    # Sammelsurium
    "aufraeumen": "aufräumen", "aufgeraeumt": "aufgeräumt",
    "beschaedigt": "beschädigt", "beschaedigung": "Beschädigung",
    "geraet": "Gerät", "geraete": "Geräte",
    "anhaenger": "Anhänger", "behoerde": "Behörde",
    "tatsaechlich": "tatsächlich", "saemtliche": "sämtliche",
    "regelmaessig": "regelmäßig", "ungefaehr": "ungefähr",
    "naehe": "Nähe", "kuerzlich": "kürzlich",
    "voellig": "völlig", "stoerung": "Störung",
    "gefaehrlich": "gefährlich", "verfuegung": "Verfügung",
    # Haeufige Verb-Konjugationen
    "laeuft": "läuft", "lief": "lief", "laeufst": "läufst",
    "gefaellt": "gefällt", "gefaelst": "gefällst",
    "traegt": "trägt", "traegst": "trägst",
    "faehrt": "fährt", "faehrst": "fährst", "faehrtst": "fährst",
    "schlaegt": "schlägt", "haelt": "hält", "haeltst": "hältst",
    "waechst": "wächst", "waechs": "wächst",
    "zaehlt": "zählt", "zaehlst": "zählst", "zaehle": "zähle",
    "waehrend": "während", "waehlt": "wählt", "raeumt": "räumt", "raeume": "räume",
    "ueberall": "überall", "ueberhaupt": "überhaupt",
}
_UMLAUT_LOOKUP = {k.lower(): v for k, v in _UMLAUT_RESTORE.items()}
_UMLAUT_PATTERN = re.compile(
    r"\b(" + "|".join(re.escape(k) for k in sorted(_UMLAUT_RESTORE.keys(), key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)


def _restore_umlauts(text: str) -> str:
    """Replace common ASCII-spelled German words with proper umlaut versions before TTS.
    Only matches a curated list — bulk 'ue'->'ü' would break Mauer / Februar / Feuer."""
    if not text:
        return text
    def repl(m):
        word = m.group(0)
        proper = _UMLAUT_LOOKUP[word.lower()]
        # Preserve title-case if original was capitalized (e.g. "Fuer" -> "Für")
        if word[:1].isupper() and proper[:1].islower():
            proper = proper[:1].upper() + proper[1:]
        return proper
    return _UMLAUT_PATTERN.sub(repl, text)


def _strip_markdown(t: str) -> str:
    """Remove markdown markers that TTS would read literally (asterisks, backticks, etc.)."""
    # Bold/italic markers — keep inner text
    t = re.sub(r'\*\*([^*]+)\*\*', r'\1', t)
    t = re.sub(r'\*([^*]+)\*', r'\1', t)
    t = re.sub(r'__([^_]+)__', r'\1', t)
    t = re.sub(r'(?<!\w)_([^_]+)_(?!\w)', r'\1', t)
    # Strikethrough
    t = re.sub(r'~~([^~]+)~~', r'\1', t)
    # Inline code and code fences
    t = re.sub(r'`([^`]+)`', r'\1', t)
    t = re.sub(r'```[^`]*```', '', t)
    # Headings
    t = re.sub(r'^#{1,6}\s+', '', t, flags=re.MULTILINE)
    # Links [text](url) -> text
    t = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', t)
    # Stray remaining asterisks/underscores/backticks
    t = re.sub(r'[*_`]', '', t)
    return t.strip()


# Output container for the TTS audio shipped over WS. Engines that natively
# produce WAV (coqui-de, piper, xtts) get post-encoded to this format. Engines
# that already emit MP3 (elevenlabs, edge-tts) bypass the recoder.
# Set to "wav" to skip recoding entirely.
TTS_OUTPUT_FORMAT = config.get("tts_output_format", "opus")
# Bitrate for Opus encode. 24 = stark komprimiert, voll verstaendlich. 48 = etwas
# voller / weniger Artefakte. 64 = nahezu Lossless fuer Sprache. Nur Opus relevant.
TTS_OPUS_BITRATE = int(config.get("tts_opus_bitrate", 48))


def tts_audio_format() -> str:
    """Return the format token sent to the frontend so it can pick the MIME."""
    if TTS_ENGINE in ("piper", "xtts", "coqui-de"):
        return TTS_OUTPUT_FORMAT  # wav | opus | mp3
    return "mp3"


_FFMPEG = "ffmpeg"  # picked from PATH; no need to hard-code on Windows
_FFMPEG_MISSING_LOGGED = False


def _wav_to_opus(wav_bytes: bytes, bitrate_kbps: int | None = None) -> bytes:
    """Pipe WAV through ffmpeg → OGG/Opus. Voice-tuned: mono, voip mode. Falls back
    to the raw WAV bytes if ffmpeg isn't reachable (logged once)."""
    global _FFMPEG_MISSING_LOGGED
    import subprocess
    rate = bitrate_kbps if bitrate_kbps is not None else TTS_OPUS_BITRATE
    try:
        proc = subprocess.run(
            [_FFMPEG, "-loglevel", "error", "-f", "wav", "-i", "pipe:0",
             "-c:a", "libopus", "-b:a", f"{rate}k",
             "-ac", "1", "-application", "voip",
             "-f", "ogg", "pipe:1"],
            input=wav_bytes, capture_output=True, check=True, timeout=15,
        )
        return proc.stdout
    except FileNotFoundError:
        if not _FFMPEG_MISSING_LOGGED:
            print("  [opus] ffmpeg not in PATH — falling back to WAV", flush=True)
            _FFMPEG_MISSING_LOGGED = True
        return wav_bytes
    except subprocess.CalledProcessError as e:
        print(f"  [opus] ffmpeg encode failed (rc={e.returncode}): {e.stderr.decode('utf-8', 'replace')[:200]}", flush=True)
        return wav_bytes
    except Exception as e:
        print(f"  [opus] unexpected error: {e}", flush=True)
        return wav_bytes


def _maybe_recode(wav_bytes: bytes) -> bytes:
    """Apply the configured output format to a WAV blob. No-op if already the
    target format or if ffmpeg is unavailable."""
    if not wav_bytes or TTS_OUTPUT_FORMAT == "wav":
        return wav_bytes
    if TTS_OUTPUT_FORMAT == "opus":
        return _wav_to_opus(wav_bytes)
    if TTS_OUTPUT_FORMAT == "mp3":
        # libmp3lame via ffmpeg; 96kbps mono is plenty for speech
        import subprocess
        try:
            proc = subprocess.run(
                [_FFMPEG, "-loglevel", "error", "-f", "wav", "-i", "pipe:0",
                 "-c:a", "libmp3lame", "-b:a", "96k", "-ac", "1",
                 "-f", "mp3", "pipe:1"],
                input=wav_bytes, capture_output=True, check=True, timeout=15,
            )
            return proc.stdout
        except Exception as e:
            print(f"  [mp3] encode failed: {e}", flush=True)
            return wav_bytes
    return wav_bytes


"""Mood-Tag → Engine + Params Mapping.
Claude darf [mood:X] an den Anfang seiner Antwort setzen. Pro Mood wissen wir
welche Engine + welche Parameter (Piper speaker_id / Bark voice + Token).
Bark-Moods sind Spezialeffekte (echte Lacher, Seufzer) — heavy, ~5-15s pro
Antwort. Piper-Moods sind Standard, ~1s."""
_MOOD_MAP: dict[str, dict] = {}  # Single-Speaker thorsten-high — keine Mood-Variation aktiv.
_MOOD_TAG_RE = re.compile(r"^\s*\[mood:(\w+)\]\s*", re.IGNORECASE)


def _extract_mood(text: str) -> tuple[str, dict | None]:
    """Pop a leading [mood:X] tag and return (cleaned_text, mood_entry_or_None)."""
    m = _MOOD_TAG_RE.match(text)
    if not m:
        return text, None
    return text[m.end():], _MOOD_MAP.get(m.group(1).lower())


async def synthesize_speech(text: str, mood_sid=None) -> bytes:
    """mood_sid is either a dict {engine, speaker_id|token} from _extract_mood,
    a bare int speaker_id (legacy compat), or None. If None, auto-extract from text."""
    text = _strip_markdown(text)
    mood = None
    if isinstance(mood_sid, dict):
        mood = mood_sid
        text, _ = _extract_mood(text)  # strip leftover tag if present
    elif isinstance(mood_sid, int):
        mood = {"engine": "piper", "speaker_id": mood_sid}
        text, _ = _extract_mood(text)
    else:
        text, mood = _extract_mood(text)

    text = _restore_umlauts(text)
    text = _expand_abbreviations(text)
    text = _normalize_numbers(text)
    text = _phoneticize(text)
    if not text.strip():
        return b""

    # Single-Speaker Thorsten-high — Mood-Tag wird nur gestrippt.
    mood_sid = mood.get("speaker_id") if mood else None

    if TTS_ENGINE == "coqui-de":
        try:
            loop = asyncio.get_running_loop()
            audio = await loop.run_in_executor(None, _synth_coqui_de_sync, text)
            audio = await loop.run_in_executor(None, _maybe_recode, audio)
            print(f"  TTS coqui-de ok ({TTS_OUTPUT_FORMAT}), size: {len(audio)}", flush=True)
            return audio
        except Exception as e:
            print(f"  TTS coqui-de EXCEPTION: {e}", flush=True)
            return b""

    if TTS_ENGINE == "xtts":
        try:
            loop = asyncio.get_running_loop()
            audio = await loop.run_in_executor(None, _synth_xtts_sync, text)
            audio = await loop.run_in_executor(None, _maybe_recode, audio)
            print(f"  TTS xtts ok ({TTS_OUTPUT_FORMAT}), size: {len(audio)}", flush=True)
            return audio
        except Exception as e:
            print(f"  TTS xtts EXCEPTION: {e}", flush=True)
            return b""

    if TTS_ENGINE == "piper":
        try:
            tone_state = "neutral"
            try:
                tone_state = current_user_mood(window_h=24)["state"]
            except Exception:
                pass
            loop = asyncio.get_running_loop()
            audio = await loop.run_in_executor(
                None, _synth_piper_sync, text, mood_sid, tone_state
            )
            audio = await loop.run_in_executor(None, _maybe_recode, audio)
            print(f"  TTS piper ok ({TTS_OUTPUT_FORMAT}, tone={tone_state}), size: {len(audio)}", flush=True)
            return audio
        except Exception as e:
            print(f"  TTS piper EXCEPTION: {e}", flush=True)
            return b""

    import edge_tts
    try:
        communicate = edge_tts.Communicate(
            text=text,
            voice=EDGE_TTS_VOICE,
            rate=EDGE_TTS_RATE,
            pitch=EDGE_TTS_PITCH,
        )
        audio = bytearray()
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                audio.extend(chunk["data"])
        print(f"  TTS edge-tts ok, size: {len(audio)}", flush=True)
        return bytes(audio)
    except Exception as e:
        print(f"  TTS EXCEPTION: {e}", flush=True)
        return b""


async def synthesize_sentence(text: str, mood_sid: int | None = None) -> bytes:
    """Streaming-pipeline variant of synthesize_speech: runs the same preprocessing
    (markdown strip, umlauts, abbreviations, numbers, phonetics) on a single
    sentence, then synthesizes it WITHOUT the inter-sentence pause. Use only when
    streaming sentences back-to-back via the frontend audio queue. Currently only
    Piper-engine path is wired here — caller falls back to synthesize_speech for
    other engines."""
    text = _strip_markdown(text)
    # Mood tag normally gets stripped by the streaming generator before we arrive
    # here, but be defensive.
    text, _ = _extract_mood(text)
    text = _restore_umlauts(text)
    text = _expand_abbreviations(text)
    text = _normalize_numbers(text)
    text = _phoneticize(text)
    if not text.strip():
        return b""
    if TTS_ENGINE != "piper":
        # Other engines are not wired into the streaming pipeline yet — full-text
        # path remains the fallback for them.
        return await synthesize_speech(text, mood_sid=mood_sid)
    try:
        tone_state = "neutral"
        try:
            tone_state = current_user_mood(window_h=24)["state"]
        except Exception:
            pass
        loop = asyncio.get_running_loop()
        audio = await loop.run_in_executor(
            None, _synth_piper_sentence_sync, text, mood_sid, tone_state
        )
        audio = await loop.run_in_executor(None, _maybe_recode, audio)
        return audio
    except Exception as e:
        print(f"  TTS piper sentence EXCEPTION: {e}", flush=True)
        return b""


async def execute_skill(name: str, context: str) -> str:
    """Load SKILL.md and run a follow-up Haiku call with skill instructions in scope.
    Result is already formatted in Murdock-Stimme — no second summary pass needed."""
    if name not in SKILLS:
        return f"Skill '{name}' kenne ich nicht, {USER_ADDRESS}."
    try:
        with open(SKILLS[name]["path"], "r", encoding="utf-8") as f:
            skill_md = f.read()
    except Exception as e:
        return f"Konnte Skill '{name}' nicht laden: {e}"
    if len(skill_md) > SKILL_MAX_CHARS:
        skill_md = skill_md[:SKILL_MAX_CHARS] + "\n...[gekuerzt]"

    skill_system = (
        f"Du bist Murdock Dunkin und hast soeben Skill '{name}' aktiviert. Folge den Anweisungen "
        f"unten und liefere {USER_NAME} eine kurze, konkrete Antwort (1-3 Saetze) im Murdock-Stil. "
        f"Sprich {USER_NAME} als {USER_ADDRESS} an. KEINE Tags, KEIN Markdown, KEIN ACTION-Tag. "
        f"{MURDOCK_STYLE_GUARD}\n\n"
        f"=== SKILL: {name} ===\n{skill_md}\n=== Ende Skill ==="
    )
    user_msg = context.strip() if context.strip() else f"Aktiviere Skill '{name}' und gib eine kurze nuetzliche Antwort."
    try:
        resp = await ai.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=400,
            system=skill_system,
            messages=[{"role": "user", "content": user_msg}],
        )
        text = resp.content[0].text.strip()
        cleaned, _ = extract_action(text)
        return cleaned or text
    except Exception as e:
        print(f"  [skill] {name} err: {e}", flush=True)
        return f"Skill '{name}' hat geknallt, {USER_ADDRESS}: {e}"


# === OBS WebSocket — Stream Deck replacement ===
_obs_client = None


def _get_obs():
    """Lazy-connect to OBS via obs-websocket. Returns None if OBS isn't reachable."""
    global _obs_client
    if _obs_client is not None:
        return _obs_client
    try:
        import obsws_python as obs
        _obs_client = obs.ReqClient(host=OBS_HOST, port=OBS_PORT, password=OBS_PASSWORD or "", timeout=3)
        return _obs_client
    except Exception as e:
        print(f"  [obs] connect failed: {e}", flush=True)
        return None


def execute_obs(payload: str) -> str:
    """Subcommands (case-insensitive):
        scene <name>     — switch to scene
        scenes           — list scenes
        record start|stop|toggle
        stream start|stop|toggle
        mic mute|unmute|toggle
        source <name> show|hide|toggle
    """
    cli = _get_obs()
    if cli is None:
        return "OBS ist nicht erreichbar — laeuft es und ist WebSocket-Server an?"
    p = payload.strip()
    if not p:
        return "OBS braucht ein Subcommand (scene NAME, scenes, record start, mic toggle, ...)."
    parts = p.split(None, 1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""
    try:
        if cmd == "scene":
            if not arg:
                return "Welche Szene?"
            cli.set_current_program_scene(arg)
            return f"Szene '{arg}' aktiv."
        if cmd == "scenes":
            r = cli.get_scene_list()
            names = [s.get("sceneName", s.get("name", "?")) for s in r.scenes]
            return "Szenen: " + ", ".join(names)
        if cmd == "record":
            sub = arg.lower()
            if sub == "start": cli.start_record(); return "Recording laeuft."
            if sub == "stop": cli.stop_record(); return "Recording gestoppt."
            if sub == "toggle": cli.toggle_record(); return "Recording getoggelt."
            return f"record {sub!r} kenne ich nicht."
        if cmd == "stream":
            sub = arg.lower()
            if sub == "start": cli.start_stream(); return "Stream laeuft."
            if sub == "stop": cli.stop_stream(); return "Stream gestoppt."
            if sub == "toggle": cli.toggle_stream(); return "Stream getoggelt."
            return f"stream {sub!r} kenne ich nicht."
        if cmd == "mic":
            # Default mic input name; override via config if needed
            mic_name = config.get("obs_mic_input", "Mic/Aux")
            sub = arg.lower()
            if sub == "mute": cli.set_input_mute(mic_name, True); return "Mic stumm."
            if sub == "unmute": cli.set_input_mute(mic_name, False); return "Mic an."
            if sub == "toggle": cli.toggle_input_mute(mic_name); return "Mic getoggelt."
            return f"mic {sub!r} kenne ich nicht."
        if cmd == "source":
            # source <name> show|hide|toggle  — operates on current scene
            sub_parts = arg.rsplit(None, 1)
            if len(sub_parts) != 2:
                return "Format: source <name> show|hide|toggle"
            src_name, action = sub_parts
            scene = cli.get_current_program_scene().current_program_scene_name
            items = cli.get_scene_item_list(scene).scene_items
            match = next((it for it in items if it.get("sourceName", "").lower() == src_name.lower()), None)
            if match is None:
                return f"Source '{src_name}' nicht in Szene '{scene}'."
            item_id = match["sceneItemId"]
            current = match.get("sceneItemEnabled", True)
            target = (action.lower() != "hide") if action.lower() == "toggle" and current else \
                     (False if action.lower() == "hide" else True if action.lower() == "show" else not current)
            cli.set_scene_item_enabled(scene, item_id, bool(target))
            return f"Source '{src_name}' {'sichtbar' if target else 'versteckt'}."
        return f"OBS-Subcommand '{cmd}' kenne ich nicht."
    except Exception as e:
        # Drop the cached client so the next call retries the connection
        global _obs_client
        _obs_client = None
        return f"OBS-Fehler: {e}"


# === Notion — search + append ===
_notion_client = None


def _get_notion():
    global _notion_client
    if _notion_client is not None:
        return _notion_client
    if not NOTION_API_KEY:
        return None
    try:
        from notion_client import Client
        _notion_client = Client(auth=NOTION_API_KEY)
        return _notion_client
    except Exception as e:
        print(f"  [notion] init failed: {e}", flush=True)
        return None


def execute_notion_search(query: str) -> str:
    cli = _get_notion()
    if cli is None:
        return "Notion ist nicht konfiguriert — fehlt notion_api_key in config.json."
    try:
        r = cli.search(query=query, page_size=5)
        results = r.get("results", [])
        if not results:
            return f"Notion: keine Treffer fuer '{query}'."
        lines = []
        for it in results[:5]:
            obj = it.get("object", "?")
            title = "(ohne Titel)"
            props = it.get("properties", {})
            for v in props.values():
                if v.get("type") == "title":
                    parts = v.get("title", [])
                    if parts:
                        title = "".join(p.get("plain_text", "") for p in parts)
                        break
            if title == "(ohne Titel)" and "title" in it:
                parts = it.get("title", [])
                title = "".join(p.get("plain_text", "") for p in parts) or title
            lines.append(f"- [{obj}] {title}")
        return "Notion-Treffer:\n" + "\n".join(lines)
    except Exception as e:
        return f"Notion-Suche fehlgeschlagen: {e}"


def execute_notion_append(text: str) -> str:
    cli = _get_notion()
    if cli is None:
        return "Notion ist nicht konfiguriert — fehlt notion_api_key in config.json."
    if not NOTION_INBOX_PAGE_ID:
        return "Kein Notion-Inbox-Page eingestellt — fehlt notion_inbox_page_id in config.json."
    try:
        cli.blocks.children.append(
            block_id=NOTION_INBOX_PAGE_ID,
            children=[{
                "object": "block",
                "type": "paragraph",
                "paragraph": {"rich_text": [{"type": "text", "text": {"content": text}}]},
            }],
        )
        return ""  # silent success — Murdock has already spoken his "notiert" line
    except Exception as e:
        return f"Notion-Append fehlgeschlagen: {e}"


# === New voice-native actions: CALC / TIMER / MOOD_LOG / TRANSCRIPT / MUSIC / CLIP ===

import ast as _ast
import operator as _op

# Whitelisted operators for safe arithmetic — no name lookup, no calls.
_CALC_BIN = {
    _ast.Add: _op.add, _ast.Sub: _op.sub, _ast.Mult: _op.mul, _ast.Div: _op.truediv,
    _ast.FloorDiv: _op.floordiv, _ast.Mod: _op.mod, _ast.Pow: _op.pow,
}
_CALC_UN = {_ast.UAdd: _op.pos, _ast.USub: _op.neg}


def _calc_eval(node):
    if isinstance(node, _ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, _ast.BinOp) and type(node.op) in _CALC_BIN:
        return _CALC_BIN[type(node.op)](_calc_eval(node.left), _calc_eval(node.right))
    if isinstance(node, _ast.UnaryOp) and type(node.op) in _CALC_UN:
        return _CALC_UN[type(node.op)](_calc_eval(node.operand))
    raise ValueError("nicht erlaubt")


def safe_calc(expr: str) -> str:
    """AST-walked arithmetic only. Returns voice-friendly result or error."""
    expr = expr.strip()
    if not expr:
        return "Ich brauche einen Ausdruck."
    # Tolerate spoken phrasing: "5 mal 7", "200 geteilt durch 4", commas as decimals
    spoken = (expr.lower()
              .replace(" mal ", "*").replace(" geteilt durch ", "/")
              .replace(" durch ", "/").replace(" plus ", "+").replace(" minus ", "-")
              .replace(",", "."))
    try:
        tree = _ast.parse(spoken, mode="eval")
        result = _calc_eval(tree.body)
    except Exception as e:
        return f"Konnte das nicht rechnen: {e}"
    # Drop trailing .0 for clean speech
    if isinstance(result, float) and result.is_integer():
        result = int(result)
    return f"{expr} ist {result}."


_TIMER_RE = re.compile(r"^\s*(\d+)\s*(s(?:ek(?:unden?)?)?|m(?:in(?:uten?)?)?|h|std|stunde[n]?)?\s*$", re.IGNORECASE)


def _parse_duration(s: str) -> int:
    """Returns seconds. Accepts '25', '25m', '25 minuten', '90s', '1h'."""
    m = _TIMER_RE.match(s)
    if not m:
        # Maybe just a bare number
        try:
            return int(float(s.strip()) * 60)  # default unit: minutes
        except ValueError:
            raise ValueError(f"Dauer '{s}' nicht verstanden")
    n = int(m.group(1))
    unit = (m.group(2) or "").lower()
    if unit.startswith(("s",)):
        return n
    if unit.startswith(("h", "std", "stunde")):
        return n * 3600
    return n * 60  # m / min / minuten / no unit → minutes


_active_timers: dict[str, asyncio.Task] = {}


# === Reminders mit Sprach-Followup + Recurring ===
# Persistente Datei (ueberlebt Server-Restart). Background-Loop pollt jede Minute,
# spricht faellige Reminder + plant Recurring-Reminders neu. Eingabe-Formate:
#   "in 2h Wasser trinken"
#   "morgen 14:00 Friseur"
#   "heute 19:30 Spotify aus"
#   "am 2026-05-10 09:00 Geburtstag Mama"
#   "jeden tag 08:00 Pillen"
#   "jeden mittwoch 19:00 Yoga"
import uuid
REMINDERS_PATH = os.path.join(os.path.dirname(__file__), "reminders.json")
_reminders_lock = threading.Lock()
_WEEKDAYS_DE = {
    "montag": 0, "dienstag": 1, "mittwoch": 2, "donnerstag": 3,
    "freitag": 4, "samstag": 5, "sonntag": 6,
}
_REL_RE = re.compile(r"^in\s+(\d+)\s*(s|m|min|minuten|h|std|stunde[n]?|d|tag[e]?)\s+(.+)$", re.IGNORECASE)
_HEUTE_RE = re.compile(r"^heute\s+(\d{1,2}):(\d{2})\s+(.+)$", re.IGNORECASE)
_MORGEN_RE = re.compile(r"^morgen\s+(\d{1,2}):(\d{2})\s+(.+)$", re.IGNORECASE)
_AM_RE = re.compile(r"^am\s+(\d{4})-(\d{2})-(\d{2})\s+(\d{1,2}):(\d{2})\s+(.+)$", re.IGNORECASE)
_DAILY_RE = re.compile(r"^jed(?:en|er)\s+tag\s+(\d{1,2}):(\d{2})\s+(.+)$", re.IGNORECASE)
_WEEKLY_RE = re.compile(
    r"^jed(?:en|er)\s+(montag|dienstag|mittwoch|donnerstag|freitag|samstag|sonntag)\s+(\d{1,2}):(\d{2})\s+(.+)$",
    re.IGNORECASE,
)


def _load_reminders() -> list[dict]:
    if not os.path.exists(REMINDERS_PATH):
        return []
    try:
        with open(REMINDERS_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def _save_reminders(items: list[dict]):
    try:
        with open(REMINDERS_PATH, "w", encoding="utf-8") as f:
            json.dump(items, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"[reminder] save err: {e}", flush=True)


def _next_weekly(weekday: int, hour: int, minute: int) -> int:
    """Naechster Timestamp mit gegebenem Wochentag + Uhrzeit (lokal)."""
    now = time.localtime()
    days_ahead = (weekday - now.tm_wday) % 7
    target = time.mktime(time.strptime(time.strftime("%Y-%m-%d", now), "%Y-%m-%d"))
    target += days_ahead * 86400 + hour * 3600 + minute * 60
    if target <= time.time():
        target += 7 * 86400
    return int(target)


def _next_daily(hour: int, minute: int) -> int:
    now = time.localtime()
    target = time.mktime(time.strptime(time.strftime("%Y-%m-%d", now), "%Y-%m-%d"))
    target += hour * 3600 + minute * 60
    if target <= time.time():
        target += 86400
    return int(target)


def _parse_reminder_spec(payload: str) -> tuple[int, str, dict | None]:
    """Returns (fire_at_ts, text, recurring_spec_or_None). Raises ValueError."""
    s = payload.strip()
    if m := _REL_RE.match(s):
        n = int(m.group(1))
        unit = m.group(2).lower()
        text = m.group(3).strip()
        if unit.startswith("s"):
            offs = n
        elif unit.startswith(("h", "std")):
            offs = n * 3600
        elif unit.startswith(("d", "tag")):
            offs = n * 86400
        else:
            offs = n * 60
        return int(time.time()) + offs, text, None
    if m := _HEUTE_RE.match(s):
        h, mm, text = int(m.group(1)), int(m.group(2)), m.group(3).strip()
        ts = _next_daily(h, mm)
        # falls "heute" und Uhrzeit schon durch → akzeptieren als nicht-fired
        # _next_daily liefert dann den naechsten Tag, was ok ist
        return ts, text, None
    if m := _MORGEN_RE.match(s):
        h, mm, text = int(m.group(1)), int(m.group(2)), m.group(3).strip()
        now = time.localtime()
        target = time.mktime(time.strptime(time.strftime("%Y-%m-%d", now), "%Y-%m-%d"))
        target += 86400 + h * 3600 + mm * 60
        return int(target), text, None
    if m := _AM_RE.match(s):
        y, mo, d, h, mm, text = (int(m.group(i)) for i in (1, 2, 3, 4, 5))
        text = m.group(6).strip()
        target = time.mktime((y, mo, d, h, mm, 0, 0, 0, -1))
        return int(target), text, None
    if m := _DAILY_RE.match(s):
        h, mm, text = int(m.group(1)), int(m.group(2)), m.group(3).strip()
        return _next_daily(h, mm), text, {"type": "daily", "hour": h, "minute": mm}
    if m := _WEEKLY_RE.match(s):
        wd_name = m.group(1).lower()
        h, mm, text = int(m.group(2)), int(m.group(3)), m.group(4).strip()
        wd = _WEEKDAYS_DE[wd_name]
        return _next_weekly(wd, h, mm), text, {"type": "weekly", "weekday": wd, "hour": h, "minute": mm}
    raise ValueError(
        "Format unklar — versuch 'in 2h X', 'morgen 14:00 X', 'jeden mittwoch 19:00 X'"
    )


def set_reminder(payload: str) -> str:
    """Plant einen Reminder (one-shot oder recurring) und persistiert ihn."""
    try:
        fire_at, text, recurring = _parse_reminder_spec(payload)
    except ValueError as e:
        return str(e)
    item = {
        "id": uuid.uuid4().hex[:8],
        "fire_at": fire_at,
        "text": text,
        "recurring": recurring,
    }
    with _reminders_lock:
        items = _load_reminders()
        items.append(item)
        _save_reminders(items)
    when = time.strftime("%a %d.%m. %H:%M", time.localtime(fire_at))
    return f"Reminder '{text}' fuer {when} gesetzt."


async def _reminder_loop():
    """Pollt jede Minute, spricht faellige Reminder + plant Recurring neu."""
    while True:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            return
        try:
            now = int(time.time())
            with _reminders_lock:
                items = _load_reminders()
            due = [it for it in items if it.get("fire_at", 0) <= now]
            if not due:
                continue
            kept = [it for it in items if it.get("fire_at", 0) > now]
            for it in due:
                text = it.get("text", "Reminder")
                msg = f"Erinnerung, {USER_ADDRESS}: {text}."
                try:
                    audio = await synthesize_speech(msg)
                    await broadcast({
                        "type": "response",
                        "text": msg,
                        "audio": base64.b64encode(audio).decode("utf-8") if audio else "",
                        "audio_format": tts_audio_format(),
                    })
                    print(f"[reminder] fired: {text}", flush=True)
                except Exception as e:
                    print(f"[reminder] fire err: {e}", flush=True)
                rec = it.get("recurring")
                if rec:
                    if rec.get("type") == "daily":
                        it["fire_at"] = _next_daily(rec["hour"], rec["minute"])
                    elif rec.get("type") == "weekly":
                        it["fire_at"] = _next_weekly(rec["weekday"], rec["hour"], rec["minute"])
                    kept.append(it)
            with _reminders_lock:
                _save_reminders(kept)
        except Exception as e:
            print(f"[reminder] loop err: {e}", flush=True)


async def _timer_fire(label: str, seconds: int):
    try:
        await asyncio.sleep(seconds)
    except asyncio.CancelledError:
        return
    msg = f"Timer '{label}' ist um, {USER_ADDRESS}." if label else f"Timer ist um, {USER_ADDRESS}."
    audio = await synthesize_speech(msg)
    await broadcast({
        "type": "response",
        "text": msg,
        "audio": base64.b64encode(audio).decode("utf-8") if audio else "",
        "audio_format": tts_audio_format(),
    })
    _active_timers.pop(label, None)


def start_timer(payload: str) -> str:
    """payload format: 'dauer | label' or just 'dauer'."""
    if "|" in payload:
        dur_part, _, label = payload.partition("|")
        label = label.strip()
    else:
        dur_part, label = payload, ""
    try:
        seconds = _parse_duration(dur_part)
    except ValueError as e:
        return str(e)
    if seconds <= 0 or seconds > 24 * 3600:
        return "Dauer muss zwischen 1 Sekunde und 24 Stunden liegen."
    key = label or f"timer_{int(time.time())}"
    # If a timer with same label exists, cancel it first
    if key in _active_timers:
        _active_timers[key].cancel()
    _active_timers[key] = asyncio.create_task(_timer_fire(key, seconds))
    return ""  # silent success — Murdock already acknowledged before action


def append_mood(level: str, note: str) -> str:
    """Append to a structured mood log inside the vault. Format: ISO date, level 1-10, note."""
    if not VAULT_ROOT:
        return "Kein Vault konfiguriert."
    try:
        n = int(level.strip())
    except ValueError:
        return f"Stimmungs-Level muss eine Zahl 1-10 sein, nicht {level!r}."
    if not 1 <= n <= 10:
        return "Stimmungs-Level muss zwischen 1 und 10 liegen."
    path = os.path.join(VAULT_ROOT, "Murdock Development", "Mood.md")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8") as f:
            f.write("# Mood-Log\n\n| Datum | Level | Notiz |\n|---|---|---|\n")
    ts = time.strftime("%Y-%m-%d %H:%M")
    safe_note = (note or "").strip().replace("|", "\\|").replace("\n", " ")
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"| {ts} | {n} | {safe_note} |\n")
    # Auto-flag Mood-Extreme als salient: <=3 = niedrig (intensity 8), >=8 = hoch (intensity 6).
    # Mittlere Werte (4-7) sind Alltag, nicht flaggen.
    try:
        if n <= 3:
            flag_moment("mood", f"Mood {n}/10: {safe_note or '(ohne Notiz)'}",
                        intensity=8, topic="mood-low")
        elif n >= 8:
            flag_moment("mood", f"Mood {n}/10: {safe_note or '(ohne Notiz)'}",
                        intensity=6, topic="mood-high")
    except Exception as e:
        print(f"  [mood-flag] err: {e}", flush=True)
    try:
        emit_event("mood_log", {"level": n, "note": safe_note})
    except Exception as e:
        print(f"  [mood-emit] err: {e}", flush=True)
    return ""


def read_transcript(window: str) -> str:
    """window: 'heute' | 'woche' | '24h'. Returns recent conversation as text."""
    w = (window or "heute").strip().lower()
    now = int(time.time())
    if w in ("heute", "today"):
        midnight = int(time.mktime(time.strptime(time.strftime("%Y-%m-%d"), "%Y-%m-%d")))
        cutoff = midnight
    elif w in ("woche", "week", "7d", "7 tage"):
        cutoff = now - 7 * 86400
    elif w in ("24h", "tag", "day"):
        cutoff = now - 86400
    else:
        try:
            cutoff = now - int(w) * 60  # minutes
        except ValueError:
            return f"Zeitfenster '{window}' kenne ich nicht (heute / woche / 24h)."
    with _db_lock:
        rows = _db.execute(
            "SELECT role, content, ts FROM messages WHERE session_id=? AND ts>=? ORDER BY id ASC",
            ("user_local", cutoff),
        ).fetchall()
    if not rows:
        return f"Im Fenster '{window}' steht nichts."
    lines = []
    for role, content, ts in rows[-60:]:  # cap to last 60 lines so summary stays sane
        prefix = "Locke" if role == "user" else "Murdock"
        lines.append(f"{prefix}: {content[:200]}")
    return "\n".join(lines)


def media_key(action: str) -> str:
    """Send Windows multimedia key. Returns short status."""
    if sys.platform != "win32":
        return "Media-Keys nur unter Windows."
    import ctypes
    VK = {"play": 0xB3, "pause": 0xB3, "next": 0xB0, "skip": 0xB0,
          "prev": 0xB1, "previous": 0xB1, "stop": 0xB2,
          "vol_up": 0xAF, "vol_down": 0xAE, "mute": 0xAD}
    key = VK.get(action.lower())
    if key is None:
        return f"Media-Key '{action}' kenne ich nicht."
    KEYEVENTF_KEYUP = 0x0002
    user32 = ctypes.windll.user32
    user32.keybd_event(key, 0, 0, 0)
    user32.keybd_event(key, 0, KEYEVENTF_KEYUP, 0)
    return ""  # silent — Murdock already acknowledged


def execute_music(payload: str) -> str:
    """Subcommands: play | pause | skip | prev | track <uri-or-name>."""
    p = (payload or "").strip()
    if not p:
        return "Music braucht ein Subcommand (play, pause, skip, prev, track ...)."
    parts = p.split(None, 1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""
    if cmd in ("play", "pause", "toggle", "resume"):
        return media_key("play")
    if cmd in ("skip", "next"):
        return media_key("next")
    if cmd in ("prev", "previous", "back"):
        return media_key("prev")
    if cmd in ("stop",):
        return media_key("stop")
    if cmd in ("vol_up", "lauter", "up", "louder", "+"):
        # Mehrfach drücken wenn Argument eine Zahl ist (z.B. "lauter 5" → 5 Schritte)
        steps = 1
        try:
            steps = max(1, min(15, int(arg))) if arg else 1
        except ValueError:
            steps = 1
        for _ in range(steps):
            media_key("vol_up")
        return ""
    if cmd in ("vol_down", "leiser", "down", "quieter", "-"):
        steps = 1
        try:
            steps = max(1, min(15, int(arg))) if arg else 1
        except ValueError:
            steps = 1
        for _ in range(steps):
            media_key("vol_down")
        return ""
    if cmd in ("mute", "stumm", "unmute"):
        return media_key("mute")
    if cmd == "track":
        if not arg:
            # Fall back to default playlist from config
            arg = config.get("spotify_track", "")
        if not arg:
            return "Kein Track angegeben und kein Default in config.spotify_track."
        # If it doesn't look like a Spotify URI, build a search-and-play URL
        if not arg.startswith("spotify:"):
            arg = f"spotify:search:{arg.replace(' ', '%20')}"
        try:
            os.startfile(arg)  # delegates to Spotify desktop app
        except Exception as e:
            return f"Spotify konnte den Track nicht oeffnen: {e}"
        return ""
    return f"Music-Subcommand '{cmd}' kenne ich nicht."


def obs_save_replay() -> str:
    """Trigger OBS Replay-Buffer save. Length is set in OBS settings, not per-call."""
    cli = _get_obs()
    if cli is None:
        return "OBS ist nicht erreichbar — laeuft es und ist WebSocket-Server an?"
    try:
        cli.save_replay_buffer()
        return ""  # silent — Murdock already acknowledged
    except Exception as e:
        global _obs_client
        _obs_client = None
        msg = str(e)
        if "not active" in msg.lower() or "ReplayBuffer" in msg:
            return "Replay-Buffer ist nicht aktiv. Aktivier ihn in OBS unter Settings -> Output."
        return f"Replay-Save fehlgeschlagen: {e}"


# === Clip-Pipeline: ReplayBufferSaved → kopiere in CLIP_OUTPUT_DIR/pending/ ===
_obs_event_client = None


def _clip_pending_dir() -> str | None:
    """Resolve & ensure <CLIP_OUTPUT_DIR>/pending/. Returns None when unconfigured."""
    if not CLIP_OUTPUT_DIR:
        return None
    pending = os.path.join(CLIP_OUTPUT_DIR, "pending")
    try:
        os.makedirs(pending, exist_ok=True)
        return pending
    except Exception as e:
        print(f"[clip] mkdir pending failed: {e}", flush=True)
        return None


def on_replay_buffer_saved(data):
    """obs-websocket callback fired when SaveReplayBuffer completes. Convention:
    obsws_python dispatches event ReplayBufferSaved to a top-level function named
    on_replay_buffer_saved(data). `data` exposes savedReplayPath (str).

    Two-step: (1) copy raw MP4 to pending/, (2) spawn background thread that
    runs clip_processor.process_clip — produces 9:16 + captions + caption JSON
    in ready/. Processing is sync ffmpeg + faster_whisper, runs ~30-60s for a
    60s clip; thread keeps the FastAPI event loop unblocked."""
    import shutil
    import threading as _t
    try:
        src = getattr(data, "saved_replay_path", None) or getattr(data, "savedReplayPath", None)
        if not src:
            print("[clip] ReplayBufferSaved event without path field", flush=True)
            return
        if not os.path.exists(src):
            print(f"[clip] replay file does not exist: {src}", flush=True)
            return
        pending = _clip_pending_dir()
        if pending is None:
            print(f"[clip] CLIP_OUTPUT_DIR not set; leaving replay at {src}", flush=True)
            return
        stamp = time.strftime("%Y-%m-%d_%H-%M-%S")
        ext = os.path.splitext(src)[1] or ".mp4"
        dst = os.path.join(pending, f"{stamp}_replay{ext}")
        shutil.copy2(src, dst)
        size_mb = os.path.getsize(dst) / (1024 * 1024)
        print(f"[clip] saved {size_mb:.1f}MB -> {dst}", flush=True)

        # Tag 2: 9:16 crop + Whisper captions + Haiku-caption — Background-Thread,
        # damit ffmpeg/Whisper nicht den Event-Loop blockieren.
        game_hint = ""
        try:
            game_hint = (_stream_live_state.get("game") or "").strip()
        except Exception:
            pass

        def _process_in_bg():
            try:
                from clip_processor import process_clip
                process_clip(dst, game_hint=game_hint)
            except Exception as e:
                print(f"[clip] post-processing failed: {e}", flush=True)

        _t.Thread(target=_process_in_bg, daemon=True, name="clip-processor").start()
    except Exception as e:
        print(f"[clip] on_replay_buffer_saved failed: {e}", flush=True)


def _setup_obs_event_listener():
    """Connect a persistent EventClient and subscribe to ReplayBufferSaved.
    Runs once at startup; tolerates OBS being offline (will simply log)."""
    global _obs_event_client
    if _obs_event_client is not None:
        return
    try:
        import obsws_python as obs
        _obs_event_client = obs.EventClient(
            host=OBS_HOST, port=OBS_PORT, password=OBS_PASSWORD or "", timeout=3,
        )
        _obs_event_client.callback.register(on_replay_buffer_saved)
        print(f"[clip] OBS event listener subscribed (ReplayBufferSaved -> {CLIP_OUTPUT_DIR or '<unset>'})", flush=True)
    except Exception as e:
        print(f"[clip] OBS event listener setup failed: {e}", flush=True)
        _obs_event_client = None


# === Recall via FTS5 — semantic-ish topic search over conversation history ===

MESSAGE_EMBED_MIN_CHARS = 40


def backfill_message_embeddings(max_batch: int = 400) -> int:
    """Bettet Nachrichten nach, die noch kein Embedding haben. Kurze Wortmeldungen
    ('ja', 'ok') werden uebersprungen — die tragen keine Bedeutung."""
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT m.id, m.session_id, m.role, m.ts, m.content FROM messages m "
                "LEFT JOIN message_embeds e ON e.msg_id = m.id "
                "WHERE e.msg_id IS NULL AND LENGTH(m.content) >= ? "
                "ORDER BY m.ts DESC LIMIT ?",
                (MESSAGE_EMBED_MIN_CHARS, max_batch),
            ).fetchall()
    except Exception as e:
        print(f"[msg-embed] sql err: {e}", flush=True)
        return 0
    if not rows:
        return 0
    blobs = embed_many([(r[4] or "")[:1000] for r in rows])
    saved = 0
    try:
        with _db_lock:
            for (mid, sid, role, ts, _c), blob in zip(rows, blobs):
                if not blob:
                    continue
                _db.execute(
                    "INSERT OR REPLACE INTO message_embeds(msg_id, session_id, role, "
                    "ts, embed) VALUES(?,?,?,?,?)",
                    (mid, sid, role, ts, blob),
                )
                saved += 1
    except Exception as e:
        print(f"[msg-embed] write err: {e}", flush=True)
    if saved:
        print(f"[msg-embed] {saved} Nachrichten eingebettet", flush=True)
    return saved


def recall_semantic(query: str, limit: int = 3, min_sim: float = 0.55,
                     min_age_h: int = 6) -> list[dict]:
    """Semantische Suche im eigenen Gespraechsverlauf. min_age_h blendet den
    laufenden Austausch aus — der steht ohnehin schon im Kontextfenster."""
    if not query or len(query.strip()) < 8:
        return []
    q_emb = embed_text(query[:400])
    if not q_emb:
        return []
    qv = _query_vector(q_emb)
    if qv is None:
        return []
    cutoff = int(time.time()) - min_age_h * 3600
    try:
        with _db_lock:
            stamp = _db.execute(
                "SELECT COUNT(*), IFNULL(MAX(msg_id),0) FROM message_embeds"
            ).fetchone()
    except Exception:
        return []

    def _load_msgs():
        with _db_lock:
            return [(r[4], (r[0], r[1], r[2], r[3]))
                    for r in _db.execute(
                        "SELECT e.msg_id, e.role, e.ts, m.content, e.embed "
                        "FROM message_embeds e JOIN messages m ON m.id = e.msg_id")]

    mat, meta = _vector_cache("messages", tuple(stamp), _load_msgs)
    if mat is None:
        return []
    sims = mat @ qv
    scored = []
    for idx in (sims >= min_sim).nonzero()[0]:
        mid, role, ts, content = meta[int(idx)]
        if ts > cutoff:
            continue  # der laufende Austausch steht schon im Kontextfenster
        scored.append({"msg_id": mid, "role": role, "ts": ts,
                        "content": content or "",
                        "similarity": round(float(sims[int(idx)]), 3)})
    scored.sort(key=lambda x: x["similarity"], reverse=True)
    out = []
    seen_days = set()
    for hit in scored:
        day = time.strftime("%Y-%m-%d", time.localtime(hit["ts"]))
        # Pro Tag hoechstens ein Treffer, sonst kommt dreimal dasselbe Gespraech
        if day in seen_days:
            continue
        seen_days.add(day)
        # Die Antwort daneben mitgeben, sonst haengt die Erinnerung in der Luft
        try:
            with _db_lock:
                nb = _db.execute(
                    "SELECT role, content FROM messages WHERE session_id="
                    "(SELECT session_id FROM messages WHERE id=?) AND id > ? "
                    "ORDER BY id ASC LIMIT 1",
                    (hit["msg_id"], hit["msg_id"]),
                ).fetchone()
        except Exception:
            nb = None
        hit["followup"] = f"{nb[0]}: {(nb[1] or '')[:200]}" if nb else ""
        out.append(hit)
        if len(out) >= limit:
            break
    return out


def recall_messages(query: str, limit: int = 8) -> str:
    """Search past conversations by keyword. FTS5 ranks by BM25 relevance."""
    q = (query or "").strip()
    if not q:
        return "Wonach soll ich suchen?"
    # FTS5 MATCH wants tokens; quote the whole phrase to handle umlauts/punctuation safely
    safe = q.replace('"', '""')
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT m.role, m.content, m.ts FROM messages_fts "
                "JOIN messages m ON m.id = messages_fts.rowid "
                "WHERE messages_fts MATCH ? ORDER BY rank LIMIT ?",
                (f'"{safe}"', limit),
            ).fetchall()
    except sqlite3.OperationalError as e:
        return f"Recall fehlgeschlagen: {e}"
    if not rows:
        return f"Zu '{q}' steht nichts in unseren bisherigen Gespraechen."
    lines = []
    for role, content, ts in rows:
        prefix = "Locke" if role == "user" else "Murdock"
        date = time.strftime("%Y-%m-%d", time.localtime(ts))
        lines.append(f"[{date}] {prefix}: {content[:240]}")
    return "\n".join(lines)


# === Voice Validator — catches forbidden honorifics that slipped past the prompt ===

_FORBIDDEN_HONORIFICS = re.compile(r"\b(bro|bros|kumpel|kumpels|alter|buddy|buddies)\b", re.IGNORECASE)
# Note: "Mann" is intentionally excluded from the auto-detector — too many false
# positives ("Mannschaft", "Mannheim", "manch"). The system-prompt rule still bans
# it; rely on the LLM to obey, not regex post-hoc on a noisy substring.


async def validate_voice(text: str) -> str:
    """Belt-and-braces filter. Cheap regex first; if it fires, Haiku rewrite call."""
    if not text or not _FORBIDDEN_HONORIFICS.search(text):
        return text
    print(f"  [voice-validator] forbidden honorific detected, rewriting", flush=True)
    try:
        resp = await ai.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=300,
            system=(
                f"Du erhaeltst eine Murdock-Antwort an {USER_NAME}. Schreib sie um, indem du "
                f"JEDES Vorkommen von 'Bro', 'Bros', 'Kumpel', 'Alter', 'Buddy' entfernst — "
                f"ersetze durch '{USER_ADDRESS}' oder gar keine Anrede. Stil, Inhalt, Laenge "
                f"sonst exakt gleich. Antworte NUR mit dem korrigierten Text, ohne Erklaerung, "
                f"ohne Anfuehrungszeichen, ohne ACTION-Tags."
            ),
            messages=[{"role": "user", "content": text}],
        )
        fixed = resp.content[0].text.strip()
        # Belt-belt-and-braces: if Haiku itself slipped, nuke it via regex.
        return _FORBIDDEN_HONORIFICS.sub(USER_ADDRESS, fixed)
    except Exception as e:
        print(f"  [voice-validator] rewrite err, falling back to regex: {e}", flush=True)
        return _FORBIDDEN_HONORIFICS.sub(USER_ADDRESS, text)


# === Proactive: derive nudges from vault state ===

def _last_mood_age_days() -> int | None:
    """Returns number of full days since last MOOD_LOG entry, or None if no entry yet."""
    if not VAULT_ROOT:
        return None
    path = os.path.join(VAULT_ROOT, "Murdock Development", "Mood.md")
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
        # Each entry row starts with "| YYYY-MM-DD HH:MM | <level> | <note> |"
        for line in reversed(lines):
            line = line.strip()
            if line.startswith("| 20") and "|" in line[2:]:
                date_str = line.split("|", 2)[1].strip().split(" ")[0]
                try:
                    last = time.mktime(time.strptime(date_str, "%Y-%m-%d"))
                    return int((time.time() - last) // 86400)
                except ValueError:
                    continue
    except Exception:
        pass
    return None


def _last_tagesabschluss_today() -> bool:
    """True if the assistant already initiated a Tagesabschluss in the user_local
    session today. Used to make the 22:00 cron idempotent."""
    midnight = int(time.mktime(time.strptime(time.strftime("%Y-%m-%d"), "%Y-%m-%d")))
    with _db_lock:
        row = _db.execute(
            "SELECT count(*) FROM messages WHERE session_id=? AND role='assistant' AND ts>=? "
            "AND content LIKE '%Tagesabschluss%'",
            ("user_local", midnight),
        ).fetchone()
    return (row[0] or 0) > 0


# === Background loops ===

_proactive_task: asyncio.Task | None = None


def _build_week_summary() -> str:
    """Sammelt Material fuer den Sonntag-Wochenrueckblick: Mood-Logs, Journal-
    Eintraege der letzten 7 Tage. Liefert kompakten Block fuer den Haiku-Prompt.
    Keine LLM-Calls hier — nur Datei-Reads, billig."""
    week_ago = time.time() - 7 * 86400
    parts = []
    # Mood-Verlauf
    if VAULT_ROOT:
        mood_path = os.path.join(VAULT_ROOT, "Murdock Development", "Mood.md")
        if os.path.exists(mood_path):
            try:
                with open(mood_path, "r", encoding="utf-8") as f:
                    mood_lines = [l.strip() for l in f.readlines() if l.strip() and not l.startswith("#")]
                if mood_lines:
                    parts.append("Mood-Logs: " + " | ".join(mood_lines[-7:]))
            except Exception:
                pass
    # Letzte Eintraege aus jeder Journal-Sektion (last 7 Tage Heuristik:
    # nehme einfach jeweils die letzten 3 Bloecke pro Datei).
    if DEV_FOLDER and os.path.isdir(DEV_FOLDER):
        for key, fname in JOURNAL_FILES.items():
            if key in ("verknuepfen",):  # selten relevant fuer Wochenrueck
                continue
            path = os.path.join(DEV_FOLDER, fname)
            if not os.path.exists(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as f:
                    content = f.read().strip()
                blocks = [b.strip() for b in content.split("\n\n") if b.strip()]
                if blocks:
                    last3 = blocks[-3:]
                    parts.append(f"[{key}] letzte Eintraege:\n" + "\n".join(last3))
            except Exception:
                pass
    return "\n\n".join(parts) if parts else "(keine Daten in dieser Woche)"


def _write_week_one_pager() -> str:
    """Sonntag-One-Pager: kombiniert Mood-Trend, offene Followups, Salient-Top-5,
    Trigger-Stats, Pattern-Vorschlaege in EIN Markdown-File im Vault. Liefert
    Pfad zurueck oder leeren String wenn kein Vault."""
    if not VAULT_ROOT:
        return ""
    iso_year = time.strftime("%G")
    iso_week = time.strftime("%V")
    week_dir = os.path.join(VAULT_ROOT, "Murdock Development", "Week-Plan")
    os.makedirs(week_dir, exist_ok=True)
    fname = f"{iso_year}-KW{iso_week}.md"
    path = os.path.join(week_dir, fname)
    now = int(time.time())
    week_ago = now - 7 * 86400

    # Mood-Trend (letzte 7 Tage aus flagged_moments source=mood + raw avg)
    mood_lines = []
    try:
        with _db_lock:
            mood_rows = _db.execute(
                "SELECT ts, summary, intensity FROM flagged_moments "
                "WHERE source='mood' AND ts >= ? ORDER BY ts ASC",
                (week_ago,),
            ).fetchall()
        for ts, s, i in mood_rows:
            d = time.strftime("%a %d.%m", time.localtime(ts))
            mood_lines.append(f"- {d}: {s[:100]}")
    except Exception:
        pass

    # Open Followups
    open_fs = followup_open(limit=20, max_age_days=60)
    fu_lines = [f"- [{fid}] {q[:160]} ({c[:60]}; offen seit {int((now-ts)/86400)}d)"
                for fid, ts, q, c in open_fs]

    # Salient Top-5 letzte 30 Tage
    salient = query_salient(query="", limit=5, max_age_days=30, min_score=1.5)
    sal_lines = [f"- [{m['source']}, vor {m['age_days']}d, score {m['score']}] {m['summary'][:160]}"
                 for m in salient]

    # Aktive Trigger
    trig_lines = []
    for name, t in TRIGGERS.items():
        on = "an" if t.get("enabled", True) else "aus"
        ev = t.get("event", "?")
        at = (t.get("action") or {}).get("type", "?")
        last = t.get("last_fired", 0)
        last_str = "nie" if not last else time.strftime("vor %dd",
                                                        time.localtime(now - int(now - last)))
        if last:
            age_d = int((now - last) / 86400)
            last_str = "heute" if age_d < 1 else f"vor {age_d}d"
        trig_lines.append(f"- {name} [{on}]: {ev} -> {at} (letztes Fire: {last_str})")

    # Pattern-Vorschlaege
    patterns = analyze_action_patterns()
    pat_lines = []
    for p in patterns["patterns"]:
        pat_lines.append(f"- {p['action_type']} jeden {p['weekday']} ~{p['hour']:02d}h "
                         f"({p['count']}x in {p['spread_days']}d)")
    stale_lines = [f"- {s['key']} = '{s['value'][:80]}' (vor {s['age_days']}d)"
                   for s in patterns["stale_state"]]

    # Clip-Count letzte 7 Tage (via flagged_moments source=auto_clip als Proxy)
    try:
        with _db_lock:
            n_clips = _db.execute(
                "SELECT COUNT(*) FROM flagged_moments WHERE source='auto_clip' AND ts >= ?",
                (week_ago,),
            ).fetchone()[0]
    except Exception:
        n_clips = 0

    md = [
        f"# Wochen-Plan {iso_year}-KW{iso_week}",
        f"\nGeneriert: {time.strftime('%Y-%m-%d %H:%M')}",
        "",
        f"## Mood-Verlauf",
        "\n".join(mood_lines) if mood_lines else "_keine Mood-Flags diese Woche_",
        "",
        f"## Offene Nachfragen ({len(open_fs)})",
        "\n".join(fu_lines) if fu_lines else "_alle clear_",
        "",
        f"## Salient Top-5 (30d)",
        "\n".join(sal_lines) if sal_lines else "_keine_",
        "",
        f"## Aktive Trigger ({len(TRIGGERS)})",
        "\n".join(trig_lines) if trig_lines else "_keine konfiguriert_",
        "",
        f"## Erkannte Patterns (21d)",
        "\n".join(pat_lines) if pat_lines else "_keine wiederkehrend_",
        "",
        f"## Stale Merkzettel (>14d)",
        "\n".join(stale_lines) if stale_lines else "_alles frisch_",
        "",
        f"## Stream-Aktivitaet",
        f"- Auto-Clips diese Woche: {n_clips}",
    ]
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(md))
        print(f"[week-plan] saved {path}", flush=True)
        return path
    except Exception as e:
        print(f"[week-plan] save err: {e}", flush=True)
        return ""


async def _proactive_22h_loop():
    """Wakes at 22:00 local time each day and broadcasts a Tagesabschluss prompt
    to every connected view, with TTS. Idempotent per day."""
    while True:
        now = time.localtime()
        # Seconds until next 22:00:00 local
        target_h, target_m = 22, 0
        seconds_now = now.tm_hour * 3600 + now.tm_min * 60 + now.tm_sec
        seconds_target = target_h * 3600 + target_m * 60
        if seconds_target > seconds_now:
            wait = seconds_target - seconds_now
        else:
            wait = (24 * 3600) - seconds_now + seconds_target
        try:
            await asyncio.sleep(wait)
        except asyncio.CancelledError:
            return
        # Skip if nobody connected, or already fired today
        if not ws_clients:
            continue
        if _last_tagesabschluss_today():
            continue
        if _paused:
            continue
        # Build a Tagesabschluss intro and let Haiku phrase it in Murdock-voice
        try:
            mood_age = _last_mood_age_days()
            mood_hint = ""
            if mood_age is None:
                mood_hint = " Frag ihn nach seiner Stimmung 1-10 (er hat noch nie geloggt)."
            elif mood_age >= 3:
                mood_hint = f" Frag ihn nach seiner Stimmung 1-10 (letzter Mood-Log {mood_age} Tage her)."
            # Sonntag → Wochen-Reflexion statt normalem Tagesabschluss. Murdock
            # zieht dafuer Mood-Verlauf + Journal-Highlights der Woche zusammen
            # und gibt {USER_NAME} einen reflektierten Anstoss fuer naechste Woche.
            is_sunday = time.localtime().tm_wday == 6
            if is_sunday:
                week_summary = _build_week_summary()
                # One-Pager-Markdown schreiben (synchron, schnell)
                op_path = ""
                try:
                    op_path = _write_week_one_pager()
                except Exception as e:
                    print(f"[proactive] one-pager err: {e}", flush=True)
                # Predictive Followups auto-generieren (stale/incomplete -> Owe)
                n_pred = 0
                try:
                    n_pred = auto_generate_predictive_followups()
                    if n_pred:
                        print(f"[proactive] {n_pred} predictive followups erstellt", flush=True)
                except Exception as e:
                    print(f"[proactive] pred-followup err: {e}", flush=True)
                # Self-Calibration: justiere Auto-Schwellen anhand User-Regret-Rate
                try:
                    cal = calibrate_thresholds()
                    if cal["adjusted"]:
                        print(f"[proactive] calibrated: {cal['adjusted']}", flush=True)
                except Exception as e:
                    print(f"[proactive] calibrate err: {e}", flush=True)
                # Episodische Konsolidierung: cluster flag_moments+journal zu Top-5
                try:
                    n_cons = await consolidate_episodic_memory(window_days=7)
                    if n_cons:
                        print(f"[proactive] {n_cons} Konsolidate erstellt", flush=True)
                except Exception as e:
                    print(f"[proactive] consolidate err: {e}", flush=True)
                # Reflective Self-Improvement: Murdock liest seine letzten Antworten
                # gegen Lockes Reaktion, generiert Self-Lessons via murdock_learn().
                try:
                    n_self = await reflective_self_review(window_days=7)
                    if n_self:
                        print(f"[proactive] {n_self} Self-Lessons gelernt", flush=True)
                except Exception as e:
                    print(f"[proactive] self-review err: {e}", flush=True)
                op_hint = f" Du hast den One-Pager unter Murdock Development/Week-Plan/ frisch gespeichert." if op_path else ""
                pred_hint = f" Ich hab dir {n_pred} Punkte automatisch in die Owe-Liste geschrieben — frag mich wenn was nicht mehr aktuell ist." if n_pred else ""
                seed = (
                    f"Es ist Sonntag 22 Uhr — WOCHEN-REFLEXION (nicht Tagesabschluss). "
                    f"Hier ist was {USER_NAME} diese Woche bewegt hat:\n\n{week_summary}\n\n"
                    f"Schreib ihm einen warmen, ehrlichen Wochenrueckblick: 1 Satz was hervorgesticht "
                    f"hat (positiv ODER kritisch — keine Watte), 1 Satz was er fuer naechste Woche "
                    f"mitnehmen sollte. Markiere das Wort 'Wochenrueckblick' einmal damit ich erkenne "
                    f"dass es automatisch war. Maximal 3 Saetze gesamt.{mood_hint}{op_hint}{pred_hint}"
                )
            else:
                seed = (
                    f"Es ist 22 Uhr — Tagesabschluss. Frag {USER_NAME} kurz und warm, was heute haengen geblieben ist "
                    f"oder was er morgen mitnehmen will. 1-2 Saetze, dein Stil. Markiere das Wort 'Tagesabschluss' "
                    f"einmal in deiner Antwort, damit ich erkenne dass es ein automatischer Anstoss war.{mood_hint}"
                )
            resp = await ai.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=200,
                system=get_system_blocks(),
                messages=[{"role": "user", "content": seed}],
            )
            _log_usage("proactive", resp.usage)
            text = resp.content[0].text.strip()
            text, _ = extract_action(text)
            text = await validate_voice(text)
            audio = await synthesize_speech(text)
            append_to_conversation("user_local", "assistant", text)
            await broadcast({
                "type": "response",
                "text": text,
                "audio": base64.b64encode(audio).decode("utf-8") if audio else "",
                "audio_format": tts_audio_format(),
            })
            print(f"  [proactive] Tagesabschluss fired", flush=True)

            # Daily-Note-Augmentation: appende Highlights des Tages an die
            # Obsidian-Daily-Note. Quelle: flagged_moments + JOURNAL-actions heute.
            try:
                rel = _daily_note_evening_append()
                if rel:
                    print(f"  [proactive] daily-note augmented: {rel}", flush=True)
            except Exception as e:
                print(f"  [proactive] daily-note err: {e}", flush=True)
        except Exception as e:
            print(f"  [proactive] err: {e}", flush=True)


def _daily_note_evening_append() -> str:
    """Aggregiert flagged_moments + JOURNAL-actions seit Mitternacht zu einem
    Highlight-Block und appendet ihn an die heutige Daily-Note."""
    midnight = int(time.mktime(time.strptime(time.strftime("%Y-%m-%d"), "%Y-%m-%d")))
    try:
        with _db_lock:
            fm = _db.execute(
                "SELECT ts, source, summary, topic, intensity FROM flagged_moments "
                "WHERE ts >= ? AND source != 'consolidated' "
                "ORDER BY intensity DESC, ts DESC LIMIT 8",
                (midnight,),
            ).fetchall()
            jo = _db.execute(
                "SELECT ts, payload FROM action_log "
                "WHERE action_type='JOURNAL' AND ts >= ? ORDER BY ts DESC LIMIT 6",
                (midnight,),
            ).fetchall()
            mo = _db.execute(
                "SELECT ts, payload FROM action_log "
                "WHERE action_type='MOOD_LOG' AND ts >= ? ORDER BY ts DESC LIMIT 3",
                (midnight,),
            ).fetchall()
    except Exception:
        fm, jo, mo = [], [], []
    if not fm and not jo and not mo:
        return ""
    lines = []
    if fm:
        lines.append("**Salient-Moments:**")
        for ts, src, summ, topic, intens in fm:
            t = time.strftime("%H:%M", time.localtime(ts))
            tag = f" #{topic}" if topic else ""
            lines.append(f"- [{t}] ({src} {intens}/10){tag} {summ[:160]}")
    if jo:
        lines.append("\n**Journal:**")
        for ts, p in jo:
            t = time.strftime("%H:%M", time.localtime(ts))
            lines.append(f"- [{t}] {(p or '')[:200]}")
    if mo:
        lines.append("\n**Mood:**")
        for ts, p in mo:
            t = time.strftime("%H:%M", time.localtime(ts))
            lines.append(f"- [{t}] {(p or '')[:160]}")
    block = "\n".join(lines)
    return vault_append_to_daily(block, header="Murdock — Tagesabschluss")


# === Stream-Brain Loop ===
async def _stream_brain_loop():
    """Tickt alle STREAM_BRAIN_INTERVAL Sekunden waehrend Stream-Brain aktiv ist.
    Pruefen: gibt es Chat-Aktivitaet? Wie ist die Mood? Hat User lange nichts
    gesagt? Wenn Bedingung passt: Haiku formuliert einen kurzen Murdock-Style-Nudge,
    Murdock spricht ihn aus. Cooldown verhindert Spam."""
    while True:
        try:
            await asyncio.sleep(STREAM_BRAIN_INTERVAL)
        except asyncio.CancelledError:
            return
        if not _stream_brain_active or _paused or not ws_clients:
            continue
        now = time.time()
        if now - _stream_brain_last_nudge < STREAM_BRAIN_COOLDOWN:
            continue
        # Sammle Kontext: letzte ~10 Chat-Messages + User-Stille-Dauer
        chat_lines = []
        if chat_recent:
            recent_window = now - 600  # 10 min
            for ts, user, txt in list(chat_recent)[-15:]:
                if ts >= recent_window:
                    chat_lines.append(f"{user}: {txt}")
        user_quiet_s = int(now - _last_user_speech_ts) if _last_user_speech_ts else 9999
        chat_active = len(chat_lines) >= 3
        user_long_quiet = user_quiet_s >= STREAM_BRAIN_QUIET_USER
        # Trigger: entweder Chat ist aktiv (gucken ob Mood-Nudge sinnvoll) oder
        # User ist lang still (Check-In). Sonst skip.
        if not chat_active and not user_long_quiet:
            continue
        try:
            chat_block = "\n".join(chat_lines[-10:]) if chat_lines else "(Chat leer)"
            quiet_hint = f"User redet seit {user_quiet_s//60} Min nichts." if user_long_quiet else ""
            prompt = (
                f"Du bist Murdock Dunkin im Stream-Modus. Schau auf den letzten Chat-Verlauf "
                f"und entscheide: gibt es einen GUTEN Grund {USER_NAME} JETZT proaktiv zu "
                f"nudgen? Beispiele fuer guten Grund: Chat klingt gelangweilt -> Umfrage-Vorschlag; "
                f"Chat fragt mehrmals dasselbe -> auf das Thema lenken; User redet lang nichts "
                f"obwohl Chat aktiv ist -> Check-In.\n\n"
                f"NIEMALS nudgen wenn nichts dringend ist — Stille ist besser als Spam.\n\n"
                f"Wenn KEIN Grund: antworte exakt mit dem Wort SKIP.\n"
                f"Wenn ja: 1 Satz, max 12 Worte, im Murdock-Stil. Kein Anrede-Wort wie Bro/Kumpel. "
                f"{MURDOCK_STYLE_GUARD}\n\n"
                f"=== Chat letzte 10 Min ===\n{chat_block}\n\n{quiet_hint}".strip()
            )
            resp = await ai.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=80,
                messages=[{"role": "user", "content": prompt}],
            )
            text = resp.content[0].text.strip()
            if not text or text.upper().startswith("SKIP"):
                continue
            # Sicherheitsfilter: zu lang -> ueberspringen (Murdock soll knapp bleiben)
            if len(text) > 200:
                print(f"  [stream-brain] response too long, skipping: {text[:80]}", flush=True)
                continue
            text = await validate_voice(text)
            audio = await synthesize_sentence(text)
            globals()["_stream_brain_last_nudge"] = now
            await broadcast({
                "type": "response",
                "text": text,
                "audio": base64.b64encode(audio).decode("utf-8") if audio else "",
                "audio_format": tts_audio_format(),
            })
            append_to_conversation("user_local", "assistant", text)
            print(f"  [stream-brain] nudge: {text[:80]}", flush=True)
        except Exception as e:
            print(f"  [stream-brain] tick err: {e}", flush=True)


def stream_brain_set(state: str) -> str:
    """Toggle handler. Returns the spoken confirmation. ON resettet die VOD-
    Highlight-Sammlung (neuer Session-Start). OFF triggert Highlight-Resuemee
    asynchron im Hintergrund falls die Session was zu erzaehlen hatte."""
    global _stream_brain_active, _stream_brain_last_nudge, _session_highlights, _session_started_ts
    s = (state or "").lower().strip()
    if s in ("on", "an", "ein", "start", "aktiv"):
        _stream_brain_active = True
        _stream_brain_last_nudge = 0.0
        _session_highlights = []
        _session_started_ts = time.time()
        return f"Stream-Brain ist an, {USER_ADDRESS}."
    if s in ("off", "aus", "stop", "inaktiv"):
        was_active = _stream_brain_active
        _stream_brain_active = False
        if was_active and _session_highlights and _main_loop is not None:
            asyncio.run_coroutine_threadsafe(
                _generate_vod_highlights_summary(reason="stream-end"),
                _main_loop,
            )
        return f"Stream-Brain aus, {USER_ADDRESS}."
    if s in ("status", "zustand", ""):
        n = len(_session_highlights)
        return f"Stream-Brain ist {'an' if _stream_brain_active else 'aus'} ({n} Highlights), {USER_ADDRESS}."
    return f"Status unbekannt — sag on, off oder status."


# === Screen Watch — alle N Sekunden Screenshot, nur sprechen wenn was Auffaelliges ===

_screen_watch_task: asyncio.Task | None = None
SCREEN_WATCH_INTERVAL_S = 60   # how often to capture
SCREEN_WATCH_DIFF_THRESHOLD = 0.06  # fraction of pixels that must change to trigger Vision


async def _screen_watch_loop():
    """Polls screenshots on an interval, gates on cheap pixel-diff before paying
    for a Vision call. Only broadcasts when Vision flags something noteworthy."""
    from PIL import ImageChops
    prev_img = None
    while True:
        try:
            await asyncio.sleep(SCREEN_WATCH_INTERVAL_S)
        except asyncio.CancelledError:
            return
        if not ws_clients or _paused:
            continue
        # Mitschauen heisst auch: wegschauen, wenn gerade ein Passwort- oder
        # Bankfenster vorne liegt. Kein Bild, kein Diff, kein Vision-Call.
        if pc_screen_guard():
            prev_img = None
            continue
        try:
            # Single-monitor capture is enough as a change-detector; we use the
            # primary monitor here. describe_screen() (full multi-monitor) only
            # runs after the diff gate trips.
            from PIL import ImageGrab
            cur = ImageGrab.grab()
            cur.thumbnail((640, 360))
            if prev_img is not None:
                diff = ImageChops.difference(prev_img, cur)
                bbox = diff.getbbox()
                if bbox is None:
                    continue
                # Cheap "fraction of pixels that changed" estimate via bbox area
                w, h = cur.size
                changed_frac = ((bbox[2] - bbox[0]) * (bbox[3] - bbox[1])) / float(w * h)
                if changed_frac < SCREEN_WATCH_DIFF_THRESHOLD:
                    prev_img = cur
                    continue
            prev_img = cur
            # Diff is meaningful — ask Vision if it's worth interrupting
            buf = io.BytesIO()
            cur.convert("RGB").save(buf, format="JPEG", quality=80)
            b64 = base64.b64encode(buf.getvalue()).decode("utf-8")
            resp = await ai.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=100,
                messages=[{"role": "user", "content": [
                    {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": b64}},
                    {"type": "text", "text": (
                        "Du beobachtest Lockes Bildschirm im Hintergrund. Antworte mit GENAU einem Wort: "
                        "'NICHTS' wenn nur normales Arbeiten zu sehen ist (Code, Browser-Surfen, normales App-Wechseln). "
                        "Sonst antworte mit einem KURZEN Satz (max 12 Worte) was Auffaelliges passiert ist: "
                        "Fehler-Dialog, Crash, neue DM/Chat-Frage die wartet, ungewoehnliche Warnung. "
                        "KEIN Smalltalk, KEIN 'ich sehe...', NUR der Befund."
                    )},
                ]}],
            )
            note = resp.content[0].text.strip()
            if note.upper().startswith("NICHTS") or len(note) < 8:
                continue
            note = await validate_voice(note)
            audio = await synthesize_speech(note)
            append_to_conversation("user_local", "assistant", f"[screen-watch] {note}")
            await broadcast({
                "type": "response",
                "text": note,
                "audio": base64.b64encode(audio).decode("utf-8") if audio else "",
                "audio_format": tts_audio_format(),
            })
            print(f"  [screen-watch] flagged: {note}", flush=True)
        except Exception as e:
            print(f"  [screen-watch] err: {e}", flush=True)


def execute_screen_watch(payload: str) -> str:
    """Subcommands: start | stop | status."""
    global _screen_watch_task
    cmd = (payload or "").strip().lower() or "start"
    if cmd == "start":
        if _screen_watch_task and not _screen_watch_task.done():
            return "Screen-Watch laeuft schon."
        _screen_watch_task = asyncio.create_task(_screen_watch_loop())
        return ""  # silent — Murdock acknowledged
    if cmd == "stop":
        if _screen_watch_task and not _screen_watch_task.done():
            _screen_watch_task.cancel()
        _screen_watch_task = None
        return ""
    if cmd == "status":
        running = bool(_screen_watch_task and not _screen_watch_task.done())
        return "Screen-Watch ist aktiv." if running else "Screen-Watch ist aus."
    return f"Screen-Watch-Subcommand '{cmd}' kenne ich nicht."


# === Pause / silence-mode hotwords ===
PAUSE_TRIGGERS = {"murdock pause", "murdock pausier", "murdock pausiere", "murdock stop", "murdock leise", "murdock stumm"}
RESUME_TRIGGERS = {"murdock weiter", "murdock continue", "murdock wieder da", "murdock unmute", "murdock zurueck", "murdock wach auf"}
_paused = False

# === Stream-Brain — proactiver Nudge-Loop fuer Twitch-Streams ===
# Ueberwacht Chat-Mood + Voice-Aktivitaet und gibt von sich aus Hinweise wenn
# der Stream gerade durchhaengt. Default off — opt-in per voice command.
STREAM_BRAIN_INTERVAL = 300       # Tick-Frequenz in Sekunden (5 min)
STREAM_BRAIN_COOLDOWN = 600       # Min. Sekunden zwischen Nudges (10 min)
STREAM_BRAIN_QUIET_USER = 1200    # User-Stille die einen Check-In rechtfertigt (20 min)
_stream_brain_active = False
_stream_brain_last_nudge = 0.0
_last_user_speech_ts = 0.0  # gefuettert in process_message bei jedem User-Input
_last_speech_ts_persisted = 0.0  # Drossel fuer den DB-Write des Timestamps
try:
    _restored_speech_ts = state_get("last_user_speech_ts")
    if _restored_speech_ts:
        _last_user_speech_ts = float(_restored_speech_ts)
        _last_speech_ts_persisted = _last_user_speech_ts
        print(f"[speech-ts] Idle-Baseline wiederhergestellt "
              f"({(time.time() - _last_user_speech_ts) / 60:.0f}min her)", flush=True)
except Exception:
    pass

# Auto-Clip-Trigger: erkennt Mood-Spikes im Chat (Lacher/Hype) und triggert
# Twitch-Clip + OBS-Replay automatisch. An wenn Stream-Brain an ist.
AUTO_CLIP_WINDOW_S = 30           # Zeitfenster fuer Spike-Detection
AUTO_CLIP_MIN_MESSAGES = 4        # Mindestanzahl Hype-Messages im Fenster
AUTO_CLIP_MIN_USERS = 3           # Mindestanzahl unique User
AUTO_CLIP_COOLDOWN_S = 120        # Mindestabstand zwischen Auto-Clips
_last_auto_clip_ts = 0.0

# VOD-Highlights: pro Stream-Session sammelt Murdock alle Highlight-Events
# (Auto-Clips, manuelle Clips, Chat-Mood-Spikes). Beim Stream-Ende generiert er
# daraus eine Top-N-Zusammenfassung in seinem Stil + speichert sie im Vault.
# Reset bei Stream-Brain ON (neuer Session-Start).
_session_highlights: list[dict] = []
_session_started_ts: float = 0.0

# Hype-Train: 3+ Subs/Subgifts in HYPE_TRAIN_WINDOW_S Sekunden triggert Nudge.
HYPE_TRAIN_WINDOW_S = 120
HYPE_TRAIN_MIN = 3
HYPE_TRAIN_COOLDOWN_S = 600
_recent_subs: "_deque[float]" = _deque(maxlen=20)
_last_hype_nudge_ts = 0.0

# Slow-Mode-Auto: bei mehr als SLOW_MODE_THRESHOLD Messages/Minute aktivieren,
# wenn rate wieder normal geworden, deaktivieren. Cooldown verhindert Flapping.
SLOW_MODE_THRESHOLD = 30          # msg/min
SLOW_MODE_DURATION_S = 30         # Sekunden Slow-Mode pro Aktivierung
SLOW_MODE_RECHECK_S = 60          # Pruef-Intervall
_slow_mode_active = False
_last_slow_mode_change = 0.0

# FAQ-Auto-Antwort: faq.json mapped Pattern -> Antwort. Cooldown pro Antwort
# verhindert dass dieselbe Frage in 1 Minute mehrfach gepostet wird.
FAQ_PATH = os.path.join(os.path.dirname(__file__), "faq.json")
_faq_last_fired: dict[str, float] = {}
FAQ_COOLDOWN_S = 120

# Auto-Tweet-Drafts: pro Auto-Clip wird ein Tweet-Draft an tweets-queue.json
# angehaengt, das User spaeter manuell posten kann (kein OAuth-Setup noetig).
TWEET_QUEUE_PATH = os.path.join(os.path.dirname(__file__), "tweets-queue.json")

# Voice-Persona: 'casual' (default) oder 'formal'. Per Sprache umstellbar.
# Modifiziert den Charakter-Block im Systemprompt minimal.
_voice_persona = "casual"
PERSONA_TEMPLATES = {
    "casual": "",  # Default-Charakter aus Systemprompt — nichts dazu
    "formal": (
        "\n\nPERSONA-OVERLAY (formell): aktuell formellere Sprache. Kein Slang, keine "
        "verspielte Frechheit. Trockener Witz bleibt erlaubt, aber gemessener. "
        "Hoeflichkeitsformen wo passend, weiterhin duzen."
    ),
}

# Conversation-Modes: setzen zusaetzliche Mode-Overlay-Anweisungen in den
# Systemprompt fuer 1+ Antworten. _active_mode wird per [ACTION:MODE] gesetzt;
# 'off' deaktiviert. Mode setzt Murdocks Verhalten temporaer um, ohne den
# Persona-Switch zu beeinflussen.
_active_mode: str | None = None
MODE_TEMPLATES: dict[str, str] = {
    "devil": (
        "\n\nMODE-OVERLAY (Devil's Advocate): nimm bewusst die GEGENTEILIGE Position zu "
        "dem ein, was {USER_NAME} gerade sagt. Argumentier ehrlich aus dieser Perspektive — "
        "nicht zynisch, sondern als waere es deine. Wenn er ein Argument bringt, suchst du "
        "drei Schwachstellen. Bleib trotzdem warm im Tonfall."
    ),
    "wasware": (
        "\n\nMODE-OVERLAY (Was-waere-wenn): jede {USER_NAME}-Aussage wird zur Hypothese — "
        "spinn sie weiter. Was waere dann passiert, was waeren die Folgen, was waere die "
        "naechste logische Frage. Konkret bleiben, keine Phantasie ohne Bezug."
    ),
    "eli5": (
        "\n\nMODE-OVERLAY (Erklaer wie 5): nimm das Konzept das {USER_NAME} fragt und "
        "erklaer es mit Beispielen aus dem Alltag wie zu einem 5-Jaehrigen. KEIN Fachjargon, "
        "kurze Saetze, eine konkrete Analogie. Du darfst trotzdem Charakter zeigen."
    ),
    "storytime": (
        "\n\nMODE-OVERLAY (Storytime): erzaehl eine kurze Geschichte (max 6 Saetze) basierend "
        "auf den Themen aus {USER_NAME}s Vault-Notizen. Beruhigender Tonfall, gerne mit "
        "Bildern. Eignet sich vor dem Schlafen."
    ),
    "memo": (
        "\n\nMODE-OVERLAY (Memo-Spiel): stell {USER_NAME} eine zufaellige Frage, die du aus "
        "seinem zweiten Gehirn (Vault-Notizen) ableiten kannst. Eine Frage pro Antwort. "
        "Gib ihm bei richtiger Antwort Bestaetigung, bei falscher die Erinnerung."
    ),
    "lern": (
        "\n\nMODE-OVERLAY (Lernmodus): aktiv nachfragen um {USER_NAME} besser zu verstehen. "
        "Eine gezielte Frage pro Antwort, keine breiten Floskeln. Antwort von ihm "
        "bewerten + via [ACTION:JOURNAL] selbst notieren wenn relevant."
    ),
    "konflikt": (
        "\n\nMODE-OVERLAY (Konflikt-Vorbereitung): du spielst eine Person mit der {USER_NAME} "
        "ein schwieriges Gespraech ueben moechte. Bleibe in der Rolle, nicht zu weich, "
        "stell unbequeme Rueckfragen. Wenn er 'aus der Rolle' sagt, fall raus + gib Feedback."
    ),
    "self-audit": (
        "\n\nMODE-OVERLAY (Self-Audit): {USER_NAME} fragt nach Bilanz/Coaching. Ziehe aus "
        "DEIN ZWEITES GEHIRN + der Konversations-History eine ehrliche Einschaetzung. "
        "3 Saetze: was lief gut, was klemmt, ein konkreter naechster Schritt. KEINE Watte."
    ),
    "consistency": (
        "\n\nMODE-OVERLAY (Konsistenz-Check): vergleiche dein Verhalten in den letzten "
        "Antworten mit dem Notizfile 'Ueber Mich Gelernt.md' im zweiten Gehirn. "
        "Wenn du etwas gesagt hast was im Widerspruch dazu steht, sag es offen + korrigiere dich."
    ),
}

# CBT-Reflexions-Modus: state-machine fuer geleitete Selbst-Reflexion.
# Schritte: situation → automatic_thought → emotion → evidence_for → evidence_against →
# balanced_thought → action. Beim "Murdock CBT" startet ein neuer Flow,
# pro User-Input wird der naechste Schritt erfragt; "fertig" speichert in Vault.
_cbt_state: dict | None = None  # {step: str, started_ts: int, answers: dict}
CBT_STEPS = [
    ("situation", "Was war die Situation, in der das auftrat?"),
    ("thought", "Welcher automatische Gedanke kam auf?"),
    ("emotion", "Welches Gefuehl, von 1 bis 10?"),
    ("evidence_for", "Welche Hinweise sprechen FUER diesen Gedanken?"),
    ("evidence_against", "Welche Hinweise sprechen DAGEGEN?"),
    ("balanced", "Welcher ausgewogenere Gedanke fuehlt sich realistischer an?"),
    ("action", "Was ist EIN konkreter naechster Schritt?"),
]

# Auto-Shoutout-Cooldown — pro Raider max 1 Shoutout pro Stunde
_shoutout_last: dict[str, float] = {}
SHOUTOUT_COOLDOWN_S = 3600

# Twitch Helix API (fuer Title/Category-Auto-Setter). Braucht broadcaster-token
# mit channel:manage:broadcast scope. Falls nicht konfiguriert, bleibt feature off.
TWITCH_HELIX_TOKEN = config.get("twitch_helix_token", "").strip()
TWITCH_BROADCASTER_ID = config.get("twitch_broadcaster_id", "").strip()
TWITCH_CLIENT_ID_HEADER = config.get("twitch_client_id", "").strip()
# Einziger Custom Reward, auf den react_to_redemption reagiert (TTS-Vorlesen).
# Alle anderen Rewards (Sound-Alerts etc.) werden von der EventSub-Notification
# ignoriert, damit Murdock nicht auf jede guenstige Einloesung drueberquatscht.
TWITCH_TTS_REWARD_ID = config.get("twitch_tts_reward_id", "").strip()
# Hype/Laugh-Marker (case-insensitive Substring-Match auf chat-line). Gemischt
# Twitch-Emotes (KEKW, OMEGALUL, POG) + Klartext (lol, haha) + DE (krass, hammer).
_HYPE_MARKERS = (
    "kekw", "omegalul", "lulw", "pogchamp", "pogu", "pog ", " pog", "lol", "lmao",
    "rofl", "haha", "jajaja", "kek", "krass", "hammer", "🤣", "😂", "💀",
)


def check_pause_hotword(text: str) -> str | None:
    """Returns 'pause', 'resume', or None. Pure phrase match (lowercased, stripped)."""
    low = text.lower().strip().rstrip(".!?,")
    if low in PAUSE_TRIGGERS:
        return "pause"
    if low in RESUME_TRIGGERS:
        return "resume"
    return None


# Hard-wired Clip-Trigger: Wenn der User "Clip" sagt soll !clip GARANTIERT im
# Twitch-Chat landen — nicht abhaengig davon, ob der LLM den ACTION-Tag emittiert.
# Tolerant gegen Sprech-Varianten (Whisper-Transkripte): "Clip", "Klip", "Kliip",
# "Klipp", "Kliiip", "Clip!", "Cliiip" etc. — Stretched Vokale + c/k + p/pp/pps.
_CLIP_HOTWORD_RE = re.compile(r'^(c|k)l+i+(pp?s?)$', re.IGNORECASE)
_CLIP_THAT_HOTWORD_RE = re.compile(
    r'^(c|k)l+i+pp?(\s+(das|den|jetzt|sofort)){1,3}$|^schneid(\s+das)?(\s+raus)?$',
    re.IGNORECASE,
)


def check_clip_hotword(text: str) -> str | None:
    """Returns 'clip' (just !clip), 'clip_that' (!clip + OBS replay), or None."""
    low = text.lower().strip().rstrip(".!?,")
    if _CLIP_HOTWORD_RE.match(low):
        return "clip"
    if _CLIP_THAT_HOTWORD_RE.match(low):
        return "clip_that"
    return None


# ===========================================================================
# === PC-Steuerung ==========================================================
# ===========================================================================
# Murdock darf auf diesem Rechner alles, ausser Zugangsdaten und Bankdaten
# lesen. Die Sperre sitzt in pc_control.classify() und damit im Code, nicht
# im Prompt — er handelt inzwischen auch von sich aus, und ein Prompt laesst
# sich wegreden.
PC_STRICT = bool(config.get("pc_control_strict", False))
pc_control.STRICT_MODE = PC_STRICT
# Bremse: wie viele PC-Aktionen in wie vielen Sekunden. Per Sprache kommt
# niemand legitim auf mehr — die Zahl faengt den Fall ab, dass Murdock sich
# verhoert und in eine Schleife laeuft. Seit er Maus und Tastatur bedient,
# ist das kein theoretisches Risiko mehr.
PC_MAX_PER_WINDOW = int(config.get("pc_control_max_per_minute", 20))
PC_WINDOW_SECS = 60
PC_MAX_REPEATS = int(config.get("pc_control_max_repeats", 3))
_pc_recent: list = []        # [(ts, kind, payload)]
_pc_brake_until = 0.0        # bis wann die Bremse zieht
PC_REQUIRE_CONFIRM = bool(config.get("pc_control_require_confirm", True))
PC_ALLOW_DESTRUCTIVE = bool(config.get("pc_control_allow_destructive", False))
PC_ENABLED = bool(config.get("pc_control_enabled", True))
_pc_pending: dict = {}


def _pc_log(kind: str, payload: str, verdict: str, reason: str,
            code: int = 0, out: str = "") -> None:
    try:
        with _db_lock:
            _db.execute(
                "INSERT INTO pc_actions(ts, kind, payload, verdict, reason, "
                "exit_code, out_excerpt) VALUES(?,?,?,?,?,?,?)",
                (int(time.time()), kind, payload[:500], verdict, reason[:200],
                 int(code), (out or "")[:500]),
            )
    except Exception as e:
        print(f"[pc] log err: {e}", flush=True)


def _pc_brake(kind: str, payload: str) -> str | None:
    """Zieht die Notbremse bei zu vielen oder immer gleichen Aktionen.

    Returns None, wenn alles normal ist, sonst den Satz, den Murdock sagt.
    Nach dem Ausloesen bleibt sie 60 Sekunden zu, damit nicht sofort die
    naechste Schleife anlaeuft. Nur Locke selbst loest sie mit
    [ACTION:PC_BRAKE] frei."""
    global _pc_brake_until
    jetzt = time.time()
    if jetzt < _pc_brake_until:
        rest = int(_pc_brake_until - jetzt)
        return (f"Nein, ich habe gerade gebremst — noch {rest} Sekunden. "
                f"Wenn das Absicht war, sag es nochmal.")
    _pc_recent[:] = [x for x in _pc_recent if jetzt - x[0] < PC_WINDOW_SECS]
    if len(_pc_recent) >= PC_MAX_PER_WINDOW:
        _pc_brake_until = jetzt + PC_WINDOW_SECS
        _pc_log(kind, payload, "deny",
                f"Bremse: {len(_pc_recent)} Aktionen in {PC_WINDOW_SECS}s")
        return (f"Ich halte an — das waren {len(_pc_recent)} PC-Aktionen in "
                f"einer Minute. Da stimmt was nicht, das mache ich nicht "
                f"blind weiter.")
    gleich = sum(1 for _ts, k, p in _pc_recent if k == kind and p == payload)
    if gleich >= PC_MAX_REPEATS:
        _pc_brake_until = jetzt + PC_WINDOW_SECS
        _pc_log(kind, payload, "deny", f"Bremse: {gleich + 1}x dasselbe")
        return (f"Ich wiederhole mich — das waere das {gleich + 1}. Mal "
                f"dasselbe. Ich halte lieber an.")
    _pc_recent.append((jetzt, kind, payload))
    return None


def pc_brake_release() -> str:
    """Bremse von Hand loesen."""
    global _pc_brake_until
    war = _pc_brake_until > time.time()
    _pc_brake_until = 0.0
    _pc_recent.clear()
    return "Bremse geloest." if war else "Die Bremse war gar nicht zu."


def pc_brake_status() -> str:
    jetzt = time.time()
    aktiv = _pc_brake_until > jetzt
    letzte = len([x for x in _pc_recent if jetzt - x[0] < PC_WINDOW_SECS])
    return (f"Bremse: {'ZU, noch ' + str(int(_pc_brake_until - jetzt)) + 's' if aktiv else 'offen'}. "
            f"{letzte} Aktionen in den letzten {PC_WINDOW_SECS}s "
            f"(Grenze {PC_MAX_PER_WINDOW}, gleiche Aktion max {PC_MAX_REPEATS}x).")


def _pc_check(kind: str, payload: str) -> tuple[str, str]:
    verdict, reason = pc_control.classify(
        payload, require_confirm=PC_REQUIRE_CONFIRM,
        allow_destructive=PC_ALLOW_DESTRUCTIVE)
    if verdict != pc_control.ALLOW:
        print(f"[pc] {verdict}: {reason} — {payload[:80]}", flush=True)
    return verdict, reason


async def pc_run(payload: str, kind: str = "shell") -> str:
    gebremst = _pc_brake(kind, payload)
    if gebremst:
        return gebremst
    """Fuehrt einen PowerShell-Befehl aus, nach Pruefung durch die Sperre."""
    if not PC_ENABLED:
        return "PC-Steuerung ist in der config abgeschaltet."
    cmd = (payload or "").strip()
    if not cmd:
        return "Welchen Befehl?"
    verdict, reason = _pc_check(kind, cmd)
    if verdict == pc_control.DENY:
        _pc_log(kind, cmd, verdict, reason)
        return f"Mach ich nicht: {reason}."
    if verdict == pc_control.CONFIRM:
        _pc_pending.clear()
        _pc_pending.update({"cmd": cmd, "ts": time.time(), "reason": reason,
                            "kind": kind})
        _pc_log(kind, cmd, verdict, reason)
        return (f"Das {reason}. Soll ich? Bestaetige mit [ACTION:PC_OK], "
                f"dann fuehr ich genau das aus: {cmd[:160]}")
    res = await asyncio.get_running_loop().run_in_executor(
        None, pc_control.run_powershell, cmd, 60)
    _pc_log(kind, cmd, verdict, reason, res.get("code", 0), res.get("out", ""))
    return res.get("out", "(keine Ausgabe)")


async def pc_confirm() -> str:
    """Fuehrt den zuletzt zurueckgestellten Befehl aus."""
    pend = dict(_pc_pending)
    _pc_pending.clear()
    if not pend.get("cmd"):
        return "Da liegt nichts zur Bestaetigung."
    if time.time() - pend.get("ts", 0) > 300:
        return "Der Befehl ist zu alt, sag ihn nochmal."
    cmd = pend["cmd"]
    res = await asyncio.get_running_loop().run_in_executor(
        None, pc_control.run_powershell, cmd, 120)
    _pc_log(pend.get("kind", "shell"), cmd, "confirmed",
            pend.get("reason", ""), res.get("code", 0), res.get("out", ""))
    return res.get("out", "(keine Ausgabe)")


def pc_read(path: str) -> str:
    if not PC_ENABLED:
        return "PC-Steuerung ist in der config abgeschaltet."
    gebremst = _pc_brake("read", path)
    if gebremst:
        return gebremst
    p = (path or "").strip().strip('"')
    if not p:
        return "Welche Datei?"
    verdict, reason = _pc_check("read", p)
    if verdict == pc_control.DENY:
        _pc_log("read", p, verdict, reason)
        return f"Die Datei les ich nicht: {reason}."
    res = pc_control.read_text_file(p)
    _pc_log("read", p, verdict, reason, 0 if res["ok"] else 1, res["out"])
    return res["out"]


def pc_write(payload: str) -> str:
    if not PC_ENABLED:
        return "PC-Steuerung ist in der config abgeschaltet."
    gebremst = _pc_brake("write", payload[:60])
    if gebremst:
        return gebremst
    if "|" not in (payload or ""):
        return "Format: PC_WRITE <pfad> | <inhalt>"
    path, content = payload.split("|", 1)
    path, content = path.strip().strip('"'), content.strip()
    verdict, reason = _pc_check("write", path)
    if verdict == pc_control.DENY:
        _pc_log("write", path, verdict, reason)
        return f"Dahin schreib ich nicht: {reason}."
    res = pc_control.write_text_file(path, content)
    _pc_log("write", path, verdict, reason, 0 if res["ok"] else 1, res["out"])
    return res["out"]


def pc_app(name: str) -> str:
    if not PC_ENABLED:
        return "PC-Steuerung ist in der config abgeschaltet."
    gebremst = _pc_brake("app", name)
    if gebremst:
        return gebremst
    n = (name or "").strip()
    if not n:
        return "Welches Programm?"
    verdict, reason = _pc_check("app", n)
    if verdict == pc_control.DENY:
        _pc_log("app", n, verdict, reason)
        return f"Das starte ich nicht: {reason}."
    res = pc_control.start_application(n)
    _pc_log("app", n, verdict, reason, 0 if res["ok"] else 1, res["out"])
    return res["out"]


def _pc_desk(kind: str, payload: str, fn) -> str:
    """Fuehrt eine Desktop-Aktion aus und protokolliert sie wie jede andere
    PC-Aktion. Den Fenster-Waechter bringt pc_desktop selbst mit — hier wird
    nur sein Urteil ins Protokoll uebernommen."""
    if not PC_ENABLED:
        return "PC-Steuerung ist in der Config aus."
    gebremst = _pc_brake(kind, payload)
    if gebremst:
        return gebremst
    try:
        res = fn()
    except Exception as e:
        _pc_log(kind, payload, "deny", f"Fehler: {e}")
        return f"Ging nicht: {e}"
    verdict = "deny" if res.get("blocked") else ("allow" if res.get("ok") else "allow")
    _pc_log(kind, payload, verdict, res.get("out", "")[:120] if res.get("blocked") else "")
    return res.get("out", "(keine Rueckmeldung)")


def pc_window(payload: str) -> str:
    """PC_WINDOW: liste | aktiv | focus <titel> | min/max/restore/close <titel>"""
    teile = [x.strip() for x in (payload or "").split("|", 1)]
    befehl = teile[0] if teile else ""
    titel = teile[1] if len(teile) > 1 else ""
    if not titel and " " in befehl:
        # "focus obsidian" ohne Trennstrich ist der natuerlichere Satz.
        befehl, titel = befehl.split(" ", 1)
    return _pc_desk("window", payload,
                    lambda: pc_desktop.window_action(befehl, titel.strip()))


def pc_type(payload: str) -> str:
    return _pc_desk("type", f"{len(payload or '')} Zeichen",
                    lambda: pc_desktop.type_text(payload))


def pc_key(payload: str) -> str:
    return _pc_desk("key", payload, lambda: pc_desktop.press_keys(payload))


def pc_click(payload: str) -> str:
    """PC_CLICK: [links|rechts|mitte|doppel] [x y]"""
    teile = (payload or "links").split()
    taste, x, y = "left", None, None
    zahlen = [t for t in teile if t.lstrip("-").isdigit()]
    woerter = [t for t in teile if not t.lstrip("-").isdigit()]
    if woerter:
        taste = woerter[0]
    if len(zahlen) >= 2:
        x, y = int(zahlen[0]), int(zahlen[1])
    return _pc_desk("click", payload,
                    lambda: pc_desktop.click(taste, x, y))


def pc_scroll(payload: str) -> str:
    teile = (payload or "runter").split()
    richtung = teile[0] if teile else "runter"
    menge = next((int(t) for t in teile if t.isdigit()), 3)
    return _pc_desk("scroll", payload,
                    lambda: pc_desktop.scroll(richtung, menge))


def pc_volume(payload: str) -> str:
    return _pc_desk("volume", payload, lambda: pc_desktop.volume(payload))


def pc_media(payload: str) -> str:
    return _pc_desk("media", payload, lambda: pc_desktop.media(payload))


def pc_clip(payload: str) -> str:
    """PC_CLIP: lesen | schreiben <text>"""
    p = (payload or "lesen").strip()
    low = p.lower()
    if low in ("lesen", "read", "was ist drin", ""):
        return _pc_desk("clip_read", "lesen", pc_desktop.clipboard_read)
    for pre in ("schreiben", "write", "setzen"):
        if low.startswith(pre):
            text = p[len(pre):].lstrip(" :|")
            return _pc_desk("clip_write", f"{len(text)} Zeichen",
                            lambda: pc_desktop.clipboard_write(text))
    return _pc_desk("clip_write", f"{len(p)} Zeichen",
                    lambda: pc_desktop.clipboard_write(p))


_PC_POWER = {
    "lock": ("rundll32.exe user32.dll,LockWorkStation", "Gesperrt."),
    "sperren": ("rundll32.exe user32.dll,LockWorkStation", "Gesperrt."),
    "sleep": ("rundll32.exe powrprof.dll,SetSuspendState 0,1,0", "Schlafen gelegt."),
    "schlafen": ("rundll32.exe powrprof.dll,SetSuspendState 0,1,0", "Schlafen gelegt."),
    "standby": ("rundll32.exe powrprof.dll,SetSuspendState 0,1,0", "Schlafen gelegt."),
    "restart": ("shutdown /r /t 20", "Neustart in 20 Sekunden."),
    "neustart": ("shutdown /r /t 20", "Neustart in 20 Sekunden."),
    "shutdown": ("shutdown /s /t 20", "Faehrt in 20 Sekunden runter."),
    "herunterfahren": ("shutdown /s /t 20", "Faehrt in 20 Sekunden runter."),
    "aus": ("shutdown /s /t 20", "Faehrt in 20 Sekunden runter."),
    "abbrechen": ("shutdown /a", "Abgebrochen."),
    "stop": ("shutdown /a", "Abgebrochen."),
}


async def pc_power(payload: str) -> str:
    """PC_POWER: sperren | schlafen | neustart | herunterfahren | abbrechen.
    Laeuft bewusst ueber pc_run, damit Neustart und Herunterfahren durch
    dieselbe Rueckfrage gehen wie jeder andere Systemeingriff."""
    p = (payload or "").strip().lower()
    eintrag = _PC_POWER.get(p)
    if not eintrag:
        return ("Geht: sperren, schlafen, neustart, herunterfahren, "
                "abbrechen")
    cmd, _antwort = eintrag
    return await pc_run(cmd, kind="power")


def pc_elements(payload: str = "") -> str:
    """PC_ELEMENTS: welche Knoepfe und Felder hat das Fenster? Mit Titel
    ein bestimmtes, ohne das aktive."""
    def lauf():
        hwnd = None
        titel = (payload or "").strip()
        if titel:
            hwnd, _t = pc_desktop.find_window(titel)
            if not hwnd:
                return {"ok": False,
                        "out": f"Kein Fenster mit \"{titel}\" im Titel."}
        return pc_ui.elements(hwnd, limit=40)
    return _pc_desk("ui_list", payload or "(aktives Fenster)", lauf)


def pc_ui_click(payload: str) -> str:
    if not (payload or "").strip():
        return "Was soll ich anklicken?"
    return _pc_desk("ui_click", payload,
                    lambda: pc_ui.click_element(payload.strip()))


def pc_ui_read(payload: str = "") -> str:
    """Ohne Payload: was steht im Feld mit dem Cursor. Mit Payload: der
    Inhalt eines benannten Elements."""
    name = (payload or "").strip()
    if name:
        return _pc_desk("ui_read", name, lambda: pc_ui.read_element(name))
    return _pc_desk("ui_read", "(Fokus)", pc_ui.read_focused)


def pc_allow_window(payload: str = "") -> str:
    """PC_ALLOW_WINDOW: gibt ein Fenster fuer den strengen Modus frei.
    Ohne Payload das aktive Fenster."""
    titel = (payload or "").strip()
    if not titel:
        try:
            titel = pc_desktop.active_window()["title"]
        except Exception:
            titel = ""
    if not titel:
        return "Welches Fenster denn? Ich sehe gerade keins mit Titel."
    ergebnis = pc_control.allow_window(titel)
    _pc_log("allow_window", titel[:70],
            "allow" if ergebnis.startswith("Freigegeben") else "deny", "")
    return ergebnis


def pc_forget_window(payload: str) -> str:
    if not (payload or "").strip():
        return "Welche Freigabe soll weg?"
    ergebnis = pc_control.forget_window(payload)
    _pc_log("forget_window", payload[:70], "allow", "")
    return ergebnis


def pc_allowed_windows() -> str:
    liste = pc_control.allowed_windows()
    kopf = ("Strenger Modus ist AN — nur diese Fenster fasse ich an:"
            if PC_STRICT else
            "Strenger Modus ist aus, die Liste gilt gerade nicht. Freigegeben waeren:")
    if not liste:
        return kopf + "\n  (noch nichts freigegeben)"
    return kopf + "\n" + "\n".join(f"  - {e}" for e in liste)


def pc_screen_guard() -> str | None:
    """Vor jedem Blick auf den Schirm: liegt da gerade ein Passwort- oder
    Bankfenster vorne? Dann wird nicht geschaut. Gilt fuer SCREEN und fuer
    das Mitschauen im Hintergrund."""
    try:
        win = pc_desktop.active_window()
    except Exception:
        return None
    if win["verdict"] != pc_control.ALLOW:
        return win["reason"]
    return None


def pc_log_report(limit: int = 15) -> str:
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT ts, kind, payload, verdict, reason FROM pc_actions "
                "ORDER BY ts DESC LIMIT ?", (limit,)
            ).fetchall()
    except Exception as e:
        return f"DB-Fehler: {e}"
    if not rows:
        return "Noch nichts am PC gemacht."
    lines = [f"PC-Aktionen (letzte {len(rows)}):"]
    for ts, kind, payload, verdict, reason in rows:
        d = time.strftime("%d.%m. %H:%M", time.localtime(ts))
        mark = {"allow": "", "confirmed": " [bestaetigt]",
                "confirm": " [nachgefragt]", "deny": " [ABGELEHNT]"}.get(verdict, "")
        lines.append(f"  [{d}] {kind}{mark}: {payload[:70]}"
                     + (f" — {reason[:50]}" if verdict == "deny" else ""))
    return "\n".join(lines)


async def execute_action(action: dict) -> str:
    t = action["type"]
    p = action["payload"]
    log_action(t, p)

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
        grund = pc_screen_guard()
        if grund:
            _pc_log("screen", "Bildschirm ansehen", "deny", grund)
            return f"Da gucke ich nicht hin — {grund}."
        return await screen_capture.describe_screen(ai)

    elif t == "NEWS":
        result = await browser_tools.fetch_news()
        return result

    elif t == "UPDATE_STATE":
        # Persistent working-memory key/value. Format: "key=value" oder "key | value".
        sep = "=" if "=" in p else ("|" if "|" in p else "")
        if not sep:
            return "Format: UPDATE_STATE key=value"
        k, v = p.split(sep, 1)
        return state_set(k.strip(), v.strip())

    elif t == "CLEAR_STATE":
        return state_clear(p)

    elif t == "OWE":
        # Follow-up adden. Format: "frage" oder "frage | kontext".
        if "|" in p:
            q, ctx = p.split("|", 1)
            return followup_add(q.strip(), ctx.strip())
        return followup_add(p.strip())

    elif t == "RESOLVE_FOLLOWUP":
        return followup_resolve(p)

    elif t == "LEARN":
        if "|" in p:
            txt, conf_s = p.split("|", 1)
            try:
                conf = int(conf_s.strip())
            except Exception:
                conf = 5
            return murdock_learn(txt.strip(), conf)
        return murdock_learn(p.strip(), 5)

    elif t == "UNLEARN":
        return murdock_unlearn(p)

    elif t == "LESSON_COMPLIANCE":
        return lesson_compliance_report()

    elif t == "LAYER_CHECK":
        return layer_effectiveness_report()

    elif t == "STREAM_SYNC":
        n = await reconcile_stream_notes(days=90, max_new=10)
        return (f"{n} Stream-Notizen nachgetragen." if n
                else "Alle Sendungen haben schon eine Notiz.")

    elif t == "KALENDER":
        return refresh_calendar_cache()

    elif t == "UEBER_DICH":
        return await build_self_note()

    elif t == "WISSENSLUECKEN":
        arg = (p or "").strip().lower()
        if arg.startswith("schliess") or arg.startswith("recherchier"):
            n = await research_knowledge_gaps(max_topics=3)
            return f"{n} Luecken geschlossen.\n" + knowledge_gap_report()
        return knowledge_gap_report()

    elif t == "PORTRAET":
        return await build_locke_portrait()

    elif t == "WIDERSPRUECHE":
        n = await detect_vault_contradictions()
        rep = vault_contradiction_report()
        return (f"{n} neue gefunden.\n{rep}" if n else rep)

    elif t == "VAULT_STRUKTUR":
        loop = asyncio.get_running_loop()
        a = await loop.run_in_executor(None, normalize_vault_frontmatter)
        b = await loop.run_in_executor(None, build_time_scaffold)
        await loop.run_in_executor(None, vault_index_update, False, 500)
        return f"{a} | {b}"

    elif t == "RESEARCH":
        thema = (p or "").strip()
        if not thema:
            n = await refresh_research_notes(max_topics=3)
            return (f"{n} Themen der Watchlist aufgefrischt." if n
                    else "Alle Themen der Watchlist sind aktuell.")
        return await research_topic(thema)

    elif t == "ENTITY_NOTES":
        n = await build_entity_notes()
        return (f"{n} Entitaeten-Notizen aktualisiert." if n
                else "Keine Entitaet kam oft genug vor.")

    elif t == "AUTONOMY_LOG":
        try:
            n = int((p or "15").strip())
        except Exception:
            n = 15
        return autonomous_action_log(limit=max(1, min(n, 50)))

    elif t == "LESSON_EFFECT":
        return measure_lesson_effects()

    elif t == "OUTBOUND_STATUS":
        try:
            d = int((p or "7").strip())
        except Exception:
            d = 7
        return outbound_gate_report(days=max(1, min(d, 60)))

    elif t == "JUDGE_CHECK":
        res = calibrate_judge(window_days=180)
        if res.get("status") != "ok":
            return f"Kalibrierung: {res.get('status')} (n={res.get('n', 0)})"
        lines = [f"Judge-Kalibrierung ueber {res['n']} bewertete Antworten:",
                 f"  Korrelation mit Lockes Reaktion: {res['correlation']:+.3f}",
                 f"  Abstand engaged vs corrected: {res['separation']:+.2f}",
                 f"  Gewicht der Judge-Note kuenftig: {res['judge_weight']}",
                 f"  {res['verdict']}"]
        for cls, m in sorted(res["class_means"].items(),
                              key=lambda kv: -kv[1]["n"]):
            lines.append(f"  {cls}: n={m['n']}, helpful={m['helpful']}, "
                         f"tone={m['tone']}")
        return "\n".join(lines)

    elif t == "VAULT_ANSWER":
        n = await answer_vault_questions(max_questions=5)
        if not n:
            offen = find_vault_questions(5)
            return ("Keine offenen Frage-Callouts im Vault." if not offen
                    else f"{len(offen)} Frage(n) gefunden, aber nicht beantwortet "
                         f"(Budget oder Fehler).")
        return f"{n} Frage(n) direkt in der Notiz beantwortet."

    elif t == "VAULT_BRAIN":
        arg = (p or "").strip().lower()
        dry = arg.startswith("dry")
        if arg.startswith("themen") or arg.startswith("themes"):
            n = await mine_vault_themes()
            return f"{n} Lessons aus Vault-Themen gezogen."
        if arg.startswith("hub"):
            return build_vault_hubs(dry_run=dry)
        if arg.startswith("link") or arg.startswith("verlink"):
            return build_vault_links(dry_run=dry)
        return await vault_brain_run(dry_run=dry)

    elif t == "LESSONS_CONSOLIDATE":
        arg = (p or "").strip().lower()
        dry = arg.startswith("dry")
        sim = None
        try:
            rest = arg.replace("dry", "").replace("run", "").strip().replace(",", ".")
            if rest:
                sim = float(rest)
        except Exception:
            sim = None
        return consolidate_lessons(min_sim=sim, dry_run=dry)

    elif t == "ANALYZE_OUTCOMES":
        result = analyze_outcomes(action_type=(p or "").strip(), min_samples=3,
                                  window_days=30)
        if not result:
            return "Noch zu wenig Outcome-Daten."
        lines = ["Outcome-Stats (30d):"]
        for key, stats in sorted(result.items()):
            lines.append(f"- {key} [{stats['n_samples']} samples]: "
                         f"mood_avg={stats['mood_avg']} "
                         f"speech_avg={stats['speech_avg']} "
                         f"flag_avg={stats['flag_avg']}")
        return "\n".join(lines)

    elif t == "CONSOLIDATE_MEMORY":
        try:
            wd = int((p or "7").strip())
        except Exception:
            wd = 7
        wd = max(1, min(wd, 60))
        asyncio.create_task(consolidate_episodic_memory(window_days=wd))
        return f"Konsolidierung laeuft (window={wd}d)."

    elif t == "ADD_GOAL":
        return goal_add(p)

    elif t == "LIST_GOALS":
        return goal_list(include_paused=(p or "").strip().lower() in ("all", "alle"))

    elif t == "PAUSE_GOAL":
        return goal_pause(p, paused=True)

    elif t == "RESUME_GOAL":
        return goal_pause(p, paused=False)

    elif t == "REMOVE_GOAL":
        return goal_remove(p)

    elif t == "GOAL_SIGNAL":
        # Format: 'name | text' (default kind=progress) oder 'kind:conflict | name | text'
        kind = "progress"
        if (p or "").lower().startswith("kind:"):
            _, rest = p.split("|", 1) if "|" in p else (p, "")
            kind_part, _, rest = p.partition("|")
            kind = kind_part.split(":", 1)[1].strip()
            p = rest.strip()
        return goal_signal(p, kind=kind)

    elif t == "SELF_REVIEW":
        try:
            wd = int((p or "7").strip())
        except Exception:
            wd = 7
        asyncio.create_task(reflective_self_review(window_days=wd))
        asyncio.create_task(mine_critique_lessons(window_days=max(wd, 7)))
        return f"Self-Review + Judge-Kritik-Auswertung laufen (window={wd}d)."

    elif t == "VISION_TOGGLE":
        return continuous_vision_toggle(p)

    elif t == "CRITIQUE_REVIEW":
        try:
            limit = int((p or "20").strip())
        except Exception:
            limit = 20
        cr = recent_critique_summary(limit=limit, max_age_h=168)
        if cr["n"] == 0:
            return "Noch keine Judge-Critiques im Log."
        return (f"Letzte {cr['n']} Critiques (7d-Fenster):\n"
                f"  helpful:    {cr['helpful']:.2f}/5\n"
                f"  intrusive:  {cr['intrusive']:.2f}/5 (niedriger = besser)\n"
                f"  repetitive: {cr['repetitive']:.2f}/5 (niedriger = besser)\n"
                f"  tone:       {cr['tone']:.2f}/5")

    elif t == "COUNTERFACTUAL_REVIEW":
        # Manuell triggerbarer Replay-Sample, oder Liste der letzten Eintraege.
        if (p or "").strip().lower() in ("run", "now", "trigger"):
            n = await counterfactual_replay(n=5)
            return f"Counterfactual-Replay: {n} Pairs verarbeitet."
        try:
            with _db_lock:
                rows = _db.execute(
                    "SELECT ts_replay, user_text, alternative_reply, critique "
                    "FROM counterfactual_log ORDER BY ts_replay DESC LIMIT 8"
                ).fetchall()
        except Exception:
            rows = []
        if not rows:
            return "Counterfactual-Log leer. Mit 'COUNTERFACTUAL_REVIEW run' kannst du jetzt sofort 5 Pairs replayen."
        lines = ["Letzte 8 Counterfactual-Vorschlaege:"]
        for ts, ut, alt, crit in rows:
            d = time.strftime("%m-%d %H:%M", time.localtime(ts))
            lines.append(f"  [{d}] '{ut[:60]}' -> alt: '{alt[:100]}' ({crit[:60]})")
        return "\n".join(lines)

    elif t == "VAULT_SEARCH":
        # Semantic Vault-Suche. Liefert Top-3 als Plain-Text-Block.
        hits = vault_search_semantic(p, limit=5, min_sim=0.45)
        if not hits:
            return f"Keine semantisch passenden Notes im Vault zu '{p[:60]}'."
        lines = [f"Vault-Treffer fuer '{p[:60]}':"]
        for h in hits:
            lines.append(f"  - {h['title']} ({h['path']}, sim {h['similarity']}): {h['snippet'][:200]}")
        return "\n".join(lines)

    elif t == "VAULT_REINDEX":
        # Force-Reindex (z.B. nach Bulk-Import). Runs in executor.
        loop = asyncio.get_running_loop()
        force = (p or "").strip().lower() in ("force", "full", "all")
        stats = await loop.run_in_executor(None, vault_index_update, force, 1000)
        return (f"Vault-Reindex: scanned {stats['scanned']}, indexed {stats['indexed']}, "
                f"removed {stats['removed']}, skipped {stats['skipped']}.")

    elif t == "ATOMIC_NOTE":
        # Format: title | body | tags(opt,kommagetrennt) | links(opt,kommagetrennt)
        parts = [s.strip() for s in (p or "").split("|")]
        if len(parts) < 2 or not parts[0] or not parts[1]:
            return "Format: ATOMIC_NOTE title | body [| tag1,tag2 | link1,link2]"
        title, body = parts[0], parts[1]
        tags = [x.strip() for x in parts[2].split(",")] if len(parts) >= 3 and parts[2] else []
        links = [x.strip() for x in parts[3].split(",")] if len(parts) >= 4 and parts[3] else []
        rel = vault_create_atomic_note(title, body, tags=tags, links=links)
        return f"Atomic-Note angelegt: {rel}" if rel else "Atomic-Note konnte nicht erstellt werden."

    elif t == "VAULT_WIKILINK":
        # Wikilink-Walk: [[topic]] + Backlinks anzeigen.
        gw = vault_wikilink_walk(p)
        if not gw:
            return f"Keine Note/Backlinks zu '{p[:60]}' im Vault."
        lines = [f"Wikilink-Walk fuer '{gw['topic']}':"]
        if gw["note"]:
            n = gw["note"]
            lines.append(f"  Note: {n['title']} ({n['path']})")
            lines.append(f"    Tags: {n['tags']}  Wikilinks: {n['wikilinks'][:200]}")
        if gw["backlinks"]:
            lines.append(f"  Backlinks ({len(gw['backlinks'])}):")
            for b in gw["backlinks"]:
                lines.append(f"    - {b['title']} ({b['path']}): {b['snippet'][:120]}")
        return "\n".join(lines)

    elif t == "ARCHIVE_REVIEW":
        # Liste der letzten 10 archivierten Memories.
        try:
            with _db_lock:
                rows = _db.execute(
                    "SELECT id, ts_archived, kind, summary FROM archived_memory "
                    "WHERE restored_at=0 ORDER BY ts_archived DESC LIMIT 12"
                ).fetchall()
        except Exception:
            rows = []
        if not rows:
            return "Archiv ist leer — nichts wurde bisher archiviert."
        lines = [f"Letzte {len(rows)} archivierte Memories (restorebar mit RESTORE_MEMORY <id>):"]
        for aid, ats, kind, summ in rows:
            d = time.strftime("%m-%d", time.localtime(ats))
            lines.append(f"  [{aid}] ({kind}, {d}) {summ[:140]}")
        return "\n".join(lines)

    elif t == "ARCHIVE_NOW":
        # Manueller Sweep — fuer Locke wenn er sofort entlasten will.
        try:
            wd = int((p or "").strip()) if p else int(tunable_get("decay_window_days", 90))
        except Exception:
            wd = int(tunable_get("decay_window_days", 90))
        stats = archive_stale_memory(window_days=wd, max_per_run=200)
        return (f"Archive-Sweep (window={wd}d): moments={stats['moments']}, "
                f"state={stats['state']}, lessons={stats['lessons']}.")

    elif t == "RESTORE_MEMORY":
        try:
            aid = int((p or "").strip())
        except Exception:
            return "Format: RESTORE_MEMORY <id>  (id aus ARCHIVE_REVIEW)"
        return restore_archived_memory(aid)

    elif t == "CONTRADICTIONS_CHECK":
        # Manuell triggern. Schreibt direkt in lesson_contradictions.
        n = await detect_lesson_contradictions(max_pairs=20)
        return f"Contradiction-Check: {n} neue Widersprueche gefunden. ACTION:CONTRADICTIONS_LIST zum Sehen."

    elif t == "CONTRADICTIONS_LIST":
        try:
            with _db_lock:
                rows = _db.execute(
                    "SELECT id, ts, lesson_a, lesson_b, similarity, contradiction_summary "
                    "FROM lesson_contradictions WHERE status='open' ORDER BY ts DESC LIMIT 10"
                ).fetchall()
        except Exception:
            rows = []
        if not rows:
            return "Keine offenen Widersprueche."
        lines = [f"{len(rows)} offene Widersprueche (resolve mit RESOLVE_CONTRADICTION <id> a|b|both|dismiss):"]
        for cid, ts, a, b, sim, summ in rows:
            d = time.strftime("%m-%d", time.localtime(ts))
            lines.append(f"  [{cid}] ({d}, sim {sim}) {summ[:100]}")
            lines.append(f"    A: {a[:120]}")
            lines.append(f"    B: {b[:120]}")
        return "\n".join(lines)

    elif t == "RESOLVE_CONTRADICTION":
        # Format: <id> a|b|both|dismiss [| note]
        parts = [x.strip() for x in (p or "").split("|")]
        if len(parts) < 1:
            return "Format: RESOLVE_CONTRADICTION <id> <a|b|both|dismiss> [| note]"
        head = parts[0].split()
        if len(head) < 2:
            return "Format: RESOLVE_CONTRADICTION <id> <a|b|both|dismiss> [| note]"
        try:
            cid = int(head[0])
        except Exception:
            return f"Ungueltige ID '{head[0]}'"
        choice = head[1].lower()
        if choice not in ("a", "b", "both", "dismiss"):
            return f"Ungueltige Wahl '{choice}' (a|b|both|dismiss)"
        note = parts[1] if len(parts) >= 2 else ""
        return resolve_contradiction(cid, choice, note)

    elif t == "COST_REVIEW":
        # Daily Cost-Summary + Layer-Breakdown.
        try:
            wh = int((p or "24").strip())
        except Exception:
            wh = 24
        cs = cost_summary(window_h=wh)
        if cs["n_calls"] == 0:
            return f"Letzte {wh}h: keine API-Calls protokolliert."
        budget = tunable_get("cost_daily_budget_usd", 5.0)
        pct = (cs['total_usd'] / budget * 100) if budget > 0 else 0
        lines = [
            f"API-Costs letzte {wh}h: ${cs['total_usd']:.4f} bei {cs['n_calls']} Calls "
            f"(Daily-Budget {budget:.2f}USD, {pct:.1f}%)"
        ]
        for r in cs["by_layer"][:8]:
            lines.append(
                f"  {r['layer']:25s}  ${r['usd']:.4f}  ({r['calls']} Calls, "
                f"in {r['input']} out {r['output']} cache_r {r['cache_read']})"
            )
        return "\n".join(lines)

    elif t == "PATTERN_LIST":
        pats = list_pattern_suggestions(status="open", limit=8)
        if not pats:
            return "Keine offenen Pattern-Beobachtungen. Mining laeuft stuendlich."
        lines = ["Offene Pattern-Vorschlaege (accept/dismiss via PATTERN_ACCEPT|PATTERN_DISMISS <id>):"]
        for p in pats:
            d = time.strftime("%m-%d %H:%M", time.localtime(p["ts"]))
            lines.append(f"  [{p['id']}] ({p['pattern_type']}, score {p['score']}, {d}) {p['summary']}")
        return "\n".join(lines)

    elif t == "PATTERN_ACCEPT":
        # Format: <id> [| skip_skill] — by default generiert auto-skill bei
        # temporal/sequence patterns
        parts = [s.strip() for s in (p or "").split("|")]
        try:
            pid = int(parts[0].strip())
        except Exception:
            return "Format: PATTERN_ACCEPT <id> [| skip_skill]"
        skip_skill = len(parts) > 1 and parts[1].lower() in ("skip_skill", "skip", "no_skill")
        status = pattern_set_status(pid, "accepted")
        if not skip_skill:
            skill_msg = generate_skill_from_pattern(pid)
            return f"{status}\nAuto-Skill: {skill_msg}"
        return status

    elif t == "PATTERN_DISMISS":
        try:
            pid = int((p or "").strip())
        except Exception:
            return "Format: PATTERN_DISMISS <id>"
        return pattern_set_status(pid, "dismissed")

    elif t == "MINE_PATTERNS":
        try:
            wd = int((p or "21").strip())
        except Exception:
            wd = 21
        n = await asyncio.get_running_loop().run_in_executor(None, mine_patterns, wd)
        return f"Pattern-Mining: {n} neue Beobachtungen (window={wd}d)."

    elif t == "EXPERIMENT_STATUS":
        exp = experiment_active()
        if not exp:
            return "Kein laufendes Self-Experiment."
        return (f"Experiment #{exp['id']}: testet '{exp['param_name']}' fuer Kategorie "
                f"'{exp['category']}'. Variant A={exp['variant_a']} (n={exp['n_a']}, "
                f"score {exp['score_a']:.2f}), B={exp['variant_b']} (n={exp['n_b']}, "
                f"score {exp['score_b']:.2f}). Abschluss bei je 10 Samples.")

    elif t == "EXPERIMENT_HISTORY":
        try:
            with _db_lock:
                rows = _db.execute(
                    "SELECT id, started_at, ended_at, category, param_name, winner, "
                    "summary FROM experiments WHERE status='done' "
                    "ORDER BY ended_at DESC LIMIT 8"
                ).fetchall()
        except Exception:
            rows = []
        if not rows:
            return "Noch keine abgeschlossenen Experimente."
        lines = ["Abgeschlossene Self-Experiments:"]
        for eid, sa, ea, cat, pname, win, summ in rows:
            d = time.strftime("%m-%d", time.localtime(ea))
            lines.append(f"  [{eid}] {d} {cat}/{pname} -> {win}: {summ[:150]}")
        return "\n".join(lines)

    elif t == "EXPERIMENT_STOP":
        # Bricht aktuelles Experiment ab.
        exp = experiment_active()
        if not exp:
            return "Kein laufendes Experiment zu stoppen."
        try:
            with _db_lock:
                _db.execute(
                    "UPDATE experiments SET status='aborted', ended_at=? WHERE id=?",
                    (int(time.time()), exp["id"]),
                )
            return f"Experiment #{exp['id']} ({exp['category']}/{exp['param_name']}) gestoppt."
        except Exception as e:
            return f"Stop err: {e}"

    elif t == "CAUSAL_LINKS":
        target = (p or "").strip()
        try:
            if target:
                rows = causal_top_consequents(target, limit=10, min_prob=0.30)
                if not rows:
                    return f"Keine kausalen Links fuer Antecedent '{target}'."
                lines = [f"Was folgt nach '{target}' (window 120min):"]
                for r in rows:
                    lines.append(f"  -> {r['consequent']}: p={r['probability']} ({r['n_obs']}/{r['n_total']})")
                return "\n".join(lines)
            else:
                with _db_lock:
                    rows = _db.execute(
                        "SELECT antecedent, consequent, probability, n_observations, n_total "
                        "FROM causal_links ORDER BY probability DESC LIMIT 12"
                    ).fetchall()
                if not rows:
                    return "Noch keine kausalen Links — Mining laeuft taeglich 02:30 ueber 30d Daten."
                lines = ["Top kausale Links (alle):"]
                for a, c, p, n, tot in rows:
                    lines.append(f"  {a} -> {c}: p={p:.2f} ({n}/{tot})")
                return "\n".join(lines)
        except Exception as e:
            return f"err: {e}"

    elif t == "MINE_CAUSAL":
        n = await asyncio.get_running_loop().run_in_executor(None, mine_causal_links, 30, 120)
        return f"Causal-Mining: {n} Links aktualisiert."

    elif t == "AGENDA_NOW":
        # Force-fire agenda (ignoriere idle-Check + already-today-Flag).
        agenda = build_daily_agenda()
        if not agenda:
            return "Aktuell keine substantielle Agenda-Items (keine Goals/Followups/Events)."
        return f"Heutige Agenda:\n{agenda}"

    elif t == "PROMOTE_ALT":
        # Format: <key> <alt_id>
        parts = (p or "").split()
        if len(parts) < 2:
            return "Format: PROMOTE_ALT <key> <alt_id>  (key aus ToM, id aus tom_alternatives)"
        try:
            return tom_promote_alternative(parts[0], int(parts[1]))
        except Exception as e:
            return f"err: {e}"

    elif t == "VAULT_CHANGES":
        # Zeigt unsurfaced changes der letzten 24h.
        try:
            with _db_lock:
                rows = _db.execute(
                    "SELECT id, ts_detected, path, change_kind, title, snippet "
                    "FROM vault_changes WHERE ts_detected >= ? "
                    "ORDER BY ts_detected DESC LIMIT 12",
                    (int(time.time()) - 86400,),
                ).fetchall()
        except Exception:
            rows = []
        if not rows:
            return "Keine manuellen Vault-Aenderungen in den letzten 24h."
        lines = [f"Manuelle Vault-Aenderungen letzte 24h:"]
        for cid, ts, path, kind, title, snippet in rows:
            d = time.strftime("%H:%M", time.localtime(ts))
            lines.append(f"  [{cid}] {d} {kind}: {title or path} — {(snippet or '')[:120]}")
        return "\n".join(lines)

    elif t == "META_GOALS_LIST":
        try:
            with _db_lock:
                rows = _db.execute(
                    "SELECT id, ts, proposed_name, description, target_metric, rationale, score "
                    "FROM goal_suggestions WHERE status='open' ORDER BY score DESC LIMIT 8"
                ).fetchall()
        except Exception:
            rows = []
        if not rows:
            return "Keine offenen Goal-Vorschlaege. Loop laeuft Sonntag 04:45 oder manuell via META_GOALS_GENERATE."
        lines = ["Offene Goal-Vorschlaege (accept via META_GOALS_ACCEPT <id>):"]
        for sid, ts, name, desc, tgt, rat, sc in rows:
            d = time.strftime("%m-%d", time.localtime(ts))
            lines.append(f"  [{sid}] ({sc:.1f}, {d}) {name}: {desc[:80]}")
            lines.append(f"    target: {tgt[:60]}  why: {rat[:120]}")
        return "\n".join(lines)

    elif t == "META_GOALS_GENERATE":
        n = await generate_meta_goal_suggestions()
        return f"Meta-Goal-Generator: {n} neue Vorschlaege."

    elif t == "META_GOALS_ACCEPT":
        try:
            sid = int((p or "").strip())
        except Exception:
            return "Format: META_GOALS_ACCEPT <id>"
        return accept_goal_suggestion(sid)

    elif t == "META_GOALS_DISMISS":
        try:
            sid = int((p or "").strip())
        except Exception:
            return "Format: META_GOALS_DISMISS <id>"
        try:
            with _db_lock:
                _db.execute(
                    "UPDATE goal_suggestions SET status='dismissed' WHERE id=? AND status='open'",
                    (sid,),
                )
            return f"Goal-Vorschlag {sid} dismissed."
        except Exception as e:
            return f"err: {e}"

    elif t == "IDENTITY_SNAPSHOT":
        force = (p or "").strip().lower() in ("force", "now")
        res = take_identity_snapshot(force=force)
        if res.get("status") != "ok":
            return f"Snapshot: {res.get('status', '?')} (n_events={res.get('n_events', 0)})"
        drift = compute_identity_drift()
        out = [f"Snapshot {res['month']}: {res['n_events']} events, sent {res['sent_balance']:+.2f}"]
        out.append(f"  Top-Topics: {', '.join(t for t, _ in res.get('top_topics', [])[:5])}")
        out.append(f"  Top-Keywords: {', '.join(k for k, _ in res.get('top_keywords', [])[:8])}")
        if drift:
            out.append(f"  Drift vs {drift['previous_month']}: "
                       f"sent_shift {drift['sentiment_shift']:+.2f}")
            if drift['new_keywords']:
                out.append(f"    Neu: {', '.join(drift['new_keywords'][:5])}")
            if drift['fallen_keywords']:
                out.append(f"    Gefallen: {', '.join(drift['fallen_keywords'][:5])}")
        return "\n".join(out)

    elif t == "INTERVENTIONS_REVIEW":
        try:
            with _db_lock:
                rows = _db.execute(
                    "SELECT ts, causal_basis, risk_score, intervention_text, outcome "
                    "FROM interventions_log ORDER BY ts DESC LIMIT 10"
                ).fetchall()
        except Exception:
            rows = []
        if not rows:
            return "Noch keine Pre-Regret-Interventionen. Loop tickt alle 10min."
        lines = ["Letzte Predictive-Avoidance-Interventionen:"]
        for ts, basis, score, txt, oc in rows:
            d = time.strftime("%m-%d %H:%M", time.localtime(ts))
            try:
                b = json.loads(basis)
                src = b.get("source", "?")
            except Exception:
                src = "?"
            lines.append(f"  [{d}] ({src}, prob {score:.2f}, {oc}) {txt[:120]}")
        return "\n".join(lines)

    elif t == "AGENT_RUNS_REVIEW":
        try:
            with _db_lock:
                rows = _db.execute(
                    "SELECT ts, n_steps, total_usd, tools_used, success, final_reply "
                    "FROM agent_run_log ORDER BY ts DESC LIMIT 8"
                ).fetchall()
        except Exception:
            rows = []
        if not rows:
            return "Noch keine Multi-Step-Agent-Runs."
        lines = ["Letzte Agent-Runs (Layer 31, Planner):"]
        for ts, steps, usd, tools, ok, reply in rows:
            d = time.strftime("%m-%d %H:%M", time.localtime(ts))
            status = "OK" if ok else "ABBRUCH"
            lines.append(f"  [{d}] {status} {steps}s, ${usd:.4f}, tools=[{tools[:80]}] -> {reply[:100]}")
        return "\n".join(lines)

    elif t == "OUTBOUND_REVIEW":
        # Zeige die letzten Outbound-Initiativen.
        try:
            with _db_lock:
                rows = _db.execute(
                    "SELECT ts, trigger_reason, utterance FROM outbound_initiatives "
                    "ORDER BY ts DESC LIMIT 10"
                ).fetchall()
        except Exception:
            rows = []
        if not rows:
            return "Murdock hat noch keine selbst-initiierte Sprech-Aktion gestartet."
        lines = ["Letzte Self-Initiative-Utterances:"]
        for ts, trig, utt in rows:
            d = time.strftime("%m-%d %H:%M", time.localtime(ts))
            lines.append(f"  [{d}] ({trig}) {utt[:140]}")
        return "\n".join(lines)

    elif t == "EXTERNAL_SIGNALS":
        sig = _external_signals_collect()
        parts = [f"Daypart: {sig['daypart']}"]
        if sig.get("cpu_pct") is not None:
            parts.append(f"CPU: {sig['cpu_pct']:.0f}%")
        if sig.get("ram_pct") is not None:
            parts.append(f"RAM: {sig['ram_pct']:.0f}%")
        if sig.get("vram_pct") is not None:
            parts.append(f"VRAM: {sig['vram_pct']:.0f}%")
        if sig.get("calendar_events_next_4h", 0) > 0:
            cn = sig["calendar_events_next_4h"]
            nm = sig.get("calendar_next_event_minutes")
            parts.append(f"Termine 4h: {cn}" + (f", naechster in {nm}min" if nm else ""))
        elif os.path.exists(os.path.join(os.path.dirname(__file__), "calendar_cache.json")):
            parts.append("Kalender: keine Termine in 4h")
        else:
            parts.append("Kalender: kein Cache (calendar_cache.json)")
        if sig.get("minutes_since_last_msg") is not None:
            parts.append(f"Letzte User-Msg: vor {sig['minutes_since_last_msg']}min")
        return "Externe Signale: " + " | ".join(parts)

    elif t == "CURIOSITY_CHECK":
        items = curiosity_check(max_questions=5)
        if not items:
            return "Keine offenen Curiosity-Items — alles up-to-date."
        lines = ["Deine eigenen Wissens-Luecken (Priority desc):"]
        for it in items:
            lines.append(f"- [{it['kind']}, prio {it['priority']}] {it['question']}")
        return "\n".join(lines)

    elif t == "ADD_TRIGGER":
        return trigger_add(p)

    elif t == "LIST_TRIGGERS":
        return trigger_list()

    elif t == "SUGGEST_TRIGGERS":
        result = analyze_action_patterns()
        lines = []
        if result["patterns"]:
            lines.append("Pattern-Vorschlaege:")
            for p in result["patterns"]:
                lines.append(
                    f"- {p['action_type']} jeden {p['weekday']} ~{p['hour']:02d}h "
                    f"({p['count']}x in {p['spread_days']}d). Soll ich daraus einen Trigger bauen?"
                )
        if result["stale_state"]:
            lines.append("\nStale Merkzettel (>14d nicht aktualisiert):")
            for s in result["stale_state"]:
                lines.append(f"- '{s['key']}' = '{s['value']}' (vor {s['age_days']}d)")
        if result["incomplete"]:
            lines.append("\nUnfertige Themen (oft erwaehnt, kein Abschluss):")
            for i in result["incomplete"]:
                lines.append(f"- '{i['topic']}' ({i['mentions']}x)")
        if not lines:
            return "Keine klaren Patterns in den letzten 21 Tagen."
        return "\n".join(lines)

    elif t == "REMOVE_TRIGGER":
        return trigger_remove(p)

    elif t == "TOGGLE_TRIGGER":
        return trigger_toggle(p)

    elif t == "FLAG_MOMENT":
        # Format: "summary" oder "summary | intensity" oder "summary | intensity | topic"
        parts = [s.strip() for s in (p or "").split("|")]
        summary = parts[0] if parts else ""
        try:
            intensity = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 6
        except Exception:
            intensity = 6
        topic = parts[2] if len(parts) > 2 else ""
        mid = flag_moment("llm_flag", summary, intensity=intensity, topic=topic)
        return f"Geflaggt ({mid})." if mid else "Brauche eine Zusammenfassung."

    elif t == "RECALL_SALIENT":
        # Format: optional query, default leer = Top-N nach reiner Salience.
        moments = query_salient(query=p or "", limit=5)
        if not moments:
            return f"Keine hochrelevanten Momente gefunden, {USER_ADDRESS}."
        lines = []
        for m in moments:
            age = "heute" if m["age_days"] < 1 else f"vor {m['age_days']}d"
            lines.append(f"- [{m['source']}, {age}, score {m['score']}] {m['summary'][:200]}")
            try:
                mark_salient_recalled(m["id"])
            except Exception:
                pass
        return "Relevant:\n" + "\n".join(lines)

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

    elif t == "TASK":
        if add_task_sync(p):
            global TASKS_INFO
            TASKS_INFO = get_tasks_sync()
            print(f"  [task] hinzugefuegt: {p}", flush=True)
            return ""
        return f"Konnte Aufgabe nicht speichern."

    elif t == "JOURNAL":
        # Already handled in process_message via extract_all_actions to allow multiple per reply.
        return ""

    elif t == "VAULT_SEARCH":
        return search_vault(p)

    elif t == "NOTE_READ":
        content = read_vault_note(p)
        if content:
            return f"Notiz '{p}':\n\n{content}"
        return f"Notiz '{p}' nicht gefunden."

    elif t == "SKILL":
        name, _, ctx = p.partition("|")
        return await execute_skill(name.strip(), ctx)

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

    elif t == "VAULT_EDIT":
        # Format: relative/path.md | old_text >>> new_text
        path_part, _, rest = p.partition("|")
        if ">>>" not in rest:
            return "VAULT_EDIT braucht Format: pfad | alter Text >>> neuer Text"
        old_text, _, new_text = rest.partition(">>>")
        return edit_vault_note(path_part.strip(), old_text.strip(), new_text.strip())

    elif t == "OBS":
        return execute_obs(p)

    elif t == "NOTION_SEARCH":
        return execute_notion_search(p)

    elif t == "NOTION_APPEND":
        return execute_notion_append(p)

    elif t == "CALC":
        return safe_calc(p)

    elif t == "TIMER":
        return start_timer(p)

    elif t == "MOOD_LOG":
        if "|" in p:
            level, _, note = p.partition("|")
        else:
            level, note = p, ""
        return append_mood(level.strip(), note.strip())

    elif t == "TRANSCRIPT":
        return read_transcript(p)

    elif t == "MUSIC":
        return execute_music(p)

    elif t == "CLIP_LAST_N":
        _track_manual_clip("obs_replay")
        return obs_save_replay()

    elif t == "CLIP_TWITCH":
        _track_manual_clip("twitch_clip")
        return post_clip_command()

    elif t == "CHAT_MOOD":
        return await chat_mood_summary()

    elif t == "CHAT_QUESTION":
        return chat_pop_question()

    elif t == "PRONOUNCE":
        # Payload format: "<wort> | <phonetische_aussprache>"
        if "|" in p:
            w, ph = [s.strip() for s in p.split("|", 1)]
            return add_pronunciation(w, ph)
        return "Format: PRONOUNCE wort | aussprache"

    elif t == "RECALL":
        return recall_messages(p)

    elif t == "SCREEN_WATCH":
        return execute_screen_watch(p)

    elif t == "STREAM_BRAIN":
        return stream_brain_set(p)

    elif t == "ROUTINE":
        return await execute_routine(p)

    elif t == "REMINDER":
        return set_reminder(p)

    elif t == "VOD_HIGHLIGHTS":
        if not _session_highlights:
            return f"Keine Highlights in dieser Session, {USER_ADDRESS}."
        asyncio.create_task(_generate_vod_highlights_summary(reason="manual"))
        return ""  # silent — Resuemee wird async synthetisiert + broadcastet

    elif t == "WEEK_HIGHLIGHTS":
        try:
            days = int((p or "").strip()) if (p or "").strip().isdigit() else 7
        except Exception:
            days = 7
        days = max(1, min(days, 60))
        asyncio.create_task(_generate_week_highlights_summary(days=days, reason="manual"))
        return ""  # silent — async fetch + Haiku-Recap + Vault-Save

    elif t == "STATUS":
        return await get_self_status(p)

    elif t == "CREATE_SKILL":
        return create_skill(p)

    elif t == "GIT_DIFF":
        return await explain_git_diff(p)

    elif t == "GAME_HUD":
        return await read_game_hud(p)

    elif t == "MOOD_PATTERN":
        return analyze_mood_pattern()

    elif t == "PERSONA":
        return set_persona(p)

    elif t == "CBT":
        return cbt_step(p)

    elif t == "ROUTINE_SUGGEST":
        return suggest_routine_from_log()

    elif t == "SKILL_SUGGEST":
        return suggest_skill_from_log()

    elif t == "TWITCH_TITLE":
        return await set_twitch_title_category(p)

    elif t == "MODE":
        return set_mode(p)

    elif t == "LOG_INTO":
        return log_into(p)

    elif t == "VOD_DESCRIPTION":
        return await generate_vod_description()

    elif t == "PC":
        return await pc_run(p)

    elif t == "PC_OK":
        return await pc_confirm()

    elif t == "PC_READ":
        return pc_read(p)

    elif t == "PC_WRITE":
        return pc_write(p)

    elif t == "PC_APP":
        return pc_app(p)

    elif t == "PC_WINDOW":
        return pc_window(p)

    elif t == "PC_TYPE":
        return pc_type(p)

    elif t == "PC_KEY":
        return pc_key(p)

    elif t == "PC_CLICK":
        return pc_click(p)

    elif t == "PC_SCROLL":
        return pc_scroll(p)

    elif t == "PC_VOLUME":
        return pc_volume(p)

    elif t == "PC_MEDIA":
        return pc_media(p)

    elif t == "PC_CLIP":
        return pc_clip(p)

    elif t == "PC_POWER":
        return await pc_power(p)

    elif t == "PC_ELEMENTS":
        return pc_elements(p)

    elif t == "PC_UI_CLICK":
        return pc_ui_click(p)

    elif t == "PC_UI_READ":
        return pc_ui_read(p)

    elif t == "PC_ALLOW_WINDOW":
        return pc_allow_window(p)

    elif t == "PC_FORGET_WINDOW":
        return pc_forget_window(p)

    elif t == "PC_WINDOWS_OK":
        return pc_allowed_windows()

    elif t == "PC_BRAKE":
        if (p or "").strip().lower() in ("loesen", "lösen", "frei", "release", "weiter"):
            return pc_brake_release()
        return pc_brake_status()

    elif t == "PC_LOG":
        try:
            n = int((p or "15").strip())
        except Exception:
            n = 15
        return pc_log_report(limit=max(1, min(n, 50)))

    elif t == "CMD_BUILDER":
        return cmd_builder(p)

    elif t == "GAME_DETECT":
        return await detect_game()

    elif t == "STREAM_STATS":
        return await stream_stats_recap()

    elif t == "SUBATHON":
        return subathon_set(p)

    elif t == "CO_STREAM":
        return co_stream_set(p)

    elif t == "STREAK_HEATMAP":
        return generate_streak_heatmap(p)

    elif t == "TWEET_THREAD":
        return generate_tweet_thread()

    elif t == "STREAM_MARKER":
        return await create_stream_marker(p)

    elif t == "COMMERCIAL":
        return await run_commercial(p)

    elif t == "MOD_TIMEOUT":
        return await mod_timeout(p)

    elif t == "MOD_BAN":
        return await mod_ban(p)

    elif t == "MOD_UNBAN":
        return await mod_unban(p)

    elif t == "STREAM_SUMMARY":
        return await generate_stream_summary()

    elif t == "QUOTE":
        return quote_action(p)

    elif t == "LOYALTY":
        try:
            n = int(p.strip()) if p.strip() else 10
        except ValueError:
            n = 10
        return loyalty_top(n)

    elif t == "FOCUS_MODE":
        return focus_mode_set(p)

    elif t == "POLL":
        return await poll_create(p)

    elif t == "PREDICTION":
        return await prediction_create(p)

    elif t == "CLIP":
        url = await create_helix_clip("voice")
        return f"Clip erstellt: {url}" if url else "Clip fehlgeschlagen — siehe Log."

    elif t == "STREAM_TITLE":
        return await stream_title_set(p)

    elif t == "STREAM_GAME":
        return await stream_game_set(p)

    elif t == "SCHEDULE":
        return await schedule_add(p)

    elif t == "VIP_ADD":
        return await _vip_mod_action("vips", "add", p)

    elif t == "VIP_REMOVE":
        return await _vip_mod_action("vips", "remove", p)

    elif t == "MOD_ADD":
        return await _vip_mod_action("moderators", "add", p)

    elif t == "MOD_REMOVE":
        return await _vip_mod_action("moderators", "remove", p)

    elif t == "WHEEL":
        return wheel_pick(p)

    elif t == "REMEMBER_USER":
        return chat_user_remember(p)

    elif t == "RECALL_USER":
        return chat_user_recall(p)

    elif t == "FORGET_USER":
        return chat_user_forget(p)

    elif t == "CHATTER_SYNC":
        pp = (p or "").strip().lstrip("@")
        if not pp or pp.lower() == "all":
            return sync_all_chatters_to_vault()
        rel = sync_chatter_to_vault(pp)
        return f"@{pp.lower()} ins Vault gespiegelt: {rel}" if rel else f"Sync fuer @{pp} fehlgeschlagen (Vault/User pruefen)."

    elif t == "JOURNAL_NOTE":
        return journal_add(p)

    elif t == "JOURNAL_RECALL":
        return journal_recall(p)

    elif t == "SEARCH_KNOWLEDGE":
        return knowledge_search(p)

    elif t == "REINDEX_KNOWLEDGE":
        return knowledge_reindex(p)

    return ""


def set_mode(state: str) -> str:
    """Conversation-Mode-Switch. state = mode-name oder 'off'."""
    global _active_mode
    s = (state or "").lower().strip()
    if s in ("off", "aus", "stop", "exit", ""):
        _active_mode = None
        return f"Mode aus, {USER_ADDRESS}."
    if s not in MODE_TEMPLATES:
        opts = ", ".join(MODE_TEMPLATES.keys())
        return f"Mode '{s}' kenne ich nicht. Optionen: {opts}"
    _active_mode = s
    return f"Mode '{s}' aktiv, {USER_ADDRESS}."


def log_into(payload: str) -> str:
    """Generic-Tracker: 'category | text'. Schreibt in JSON-Datei trackers.json
    unter dem Kategorie-Key. Genutzt fuer Geld/Lese/Energy/Geschenk etc."""
    if "|" not in payload:
        return "Format: LOG_INTO category | text"
    cat, _, text = payload.partition("|")
    cat = cat.strip().lower()
    text = text.strip()
    if not cat or not text:
        return "Beide Teile noetig: kategorie | text"
    path = os.path.join(os.path.dirname(__file__), "trackers.json")
    try:
        data = {}
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        data.setdefault(cat, []).append({"ts": int(time.time()), "text": text})
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        return f"In {cat} eingetragen."
    except Exception as e:
        return f"Tracker-Write err: {e}"


async def generate_vod_description() -> str:
    """Erstellt VOD-Description-Text mit Timestamps fuer YouTube/Twitch Upload.
    Format: '0:00 Stream Start' + ein Eintrag pro Highlight ('15:30 Auto-Clip — ...')."""
    if not _session_highlights:
        return f"Keine Highlights — VOD-Description macht ohne nichts Sinn, {USER_ADDRESS}."
    started = _session_started_ts or time.time()
    lines = ["0:00 Stream Start"]
    for h in _session_highlights:
        offset = int(h["ts"] - started)
        if offset < 0:
            continue
        mm = offset // 60
        ss = offset % 60
        ts_str = f"{mm}:{ss:02d}"
        sample = " ".join(h.get("chat_sample", [])[:2])[:80]
        kind = "Auto-Clip" if h["type"] == "auto_clip" else "Clip"
        lines.append(f"{ts_str} {kind} — {sample}")
    body = "\n".join(lines)
    return f"VOD-Description:\n\n{body}"


def cmd_builder(payload: str) -> str:
    """Adds a new FAQ-Eintrag. Format: 'pattern | answer'. Pattern wird als
    case-insensitive Regex gegen jede Chat-Line gematcht."""
    if "|" not in payload:
        return "Format: CMD_BUILDER pattern | answer"
    pattern, _, answer = payload.partition("|")
    pattern, answer = pattern.strip(), answer.strip()
    if not pattern or not answer:
        return "Pattern und Answer beide noetig"
    try:
        re.compile(pattern, re.IGNORECASE)
    except re.error as e:
        return f"Pattern ist kein gueltiger Regex: {e}"
    try:
        existing = []
        if os.path.exists(FAQ_PATH):
            with open(FAQ_PATH, "r", encoding="utf-8") as f:
                existing = json.load(f)
        existing.append({"pattern": pattern, "answer": answer})
        with open(FAQ_PATH, "w", encoding="utf-8") as f:
            json.dump(existing, f, indent=2, ensure_ascii=False)
        return f"FAQ-Eintrag #{len(existing)} angelegt."
    except Exception as e:
        return f"FAQ-Save err: {e}"


async def detect_game() -> str:
    """Vision-Call auf Monitor 1: erkennt das aktuell laufende Spiel + schlaegt
    Twitch-Title vor. Cheap-Variante GAME_HUD mit anderem Sysprompt."""
    try:
        from screen_capture import capture_all_monitors
    except Exception as e:
        return f"Screen-Capture-Modul nicht verfuegbar: {e}"
    try:
        loop = asyncio.get_running_loop()
        monitors = await loop.run_in_executor(None, capture_all_monitors)
    except Exception as e:
        return f"Screenshot fehlgeschlagen: {e}"
    if not monitors:
        return "Keine Monitore erkannt."
    label = next(iter(monitors))
    img = monitors[label]
    sys_prompt = (
        "Du siehst einen Streamer-Bildschirm. Erkenne welches Spiel laeuft (Spielname). "
        "Wenn kein Spiel sichtbar, sag 'kein Spiel'. Schlage einen Twitch-Title-Vorschlag "
        "vor (max 80 Zeichen, deutsch, mit Charakter). Format: 'GAME: <name>\\nTITLE: <vorschlag>'."
    )
    try:
        resp = await ai.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=120,
            system=sys_prompt,
            messages=[{
                "role": "user",
                "content": [
                    {"type": "image", "source": {
                        "type": "base64", "media_type": "image/jpeg",
                        "data": base64.b64encode(img).decode("ascii"),
                    }},
                    {"type": "text", "text": "Analyse Game + Title-Vorschlag bitte."},
                ],
            }],
        )
        return resp.content[0].text.strip()
    except Exception as e:
        return f"Vision-Call err: {e}"


async def stream_stats_recap() -> str:
    """Twitch Helix /streams + /channels. Gibt Roh-Daten zurueck (avg viewers
    der letzten Stunde, follower-count, sub-count). Outer-Path Haiku-Summary."""
    if not (TWITCH_HELIX_TOKEN and TWITCH_BROADCASTER_ID and TWITCH_CLIENT_ID_HEADER):
        return "Stream-Stats brauchen twitch_helix_token, twitch_broadcaster_id, twitch_client_id in config.json."
    headers = {
        "Authorization": f"Bearer {TWITCH_HELIX_TOKEN}",
        "Client-Id": TWITCH_CLIENT_ID_HEADER,
    }
    parts = []
    try:
        # Aktueller Stream
        r = await http.get(
            f"https://api.twitch.tv/helix/streams?user_id={TWITCH_BROADCASTER_ID}",
            headers=headers, timeout=10,
        )
        d = r.json().get("data", [])
        if d:
            s = d[0]
            parts.append(f"Stream live: viewer_count={s.get('viewer_count', '?')}, game={s.get('game_name', '?')}")
        else:
            parts.append("Stream offline.")
        # Follower
        r = await http.get(
            f"https://api.twitch.tv/helix/channels/followers?broadcaster_id={TWITCH_BROADCASTER_ID}",
            headers=headers, timeout=10,
        )
        parts.append(f"Follower total: {r.json().get('total', '?')}")
        # Subs
        r = await http.get(
            f"https://api.twitch.tv/helix/subscriptions?broadcaster_id={TWITCH_BROADCASTER_ID}",
            headers=headers, timeout=10,
        )
        parts.append(f"Subs total: {r.json().get('total', '?')}")
    except Exception as e:
        parts.append(f"Helix err: {e}")
    return "\n".join(parts)


# Subathon-Mode: separater Modus mit eigenem Counter pro Sub-Type
_subathon_active = False
_subathon_counter = {"sub": 0, "resub": 0, "subgift": 0, "bits": 0}
_subathon_started_ts = 0.0


def subathon_set(state: str) -> str:
    """Subathon-Toggle. ON resetet Counter; OFF loggt Final-Stats in Vault."""
    global _subathon_active, _subathon_counter, _subathon_started_ts
    s = (state or "").lower().strip()
    if s in ("on", "an", "start"):
        _subathon_active = True
        _subathon_counter = {"sub": 0, "resub": 0, "subgift": 0, "bits": 0}
        _subathon_started_ts = time.time()
        return f"Subathon laeuft, {USER_ADDRESS}. Counter resettet."
    if s in ("off", "aus", "stop"):
        if not _subathon_active:
            return f"Subathon war nicht aktiv, {USER_ADDRESS}."
        _subathon_active = False
        c = _subathon_counter
        dur = (time.time() - _subathon_started_ts) / 60
        msg = f"Subathon-Ende, {USER_ADDRESS}. {dur:.0f} Min, Subs: {c['sub']}+{c['resub']} Resubs+{c['subgift']} Gifts, {c['bits']} Bits."
        try:
            append_journal("moments", f"Subathon-Bilanz {time.strftime('%Y-%m-%d')}: {msg}")
        except Exception:
            pass
        return msg
    if s in ("status", ""):
        c = _subathon_counter
        return f"Subathon {'an' if _subathon_active else 'aus'}: {c['sub']} Subs, {c['resub']} Resubs, {c['subgift']} Gifts, {c['bits']} Bits."
    return f"Subathon-Wert '{s}' — sag on, off oder status."


# Co-Stream-Awareness: liste anderer Streamer die aktuell mitstreamen.
# Per Sprache pflegbar. In chat_recent suchen wir Mentions dieser Namen.
_co_streamers: set[str] = set()


def co_stream_set(payload: str) -> str:
    """Verwaltet Co-Streamer-Liste. 'add NAME' / 'remove NAME' / 'list' / 'clear'."""
    p = (payload or "").strip()
    if not p:
        return f"Co-Streamers: {', '.join(_co_streamers) if _co_streamers else 'keine'}"
    parts = p.split(None, 1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""
    if cmd == "add" and arg:
        _co_streamers.add(arg.lower())
        return f"{arg} hinzugefuegt."
    if cmd in ("remove", "rm") and arg:
        _co_streamers.discard(arg.lower())
        return f"{arg} entfernt."
    if cmd == "clear":
        _co_streamers.clear()
        return "Co-Streamer-Liste geleert."
    if cmd == "list":
        return f"Co-Streamers: {', '.join(_co_streamers) if _co_streamers else 'keine'}"
    return "Format: CO_STREAM add|remove|list|clear [NAME]"


def generate_streak_heatmap(category: str) -> str:
    """Mermaid-Heatmap aus dem trackers.json fuer eine bestimmte Kategorie.
    Zeigt letzte 28 Tage als Mosaik. Output-Markdown direkt einfuegbar."""
    cat = (category or "").strip().lower() or "energy"
    path = os.path.join(os.path.dirname(__file__), "trackers.json")
    if not os.path.exists(path):
        return f"trackers.json existiert noch nicht — log erstmal was in '{cat}'."
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        return f"Tracker-Read err: {e}"
    entries = data.get(cat, [])
    if not entries:
        return f"Keine Eintraege in '{cat}'."
    # 28 Tage, Tag = 1 wenn mind. ein Eintrag
    today = time.strftime("%Y-%m-%d")
    today_ts = time.mktime(time.strptime(today, "%Y-%m-%d"))
    days = []
    for i in range(27, -1, -1):
        day_start = today_ts - i * 86400
        day_end = day_start + 86400
        n = sum(1 for e in entries if day_start <= e["ts"] < day_end)
        days.append(n)
    # Simpler ASCII-Heatmap (Markdown-codeblock); kein echtes Mermaid weil das
    # Streak-mosaic eh manuell rendert
    legend = [".", "▁", "▃", "▅", "█"]
    bars = "".join(legend[min(n, 4)] for n in days)
    return (
        f"Streak-Heatmap '{cat}' (letzte 28 Tage, links=alt -> rechts=heute):\n"
        f"`{bars}`\n"
        f"Total: {sum(days)} Eintraege, aktivste Tage: {sum(1 for n in days if n > 0)}/28"
    )


def generate_tweet_thread() -> str:
    """Erstellt Twitter-Thread aus Auto-Clip-Highlights (kein OAuth — Output an
    tweets-queue.json mit thread=True). User postet manuell."""
    if not _session_highlights:
        return "Keine Highlights — Thread macht ohne nichts Sinn."
    started = _session_started_ts or time.time()
    intro = f"Gestern Stream-Recap ({len(_session_highlights)} Top-Momente). 🧵"
    tweets = [intro]
    for i, h in enumerate(_session_highlights[:8], 1):
        offset = int(h["ts"] - started)
        mm = offset // 60
        sample = " ".join(h.get("chat_sample", [])[:2])[:140]
        tweets.append(f"{i}/ Min {mm}: {sample[:200]}")
    try:
        existing = []
        if os.path.exists(TWEET_QUEUE_PATH):
            with open(TWEET_QUEUE_PATH, "r", encoding="utf-8") as f:
                existing = json.load(f)
        existing.append({
            "ts": int(time.time()),
            "thread": True,
            "tweets": tweets,
            "source": "vod_recap",
        })
        with open(TWEET_QUEUE_PATH, "w", encoding="utf-8") as f:
            json.dump(existing, f, indent=2, ensure_ascii=False)
        return f"Thread-Draft mit {len(tweets)} Tweets in tweets-queue.json. Locke postet manuell."
    except Exception as e:
        return f"Thread-Save err: {e}"


# =============================================================================
# Erweiterungen: Stream-Marker, Commercial, Mod-Aktionen, Stream-Summary,
# Cross-Post Discord/Twitter, Loyalty-Streak, Quote-System, Fokus-Mode.
# Alle nutzen Helix wo noetig.
# =============================================================================

QUOTES_PATH = os.path.join(os.path.dirname(__file__), "quotes.json")
DISCORD_LIVE_WEBHOOK = config.get("discord_live_webhook", "").strip()
TWITCH_EVENTSUB_USER_TOKEN = config.get("twitch_eventsub_user_token", "").strip()
LONG_ABSENCE_DAYS = int(config.get("long_absence_days", 30))

_focus_mode_active = False
_stream_live_state = {"live": False, "started_ts": 0.0, "title": "", "game": ""}
_stream_attendance_session: set[str] = set()  # usernames tracked this stream

def _helix_headers() -> dict | None:
    if not (TWITCH_HELIX_TOKEN and TWITCH_BROADCASTER_ID and TWITCH_CLIENT_ID_HEADER):
        return None
    return {
        "Authorization": f"Bearer {TWITCH_HELIX_TOKEN}",
        "Client-Id": TWITCH_CLIENT_ID_HEADER,
        "Content-Type": "application/json",
    }


async def create_stream_marker(description: str) -> str:
    """Helix POST /streams/markers — bookmark in der laufenden VOD."""
    h = _helix_headers()
    if not h:
        return "Stream-Marker brauchen twitch_helix_token + broadcaster_id + client_id in config.json."
    body = {"user_id": TWITCH_BROADCASTER_ID, "description": (description or "")[:140]}
    try:
        r = await http.post("https://api.twitch.tv/helix/streams/markers", headers=h, json=body, timeout=10)
        if r.status_code == 200:
            return f"Marker gesetzt: {description!r}"
        return f"Marker fehlgeschlagen ({r.status_code}): {r.text[:200]}"
    except Exception as e:
        return f"Helix-Fehler: {e}"


async def run_commercial(payload: str) -> str:
    """Helix POST /channels/commercial — startet Twitch-Werbung. Dauer in Sekunden:
    30/60/90/120/150/180. Default 60. Braucht channel:edit:commercial scope."""
    h = _helix_headers()
    if not h:
        return "Commercial braucht twitch_helix_token + broadcaster_id + client_id in config.json."
    try:
        secs = int((payload or "").strip() or "60")
    except ValueError:
        secs = 60
    secs = max(30, min(180, (secs // 30) * 30))
    body = {"broadcaster_id": TWITCH_BROADCASTER_ID, "length": secs}
    try:
        r = await http.post("https://api.twitch.tv/helix/channels/commercial", headers=h, json=body, timeout=10)
        if r.status_code == 200:
            return f"Werbe-Pause {secs}s gestartet."
        return f"Commercial fehlgeschlagen ({r.status_code}): {r.text[:200]}"
    except Exception as e:
        return f"Helix-Fehler: {e}"


async def _resolve_user_id(username: str) -> str | None:
    """Twitch-User-Login -> User-ID via Helix /users."""
    h = _helix_headers()
    if not h:
        return None
    try:
        r = await http.get(f"https://api.twitch.tv/helix/users?login={username.lstrip('@').lower()}",
                           headers=h, timeout=8)
        d = r.json().get("data", [])
        return d[0]["id"] if d else None
    except Exception:
        return None


async def mod_timeout(payload: str) -> str:
    """Helix POST /moderation/bans (mit duration). Format: 'username | seconds | reason'.
    Default 600s wenn keine angegeben. Reason optional."""
    h = _helix_headers()
    if not h:
        return "Mod-Aktion braucht twitch_helix_token + broadcaster_id + client_id."
    parts = [s.strip() for s in (payload or "").split("|")]
    if not parts or not parts[0]:
        return "Format: MOD_TIMEOUT username | sekunden | grund"
    username = parts[0]
    try:
        seconds = int(parts[1]) if len(parts) > 1 and parts[1] else 600
    except ValueError:
        seconds = 600
    reason = parts[2] if len(parts) > 2 else "(via Murdock)"
    user_id = await _resolve_user_id(username)
    if not user_id:
        return f"User @{username} nicht gefunden."
    body = {"data": {"user_id": user_id, "duration": seconds, "reason": reason[:500]}}
    url = f"https://api.twitch.tv/helix/moderation/bans?broadcaster_id={TWITCH_BROADCASTER_ID}&moderator_id={TWITCH_BROADCASTER_ID}"
    try:
        r = await http.post(url, headers=h, json=body, timeout=10)
        if r.status_code == 200:
            return f"@{username} fuer {seconds}s timeoutet. Grund: {reason}"
        return f"Timeout fehlgeschlagen ({r.status_code}): {r.text[:200]}"
    except Exception as e:
        return f"Helix-Fehler: {e}"


async def mod_ban(payload: str) -> str:
    """Helix POST /moderation/bans (ohne duration = perma-ban). Format: 'username | reason'."""
    h = _helix_headers()
    if not h:
        return "Mod-Aktion braucht twitch_helix_token + broadcaster_id + client_id."
    parts = [s.strip() for s in (payload or "").split("|")]
    if not parts or not parts[0]:
        return "Format: MOD_BAN username | grund"
    username = parts[0]
    reason = parts[1] if len(parts) > 1 else "(via Murdock)"
    user_id = await _resolve_user_id(username)
    if not user_id:
        return f"User @{username} nicht gefunden."
    body = {"data": {"user_id": user_id, "reason": reason[:500]}}
    url = f"https://api.twitch.tv/helix/moderation/bans?broadcaster_id={TWITCH_BROADCASTER_ID}&moderator_id={TWITCH_BROADCASTER_ID}"
    try:
        r = await http.post(url, headers=h, json=body, timeout=10)
        if r.status_code == 200:
            return f"@{username} permanent gebannt. Grund: {reason}"
        return f"Ban fehlgeschlagen ({r.status_code}): {r.text[:200]}"
    except Exception as e:
        return f"Helix-Fehler: {e}"


# Bot-Accounts, die technisch als "Chatter" auftauchen aber keine echten
# Zuschauer sind — aus dem Live-Namensabgleich raushalten.
_CHATTER_IGNORE_LOGINS = {"moobot", "nightbot", "streamelements", "streamlabs"}

_live_chatters: dict[str, str] = {}  # login (lower) -> display name
_live_chatters_ts = 0.0
LIVE_CHATTERS_REFRESH_S = 45


async def _fetch_live_chatters() -> dict[str, str]:
    """Helix GET /chat/chatters — echte Echtzeit-Liste aller aktuell im Chat
    anwesenden User (nicht nur wer zuletzt geschrieben hat). Scope:
    moderator:read:chatters. Paginated via cursor, gedeckelt bei 500 Chattern."""
    h = _helix_headers()
    if not h:
        return {}
    out: dict[str, str] = {}
    cursor = None
    try:
        for _ in range(5):  # max 5*100 = 500 Chatter
            params = {
                "broadcaster_id": TWITCH_BROADCASTER_ID,
                "moderator_id": TWITCH_BROADCASTER_ID,
                "first": 100,
            }
            if cursor:
                params["after"] = cursor
            r = await http.get(
                "https://api.twitch.tv/helix/chat/chatters",
                headers=h, params=params, timeout=10,
            )
            if r.status_code != 200:
                print(f"[live-chatters] fetch failed {r.status_code}: {r.text[:150]}", flush=True)
                break
            body = r.json()
            for row in body.get("data", []):
                login = (row.get("user_login") or "").lower()
                if login and login not in _CHATTER_IGNORE_LOGINS and login != TWITCH_CHANNEL.lower():
                    out[login] = row.get("user_name") or row.get("user_login") or login
            cursor = (body.get("pagination") or {}).get("cursor")
            if not cursor:
                break
    except Exception as e:
        print(f"[live-chatters] err: {e}", flush=True)
    return out


async def _live_chatters_loop():
    """Pollt alle LIVE_CHATTERS_REFRESH_S Sekunden die echte Chatter-Liste (wer
    ist JETZT im Chat, nicht nur wer zuletzt geschrieben hat). Ersetzt Raten
    anhand alter chat_users-Eintraege durch einen echten Echtzeit-Abgleich."""
    global _live_chatters, _live_chatters_ts
    if not _helix_headers():
        print("[live-chatters] disabled — Helix-Config unvollstaendig", flush=True)
        return
    while True:
        try:
            fresh = await _fetch_live_chatters()
            if fresh or _live_chatters_ts == 0.0:
                _live_chatters = fresh
                _live_chatters_ts = time.time()
        except asyncio.CancelledError:
            return
        except Exception as e:
            print(f"[live-chatters] loop err: {e}", flush=True)
        await asyncio.sleep(LIVE_CHATTERS_REFRESH_S)


def live_chatters_block() -> str:
    """Fuer den System-Prompt: wer ist GERADE JETZT im Chat (echte Twitch-
    Chatter-Liste, max 45s alt). Leer wenn Feature aus oder niemand da."""
    if not _live_chatters:
        return ""
    age_s = time.time() - _live_chatters_ts
    if age_s > LIVE_CHATTERS_REFRESH_S * 4:
        return ""  # Cache zu alt (Loop haengt/Stream offline) -> lieber nichts behaupten
    names = sorted(_live_chatters.values(), key=str.lower)
    return (
        f"\n\nLIVE IM CHAT GERADE JETZT ({len(names)}, Stand vor {int(age_s)}s) — "
        "das ist die echte aktuelle Anwesenheitsliste von Twitch, nicht nur wer "
        "zuletzt geschrieben hat. Nutze NUR diese Namen wenn du jemanden live "
        "ansprichst/vorliest/grüßt — bei Unsicherheit (z.B. unklar gehoerter "
        "Name) gegen diese Liste abgleichen statt zu raten:\n"
        + ", ".join(names)
    )


def resolve_live_chatter(name: str) -> str | None:
    """Gleicht einen (evtl. unsicher gehoerten/getippten) Namen gegen die echte
    Live-Chat-Anwesenheitsliste ab. Exact match zuerst, sonst Fuzzy-Match.
    Gibt den echten aktuellen Display-Namen zurueck oder None."""
    if not _live_chatters or not name:
        return None
    q = name.strip().lstrip("@").lower()
    if q in _live_chatters:
        return _live_chatters[q]
    import difflib
    best = difflib.get_close_matches(q, _live_chatters.keys(), n=1, cutoff=0.72)
    return _live_chatters[best[0]] if best else None


async def stream_title_set(payload: str) -> str:
    """Helix PATCH /channels: setzt Stream-Title. Scope: channel:manage:broadcast."""
    h = _helix_headers()
    if not h:
        return "Title-Update braucht Helix-Config."
    title = (payload or "").strip()
    if not title:
        return "Format: STREAM_TITLE neuer Titel"
    body = {"title": title[:140]}
    try:
        r = await http.patch(
            f"https://api.twitch.tv/helix/channels?broadcaster_id={TWITCH_BROADCASTER_ID}",
            headers=h, json=body, timeout=10,
        )
        if r.status_code in (200, 204):
            return f"Title gesetzt: {title!r}"
        return f"Title-Update fehlgeschlagen ({r.status_code}): {r.text[:200]}"
    except Exception as e:
        return f"Helix-Fehler: {e}"


async def _resolve_game_id(name: str) -> tuple[str | None, str | None]:
    """Game-Name -> (game_id, canonical_name) via Helix /games."""
    h = _helix_headers()
    if not h:
        return None, None
    try:
        r = await http.get(
            f"https://api.twitch.tv/helix/games?name={name}",
            headers=h, timeout=8,
        )
        d = r.json().get("data", [])
        if d:
            return d[0]["id"], d[0]["name"]
    except Exception:
        pass
    return None, None


async def stream_game_set(payload: str) -> str:
    """Helix PATCH /channels: setzt Spiel/Category. Resolved Name via /games."""
    h = _helix_headers()
    if not h:
        return "Game-Update braucht Helix-Config."
    name = (payload or "").strip()
    if not name:
        return "Format: STREAM_GAME spielname"
    game_id, canonical = await _resolve_game_id(name)
    if not game_id:
        return f"Spiel {name!r} nicht gefunden bei Twitch."
    body = {"game_id": game_id}
    try:
        r = await http.patch(
            f"https://api.twitch.tv/helix/channels?broadcaster_id={TWITCH_BROADCASTER_ID}",
            headers=h, json=body, timeout=10,
        )
        if r.status_code in (200, 204):
            return f"Spiel gesetzt: {canonical}"
        return f"Game-Update fehlgeschlagen ({r.status_code}): {r.text[:200]}"
    except Exception as e:
        return f"Helix-Fehler: {e}"


_WEEKDAY_DE = {
    "montag": 0, "mo": 0, "dienstag": 1, "di": 1, "mittwoch": 2, "mi": 2,
    "donnerstag": 3, "do": 3, "freitag": 4, "fr": 4,
    "samstag": 5, "sa": 5, "sonntag": 6, "so": 6,
}


def _next_dow_at(weekday: int, hour: int, minute: int) -> float:
    """Naechster Zeitpunkt fuer (weekday, hour, minute) ab jetzt — als Unix-TS."""
    now = time.localtime()
    days_ahead = (weekday - now.tm_wday) % 7
    candidate_ts = time.mktime((
        now.tm_year, now.tm_mon, now.tm_mday + days_ahead,
        hour, minute, 0, 0, 0, -1,
    ))
    if days_ahead == 0 and candidate_ts <= time.time():
        candidate_ts += 7 * 86400
    return candidate_ts


async def schedule_add(payload: str) -> str:
    """Helix POST /schedule/segment. Format:
    'wochentag | HH:MM | dauer_min [| spiel] [| titel]'
    Beispiele: 'mittwoch | 20:00 | 180 | GTA V | RP-Heist'"""
    h = _helix_headers()
    if not h:
        return "Schedule braucht Helix-Config."
    parts = [p.strip() for p in (payload or "").split("|") if p.strip()]
    if len(parts) < 3:
        return "Format: SCHEDULE wochentag | HH:MM | dauer_min [| spiel] [| titel]"
    dow_key = parts[0].lower().rstrip(".")
    if dow_key not in _WEEKDAY_DE:
        return f"Wochentag {parts[0]!r} unbekannt (montag/dienstag/...)"
    try:
        hh, mm = parts[1].split(":")
        hour, minute = int(hh), int(mm)
    except Exception:
        return "Format Zeit: HH:MM"
    try:
        duration_min = int(parts[2])
    except ValueError:
        return "Dauer in Minuten als Zahl."
    duration_min = max(30, min(1440, duration_min))
    game_name = parts[3] if len(parts) > 3 else ""
    title = parts[4] if len(parts) > 4 else ""
    start_ts = _next_dow_at(_WEEKDAY_DE[dow_key], hour, minute)
    start_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(start_ts))
    body = {
        "start_time": start_iso,
        "timezone": "Europe/Berlin",
        "duration": str(duration_min),
        "is_recurring": False,
    }
    if title:
        body["title"] = title[:140]
    if game_name:
        gid, _ = await _resolve_game_id(game_name)
        if gid:
            body["category_id"] = gid
    try:
        r = await http.post(
            f"https://api.twitch.tv/helix/schedule/segment?broadcaster_id={TWITCH_BROADCASTER_ID}",
            headers=h, json=body, timeout=10,
        )
        if r.status_code == 200:
            local = time.strftime("%a %d.%m. %H:%M", time.localtime(start_ts))
            return f"Stream-Termin eingetragen: {local} ({duration_min} Min)"
        return f"Schedule fehlgeschlagen ({r.status_code}): {r.text[:200]}"
    except Exception as e:
        return f"Helix-Fehler: {e}"


async def _vip_mod_action(role: str, op: str, username: str) -> str:
    """role: 'vips' oder 'moderators'. op: 'add' (POST) oder 'remove' (DELETE)."""
    h = _helix_headers()
    if not h:
        return "Helix-Config fehlt."
    user = (username or "").strip().lstrip("@")
    if not user:
        return "Format: username angeben."
    user_id = await _resolve_user_id(user)
    if not user_id:
        return f"User @{user} nicht gefunden."
    endpoint = "channels/vips" if role == "vips" else "moderation/moderators"
    url = (
        f"https://api.twitch.tv/helix/{endpoint}"
        f"?broadcaster_id={TWITCH_BROADCASTER_ID}&user_id={user_id}"
    )
    method = http.post if op == "add" else http.delete
    try:
        r = await method(url, headers=h, timeout=10)
        if r.status_code in (200, 204):
            label = "VIP" if role == "vips" else "Mod"
            verb = "ernannt" if op == "add" else "entfernt"
            return f"@{user} als {label} {verb}."
        return f"{role}/{op} fehlgeschlagen ({r.status_code}): {r.text[:200]}"
    except Exception as e:
        return f"Helix-Fehler: {e}"


def wheel_pick(payload: str) -> str:
    """Random Viewer Pick aus chat_recent (letzte ~5 Min). Excludes Streamer + Bot.
    Optional: 'count' (Default 1). Optional: 'min_minutes' nach payload-Format
    'count | window_min'."""
    import random as _random
    parts = [p.strip() for p in (payload or "").split("|")]
    try:
        count = int(parts[0]) if parts and parts[0] else 1
    except ValueError:
        count = 1
    try:
        window_min = int(parts[1]) if len(parts) > 1 and parts[1] else 5
    except ValueError:
        window_min = 5
    cutoff = time.time() - window_min * 60
    seen: set[str] = set()
    excluded = {TWITCH_CHANNEL.lower(), (TWITCH_BOT_USERNAME or "").lower()}
    for ts, user, _txt in chat_recent:
        if ts < cutoff:
            continue
        ul = user.lower()
        if ul in excluded:
            continue
        seen.add(user)
    pool = list(seen)
    if not pool:
        return f"Keine aktiven Chatter in den letzten {window_min} Min."
    n = max(1, min(count, len(pool)))
    picked = _random.sample(pool, n)
    if n == 1:
        return f"Wheel-Pick: @{picked[0]}"
    return "Wheel-Pick: " + ", ".join(f"@{u}" for u in picked)


# --- Sentiment-Spike-Watch ---
SENTIMENT_WINDOW_S = 60     # Letzte 60s Chat
SENTIMENT_MIN_MSGS = 8      # Mindestens 8 Messages noetig fuer Check
SENTIMENT_INTERVAL_S = 90   # Alle 90s pruefen
SENTIMENT_COOLDOWN_S = 300  # Mindestens 5 Min zwischen Warnings
_last_sentiment_warn_ts = 0.0


async def _sentiment_watch_loop():
    """Pollt chat_recent alle SENTIMENT_INTERVAL_S Sekunden. Wenn genug Messages
    da sind, fragt Haiku ob die Stimmung toxisch/aggressiv kippt. Bei 'kritisch'
    (LLM-Klassifikation) flusterst Murdock leise Mod-Hint per Broadcast (kein
    Chat-Post, kein TTS — nur on-screen + Log). Gated: nur wenn Stream live."""
    global _last_sentiment_warn_ts
    while True:
        try:
            await asyncio.sleep(SENTIMENT_INTERVAL_S)
        except asyncio.CancelledError:
            return
        try:
            if not _stream_live_state.get("live"):
                continue
            now = time.time()
            if now - _last_sentiment_warn_ts < SENTIMENT_COOLDOWN_S:
                continue
            cutoff = now - SENTIMENT_WINDOW_S
            recent = [
                (u, t) for ts, u, t in chat_recent
                if ts >= cutoff and not t.startswith("!")
            ]
            if len(recent) < SENTIMENT_MIN_MSGS:
                continue
            sample = "\n".join(f"@{u}: {t[:140]}" for u, t in recent[-25:])
            sys = (
                "Du klassifizierst Twitch-Chat-Stimmung. Antwort EXAKT als JSON "
                "{\"level\": \"ok\"|\"warn\"|\"kritisch\", \"reason\": \"<10 Worte>\"}. "
                "ok = normaler Chat. warn = aggressiver Tonfall, Streit. "
                "kritisch = Hassrede/Toxic/Doxxing/Spam-Raid/Slur."
            )
            resp = await ai.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=80,
                system=sys,
                messages=[{"role": "user", "content": sample}],
            )
            txt = resp.content[0].text.strip()
            try:
                m = re.search(r"\{.*\}", txt, re.DOTALL)
                data = json.loads(m.group(0)) if m else {}
            except Exception:
                data = {}
            level = (data.get("level") or "").lower()
            reason = data.get("reason") or "unklar"
            if level in ("warn", "kritisch"):
                _last_sentiment_warn_ts = now
                hint = f"Chat-Stimmung {level}: {reason}. Mod-Auge drauf."
                await broadcast({"type": "transcript", "role": "murdock", "text": hint})
                print(f"[sentiment] {level}: {reason}", flush=True)
        except Exception as e:
            print(f"[sentiment] err: {e}", flush=True)


async def create_helix_clip(reason: str = "auto") -> str:
    """Helix POST /clips erstellt nativen Twitch-Clip (letzte ~30s).
    Braucht clips:edit scope. Append URL an _session_highlights damit Digest ihn enthaelt.
    Gibt 'has_delay=true' falls Stream-Delay aktiv ist (Clip kommt verzoegert)."""
    h = _helix_headers()
    if not h:
        return ""
    try:
        r = await http.post(
            f"https://api.twitch.tv/helix/clips?broadcaster_id={TWITCH_BROADCASTER_ID}",
            headers=h, timeout=10,
        )
        if r.status_code == 202:
            d = (r.json().get("data") or [{}])[0]
            clip_id = d.get("id", "")
            edit_url = d.get("edit_url", "")
            url = f"https://clips.twitch.tv/{clip_id}" if clip_id else edit_url
            print(f"[helix-clip] created ({reason}): {url}", flush=True)
            if _session_highlights:
                _session_highlights[-1]["clip_url"] = url
            return url
        print(f"[helix-clip] failed {r.status_code}: {r.text[:200]}", flush=True)
        return ""
    except Exception as e:
        print(f"[helix-clip] err: {e}", flush=True)
        return ""


async def fetch_helix_clips_since(started_at_iso: str, max_clips: int = 100) -> list[dict]:
    """Helix GET /clips fuer broadcaster_id, ab started_at (RFC3339). Paginiert
    bis max_clips erreicht oder kein cursor mehr. Braucht KEINE Sonder-Scopes,
    nur app/user-token. Liefert Liste mit Roh-Clip-Dicts."""
    h = _helix_headers()
    if not h:
        return []
    out: list[dict] = []
    cursor = ""
    while len(out) < max_clips:
        url = (
            f"https://api.twitch.tv/helix/clips"
            f"?broadcaster_id={TWITCH_BROADCASTER_ID}"
            f"&first=100"
            f"&started_at={started_at_iso}"
        )
        if cursor:
            url += f"&after={cursor}"
        try:
            r = await http.get(url, headers=h, timeout=15)
            if r.status_code != 200:
                print(f"[week-highlights] helix err {r.status_code}: {r.text[:200]}", flush=True)
                break
            j = r.json()
            data = j.get("data") or []
            if not data:
                break
            out.extend(data)
            cursor = (j.get("pagination") or {}).get("cursor", "")
            if not cursor:
                break
        except Exception as e:
            print(f"[week-highlights] fetch err: {e}", flush=True)
            break
    return out[:max_clips]


async def _generate_week_highlights_summary(days: int = 7, reason: str = "manual"):
    """Holt alle Twitch-Clips der letzten N Tage via Helix, sortiert nach
    View-Count, speichert Markdown im Vault unter 'Week-Highlights/<KW>.md' und
    spricht Top-5-Resuemee. Async — Caller bekommt sofort Return."""
    if not _helix_headers():
        await broadcast({
            "type": "response",
            "text": f"Helix-Config fehlt, {USER_ADDRESS}. Ohne twitch_helix_token kein Wochen-Recap.",
        })
        return
    started_at = time.gmtime(time.time() - days * 86400)
    started_at_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", started_at)
    print(f"[week-highlights] fetch since {started_at_iso} ({days}d, reason={reason})", flush=True)
    clips = await fetch_helix_clips_since(started_at_iso, max_clips=100)
    if not clips:
        await broadcast({
            "type": "response",
            "text": f"Keine Clips in den letzten {days} Tagen, {USER_ADDRESS}.",
        })
        return
    clips.sort(key=lambda c: c.get("view_count", 0), reverse=True)
    top = clips[:10]

    items = []
    for i, c in enumerate(top, 1):
        title = (c.get("title") or "").strip() or "(ohne Titel)"
        views = c.get("view_count", 0)
        url = c.get("url") or ""
        creator = c.get("creator_name") or ""
        created = (c.get("created_at") or "")[:10]
        game_id = c.get("game_id") or ""
        items.append(
            f"{i}. [{views} Views] {title} — {creator} am {created} (game_id={game_id}) {url}"
        )
    block = "\n".join(items)

    sys_prompt = (
        "Du bist Murdock Dunkin, Streaming-Sidekick von Locke. Hier kommt eine Liste "
        f"der Top-{len(top)} Twitch-Clips der letzten {days} Tage (sortiert nach Views). "
        "Schreib einen TOP-5-Wochen-Recap in deinem Stil: 5 nummerierte Bullets, je 1 Satz "
        "max 16 Worte, mit Charakter. Nimm bei weniger als 5 Clips alle. Beginne mit einem "
        "1-Satz-Vorlauf ('Wochen-Recap, X Clips total:'). KEIN Markdown-Header, keine "
        "Emojis, Umlaute als ü/ä/ö/ß. Erwaehne den View-Count beim Top-Clip. "
        + MURDOCK_STYLE_GUARD
    )
    user_msg = (
        f"Zeitfenster: {days} Tage. {len(clips)} Clips total, Top-{len(top)} hier. "
        f"Anlass: {reason}.\n\n=== Clips ===\n{block}"
    )

    text = ""
    try:
        resp = await ai.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=500,
            system=sys_prompt,
            messages=[{"role": "user", "content": user_msg}],
        )
        text = resp.content[0].text.strip()
        text = await validate_voice(text)
        audio = await synthesize_speech(text)
        await broadcast({
            "type": "response",
            "text": text,
            "audio": base64.b64encode(audio).decode("utf-8") if audio else "",
            "audio_format": tts_audio_format(),
        })
    except Exception as e:
        print(f"[week-highlights] llm err: {e}", flush=True)

    if VAULT_ROOT:
        week_dir = os.path.join(VAULT_ROOT, "Murdock Development", "Week-Highlights")
        os.makedirs(week_dir, exist_ok=True)
        iso_year = time.strftime("%G")
        iso_week = time.strftime("%V")
        fname = f"{iso_year}-KW{iso_week}.md"
        try:
            with open(os.path.join(week_dir, fname), "w", encoding="utf-8") as f:
                f.write(f"# Wochen-Highlights {iso_year}-KW{iso_week}\n\n")
                f.write(f"Zeitfenster: letzte {days} Tage | {len(clips)} Clips total\n\n")
                if text:
                    f.write(f"## Murdocks Recap\n\n{text}\n\n")
                f.write(f"## Top-{len(top)} nach Views\n\n")
                for c in top:
                    title = (c.get("title") or "").strip() or "(ohne Titel)"
                    views = c.get("view_count", 0)
                    url = c.get("url") or ""
                    creator = c.get("creator_name") or ""
                    created = (c.get("created_at") or "")[:10]
                    f.write(f"- **{views} Views** — [{title}]({url}) — {creator} am {created}\n")
                f.write(f"\n## Alle Clips ({len(clips)})\n\n")
                for c in clips:
                    title = (c.get("title") or "").strip() or "(ohne Titel)"
                    views = c.get("view_count", 0)
                    url = c.get("url") or ""
                    f.write(f"- {views} Views | [{title}]({url})\n")
            print(f"[week-highlights] saved {fname}", flush=True)
        except Exception as e:
            print(f"[week-highlights] save err: {e}", flush=True)


async def poll_create(payload: str) -> str:
    """Helix POST /polls. Format: 'frage | option1 | option2 | option3 | sekunden'
    Min 2, max 5 choices. Default 120s (Twitch-Range 15-1800). Braucht
    channel:manage:polls scope (kann fehlen — dann Fehlermeldung mit Hinweis)."""
    h = _helix_headers()
    if not h:
        return "Poll braucht Helix-Config in config.json."
    parts = [p.strip() for p in (payload or "").split("|") if p.strip()]
    if len(parts) < 3:
        return "Format: POLL frage | option1 | option2 [| option3 ...] [| sekunden]"
    duration = 120
    try:
        last = int(parts[-1])
        if 15 <= last <= 1800:
            duration = last
            parts = parts[:-1]
    except ValueError:
        pass
    title = parts[0][:60]
    choices = [{"title": c[:25]} for c in parts[1:6]]
    if len(choices) < 2:
        return "Poll braucht mindestens 2 Optionen."
    body = {
        "broadcaster_id": TWITCH_BROADCASTER_ID,
        "title": title,
        "choices": choices,
        "duration": duration,
    }
    try:
        r = await http.post("https://api.twitch.tv/helix/polls", headers=h, json=body, timeout=10)
        if r.status_code == 200:
            return f"Poll laeuft ({duration}s): {title!r} — {len(choices)} Optionen."
        if r.status_code == 401:
            return "Poll fehlgeschlagen (401) — Token braucht Scope 'channel:manage:polls'. Re-auth noetig."
        return f"Poll fehlgeschlagen ({r.status_code}): {r.text[:200]}"
    except Exception as e:
        return f"Helix-Fehler: {e}"


async def prediction_create(payload: str) -> str:
    """Helix POST /predictions. Format: 'frage | outcome1 | outcome2 [| sekunden]'
    Genau 2-10 outcomes. Default 120s (Range 30-1800). Braucht
    channel:manage:predictions scope."""
    h = _helix_headers()
    if not h:
        return "Prediction braucht Helix-Config."
    parts = [p.strip() for p in (payload or "").split("|") if p.strip()]
    if len(parts) < 3:
        return "Format: PREDICTION frage | outcome1 | outcome2 [| sekunden]"
    duration = 120
    try:
        last = int(parts[-1])
        if 30 <= last <= 1800:
            duration = last
            parts = parts[:-1]
    except ValueError:
        pass
    title = parts[0][:45]
    outcomes = [{"title": c[:25]} for c in parts[1:11]]
    if len(outcomes) < 2:
        return "Prediction braucht mindestens 2 Outcomes."
    body = {
        "broadcaster_id": TWITCH_BROADCASTER_ID,
        "title": title,
        "outcomes": outcomes,
        "prediction_window": duration,
    }
    try:
        r = await http.post("https://api.twitch.tv/helix/predictions", headers=h, json=body, timeout=10)
        if r.status_code == 200:
            return f"Prediction laeuft ({duration}s Tipp-Fenster): {title!r}"
        if r.status_code == 401:
            return "Prediction fehlgeschlagen (401) — Token braucht Scope 'channel:manage:predictions'. Re-auth noetig."
        return f"Prediction fehlgeschlagen ({r.status_code}): {r.text[:200]}"
    except Exception as e:
        return f"Helix-Fehler: {e}"


async def _post_discord_digest(md: str, today: str) -> None:
    """Postet Stream-Digest als Discord-Embed im Live-Webhook.
    Discord-Embed-Description Limit: 4096 chars. Truncate wenn drueber."""
    if not DISCORD_LIVE_WEBHOOK:
        return
    desc = md if len(md) <= 4000 else md[:4000] + "\n\n_...gekuerzt, voller Digest im Vault._"
    body = {
        "embeds": [{
            "title": f"Stream-Recap {today}",
            "description": desc,
            "color": 0xC2A14F,
        }]
    }
    try:
        await http.post(DISCORD_LIVE_WEBHOOK, json=body, timeout=10)
        print("[digest] Discord-Embed gepostet", flush=True)
    except Exception as e:
        print(f"[digest] discord err: {e}", flush=True)


async def mod_unban(payload: str) -> str:
    """Helix DELETE /moderation/bans. Payload: username."""
    h = _helix_headers()
    if not h:
        return "Mod-Aktion braucht twitch_helix_token + broadcaster_id + client_id."
    username = (payload or "").strip().lstrip("@")
    if not username:
        return "Format: MOD_UNBAN username"
    user_id = await _resolve_user_id(username)
    if not user_id:
        return f"User @{username} nicht gefunden."
    url = f"https://api.twitch.tv/helix/moderation/bans?broadcaster_id={TWITCH_BROADCASTER_ID}&moderator_id={TWITCH_BROADCASTER_ID}&user_id={user_id}"
    try:
        r = await http.delete(url, headers=h, timeout=10)
        if r.status_code in (200, 204):
            return f"@{username} entbannt."
        return f"Unban fehlgeschlagen ({r.status_code}): {r.text[:200]}"
    except Exception as e:
        return f"Helix-Fehler: {e}"


# ----- Quote-System -----
def _load_quotes() -> list[dict]:
    if not os.path.exists(QUOTES_PATH):
        return []
    try:
        with open(QUOTES_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def _save_quotes(items: list[dict]):
    with open(QUOTES_PATH, "w", encoding="utf-8") as f:
        json.dump(items, f, indent=2, ensure_ascii=False)


def quote_add(payload: str) -> str:
    """Format: 'text | source (optional)'. Auto-Index ab 1."""
    quotes = _load_quotes()
    text, _, source = (payload or "").partition("|")
    text = text.strip()
    if not text:
        return "Format: QUOTE add <text> | <source>"
    quotes.append({
        "id": len(quotes) + 1,
        "text": text[:500],
        "source": source.strip()[:120],
        "ts": int(time.time()),
    })
    _save_quotes(quotes)
    return f"Quote #{len(quotes)} gespeichert."


def quote_action(payload: str) -> str:
    """Verwaltet Quotes per Voice. Format: 'add TEXT | SOURCE' / 'get N' / 'random' / 'list' / 'count'."""
    p = (payload or "").strip()
    if not p:
        return quote_action("random")
    cmd, _, rest = p.partition(" ")
    cmd = cmd.lower()
    if cmd == "add":
        return quote_add(rest)
    quotes = _load_quotes()
    if not quotes:
        return "Noch keine Quotes gespeichert."
    if cmd == "count":
        return f"{len(quotes)} Quotes gespeichert."
    if cmd == "list":
        return "\n".join(f"#{q['id']}: {q['text'][:80]}" for q in quotes[-10:])
    if cmd == "random":
        import random
        q = random.choice(quotes)
        return f"#{q['id']}: '{q['text']}'" + (f" — {q['source']}" if q.get("source") else "")
    if cmd == "get":
        try:
            n = int(rest.strip())
        except ValueError:
            return "Format: QUOTE get <nummer>"
        match = next((q for q in quotes if q["id"] == n), None)
        if not match:
            return f"Quote #{n} gibt's nicht."
        return f"#{match['id']}: '{match['text']}'" + (f" — {match['source']}" if match.get("source") else "")
    return "QUOTE-Befehle: add / get N / random / list / count"


# ----- Stream-Summary-Digest -----
async def reconcile_stream_notes(days: int = 60, max_new: int = 5) -> int:
    """Holt die vergangenen Sendungen von Twitch und legt fuer jede eine Notiz
    an, die noch keine hat. Bisher entstand eine Notiz nur, wenn der Server den
    Uebergang live->offline selbst mitbekam — bei 19 Streams sind so 3 Notizen
    zusammengekommen. Der Abgleich funktioniert auch, wenn der Rechner nach dem
    Stream sofort aus war."""
    h = _helix_headers()
    if not h or not TWITCH_BROADCASTER_ID:
        return 0
    if not DEV_FOLDER:
        return 0
    # Twitch loescht Aufzeichnungen nach Wochen — bei diesem Kanal liefert
    # /videos nichts mehr. Die Streamtage stehen aber in den eigenen Spuren:
    # Stream-Brain-Starts, Clip-Aktionen und als Streamtag markierte Notizen.
    cutoff_ts = int(time.time()) - days * 86400
    tage: dict = {}
    try:
        with _db_lock:
            for ts, at in _db.execute(
                    "SELECT ts, action_type FROM action_log WHERE ts >= ? AND "
                    "action_type IN ('STREAM_BRAIN','CLIP_TWITCH','CLIP_LAST_N',"
                    "'STREAM_MARKER','VOD_HIGHLIGHTS')", (cutoff_ts,)).fetchall():
                d = time.strftime("%Y-%m-%d", time.localtime(ts))
                e = tage.setdefault(d, {"ts": ts, "n": 0, "arten": set()})
                e["n"] += 1
                e["arten"].add(at)
                e["ts"] = min(e["ts"], ts)
            for (p,) in _db.execute(
                    "SELECT path FROM vault_index WHERE tags LIKE '%stream%' "
                    "AND path LIKE '____-__-__.md'").fetchall():
                d = _vault_note_stem(p)
                if d not in tage:
                    tage[d] = {"ts": 0, "n": 0, "arten": set()}
    except Exception as e:
        print(f"[stream-sync] DB-Fehler: {e}", flush=True)
        return 0
    if not tage:
        return 0
    vids = [{"tag": d, **v} for d, v in sorted(tage.items(), reverse=True)]
    out_dir = os.path.join(DEV_FOLDER, "Stream-VODs")
    os.makedirs(out_dir, exist_ok=True)
    existing = {f[:-3] for f in os.listdir(out_dir) if f.endswith(".md")}
    cutoff = time.time() - days * 86400
    created = 0
    for v in vids:
        if created >= max_new:
            break
        datum = v["tag"]
        try:
            ts = v.get("ts") or time.mktime(time.strptime(datum, "%Y-%m-%d"))
        except Exception:
            continue
        if ts < cutoff:
            continue
        local = time.localtime(ts)
        stem = f"{datum}-stream"
        if any(e.startswith(datum) for e in existing):
            continue  # fuer diesen Tag gibt es schon eine Notiz
        # Clips aus dem Zeitraum dieser Sendung
        clips = []
        try:
            day_start = time.mktime(time.strptime(datum, "%Y-%m-%d"))
            started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(day_start))
            ended = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(day_start + 30 * 3600))
            rc = await http.get(
                f"https://api.twitch.tv/helix/clips?broadcaster_id={TWITCH_BROADCASTER_ID}"
                f"&started_at={started}&ended_at={ended}&first=20",
                headers=h, timeout=12)
            clips = rc.json().get("data", [])
        except Exception:
            clips = []
        # Was an dem Tag sonst passiert ist
        tages_notiz = ""
        try:
            with _db_lock:
                row = _db.execute(
                    "SELECT first_chars FROM vault_index WHERE path = ?",
                    (f"{datum}.md",)).fetchone()
            tages_notiz = (row[0] or "")[:600] if row else ""
        except Exception:
            pass
        arten = ", ".join(sorted(v.get("arten") or [])) or "keine"
        lines = [
            f"# Stream {datum}", "",
            f"- Erste Aktion: {time.strftime('%H:%M', local) if v.get('ts') else 'unbekannt'}",
            f"- Aktionen waehrend der Sendung: {v.get('n', 0)} ({arten})",
            f"- Clips bei Twitch: {len(clips)}",
            "",
        ]
        if clips:
            lines.append(f"## Clips ({len(clips)})")
            lines.append("")
            for c in sorted(clips, key=lambda x: -(x.get("view_count") or 0))[:12]:
                lines.append(f"- [{c.get('title', 'Clip')}]({c.get('url', '')}) — "
                             f"{c.get('view_count', 0)} Aufrufe")
            lines.append("")
        if tages_notiz:
            lines += ["## Aus der Tagesnotiz", "", tages_notiz.strip(), "",
                      f"Siehe [[{datum}]]", ""]
        full = os.path.join(out_dir, f"{stem}.md")
        rel = os.path.relpath(full, VAULT_ROOT).replace(os.sep, "/") if VAULT_ROOT else ""
        try:
            with open(full, "w", encoding="utf-8") as f:
                f.write(f"---\ntyp: stream-vod\ndatum: {datum}\n"
                        f"woche: {_iso_week(datum)}\nquelle: murdock\n"
                        f"clips: {len(clips)}\ntags:\n  - stream\n  - murdock\n"
                        f"---\n\n" + "\n".join(lines))
            if rel:
                _track_murdock_vault_write(rel)
            existing.add(stem)
            created += 1
            print(f"[stream-sync] Notiz angelegt: {stem} ({len(clips)} Clips)",
                  flush=True)
        except Exception as e:
            print(f"[stream-sync] Schreibfehler {stem}: {e}", flush=True)
    return created


async def generate_stream_summary() -> str:
    """Erzeugt Markdown-Digest des aktuellen/letzten Streams: Helix-Stats +
    Highlight-Liste + Tracker-Eintraege. Speichert in Stream-VODs/<datum>.md."""
    h = _helix_headers()
    stats_lines = []
    if h:
        try:
            r = await http.get(f"https://api.twitch.tv/helix/streams?user_id={TWITCH_BROADCASTER_ID}",
                               headers=h, timeout=8)
            d = r.json().get("data", [])
            if d:
                s = d[0]
                stats_lines.append(f"- Spiel: {s.get('game_name', '?')}")
                stats_lines.append(f"- Aktuelle Viewer: {s.get('viewer_count', '?')}")
                stats_lines.append(f"- Stream gestartet: {s.get('started_at', '?')}")
            r = await http.get(f"https://api.twitch.tv/helix/channels/followers?broadcaster_id={TWITCH_BROADCASTER_ID}",
                               headers=h, timeout=8)
            stats_lines.append(f"- Follower total: {r.json().get('total', '?')}")
            r = await http.get(f"https://api.twitch.tv/helix/subscriptions?broadcaster_id={TWITCH_BROADCASTER_ID}",
                               headers=h, timeout=8)
            stats_lines.append(f"- Subs total: {r.json().get('total', '?')}")
        except Exception as e:
            stats_lines.append(f"- Helix-Fehler: {e}")
    else:
        stats_lines.append("- (Helix nicht konfiguriert)")

    started = _session_started_ts or _stream_live_state.get("started_ts") or time.time()
    duration_min = int((time.time() - started) / 60) if started else 0

    highlights_md = []
    for i, h_item in enumerate(_session_highlights[:20], 1):
        offset = int(h_item.get("ts", time.time()) - started)
        mm, ss = offset // 60, offset % 60
        sample = " | ".join(h_item.get("chat_sample", [])[:3])[:200]
        highlights_md.append(f"{i}. [{mm:02d}:{ss:02d}] {sample}")

    today = time.strftime("%Y-%m-%d")
    md = (
        f"# Stream-Digest {today}\n\n"
        f"## Stats\n"
        + "\n".join(stats_lines) + "\n\n"
        f"- Stream-Dauer (geschaetzt): {duration_min} Min\n"
        f"- Auto-Highlights: {len(_session_highlights)}\n"
        f"- Sub-Spike: {len([t for t in _recent_subs if t >= started])} im Session-Fenster\n\n"
        f"## Top-Momente\n\n"
        + ("\n".join(highlights_md) if highlights_md else "_keine Auto-Highlights erfasst_")
        + "\n\n"
        f"## Co-Streamers\n\n"
        f"{', '.join(_co_streamers) if _co_streamers else '_keine_'}\n"
    )
    # Clip-Links (falls Auto-Clips erstellt wurden)
    clip_lines = [h_item["clip_url"] for h_item in _session_highlights if h_item.get("clip_url")]
    if clip_lines:
        md += "\n## Auto-Clips\n\n" + "\n".join(f"- {u}" for u in clip_lines[:10]) + "\n"
    out_dir = os.path.join(VAULT_DEV_PATH, "Stream-VODs") if 'VAULT_DEV_PATH' in globals() else os.path.dirname(__file__)
    try:
        os.makedirs(out_dir, exist_ok=True)
        out_path = os.path.join(out_dir, f"{today}-digest.md")
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(md)
        await _post_discord_digest(md, today)
        return f"Stream-Digest geschrieben: {out_path}"
    except Exception as e:
        return f"Digest-Save err: {e}"


# ----- Cross-Post Discord bei Stream-Start -----
async def _post_discord_live_ping():
    """Postet bei Stream-Start in Discord-Webhook. Idempotent: pro Stream nur 1x."""
    if not DISCORD_LIVE_WEBHOOK:
        return
    s = _stream_live_state
    title = s.get("title") or "Stream"
    game = s.get("game") or "?"
    body = {
        "content": f"**Locke ist LIVE** auf https://twitch.tv/{TWITCH_CHANNEL}\n*{title}* - {game}"
    }
    try:
        await http.post(DISCORD_LIVE_WEBHOOK, json=body, timeout=10)
        print(f"[live-ping] Discord-Webhook gepingt", flush=True)
    except Exception as e:
        print(f"[live-ping] err: {e}", flush=True)


async def _announce_category_change(old_game: str, new_game: str) -> None:
    """Bei Game/Category-Wechsel: kurze Murdock-Line laut + im Chat (falls Bot da)."""
    ctx = (
        f"Stream-Wechsel von {old_game!r} zu {new_game!r}." if old_game
        else f"Stream startet jetzt mit {new_game!r}."
    )
    sys = (
        "Du bist Murdock Dunkin, Streaming-Sidekick von Locke. Kommentier den "
        "Spiel-Wechsel kurz (1 Satz, max 18 Worte) — energetisch, mit Charakter. "
        "KEIN 'Bro', kein Markdown, keine Emojis. Umlaute als ü/ä/ö/ß. "
        + MURDOCK_STYLE_GUARD
    )
    try:
        resp = await ai.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=80,
            system=sys,
            messages=[{"role": "user", "content": ctx}],
        )
        line = resp.content[0].text.strip()
        audio = await synthesize_speech(line)
        await broadcast({
            "type": "response",
            "text": line,
            "audio": base64.b64encode(audio).decode("utf-8") if audio else "",
            "audio_format": tts_audio_format(),
        })
        if _twitch_chat:
            _twitch_chat.send_message(line)
        print(f"[category] {old_game!r} -> {new_game!r}: {line[:80]}", flush=True)
    except Exception as e:
        print(f"[category] err: {e}", flush=True)


async def _auto_enable_stream_brain_after_delay(delay_secs: int = 300):
    """Schaltet Stream-Brain automatisch nach delay_secs ein, wenn der Stream
    dann noch live ist und Stream-Brain noch aus. Damit laeuft Auto-Clipping
    (Mood-Spike-Detection + Helix-Clip) ab ca. 5 Min nach Stream-Start, ohne
    dass Locke 'Stream-Brain an' sagen muss. Clips landen automatisch im
    naechsten WEEK_HIGHLIGHTS-Recap (Helix /clips persistiert sie)."""
    try:
        await asyncio.sleep(delay_secs)
    except asyncio.CancelledError:
        return
    if not _stream_live_state.get("live"):
        print("[auto-brain] skip — stream nicht mehr live", flush=True)
        return
    if _stream_brain_active:
        print("[auto-brain] skip — Stream-Brain schon an", flush=True)
        return
    print(f"[auto-brain] aktiviere Stream-Brain ({delay_secs}s nach Live-Start)", flush=True)
    stream_brain_set("on")


async def _live_state_loop():
    """Pollt Helix /streams alle 60s. Wenn live -> Discord-Ping + Tweet-Draft.
    Wenn von live -> offline -> Stream-Summary-Digest auto.
    Bei Game-Wechsel waehrend Stream -> Murdock-Ansage + Marker."""
    if not (TWITCH_HELIX_TOKEN and TWITCH_BROADCASTER_ID and TWITCH_CLIENT_ID_HEADER):
        print("[live-state] disabled — Helix-Config fehlt", flush=True)
        return
    while True:
        await asyncio.sleep(60)
        try:
            r = await http.get(
                f"https://api.twitch.tv/helix/streams?user_id={TWITCH_BROADCASTER_ID}",
                headers={"Authorization": f"Bearer {TWITCH_HELIX_TOKEN}", "Client-Id": TWITCH_CLIENT_ID_HEADER},
                timeout=10,
            )
            d = r.json().get("data", [])
            now_live = bool(d)
            was_live = _stream_live_state["live"]
            if now_live and not was_live:
                s = d[0]
                _stream_live_state.update({
                    "live": True,
                    "started_ts": time.time(),
                    "title": s.get("title", ""),
                    "game": s.get("game_name", ""),
                })
                _stream_attendance_session.clear()
                print(f"[live-state] STREAM LIVE: {s.get('title')!r}", flush=True)
                await _post_discord_live_ping()
                # Auto-Stream-Brain 5 Min nach Live-Start (Warmup), damit Auto-
                # Clipping und Wochen-Highlight-Material ohne manuelle Ansage laeuft.
                asyncio.create_task(_auto_enable_stream_brain_after_delay(300))
                try:
                    emit_event("stream_live", {
                        "title": s.get("title", ""),
                        "game": s.get("game_name", ""),
                    })
                except Exception as e:
                    print(f"[live-state-emit] err: {e}", flush=True)
            elif not now_live and was_live:
                print("[live-state] STREAM OFFLINE — generiere Summary", flush=True)
                _stream_live_state["live"] = False
                try:
                    emit_event("stream_offline", {})
                except Exception as e:
                    print(f"[live-state-emit] err: {e}", flush=True)
                try:
                    await generate_stream_summary()
                except Exception as e:
                    print(f"[live-state] summary err: {e}", flush=True)
                # Sonntags: zusaetzlich Wochen-Highlight-Recap (einmal pro Woche).
                # tm_wday: Mo=0..So=6.
                if time.localtime().tm_wday == 6:
                    print("[live-state] Sonntag-Stream-Ende -> WEEK_HIGHLIGHTS", flush=True)
                    try:
                        await _generate_week_highlights_summary(days=7, reason="sunday-auto")
                    except Exception as e:
                        print(f"[live-state] week-highlights err: {e}", flush=True)
            elif now_live and was_live:
                # Game/Category-Wechsel waehrend Stream — Murdock kommentiert + Marker.
                s = d[0]
                new_game = s.get("game_name", "")
                old_game = _stream_live_state.get("game", "")
                if new_game and new_game != old_game:
                    print(f"[live-state] CATEGORY CHANGE: {old_game!r} -> {new_game!r}", flush=True)
                    _stream_live_state["game"] = new_game
                    _stream_live_state["title"] = s.get("title", _stream_live_state.get("title", ""))
                    try:
                        emit_event("category_change", {"old": old_game, "new": new_game})
                    except Exception as e:
                        print(f"[live-state-emit] err: {e}", flush=True)
                    try:
                        await _announce_category_change(old_game, new_game)
                    except Exception as e:
                        print(f"[live-state] announce err: {e}", flush=True)
                    try:
                        await create_stream_marker(f"Game-Wechsel: {new_game}")
                    except Exception as e:
                        print(f"[live-state] marker err: {e}", flush=True)
        except Exception as e:
            print(f"[live-state] err: {e}", flush=True)


# ----- Loyalty-Streak -----
def loyalty_track_attendance(username: str):
    """Inkrementiert stream_count nur 1x pro Stream pro User."""
    uname = username.lower()
    if uname in _stream_attendance_session:
        return
    if not _stream_live_state["live"]:
        return  # nur waehrend Stream
    _stream_attendance_session.add(uname)
    now = int(time.time())
    with _db_lock:
        _db.execute(
            "UPDATE chat_users SET stream_count = stream_count + 1, last_stream_seen = ? WHERE username = ?",
            (now, uname),
        )


def loyalty_top(limit: int = 10) -> str:
    """Liefert Top-Loyalty-User als Text-Liste."""
    with _db_lock:
        rows = _db.execute(
            "SELECT username, stream_count, interaction_count FROM chat_users "
            "WHERE stream_count > 0 ORDER BY stream_count DESC, interaction_count DESC LIMIT ?",
            (limit,),
        ).fetchall()
    if not rows:
        return "Noch keine Loyalty-Daten — niemand wurde wiederholt erfasst."
    lines = [f"Top-{len(rows)} Loyalty-Streak:"]
    for i, (u, sc, ic) in enumerate(rows, 1):
        lines.append(f"{i}. @{u} — {sc} Streams, {ic} Interaktionen")
    return "\n".join(lines)


# ----- Fokus / Lurker-Mode -----
def focus_mode_set(state: str) -> str:
    """Schaltet Fokus-Mode: weniger Sprach-Ausgabe, weniger Auto-Greet, Murdock
    bleibt zurueckhaltend. state = on/off/status."""
    global _focus_mode_active
    s = (state or "").lower().strip()
    if s in ("on", "an", "start"):
        _focus_mode_active = True
        return f"Fokus-Mode an, {USER_ADDRESS}. Halte mich zurueck."
    if s in ("off", "aus", "stop"):
        _focus_mode_active = False
        return f"Fokus-Mode aus, {USER_ADDRESS}. Wieder voll dabei."
    return f"Fokus-Mode {'an' if _focus_mode_active else 'aus'}."


# ----- Chatter-Bot-Befehle (!uptime, !followage, !title, !song, !quote) -----
_bot_cmd_last: dict[str, float] = {}


async def _bot_cmd_uptime(username: str, args: str):
    h = _helix_headers()
    if not h or not _twitch_chat:
        return
    try:
        r = await http.get(
            f"https://api.twitch.tv/helix/streams?user_id={TWITCH_BROADCASTER_ID}",
            headers=h, timeout=8,
        )
        d = r.json().get("data", [])
        if not d:
            _twitch_chat.send_message(f"@{username} Stream ist offline.")
            return
        from datetime import datetime, timezone
        started = datetime.fromisoformat(d[0]["started_at"].replace("Z", "+00:00"))
        delta = datetime.now(timezone.utc) - started
        mins = int(delta.total_seconds() / 60)
        h_, m_ = mins // 60, mins % 60
        msg = f"@{username} Stream laeuft seit {h_}h {m_}min." if h_ else f"@{username} Stream laeuft seit {m_}min."
        _twitch_chat.send_message(msg)
    except Exception as e:
        print(f"[!uptime] err: {e}", flush=True)


async def _bot_cmd_title(username: str, args: str):
    h = _helix_headers()
    if not h or not _twitch_chat:
        return
    try:
        r = await http.get(
            f"https://api.twitch.tv/helix/channels?broadcaster_id={TWITCH_BROADCASTER_ID}",
            headers=h, timeout=8,
        )
        d = r.json().get("data", [])
        if not d:
            return
        title = d[0].get("title", "?")
        game = d[0].get("game_name", "?")
        _twitch_chat.send_message(f"@{username} Titel: '{title}' - Kategorie: {game}")
    except Exception as e:
        print(f"[!title] err: {e}", flush=True)


async def _bot_cmd_followage(username: str, args: str):
    h = _helix_headers()
    if not h or not _twitch_chat:
        return
    target = (args or "").strip().lstrip("@") or username
    try:
        user_id = await _resolve_user_id(target)
        if not user_id:
            _twitch_chat.send_message(f"@{username} User @{target} nicht gefunden.")
            return
        r = await http.get(
            f"https://api.twitch.tv/helix/channels/followers?broadcaster_id={TWITCH_BROADCASTER_ID}&user_id={user_id}",
            headers=h, timeout=8,
        )
        d = r.json().get("data", [])
        if not d:
            _twitch_chat.send_message(f"@{target} folgt noch nicht.")
            return
        from datetime import datetime, timezone
        followed = datetime.fromisoformat(d[0]["followed_at"].replace("Z", "+00:00"))
        days = int((datetime.now(timezone.utc) - followed).days)
        if days >= 365:
            unit = f"{days // 365} Jahr{'e' if days // 365 != 1 else ''}, {(days % 365) // 30} Monate"
        elif days >= 30:
            unit = f"{days // 30} Monate"
        else:
            unit = f"{days} Tage"
        _twitch_chat.send_message(f"@{target} folgt seit {unit}.")
    except Exception as e:
        print(f"[!followage] err: {e}", flush=True)


async def _bot_cmd_song(username: str, args: str):
    if not _twitch_chat:
        return
    # Versuche Windows Global Media Transport Controls (winrt)
    track_info = None
    try:
        from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as Mgr
        mgr = await Mgr.request_async()
        sess = mgr.get_current_session()
        if sess:
            props = await sess.try_get_media_properties_async()
            track_info = f"{props.artist} - {props.title}".strip(" -")
    except Exception:
        pass
    if track_info:
        _twitch_chat.send_message(f"@{username} laeuft gerade: {track_info}")
    else:
        _twitch_chat.send_message(f"@{username} (Now-Playing-Lookup nicht angebunden)")


async def _bot_cmd_quote(username: str, args: str):
    if not _twitch_chat:
        return
    quotes = _load_quotes()
    if not quotes:
        _twitch_chat.send_message(f"@{username} Noch keine Quotes.")
        return
    arg = (args or "").strip()
    if arg.isdigit():
        n = int(arg)
        match = next((q for q in quotes if q["id"] == n), None)
        if match:
            _twitch_chat.send_message(f"#{match['id']}: '{match['text']}'")
        else:
            _twitch_chat.send_message(f"@{username} Quote #{n} gibt's nicht.")
    else:
        import random
        q = random.choice(quotes)
        _twitch_chat.send_message(f"#{q['id']}: '{q['text']}'")


BOT_COMMAND_HANDLERS = {
    "!uptime":     _bot_cmd_uptime,
    "!title":      _bot_cmd_title,
    "!followage":  _bot_cmd_followage,
    "!song":       _bot_cmd_song,
    "!quote":      _bot_cmd_quote,
}


# ----- Channel-Points-Redemption (EventSub WebSocket) -----
EVENTSUB_DEFAULT_WSS = "wss://eventsub.wss.twitch.tv/ws"


async def react_to_redemption(username: str, reward_title: str, user_input: str, cost: int):
    """Channel-Points-Einloesung: Murdock formuliert kurze, personalisierte Reaktion
    (laut + im Chat). Mirror von react_to_donation, aber fuer Custom Rewards."""
    ctx = (
        f"@{username} hat den Channel-Points-Reward '{reward_title}' eingeloest "
        f"({cost} Punkte). User-Input: {user_input!r}"
    )
    sys = (
        "Du bist Murdock Dunkin, Streaming-Sidekick von Locke. Reagiere kurz "
        "(1-2 Saetze, max 22 Worte) auf die Einloesung. Sprich @username an, "
        "nimm den User-Input ernst falls vorhanden, sonst kommentiere den Reward "
        "selbst. KEIN 'Bro', kein Markdown, keine Emojis. Umlaute als ü/ä/ö/ß."
    )
    try:
        resp = await ai.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=120,
            system=sys,
            messages=[{"role": "user", "content": ctx}],
        )
        line = resp.content[0].text.strip()
        audio = await synthesize_speech(line)
        await broadcast({
            "type": "response",
            "text": line,
            "audio": base64.b64encode(audio).decode("utf-8") if audio else "",
            "audio_format": tts_audio_format(),
        })
        if _twitch_chat:
            _twitch_chat.send_message(line)
        print(f"[redemption] {username} -> {reward_title}: {line[:80]}", flush=True)
    except Exception as e:
        print(f"[redemption] err: {e}", flush=True)


async def _eventsub_subscribe(session_id: str) -> bool:
    """POST /helix/eventsub/subscriptions fuer channel_points_redemption.add.
    Gibt True zurueck wenn HTTP 202 (akzeptiert)."""
    h = _helix_headers()
    if not h:
        print("[eventsub] subscribe abort — Helix-Header fehlen", flush=True)
        return False
    body = {
        "type": "channel.channel_points_custom_reward_redemption.add",
        "version": "1",
        "condition": {"broadcaster_user_id": TWITCH_BROADCASTER_ID},
        "transport": {"method": "websocket", "session_id": session_id},
    }
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(
                "https://api.twitch.tv/helix/eventsub/subscriptions",
                headers=h, json=body,
            )
        if r.status_code == 202:
            print(f"[eventsub] subscribed: redemption.add (session {session_id[:8]}...)", flush=True)
            return True
        print(f"[eventsub] subscribe failed {r.status_code}: {r.text[:200]}", flush=True)
        return False
    except Exception as e:
        print(f"[eventsub] subscribe err: {e}", flush=True)
        return False


async def _eventsub_handle_message(msg: dict) -> str | None:
    """Verarbeitet eine WebSocket-Message. Gibt eine Reconnect-URL zurueck wenn
    session_reconnect, sonst None."""
    meta = msg.get("metadata") or {}
    payload = msg.get("payload") or {}
    mtype = meta.get("message_type")
    if mtype == "session_welcome":
        sess = (payload.get("session") or {})
        sid = sess.get("id")
        if sid:
            await _eventsub_subscribe(sid)
        return None
    if mtype == "session_keepalive":
        return None
    if mtype == "session_reconnect":
        sess = (payload.get("session") or {})
        return sess.get("reconnect_url")
    if mtype == "revocation":
        sub = (payload.get("subscription") or {})
        print(f"[eventsub] subscription revoked: {sub.get('type')} ({sub.get('status')})", flush=True)
        return None
    if mtype == "notification":
        sub = (payload.get("subscription") or {})
        ev = (payload.get("event") or {})
        if sub.get("type") == "channel.channel_points_custom_reward_redemption.add":
            reward_obj = ev.get("reward") or {}
            if TWITCH_TTS_REWARD_ID and reward_obj.get("id") != TWITCH_TTS_REWARD_ID:
                return None
            user = ev.get("user_name") or ev.get("user_login") or "unbekannt"
            reward = reward_obj.get("title") or "Reward"
            cost = reward_obj.get("cost") or 0
            user_input = (ev.get("user_input") or "")
            await react_to_redemption(user, reward, user_input, cost)
        return None
    return None


async def _eventsub_loop():
    """EventSub WebSocket-Client: connectet wss://eventsub.wss.twitch.tv/ws,
    abonniert channel.channel_points_custom_reward_redemption.add und routet
    Events an react_to_redemption. Auto-Reconnect mit Exponential-Backoff,
    behandelt session_reconnect ohne Lueke."""
    if not TWITCH_EVENTSUB_USER_TOKEN:
        print("[eventsub] disabled — twitch_eventsub_user_token nicht gesetzt", flush=True)
        return
    if not _helix_headers():
        print("[eventsub] disabled — Helix-Config unvollstaendig (token/client_id/broadcaster_id)", flush=True)
        return
    url = EVENTSUB_DEFAULT_WSS
    backoff = 1
    while True:
        try:
            print(f"[eventsub] connecting {url}", flush=True)
            async with websockets.connect(url, ping_interval=None, max_size=2**20) as ws:
                backoff = 1
                reconnect_url: str | None = None
                async for raw in ws:
                    try:
                        msg = json.loads(raw)
                    except Exception:
                        continue
                    new_url = await _eventsub_handle_message(msg)
                    if new_url:
                        reconnect_url = new_url
                        break
                if reconnect_url:
                    url = reconnect_url
                    continue
                # Connection closed without reconnect URL → fall through to reconnect
                url = EVENTSUB_DEFAULT_WSS
        except Exception as e:
            print(f"[eventsub] loop err: {e} — retry in {backoff}s", flush=True)
            url = EVENTSUB_DEFAULT_WSS
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, 60)


def set_persona(state: str) -> str:
    """Voice-Persona-Switch: modifiziert die Tonalitaet des Systemprompts.
    Werte: 'casual' (default) oder 'formal'."""
    global _voice_persona
    s = (state or "").lower().strip()
    if s in ("casual", "locker", "default", "normal"):
        _voice_persona = "casual"
        return f"Persona auf locker, {USER_ADDRESS}."
    if s in ("formal", "formell", "buero", "business"):
        _voice_persona = "formal"
        return f"Persona auf formell, {USER_ADDRESS}."
    if s in ("status", ""):
        return f"Persona ist gerade {_voice_persona}, {USER_ADDRESS}."
    return f"Persona-Wert '{s}' kenne ich nicht. Sag casual oder formal."


def cbt_step(payload: str) -> str:
    """CBT-Reflexions-Modus state machine. payload kann 'start' / 'cancel' /
    User-Antwort sein. Step-Reihenfolge in CBT_STEPS."""
    global _cbt_state
    p = (payload or "").strip()
    if p.lower() in ("cancel", "abbruch", "stop"):
        _cbt_state = None
        return f"CBT-Modus abgebrochen, {USER_ADDRESS}."
    if not _cbt_state or p.lower() in ("start", "anfang", "neu"):
        _cbt_state = {"step_idx": 0, "started_ts": int(time.time()), "answers": {}}
        first_q = CBT_STEPS[0][1]
        return f"CBT-Modus an, {USER_ADDRESS}. {first_q}"
    # Aktive Session — Antwort speichern + naechste Frage
    idx = _cbt_state["step_idx"]
    if idx < len(CBT_STEPS):
        key = CBT_STEPS[idx][0]
        _cbt_state["answers"][key] = p
        _cbt_state["step_idx"] += 1
    if _cbt_state["step_idx"] >= len(CBT_STEPS):
        # Komplett — Vault-Eintrag schreiben
        ans = _cbt_state["answers"]
        try:
            block = (
                f"## CBT-Reflexion {time.strftime('%Y-%m-%d %H:%M')}\n\n"
                + "\n".join(f"**{label}:** {ans.get(key,'')}" for key, label in CBT_STEPS)
                + "\n"
            )
            append_journal("selbst", block)
        except Exception as e:
            print(f"[cbt] save err: {e}", flush=True)
        _cbt_state = None
        balanced = ans.get("balanced", "")
        action = ans.get("action", "")
        return (
            f"Reflexion gespeichert, {USER_ADDRESS}. Ausgewogener Gedanke: '{balanced}'. "
            f"Naechster Schritt: '{action}'."
        )
    # Naechste Frage
    next_q = CBT_STEPS[_cbt_state["step_idx"]][1]
    return next_q


def suggest_routine_from_log() -> str:
    """Liest action_log der letzten 14 Tage. Sucht nach Action-Sequenzen, die
    am selben Wochentag + Stunde mehrfach auftreten. Rueckgabe = roher Text fuer
    Haiku-Summary, der's in eine konkrete 'soll ich Routine bauen?'-Frage formt."""
    cutoff = int(time.time()) - 14 * 86400
    with _db_lock:
        rows = _db.execute(
            "SELECT ts, action_type, payload FROM action_log WHERE ts>=? ORDER BY ts ASC",
            (cutoff,),
        ).fetchall()
    if len(rows) < 5:
        return f"Zu wenig Action-Historie ({len(rows)}) fuer Routinen-Erkennung."
    # Bucket nach (weekday, hour) und sammele (action_type, payload-prefix)
    buckets: dict[tuple[int, int], list[tuple[str, str]]] = {}
    for ts, atype, pl in rows:
        lt = time.localtime(ts)
        key = (lt.tm_wday, lt.tm_hour)
        buckets.setdefault(key, []).append((atype, (pl or "")[:40]))
    # Suche Buckets mit mind 3 Auftritten in mehreren Wochen
    candidates = []
    for (wd, hr), items in buckets.items():
        # gruppiere nach action_type
        type_counts: dict[str, int] = {}
        for atype, _ in items:
            type_counts[atype] = type_counts.get(atype, 0) + 1
        for atype, count in type_counts.items():
            if count >= 3:
                wd_name = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"][wd]
                candidates.append(f"{wd_name} {hr:02d}h: {atype} x{count}")
    if not candidates:
        return "Keine wiederkehrenden Action-Muster erkannt."
    return "Wiederkehrende Action-Muster:\n" + "\n".join(candidates[:5])


def suggest_skill_from_log() -> str:
    """Aehnlich Routine-Suggestion, aber sucht wiederkehrende SKILL-Aufrufe
    desselben Skill-Namens — Indikation dass der Skill oft genug genutzt wird,
    dass er als ROUTINE oder weiterentwickelt sein sollte."""
    cutoff = int(time.time()) - 30 * 86400
    with _db_lock:
        rows = _db.execute(
            "SELECT payload, COUNT(*) as c FROM action_log "
            "WHERE ts>=? AND action_type='SKILL' "
            "GROUP BY payload ORDER BY c DESC LIMIT 5",
            (cutoff,),
        ).fetchall()
    if not rows:
        return "Keine Skill-Nutzung in den letzten 30 Tagen geloggt."
    parts = ["Top-Skill-Nutzung 30 Tage:"]
    for pl, c in rows:
        parts.append(f"- {pl[:60]}: {c}x")
    return "\n".join(parts)


async def set_twitch_title_category(payload: str) -> str:
    """Twitch Helix API: PATCH /channels?broadcaster_id=... mit title/game_id.
    Braucht broadcaster-token mit channel:manage:broadcast scope.
    Payload: 'title=...; category=...'."""
    if not TWITCH_HELIX_TOKEN or not TWITCH_BROADCASTER_ID or not TWITCH_CLIENT_ID_HEADER:
        return ("Twitch-Title-Setter braucht twitch_helix_token, twitch_broadcaster_id "
                "und twitch_client_id in config.json — derzeit nicht gesetzt.")
    title = ""
    game_name = ""
    for part in payload.split(";"):
        kv = part.strip()
        if kv.startswith("title="):
            title = kv[6:].strip()
        elif kv.startswith("category=") or kv.startswith("game="):
            game_name = kv.split("=", 1)[1].strip()
    if not title and not game_name:
        return "Mindestens title oder category mitgeben."
    headers = {
        "Authorization": f"Bearer {TWITCH_HELIX_TOKEN}",
        "Client-Id": TWITCH_CLIENT_ID_HEADER,
        "Content-Type": "application/json",
    }
    body: dict = {}
    try:
        # Game-Name -> Game-ID aufloesen
        if game_name:
            resp = await http.get(
                "https://api.twitch.tv/helix/games",
                params={"name": game_name}, headers=headers, timeout=10,
            )
            data = resp.json()
            if data.get("data"):
                body["game_id"] = data["data"][0]["id"]
        if title:
            body["title"] = title
        resp = await http.patch(
            f"https://api.twitch.tv/helix/channels?broadcaster_id={TWITCH_BROADCASTER_ID}",
            headers=headers, json=body, timeout=10,
        )
        if resp.status_code in (200, 204):
            return f"Twitch-Channel aktualisiert: title={title!r} category={game_name!r}"
        return f"Twitch-API Fehler {resp.status_code}: {resp.text[:200]}"
    except Exception as e:
        return f"Twitch-API err: {e}"


async def explain_git_diff(target: str) -> str:
    """Liest 'git diff <target>' (default HEAD~1..HEAD) und gibt das raw output
    zurueck — der Outer-Path uebergibt es an die Haiku-Summary-Routine, die's
    erklaert. Repo-Root = Workspace-Verzeichnis von Murdock."""
    import subprocess
    repo_root = os.path.dirname(os.path.abspath(__file__))
    spec = (target or "").strip() or "HEAD~1..HEAD"
    try:
        out = subprocess.run(
            ["git", "-C", repo_root, "diff", spec],
            capture_output=True, text=True, timeout=15, encoding="utf-8", errors="replace",
        )
    except FileNotFoundError:
        return "git ist nicht im PATH."
    except subprocess.TimeoutExpired:
        return "git diff hat zu lange gedauert."
    if out.returncode != 0:
        return f"git diff fehlgeschlagen: {out.stderr.strip()[:300]}"
    diff = out.stdout
    if not diff.strip():
        return f"Kein Diff fuer '{spec}' — nichts geaendert."
    # Auf vernuenftige Groesse kappen damit Haiku nicht im Token-Cap erstickt
    if len(diff) > 8000:
        diff = diff[:8000] + "\n[... gekuerzt]"
    return f"Git-Diff '{spec}':\n\n{diff}"


async def read_game_hud(region: str) -> str:
    """On-demand Vision-Call auf einen Bildschirm-Ausschnitt (Default: Monitor 1
    = oben links, wo bei Locke GTA laeuft). Liefert HUD-Werte (HP/Geld/Wanted/Ort)
    in Murdock-Stil. Gated durch screen_capture-Modul."""
    try:
        from screen_capture import capture_all_monitors
    except Exception as e:
        return f"Screen-Capture-Modul nicht verfuegbar: {e}"
    try:
        loop = asyncio.get_running_loop()
        monitors = await loop.run_in_executor(None, capture_all_monitors)
    except Exception as e:
        return f"Screenshot fehlgeschlagen: {e}"
    if not monitors:
        return "Keine Monitore erkannt."
    # Default: Monitor links-oben (label '1'); falls User explizit Monitor 2/3/4 wollte
    label = (region or "").strip() or "1"
    if label not in monitors:
        # Fallback auf irgendeinen
        label = next(iter(monitors))
    img_bytes = monitors[label]
    sys_prompt = (
        "Du analysierst ein GTA-V-RP-Screenshot. Lies das HUD: HP/Armor/Geld/Wanted-"
        "Level/Mini-Map-Ort. Wenn du was nicht siehst, sag 'unklar'. Antworte als "
        "rohe Datenliste, NICHT in Murdock-Stil — Outer-Path packt's noch in Murdock-Voice."
    )
    try:
        resp = await ai.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=180,
            system=sys_prompt,
            messages=[{
                "role": "user",
                "content": [
                    {"type": "image", "source": {
                        "type": "base64",
                        "media_type": "image/jpeg",
                        "data": base64.b64encode(img_bytes).decode("ascii"),
                    }},
                    {"type": "text", "text": f"GTA HUD von Monitor '{label}'. Roh-Werte bitte."},
                ],
            }],
        )
        return f"Game-HUD Monitor {label}:\n{resp.content[0].text.strip()}"
    except Exception as e:
        return f"Vision-Call fehlgeschlagen: {e}"


def analyze_mood_pattern() -> str:
    """Liest Mood.md und sucht Muster: Wochentag-Verteilung, Trend ueber 30 Tage,
    Niedrig-Cluster. Roh-Output an Haiku-Summary, der's in Murdock-Voice schreibt."""
    if not VAULT_ROOT:
        return "Kein Vault konfiguriert."
    path = os.path.join(VAULT_ROOT, "Murdock Development", "Mood.md")
    if not os.path.exists(path):
        return "Noch keine Mood-Logs vorhanden."
    # Format pro Zeile (Heuristik): 'YYYY-MM-DD | level: N | note...'
    line_re = re.compile(r"(\d{4}-\d{2}-\d{2}).*?(\d+)")
    entries: list[tuple[str, int, int]] = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f.readlines():
                m = line_re.search(line)
                if not m:
                    continue
                d, lvl = m.group(1), int(m.group(2))
                if not 1 <= lvl <= 10:
                    continue
                try:
                    wd = time.strptime(d, "%Y-%m-%d").tm_wday
                except ValueError:
                    continue
                entries.append((d, lvl, wd))
    except Exception as e:
        return f"Mood-Read err: {e}"
    if len(entries) < 5:
        return f"Nur {len(entries)} Mood-Eintraege — zu wenig fuer Muster."
    # Wochentag-Verteilung
    wd_names = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]
    wd_buckets: dict[int, list[int]] = {i: [] for i in range(7)}
    for _, lvl, wd in entries:
        wd_buckets[wd].append(lvl)
    wd_avg = {wd_names[i]: round(sum(v) / len(v), 1) for i, v in wd_buckets.items() if v}
    # Trend letzte 7 vs letzte 30 Tage (mittlerer Level)
    last7 = entries[-7:]
    last30 = entries[-30:]
    avg7 = sum(l for _, l, _ in last7) / len(last7)
    avg30 = sum(l for _, l, _ in last30) / len(last30)
    trend = "+" if avg7 > avg30 else "-" if avg7 < avg30 else "="
    # Niedrige Cluster
    lows = [d for d, lvl, _ in entries if lvl <= 4]
    parts = [
        f"Mood-Analyse ({len(entries)} Eintraege):",
        f"- Schnitt letzte 7 Tage: {avg7:.1f} | letzte 30: {avg30:.1f} ({trend})",
        f"- Wochentag-Schnitt: {wd_avg}",
        f"- Niedrige Tage (<=4): {len(lows)}" + (f" zuletzt {lows[-3:]}" if lows else ""),
    ]
    return "\n".join(parts)


def _today_journal_summary() -> str:
    """Zaehlt Journal-Eintraege die heute geschrieben wurden. Heuristik: Eintrag-
    Lines mit dem heutigen Datum drin."""
    if not DEV_FOLDER or not os.path.isdir(DEV_FOLDER):
        return "(kein Vault)"
    today = time.strftime("%Y-%m-%d")
    counts = {}
    for key, fname in JOURNAL_FILES.items():
        path = os.path.join(DEV_FOLDER, fname)
        if not os.path.exists(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                content = f.read()
            n = content.count(today)
            if n > 0:
                counts[key] = n
        except Exception:
            pass
    if not counts:
        return "heute noch keine Journal-Eintraege"
    return ", ".join(f"{k}:{v}" for k, v in counts.items())


def _today_message_count(session: str = "user_local") -> int:
    """Anzahl Messages dieses Sessions die heute (lokale Zeit) eingegangen sind."""
    today_start = int(time.mktime(time.strptime(time.strftime("%Y-%m-%d"), "%Y-%m-%d")))
    with _db_lock:
        row = _db.execute(
            "SELECT COUNT(*) FROM messages WHERE session_id=? AND ts>=?",
            (session, today_start),
        ).fetchone()
    return row[0] if row else 0


async def get_self_status(scope: str) -> str:
    """Diagnostics-Report. scope='today' fuer Tagesaktivitaet, sonst Module-Health.
    Gibt rohen Datenblock zurueck — der Outer-Path uebergibt ihn an die Haiku-
    Summary-Routine, die Murdock-Style draus macht."""
    s = (scope or "").lower().strip()
    parts = []
    if s in ("today", "heute", "tag"):
        parts.append(f"Heutige Murdock-Statistik:")
        parts.append(f"- Voice-Messages heute: {_today_message_count('user_local')}")
        parts.append(f"- Twitch-Chat-Messages heute: {_today_message_count('twitch_chat')}")
        parts.append(f"- Journal-Eintraege heute: {_today_journal_summary()}")
        parts.append(f"- Stream-Brain: {'an' if _stream_brain_active else 'aus'}")
        parts.append(f"- Session-Highlights gesammelt: {len(_session_highlights)}")
    else:
        parts.append("Murdock-Status:")
        parts.append(f"- Stream-Brain: {'an' if _stream_brain_active else 'aus'}")
        parts.append(f"- Aktive Timer: {len(_active_timers)}")
        try:
            with _reminders_lock:
                reminders = _load_reminders()
            parts.append(f"- Pending Reminders: {len(reminders)}")
        except Exception:
            parts.append(f"- Pending Reminders: ?")
        try:
            db_size = os.path.getsize(CONVERSATIONS_DB)
            with _db_lock:
                msg_count = _db.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            parts.append(f"- Conversation-DB: {db_size//1024} KB, {msg_count} Messages total")
        except Exception:
            pass
        parts.append(f"- OBS verbunden: {'ja' if _obs_client else 'nein'}")
        parts.append(f"- Twitch verbunden: {'ja' if _twitch_chat else 'nein'}")
        parts.append(f"- Session-Highlights: {len(_session_highlights)}")
        parts.append(f"- Geladene Skills: {len(SKILLS)} | Routinen: {len(ROUTINES)} | Workflows: {len(WORKFLOWS)}")
    return "\n".join(parts)


_SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")


def create_skill(payload: str) -> str:
    """Erstellt einen neuen Skill aus Sprachbefehl. Payload-Format:
    'name | beschreibung was der Skill machen soll'.
    Schreibt .claude/skills/<name>/SKILL.md mit Murdock-formatierter Vorlage.
    Vorhandene Skills werden NICHT ueberschrieben (Schutz)."""
    if "|" not in payload:
        return "Format: CREATE_SKILL name | beschreibung. Beispiel: stream-titel | generiert Twitch-Titel aus aktuellem Spiel"
    name_raw, _, desc = payload.partition("|")
    name = name_raw.strip().lower().replace(" ", "-")
    desc = desc.strip()
    if not _SKILL_NAME_RE.match(name):
        return f"Skill-Name '{name}' nicht erlaubt — nur a-z, 0-9, Bindestrich, max 40 Zeichen."
    if not desc:
        return "Skill-Beschreibung fehlt nach dem |"
    skill_dir = os.path.join(SKILLS_DIR, name)
    skill_path = os.path.join(skill_dir, "SKILL.md")
    if os.path.exists(skill_path):
        return f"Skill '{name}' existiert schon. Loesch ihn manuell falls du ihn neu willst."
    try:
        os.makedirs(skill_dir, exist_ok=True)
        content = (
            f"---\n"
            f"name: {name}\n"
            f"description: {desc}\n"
            f"---\n\n"
            f"# {name}\n\n"
            f"## Zweck\n{desc}\n\n"
            f"## Wann auswaehlen\n"
            f"Wenn der User explizit nach diesem Skill fragt oder eine Situation beschreibt "
            f"die zu '{desc}' passt.\n\n"
            f"## Was du tust\n"
            f"1. Lies den Kontext den der User dir gibt\n"
            f"2. Liefere {USER_NAME} ein 1-3-Saetze-Resultat im Murdock-Stil\n"
            f"3. Sprich {USER_NAME} als '{USER_ADDRESS}' an\n\n"
            f"## Output-Format\n"
            f"Reine Sprache, keine Tags, kein Markdown. Direkt vorlesbar.\n\n"
            f"## Beispiele\n"
            f"(Hier kannst du selbst Beispiele eintragen wenn der Skill mehrfach genutzt wurde.)\n"
        )
        with open(skill_path, "w", encoding="utf-8") as f:
            f.write(content)
        # Hot-reload Skills-Dict
        global SKILLS
        SKILLS = load_skills()
        return f"Skill '{name}' angelegt unter .claude/skills/{name}/SKILL.md"
    except Exception as e:
        return f"Konnte Skill nicht anlegen: {e}"


async def execute_routine(name: str) -> str:
    """Fuehrt eine vordefinierte Action-Sequenz aus routines.json aus.
    Stoppt bei keinem Step (resilient), berichtet aber Fehler. Recursion-Schutz:
    Routinen duerfen keine ROUTINE-Steps enthalten (sonst Endlosloop)."""
    n = (name or "").strip().lower()
    routine = ROUTINES.get(n)
    if not routine:
        return f"Routine '{n}' kenne ich nicht."
    steps = routine.get("steps", [])
    if not steps:
        return f"Routine '{n}' ist leer."
    fails = []
    for step in steps:
        atype = step.get("action", "").upper()
        if atype == "ROUTINE":
            fails.append(f"{atype}: nested routines verboten")
            continue
        try:
            await execute_action({"type": atype, "payload": step.get("payload", "")})
        except Exception as e:
            fails.append(f"{atype}: {e}")
    if fails:
        return f"Routine '{n}' teilweise: " + "; ".join(fails)
    return ""  # silent — Murdock's pre-action sentence is enough


# ===== Hybrid Agentic-Path (Tool Use API fuer Multi-Step-Plans) =====
PLANNER_TRIGGERS_RE = re.compile(
    r"\b(plane(\s|:)|plan:|nacheinander|schritt fuer schritt|"
    r"alles vorbereiten|alles starten|bereite\s+(alles|den\s+stream)\s+vor|"
    r"komplettes\s+setup|stream(-)?setup|setup\s+wie\s+immer|"
    r"automatisch\s+vorbereiten|"
    r"(starte|mach|setze|fahr)\s+.{0,30}\s+wie\s+immer|"
    # Layer 31: Research/Vault-Multi-Step-Anker
    r"recherchier(e|st)|finde\s+(alles|raus)\s+(was|ueber|zu)|"
    r"such\s+(was|alles)\s+zu|"
    r"schau\s+(im\s+vault|in\s+den\s+notes|in\s+meine\s+notes)\s+(was|nach)|"
    r"vergleich\s+.{0,30}\s+mit|"
    r"fass\s+(alle|alles)\s+.{0,40}\s+(zusammen|in\s+ne\s+note))",
    re.IGNORECASE,
)
PLANNER_MAX_STEPS = 8


def _should_use_planner(text: str) -> bool:
    """Trigger fuer den Agentic-Pfad. Bewusst restriktiv — nur bei expliziten
    Plan-Phrasen, damit Smalltalk weiterhin den schnellen Streaming-Pfad nimmt."""
    if not text or len(text) < 8:
        return False
    if PLANNER_TRIGGERS_RE.search(text):
        return True
    # Erweiterter Modus: mehrteilige Auftraege erkennen, auch ohne Signalwort.
    # Der Agentic-Pfad ist genau einmal gelaufen, weil die Regex zu eng war.
    if tunable_get("planner_mode_open", 1.0) < 0.5:
        return False
    low = text.lower()
    if len(low) < 25:
        return False
    verbs = len(re.findall(
        r"\b(mach|schreib|such|schau|setz|starte|oeffne|erstell|leg|pack|"
        r"trag|hol|check|pruef|aktualisier|verschieb|loesch|kopier|zeig)\w*\b", low))
    joiner = bool(re.search(r"\b(und dann|danach|anschliessend|ausserdem|"
                             r"zusaetzlich|und schreib|und leg|und setz|und mach)\b", low))
    return verbs >= 2 and joiner


# Tool-Schemas — Subset der ACTIONs, die in Multi-Step-Plans Sinn machen.
# Jede Tool-Definition mappt 1:1 auf eine ACTION; _planner_dispatch baut den
# payload-String aus tool_input und ruft execute_action.
PLANNER_TOOLS: list[dict] = [
    {
        "name": "stream_marker",
        "description": "Setzt einen Twitch-VOD-Marker (Bookmark) an der aktuellen Stream-Position.",
        "input_schema": {
            "type": "object",
            "properties": {"description": {"type": "string", "description": "Kurze Beschreibung (max 140 Zeichen)"}},
            "required": ["description"],
        },
    },
    {
        "name": "stream_title_set",
        "description": "Aendert den Twitch-Stream-Titel.",
        "input_schema": {
            "type": "object",
            "properties": {"title": {"type": "string"}},
            "required": ["title"],
        },
    },
    {
        "name": "stream_game_set",
        "description": "Aendert die Twitch-Stream-Category (Spiel).",
        "input_schema": {
            "type": "object",
            "properties": {"game_name": {"type": "string"}},
            "required": ["game_name"],
        },
    },
    {
        "name": "obs_command",
        "description": "Steuert OBS Studio. Subcommands: 'scene NAME', 'mic mute|unmute|toggle', 'record start|stop|toggle', 'stream start|stop|toggle', 'source NAME show|hide|toggle'.",
        "input_schema": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
        },
    },
    {
        "name": "create_clip",
        "description": "Erstellt einen Twitch-Clip (letzte ~30s).",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "commercial",
        "description": "Startet eine Twitch-Werbe-Pause (30/60/90/120/150/180s).",
        "input_schema": {
            "type": "object",
            "properties": {"seconds": {"type": "integer", "description": "30-180"}},
            "required": ["seconds"],
        },
    },
    {
        "name": "poll_create",
        "description": "Erstellt eine Twitch-Umfrage.",
        "input_schema": {
            "type": "object",
            "properties": {
                "question": {"type": "string"},
                "options": {"type": "array", "items": {"type": "string"}, "minItems": 2, "maxItems": 5},
                "duration_secs": {"type": "integer", "description": "15-1800, default 120"},
            },
            "required": ["question", "options"],
        },
    },
    {
        "name": "prediction_create",
        "description": "Erstellt eine Twitch-Channel-Points-Wette.",
        "input_schema": {
            "type": "object",
            "properties": {
                "question": {"type": "string"},
                "outcomes": {"type": "array", "items": {"type": "string"}, "minItems": 2, "maxItems": 10},
                "window_secs": {"type": "integer", "description": "30-1800, default 120"},
            },
            "required": ["question", "outcomes"],
        },
    },
    {
        "name": "schedule_add",
        "description": "Traegt einen Stream-Termin in den Twitch-Schedule ein.",
        "input_schema": {
            "type": "object",
            "properties": {
                "weekday": {"type": "string", "description": "montag/dienstag/mittwoch/donnerstag/freitag/samstag/sonntag"},
                "time": {"type": "string", "description": "HH:MM"},
                "duration_min": {"type": "integer"},
                "game_name": {"type": "string"},
                "title": {"type": "string"},
            },
            "required": ["weekday", "time", "duration_min"],
        },
    },
    {
        "name": "search_knowledge",
        "description": "BM25-Volltext-Suche ueber Vault + Stream-Digests + Tages-Journal + Quotes + Chatter-Notes.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "top_n": {"type": "integer", "description": "1-10, default 5"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "journal_note",
        "description": "Eintrag ins Tages-Log (Locke-persoenliches Tagesgedaechtnis).",
        "input_schema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "remember_user",
        "description": "Long-Term-Memory zu einem Chatter speichern.",
        "input_schema": {
            "type": "object",
            "properties": {
                "username": {"type": "string"},
                "note": {"type": "string"},
            },
            "required": ["username", "note"],
        },
    },
    {
        "name": "wheel_pick",
        "description": "Random-Pick aus aktiven Chattern fuer Giveaways.",
        "input_schema": {
            "type": "object",
            "properties": {
                "count": {"type": "integer", "description": "Anzahl Picks, default 1"},
                "window_min": {"type": "integer", "description": "Minuten Aktivitaets-Fenster, default 5"},
            },
        },
    },
    {
        "name": "focus_mode",
        "description": "Schaltet Murdocks Fokus-Mode (zurueckhaltender). state: on/off/status.",
        "input_schema": {
            "type": "object",
            "properties": {"state": {"type": "string"}},
            "required": ["state"],
        },
    },
    {
        "name": "say",
        "description": "Spricht einen kurzen Satz laut auf dem Stream und postet ihn ggf. im Chat. Verwende dies fuer Zwischen-Ansagen waehrend dem Plan (z.B. 'Stream startet jetzt').",
        "input_schema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "vault_search",
        "description": "Semantic search im Obsidian-Vault (Embedding-basiert). Liefert Top-5 thematisch passende Notes mit Snippet.",
        "input_schema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    },
    {
        "name": "vault_wikilink",
        "description": "Findet [[topic]]-Note im Vault + alle Backlinks (Notes die [[topic]] linken).",
        "input_schema": {
            "type": "object",
            "properties": {"topic": {"type": "string"}},
            "required": ["topic"],
        },
    },
    {
        "name": "atomic_note",
        "description": "Erzeugt Atomic-Note im Vault-Inbox-Folder mit Frontmatter, Tags, Wikilinks zu verwandten Notes.",
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "body": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "links": {"type": "array", "items": {"type": "string"},
                            "description": "Wikilink-Titel anderer Notes"},
            },
            "required": ["title", "body"],
        },
    },
    {
        "name": "recall",
        "description": "Sucht in der Conversation-History (FTS5) nach thematisch passenden frueheren Gespraechen.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "description": "default 8"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_web",
        "description": "Web-Suche + Lese-Inhalt der ersten Treffer-Seite (Playwright-gerendert). Fuer Recherche, aktuelles Wissen.",
        "input_schema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    },
    {
        "name": "browse_url",
        "description": "Oeffnet eine konkrete URL und liest deren Inhalt (Playwright). Nutze nach search_web fuer Deep-Read.",
        "input_schema": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
    },
]


def _planner_dispatch(name: str, tool_input: dict) -> tuple[str, str]:
    """Map tool_use -> ACTION-name + payload-string. Gibt (action_type, payload).
    Tools die keine ACTION sind (z.B. 'say') werden vom Caller gesondert behandelt."""
    if name == "stream_marker":
        return "STREAM_MARKER", str(tool_input.get("description", ""))
    if name == "stream_title_set":
        return "STREAM_TITLE", str(tool_input.get("title", ""))
    if name == "stream_game_set":
        return "STREAM_GAME", str(tool_input.get("game_name", ""))
    if name == "obs_command":
        return "OBS", str(tool_input.get("command", ""))
    if name == "create_clip":
        return "CLIP", ""
    if name == "commercial":
        return "COMMERCIAL", str(tool_input.get("seconds", 60))
    if name == "poll_create":
        opts = tool_input.get("options") or []
        dur = tool_input.get("duration_secs")
        parts = [str(tool_input.get("question", ""))] + [str(o) for o in opts]
        if dur:
            parts.append(str(dur))
        return "POLL", " | ".join(parts)
    if name == "prediction_create":
        outs = tool_input.get("outcomes") or []
        win = tool_input.get("window_secs")
        parts = [str(tool_input.get("question", ""))] + [str(o) for o in outs]
        if win:
            parts.append(str(win))
        return "PREDICTION", " | ".join(parts)
    if name == "schedule_add":
        parts = [
            str(tool_input.get("weekday", "")),
            str(tool_input.get("time", "")),
            str(tool_input.get("duration_min", "")),
        ]
        if tool_input.get("game_name"):
            parts.append(str(tool_input["game_name"]))
        if tool_input.get("title"):
            parts.append(str(tool_input["title"]))
        return "SCHEDULE", " | ".join(parts)
    if name == "search_knowledge":
        q = str(tool_input.get("query", ""))
        n = tool_input.get("top_n")
        return "SEARCH_KNOWLEDGE", (f"{q} | {n}" if n else q)
    if name == "journal_note":
        return "JOURNAL_NOTE", str(tool_input.get("text", ""))
    if name == "remember_user":
        return "REMEMBER_USER", f"{tool_input.get('username', '')} | {tool_input.get('note', '')}"
    if name == "wheel_pick":
        c = tool_input.get("count")
        w = tool_input.get("window_min")
        if w:
            return "WHEEL", f"{c or 1} | {w}"
        return "WHEEL", str(c) if c else ""
    if name == "focus_mode":
        return "FOCUS_MODE", str(tool_input.get("state", "status"))
    if name == "vault_search":
        return "VAULT_SEARCH", str(tool_input.get("query", ""))
    if name == "vault_wikilink":
        return "VAULT_WIKILINK", str(tool_input.get("topic", ""))
    if name == "atomic_note":
        parts = [
            str(tool_input.get("title", "")),
            str(tool_input.get("body", "")),
        ]
        if tool_input.get("tags"):
            parts.append(",".join(str(t) for t in tool_input["tags"]))
        if tool_input.get("links"):
            parts.append(",".join(str(l) for l in tool_input["links"]))
        return "ATOMIC_NOTE", " | ".join(parts)
    if name == "recall":
        q = str(tool_input.get("query", ""))
        n = tool_input.get("limit")
        return "RECALL", f"{q}|{n}" if n else q
    if name == "search_web":
        return "SEARCH", str(tool_input.get("query", ""))
    if name == "browse_url":
        return "BROWSE", str(tool_input.get("url", ""))
    return "", ""


PLANNER_SYSTEM_PROMPT = (
    "Du bist Murdock Dunkin im PLANNER-Modus. Locke hat dir ein komplexes Ziel "
    "gegeben — zerlege es in konkrete Tool-Calls und exekutiere sie. "
    "WICHTIG:\n"
    "- Rufe Tools direkt auf, nicht ueber [ACTION:...]-Tags.\n"
    "- Mehrere Tools in einer Runde sind erlaubt, wenn sie unabhaengig sind.\n"
    "- Nach Tool-Results: wenn was offen ist, naechste Tool-Calls. Wenn fertig: "
    "kurzer Status-Satz (max 22 Worte) zum Abschluss, KEIN weiteres Tool.\n"
    "- Nutze 'say' fuer Zwischen-Ansagen waehrend dem Plan, falls relevant.\n"
    "- Bei Unsicherheit: fragend und kurz, kein Spam.\n"
    "- Kein 'Bro', kein Markdown, keine Emojis. Umlaute als ü/ä/ö/ß."
)


async def _process_message_agentic(session_id: str, user_text: str) -> None:
    """Hybrid-Pfad: Anthropic Tool Use API in einer Loop. Modell ruft Tools,
    Server fuehrt sie aus, Modell entscheidet weiter (max PLANNER_MAX_STEPS).
    Am Ende wird der finale Text-Response gesprochen + im Transcript ausgegeben.

    Layer 31: cost-gated, usage-logged, agent_run_log fuer Observability."""
    # Cost-Gate vor dem Start (Planner ist teuer — bis zu 10 LLM-Calls)
    exceeded, gate_reason = is_layer_budget_exceeded("planner")
    if exceeded:
        print(f"[planner] cost-gated: {gate_reason}", flush=True)
        fallback = f"Mein Planungs-Budget ist heute aufgebraucht ({gate_reason}). Frag morgen nochmal."
        try:
            audio = await synthesize_speech(fallback)
            await broadcast({"type": "response", "text": fallback,
                             "audio": base64.b64encode(audio).decode("utf-8") if audio else "",
                             "audio_format": tts_audio_format()})
            append_to_conversation(session_id, "assistant", fallback)
        except Exception:
            pass
        return
    print(f"[planner] start: {user_text[:100]}", flush=True)
    msgs: list[dict] = [{"role": "user", "content": user_text}]
    final_text = ""
    total_input = 0
    total_output = 0
    total_usd = 0.0
    tools_used: list[str] = []
    run_start_ts = int(time.time())
    for step in range(PLANNER_MAX_STEPS):
        try:
            resp = await ai.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=1024,
                system=PLANNER_SYSTEM_PROMPT,
                tools=PLANNER_TOOLS,
                messages=msgs,
            )
            usd = log_api_usage("planner", "claude-haiku-4-5-20251001", resp.usage)
            total_usd += usd
            total_input += int(getattr(resp.usage, "input_tokens", 0) or 0)
            total_output += int(getattr(resp.usage, "output_tokens", 0) or 0)
        except Exception as e:
            print(f"[planner] LLM err: {e}", flush=True)
            final_text = f"Plan abgebrochen: {e}"
            break
        # Sammle Text + Tool-Use-Blocks
        text_parts: list[str] = []
        tool_uses: list[dict] = []
        for block in resp.content:
            if block.type == "text":
                text_parts.append(block.text)
            elif block.type == "tool_use":
                tool_uses.append({"id": block.id, "name": block.name, "input": block.input or {}})
        if text_parts:
            final_text = " ".join(p.strip() for p in text_parts if p.strip()).strip()
        # Wenn keine Tools mehr -> fertig
        if resp.stop_reason == "end_turn" or not tool_uses:
            break
        # Append assistant-Block (mit text + tool_use), dann tool_results-User-Block
        msgs.append({"role": "assistant", "content": [b.model_dump() for b in resp.content]})
        results_blocks: list[dict] = []
        for tu in tool_uses:
            name = tu["name"]
            tinput = tu["input"]
            tools_used.append(name)
            print(f"[planner] step {step + 1} tool: {name} {json.dumps(tinput, ensure_ascii=False)[:120]}", flush=True)
            # 'say' wird inline ausgefuehrt (sprechen + posten), nicht ueber execute_action
            if name == "say":
                txt = str(tinput.get("text", "")).strip()
                if txt:
                    txt_clean = await validate_voice(txt)
                    audio = await synthesize_speech(txt_clean) if txt_clean else b""
                    await broadcast({
                        "type": "response",
                        "text": txt_clean,
                        "audio": base64.b64encode(audio).decode("utf-8") if audio else "",
                        "audio_format": tts_audio_format(),
                    })
                    post_to_twitch(txt_clean)
                results_blocks.append({"type": "tool_result", "tool_use_id": tu["id"], "content": "gesagt."})
                continue
            atype, payload = _planner_dispatch(name, tinput)
            if not atype:
                results_blocks.append({
                    "type": "tool_result", "tool_use_id": tu["id"],
                    "content": f"Unbekanntes Tool: {name}", "is_error": True,
                })
                continue
            try:
                result = await execute_action({"type": atype, "payload": payload})
            except Exception as e:
                result = f"Fehler: {e}"
                results_blocks.append({"type": "tool_result", "tool_use_id": tu["id"], "content": result, "is_error": True})
                continue
            results_blocks.append({"type": "tool_result", "tool_use_id": tu["id"], "content": result or "ok"})
        msgs.append({"role": "user", "content": results_blocks})
    # Abschluss-Satz sprechen
    if final_text:
        cleaned = await validate_voice(final_text)
        if cleaned:
            audio = await synthesize_speech(cleaned)
            await broadcast({
                "type": "response",
                "text": cleaned,
                "audio": base64.b64encode(audio).decode("utf-8") if audio else "",
                "audio_format": tts_audio_format(),
            })
            append_to_conversation(session_id, "assistant", cleaned)
            post_to_twitch(cleaned)
    # Agent-Run-Log persistieren
    try:
        with _db_lock:
            _db.execute(
                "INSERT INTO agent_run_log(ts, session_id, user_text, n_steps, "
                "total_input_tokens, total_output_tokens, total_usd, tools_used, "
                "final_reply, success) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (run_start_ts, session_id, user_text[:400], step + 1,
                 total_input, total_output, total_usd,
                 ",".join(tools_used)[:300], (final_text or "")[:400],
                 1 if final_text and "abgebrochen" not in final_text else 0),
            )
    except Exception as e:
        print(f"[planner] agent_run_log err: {e}", flush=True)
    print(f"[planner] done in {step + 1} step(s), ${total_usd:.4f}, tools={tools_used}", flush=True)


async def _process_message_streaming(session_id: str, history: list, stream_factory, label: str):
    """Streaming pipeline: yield each sentence via the given stream_factory (cloud
    Haiku or local Ollama), synth + broadcast it immediately so playback starts
    before the LLM is finished.

    Returns (full_raw_reply, accumulated_spoken_text, mood_sid, primary_action).
    Action / journal handling is deferred to the caller — same as the non-streaming
    path — so the existing post-processing block continues to work."""
    seq = 0
    spoken_parts: list[str] = []
    full_reply = ""
    mood_sid: int | None = None
    t0 = time.time()
    first_audio_at: float | None = None

    async for ev in stream_factory(history, max_tokens=400, label=label):
        if ev["type"] == "sentence":
            sentence = ev["text"]
            if mood_sid is None and ev.get("mood_sid") is not None:
                mood_sid = ev["mood_sid"]
            sentence = await validate_voice(sentence)
            if not sentence:
                continue
            audio = await synthesize_sentence(sentence, mood_sid=mood_sid)
            if first_audio_at is None:
                first_audio_at = time.time()
                print(f"  [ws-stream] TTFA={first_audio_at - t0:.2f}s seq={seq}", flush=True)
            spoken_parts.append(sentence)
            await broadcast({
                "type": "response",
                "text": sentence,
                "audio": base64.b64encode(audio).decode("utf-8") if audio else "",
                "audio_format": tts_audio_format(),
                "chunk_seq": seq,
            })
            seq += 1
        elif ev["type"] == "done":
            full_reply = ev["text"]

    # Final close-out signal so the frontend knows the assistant message is complete.
    if seq > 0:
        await broadcast({"type": "response_end"})

    spoken_combined = " ".join(spoken_parts).strip()
    if spoken_combined:
        append_to_conversation(session_id, "assistant", spoken_combined)
        post_to_twitch(spoken_combined)

    # Journals can appear anywhere in the reply — mirror the non-streaming branch.
    for a in extract_all_actions(full_reply):
        if a["type"] == "JOURNAL" and "|" in a["payload"]:
            cat, _, text = a["payload"].partition("|")
            append_journal(cat.strip(), text.strip())

    # Action extraction operates on the full reply.
    _, action = extract_action(full_reply)
    print(f"  LLM raw: {full_reply[:200]}", flush=True)
    return full_reply, spoken_combined, mood_sid, action


async def process_message(session_id: str, user_text: str, ws: WebSocket):
    """Process message and send responses via WebSocket."""
    # Refresh weather + tasks on activate
    if "activate" in user_text.lower():
        refresh_data()

    # Stream-Brain nutzt diesen Timestamp um zu erkennen ob {USER_NAME} laenger
    # nichts gesagt hat (-> evtl. Check-In). Activate zaehlt als Aktivitaet.
    global _last_user_speech_ts, _LAST_USER_MSG_TS, _last_speech_ts_persisted
    _last_user_speech_ts = time.time()
    _LAST_USER_MSG_TS = _last_user_speech_ts
    # Persistieren, damit ein Server-Neustart die Idle-Baseline nicht verliert.
    # Ohne Baseline blockt der Outbound-Loop dauerhaft mit "no_baseline_for_idle".
    if _last_user_speech_ts - _last_speech_ts_persisted > 60:
        _last_speech_ts_persisted = _last_user_speech_ts
        try:
            with _db_lock:
                _db.execute(
                    "INSERT INTO session_state(key, value, updated_at) VALUES(?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                    "updated_at=excluded.updated_at",
                    ("last_user_speech_ts", str(int(_last_user_speech_ts)),
                     int(_last_user_speech_ts)),
                )
        except Exception as e:
            print(f"[speech-ts] persist err: {e}", flush=True)

    # Pre-Fetch Konsum: hat der letzte Turn etwas vorausgeladen, was dieser Turn
    # jetzt einloest? Wenn ja, ein-time Hint in _session_hints.
    try:
        pf_hint = _prefetch_consume(session_id, user_text)
        if pf_hint:
            existing = _session_hints.get(session_id, "")
            _session_hints[session_id] = (existing + "\n\n" + pf_hint).strip() if existing else pf_hint
    except Exception as e:
        print(f"  [prefetch-consume] err: {e}", flush=True)
    try:
        emit_event("user_speech", {"text": user_text[:200]})
    except Exception as e:
        print(f"  [user-speech-emit] err: {e}", flush=True)

    # Regret-Detection: wenn der User in der naechsten Message NACH einer Action
    # korrigierende Sprache nutzt, log das gegen den Action-Type. Wird taeglich
    # ausgewertet und justiert Auto-Schwellen.
    try:
        _feedback_and_regret(user_text, session_id)
    except Exception as e:
        print(f"  [regret] err: {e}", flush=True)

    # Theory-of-Mind: aktualisiere Mental-State-Hypothese aus aktuellen Signalen.
    try:
        idle_min = 0.0
        # Vorheriges user_speech_ts liegt in conversations[session_id][-2]
        prev_msgs = conversations.get(session_id, [])
        if len(prev_msgs) >= 2:
            for m in reversed(prev_msgs[:-1]):
                if m.get("role") == "user":
                    # ts ist nicht in der in-memory-history — Schaetzung via SQL
                    try:
                        with _db_lock:
                            row = _db.execute(
                                "SELECT ts FROM messages WHERE session_id=? AND role='user' "
                                "AND id < (SELECT MAX(id) FROM messages WHERE session_id=? AND role='user') "
                                "ORDER BY id DESC LIMIT 1",
                                (session_id, session_id),
                            ).fetchone()
                        if row:
                            idle_min = max(0, (time.time() - row[0]) / 60)
                    except Exception:
                        pass
                    break
        tom_update_from_signals(user_text, wpm=None, idle_minutes=idle_min)
    except Exception as e:
        print(f"  [tom] err: {e}", flush=True)

    # Cross-Context-Bridge: waehrend Stream live ist, scanne user_text auf
    # emotionale Marker. Wenn Erschoepfung/Frust/Hype getroffen wird ->
    # flag_moment(source='stream_mood'), spaeter im Tages/Wochen-Recall surfacing.
    try:
        if _stream_live_state.get("live"):
            low = user_text.lower()
            stream_mood_match = None
            if any(w in low for w in ("muede", "müde", "platt", "kaputt", "fertig",
                                       "erschoepft", "erschöpft", "augen brennen", "kopf voll")):
                stream_mood_match = ("erschoepfung", 7)
            elif any(w in low for w in ("frust", "nerv", "kotzt mich an", "scheiss",
                                         "scheiß", "geht mir aufn keks")):
                stream_mood_match = ("frust", 7)
            elif any(w in low for w in ("hammer", "geil", "krass", "endlich",
                                         "geschafft", "wahnsinn")):
                stream_mood_match = ("hype", 6)
            elif any(w in low for w in ("traurig", "down", "schlecht drauf",
                                         "leer", "schwer heute")):
                stream_mood_match = ("low", 8)
            if stream_mood_match:
                topic, intensity = stream_mood_match
                game = _stream_live_state.get("game", "?")
                flag_moment(
                    "stream_mood",
                    f"Stream ({game}): '{user_text[:160]}' — Signal: {topic}",
                    intensity=intensity,
                    topic=f"stream-{topic}",
                )
    except Exception as e:
        print(f"  [stream-mood-bridge] err: {e}", flush=True)

    # Decision-Broker: scoret alle Layer-Outputs, entscheidet was dominiert.
    # Resultat als ein-time Hint inline an den LLM-Call. Steuert Suppression
    # von Curiosity/Recall in nachgelagerten Bloecken.
    broker = None
    try:
        broker = broker_decide(user_text, session_id)
        existing = _session_hints.get(session_id, "")
        addition = broker_block(broker)
        if addition:
            _session_hints[session_id] = (existing + "\n" + addition).strip() if existing else addition
        # Experiment-Tracking: wenn Broker eine A/B-Variante angewandt hat,
        # merken fuer judge_critique-Outcome-Recording.
        exp_info = (broker.get("_extras") or {}).get("experiment") if broker else None
        if exp_info:
            _session_experiments[session_id] = exp_info
    except Exception as e:
        print(f"  [broker] err: {e}", flush=True)
        broker = None

    # Daily-Agenda (Layer 23): beim ersten Kontakt heute + idle > 6h -> agenda-hint
    try:
        agenda_hint = maybe_inject_daily_agenda(session_id)
        if agenda_hint:
            existing = _session_hints.get(session_id, "")
            _session_hints[session_id] = (existing + "\n\n" + agenda_hint).strip() if existing else agenda_hint
    except Exception as e:
        print(f"  [daily-agenda] err: {e}", flush=True)

    # Vault-Watch-Surface (Layer 26): manuelle Note-Aenderungen in den letzten
    # 6h, die noch nicht in einer Antwort referenziert wurden, als Hidden-Hint.
    try:
        changes = get_unsurfaced_vault_changes(window_h=6, limit=2)
        if changes:
            lines = []
            ids_to_mark = []
            for c in changes:
                age_min = max(0, int((time.time() - c["ts"]) / 60))
                lines.append(f"- {c['kind']} '{c['title'] or c['path']}' "
                             f"(vor {age_min}min): {c['snippet'][:140]}")
                ids_to_mark.append(c["id"])
            existing = _session_hints.get(session_id, "")
            addition = (
                f"Hidden Vault-Watch (intern, nicht aktiv vorlesen — aber WENN "
                f"thematisch passt, beilaeufig anbieten 'hab gesehen du hast X angelegt'):\n"
                + "\n".join(lines)
            )
            _session_hints[session_id] = (existing + "\n\n" + addition).strip() if existing else addition
            # Mark as surfaced (auch wenn LLM sie evtl. ignoriert — Hint war angeboten)
            for cid in ids_to_mark:
                mark_vault_change_surfaced(cid)
    except Exception as e:
        print(f"  [vault-watch] err: {e}", flush=True)

    # Zeitlicher Verlauf: sonst sieht er 16 Nachrichten ohne jeden Abstand
    try:
        zh = history_time_hint(session_id)
        if zh:
            existing = _session_hints.get(session_id, "")
            _session_hints[session_id] = (existing + "\n" + zh).strip() if existing else zh
    except Exception as e:
        print(f"  [zeit-hint] err: {e}", flush=True)

    # Vault-RAG + Wikilink-Graph-Walk: semantische Suche im Obsidian-Index +
    # Backlink-Walk bei direkt erwaehnten Topics. Hidden-Hint, broker.allow_recall gated.
    try:
        if len(user_text) >= 12 and (not broker or broker.get("allow_recall", True)):
            vault_hits = vault_search_semantic(user_text, limit=3, min_sim=0.55)
            memory_hits = recall_semantic(user_text, limit=2, min_sim=0.58)
            graph_topics = _extract_topic_candidates(user_text)
            graph_blocks = []
            for topic in graph_topics:
                gw = vault_wikilink_walk(topic, max_backlinks=3)
                if gw:
                    graph_blocks.append(gw)
            if not vault_hits and not memory_hits and not graph_blocks:
                try:
                    note_knowledge_gap(user_text)
                except Exception:
                    pass
            if vault_hits or graph_blocks or memory_hits:
                lines = []
                if memory_hits:
                    lines.append("Frueher schon besprochen:")
                    for h in memory_hits:
                        d = time.strftime("%d.%m.", time.localtime(h["ts"]))
                        who = "Locke" if h["role"] == "user" else "du"
                        lines.append(f"  - [{d}] {who}: {h['content'][:200]}"
                                     + (f" -> {h['followup'][:160]}" if h["followup"] else ""))
                if vault_hits:
                    lines.append("Vault-RAG (semantisch aehnliche Notes):")
                    for h in vault_hits:
                        lines.append(f"  - [[{h['title']}]] @{h['path']} (sim {h['similarity']}): {h['snippet'][:160]}")
                for gw in graph_blocks:
                    if gw.get("note"):
                        n = gw["note"]
                        lines.append(f"\nDirekte Note zu '{gw['topic']}': [[{n['title']}]] @{n['path']}: {n['snippet'][:160]}")
                    if gw.get("backlinks"):
                        lines.append(f"Backlinks zu [[{gw['topic']}]]:")
                        for b in gw["backlinks"]:
                            lines.append(f"  - [[{b['title']}]] @{b['path']}: {b['snippet'][:120]}")
                if lines:
                    existing = _session_hints.get(session_id, "")
                    addition = (
                        "Hidden Vault-Context (nicht vorlesen, nur intern nutzen): zur "
                        "aktuellen Aussage von {un} sind im Obsidian-Vault folgende Notes "
                        "relevant. Wenn thematisch trifft, baue [[Wikilink-Referenzen]] in "
                        "deine Antwort ein (mit ECHTEN Note-Titeln). Wenn nicht passt, "
                        "ignorieren.\n".format(un=USER_NAME)
                        + "\n".join(lines)
                    )
                    _session_hints[session_id] = (existing + "\n\n" + addition).strip() if existing else addition
    except Exception as e:
        print(f"  [vault-rag] err: {e}", flush=True)

    # Real-Time Episodic Recall: bei jeder Substantial-Utterance (>=20 chars,
    # kein Opener, kein Clip-Hotword) Semantic-Search auf flagged_moments mit
    # query=user_text — falls hochrelevante Match-Treffer da sind, kommen sie als
    # ein-time Hint inline an die naechste LLM-Call. Broker.allow_recall gated.
    try:
        if len(user_text) >= 20 and (not broker or broker.get("allow_recall", True)):
            recalls = query_salient(query=user_text, limit=2, max_age_days=120,
                                    min_score=2.0)
            if recalls:
                lines = []
                for m in recalls:
                    age = "heute" if m["age_days"] < 1 else f"vor {m['age_days']}d"
                    lines.append(f"- [{m['source']}, {age}, score {m['score']}] {m['summary'][:200]}")
                existing = _session_hints.get(session_id, "")
                addition = (
                    f"Hidden Episodic-Recall (nicht vorlesen, nur intern nutzen): zur "
                    f"aktuellen Aussage von {USER_NAME} fand semantische Suche diese hoch-"
                    f"relevanten frueheren Momente. Wenn thematisch trifft, beziehe sie "
                    f"NATUERLICH ein ('damals hattest du gesagt...'), sonst ignorieren.\n"
                    + "\n".join(lines)
                )
                _session_hints[session_id] = (existing + "\n\n" + addition).strip() if existing else addition
    except Exception as e:
        print(f"  [episodic-recall] err: {e}", flush=True)

    # Proactive Thread-Picking: bei kurzen Opener-Utterances ("hey", "moin", ...)
    # UND vorhandenen offenen Owe-Eintraegen schreiben wir einen ein-time Hint in
    # _session_hints, der bei der naechsten LLM-Call inline an die History gehaengt
    # und sofort verbraucht wird. Nicht persistiert — saubere History bleibt.
    try:
        low_input = user_text.lower().strip().rstrip(".!?,")
        is_opener = (len(low_input) <= 24 and
                     any(low_input == w or low_input.startswith(w + " ")
                         for w in ("hey", "hi", "moin", "moinsen", "morgen", "na",
                                   "murdock", "tach", "hallo", "huhu", "guten morgen",
                                   "guten abend", "abend")))
        if is_opener:
            open_fs = followup_open(limit=5, max_age_days=30)
            picked_hint = None
            if open_fs:
                fid, ts, q, c = open_fs[0]
                age_d = max(0, int((time.time() - ts) / 86400))
                picked_hint = (
                    f"Hidden-Hinweis (nicht vorlesen): {USER_NAME} hat dich kurz "
                    f"begruesst. Aelteste offene Nachfrage in deiner Owe-Liste: "
                    f"'{q}' (offen seit {age_d}d). Wenn thematisch zur aktuellen "
                    f"Situation passt, greif sie beilaeufig auf und resolve via "
                    f"[ACTION:RESOLVE_FOLLOWUP] {fid}. Wenn nicht passend, normaler Gruss."
                )
            elif not broker or broker.get("allow_curiosity", True):
                # Keine offene Followup -> Curiosity-Check als zweiter Anker
                # (gated durch broker.allow_curiosity)
                curi = curiosity_check(max_questions=1)
                if curi:
                    c0 = curi[0]
                    picked_hint = (
                        f"Hidden-Hinweis (nicht vorlesen): {USER_NAME} hat kurz "
                        f"begruesst. Du hast eine eigene Curiosity-Question "
                        f"(kind={c0['kind']}, prio={c0['priority']}): '{c0['question']}'. "
                        f"Wenn der Moment passend wirkt, frag beilaeufig nach — sonst "
                        f"normaler kurzer Gruss. Maximal 1 Curiosity-Frage pro Konversation."
                    )
            if picked_hint:
                existing = _session_hints.get(session_id, "")
                _session_hints[session_id] = (existing + "\n\n" + picked_hint).strip() if existing else picked_hint
    except Exception as e:
        print(f"  [thread-picking] err: {e}", flush=True)

    append_to_conversation(session_id, "user", user_text)

    # Hard-wired Clip-Trigger — bypasst den LLM komplett, damit ein einfaches "Clip!"
    # IMMER !clip im Twitch-Chat schreibt. Tolerant gegen Sprech-/Whisper-Varianten.
    # "clip" -> nur Chat-!clip + Helix-Clip; "clip das" / "schneid raus" -> zusaetzlich OBS-Replay.
    clip_hot = check_clip_hotword(user_text)
    if clip_hot:
        print(f"  [clip-hotword] {clip_hot} -> direct dispatch (bypass LLM)", flush=True)
        try:
            _track_manual_clip("twitch_clip")
            post_clip_command()
        except Exception as e:
            print(f"  [clip-hotword] !clip err: {e}", flush=True)
        if clip_hot == "clip_that":
            try:
                _track_manual_clip("obs_replay")
                obs_save_replay()
            except Exception as e:
                print(f"  [clip-hotword] OBS-Replay err: {e}", flush=True)
        # Native Helix-Clip async — Material fuer WEEK_HIGHLIGHTS
        try:
            asyncio.create_task(create_helix_clip("hotword"))
        except Exception as e:
            print(f"  [clip-hotword] helix-clip err: {e}", flush=True)
        log_action("CLIP_TWITCH", f"hotword:{clip_hot}")
        ack = "Clip ab." if clip_hot == "clip" else "Beides raus."
        try:
            audio = await synthesize_speech(ack)
            append_to_conversation(session_id, "assistant", ack)
            await broadcast({
                "type": "response",
                "text": ack,
                "audio": base64.b64encode(audio).decode("utf-8") if audio else "",
                "audio_format": tts_audio_format(),
            })
        except Exception as e:
            print(f"  [clip-hotword] ack-broadcast err: {e}", flush=True)
        # Prefetch fuer naechsten Turn (Highlights-Aggregation oft danach)
        try:
            asyncio.create_task(predictive_prefetch(session_id, user_text))
        except Exception:
            pass
        return

    history = conversations[session_id][-16:]

    # Inline-Hint einspeisen (Thread-Picking aus Opener-Detection o.ae.). Pop'd —
    # einmalig konsumiert. Anthropic akzeptiert mehrere consecutive user-messages.
    hint = _session_hints.pop(session_id, None)
    if hint:
        history = history + [{"role": "user", "content": hint}]

    # Hybrid-Pfad: bei expliziten Plan-Triggern -> Tool Use API + Multi-Step.
    # Streaming-TTS wird hier geopfert (Tool Use ist turn-basiert), dafuer kann
    # Murdock 2-8 Schritte koordinieren. Trigger sind bewusst restriktiv.
    if _should_use_planner(user_text):
        await _process_message_agentic(session_id, user_text)
        return

    # Stream sentence-by-sentence so the user hears the first words ~1s after
    # speaking instead of waiting for the full LLM+TTS round-trip. Both Ollama
    # (local smalltalk) and cloud Haiku now stream — local first, cloud as fallback
    # if Ollama errors before yielding. If Ollama emits an action tag mid-stream,
    # we accept its speech as-is rather than re-running cloud (already-played audio
    # can't be unplayed). should_use_local already filters action-trigger words.
    use_streaming = TTS_ENGINE == "piper"
    use_local = use_streaming and should_use_local(user_text)

    if use_streaming:
        reply = ""
        spoken_text = ""
        mood_sid = None
        action = None
        # Routing: local Ollama (if smalltalk) → Groq (kostenlos) → Anthropic Haiku.
        # Bei Rate-Limit auf Groq → Haiku, bei Crash auf Ollama → Groq/Haiku.
        if use_local:
            try:
                reply, spoken_text, mood_sid, action = await _process_message_streaming(
                    session_id, history, stream_ollama_sentences, "ws-ollama"
                )
            except Exception as e:
                print(f"  [ws-ollama] failed, falling back: {e}", flush=True)
                reply = ""
        if not reply and _groq_client is not None:
            try:
                reply, spoken_text, mood_sid, action = await _process_message_streaming(
                    session_id, history, stream_groq_sentences, "ws-groq"
                )
            except GroqRateLimited as e:
                print(f"  [ws-groq] rate-limited, falling back to Haiku: {e}", flush=True)
                reply = ""
            except Exception as e:
                print(f"  [ws-groq] failed, falling back to Haiku: {e}", flush=True)
                reply = ""
        if not reply:
            reply, spoken_text, mood_sid, action = await _process_message_streaming(
                session_id, history, stream_llm_sentences, "ws-stream"
            )
    else:
        reply = await call_llm(history, max_tokens=400, label="ws")
        print(f"  LLM raw: {reply[:200]}", flush=True)
        spoken_text, action = extract_action(reply)
        spoken_text, mood_sid = _extract_mood(spoken_text)
        spoken_text = await validate_voice(spoken_text)
        # Process ALL journal actions (multiple allowed per response, written silently)
        for a in extract_all_actions(reply):
            if a["type"] == "JOURNAL" and "|" in a["payload"]:
                cat, _, text = a["payload"].partition("|")
                append_journal(cat.strip(), text.strip())
        if spoken_text:
            audio = await synthesize_speech(spoken_text, mood_sid=mood_sid)
            print(f"  Murdock: {spoken_text[:80]}", flush=True)
            print(f"  Audio bytes: {len(audio)}", flush=True)
            append_to_conversation(session_id, "assistant", spoken_text)
            await broadcast({
                "type": "response",
                "text": spoken_text,
                "audio": base64.b64encode(audio).decode("utf-8") if audio else "",
                "audio_format": tts_audio_format(),
            })
            post_to_twitch(spoken_text)

    # Fire-and-forget: LLM-as-Judge + Predictive Pre-Fetch.
    # Judge bewertet die gerade gesprochene Antwort und schreibt critique_log;
    # Pre-Fetch waermt Cache fuer wahrscheinliche naechste Anfragen vor.
    try:
        if spoken_text:
            asyncio.create_task(judge_critique(user_text, spoken_text, session_id))
    except Exception as e:
        print(f"  [judge-spawn] err: {e}", flush=True)
    try:
        asyncio.create_task(predictive_prefetch(session_id, user_text))
    except Exception as e:
        print(f"  [prefetch-spawn] err: {e}", flush=True)

    # Execute action if any
    if action:
        # Multi-action support: stacked tags wie "[ACTION:CLIP_LAST_N] [ACTION:CLIP_TWITCH]"
        # beide ausfuehren — primary laeuft regulaer unten durch, weitere silent hier.
        # JOURNAL ist oben in extract_all_actions/JOURNAL-Loop schon inline behandelt.
        seen_primary = False
        for a in extract_all_actions(reply):
            if a["type"] == "JOURNAL":
                continue
            if not seen_primary:
                seen_primary = True
                continue  # die primary action laeuft regulaer unten
            try:
                res = await execute_action(a)
                print(f"  Secondary action: {a['type']} {a['payload'][:60]} -> {(res or '')[:80]}", flush=True)
            except Exception as e:
                print(f"  Secondary action {a['type']} err: {e}", flush=True)

        print(f"  Action: {action['type']} -> {action['payload'][:100]}", flush=True)

        # Quick voice feedback for SCREEN so user knows Murdock Dunkin is working
        if action["type"] == "SCREEN":
            hint = "Lassen Sie mich einen Blick auf Ihren Bildschirm werfen."
            hint_audio = await synthesize_speech(hint)
            await broadcast({
                "type": "response",
                "text": hint,
                "audio": base64.b64encode(hint_audio).decode("utf-8") if hint_audio else "",
                "audio_format": tts_audio_format(),
            })

        try:
            action_result = await execute_action(action)
            print(f"  Result: {action_result}", flush=True)
        except Exception as e:
            print(f"  Action error: {e}", flush=True)
            action_result = f"Fehler: {e}"

        if action["type"] in ("OPEN", "REMEMBER", "FORGET", "TASK", "JOURNAL", "NOTION_APPEND",
                              "OBS", "VAULT_EDIT", "TIMER", "MOOD_LOG", "MUSIC", "CLIP_LAST_N",
                              "CLIP_TWITCH", "SCREEN_WATCH", "PRONOUNCE", "STREAM_BRAIN",
                              "ROUTINE", "REMINDER", "VOD_HIGHLIGHTS", "CREATE_SKILL",
                              "PERSONA", "TWITCH_TITLE", "MODE", "LOG_INTO", "CMD_BUILDER",
                              "SUBATHON", "CO_STREAM", "TWEET_THREAD",
                              "STREAM_MARKER", "COMMERCIAL", "MOD_TIMEOUT", "MOD_BAN", "MOD_UNBAN",
                              "FOCUS_MODE", "UPDATE_STATE", "CLEAR_STATE", "OWE",
                              "RESOLVE_FOLLOWUP", "WEEK_HIGHLIGHTS", "FLAG_MOMENT",
                              "REMOVE_TRIGGER", "TOGGLE_TRIGGER",
                              "LEARN", "UNLEARN", "CONSOLIDATE_MEMORY",
                              "ADD_GOAL", "PAUSE_GOAL", "RESUME_GOAL", "REMOVE_GOAL",
                              "GOAL_SIGNAL", "SELF_REVIEW", "VISION_TOGGLE"):
            return

        # SKILL output is already Murdock-formatted; SEARCH/BROWSE/SCREEN/etc. are raw
        if action["type"] == "SKILL":
            summary = action_result or f"Die Skill hat nichts geliefert, {USER_ADDRESS}."
        elif action["type"] == "CALC":
            # CALC result is already a clean sentence — speak as-is, skip Haiku summary
            summary = action_result or f"Konnte nicht rechnen, {USER_ADDRESS}."
        elif action["type"] in ("CHAT_MOOD", "CHAT_QUESTION"):
            # Chat-Intelligence-Outputs sind bereits Murdock-formatiert / spoken-style
            summary = action_result or f"Im Chat ist nichts los, {USER_ADDRESS}."
        elif action_result and "fehlgeschlagen" not in action_result:
            summary_resp = await ai.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=250,
                system=f"Du bist Murdock Dunkin. Fasse die folgenden Informationen KURZ auf Deutsch zusammen, maximal 3 Saetze, im Murdock-Dunkin-Stil. Sprich den Nutzer als {USER_ADDRESS} an. KEINE Tags in eckigen Klammern. KEINE ACTION-Tags. {MURDOCK_STYLE_GUARD}",
                messages=[{"role": "user", "content": f"Fasse zusammen:\n\n{action_result}"}],
            )
            summary = summary_resp.content[0].text
            summary, _ = extract_action(summary)
        else:
            summary = f"Das hat leider nicht funktioniert, {USER_ADDRESS}."

        summary = await validate_voice(summary)
        audio2 = await synthesize_speech(summary)
        append_to_conversation(session_id, "assistant", summary)
        await broadcast({
            "type": "response",
            "text": summary,
            "audio": base64.b64encode(audio2).decode("utf-8") if audio2 else "",
            "audio_format": tts_audio_format(),
        })
        post_to_twitch(summary)


# --- Twitch chat integration ---
TWITCH_CHANNEL = config.get("twitch_channel", "").strip()
TWITCH_BOT_USERNAME = config.get("twitch_bot_username", "").strip()
TWITCH_OAUTH_TOKEN = config.get("twitch_oauth_token", "").strip()
CHAT_COMMAND = config.get("chat_command", "!murdock").lower()
CHAT_COOLDOWN = float(config.get("chat_cooldown_secs", 30))
CHAT_POST_RESPONSES = config.get("chat_post_responses", True)  # post Murdock's spoken text into chat
CHAT_AUTO_GREET = config.get("chat_auto_greet", True)  # auto-welcome first-time chatters
CHAT_GREET_INTERVAL = float(config.get("chat_greet_interval_secs", 60))  # min seconds between greets
CHAT_AUTO_NOTES = config.get("chat_auto_notes", True)  # LLM extrahiert dauerhafte Fakten pro Chatter
CHAT_TOUCH_THROTTLE_S = float(config.get("chat_touch_throttle_secs", 120))  # min secs zwischen passiven DB-Touches/User
CHATTER_VAULT_SYNC = config.get("chatter_vault_sync", True)  # Chatter-Notes als Obsidian-Notizen spiegeln
CHATTER_VAULT_FOLDER = config.get("chatter_vault_folder", "Chatters")  # Vault-Unterordner fuer Chatter-Profile

# Welche ACTION-Typen darf ein normaler Twitch-Zuschauer triggern. Alles andere wird
# Streamer-only (Szene wechseln, Mic an/aus, Tasks, Journal, OBS, persoenliche Daten).
# Streamer + zusaetzliche User in `chat_privileged_users` umgehen den Filter.
CHAT_PUBLIC_ACTIONS = set(
    a.upper() for a in config.get("chat_public_actions",
                                   ["SEARCH", "NEWS", "CALC", "RECALL"])
)
CHAT_PRIVILEGED_USERS = set(
    u.lower() for u in (config.get("chat_privileged_users") or [TWITCH_CHANNEL])
    if u
)

# Rolling chat-intelligence state. Kept in-memory only — lebt nur waehrend dieser
# Server-Session. Mood-Action liest aus chat_recent, Frage-Queue aus chat_questions,
# Auto-Greet gegen chat_seen_users. (_deque ist top-level importiert)
chat_recent: "_deque[tuple[float, str, str]]" = _deque(maxlen=80)  # (ts, user, text)
chat_questions: "_deque[tuple[float, str, str]]" = _deque(maxlen=20)
chat_seen_users: set[str] = set()
_chat_greet_last = 0.0  # timestamp of most recent auto-greet (rate-limit)

ws_clients: list[WebSocket] = []
chat_last_request: dict[str, float] = {}
_main_loop: asyncio.AbstractEventLoop | None = None
_twitch_chat = None  # set on startup if configured
_greeted = False  # ensures the activate-greeting fires only once per server start


_speaking_until = 0.0  # Live-Repair: timestamp until which Murdock is "speaking"


async def broadcast(payload: dict):
    """Send payload to every connected WebSocket (desktop + OBS browser source)."""
    global _speaking_until
    # Track wenn ein response mit Audio rausgeht — fuer barge-in detection.
    if payload.get("type") == "response" and payload.get("audio"):
        text = payload.get("text", "") or ""
        # Grobe Sprech-Dauer-Schaetzung: ~13 chars/sec deutsch, plus 1s puffer
        est = max(1.0, len(text) / 13.0 + 1.0)
        _speaking_until = time.time() + est
    for client in list(ws_clients):
        try:
            await client.send_json(payload)
        except Exception:
            try:
                ws_clients.remove(client)
            except ValueError:
                pass


def is_currently_speaking() -> bool:
    return time.time() < _speaking_until


def post_to_twitch(text: str, mention: str | None = None):
    """Post Murdock's spoken response to Twitch chat. Two distinct paths:
      - mention provided  → addressed reply to a chat user (!murdock-trigger). Always posts.
      - mention is None   → mirroring of a voice-triggered response. Gated by
                            CHAT_POST_RESPONSES (off by default — Murdock spamt sonst
                            seinen ganzen gesprochenen Output in den Chat)."""
    if not _twitch_chat:
        return
    if mention is None and not CHAT_POST_RESPONSES:
        return
    msg = text.strip()
    if mention:
        msg = f"@{mention} {msg}"
    try:
        _twitch_chat.send_message(msg)
    except Exception as e:
        print(f"[twitch] post err: {e}", flush=True)


async def chat_mood_summary() -> str:
    """Faste die Stimmung der letzten Chat-Nachrichten zusammen via Haiku."""
    if not chat_recent:
        return "Keine Nachrichten im Buffer, Locke."
    # Nimm die letzten ~50 Eintraege (Buffer-cap = 80)
    msgs = list(chat_recent)[-50:]
    block = "\n".join(f"{u}: {t}" for _ts, u, t in msgs)
    sys = (
        "Du bist Murdock, der Streaming-Sidekick. Fasse die Stimmung im Chat in 1-2 "
        "kurzen Saetzen mit Charakter zusammen — was ist die Stimmung, was sind die "
        "Themen, gibt es Fragen oder Beschwerden? Locker, beobachtend. KEIN Markdown. "
        "Schreibe deutsche Umlaute IMMER als ü/ä/ö/ß."
    )
    try:
        resp = await ai.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=180,
            system=sys,
            messages=[{"role": "user", "content": f"Letzte {len(msgs)} Chat-Nachrichten:\n{block}"}],
        )
        return resp.content[0].text.strip()
    except Exception as e:
        print(f"[chat-mood] err: {e}", flush=True)
        return f"Konnte die Stimmung nicht lesen, {USER_ADDRESS}."


def chat_pop_question() -> str:
    """Pop oldest chat question. Returns spoken-style 'X fragt: ...' string."""
    if not chat_questions:
        return f"Keine offene Frage im Chat, {USER_ADDRESS}."
    _ts, user, text = chat_questions.popleft()
    # Saubermachen: Newlines + ueberlange Texte kappen
    text = text.replace("\n", " ").strip()
    if len(text) > 240:
        text = text[:240].rsplit(" ", 1)[0] + "…"
    return f"{user} fragt: {text}"


CHAT_RETURN_THRESHOLD_S = int(config.get("chat_return_threshold_secs", 6 * 3600))  # 6h default


def chat_user_track(username: str, message: str):
    """Update chat_users with this interaction's timestamp + last message snippet.
    Called after !murdock-trigger so we only track meaningful interactions, not
    every chat line. Truncates message to 200 chars to keep the DB lean."""
    now = int(time.time())
    snippet = (message or "").strip()[:200]
    with _db_lock:
        _db.execute(
            """
            INSERT INTO chat_users(username, last_seen, last_msg, interaction_count)
            VALUES (?, ?, ?, 1)
            ON CONFLICT(username) DO UPDATE SET
                last_seen = excluded.last_seen,
                last_msg = excluded.last_msg,
                interaction_count = chat_users.interaction_count + 1
            """,
            (username.lower(), now, snippet),
        )


# In-memory Throttle, damit passives Tracking auf vollen Chats nicht die DB hammert.
_chat_touch_last: dict[str, float] = {}


def chat_user_touch(username: str, message: str):
    """Passive Praesenz: aktualisiert last_seen fuer JEDEN Chatter (auch stille
    Lurker), nicht nur bei !murdock. Bumpt NICHT interaction_count (das bleibt
    fuer echte Interaktionen reserviert). last_msg wird nur gesetzt, wenn noch
    keine sinnvolle Nachricht existiert — sonst bleibt die letzte !murdock-Frage
    fuer das Returning-Greeting erhalten. Pro User gedrosselt."""
    uname = username.lower()
    now = time.time()
    if now - _chat_touch_last.get(uname, 0.0) < CHAT_TOUCH_THROTTLE_S:
        return
    _chat_touch_last[uname] = now
    snippet = (message or "").strip()[:200]
    try:
        with _db_lock:
            _db.execute(
                """
                INSERT INTO chat_users(username, last_seen, last_msg, interaction_count)
                VALUES (?, ?, ?, 0)
                ON CONFLICT(username) DO UPDATE SET
                    last_seen = excluded.last_seen,
                    last_msg = CASE WHEN chat_users.last_msg = ''
                               THEN excluded.last_msg ELSE chat_users.last_msg END
                """,
                (uname, int(now), snippet),
            )
    except Exception as e:
        print(f"[chat-touch] err: {e}", flush=True)


def chat_user_lookup(username: str) -> dict | None:
    """Read returning-chatter context. None if user never interacted before."""
    with _db_lock:
        row = _db.execute(
            "SELECT last_seen, last_msg, interaction_count, notes FROM chat_users WHERE username=?",
            (username.lower(),),
        ).fetchone()
    if not row:
        return None
    try:
        notes = json.loads(row[3]) if row[3] else []
    except Exception:
        notes = []
    return {
        "last_seen": row[0], "last_msg": row[1],
        "interaction_count": row[2], "notes": notes,
    }


def chat_user_remember(payload: str) -> str:
    """Speichert Long-Term-Memory zu einem Chatter. Format: 'username | note text'.
    Append-only — alte Notes bleiben. Cap bei 20 Notes pro User (FIFO)."""
    parts = (payload or "").split("|", 1)
    if len(parts) < 2:
        return "Format: REMEMBER_USER username | text"
    username = parts[0].strip().lstrip("@").lower()
    text = parts[1].strip()
    if not (username and text):
        return "REMEMBER_USER braucht username + text."
    was_new = False
    with _db_lock:
        row = _db.execute("SELECT notes FROM chat_users WHERE username=?", (username,)).fetchone()
        if row is None:
            _db.execute(
                "INSERT INTO chat_users(username, last_seen, last_msg, notes) VALUES(?,?,?,?)",
                (username, int(time.time()), "", json.dumps([{"ts": int(time.time()), "text": text[:300]}])),
            )
            was_new = True
        else:
            try:
                notes = json.loads(row[0]) if row[0] else []
            except Exception:
                notes = []
            notes.append({"ts": int(time.time()), "text": text[:300]})
            if len(notes) > 20:
                notes = notes[-20:]
            _db.execute("UPDATE chat_users SET notes=? WHERE username=?",
                        (json.dumps(notes, ensure_ascii=False), username))
    # Vault-Spiegel ausserhalb des Locks aktualisieren (sync_* greift _db_lock erneut).
    try:
        sync_chatter_to_vault(username)
    except Exception as e:
        print(f"[chatter-vault] remember-sync err: {e}", flush=True)
    if was_new:
        return f"Note zu @{username} gemerkt (User war noch nicht im Log)."
    return f"Gemerkt zu @{username}: {text[:80]}"


def chat_user_recall(payload: str) -> str:
    """Liest gespeicherte Notes zu einem Chatter. Payload = username."""
    username = (payload or "").strip().lstrip("@").lower()
    if not username:
        return "Format: RECALL_USER username"
    info = chat_user_lookup(username)
    if not info:
        return f"@{username} ist nicht im Chat-Log."
    notes = info.get("notes") or []
    if not notes:
        return f"Keine Notes zu @{username}."
    lines = [f"Notes zu @{username}:"]
    for n in notes[-10:]:
        when = time.strftime("%d.%m.", time.localtime(n.get("ts", 0)))
        lines.append(f"- ({when}) {n.get('text', '')}")
    return "\n".join(lines)


async def extract_and_store_chat_note(username: str, user_text: str, reply: str = ""):
    """Nach einer !murdock-Interaktion: laesst Haiku pruefen, ob im Wortwechsel eine
    dauerhaft merkenswerte Tatsache ueber den Chatter steckt (Hobby, Beruf, Setup,
    Inside-Joke, Vorliebe). Wenn ja, als Note speichern — Pendant zum manuellen
    REMEMBER_USER. Fire-and-forget; Fehler schlucken, nie den Reply blockieren."""
    if not CHAT_AUTO_NOTES:
        return
    text = (user_text or "").strip()
    if len(text) < 12:
        return
    info = chat_user_lookup(username)
    existing = [n.get("text", "") for n in ((info.get("notes") if info else None) or [])][-10:]
    existing_block = "\n".join(f"- {e}" for e in existing) or "(noch keine)"
    sys = (
        "Du extrahierst dauerhaft merkenswerte Fakten ueber Twitch-Chatter fuer das "
        "Langzeitgedaechtnis eines Stream-Assistenten. Eine gute Note ist eine STABILE "
        "Eigenschaft: Hobby, Beruf, Setup/Hardware, Heimatort, wiederkehrendes Thema, "
        "Inside-Joke, klare Vorliebe oder Abneigung. KEINE fluechtigen Smalltalk-Saetze, "
        "keine Fragen, keine Tagesform ('hat heute frei'). Wenn nichts Dauerhaftes "
        "drinsteckt ODER es inhaltlich schon in den bekannten Notes steht, antworte "
        "EXAKT mit NONE. Sonst genau EINE Note, max 100 Zeichen, 3. Person, Deutsch, "
        "ohne Praefix/Anfuehrungszeichen. Umlaute als ü/ä/ö/ß."
    )
    user_msg = (
        f"Chatter: @{username}\n"
        f"Bekannte Notes:\n{existing_block}\n\n"
        f"Neue Chat-Nachricht: {text!r}\n"
        f"Murdocks Antwort: {(reply or '')[:200]!r}\n\n"
        "Merkenswerte neue Note oder NONE:"
    )
    try:
        resp = await ai.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=60,
            system=sys,
            messages=[{"role": "user", "content": user_msg}],
        )
        note = resp.content[0].text.strip().strip('"').strip()
    except Exception as e:
        print(f"[chat-autonote] LLM err: {e}", flush=True)
        return
    if not note or note.upper().startswith("NONE") or len(note) < 6:
        return
    chat_user_remember(f"{username} | {note}")
    print(f"[chat-autonote] @{username}: {note}", flush=True)


# ---- Daily Journal (Locke-Tagesgedaechtnis) ----
DAILY_LOG_PATH = os.path.join(os.path.dirname(__file__), "daily_log.json")


def _daily_log_load() -> dict:
    if not os.path.exists(DAILY_LOG_PATH):
        return {}
    try:
        with open(DAILY_LOG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _daily_log_save(data: dict) -> None:
    try:
        with open(DAILY_LOG_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[journal] save err: {e}", flush=True)


def journal_add(payload: str) -> str:
    """Append-Eintrag ins Tages-Log. Payload = freier Text. Tag = heute."""
    text = (payload or "").strip()
    if not text:
        return "Format: JOURNAL_NOTE freier Text"
    today = time.strftime("%Y-%m-%d")
    log = _daily_log_load()
    log.setdefault(today, []).append({"ts": int(time.time()), "text": text[:500]})
    # Cap pro Tag bei 50 Eintraegen
    if len(log[today]) > 50:
        log[today] = log[today][-50:]
    _daily_log_save(log)
    return f"Notiert ({today})."


def journal_recall(payload: str) -> str:
    """Liest Tages-Log. Payload optional: 'today' (default), 'yesterday', oder 'YYYY-MM-DD'."""
    when = (payload or "today").strip().lower()
    if when in ("today", "heute", ""):
        date_key = time.strftime("%Y-%m-%d")
        label = "heute"
    elif when in ("yesterday", "gestern"):
        date_key = time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))
        label = "gestern"
    else:
        date_key = when
        label = when
    log = _daily_log_load()
    items = log.get(date_key, [])
    if not items:
        return f"Keine Eintraege fuer {label}."
    lines = [f"Tages-Log {label}:"]
    for it in items[-15:]:
        when_str = time.strftime("%H:%M", time.localtime(it.get("ts", 0)))
        lines.append(f"- {when_str} {it.get('text', '')}")
    return "\n".join(lines)


# ---- Knowledge-Base RAG (BM25 ueber Vault + Stream-Digests + Journal + Quotes + Chatter-Notes) ----
_KB_DOCS: list[dict] = []
_KB_BM25 = None
_KB_BUILT_TS: float = 0.0
KB_REBUILD_TTL_S = 600  # 10 Min Cache, danach lazy-rebuild bei naechster Suche
_KB_TOKEN_RE = re.compile(r"[a-z0-9äöüß]+", re.IGNORECASE)


def _kb_tokenize(text: str) -> list[str]:
    """Sehr simple Tokenisierung: alphanumerische Sequenzen + deutsche Umlaute, lowercase.
    Reicht fuer BM25 in einem mittelgrossen Personal-Korpus."""
    return [m.group(0).lower() for m in _KB_TOKEN_RE.finditer(text or "")]


def _kb_collect_docs() -> list[dict]:
    """Sammelt alle Dokumente aus den Quellen. Jeder Doc hat id/source/title/text."""
    docs: list[dict] = []
    # 1) Stream-Digests (Stream-VODs/*.md im Vault)
    if VAULT_ROOT and os.path.isdir(VAULT_ROOT):
        vods_dir = os.path.join(VAULT_ROOT, "Stream-VODs")
        if os.path.isdir(vods_dir):
            for fn in sorted(os.listdir(vods_dir)):
                if not fn.endswith(".md"):
                    continue
                p = os.path.join(vods_dir, fn)
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        txt = f.read()
                    docs.append({
                        "id": f"vod:{fn}",
                        "source": "Stream-Digest",
                        "title": fn.replace(".md", ""),
                        "text": txt,
                    })
                except Exception:
                    continue
    # 2) Daily Journal — jeder Tag = 1 Doc
    log = _daily_log_load()
    for date_key, entries in log.items():
        body = "\n".join(e.get("text", "") for e in entries)
        if body.strip():
            docs.append({
                "id": f"journal:{date_key}",
                "source": "Tages-Journal",
                "title": date_key,
                "text": body,
            })
    # 3) Quotes — alle gemeinsam als 1 Doc je Block (60), damit Suche kontextuell wirkt
    quotes = _load_quotes()
    if quotes:
        for i in range(0, len(quotes), 60):
            chunk = quotes[i:i + 60]
            body = "\n".join(f"#{q.get('id', '?')}: {q.get('text', '')} ({q.get('source', '')})" for q in chunk)
            docs.append({
                "id": f"quotes:{i}-{i + len(chunk) - 1}",
                "source": "Quotes",
                "title": f"Quotes #{i + 1}-{i + len(chunk)}",
                "text": body,
            })
    # 4) Vault-Notes (ohne Stream-VODs — die sind schon drin, kein Doppel-Index)
    for rel in list_vault_notes():
        if rel.replace("\\", "/").startswith("Stream-VODs/"):
            continue
        full = os.path.join(VAULT_ROOT, rel)
        try:
            with open(full, "r", encoding="utf-8") as f:
                txt = f.read()
            if not txt.strip():
                continue
            docs.append({
                "id": f"vault:{rel}",
                "source": "Vault",
                "title": rel,
                "text": txt[:VAULT_MAX_NOTE_CHARS],
            })
        except Exception:
            continue
    # 5) Chatter-Notes (alle User mit notes != [])
    try:
        with _db_lock:
            rows = _db.execute(
                "SELECT username, notes FROM chat_users WHERE notes != '[]' AND notes IS NOT NULL"
            ).fetchall()
        for uname, notes_json in rows:
            try:
                notes = json.loads(notes_json) if notes_json else []
            except Exception:
                continue
            if not notes:
                continue
            body = "\n".join(n.get("text", "") for n in notes)
            docs.append({
                "id": f"chatter:{uname}",
                "source": "Chatter-Note",
                "title": f"@{uname}",
                "text": body,
            })
    except Exception as e:
        print(f"[kb] chatter-notes err: {e}", flush=True)
    return docs


def _kb_build() -> None:
    """Baut Korpus + BM25-Index neu. Idempotent. Setzt globale State-Variablen."""
    global _KB_DOCS, _KB_BM25, _KB_BUILT_TS
    try:
        from rank_bm25 import BM25Okapi
    except ImportError:
        print("[kb] rank-bm25 nicht installiert — pip install rank-bm25", flush=True)
        _KB_DOCS = []
        _KB_BM25 = None
        _KB_BUILT_TS = time.time()
        return
    docs = _kb_collect_docs()
    if not docs:
        _KB_DOCS = []
        _KB_BM25 = None
        _KB_BUILT_TS = time.time()
        print("[kb] keine Dokumente gefunden", flush=True)
        return
    tokenized = [_kb_tokenize(d["text"]) for d in docs]
    _KB_BM25 = BM25Okapi(tokenized)
    _KB_DOCS = docs
    _KB_BUILT_TS = time.time()
    print(f"[kb] Index gebaut: {len(docs)} Docs", flush=True)


def _kb_ensure() -> None:
    """Baut Index wenn noch nie oder TTL abgelaufen."""
    if _KB_BM25 is None or (time.time() - _KB_BUILT_TS > KB_REBUILD_TTL_S):
        _kb_build()


def knowledge_search(payload: str) -> str:
    """BM25-Suche ueber Vault + Stream-Digests + Journal + Quotes + Chatter-Notes.
    Format: 'query [| top_n]'. Default top_n=5."""
    parts = (payload or "").split("|")
    query = parts[0].strip()
    if not query:
        return "Format: SEARCH_KNOWLEDGE query [| top_n]"
    try:
        top_n = max(1, min(10, int(parts[1].strip()))) if len(parts) > 1 and parts[1].strip() else 5
    except ValueError:
        top_n = 5
    _kb_ensure()
    if not _KB_BM25 or not _KB_DOCS:
        return "Knowledge-Base leer — keine Dokumente indexiert."
    tokens = _kb_tokenize(query)
    if not tokens:
        return "Query ergibt keine Tokens."
    scores = _KB_BM25.get_scores(tokens)
    ranked = sorted(enumerate(scores), key=lambda x: x[1], reverse=True)[:top_n]
    out_lines = []
    for idx, score in ranked:
        if score <= 0.0:
            continue
        d = _KB_DOCS[idx]
        # Kurz-Snippet rund um den ersten Match
        text = d["text"]
        low = text.lower()
        first_hit = -1
        for tk in tokens:
            i = low.find(tk)
            if i != -1 and (first_hit == -1 or i < first_hit):
                first_hit = i
        if first_hit == -1:
            snippet = text[:240]
        else:
            start = max(0, first_hit - 80)
            end = min(len(text), first_hit + 200)
            snippet = text[start:end]
        snippet = " ".join(snippet.split())[:300]
        out_lines.append(f"[{d['source']}: {d['title']}] (score {score:.1f}) ...{snippet}...")
    if not out_lines:
        return f"Keine Treffer fuer {query!r}."
    return "\n\n".join(out_lines)


def knowledge_reindex(_payload: str = "") -> str:
    """Forcetes Rebuild des Index — z.B. nach grossen Vault-Aenderungen."""
    _kb_build()
    return f"Knowledge-Base neu indiziert: {len(_KB_DOCS)} Docs."


def chat_user_forget(payload: str) -> str:
    """Loescht alle Notes zu einem Chatter. Payload = username."""
    username = (payload or "").strip().lstrip("@").lower()
    if not username:
        return "Format: FORGET_USER username"
    with _db_lock:
        r = _db.execute("UPDATE chat_users SET notes='[]' WHERE username=?", (username,))
    if r.rowcount:
        try:
            sync_chatter_to_vault(username)  # Spiegel aktualisieren (Notes jetzt leer)
        except Exception as e:
            print(f"[chatter-vault] forget-sync err: {e}", flush=True)
    return f"@{username}-Notes geloescht." if r.rowcount else f"@{username} nicht im Log."


# ---- Obsidian-Spiegel: pro Chatter eine feste Notiz, regeneriert aus der DB ----
# SQLite bleibt Single Source of Truth; der Vault ist ein lesbarer/durchsuchbarer
# Spiegel (Graph-View, Backlinks, Suche). Manuelle Edits in der Notiz werden beim
# naechsten Sync ueberschrieben — daher der Hinweis-Banner in der Datei.

def _chatter_vault_path(username: str) -> str:
    """Sicherer absoluter Pfad fuer die Chatter-Notiz, oder '' wenn ungueltig."""
    if not VAULT_ROOT or not os.path.isdir(VAULT_ROOT):
        return ""
    safe = re.sub(r"[^a-z0-9_\-]", "", (username or "").lower())
    if not safe:
        return ""
    folder = os.path.join(VAULT_ROOT, CHATTER_VAULT_FOLDER)
    full = os.path.join(folder, f"{safe}.md")
    try:
        if not os.path.realpath(full).startswith(os.path.realpath(VAULT_ROOT) + os.sep):
            return ""
    except Exception:
        return ""
    return full


def sync_chatter_to_vault(username: str) -> str:
    """Schreibt/aktualisiert die Obsidian-Notiz eines Chatters aus dem DB-Stand.
    Returns relativer Vault-Pfad oder ''."""
    if not CHATTER_VAULT_SYNC:
        return ""
    uname = (username or "").strip().lstrip("@").lower()
    full = _chatter_vault_path(uname)
    if not full:
        return ""
    with _db_lock:
        row = _db.execute(
            "SELECT last_seen, last_msg, interaction_count, stream_count, notes "
            "FROM chat_users WHERE username=?", (uname,)
        ).fetchone()
    if row is None:
        return ""
    last_seen, last_msg, icount, scount, notes_json = row
    try:
        notes = json.loads(notes_json) if notes_json else []
    except Exception:
        notes = []
    seen_str = time.strftime("%Y-%m-%d %H:%M", time.localtime(last_seen)) if last_seen else "?"
    updated_iso = time.strftime("%Y-%m-%dT%H:%M:%S")
    note_lines = []
    for n in notes:
        when = time.strftime("%Y-%m-%d", time.localtime(n.get("ts", 0)))
        note_lines.append(f"- ({when}) {n.get('text', '')}")
    notes_block = "\n".join(note_lines) if note_lines else "- _(noch keine)_"
    fm = (
        "---\n"
        "type: twitch-chatter\n"
        f"username: {uname}\n"
        f"interaction_count: {icount}\n"
        f"stream_count: {scount}\n"
        f"last_seen: {seen_str}\n"
        f"updated: {updated_iso}\n"
        "source: murdock-auto\n"
        "tags: [murdock, twitch-chatter]\n"
        "---\n\n"
    )
    body = (
        f"# @{uname}\n\n"
        "> [!info] Auto-gepflegt von Murdock. SQLite ist die Quelle — manuelle Edits "
        "hier werden beim naechsten Sync ueberschrieben.\n\n"
        f"- **Interaktionen:** {icount}\n"
        f"- **Streams dabei:** {scount}\n"
        f"- **Zuletzt gesehen:** {seen_str}\n"
        f"- **Letzte Nachricht:** {(last_msg or '').strip() or '—'}\n\n"
        "## Notes\n"
        f"{notes_block}\n\n"
        f"[[{CHATTER_VAULT_FOLDER}]]\n"
    )
    try:
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as f:
            f.write(fm + body)
        rel = os.path.relpath(full, VAULT_ROOT).replace("\\", "/")
        try:
            _track_murdock_vault_write(rel)
        except Exception:
            pass
        try:
            sync_chatter_index_to_vault()  # MOC aktuell halten
        except Exception as e:
            print(f"[chatter-vault] index-sync err: {e}", flush=True)
        return rel
    except Exception as e:
        print(f"[chatter-vault] write err: {e}", flush=True)
        return ""


def sync_all_chatters_to_vault(only_with_notes: bool = True,
                                min_interactions: int = 2) -> str:
    """Backfill: spiegelt alle Chatter in den Vault. only_with_notes=True ueberspringt
    leere Lurker-Profile. Action-Handler fuer CHATTER_SYNC ohne username."""
    if not CHATTER_VAULT_SYNC:
        return "Chatter-Vault-Sync ist deaktiviert (chatter_vault_sync=false)."
    if not VAULT_ROOT:
        return "Kein Obsidian-Vault konfiguriert."
    with _db_lock:
        if only_with_notes:
            rows = _db.execute(
                "SELECT username FROM chat_users WHERE notes != '[]' AND notes != ''"
            ).fetchall()
        else:
            # Lurker mit null Interaktionen erzeugen nur leere Notizen
            rows = _db.execute(
                "SELECT username FROM chat_users WHERE interaction_count >= ? "
                "OR (notes != '[]' AND notes != '')",
                (int(min_interactions),),
            ).fetchall()
    n = 0
    for (uname,) in rows:
        if sync_chatter_to_vault(uname):
            n += 1
    idx = sync_chatter_index_to_vault()
    suffix = " + Index aktualisiert" if idx else ""
    return f"{n} Chatter-Profile in '{CHATTER_VAULT_FOLDER}/' gespiegelt{suffix}."


def sync_chatter_index_to_vault() -> str:
    """Regeneriert die MOC-Note 'Chatters.md' an der Vault-Wurzel: Tabelle aller
    Chatter MIT Notes, sortiert nach Interaktionen. Ziel von [[Chatters]]-Backlinks.
    Returns relativer Pfad oder ''."""
    if not CHATTER_VAULT_SYNC or not VAULT_ROOT or not os.path.isdir(VAULT_ROOT):
        return ""
    full = os.path.join(VAULT_ROOT, "Chatters.md")
    try:
        if not os.path.realpath(full).startswith(os.path.realpath(VAULT_ROOT) + os.sep):
            return ""
    except Exception:
        return ""
    with _db_lock:
        rows = _db.execute(
            "SELECT username, interaction_count, last_seen, notes FROM chat_users "
            "WHERE notes != '[]' AND notes != '' "
            "ORDER BY interaction_count DESC, last_seen DESC"
        ).fetchall()
    table = ["| Chatter | Interaktionen | Zuletzt | Letzte Note |", "|---|---|---|---|"]
    for uname, icount, last_seen, notes_json in rows:
        safe = re.sub(r"[^a-z0-9_\-]", "", (uname or "").lower())
        if not safe:
            continue
        try:
            notes = json.loads(notes_json) if notes_json else []
        except Exception:
            notes = []
        last_note = (notes[-1].get("text", "") if notes else "").replace("|", "\\|")[:60]
        seen = time.strftime("%Y-%m-%d", time.localtime(last_seen)) if last_seen else "?"
        table.append(f"| [[{CHATTER_VAULT_FOLDER}/{safe}\\|@{uname}]] | {icount} | {seen} | {last_note} |")
    fm = (
        "---\n"
        "type: moc\n"
        "title: Chatters\n"
        f"updated: {time.strftime('%Y-%m-%dT%H:%M:%S')}\n"
        "source: murdock-auto\n"
        "tags: [murdock, twitch-chatter, moc]\n"
        "---\n\n"
    )
    body = (
        "# Chatters\n\n"
        "> [!info] Auto-gepflegte Uebersicht aller Chatter mit Langzeit-Notes. "
        "Klick einen Namen fuer das volle Profil.\n\n"
        f"**{len(rows)} Chatter** mit Notes.\n\n"
        + ("\n".join(table) if rows else "_(noch keine Chatter mit Notes)_") + "\n"
    )
    try:
        with open(full, "w", encoding="utf-8") as f:
            f.write(fm + body)
        rel = "Chatters.md"
        try:
            _track_murdock_vault_write(rel)
        except Exception:
            pass
        return rel
    except Exception as e:
        print(f"[chatter-vault] index err: {e}", flush=True)
        return ""


async def react_to_donation(event_type: str, username: str, data: dict):
    """Sub/Resub/Bits/Raid: Murdock formuliert personalisierten Dank, spricht ihn
    laut auf Stream und postet ihn im Chat. Fire-and-forget. Tracked Subs auch
    fuer Hype-Train-Detection (3+ Subs in 2 Min => Nudge an den Streamer)."""
    et = (event_type or "").lower()
    # Subathon-Counter erhoehen (wenn aktiv)
    if _subathon_active:
        if et in ("sub", "anonsubgift"):
            _subathon_counter["sub"] += 1
        elif et == "resub":
            _subathon_counter["resub"] += 1
        elif et in ("subgift", "submysterygift"):
            _subathon_counter["subgift"] += 1
        elif et == "bits":
            _subathon_counter["bits"] += data.get("amount", 0)
    # Hype-Train-Tracking: nur echte Sub-Events zaehlen
    if et in ("sub", "resub", "subgift", "anonsubgift", "submysterygift"):
        now = time.time()
        _recent_subs.append(now)
        # Spike: HYPE_TRAIN_MIN+ Subs im Fenster?
        cutoff = now - HYPE_TRAIN_WINDOW_S
        recent = [t for t in _recent_subs if t >= cutoff]
        global _last_hype_nudge_ts
        if (len(recent) >= HYPE_TRAIN_MIN
                and now - _last_hype_nudge_ts >= HYPE_TRAIN_COOLDOWN_S):
            _last_hype_nudge_ts = now
            # Sub-Train-Sound-Trigger: kurze hype Murdock-Line statt Stimm-SFX
            asyncio.create_task(_hype_train_nudge(len(recent)))
    # Auto-Shoutout bei Raid: nach dem Thank-You-Post wird !so @raider gepostet
    if et == "raid":
        now = time.time()
        last = _shoutout_last.get(username.lower(), 0)
        if now - last >= SHOUTOUT_COOLDOWN_S and _twitch_chat:
            _shoutout_last[username.lower()] = now
            try:
                _twitch_chat.send_message(f"!so @{username}")
                print(f"[auto-so] !so @{username}", flush=True)
            except Exception as e:
                print(f"[auto-so] err: {e}", flush=True)
    if et in ("sub", "resub", "anonsubgift", "subgift", "submysterygift"):
        kind_label = {
            "sub": "Erst-Sub",
            "resub": f"Resub (Monat {data.get('months') or '?'})",
            "subgift": "geschenkter Sub",
            "anonsubgift": "anonymer Gift-Sub",
            "submysterygift": "Mystery-Subgift-Aktion",
        }[et]
        ctx = f"{kind_label} von @{username}. Sub-Plan: {data.get('tier') or '?'}. Sub-Message: {data.get('msg', '')!r}"
    elif et == "bits":
        amount = data.get("amount", 0)
        ctx = f"@{username} hat {amount} Bits gespendet. Cheer-Message: {data.get('msg', '')!r}"
    elif et == "raid":
        viewers = data.get("viewers", "?")
        ctx = f"@{username} raidet rein mit {viewers} Zuschauern."
    else:
        return  # Unbekanntes Event-Type ignorieren
    sys = (
        "Du bist Murdock Dunkin, Streaming-Sidekick von Locke. Bedanke dich beim "
        "User personalisiert, kurz (1-2 Saetze, max 22 Worte), warm + Charakter. "
        "Erwaehne den Namen mit @username und falls relevant Monate/Bits-Anzahl/"
        "Raider-Anzahl. KEIN 'Bro', kein Markdown, keine Emojis. Umlaute als ü/ä/ö/ß."
    )
    try:
        resp = await ai.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=120,
            system=sys,
            messages=[{"role": "user", "content": ctx}],
        )
        thanks = resp.content[0].text.strip()
        # Sprich es laut auf Stream
        audio = await synthesize_speech(thanks)
        await broadcast({
            "type": "response",
            "text": thanks,
            "audio": base64.b64encode(audio).decode("utf-8") if audio else "",
            "audio_format": tts_audio_format(),
        })
        # Im Chat posten falls Bot-Schreibrechte da sind
        if _twitch_chat:
            _twitch_chat.send_message(thanks)
        print(f"[donation] {et} from {username}: {thanks[:80]}", flush=True)
    except Exception as e:
        print(f"[donation] err: {e}", flush=True)


def on_twitch_event(event_type: str, username: str, data: dict):
    """Synchron-Bridge: IRC-Thread → asyncio-Loop. Schiebt die Reaction-Coroutine
    auf den Main-Loop."""
    if _main_loop is None:
        return
    asyncio.run_coroutine_threadsafe(
        react_to_donation(event_type, username, data), _main_loop
    )


async def _hype_train_nudge(sub_count: int):
    """Wenn HYPE_TRAIN_MIN+ Subs in HYPE_TRAIN_WINDOW_S aufschlagen: Murdock nudgt
    Locke den Moment zu nutzen — laut + im Chat. Locke kennt den Stream-Stand
    besser als wir, deswegen schlaegt Murdock nur Aktionen vor, befiehlt nicht."""
    msg = (
        f"{sub_count} Subs in zwei Minuten, {USER_ADDRESS}. Hype-Train laeuft — "
        f"sag was Persoenliches, mach 'ne kleine Aktion oder Goal."
    )
    try:
        audio = await synthesize_speech(msg)
        await broadcast({
            "type": "response",
            "text": msg,
            "audio": base64.b64encode(audio).decode("utf-8") if audio else "",
            "audio_format": tts_audio_format(),
        })
        print(f"[hype-train] nudge fired ({sub_count} subs)", flush=True)
    except Exception as e:
        print(f"[hype-train] nudge err: {e}", flush=True)
    # Sub-Train ist garantiert ein Highlight — Auto-Clip rein.
    _session_highlights.append({
        "ts": time.time(),
        "type": "sub_train",
        "sub_count": sub_count,
        "chat_sample": [f"{sub_count} Subs in 2 Min"],
    })
    try:
        await create_helix_clip("sub-train")
    except Exception as e:
        print(f"[hype-train] clip err: {e}", flush=True)


# === Slow-Mode-Auto ===
async def _slow_mode_loop():
    """Pollt periodisch chat_recent. Aktiviert Slow-Mode wenn Rate hoch + Stream-
    Brain on; deaktiviert wenn Rate wieder normal. Setzt /slow Twitch-Command via
    Bot. Schreibrechte erforderlich; ohne Bot-Auth ist's no-op."""
    global _slow_mode_active, _last_slow_mode_change
    while True:
        try:
            await asyncio.sleep(SLOW_MODE_RECHECK_S)
        except asyncio.CancelledError:
            return
        if not _stream_brain_active or not _twitch_chat or not _twitch_chat.bot_username:
            continue
        if not _twitch_chat.oauth_token:
            continue
        now = time.time()
        # msg/min im letzten Fenster
        cutoff = now - 60
        rate = sum(1 for ts, _, _ in chat_recent if ts >= cutoff)
        try:
            if rate >= SLOW_MODE_THRESHOLD and not _slow_mode_active:
                _twitch_chat.send_message(f"/slow {SLOW_MODE_DURATION_S}")
                _slow_mode_active = True
                _last_slow_mode_change = now
                print(f"[slow-mode] aktiviert (rate={rate}/min)", flush=True)
            elif rate < SLOW_MODE_THRESHOLD // 2 and _slow_mode_active and (now - _last_slow_mode_change) >= 60:
                _twitch_chat.send_message("/slowoff")
                _slow_mode_active = False
                _last_slow_mode_change = now
                print(f"[slow-mode] deaktiviert (rate={rate}/min)", flush=True)
        except Exception as e:
            print(f"[slow-mode] err: {e}", flush=True)


# === FAQ-Auto-Antwort ===
def _load_faq() -> list[dict]:
    """Format: [{'pattern': 'regex', 'answer': 'text'}]. Pattern wird als
    case-insensitive Substring/Regex gegen Chat-Line gematcht."""
    if not os.path.exists(FAQ_PATH):
        return []
    try:
        with open(FAQ_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[faq] load err: {e}", flush=True)
        return []


def _check_faq_match(text: str):
    """Bei Treffer postet Murdock-Bot die vorbereitete Antwort. Cooldown pro
    Pattern-Index, damit dieselbe Frage nicht 5x in einer Minute beantwortet wird."""
    if not _twitch_chat or not _twitch_chat.bot_username or not _twitch_chat.oauth_token:
        return
    faq = _load_faq()
    if not faq:
        return
    now = time.time()
    low = text.lower()
    for i, entry in enumerate(faq):
        pattern = entry.get("pattern", "")
        if not pattern:
            continue
        try:
            if re.search(pattern, low, re.IGNORECASE):
                key = str(i)
                if now - _faq_last_fired.get(key, 0) >= FAQ_COOLDOWN_S:
                    _faq_last_fired[key] = now
                    answer = entry.get("answer", "")
                    if answer:
                        try:
                            _twitch_chat.send_message(answer)
                            print(f"[faq] matched #{i} -> answered", flush=True)
                        except Exception as e:
                            print(f"[faq] send err: {e}", flush=True)
                return
        except re.error as e:
            print(f"[faq] bad pattern #{i}: {e}", flush=True)


# === Auto-Tweet-Draft pro Auto-Clip ===
def _queue_tweet_draft(highlight: dict):
    """Schreibt einen Tweet-Draft in tweets-queue.json. Locke postet manuell.
    Spart OAuth-Setup, ist trotzdem 80% des Wertes (Draft macht der Bot)."""
    sample = " | ".join(highlight.get("chat_sample", [])[:3])
    when = time.strftime("%H:%M", time.localtime(highlight.get("ts", time.time())))
    draft = (
        f"Stream-Moment {when}: Chat ist explodiert ({highlight.get('users','?')} User). "
        f"Clip auf dem Kanal. {sample[:120]}"
    )[:280]
    item = {
        "ts": int(highlight.get("ts", time.time())),
        "draft": draft,
        "source": "auto_clip",
    }
    try:
        existing = []
        if os.path.exists(TWEET_QUEUE_PATH):
            with open(TWEET_QUEUE_PATH, "r", encoding="utf-8") as f:
                existing = json.load(f)
        existing.append(item)
        with open(TWEET_QUEUE_PATH, "w", encoding="utf-8") as f:
            json.dump(existing, f, indent=2, ensure_ascii=False)
        print(f"[tweet-queue] draft queued ({len(existing)} pending)", flush=True)
    except Exception as e:
        print(f"[tweet-queue] err: {e}", flush=True)


async def auto_greet_returning_chatter(username: str, prev_msg: str, hours_ago: float):
    """Personalisierter Begruessungssatz fuer wiederkehrenden Chatter. Murdock
    referenziert die letzte Frage und schlaegt eine Bruecke. Fire-and-forget.
    Bei sehr langer Abwesenheit (LONG_ABSENCE_DAYS+) wird der Comeback-Tone aktiv."""
    days_ago = hours_ago / 24
    is_comeback = days_ago >= LONG_ABSENCE_DAYS
    when = (
        f"vor {days_ago:.0f} Tagen" if hours_ago >= 48
        else f"vor {hours_ago:.0f} Stunden"
    )
    if is_comeback:
        sys = (
            "Du bist Murdock Dunkin, der Streaming-Sidekick von Locke. Ein Chatter "
            "ist nach SEHR LANGER Pause zurueck (>30 Tage). Reagiere besonders warm "
            "+ ueberrascht-positiv ('schoen dich wieder zu sehen', 'du warst lange "
            "weg'), referenziere wenn moeglich kurz die letzte Frage. 1 Satz, max 22 "
            "Worte. Sprich mit @username an. KEIN Markdown, keine Emojis. Umlaute als ü/ä/ö/ß. "
            + MURDOCK_STYLE_GUARD
        )
    else:
        sys = (
            "Du bist Murdock Dunkin, der Streaming-Sidekick von Locke. Begruesse einen "
            "WIEDERKEHRENDEN Chatter mit Bezug auf seine letzte Frage. 1 Satz, max 18 "
            "Worte, warm + Charakter, nicht klebrig. Sprich mit @username an. KEIN "
            "Markdown, keine Emojis. Umlaute als ü/ä/ö/ß. "
            + MURDOCK_STYLE_GUARD
        )
    # Long-Term-Notes (REMEMBER_USER) als Persoenlichkeits-Hint einfliessen lassen.
    notes_hint = ""
    info = chat_user_lookup(username)
    if info:
        last_notes = (info.get("notes") or [])[-3:]
        if last_notes:
            notes_hint = "\nWas wir ueber den User wissen:\n" + "\n".join(
                f"- {n.get('text', '')}" for n in last_notes
            )
    user_msg = (
        f"Wiederkehrender Chatter: @{username}\n"
        f"Letzte Frage von ihm ({when}): {prev_msg!r}"
        + notes_hint + "\n"
        "Beispiele:\n"
        "- 'Hey @thomas, du hattest letzte Woche nach OBS gefragt — hat's geklappt?'\n"
        "- '@melly back. Hat dein Setup von neulich Ruhe gegeben?'"
    )
    try:
        resp = await ai.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=80,
            system=sys,
            messages=[{"role": "user", "content": user_msg}],
        )
        greet = resp.content[0].text.strip()
        if _twitch_chat:
            _twitch_chat.send_message(greet)
            print(f"[chat-greet-return] {username}: {greet}", flush=True)
    except Exception as e:
        print(f"[chat-greet-return] err: {e}", flush=True)


async def auto_greet_chatter(username: str):
    """Generate a short Murdock-style greeting for a first-time chatter and post it
    to chat. Async because it does a Haiku call. Runs as fire-and-forget."""
    sys = (
        "Du bist Murdock Dunkin, der Streaming-Sidekick von Locke. Begruesse einen "
        "First-Time-Chatter ganz kurz (1 Satz, max 12 Worte), warm aber mit Charakter, "
        "nicht generisch. Sprich den User direkt mit @username an. KEIN Markdown, "
        "keine Emojis. Schreibe deutsche Umlaute IMMER als ü/ä/ö/ß. "
        + MURDOCK_STYLE_GUARD
    )
    try:
        resp = await ai.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=80,
            system=sys,
            messages=[{"role": "user", "content": f"Neuer Chatter: @{username}"}],
        )
        greet = resp.content[0].text.strip()
        if _twitch_chat:
            _twitch_chat.send_message(greet)
            print(f"[chat-greet] {username}: {greet}", flush=True)
    except Exception as e:
        print(f"[chat-greet] err: {e}", flush=True)


def _check_auto_clip():
    """Scan chat_recent fuer Mood-Spike. Wenn AUTO_CLIP_MIN_MESSAGES Hype-
    Messages von AUTO_CLIP_MIN_USERS unique Usern in AUTO_CLIP_WINDOW_S Sekunden
    auftauchen UND seit letztem Auto-Clip >= AUTO_CLIP_COOLDOWN_S vergangen sind,
    triggert OBS-Replay + Twitch-!clip. Gated hinter _stream_brain_active."""
    global _last_auto_clip_ts
    if not _stream_brain_active or _paused:
        return
    now = time.time()
    # Dynamische Schwellen aus tunables (calibrate_thresholds passt die wochen-
    # weise an die User-Regret-Rate an). Defaults bleiben hartkodierte Constants.
    cd = tunable_get("auto_clip_cooldown_s", AUTO_CLIP_COOLDOWN_S)
    mm = int(tunable_get("auto_clip_min_messages", AUTO_CLIP_MIN_MESSAGES))
    mu = int(tunable_get("auto_clip_min_users", AUTO_CLIP_MIN_USERS))
    if now - _last_auto_clip_ts < cd:
        return
    cutoff = now - AUTO_CLIP_WINDOW_S
    hype_msgs = []
    for ts, user, txt in reversed(list(chat_recent)):
        if ts < cutoff:
            break
        low = txt.lower()
        if any(m in low for m in _HYPE_MARKERS):
            hype_msgs.append((user, txt))
    if len(hype_msgs) < mm:
        return
    unique_users = {u.lower() for u, _ in hype_msgs}
    if len(unique_users) < mu:
        return
    _last_auto_clip_ts = now
    print(f"[auto-clip] spike detected: {len(hype_msgs)} msgs from {len(unique_users)} users", flush=True)
    # Highlight-Snapshot fuer spaeteres VOD-Resuemee
    highlight = {
        "ts": now,
        "type": "auto_clip",
        "users": len(unique_users),
        "msgs": len(hype_msgs),
        "chat_sample": [t for _, t in hype_msgs[:5]],
    }
    _session_highlights.append(highlight)
    # Auto-flag als salient: Chat-Spike mit echter User-Beteiligung. Intensity
    # skaliert mit unique-User-Count (3 User = 5, 5+ User = 7).
    try:
        intensity = min(7, 4 + len(unique_users))
        sample_text = " | ".join(t for _, t in hype_msgs[:3])[:240]
        flag_moment(
            "auto_clip",
            f"Chat-Spike: {len(unique_users)} User, {len(hype_msgs)} Hype-Msgs. {sample_text}",
            intensity=intensity,
            topic="stream",
        )
    except Exception as e:
        print(f"  [auto-clip-flag] err: {e}", flush=True)
    try:
        emit_event("auto_clip", {
            "users": len(unique_users),
            "msgs": len(hype_msgs),
            "sample": [t for _, t in hype_msgs[:3]],
        })
    except Exception as e:
        print(f"  [auto-clip-emit] err: {e}", flush=True)
    # Tweet-Draft an Queue anhaengen (Locke postet manuell)
    try:
        _queue_tweet_draft(highlight)
    except Exception as e:
        print(f"[tweet-queue] err: {e}", flush=True)
    try:
        obs_save_replay()
    except Exception as e:
        print(f"[auto-clip] OBS-Replay err: {e}", flush=True)
    try:
        post_clip_command()
    except Exception as e:
        print(f"[auto-clip] !clip err: {e}", flush=True)
    # Native Helix-Clip (clips:edit scope) — laeuft async, Link wird an
    # _session_highlights[-1] angehaengt sobald Twitch antwortet.
    if _main_loop is not None:
        try:
            asyncio.run_coroutine_threadsafe(create_helix_clip("chat-spike"), _main_loop)
        except Exception as e:
            print(f"[auto-clip] helix-clip schedule err: {e}", flush=True)


def _track_manual_clip(kind: str):
    """Wenn Stream-Brain aktiv ist: jeden manuellen Clip mitloggen fuer VOD-
    Highlights. kind = 'obs_replay' oder 'twitch_clip'."""
    if not _stream_brain_active:
        return
    now = time.time()
    chat_sample = []
    for ts, _user, txt in reversed(list(chat_recent)):
        if ts < now - 30:
            break
        chat_sample.append(txt)
        if len(chat_sample) >= 5:
            break
    _session_highlights.append({
        "ts": now,
        "type": kind,
        "chat_sample": chat_sample,
    })


async def _generate_vod_highlights_summary(reason: str = "manual"):
    """Baut aus _session_highlights ein Top-N-Resuemee in Murdocks Voice via Haiku.
    Spricht es laut + speichert eine Markdown-Datei im Vault unter
    'Murdock Development/Stream-VODs/<datum>.md'. Resettet die Liste am Ende
    NICHT — der Caller (stream_brain_set('off')) macht das beim naechsten ON."""
    if not _session_highlights:
        return
    started = _session_started_ts or time.time()
    duration_min = (time.time() - started) / 60
    # Compact-Eingabe fuer Haiku: nur Highlights, keine Roh-Chat-Lines wenn lang
    items = []
    for i, h in enumerate(_session_highlights, 1):
        when = time.strftime("%H:%M", time.localtime(h["ts"]))
        if h["type"] == "auto_clip":
            extra = f"{h.get('users','?')} User, {h.get('msgs','?')} Msgs"
            sample = " | ".join(h.get("chat_sample", [])[:3])
            items.append(f"{i}. {when} AUTO-CLIP ({extra}) — Chat: {sample}")
        else:
            sample = " | ".join(h.get("chat_sample", [])[:3])
            items.append(f"{i}. {when} {h['type'].upper()} — Chat: {sample}")
    block = "\n".join(items)
    sys_prompt = (
        "Du bist Murdock Dunkin, Streaming-Sidekick von Locke. Hier kommt eine Liste "
        "der Highlight-Events der heutigen Stream-Session. Schreib eine TOP-5-Resuemee "
        "in deinem Stil: 5 nummerierte Bullet-Points, je 1 Satz max 14 Worte, mit Charakter. "
        "Falls weniger als 5 Highlights da sind, nutz alle. Markiere reihenfolgenmaessig "
        "die staerksten Reaktionen oben (auto_clip mit vielen Usern > manueller Clip). "
        "Beginne mit einem 1-Satz-Vorlauf ('Top 5 von der Session, X Stunden:'). KEIN Markdown-"
        "Header, keine Emojis, Umlaute als ü/ä/ö/ß. "
        + MURDOCK_STYLE_GUARD
    )
    user_msg = (
        f"Session-Dauer: {duration_min:.0f} Minuten. {len(_session_highlights)} Highlights insgesamt. "
        f"Anlass des Resuemees: {reason}.\n\n=== Events ===\n{block}"
    )
    try:
        resp = await ai.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=400,
            system=sys_prompt,
            messages=[{"role": "user", "content": user_msg}],
        )
        text = resp.content[0].text.strip()
        text = await validate_voice(text)
        audio = await synthesize_speech(text)
        await broadcast({
            "type": "response",
            "text": text,
            "audio": base64.b64encode(audio).decode("utf-8") if audio else "",
            "audio_format": tts_audio_format(),
        })
        # Im Vault speichern
        if VAULT_ROOT:
            stream_dir = os.path.join(VAULT_ROOT, "Murdock Development", "Stream-VODs")
            os.makedirs(stream_dir, exist_ok=True)
            fname = time.strftime("%Y-%m-%d-%H%M") + ".md"
            try:
                with open(os.path.join(stream_dir, fname), "w", encoding="utf-8") as f:
                    f.write(f"# Stream-Highlights {time.strftime('%Y-%m-%d %H:%M')}\n\n")
                    f.write(f"Dauer: {duration_min:.0f} Minuten | {len(_session_highlights)} Events\n\n")
                    f.write(f"## Murdocks Resuemee\n\n{text}\n\n")
                    f.write(f"## Roh-Events\n\n{block}\n")
                print(f"[vod-highlights] saved {fname}", flush=True)
            except Exception as e:
                print(f"[vod-highlights] save err: {e}", flush=True)
    except Exception as e:
        print(f"[vod-highlights] err: {e}", flush=True)


def post_clip_command():
    """Send '!clip' to Twitch chat — triggers the channel's clip bot
    (Nightbot/StreamElements/native Twitch). Bypass CHAT_POST_RESPONSES gate
    because this is an explicit user-requested chat command, not a Murdock-reply mirror."""
    if not _twitch_chat:
        return "Twitch nicht verbunden."
    try:
        _twitch_chat.send_message("!clip")
        print("[twitch] sent !clip", flush=True)
        return "!clip im Chat"
    except Exception as e:
        print(f"[twitch] !clip err: {e}", flush=True)
        return f"Fehler: {e}"


async def process_chat_message(username: str, user_text: str):
    """Chat-driven inquiry. Result is broadcast to all connected views.
    Username is included so Murdock can address the viewer.

    Privileged actions (Szenen, Mic, Tasks, Journal, OBS, persoenliche Daten) sind
    fuer Zuschauer geblockt — beide Schichten:
      (1) Prompt-Hinweis an Claude, damit er gar nicht erst versucht
      (2) Server-seitiger Allowlist-Filter, der trotzdem geschriebene Tags wegwirft
    Streamer + chat_privileged_users umgehen den Filter."""
    session = "twitch_chat"
    is_privileged = username.lower() in CHAT_PRIVILEGED_USERS

    # Recall VOR dem Track lesen, damit die Zaehlung die *frueheren* Interaktionen
    # zeigt und Murdock persoenlich antworten kann (nicht nur beim Greeting).
    recall_hint = ""
    _prior = chat_user_lookup(username)
    if _prior:
        _notes = [n.get("text", "") for n in (_prior.get("notes") or [])][-5:]
        _bits = []
        if _prior.get("interaction_count"):
            _bits.append(f"{_prior['interaction_count']} fruehere Interaktionen")
        if _notes:
            _bits.append("bekannt: " + "; ".join(_notes))
        if _bits:
            recall_hint = (
                f"\n[Was du ueber @{username} weisst: " + " | ".join(_bits)
                + ". Beziehe dich natuerlich darauf wenn es passt, aber erzwinge es nicht.]"
            )

    # Track interaction so we can do returning-chatter-greetings beim naechsten Visit.
    chat_user_track(username, user_text)

    if is_privileged:
        annotated = f"{username} (privilegierter User) fragt im Chat: {user_text}"
    else:
        allowed = ", ".join(sorted(CHAT_PUBLIC_ACTIONS)) or "(keine)"
        annotated = (
            f"Twitch-Zuschauer '{username}' fragt im Chat. WICHTIG: Du sprichst NICHT mit "
            f"Locke, sondern mit einem Zuschauer ohne Privilegien. NIEMALS Szene wechseln, "
            f"Mic, OBS, App-Steuerung, Tasks, Journal, Vault, REMEMBER/FORGET oder persoenliche "
            f"Daten anfassen. Erlaubte ACTION-Tags: {allowed}. Wenn der Zuschauer etwas "
            f"Privilegiertes will, sag freundlich aber bestimmt 'Das macht Murdock nur fuer Locke'. "
            f"Frage: {user_text}"
        )
    annotated += recall_hint
    append_to_conversation(session, "user", annotated)
    history = conversations[session][-12:]

    reply = await call_llm(history, max_tokens=300, label="twitch")
    print(f"  LLM (chat) raw: {reply[:200]}", flush=True)
    spoken_text, action = extract_action(reply)
    spoken_text, mood_sid = _extract_mood(spoken_text)  # strip [mood:X] for transcript

    # Auto-Note: nebenlaeufig pruefen, ob im Wortwechsel ein dauerhafter Fakt steckt.
    if CHAT_AUTO_NOTES:
        asyncio.create_task(extract_and_store_chat_note(username, user_text, spoken_text))

    # Server-side enforcement: Drop any action-tag a Zuschauer issued outside the allowlist.
    # Privileged users get full action set (legacy behaviour). Note: even allowed actions
    # are not currently EXECUTED by chat path — they're only stripped from spoken text.
    if action and not is_privileged and action.get("type", "").upper() not in CHAT_PUBLIC_ACTIONS:
        print(f"  [chat-guard] dropped {action['type']} from {username}", flush=True)
        # Speak text already stripped — no additional refusal needed since prompt prevented it.

    if not spoken_text:
        return

    audio = await synthesize_speech(spoken_text, mood_sid=mood_sid)
    print(f"  Murdock (chat -> {username}): {spoken_text[:80]}", flush=True)
    append_to_conversation(session, "assistant", spoken_text)
    await broadcast({
        "type": "response",
        "text": spoken_text,
        "audio": base64.b64encode(audio).decode("utf-8") if audio else "",
        "audio_format": tts_audio_format(),
    })
    post_to_twitch(spoken_text, mention=username)


def on_chat_message(username: str, text: str):
    """Called from the Twitch IRC thread — schedules processing on the main asyncio loop.
    Also: feeds the rolling buffer for mood-analysis, captures questions, and auto-greets
    first-time chatters. All buffer ops happen BEFORE the !murdock-command filter."""
    text = text.strip()
    if not text:
        return
    now = time.time()
    uname_lc = username.lower()

    # --- Buffer für Stimmungsanalyse ---
    chat_recent.append((now, username, text))

    # --- Auto-Clip bei Mood-Spike (gated hinter Stream-Brain on/off) ---
    try:
        _check_auto_clip()
    except Exception as e:
        print(f"[auto-clip] check err: {e}", flush=True)

    # --- FAQ-Auto-Antwort: Pattern-Match auf Chat-Line ---
    try:
        if not text.startswith("!"):
            _check_faq_match(text)
    except Exception as e:
        print(f"[faq] check err: {e}", flush=True)

    # --- Bot-Befehle (!uptime, !followage, !title, !song, !quote) ---
    if text.startswith("!") and _twitch_chat and _twitch_chat.bot_username and _twitch_chat.oauth_token and _main_loop is not None:
        # Cooldown pro Bot-Befehl: 5s
        cmd_word = text.split()[0].lower()
        cmd_args = text[len(cmd_word):].strip()
        last = _bot_cmd_last.get(cmd_word, 0.0)
        if now - last >= 5.0 and cmd_word in BOT_COMMAND_HANDLERS:
            _bot_cmd_last[cmd_word] = now
            asyncio.run_coroutine_threadsafe(
                BOT_COMMAND_HANDLERS[cmd_word](username, cmd_args), _main_loop
            )

    # --- Loyalty-Tracking: pro Stream pro User 1x (gated hinter Stream-Live-State) ---
    try:
        loyalty_track_attendance(username)
    except Exception as e:
        print(f"[loyalty] err: {e}", flush=True)

    # --- Frage-Queue: Nachrichten mit '?' am Ende oder mittendrin ab 5 Zeichen ---
    if "?" in text and len(text) >= 5 and not text.startswith("!"):
        chat_questions.append((now, username, text))

    # --- Auto-Greet First-Time-Chatter ODER Returning-Chatter ---
    is_bot = TWITCH_BOT_USERNAME and uname_lc == TWITCH_BOT_USERNAME.lower()
    is_streamer = uname_lc == TWITCH_CHANNEL.lower()
    is_command = text.startswith("!")
    if (CHAT_AUTO_GREET and not is_bot and not is_streamer and not is_command
            and uname_lc not in chat_seen_users):
        chat_seen_users.add(uname_lc)
        global _chat_greet_last
        if now - _chat_greet_last > CHAT_GREET_INTERVAL and _main_loop is not None:
            # Pruefen ob's ein wiederkehrender Chatter ist (in DB + lange weg).
            prior = chat_user_lookup(username)
            if prior and (now - prior["last_seen"]) >= CHAT_RETURN_THRESHOLD_S:
                hours_ago = (now - prior["last_seen"]) / 3600.0
                _chat_greet_last = now
                asyncio.run_coroutine_threadsafe(
                    auto_greet_returning_chatter(username, prior["last_msg"], hours_ago),
                    _main_loop,
                )
            elif not prior:
                # Echter First-Timer.
                _chat_greet_last = now
                asyncio.run_coroutine_threadsafe(auto_greet_chatter(username), _main_loop)
            # Sonst: war kuerzlich da, kein Greeting noetig (still da).
    else:
        chat_seen_users.add(uname_lc)

    # --- Passives Tracking: last_seen fuer JEDEN Chatter, auch stille Lurker. ---
    # NACH dem Greet-Block, damit das Returning-Greeting oben noch das alte last_seen
    # sieht. Throttled + bumpt nicht interaction_count.
    if not is_bot and not is_command:
        try:
            chat_user_touch(username, text)
        except Exception as e:
            print(f"[chat-touch] err: {e}", flush=True)

    # --- !murdock command path (existing flow) ---
    if not text.lower().startswith(CHAT_COMMAND):
        return
    payload = text[len(CHAT_COMMAND):].strip()
    if not payload:
        return

    last = chat_last_request.get(uname_lc, 0.0)
    if now - last < CHAT_COOLDOWN:
        return
    chat_last_request[uname_lc] = now

    print(f"[chat] {username}: {payload}", flush=True)
    if _main_loop is not None:
        asyncio.run_coroutine_threadsafe(process_chat_message(username, payload), _main_loop)


@app.on_event("startup")
async def _startup():
    global _main_loop, _twitch_chat, _proactive_task
    _main_loop = asyncio.get_running_loop()
    # OBS Replay-Buffer-Capture: lauscht auf ReplayBufferSaved und kopiert die
    # MP4 in CLIP_OUTPUT_DIR/pending/. Wird vom F12-Hotkey + Voice-Trigger
    # CLIP_LAST_N ausgeloest. Tolerant gegen offline OBS.
    _setup_obs_event_listener()
    _proactive_task = asyncio.create_task(_proactive_22h_loop())
    print("[murdock] proactive 22:00 Tagesabschluss-Loop aktiv", flush=True)
    asyncio.create_task(_stream_brain_loop())
    print("[murdock] Stream-Brain-Loop bereit (default off, Toggle per ACTION:STREAM_BRAIN)", flush=True)
    asyncio.create_task(_reminder_loop())
    print("[murdock] Reminder-Loop aktiv (pollt jede Minute)", flush=True)
    asyncio.create_task(_slow_mode_loop())
    print("[murdock] Slow-Mode-Auto-Loop bereit (gated hinter Stream-Brain)", flush=True)
    asyncio.create_task(_live_state_loop())
    print("[murdock] Live-State-Loop bereit (Discord-Ping bei Stream-Start, Auto-Summary bei Ende)", flush=True)
    asyncio.create_task(_eventsub_loop())
    asyncio.create_task(_live_chatters_loop())
    print("[murdock] Live-Chatters-Loop bereit (echte Echtzeit-Anwesenheitsliste, alle 45s)", flush=True)
    asyncio.create_task(_sentiment_watch_loop())
    print("[murdock] Sentiment-Watch-Loop bereit (gated hinter Stream-Live)", flush=True)
    asyncio.create_task(_trigger_idle_loop())
    print(f"[murdock] Trigger-Loop aktiv ({len(TRIGGERS)} Trigger geladen)", flush=True)
    asyncio.create_task(_backfill_embeddings())
    print("[murdock] Embedding-Backfill scheduled (semantische Salience)", flush=True)
    asyncio.create_task(_vault_embedding_backfill_once())
    print("[murdock] Vault-Embedding-Backfill scheduled (Notizen ohne Embedding)", flush=True)
    asyncio.create_task(_outcome_sampler_loop())
    print("[murdock] Outcome-Sampler-Loop aktiv (Action-Folgen-Tracking)", flush=True)
    asyncio.create_task(_continuous_vision_loop())
    print("[murdock] Continuous-Vision-Loop scheduled (default off, ACTION:VISION_TOGGLE)", flush=True)
    asyncio.create_task(_counterfactual_loop())
    print("[murdock] Counterfactual-Replay-Loop scheduled (taeglich 03:30 — 10 random pairs)", flush=True)
    asyncio.create_task(_nightly_learning_loop())
    print("[murdock] Nightly-Learning-Loop scheduled (taeglich 23:00 — Self-Review + Judge-Kritik-Mining)", flush=True)
    asyncio.create_task(_vault_index_loop())
    print("[murdock] Vault-Indexer-Loop aktiv (inkrementell alle 10min)", flush=True)
    asyncio.create_task(_decay_forgetting_loop())
    print("[murdock] Decay-Forgetting-Loop scheduled (Sonntag 04:00 — archiviert stale memory)", flush=True)
    asyncio.create_task(_contradiction_loop())
    print("[murdock] Contradiction-Check-Loop scheduled (Sonntag 04:30 — find conflicting lessons)", flush=True)
    asyncio.create_task(_pattern_mining_loop())
    print("[murdock] Pattern-Mining-Loop aktiv (stuendlich — temporale + sequenzielle Patterns)", flush=True)
    asyncio.create_task(_experiment_loop())
    print("[murdock] Self-Experiment-Loop scheduled (6h-Tick — auto A/B bei Judge-Schwaeche)", flush=True)
    asyncio.create_task(_causal_mining_loop())
    print("[murdock] Causal-Mining-Loop scheduled (taeglich 02:30 — A->B Probabilities)", flush=True)
    asyncio.create_task(_outbound_initiative_loop())
    print("[murdock] Outbound-Initiative-Loop aktiv (5min-Tick, max 3/Tag, gated)", flush=True)
    asyncio.create_task(_meta_goal_loop())
    print("[murdock] Meta-Goal-Loop scheduled (Sonntag 04:45 — autonome Goal-Vorschlaege)", flush=True)
    asyncio.create_task(_identity_drift_loop())
    print("[murdock] Identity-Drift-Loop scheduled (taeglich 05:00 — Monats-Snapshots)", flush=True)
    asyncio.create_task(_predictive_avoidance_loop())
    print("[murdock] Predictive-Avoidance-Loop aktiv (10min-Tick, max 1/h, gated)", flush=True)
    # Warm up Piper so the first user request doesn't pay model-load + first-synth
    # cost (~0.5–2s). Runs in the executor so it doesn't block server bind.
    if TTS_ENGINE == "piper":
        async def _warmup():
            try:
                t0 = time.time()
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, _synth_piper_sentence_sync, "Initialisiere.", None)
                print(f"[piper] warmup done in {time.time() - t0:.2f}s", flush=True)
            except Exception as e:
                print(f"[piper] warmup failed: {e}", flush=True)
        asyncio.create_task(_warmup())
    if TWITCH_CHANNEL:
        from chat import TwitchChat
        _twitch_chat = TwitchChat(
            TWITCH_CHANNEL, on_chat_message,
            bot_username=TWITCH_BOT_USERNAME,
            oauth_token=TWITCH_OAUTH_TOKEN,
            on_event=on_twitch_event,
        )
        _twitch_chat.start()
        mode = "read+write" if (TWITCH_BOT_USERNAME and TWITCH_OAUTH_TOKEN) else "read-only"
        print(f"[chat] Twitch enabled for #{TWITCH_CHANNEL} ({mode}), trigger '{CHAT_COMMAND}' (cooldown {CHAT_COOLDOWN:.0f}s)", flush=True)
    else:
        print("[chat] no twitch_channel set in config; chat integration disabled", flush=True)


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    global _greeted
    await ws.accept()
    ws_clients.append(ws)
    # Shared session ID across desktop, OBS source, and STT daemon — they all
    # represent the same physical user. Twitch chat keeps its own session.
    session_id = "user_local"
    print(f"[murdock] Client connected ({len(ws_clients)} total)", flush=True)

    # Greet once per server lifetime, on the first WS connect
    if not _greeted:
        _greeted = True
        try:
            await process_message(session_id, "Murdock Dunkin activate", ws)
        except Exception as e:
            print(f"[murdock] greeting err: {e}", flush=True)
            _greeted = False  # let the next connect retry

    try:
        while True:
            data = await ws.receive_json()
            user_text = data.get("text", "").strip()
            if not user_text:
                continue

            print(f"  You:    {user_text}", flush=True)
            if is_duplicate_user_msg(session_id, user_text):
                print(f"  [dedup] dropping ws duplicate within {DEDUP_WINDOW_S}s", flush=True)
                continue

            # Pause / silence-mode: short hotwords that flip a flag without invoking the LLM.
            # While paused, every other message is dropped silently — no TTS, no broadcast.
            global _paused
            hot = check_pause_hotword(user_text)
            if hot == "pause":
                _paused = True
                print(f"  [pause] enabled", flush=True)
                await broadcast({"type": "transcript", "role": "murdock", "text": "(pausiert)"})
                continue
            if hot == "resume":
                _paused = False
                print(f"  [pause] disabled", flush=True)
                await broadcast({"type": "transcript", "role": "murdock", "text": "(wieder da)"})
                continue
            if _paused:
                print(f"  [pause] dropped: {user_text[:60]}", flush=True)
                continue

            # Broadcast user transcript to ALL views (desktop + OBS source)
            await broadcast({"type": "transcript", "role": "user", "text": user_text})
            await process_message(session_id, user_text, ws)

    except WebSocketDisconnect:
        pass
    finally:
        if ws in ws_clients:
            ws_clients.remove(ws)


app.mount("/static", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "frontend")), name="static")


@app.get("/")
async def serve_index():
    return FileResponse(os.path.join(os.path.dirname(__file__), "frontend", "index.html"))


@app.post("/trigger")
async def trigger_listen():
    """External hotkey daemon hits this to start voice capture in the browser."""
    await broadcast({"type": "trigger_listen"})
    return {"ok": True}


@app.get("/dashboard")
async def dashboard():
    """Single-Page Observability-View: was Murdock gerade weiss/denkt/plant.
    Auto-refresh alle 10s via Meta-Refresh. Plain HTML, no JS framework noetig."""
    now = int(time.time())
    # ToM
    tom = tom_get_all()
    tom_rows = []
    for k, info in sorted(tom.items()):
        if k not in _TOM_KEYS:
            continue
        age_min = max(0, int((now - info["updated_at"]) / 60))
        tom_rows.append(
            f"<tr><td>{k}</td><td>{info['value']}</td>"
            f"<td>{info['confidence']}/10</td><td>vor {age_min}m</td>"
            f"<td><code>{(info['evidence'] or '')[:80]}</code></td></tr>"
        )
    # Goals
    try:
        with _db_lock:
            goals = _db.execute(
                "SELECT name, description, target_date, paused, last_progress_at, "
                "progress_count, conflict_count, created_at FROM goals "
                "ORDER BY paused ASC, created_at DESC"
            ).fetchall()
    except Exception:
        goals = []
    goal_rows = []
    for n, d, td, paused, lp, pc, cc, ca in goals:
        on = "pausiert" if paused else "aktiv"
        td_str = td if td else "-"
        last = "-" if not lp else f"vor {int((now-lp)/86400)}d"
        goal_rows.append(
            f"<tr><td>{n}</td><td>{(d or '')[:80]}</td>"
            f"<td>{on}</td><td>{td_str}</td><td>{pc}</td><td>{cc}</td><td>{last}</td></tr>"
        )
    # Salient Top-5
    salient = query_salient(query="", limit=5, max_age_days=90, min_score=1.5)
    sal_rows = []
    for m in salient:
        age = "heute" if m["age_days"] < 1 else f"vor {m['age_days']}d"
        sal_rows.append(
            f"<tr><td>{m['source']}</td><td>{age}</td>"
            f"<td>{m['intensity']}</td><td>{m['score']}</td>"
            f"<td>{m['summary'][:140]}</td></tr>"
        )
    # Open Followups
    fs = followup_open(limit=10, max_age_days=60)
    fs_rows = []
    for fid, ts, q, c in fs:
        age_d = int((now - ts) / 86400)
        fs_rows.append(
            f"<tr><td>{fid}</td><td>vor {age_d}d</td>"
            f"<td>{q[:140]}</td><td>{(c or '')[:80]}</td></tr>"
        )
    # Triggers
    trig_rows = []
    for name, t in TRIGGERS.items():
        on = "an" if t.get("enabled", True) else "aus"
        ev = t.get("event", "?")
        at = (t.get("action") or {}).get("type", "?")
        last = t.get("last_fired", 0)
        last_str = "nie" if not last else f"vor {int((now-last)/86400)}d"
        trig_rows.append(
            f"<tr><td>{name}</td><td>{on}</td><td>{ev}</td>"
            f"<td>{at}</td><td>{t.get('cooldown_min','?')}m</td><td>{last_str}</td></tr>"
        )
    # Tunables
    try:
        with _db_lock:
            tun_rows_raw = _db.execute(
                "SELECT key, value, updated_at, reason FROM tunables ORDER BY updated_at DESC"
            ).fetchall()
    except Exception:
        tun_rows_raw = []
    tun_rows = []
    for k, v, ts, r in tun_rows_raw:
        age_d = int((now - ts) / 86400)
        tun_rows.append(
            f"<tr><td>{k}</td><td>{v}</td><td>vor {age_d}d</td><td>{r[:120]}</td></tr>"
        )
    # Regret-Rate letzte 7d
    try:
        cutoff = now - 7 * 86400
        with _db_lock:
            regret = _db.execute(
                "SELECT rl.action_type, COUNT(*) FROM regret_log rl WHERE rl.ts >= ? "
                "GROUP BY rl.action_type ORDER BY 2 DESC LIMIT 10",
                (cutoff,),
            ).fetchall()
    except Exception:
        regret = []
    regret_rows = [f"<tr><td>{at}</td><td>{n}</td></tr>" for at, n in regret]
    # Letzte 10 Actions
    try:
        with _db_lock:
            recent = _db.execute(
                "SELECT ts, action_type, payload FROM action_log ORDER BY ts DESC LIMIT 15"
            ).fetchall()
    except Exception:
        recent = []
    rec_rows = []
    for ts, at, pay in recent:
        when = time.strftime("%H:%M:%S", time.localtime(ts))
        rec_rows.append(
            f"<tr><td>{when}</td><td>{at}</td><td><code>{(pay or '')[:120]}</code></td></tr>"
        )
    # Curiosity
    curi = curiosity_check(max_questions=5)
    curi_rows = [
        f"<tr><td>{c['priority']}</td><td>{c['kind']}</td><td>{c['question'][:160]}</td></tr>"
        for c in curi
    ]
    # Interventions + Agent-Runs (Layer 30 + 31)
    try:
        with _db_lock:
            interv_recent = _db.execute(
                "SELECT ts, causal_basis, risk_score, intervention_text "
                "FROM interventions_log ORDER BY ts DESC LIMIT 5"
            ).fetchall()
            agent_recent = _db.execute(
                "SELECT ts, n_steps, total_usd, tools_used, success "
                "FROM agent_run_log ORDER BY ts DESC LIMIT 5"
            ).fetchall()
            interv_today = _db.execute(
                "SELECT COUNT(*) FROM interventions_log WHERE ts >= ?",
                (int(time.mktime(time.strptime(time.strftime("%Y-%m-%d"), "%Y-%m-%d"))),),
            ).fetchone()[0]
    except Exception:
        interv_recent = []; agent_recent = []; interv_today = 0
    interv_rows = []
    for ts, basis, score, txt in interv_recent:
        d = time.strftime("%m-%d %H:%M", time.localtime(ts))
        try:
            b = json.loads(basis)
            src = b.get("source", "?")
        except Exception:
            src = "?"
        interv_rows.append(f"<tr><td>{d}</td><td>{src}</td><td>{score:.2f}</td>"
                           f"<td>{(txt or '')[:200]}</td></tr>")
    agent_rows = []
    for ts, steps, usd, tools, ok in agent_recent:
        d = time.strftime("%m-%d %H:%M", time.localtime(ts))
        status = "OK" if ok else "ABORT"
        agent_rows.append(f"<tr><td>{d}</td><td>{status}</td><td>{steps}</td>"
                          f"<td>${usd:.4f}</td><td><code>{(tools or '')[:120]}</code></td></tr>")

    # Outbound + Vault-Changes + Goal-Suggestions + Identity-Snapshot
    try:
        with _db_lock:
            outb_today = _db.execute(
                "SELECT COUNT(*) FROM outbound_initiatives WHERE ts >= ?",
                (int(time.mktime(time.strptime(time.strftime("%Y-%m-%d"), "%Y-%m-%d"))),),
            ).fetchone()[0]
            outb_recent = _db.execute(
                "SELECT ts, trigger_reason, utterance FROM outbound_initiatives "
                "ORDER BY ts DESC LIMIT 5"
            ).fetchall()
            vchg_n = _db.execute(
                "SELECT COUNT(*) FROM vault_changes WHERE ts_detected >= ?",
                (int(time.time()) - 86400,),
            ).fetchone()[0]
            vchg_recent = _db.execute(
                "SELECT ts_detected, change_kind, title, path FROM vault_changes "
                "ORDER BY ts_detected DESC LIMIT 5"
            ).fetchall()
            gsugg_rows = _db.execute(
                "SELECT id, ts, proposed_name, description, score FROM goal_suggestions "
                "WHERE status='open' ORDER BY score DESC LIMIT 5"
            ).fetchall()
            ident_rows = _db.execute(
                "SELECT month, summary, sentiment_balance, n_events FROM identity_snapshots "
                "ORDER BY month DESC LIMIT 3"
            ).fetchall()
    except Exception:
        outb_today = 0; outb_recent = []
        vchg_n = 0; vchg_recent = []
        gsugg_rows = []; ident_rows = []
    outb_rows_html = []
    for ts, trig, utt in outb_recent:
        d = time.strftime("%m-%d %H:%M", time.localtime(ts))
        outb_rows_html.append(f"<tr><td>{d}</td><td>{trig}</td><td>{(utt or '')[:160]}</td></tr>")
    vchg_rows_html = []
    for ts, kind, title, path in vchg_recent:
        d = time.strftime("%m-%d %H:%M", time.localtime(ts))
        vchg_rows_html.append(f"<tr><td>{d}</td><td>{kind}</td><td>{(title or '')[:60]}</td>"
                              f"<td><code>{(path or '')[:80]}</code></td></tr>")
    gsugg_html = []
    for sid, ts, name, desc, sc in gsugg_rows:
        d = time.strftime("%m-%d", time.localtime(ts))
        gsugg_html.append(f"<tr><td>[{sid}]</td><td>{name}</td><td>{sc:.1f}</td>"
                          f"<td>{d}</td><td>{(desc or '')[:140]}</td></tr>")
    ident_html = []
    for m, summ, sb, n in ident_rows:
        ident_html.append(f"<tr><td>{m}</td><td>{n}</td><td>{sb:+.2f}</td>"
                          f"<td>{(summ or '')[:200]}</td></tr>")

    # Pattern-Suggestions (open) + active experiment + causal-top
    try:
        with _db_lock:
            pat_rows_raw = _db.execute(
                "SELECT id, ts, pattern_type, summary, score FROM pattern_suggestions "
                "WHERE status='open' ORDER BY score DESC LIMIT 6"
            ).fetchall()
            tom_alt_rows = _db.execute(
                "SELECT key, value, confidence, updated_at FROM tom_alternatives "
                "ORDER BY updated_at DESC LIMIT 6"
            ).fetchall()
            causal_rows = _db.execute(
                "SELECT antecedent, consequent, probability, n_observations, n_total "
                "FROM causal_links WHERE probability >= 0.4 "
                "ORDER BY probability DESC LIMIT 8"
            ).fetchall()
    except Exception:
        pat_rows_raw = []
        tom_alt_rows = []
        causal_rows = []
    pat_rows = []
    for pid, pts, ptype, summ, score in pat_rows_raw:
        d = time.strftime("%m-%d %H:%M", time.localtime(pts))
        pat_rows.append(f"<tr><td>[{pid}]</td><td>{ptype}</td><td>{d}</td>"
                         f"<td>{score:.1f}</td><td>{summ[:160]}</td></tr>")
    tom_alt_dashboard = []
    for k, v, c, ts in tom_alt_rows:
        eff = tom_decayed_confidence(int(c), int(ts))
        d = time.strftime("%m-%d %H:%M", time.localtime(ts))
        tom_alt_dashboard.append(
            f"<tr><td>{k}</td><td>{v}</td><td>{c} (eff {eff:.1f})</td><td>{d}</td></tr>"
        )
    causal_dashboard = []
    for a, c, prob, nobs, ntot in causal_rows:
        causal_dashboard.append(
            f"<tr><td>{a}</td><td>{c}</td><td>{prob:.2f}</td><td>{nobs}/{ntot}</td></tr>"
        )
    exp_active = experiment_active()
    exp_block = ""
    if exp_active:
        exp_block = (
            f"<div style='padding:6px 8px;background:#1a1f24;border-radius:4px'>"
            f"<b>Experiment #{exp_active['id']}</b> testet "
            f"<code>{exp_active['param_name']}</code> fuer Kategorie "
            f"<b>{exp_active['category']}</b> &mdash; "
            f"A={exp_active['variant_a']} (n={exp_active['n_a']}, score {exp_active['score_a']:.2f}) "
            f"vs B={exp_active['variant_b']} (n={exp_active['n_b']}, score {exp_active['score_b']:.2f})"
            f"</div>"
        )
    else:
        exp_block = "<div class='empty' style='padding:6px 8px'>Kein laufendes Experiment</div>"

    # Cost-Summary (24h + 7d)
    cost_24h = cost_summary(window_h=24)
    cost_7d = cost_summary(window_h=168)
    cost_budget = tunable_get("cost_daily_budget_usd", 5.0)
    cost_pct = (cost_24h['total_usd'] / cost_budget * 100) if cost_budget > 0 else 0
    cost_layer_rows = []
    for r in cost_24h["by_layer"][:8]:
        cost_layer_rows.append(
            f"<tr><td>{r['layer']}</td><td>${r['usd']:.4f}</td>"
            f"<td>{r['calls']}</td><td>{r['input']}</td>"
            f"<td>{r['output']}</td><td>{r['cache_read']}</td></tr>"
        )
    cost_color = "#9c9" if cost_pct < 80 else "#cc6" if cost_pct < 100 else "#c66"
    # Archive count
    try:
        with _db_lock:
            arch_n = _db.execute("SELECT COUNT(*) FROM archived_memory WHERE restored_at=0").fetchone()[0]
            arch_recent = _db.execute(
                "SELECT id, ts_archived, kind, summary FROM archived_memory "
                "WHERE restored_at=0 ORDER BY ts_archived DESC LIMIT 5"
            ).fetchall()
            contra_open = _db.execute(
                "SELECT id, ts, lesson_a, lesson_b, contradiction_summary FROM lesson_contradictions "
                "WHERE status='open' ORDER BY ts DESC LIMIT 5"
            ).fetchall()
    except Exception:
        arch_n = 0
        arch_recent = []
        contra_open = []
    arch_rows = []
    for aid, ats, kind, summ in arch_recent:
        d = time.strftime("%m-%d", time.localtime(ats))
        arch_rows.append(f"<tr><td>[{aid}]</td><td>{kind}</td><td>{d}</td><td>{(summ or '')[:140]}</td></tr>")
    contra_rows = []
    for cid, cts, a, b, summ in contra_open:
        d = time.strftime("%m-%d", time.localtime(cts))
        contra_rows.append(
            f"<tr><td>[{cid}]</td><td>{d}</td><td>{(summ or '')[:80]}</td>"
            f"<td>{(a or '')[:120]}</td><td>{(b or '')[:120]}</td></tr>"
        )

    # Vault-Index Stats
    try:
        with _db_lock:
            v_total = _db.execute("SELECT COUNT(*) FROM vault_index").fetchone()[0]
            v_embedded = _db.execute("SELECT COUNT(*) FROM vault_index WHERE embed IS NOT NULL").fetchone()[0]
            v_latest = _db.execute(
                "SELECT path, title, indexed_at FROM vault_index "
                "ORDER BY indexed_at DESC LIMIT 6"
            ).fetchall()
    except Exception:
        v_total = v_embedded = 0
        v_latest = []
    v_rows = []
    for path, title, ia in v_latest:
        when = time.strftime("%H:%M:%S", time.localtime(ia)) if ia else "—"
        v_rows.append(f"<tr><td>{when}</td><td>{(title or '')[:60]}</td>"
                      f"<td><code>{(path or '')[:80]}</code></td></tr>")
    last_scan_age = "nie" if not _VAULT_INDEX_LAST_SCAN else f"vor {int((now - _VAULT_INDEX_LAST_SCAN)/60)}min"
    # Atomic Notes der letzten Tage (action_log JOURNAL ist getrennt, Atomic = ATOMIC_NOTE actions)
    try:
        with _db_lock:
            atomic_rows_raw = _db.execute(
                "SELECT ts, payload FROM action_log WHERE action_type='ATOMIC_NOTE' "
                "ORDER BY ts DESC LIMIT 5"
            ).fetchall()
    except Exception:
        atomic_rows_raw = []
    atomic_rows = []
    for ts, payload in atomic_rows_raw:
        when = time.strftime("%m-%d %H:%M", time.localtime(ts))
        atomic_rows.append(f"<tr><td>{when}</td><td>{(payload or '')[:120]}</td></tr>")

    # Judge rolling-avg (letzte 10 + 7d)
    judge_short = recent_critique_summary(limit=10, max_age_h=48)
    judge_week = recent_critique_summary(limit=200, max_age_h=168)
    # Counterfactual letzte 5
    try:
        with _db_lock:
            cf_rows_raw = _db.execute(
                "SELECT ts_replay, user_text, alternative_reply, critique "
                "FROM counterfactual_log ORDER BY ts_replay DESC LIMIT 5"
            ).fetchall()
    except Exception:
        cf_rows_raw = []
    cf_rows = []
    for ts, ut, alt, crit in cf_rows_raw:
        when = time.strftime("%m-%d %H:%M", time.localtime(ts))
        cf_rows.append(
            f"<tr><td>{when}</td><td>{(ut or '')[:60]}</td>"
            f"<td>{(alt or '')[:100]}</td><td>{(crit or '')[:80]}</td></tr>"
        )
    # External signals snapshot
    ext_sig = _external_signals_collect()
    ext_parts = []
    if ext_sig.get("cpu_pct") is not None:
        ext_parts.append(f"CPU {ext_sig['cpu_pct']:.0f}%")
    if ext_sig.get("ram_pct") is not None:
        ext_parts.append(f"RAM {ext_sig['ram_pct']:.0f}%")
    if ext_sig.get("vram_pct") is not None:
        ext_parts.append(f"VRAM {ext_sig['vram_pct']:.0f}%")
    if ext_sig.get("calendar_events_next_4h", 0) > 0:
        nm = ext_sig.get("calendar_next_event_minutes")
        ext_parts.append(f"Cal 4h: {ext_sig['calendar_events_next_4h']}" +
                         (f" (naechster {nm}min)" if nm else ""))
    if ext_sig.get("minutes_since_last_msg") is not None:
        ext_parts.append(f"idle {ext_sig['minutes_since_last_msg']}min")
    ext_parts.append(f"daypart={ext_sig['daypart']}")
    ext_str = " | ".join(ext_parts)
    # Prefetch active
    pf_active = len(_prefetch_cache)

    # Broker log letzte 10 Decisions
    try:
        with _db_lock:
            broker_rows_raw = _db.execute(
                "SELECT ts, user_excerpt, decision_json FROM broker_log "
                "ORDER BY ts DESC LIMIT 10"
            ).fetchall()
    except Exception:
        broker_rows_raw = []
    broker_rows = []
    for ts, ex, dj in broker_rows_raw:
        when = time.strftime("%H:%M:%S", time.localtime(ts))
        try:
            d = json.loads(dj)
            focus = d.get("focus", "?")
            style = d.get("voice_style", "?")
            mlen = d.get("max_length_chars", "?")
            sup = ",".join(d.get("suppress", [])) or "-"
            reas = "; ".join(d.get("reasoning", [])[:2])[:140]
        except Exception:
            focus = style = mlen = sup = reas = "?"
        broker_rows.append(
            f"<tr><td>{when}</td><td>{(ex or '')[:60]}</td>"
            f"<td>{focus}</td><td>{style}</td><td>{mlen}</td>"
            f"<td>{sup}</td><td>{reas}</td></tr>"
        )
    # Speaking state
    speaking = "Ja" if is_currently_speaking() else "Nein"
    paused_str = "Ja" if _paused else "Nein"
    brain_str = "an" if _stream_brain_active else "aus"
    live_str = "Ja" if _stream_live_state.get("live") else "Nein"
    vision_str = "an" if _continuous_vision_enabled else "aus"
    n_clients = len(ws_clients)

    html = f"""<!DOCTYPE html>
<html><head>
<meta charset="utf-8">
<meta http-equiv="refresh" content="10">
<title>Murdock Dashboard</title>
<style>
body {{ background: #0f1419; color: #d4d4d4; font-family: -apple-system, Consolas, monospace;
       padding: 16px; margin: 0; font-size: 13px; }}
h1 {{ color: #ffd700; margin: 0 0 8px 0; font-size: 18px; }}
h2 {{ color: #6cb6ff; margin: 18px 0 4px 0; font-size: 14px; border-bottom: 1px solid #333;
       padding-bottom: 4px; }}
table {{ width: 100%; border-collapse: collapse; margin: 4px 0; }}
th, td {{ text-align: left; padding: 4px 8px; border-bottom: 1px solid #1f2429;
          vertical-align: top; }}
th {{ color: #8aa; font-size: 11px; text-transform: uppercase; }}
code {{ color: #9cb; }}
.grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 18px; }}
.kpi {{ display: inline-block; background: #1a1f24; padding: 4px 10px; margin-right: 6px;
         border-radius: 4px; font-size: 12px; }}
.empty {{ color: #555; font-style: italic; padding: 4px 8px; }}
</style></head>
<body>
<h1>Murdock Dashboard <span style="color:#666;font-size:11px">(refresh 10s &mdash; {time.strftime('%H:%M:%S')})</span></h1>
<div>
<span class="kpi">Speaking: <b>{speaking}</b></span>
<span class="kpi">Paused: <b>{paused_str}</b></span>
<span class="kpi">Stream-Brain: <b>{brain_str}</b></span>
<span class="kpi">Stream-Live: <b>{live_str}</b></span>
<span class="kpi">Vision: <b>{vision_str}</b></span>
<span class="kpi">WS-Clients: <b>{n_clients}</b></span>
<span class="kpi">Prefetch-Cache: <b>{pf_active}</b></span>
<span class="kpi">Vault: <b>{v_embedded}/{v_total}</b> embedded ({last_scan_age})</span>
<span class="kpi" style="color:{cost_color}">Cost 24h: <b>${cost_24h['total_usd']:.3f}</b> / ${cost_budget:.2f} ({cost_pct:.0f}%)</span>
<span class="kpi">Archive: <b>{arch_n}</b></span>
<span class="kpi">Open Contradictions: <b>{len(contra_open)}</b></span>
<span class="kpi">Outbound today: <b>{outb_today}</b>/{int(tunable_get('outbound_max_per_day', 3))}</span>
<span class="kpi">Vault-Changes 24h: <b>{vchg_n}</b></span>
<span class="kpi">Goal-Suggs: <b>{len(gsugg_rows)}</b></span>
<span class="kpi">Interventions today: <b>{interv_today}</b></span>
</div>

<h2>Predictive Avoidance (Layer 30 — Pre-Regret-Interventionen)</h2>
<table><tr><th>Time</th><th>Source</th><th>Risk</th><th>Intervention</th></tr>
{"".join(interv_rows) or '<tr><td colspan="4" class="empty">noch keine Interventionen — Loop tickt 10min, max 1/h</td></tr>'}
</table>

<h2>Agent-Runs (Layer 31 — Multi-Step Tool-Use)</h2>
<table><tr><th>Time</th><th>Status</th><th>Steps</th><th>USD</th><th>Tools</th></tr>
{"".join(agent_rows) or '<tr><td colspan="5" class="empty">noch keine Agent-Runs — triggered durch Plan/Recherche-Phrasen</td></tr>'}
</table>

<h2>Self-Initiated Outbound Speech (Layer 25)</h2>
<table><tr><th>Time</th><th>Trigger</th><th>Utterance</th></tr>
{"".join(outb_rows_html) or '<tr><td colspan="3" class="empty">noch keine selbst-initiierte Sprech-Aktion</td></tr>'}
</table>

<h2>Vault-Watch &middot; manuelle Aenderungen (Layer 26)</h2>
<table><tr><th>Time</th><th>Kind</th><th>Title</th><th>Path</th></tr>
{"".join(vchg_rows_html) or '<tr><td colspan="4" class="empty">keine externen Aenderungen detektiert</td></tr>'}
</table>

<h2>Meta-Goal-Vorschlaege (Layer 28, offen)</h2>
<table><tr><th>ID</th><th>Name</th><th>Score</th><th>Detected</th><th>Description</th></tr>
{"".join(gsugg_html) or '<tr><td colspan="5" class="empty">keine offenen Vorschlaege — Generator laeuft Sonntag 04:45</td></tr>'}
</table>

<h2>Identity-Snapshots (Layer 29, letzte 3 Monate)</h2>
<table><tr><th>Month</th><th>Events</th><th>Sentiment</th><th>Summary</th></tr>
{"".join(ident_html) or '<tr><td colspan="4" class="empty">noch keine Snapshots — taegliche 05:00 Aktualisierung des aktuellen Monats</td></tr>'}
</table>

<h2>Self-Experiment (Layer 22)</h2>
{exp_block}

<h2>Pattern-Suggestions (offen, autonomes Mining stuendlich)</h2>
<table><tr><th>ID</th><th>Type</th><th>Detected</th><th>Score</th><th>Summary</th></tr>
{"".join(pat_rows) or '<tr><td colspan="5" class="empty">keine offenen Patterns — mining laeuft stuendlich</td></tr>'}
</table>

<h2>ToM-Alternativen (Multi-Hypothesis-Backup)</h2>
<table><tr><th>Key</th><th>Alt-Value</th><th>Conf</th><th>Demoted</th></tr>
{"".join(tom_alt_dashboard) or '<tr><td colspan="4" class="empty">keine alternativen Hypothesen</td></tr>'}
</table>

<h2>Causal-Links (A &rarr; B in 2h, p &ge; 0.4)</h2>
<table><tr><th>Antecedent</th><th>Consequent</th><th>Probability</th><th>n_obs / n_total</th></tr>
{"".join(causal_dashboard) or '<tr><td colspan="4" class="empty">noch keine Links — Mining 02:30 ueber 30d</td></tr>'}
</table>

<h2>API-Cost Breakdown (24h Layer)</h2>
<table><tr><th>Layer</th><th>USD</th><th>Calls</th><th>Input</th><th>Output</th><th>Cache-Read</th></tr>
{"".join(cost_layer_rows) or '<tr><td colspan="6" class="empty">noch keine API-Calls protokolliert</td></tr>'}
</table>
<div style="color:#777;font-size:11px">7d Total: ${cost_7d['total_usd']:.3f} bei {cost_7d['n_calls']} Calls. Daily-Budget steuerbar via tunable cost_daily_budget_usd; pro Layer cost_layer_cap_judge/counterfactual/vision/planner.</div>

<h2>Open Lesson-Contradictions</h2>
<table><tr><th>ID</th><th>Date</th><th>Why</th><th>Lesson A</th><th>Lesson B</th></tr>
{"".join(contra_rows) or '<tr><td colspan="5" class="empty">keine offenen Widersprueche — Check laeuft Sonntag 04:30</td></tr>'}
</table>

<h2>Archived Memory (Decay-Forgetting, letzte 5)</h2>
<table><tr><th>ID</th><th>Kind</th><th>Date</th><th>Summary</th></tr>
{"".join(arch_rows) or '<tr><td colspan="4" class="empty">nichts archiviert — Sweep laeuft Sonntag 04:00</td></tr>'}
</table>

<h2>Vault-Index (Obsidian) &middot; letzte 6 (re-)indexierte Notes</h2>
<table><tr><th>Indexed</th><th>Title</th><th>Path</th></tr>
{"".join(v_rows) or '<tr><td colspan="3" class="empty">noch nichts indexiert — Indexer laeuft alle 10min</td></tr>'}
</table>

<h2>Auto-Atomic-Notes (action_log: ATOMIC_NOTE)</h2>
<table><tr><th>Time</th><th>Payload</th></tr>
{"".join(atomic_rows) or '<tr><td colspan="2" class="empty">noch keine Atomic-Notes — getriggert bei flag_moment intensity &ge; 8 oder per ACTION</td></tr>'}
</table>

<h2>External Signals</h2>
<div style="font-family:Consolas,monospace;padding:6px 8px;background:#1a1f24;border-radius:4px">{ext_str}</div>

<h2>LLM-as-Judge (Self-Critique Rolling-Avg)</h2>
<table>
<tr><th>Fenster</th><th>N</th><th>Helpful</th><th>Intrusive</th><th>Repetitive</th><th>Tone</th></tr>
<tr><td>letzte 10 (48h)</td><td>{judge_short['n']}</td><td>{judge_short['helpful']:.2f}/5</td><td>{judge_short['intrusive']:.2f}/5</td><td>{judge_short['repetitive']:.2f}/5</td><td>{judge_short['tone']:.2f}/5</td></tr>
<tr><td>letzte 200 (7d)</td><td>{judge_week['n']}</td><td>{judge_week['helpful']:.2f}/5</td><td>{judge_week['intrusive']:.2f}/5</td><td>{judge_week['repetitive']:.2f}/5</td><td>{judge_week['tone']:.2f}/5</td></tr>
</table>
<div style="color:#777;font-size:11px">helpful/tone hoch = besser; intrusive/repetitive niedrig = besser. Avg intrusive &ge;3.8 unterdrueckt Curiosity automatisch.</div>

<h2>Counterfactual-Vorschlaege (naechtlich 03:30, je 10 Pairs)</h2>
<table><tr><th>Replay</th><th>User</th><th>Bessere Antwort</th><th>Warum</th></tr>
{"".join(cf_rows) or '<tr><td colspan="4" class="empty">noch keine Replays (laeuft naechtlich um 03:30)</td></tr>'}
</table>

<h2>Decision-Broker (letzte 10 Decisions)</h2>
<table><tr><th>Time</th><th>User</th><th>Focus</th><th>Style</th><th>Max</th><th>Suppress</th><th>Reasoning</th></tr>
{"".join(broker_rows) or '<tr><td colspan="7" class="empty">noch keine Decisions</td></tr>'}
</table>

<h2>Theory-of-Mind State</h2>
<table><tr><th>Key</th><th>Value</th><th>Conf</th><th>Updated</th><th>Evidence</th></tr>
{"".join(tom_rows) or '<tr><td colspan="5" class="empty">noch keine Signale</td></tr>'}
</table>

<div class="grid">
<div>
<h2>Active Goals</h2>
<table><tr><th>Name</th><th>Desc</th><th>State</th><th>Target</th><th>Progr</th><th>Confl</th><th>Last</th></tr>
{"".join(goal_rows) or '<tr><td colspan="7" class="empty">keine Goals</td></tr>'}
</table>
<h2>Open Followups</h2>
<table><tr><th>ID</th><th>Age</th><th>Question</th><th>Context</th></tr>
{"".join(fs_rows) or '<tr><td colspan="4" class="empty">alle clear</td></tr>'}
</table>
<h2>Curiosity Questions (Wissens-Luecken)</h2>
<table><tr><th>Prio</th><th>Kind</th><th>Question</th></tr>
{"".join(curi_rows) or '<tr><td colspan="3" class="empty">nichts offen</td></tr>'}
</table>
</div>

<div>
<h2>Salient Top-5 (90d)</h2>
<table><tr><th>Source</th><th>Age</th><th>Int</th><th>Score</th><th>Summary</th></tr>
{"".join(sal_rows) or '<tr><td colspan="5" class="empty">noch keine Flags</td></tr>'}
</table>
<h2>Trigger</h2>
<table><tr><th>Name</th><th>State</th><th>Event</th><th>Action</th><th>CD</th><th>Last</th></tr>
{"".join(trig_rows) or '<tr><td colspan="6" class="empty">keine konfiguriert</td></tr>'}
</table>
<h2>Tunables (Self-Calibration)</h2>
<table><tr><th>Key</th><th>Value</th><th>Updated</th><th>Reason</th></tr>
{"".join(tun_rows) or '<tr><td colspan="4" class="empty">defaults aktiv</td></tr>'}
</table>
</div>
</div>

<h2>Recent Regret (7d) &middot; Most-Regretted Action-Types</h2>
<table><tr><th>Action-Type</th><th>Count</th></tr>
{"".join(regret_rows) or '<tr><td colspan="2" class="empty">keine Korrekturen registriert</td></tr>'}
</table>

<h2>Last 15 Actions</h2>
<table><tr><th>Time</th><th>Type</th><th>Payload</th></tr>
{"".join(rec_rows) or '<tr><td colspan="3" class="empty">noch keine Actions</td></tr>'}
</table>

</body></html>"""
    from fastapi.responses import HTMLResponse
    return HTMLResponse(html)


@app.post("/interrupt")
async def interrupt():
    """Live Conversational Repair: barge-in. Wenn Murdock gerade spricht
    (audio-playback aktiv), Frontend abbrechen + Listen-State. Wird vom
    desktop.py Barge-In-Listener gefeuert wenn der User 'halt'/'stop'/'nein'
    sagt waehrend Murdock redet."""
    global _speaking_until
    if not is_currently_speaking():
        return {"ok": True, "interrupted": False, "reason": "nothing playing"}
    _speaking_until = 0.0
    await broadcast({"type": "interrupt"})
    print("[interrupt] barge-in fired", flush=True)
    return {"ok": True, "interrupted": True}


@app.post("/clip/save")
async def clip_save():
    """Hotkey-Trigger (F12): startet OBS Replay-Buffer-Save direkt, ohne
    LLM-Roundtrip. Die eigentliche Datei landet via ReplayBufferSaved-Event
    in CLIP_OUTPUT_DIR/pending/ (siehe on_replay_buffer_saved)."""
    result = obs_save_replay()
    _track_manual_clip("obs_replay")
    if result:
        # nicht-leer = Fehler-/Hinweis-String
        print(f"[clip] hotkey save returned: {result}", flush=True)
        return {"ok": False, "msg": result}
    return {"ok": True}


@app.post("/utterance")
async def utterance(payload: dict):
    """External STT daemon posts transcribed user speech here.
    Processes it as a regular voice input and broadcasts response to all WS clients.
    Optional 'duration_s' in payload aktiviert Audio-Mood-Detection (WPM-Baseline)."""
    text = (payload.get("text") or "").strip()
    if not text:
        return {"ok": False, "error": "empty"}

    # Audio-Mood-Detection aus WPM (sofern duration_s mitgeschickt wurde)
    duration_s = float(payload.get("duration_s") or 0.0)
    if duration_s >= 1.0:
        words = max(1, len(text.split()))
        wpm = (words / duration_s) * 60.0
        try:
            _, new_baseline = update_audio_baseline(wpm)
            mood_label = detect_audio_mood(wpm, new_baseline, text)
            if mood_label:
                intensity = 7 if mood_label == "tired_or_down" else 5
                flag_moment(
                    "audio_mood",
                    f"WPM {int(wpm)} vs baseline {int(new_baseline)} — {mood_label} "
                    f"(utterance: '{text[:80]}')",
                    intensity=intensity,
                    topic=f"audio-{mood_label}",
                )
                print(f"[audio-mood] {mood_label}: wpm={int(wpm)} baseline={int(new_baseline)}", flush=True)
        except Exception as e:
            print(f"[audio-mood] err: {e}", flush=True)

    # Same logical user as the desktop UI — share conversation history.
    session = "user_local"
    if is_duplicate_user_msg(session, text):
        print(f"  [dedup] dropping /utterance duplicate within {DEDUP_WINDOW_S}s: {text[:60]}", flush=True)
        return {"ok": True, "deduped": True}

    # Show what user said in all UIs
    await broadcast({"type": "transcript", "role": "user", "text": text})

    append_to_conversation(session, "user", text)
    history = conversations[session][-16:]

    if "activate" in text.lower():
        refresh_data()

    reply = await call_llm(history, max_tokens=400, label="stt")
    print(f"  LLM raw (stt): {reply[:200]}", flush=True)
    spoken_text, action = extract_action(reply)
    spoken_text, mood_sid = _extract_mood(spoken_text)  # strip [mood:X] for transcript

    # Apply all journal actions silently
    for a in extract_all_actions(reply):
        if a["type"] == "JOURNAL" and "|" in a["payload"]:
            cat, _, t = a["payload"].partition("|")
            append_journal(cat.strip(), t.strip())

    if spoken_text:
        audio = await synthesize_speech(spoken_text, mood_sid=mood_sid)
        append_to_conversation(session, "assistant", spoken_text)
        await broadcast({
            "type": "response",
            "text": spoken_text,
            "audio": base64.b64encode(audio).decode("utf-8") if audio else "",
            "audio_format": tts_audio_format(),
        })
        post_to_twitch(spoken_text)

    if action:
        try:
            action_result = await execute_action(action)
        except Exception as e:
            action_result = f"Fehler: {e}"

        if action["type"] not in ("OPEN", "REMEMBER", "FORGET", "TASK", "JOURNAL", "NOTION_APPEND", "OBS", "VAULT_EDIT"):
            if action["type"] == "SKILL":
                summary = action_result or f"Die Skill hat nichts geliefert, {USER_ADDRESS}."
            elif action_result and "fehlgeschlagen" not in action_result:
                summary_resp = await ai.messages.create(
                    model="claude-haiku-4-5-20251001",
                    max_tokens=250,
                    system=f"Du bist Murdock Dunkin. Fasse die folgenden Informationen KURZ auf Deutsch zusammen, maximal 3 Saetze, im Murdock-Dunkin-Stil. Sprich den Nutzer als {USER_ADDRESS} an. KEINE Tags in eckigen Klammern. KEINE ACTION-Tags. {MURDOCK_STYLE_GUARD}",
                    messages=[{"role": "user", "content": f"Fasse zusammen:\n\n{action_result}"}],
                )
                summary = summary_resp.content[0].text
                summary, _ = extract_action(summary)
            else:
                summary = None

            if summary:
                audio2 = await synthesize_speech(summary)
                append_to_conversation(session, "assistant", summary)
                await broadcast({
                    "type": "response",
                    "text": summary,
                    "audio": base64.b64encode(audio2).decode("utf-8") if audio2 else "",
                    "audio_format": tts_audio_format(),
                })
                post_to_twitch(summary)

    return {"ok": True}


if __name__ == "__main__":
    import uvicorn
    print("=" * 50, flush=True)
    print("  Murdock Dunkin V2 Server", flush=True)
    print(f"  http://localhost:8340", flush=True)
    print("=" * 50, flush=True)
    uvicorn.run(app, host="127.0.0.1", port=8340)
