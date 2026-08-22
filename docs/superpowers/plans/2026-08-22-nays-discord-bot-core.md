# Nays Discord-Bot — Kern-Bot Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a standalone Python Discord bot for the Grand-RP-Fam "Nays" that auto-registers members based on Discord rank roles, posts recurring event announcements with a signup button, and collects proof images per event in auto-created threads — deployed as a systemd service on an existing Ubuntu 22.04 server.

**Architecture:** A single long-running `discord.py` process with two Cogs (`registration`, `events`) backed by a SQLite database. Business logic that doesn't need Discord (DB access, scheduler due-time calculation) lives in plain, independently-testable modules; Discord-specific glue code (event listeners, slash commands, buttons) wraps around it.

**Tech Stack:** Python 3.10+, discord.py 2.x, sqlite3 (stdlib), python-dotenv, pytest.

**Spec:** `docs/superpowers/specs/2026-08-22-nays-discord-bot-core-design.md`

---

## File Structure

```
nays-bot/
  bot.py                  # entrypoint: builds the Bot, loads cogs, runs
  config.py               # loads DISCORD_TOKEN, GUILD_ID, RANK_ROLE_IDS, DB_PATH from .env
  db.py                   # SQLite schema + all query functions (no discord.py imports)
  scheduler.py            # pure is_due() calculation (no discord.py imports)
  cogs/
    __init__.py
    registration.py       # on_member_update / on_member_remove / startup sync
    events.py             # /event-template commands, scheduler loop, signup button, proof detection
  test_db.py
  test_scheduler.py
  requirements.txt
  requirements-dev.txt
  .env.example
  nays-bot.service
  README.md
```

`db.py` and `scheduler.py` contain zero Discord dependencies so they can be unit-tested directly. Everything Discord-specific lives in `cogs/`.

---

## Task 1: Project Scaffolding

**Files:**
- Create: `nays-bot/requirements.txt`
- Create: `nays-bot/requirements-dev.txt`
- Create: `nays-bot/.env.example`
- Create: `nays-bot/cogs/__init__.py`
- Create: `nays-bot/README.md`

- [ ] **Step 1: Create the directory structure and dependency files**

`nays-bot/requirements.txt`:
```
discord.py>=2.4,<3.0
python-dotenv>=1.0,<2.0
```

`nays-bot/requirements-dev.txt`:
```
-r requirements.txt
pytest>=8.0,<9.0
```

`nays-bot/.env.example`:
```
DISCORD_TOKEN=your-bot-token-here
GUILD_ID=123456789012345678
RANK_ROLE_IDS=111111111111111111,222222222222222222,333333333333333333
DB_PATH=nays.db
```

`nays-bot/cogs/__init__.py`: empty file.

`nays-bot/README.md`:
```markdown
# Nays Discord-Bot

Discord-Bot fuer die Grand-RP-Fam "Nays": automatische Mitgliederregistrierung
ueber Rang-Rollen, wiederkehrende Event-Ankuendigungen mit Anmelde-Button,
und Nachweis-Sammlung pro Event in automatisch erstellten Threads.

## Lokales Setup

1. Python 3.10+ pruefen: `python3 --version`
2. Virtualenv anlegen:
   ```
   python3 -m venv venv
   source venv/bin/activate
   pip install -r requirements-dev.txt
   ```
3. `.env` aus Vorlage erstellen:
   ```
   cp .env.example .env
   ```
   Werte eintragen (siehe unten, "Discord Developer Portal").
4. Tests laufen lassen: `pytest -v`
5. Bot lokal starten: `python bot.py`

## Discord Developer Portal

1. Anwendung + Bot erstellen auf https://discord.com/developers/applications
2. Bot-Token kopieren -> `.env` als `DISCORD_TOKEN`
3. Unter "Privileged Gateway Intents": **Server Members Intent** UND
   **Message Content Intent** aktivieren (beide sind fuer Rollen-Erkennung
   und Bild-Erkennung in Threads zwingend noetig)
4. Bot mit folgenden Berechtigungen einladen: `Manage Threads`,
   `Send Messages`, `Read Message History`, `Add Reactions`,
   `Use Application Commands`
5. Server-ID (Rechtsklick auf Servernamen -> ID kopieren, Entwicklermodus
   muss in Discord aktiviert sein) -> `.env` als `GUILD_ID`
6. IDs der Rollen "Rang 2" bis "Rang 10" (Rechtsklick auf Rolle -> ID
   kopieren) -> `.env` als kommagetrennte Liste `RANK_ROLE_IDS`

## Deployment auf dem Ubuntu-22.04-Server

1. Verzeichnis auf den Server kopieren (ohne venv/.env):
   ```
   rsync -avz --exclude venv --exclude .env --exclude __pycache__ --exclude '*.db' \
     nays-bot/ user@server:/opt/nays-bot/
   ```
2. Auf dem Server: Setup-Schritte 1-3 oben unter `/opt/nays-bot/` wiederholen
   (mit echten Werten in `.env`).
3. Dedizierten Systemnutzer anlegen (einmalig):
   ```
   sudo useradd -r -s /usr/sbin/nologin nays-bot
   sudo chown -R nays-bot:nays-bot /opt/nays-bot
   ```
4. systemd-Service einrichten:
   ```
   sudo cp nays-bot.service /etc/systemd/system/nays-bot.service
   sudo systemctl daemon-reload
   sudo systemctl enable --now nays-bot
   ```
5. Status/Logs pruefen:
   ```
   sudo systemctl status nays-bot
   journalctl -u nays-bot -f
   ```

## Updates ausrollen

Nach Code-Aenderungen: Schritt 1 (rsync) wiederholen, dann:
```
sudo systemctl restart nays-bot
```
```

