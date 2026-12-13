# Murdock Dunkin — Personal AI Voice Assistant

> Double-clap. Murdock Dunkin wakes up, greets you with the weather and your tasks, answers your questions with dry British wit, controls your browser, and sees your screen.

Built entirely with [Claude Code](https://claude.ai/code) — no code written manually.

---

## Youtube Video

[Demo & Explaination](https://youtu.be/XsceN-hEit4)

---

## Features

- **Double-Clap Trigger** — Clap twice and your entire workspace launches: Spotify, VS Code, Obsidian, Chrome with Murdock Dunkin UI
- **Voice Conversation** — Speak freely with Murdock Dunkin through your microphone. He listens, thinks, and responds with voice
- **Sarcastic British Butler** — Murdock Dunkin speaks German with the personality of Tony Stark's AI: dry, witty, and always one step ahead
- **Weather & Tasks** — On startup, Murdock Dunkin greets you with the current weather and a humorous summary of your open tasks from Obsidian
- **Browser Automation** — "Search for MiroFish" → Murdock Dunkin opens a real browser, navigates to the page, reads the content, and summarizes it for you
- **Screen Vision** — "What's on my screen?" → Murdock Dunkin takes a screenshot, analyzes it with Claude Vision, and describes what he sees
- **World News** — "What's happening in the world?" → Murdock Dunkin opens worldmonitor.app and summarizes current global events
- **Window Snapping** — All launched apps automatically snap into quadrants on your screen

---

## Architecture

```
You (speak) → Vosk wake word / hotkey → faster-whisper (local STT)
                                                 ↓
                                        FastAPI Server (local)
                                                 ↓
                                        Claude Haiku (thinks)
                                                 ↓
              ┌──────────────┬─────────────┬─────┴────────┬──────────────┐
              ↓              ↓             ↓              ↓              ↓
         Piper TTS     Playwright    Screen Capture   PC control    Obsidian vault
        (speaks back)  (web pages)  (Claude Vision)  (shell + UI)   (the "brain")
              ↓
         Audio → desktop shell → You (hear)
```

| Component | Technology | Purpose |
|-----------|-----------|---------|
| Wake word | Vosk (local, offline) | Listens for "Moinsen" without sending audio anywhere |
| Speech input | faster-whisper (local) | Transcribes what you said — far better German than Vosk |
| Shell | PySide6 / Qt WebEngine (`desktop.py`) | The orb window, hotkey, barge-in — no Chrome needed |
| Server | FastAPI (Python) | Local orchestration — runs on your machine |
| Brain | Claude Haiku (Anthropic) | Thinks, decides, formulates responses |
| Voice | Piper TTS (local) | German speech, offline; `edge`/`xtts` selectable |
| Browser control | Playwright | Automates a real browser you can see |
| Screen vision | Claude Vision + Pillow | Screenshots and describes your screen |
| PC control | PowerShell + Win32 + UI Automation | Shell, windows, keyboard, mouse, named controls |
| Long-term memory | Obsidian vault + fastembed | Notes, links and semantic search over everything |
| Clap detection | sounddevice + numpy | Listens for double-clap to launch everything |

Speech recognition and speech output both run **locally**. Only the thinking
goes to Anthropic; your microphone audio never leaves the machine.

### What PC control may not touch

Two limits are enforced in code (`pc_control.py`), not in the prompt, because a
language model can be talked around and Murdock also acts on his own:

- **Credentials and passwords** — browser password stores and profiles,
  password managers, SSH and certificate keys, `.env` files, Windows
  Credential Manager, DPAPI, crypto wallets.
- **Bank and payment data** — banking software, account statements,
  transaction lists.

Since Murdock also drives mouse and keyboard, the same check runs on whatever
window is in front: in password managers, sign-in and 2FA windows, Windows
security dialogs, banking and wallets he does not type, click, scroll, read the
clipboard, or look at the screen. For browser windows the address bar is read
too, so a banking tab titled "Startseite" does not slip through.

Run `python pc_control.py` to see the guard check itself against ~70 cases.

---

## Prerequisites

- **Windows 10/11**
- **Python 3.10+**
- **Google Chrome** (only for the Playwright browser actions)
- **[Claude Code](https://claude.ai/code)** (recommended for setup)

Piper and Vosk models are downloaded into `models/` during setup — about
500 MB, which is why they are not in the repository.

### API Keys Needed

| Service | What For | Cost | Link |
|---------|----------|------|------|
| Anthropic | Claude Haiku (the brain) | ~$0.25 / 1M tokens | [console.anthropic.com](https://console.anthropic.com) |

Nothing else needs a key. Speech in and out runs locally.

---

## Quick Start

### Option A: Setup with Claude Code (Recommended)

1. Clone the repo:
   ```bash
   git clone https://github.com/Julian-Ivanov/jarvis-voice-assistant.git
   cd jarvis-voice-assistant
   ```

2. Open in VS Code, start Claude Code, and say:
   ```
   Set up Murdock Dunkin for me.
   ```

3. Claude Code will ask for your API keys, name, preferences, and configure everything automatically.

### Option B: Manual Setup

1. **Clone and install dependencies:**
   ```bash
   git clone https://github.com/Julian-Ivanov/jarvis-voice-assistant.git
   cd jarvis-voice-assistant
   pip install -r requirements.txt
   playwright install chromium
   ```

2. **Create `config.json`** from the template:
   ```bash
   cp config.example.json config.json
   ```

3. **Edit `config.json`** with your API keys and preferences:
   ```json
   {
     "anthropic_api_key": "sk-ant-...",
     "tts_engine": "piper",
     "user_name": "Your Name",
     "user_address": "Sir",
     "city": "Hamburg",
     "workspace_path": "C:\\path\\to\\jarvis-voice-assistant",
     "spotify_track": "spotify:track:YOUR_TRACK_ID",
     "browser_url": "https://your-website.com",
     "obsidian_inbox_path": "C:\\path\\to\\obsidian\\inbox",
     "apps": ["obsidian://open"]
   }
   ```

4. **Start Murdock Dunkin:**
   ```bash
   python server.py
   ```

5. **Open Chrome** and go to `http://localhost:8340`

6. **Click anywhere** on the page, then speak!

---

## Usage

### Start Murdock Dunkin manually
```bash
python server.py
```
Then open `http://localhost:8340` in Chrome.

### Start everything with a double-clap
```bash
python scripts/clap-trigger.py
```
Clap twice → Spotify plays your song, VS Code opens, Obsidian opens, Chrome opens with Murdock Dunkin. All windows snap into quadrants.

### Auto-start on Windows login
1. Open Task Scheduler (`Win + R` → `taskschd.msc`)
2. Create Task → Trigger: "At log on"
3. Action: `powershell` with argument:
   ```
   -ExecutionPolicy Bypass -Command "python C:\path\to\scripts\clap-trigger.py"
   ```

---

## What You Can Say

| Command | What Happens |
|---------|-------------|
| *"Good morning, Murdock Dunkin"* | Murdock Dunkin greets you with weather + tasks |
| *"Search for AI news"* | Opens browser, searches, summarizes results |
| *"Open skool.com"* | Opens the URL in your browser |
| *"What's on my screen?"* | Takes screenshot, describes what he sees |
| *"What's happening in the world?"* | Opens worldmonitor.app, summarizes global news |
| *Any question* | Murdock Dunkin answers in his sarcastic butler style |

---

## Project Structure

```
jarvis-voice-assistant/
├── server.py              # FastAPI backend — the brain
├── browser_tools.py       # Playwright browser automation
├── screen_capture.py      # Screenshot + Claude Vision
├── config.json            # Your personal config (gitignored)
├── config.example.json    # Template for new users
├── requirements.txt       # Python dependencies
├── frontend/
│   ├── index.html         # Murdock Dunkin web UI
│   ├── main.js            # Speech recognition + WebSocket + audio
│   └── style.css          # Dark theme with animated orb
├── scripts/
│   ├── clap-trigger.py    # Double-clap detection
│   └── launch-session.ps1 # Launches all apps + window snapping
├── CLAUDE.md              # Instructions for Claude Code
└── SETUP.md               # Detailed setup guide
```

---

## Customization

### Change Murdock Dunkin's personality
Edit the system prompt in `server.py` → `build_system_prompt()`. The personality, greeting behavior, and action instructions are all defined there.

### Change which apps launch
Edit `config.json`:
```json
{
  "spotify_track": "spotify:track:YOUR_TRACK_ID",
  "browser_url": "https://your-website.com",
  "apps": ["obsidian://open", "slack://"]
}
```

### Change the voice
Piper voices are `.onnx` files in `models/piper/`. Download another German voice
from the [Piper voice list](https://github.com/rhasspy/piper/blob/master/VOICES.md),
drop it in, and point `config.json` at it:
```json
{
  "tts_engine": "piper",
  "piper_model": "models/piper/de_DE-thorsten-high.onnx"
}
```
Prefer a cloud voice? Set `"tts_engine": "edge"` and pick one with
`"edge_tts_voice": "de-DE-KillianNeural"`. That one needs a network connection.

### Change the weather city
```json
{
  "city": "Berlin"
}
```

### Adjust clap sensitivity
In `scripts/clap-trigger.py`:
```python
THRESHOLD = 0.15  # Lower = more sensitive
MAX_GAP = 1.2     # Seconds between claps
```

---

## Troubleshooting

| Problem | Solution |
|---------|----------|
| Murdock Dunkin doesn't speak | Check if server is running. Kill old process: `taskkill /f /im python.exe` then restart |
| "Connection lost" in browser | Old server still running on port 8340. Kill it and restart |
| Clap not detected | Lower `THRESHOLD` in `clap-trigger.py` (try 0.10) |
| Browser search fails | Run `playwright install chromium` |
| No audio in Chrome | Click anywhere on the page first (Chrome autoplay policy) |
| Murdock Dunkin says "Sir planen" instead of "Sie planen" | Update the system prompt grammar rules in `server.py` |

---

## Mac Users

This template is built for Windows. If you're on macOS, clone the repo and tell Claude Code:

```
Convert this project to work on macOS.
```

Claude Code will adapt the PowerShell scripts to shell scripts, adjust paths, and handle macOS-specific differences.

---

## Tech Stack

- **[FastAPI](https://fastapi.tiangolo.com/)** — Python web framework for the local server
- **[Claude Haiku](https://anthropic.com)** — Fast, affordable AI model (the brain)
- **[Piper](https://github.com/rhasspy/piper)** — Local neural text-to-speech (the voice)
- **[faster-whisper](https://github.com/SYSTRAN/faster-whisper)** — Local speech recognition
- **[Vosk](https://alphacephei.com/vosk/)** — Offline wake-word detection
- **[Playwright](https://playwright.dev)** — Browser automation
- **[sounddevice](https://python-sounddevice.readthedocs.io/)** — Audio input for clap detection

---

## Credits

Built by [Julian](https://skool.com/ki-automatisierung) with [Claude Code](https://claude.ai/code).

Inspired by Iron Man's J.A.R.V.I.S. — *"At your service, Sir."*

---

## License

MIT — use it, modify it, build on it. If you build something cool, let me know!