- [ ] **Step 2: Commit**

```bash
cd nays-bot
git add requirements.txt requirements-dev.txt .env.example cogs/__init__.py README.md
git commit -m "Scaffold nays-bot project structure"
```

---

## Task 2: Database Schema + Connection

**Files:**
- Create: `nays-bot/db.py`
- Test: `nays-bot/test_db.py`

- [ ] **Step 1: Write the failing test**

`nays-bot/test_db.py`:
```python
import pytest

import db


@pytest.fixture(autouse=True)
def fresh_db():
    db.init_db(":memory:")
    yield


def test_init_db_creates_all_tables():
    tables = {
        row[0]
        for row in db._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert {
        "members",
        "event_templates",
        "event_occurrences",
        "signups",
        "event_proofs",
    }.issubset(tables)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd nays-bot && pytest test_db.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'db'`

- [ ] **Step 3: Write minimal implementation**

`nays-bot/db.py`:
```python
import sqlite3
from datetime import datetime, timezone

_conn: sqlite3.Connection | None = None

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS members (
    discord_id TEXT PRIMARY KEY,
    registered_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS event_templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    weekday INTEGER NOT NULL,
    time TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS event_occurrences (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    template_id INTEGER NOT NULL REFERENCES event_templates(id),
    scheduled_at TEXT NOT NULL,
    message_id TEXT,
    thread_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS signups (
    occurrence_id INTEGER NOT NULL REFERENCES event_occurrences(id),
    discord_id TEXT NOT NULL REFERENCES members(discord_id) ON DELETE CASCADE,
    signed_up_at TEXT NOT NULL,
    PRIMARY KEY (occurrence_id, discord_id)
);

CREATE TABLE IF NOT EXISTS event_proofs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    occurrence_id INTEGER NOT NULL REFERENCES event_occurrences(id),
    discord_id TEXT NOT NULL,
    attachment_url TEXT NOT NULL,
    message_id TEXT NOT NULL,
    submitted_at TEXT NOT NULL
);
"""


def init_db(path: str) -> None:
    global _conn
    _conn = sqlite3.connect(path)
    _conn.execute("PRAGMA foreign_keys = ON")
    _conn.executescript(SCHEMA_SQL)
    _conn.commit()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd nays-bot && pytest test_db.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add db.py test_db.py
git commit -m "Add SQLite schema and connection init"
```

---

## Task 3: Members Operations

**Files:**
- Modify: `nays-bot/db.py`
- Modify: `nays-bot/test_db.py`

- [ ] **Step 1: Write the failing tests**

Append to `nays-bot/test_db.py`:
```python
def test_add_and_is_member():
    assert not db.is_member("123")
    db.add_member("123")
    assert db.is_member("123")


def test_add_member_is_idempotent():
    db.add_member("123")
    db.add_member("123")
    assert db.is_member("123")


def test_remove_member():
    db.add_member("123")
    db.remove_member("123")
    assert not db.is_member("123")


def test_remove_member_that_does_not_exist_does_not_raise():
    db.remove_member("does-not-exist")
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd nays-bot && pytest test_db.py -v`
Expected: FAIL with `AttributeError: module 'db' has no attribute 'add_member'`

- [ ] **Step 3: Write minimal implementation**

Append to `nays-bot/db.py`:
```python
def add_member(discord_id: str) -> None:
    _conn.execute(
        "INSERT OR IGNORE INTO members (discord_id, registered_at) VALUES (?, ?)",
        (discord_id, _now()),
    )
    _conn.commit()


def remove_member(discord_id: str) -> None:
    _conn.execute("DELETE FROM members WHERE discord_id = ?", (discord_id,))
    _conn.commit()


def is_member(discord_id: str) -> bool:
    row = _conn.execute(
        "SELECT 1 FROM members WHERE discord_id = ?", (discord_id,)
    ).fetchone()
    return row is not None
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd nays-bot && pytest test_db.py -v`
Expected: PASS (6 tests total)

- [ ] **Step 5: Commit**

```bash
git add db.py test_db.py
git commit -m "Add members table operations"
```

---

## Task 4: Event Template Operations

**Files:**
- Modify: `nays-bot/db.py`
- Modify: `nays-bot/test_db.py`

- [ ] **Step 1: Write the failing tests**

Append to `nays-bot/test_db.py`:
```python
def test_create_and_list_event_templates():
    template_id = db.create_event_template("Heist", 4, "20:00", "999")
    assert db.list_event_templates() == [(template_id, "Heist", 4, "20:00", "999", 1)]


def test_get_active_templates_excludes_inactive():
    template_id = db.create_event_template("Heist", 4, "20:00", "999")
    db.set_template_active(template_id, False)
    assert db.get_active_templates() == []


def test_get_active_templates_includes_active():
    template_id = db.create_event_template("Heist", 4, "20:00", "999")
    assert db.get_active_templates() == [(template_id, "Heist", 4, "20:00", "999")]


def test_delete_event_template():
    template_id = db.create_event_template("Heist", 4, "20:00", "999")
    db.delete_event_template(template_id)
    assert db.list_event_templates() == []
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd nays-bot && pytest test_db.py -v`
Expected: FAIL with `AttributeError: module 'db' has no attribute 'create_event_template'`

- [ ] **Step 3: Write minimal implementation**

Append to `nays-bot/db.py`:
```python
def create_event_template(name: str, weekday: int, time_str: str, channel_id: str) -> int:
    cur = _conn.execute(
        "INSERT INTO event_templates (name, weekday, time, channel_id, active) VALUES (?, ?, ?, ?, 1)",
        (name, weekday, time_str, channel_id),
    )
    _conn.commit()
    return cur.lastrowid


def list_event_templates() -> list[tuple]:
    return _conn.execute(
        "SELECT id, name, weekday, time, channel_id, active FROM event_templates ORDER BY id"
    ).fetchall()


def get_active_templates() -> list[tuple]:
    return _conn.execute(
        "SELECT id, name, weekday, time, channel_id FROM event_templates WHERE active = 1 ORDER BY id"
    ).fetchall()


def set_template_active(template_id: int, active: bool) -> None:
    _conn.execute(
        "UPDATE event_templates SET active = ? WHERE id = ?", (1 if active else 0, template_id)
    )
    _conn.commit()


def delete_event_template(template_id: int) -> None:
    _conn.execute("DELETE FROM event_templates WHERE id = ?", (template_id,))
    _conn.commit()
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd nays-bot && pytest test_db.py -v`
Expected: PASS (10 tests total)

- [ ] **Step 5: Commit**

```bash
git add db.py test_db.py
git commit -m "Add event template operations"
```

---

## Task 5: Event Occurrences + Signups

**Files:**
- Modify: `nays-bot/db.py`
- Modify: `nays-bot/test_db.py`

- [ ] **Step 1: Write the failing tests**

Append to `nays-bot/test_db.py`:
```python
def test_create_event_occurrence_and_set_message():
    template_id = db.create_event_template("Heist", 4, "20:00", "999")
    occurrence_id = db.create_event_occurrence(template_id, "2026-08-22T20:00:00")
    db.set_occurrence_message(occurrence_id, "msg1", "thread1")
    assert db.get_occurrence_by_thread("thread1") == occurrence_id
    assert db.get_occurrence_by_thread("unknown-thread") is None


def test_get_last_occurrence_date_none_when_no_occurrences():
    template_id = db.create_event_template("Heist", 4, "20:00", "999")
    assert db.get_last_occurrence_date(template_id) is None


def test_get_last_occurrence_date_returns_date_part():
    template_id = db.create_event_template("Heist", 4, "20:00", "999")
    db.create_event_occurrence(template_id, "2026-08-22T20:00:00")
    assert db.get_last_occurrence_date(template_id) == "2026-08-22"


def test_toggle_signup():
    template_id = db.create_event_template("Heist", 4, "20:00", "999")
    occurrence_id = db.create_event_occurrence(template_id, "2026-08-22T20:00:00")
    assert db.toggle_signup(occurrence_id, "123") is True
    assert db.count_signups(occurrence_id) == 1
    assert db.toggle_signup(occurrence_id, "123") is False
    assert db.count_signups(occurrence_id) == 0


def test_remove_member_cascades_signups():
    db.add_member("123")
    template_id = db.create_event_template("Heist", 4, "20:00", "999")
    occurrence_id = db.create_event_occurrence(template_id, "2026-08-22T20:00:00")
    db.toggle_signup(occurrence_id, "123")
    assert db.count_signups(occurrence_id) == 1
    db.remove_member("123")
    assert db.count_signups(occurrence_id) == 0
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd nays-bot && pytest test_db.py -v`
Expected: FAIL with `AttributeError: module 'db' has no attribute 'create_event_occurrence'`

- [ ] **Step 3: Write minimal implementation**

Append to `nays-bot/db.py`:
```python
def create_event_occurrence(template_id: int, scheduled_at: str) -> int:
    cur = _conn.execute(
        "INSERT INTO event_occurrences (template_id, scheduled_at, created_at) VALUES (?, ?, ?)",
        (template_id, scheduled_at, _now()),
    )
    _conn.commit()
    return cur.lastrowid


def set_occurrence_message(occurrence_id: int, message_id: str, thread_id: str) -> None:
    _conn.execute(
        "UPDATE event_occurrences SET message_id = ?, thread_id = ? WHERE id = ?",
        (message_id, thread_id, occurrence_id),
    )
    _conn.commit()


def get_occurrence_by_thread(thread_id: str) -> int | None:
    row = _conn.execute(
        "SELECT id FROM event_occurrences WHERE thread_id = ?", (thread_id,)
    ).fetchone()
    return row[0] if row else None


def get_last_occurrence_date(template_id: int) -> str | None:
    row = _conn.execute(
        "SELECT scheduled_at FROM event_occurrences WHERE template_id = ? ORDER BY id DESC LIMIT 1",
        (template_id,),
    ).fetchone()
    if row is None:
        return None
    return row[0][:10]


def toggle_signup(occurrence_id: int, discord_id: str) -> bool:
    row = _conn.execute(
        "SELECT 1 FROM signups WHERE occurrence_id = ? AND discord_id = ?",
        (occurrence_id, discord_id),
    ).fetchone()
    if row is None:
        _conn.execute(
            "INSERT INTO signups (occurrence_id, discord_id, signed_up_at) VALUES (?, ?, ?)",
            (occurrence_id, discord_id, _now()),
        )
        _conn.commit()
        return True
    _conn.execute(
        "DELETE FROM signups WHERE occurrence_id = ? AND discord_id = ?",
        (occurrence_id, discord_id),
    )
    _conn.commit()
    return False


def count_signups(occurrence_id: int) -> int:
    row = _conn.execute(
        "SELECT COUNT(*) FROM signups WHERE occurrence_id = ?", (occurrence_id,)
    ).fetchone()
    return row[0]
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd nays-bot && pytest test_db.py -v`
Expected: PASS (15 tests total)

- [ ] **Step 5: Commit**

```bash
git add db.py test_db.py
git commit -m "Add event occurrence and signup operations"
```

---

## Task 6: Proof Operations

**Files:**
- Modify: `nays-bot/db.py`
- Modify: `nays-bot/test_db.py`

- [ ] **Step 1: Write the failing test**

Append to `nays-bot/test_db.py`:
```python
def test_add_and_list_proofs():
    template_id = db.create_event_template("Heist", 4, "20:00", "999")
    occurrence_id = db.create_event_occurrence(template_id, "2026-08-22T20:00:00")
    db.add_proof(occurrence_id, "123", "https://example.com/img.png", "msg2")
    proofs = db.list_proofs_for_occurrence(occurrence_id)
    assert len(proofs) == 1
    assert proofs[0][1] == "123"
    assert proofs[0][2] == "https://example.com/img.png"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd nays-bot && pytest test_db.py -v`
Expected: FAIL with `AttributeError: module 'db' has no attribute 'add_proof'`

- [ ] **Step 3: Write minimal implementation**

Append to `nays-bot/db.py`:
```python
def add_proof(occurrence_id: int, discord_id: str, attachment_url: str, message_id: str) -> None:
    _conn.execute(
        "INSERT INTO event_proofs (occurrence_id, discord_id, attachment_url, message_id, submitted_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (occurrence_id, discord_id, attachment_url, message_id, _now()),
    )
    _conn.commit()


def list_proofs_for_occurrence(occurrence_id: int) -> list[tuple]:
    return _conn.execute(
        "SELECT id, discord_id, attachment_url, message_id, submitted_at "
        "FROM event_proofs WHERE occurrence_id = ? ORDER BY id",
        (occurrence_id,),
    ).fetchall()
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd nays-bot && pytest test_db.py -v`
Expected: PASS (16 tests total)

- [ ] **Step 5: Commit**

```bash
git add db.py test_db.py
git commit -m "Add proof storage operations"
```

---

## Task 7: Scheduler Due-Time Logic

**Files:**
- Create: `nays-bot/scheduler.py`
- Create: `nays-bot/test_scheduler.py`

- [ ] **Step 1: Write the failing tests**

`nays-bot/test_scheduler.py`:
```python
from datetime import datetime

import scheduler


def test_not_due_on_wrong_weekday():
    now = datetime(2026, 8, 21, 20, 0)
    wrong_weekday = (now.weekday() + 1) % 7
    assert scheduler.is_due(wrong_weekday, "20:00", now, None) is False


def test_due_on_correct_weekday_and_time():
    now = datetime(2026, 8, 21, 20, 0)
    assert scheduler.is_due(now.weekday(), "20:00", now, None) is True


def test_not_due_wrong_time():
    now = datetime(2026, 8, 21, 20, 5)
    assert scheduler.is_due(now.weekday(), "20:00", now, None) is False


def test_not_due_if_already_posted_today():
    now = datetime(2026, 8, 21, 20, 0)
    today = now.date().isoformat()
    assert scheduler.is_due(now.weekday(), "20:00", now, today) is False


def test_due_if_last_occurrence_was_a_different_day():
    now = datetime(2026, 8, 21, 20, 0)
    assert scheduler.is_due(now.weekday(), "20:00", now, "2026-08-14") is True
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd nays-bot && pytest test_scheduler.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'scheduler'`

- [ ] **Step 3: Write minimal implementation**

`nays-bot/scheduler.py`:
```python
from datetime import datetime


def is_due(weekday: int, time_str: str, now: datetime, last_occurrence_date: str | None) -> bool:
    if now.weekday() != weekday:
        return False
    hour_str, minute_str = time_str.split(":")
    if now.hour != int(hour_str) or now.minute != int(minute_str):
        return False
    if last_occurrence_date == now.date().isoformat():
        return False
    return True
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd nays-bot && pytest test_scheduler.py -v`
Expected: PASS (5 tests total)

- [ ] **Step 5: Commit**

```bash
git add scheduler.py test_scheduler.py
git commit -m "Add scheduler due-time calculation"
```

---

## Task 8: Config Loading

**Files:**
- Create: `nays-bot/config.py`

No automated test — this reads real environment variables and is exercised
indirectly by running the bot (Task 9 onward). Keep it minimal and let it
fail loudly on startup if misconfigured, which is the correct behavior here.

- [ ] **Step 1: Write config.py**

`nays-bot/config.py`:
```python
import os

from dotenv import load_dotenv

load_dotenv()

DISCORD_TOKEN = os.environ["DISCORD_TOKEN"]
GUILD_ID = int(os.environ["GUILD_ID"])
RANK_ROLE_IDS = {int(x) for x in os.environ["RANK_ROLE_IDS"].split(",") if x.strip()}
DB_PATH = os.environ.get("DB_PATH", "nays.db")
```

- [ ] **Step 2: Commit**

```bash
git add config.py
git commit -m "Add config loading from .env"
```

---

## Task 9: Bot Entrypoint

**Files:**
- Create: `nays-bot/bot.py`

- [ ] **Step 1: Write bot.py**

`nays-bot/bot.py`:
```python
import asyncio
import logging

import discord
from discord.ext import commands

import config
import db

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[logging.FileHandler("nays-bot.log"), logging.StreamHandler()],
)
logger = logging.getLogger("nays-bot")

intents = discord.Intents.default()
intents.members = True
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)


@bot.event
async def on_ready():
    logger.info("Eingeloggt als %s", bot.user)
    synced = await bot.tree.sync(guild=discord.Object(id=config.GUILD_ID))
    logger.info("%d Slash-Commands synchronisiert", len(synced))


async def main() -> None:
    db.init_db(config.DB_PATH)
    async with bot:
        await bot.load_extension("cogs.registration")
        await bot.load_extension("cogs.events")
        await bot.start(config.DISCORD_TOKEN)


if __name__ == "__main__":
    asyncio.run(main())
```

- [ ] **Step 2: Verify it imports without error**

Run: `cd nays-bot && python -c "import ast; ast.parse(open('bot.py').read())"`
Expected: no output (syntax valid). Full runtime verification happens in
Task 10-12 once the cogs it loads exist.

- [ ] **Step 3: Commit**

```bash
git add bot.py
git commit -m "Add bot entrypoint"
```

---

## Task 10: Registration Cog

**Files:**
- Create: `nays-bot/cogs/registration.py`

No automated test — this is a thin wrapper around `db.py` (already tested)
that reacts to Discord gateway events. Verify manually per the steps below
against a real Discord test server, as agreed in the spec.

- [ ] **Step 1: Write the cog**

`nays-bot/cogs/registration.py`:
```python
import logging

import discord
from discord.ext import commands

import config
import db

logger = logging.getLogger("nays-bot.registration")


def has_rank(member: discord.Member) -> bool:
    return any(role.id in config.RANK_ROLE_IDS for role in member.roles)


class Registration(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    def _sync_member(self, member: discord.Member) -> None:
        discord_id = str(member.id)
        if has_rank(member):
            if not db.is_member(discord_id):
                db.add_member(discord_id)
                logger.info("Registriert: %s (%s)", member.display_name, discord_id)
        else:
            if db.is_member(discord_id):
                db.remove_member(discord_id)
                logger.info("Entfernt (kein Rang mehr): %s (%s)", member.display_name, discord_id)

    @commands.Cog.listener()
    async def on_ready(self):
        guild = self.bot.get_guild(config.GUILD_ID)
        if guild is None:
            logger.warning("Guild %s nicht gefunden, ueberspringe Start-Abgleich", config.GUILD_ID)
            return
        for member in guild.members:
            self._sync_member(member)
        logger.info("Start-Abgleich abgeschlossen (%d Mitglieder geprueft)", len(guild.members))

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        self._sync_member(after)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        discord_id = str(member.id)
        if db.is_member(discord_id):
            db.remove_member(discord_id)
            logger.info("Entfernt (Server verlassen): %s (%s)", member.display_name, discord_id)


async def setup(bot: commands.Bot):
    await bot.add_cog(Registration(bot))
```

- [ ] **Step 2: Commit**

```bash
git add cogs/registration.py
git commit -m "Add registration cog with rank-based sync"
```

- [ ] **Step 3: Manual verification (after Task 14 deployment, on a test server)**

1. Give a test member the "Rang 2" role (or whichever role ID is first in
   `RANK_ROLE_IDS`) -> check the bot logs for "Registriert: ..." -> confirm
   with `sqlite3 nays.db "SELECT * FROM members;"` that the row exists.
2. Remove all rank roles from that member -> check logs for "Entfernt
   (kein Rang mehr): ..." -> confirm the row is gone.
3. Re-add a rank role, then kick the member from the server -> check logs
   for "Entfernt (Server verlassen): ..." -> confirm the row is gone.
4. Restart the bot process while a member has a rank role but no DB row
   (simulate missed downtime by manually deleting their row first) -> on
   `on_ready`, confirm the log shows the row being re-added.

---

## Task 11: Events Cog — Template Management Commands

**Files:**
- Create: `nays-bot/cogs/events.py`

- [ ] **Step 1: Write the template management portion of the cog**

`nays-bot/cogs/events.py`:
```python
import logging
from datetime import datetime, timezone
from typing import Literal

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config
import db
import scheduler

logger = logging.getLogger("nays-bot.events")

Weekday = Literal[
    "Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"
]

WEEKDAY_MAP = {
    "Montag": 0,
    "Dienstag": 1,
    "Mittwoch": 2,
    "Donnerstag": 3,
    "Freitag": 4,
    "Samstag": 5,
    "Sonntag": 6,
}

WEEKDAY_NAMES = {v: k for k, v in WEEKDAY_MAP.items()}


class EventTemplateGroup(app_commands.Group):
    def __init__(self):
        super().__init__(name="event-template", description="Event-Vorlagen verwalten")

    @app_commands.command(name="create", description="Neue wiederkehrende Event-Vorlage anlegen")
    @app_commands.describe(
        name="Name des Events",
        weekday="Wochentag",
        time="Uhrzeit im Format HH:MM",
        channel="Kanal fuer die Ankuendigung",
    )
    @app_commands.checks.has_permissions(administrator=True)
    async def create(
        self,
        interaction: discord.Interaction,
        name: str,
        weekday: Weekday,
        time: str,
        channel: discord.TextChannel,
    ):
        try:
            hour_str, minute_str = time.split(":")
            int(hour_str)
            int(minute_str)
        except ValueError:
            await interaction.response.send_message(
                "Ungueltiges Zeitformat, bitte HH:MM verwenden (z. B. 20:00).", ephemeral=True
            )
            return
        template_id = db.create_event_template(name, WEEKDAY_MAP[weekday], time, str(channel.id))
        await interaction.response.send_message(
            f"Vorlage '{name}' angelegt (ID {template_id}), jeden {weekday} um {time} Uhr in {channel.mention}.",
            ephemeral=True,
        )

    @app_commands.command(name="list", description="Alle Event-Vorlagen anzeigen")
    async def list_templates(self, interaction: discord.Interaction):
        rows = db.list_event_templates()
        if not rows:
            await interaction.response.send_message("Keine Vorlagen vorhanden.", ephemeral=True)
            return
        lines = [
            f"#{tid} **{name}** — {WEEKDAY_NAMES[weekday]} {time_str} Uhr, "
            f"Kanal <#{channel_id}> {'(aktiv)' if active else '(inaktiv)'}"
            for tid, name, weekday, time_str, channel_id, active in rows
        ]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @app_commands.command(name="delete", description="Event-Vorlage loeschen")
    @app_commands.describe(id="ID der Vorlage")
    @app_commands.checks.has_permissions(administrator=True)
    async def delete(self, interaction: discord.Interaction, id: int):
        db.delete_event_template(id)
        await interaction.response.send_message(f"Vorlage #{id} geloescht.", ephemeral=True)


class Events(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.bot.tree.add_command(EventTemplateGroup(), guild=discord.Object(id=config.GUILD_ID))


async def setup(bot: commands.Bot):
    await bot.add_cog(Events(bot))
```

- [ ] **Step 2: Commit**

```bash
git add cogs/events.py
git commit -m "Add event template management commands"
```

- [ ] **Step 3: Manual verification (after Task 14 deployment)**

1. As an admin, run `/event-template create name:Heist weekday:Freitag time:20:00 channel:#events`
   -> confirm a confirmation message appears and `sqlite3 nays.db "SELECT * FROM event_templates;"`
   shows the new row.
2. Run `/event-template list` -> confirm the entry appears with correct weekday/time.
3. As a non-admin, attempt `/event-template create ...` -> confirm Discord
   blocks it (missing permissions).
4. Run `/event-template delete id:<id>` -> confirm the row is removed from the DB.

---

## Task 12: Events Cog — Scheduler Loop, Announcements, Signup Button

**Files:**
- Modify: `nays-bot/cogs/events.py`

- [ ] **Step 1: Add the signup view and scheduler loop**

Add to `nays-bot/cogs/events.py`, above the `Events` class:
```python
class EventSignupView(discord.ui.View):
    def __init__(self, occurrence_id: int):
        super().__init__(timeout=None)
        self.occurrence_id = occurrence_id

    @discord.ui.button(label="Teilnehmen", style=discord.ButtonStyle.green, custom_id="nays_signup")
    async def signup_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        discord_id = str(interaction.user.id)
        if not db.is_member(discord_id):
            await interaction.response.send_message(
                "Du bist nicht als Mitglied registriert (Rang 2-10 noetig).", ephemeral=True
            )
            return
        now_signed_up = db.toggle_signup(self.occurrence_id, discord_id)
        count = db.count_signups(self.occurrence_id)
        embed = interaction.message.embeds[0]
        embed.set_field_at(0, name="Teilnehmer", value=str(count))
        await interaction.response.edit_message(embed=embed)
        if now_signed_up:
            await interaction.followup.send("Angemeldet!", ephemeral=True)
        else:
            await interaction.followup.send("Abgemeldet.", ephemeral=True)
```

Replace the `Events` class body with:
```python
class Events(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.bot.tree.add_command(EventTemplateGroup(), guild=discord.Object(id=config.GUILD_ID))

    async def cog_load(self):
        self.scheduler_loop.start()

    async def cog_unload(self):
        self.scheduler_loop.cancel()

    @tasks.loop(minutes=1)
    async def scheduler_loop(self):
        now = datetime.now(timezone.utc)
        for template_id, name, weekday, time_str, channel_id in db.get_active_templates():
            last_date = db.get_last_occurrence_date(template_id)
            if not scheduler.is_due(weekday, time_str, now, last_date):
                continue
            channel = self.bot.get_channel(int(channel_id))
            if channel is None:
                logger.warning("Kanal %s fuer Vorlage %s nicht gefunden", channel_id, name)
                continue
            await self._post_announcement(template_id, name, channel)

    @scheduler_loop.before_loop
    async def before_scheduler_loop(self):
        await self.bot.wait_until_ready()

    async def _post_announcement(self, template_id: int, name: str, channel: discord.TextChannel):
        occurrence_id = db.create_event_occurrence(template_id, datetime.now(timezone.utc).isoformat())
        embed = discord.Embed(title=name, description="Klicke auf 'Teilnehmen', um dich anzumelden.")
        embed.add_field(name="Teilnehmer", value="0")
        view = EventSignupView(occurrence_id)
        message = await channel.send(embed=embed, view=view)
        thread = await message.create_thread(
            name=f"Nachweise: {name} {datetime.now().date().isoformat()}"
        )
        db.set_occurrence_message(occurrence_id, str(message.id), str(thread.id))
        logger.info("Ankuendigung gepostet fuer Vorlage %s (Occurrence %s)", name, occurrence_id)


async def setup(bot: commands.Bot):
    await bot.add_cog(Events(bot))
```

- [ ] **Step 2: Commit**

```bash
git add cogs/events.py
git commit -m "Add scheduler loop, announcement posting, and signup button"
```

- [ ] **Step 3: Manual verification (after Task 14 deployment)**

1. Create a template for a time one minute in the future
   (`/event-template create name:Test weekday:<heute> time:<jetzt+1min> channel:#events`).
2. Wait up to 60 seconds -> confirm an announcement embed appears with a
   "Teilnehmen" button and "Teilnehmer: 0".
3. Confirm a thread named "Nachweise: Test <Datum>" was created under the
   announcement.
4. Click "Teilnehmen" as a registered member -> confirm the ephemeral
   "Angemeldet!" message and the counter updating to 1.
5. Click it again -> confirm "Abgemeldet." and the counter returning to 0.
6. Click it as a non-registered account (no rank role) -> confirm the
   "nicht registriert" message and no DB row created.
7. Wait for the same template's next scheduled minute to pass again on the
   same day -> confirm no duplicate announcement is posted (the
   `last_occurrence_date` check in `scheduler.is_due` should suppress it).

---

## Task 13: Events Cog — Proof Image Detection

**Files:**
- Modify: `nays-bot/cogs/events.py`

- [ ] **Step 1: Add the on_message listener**

Add this method inside the `Events` class in `nays-bot/cogs/events.py`,
after `_post_announcement`:
```python
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot:
            return
        if not isinstance(message.channel, discord.Thread):
            return
        occurrence_id = db.get_occurrence_by_thread(str(message.channel.id))
        if occurrence_id is None:
            return
        image_attachments = [
            a for a in message.attachments
            if a.content_type and a.content_type.startswith("image/")
        ]
        for attachment in image_attachments:
            db.add_proof(occurrence_id, str(message.author.id), attachment.url, str(message.id))
        if image_attachments:
            await message.add_reaction("✅")
```

- [ ] **Step 2: Commit**

```bash
git add cogs/events.py
git commit -m "Add proof image detection in event threads"
```

- [ ] **Step 3: Manual verification (after Task 14 deployment)**

1. In an event's proof thread (created in Task 12's verification), post a
   message with an image attachment -> confirm a ✅ reaction appears on
   the message.
2. Run `sqlite3 nays.db "SELECT * FROM event_proofs;"` -> confirm a row
   exists with the correct occurrence ID, submitter, and attachment URL.
3. Post a text-only message (no attachment) in the same thread -> confirm
   no reaction is added and no new row is created.
4. Post an image in the main event channel (not inside the thread) ->
   confirm it is ignored (no reaction, no DB row).

---

## Task 14: Deployment — systemd Service

**Files:**
- Create: `nays-bot/nays-bot.service`

- [ ] **Step 1: Write the systemd unit file**

`nays-bot/nays-bot.service`:
```ini
[Unit]
Description=Nays Discord Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/nays-bot
ExecStart=/opt/nays-bot/venv/bin/python /opt/nays-bot/bot.py
Restart=on-failure
RestartSec=5
User=nays-bot

[Install]
WantedBy=multi-user.target
```

- [ ] **Step 2: Commit**

```bash
git add nays-bot.service
git commit -m "Add systemd service file for deployment"
```

- [ ] **Step 3: Deploy to the server and verify**

Follow the "Deployment auf dem Ubuntu-22.04-Server" section of
`nays-bot/README.md` (written in Task 1). After starting the service:

Run: `sudo systemctl status nays-bot`
Expected: `Active: active (running)`

Run: `journalctl -u nays-bot -n 50`
Expected: log lines including "Eingeloggt als <Bot-Name>" and "Start-Abgleich
abgeschlossen".

---

## Task 15: Final Self-Review

- [ ] **Step 1: Run the full test suite**

Run: `cd nays-bot && pytest -v`
Expected: all tests pass (21 tests: 16 in test_db.py, 5 in test_scheduler.py)

- [ ] **Step 2: Verify spec coverage**

Check off each spec requirement against the implementation:
- Auto-registration/deregistration by rank role -> Task 10
- Full deletion on demotion/leave, including cascaded signups -> Task 3, Task 5
- Multiple simultaneous event templates -> Task 4, Task 12 (loop iterates all active templates)
- Recurring announcements without manual re-creation -> Task 12
- Signup via button -> Task 12
- Proof threads auto-created per event -> Task 12
- Image detection in proof threads -> Task 13

- [ ] **Step 3: Commit any final fixes, then tag the milestone**

```bash
git add -A
git commit -m "Nays bot core: registration, events, proofs complete" --allow-empty
```

---

## Out of Scope (confirmed in spec)

- Payout aggregation and history export (separate spec, "Teil 2")
- AI-based evaluation of proof images (separate spec, "Teil 3")
- Blacklists and audit log (separate spec, "Teil 4")
