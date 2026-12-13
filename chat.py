"""
Twitch IRC Chat Client for Murdock.
Anonymous read-only — no OAuth needed for reading public channels.
Forwards messages to a callback; reconnects on drop.
"""

import re
import socket
import threading
import time

PRIVMSG_RE = re.compile(r":(?P<user>[^!]+)![^@]+@[^ ]+ PRIVMSG #[^ ]+ :(?P<msg>.*)")
# IRC v3 message tags vor "@..." prefix: @tag=val;tag2=val2 :rest
# Tags-Block beginnt mit "@" und endet beim ersten Space.
TAGS_RE = re.compile(r"^@([^ ]+) (.*)")
USERNOTICE_RE = re.compile(r":[^ ]+ USERNOTICE #[^ ]+(?: :(?P<msg>.*))?$")


def _parse_tags(tags_blob: str) -> dict:
    """Parse 'a=b;c=d;e=' into {a:b, c:d, e:''}. Twitch escapes spaces as \\s, etc."""
    out = {}
    for kv in tags_blob.split(";"):
        if "=" not in kv:
            continue
        k, _, v = kv.partition("=")
        v = v.replace(r"\s", " ").replace(r"\:", ";").replace(r"\\", "\\")
        out[k] = v
    return out


def _chunk_for_chat(text: str, max_len: int):
    """Split text into <= max_len chunks at sentence/space boundaries."""
    if len(text) <= max_len:
        return [text]
    parts = []
    remaining = text
    while len(remaining) > max_len:
        cut = remaining.rfind(". ", 0, max_len)
        if cut < max_len // 2:
            cut = remaining.rfind(" ", 0, max_len)
        if cut <= 0:
            cut = max_len
        parts.append(remaining[:cut].strip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        parts.append(remaining)
    return parts


class TwitchChat:
    def __init__(
        self,
        channel: str,
        on_message,
        bot_username: str | None = None,
        oauth_token: str | None = None,
        on_event=None,
    ):
        self.channel = channel.lower().lstrip("#")
        self.on_message = on_message  # callable(username: str, text: str)
        # on_event(event_type: str, username: str, data: dict) — optional callback
        # fuer Sub/Resub/Bits/Raid-Events. Wird parallel zu on_message ausgeloest;
        # PRIVMSG mit bits=N triggert auch on_event("bits", ...).
        self.on_event = on_event
        # Authenticated mode (oauth + username) lets us SEND messages.
        # Without it we connect anonymously as justinfan* (read-only).
        self.bot_username = (bot_username or "").lower().strip() or None
        self.oauth_token = (oauth_token or "").strip() or None
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._send_lock = threading.Lock()

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        try:
            if self._sock:
                self._sock.close()
        except Exception:
            pass

    def _run(self):
        backoff = 2
        while not self._stop.is_set():
            try:
                self._connect()
                backoff = 2
                self._loop()
            except Exception as e:
                print(f"[twitch] error: {e}; reconnect in {backoff}s", flush=True)
                if self._stop.wait(backoff):
                    break
                backoff = min(backoff * 2, 60)

    def _connect(self):
        self._sock = socket.create_connection(("irc.chat.twitch.tv", 6667), timeout=15)
        self._sock.settimeout(None)
        if self.bot_username and self.oauth_token:
            token = self.oauth_token if self.oauth_token.startswith("oauth:") else f"oauth:{self.oauth_token}"
            self._send_raw(f"PASS {token}")
            self._send_raw(f"NICK {self.bot_username}")
            print(f"[twitch] joining #{self.channel} as {self.bot_username} (write enabled)", flush=True)
        else:
            nick = f"justinfan{int(time.time()) % 100000}"
            self._send_raw("PASS oauth:anonymous")
            self._send_raw(f"NICK {nick}")
            print(f"[twitch] joining #{self.channel} as {nick} (read-only)", flush=True)
        # IRCv3 capabilities: tags (Bits-Counter, Sub-Events) + commands (USERNOTICE)
        self._send_raw("CAP REQ :twitch.tv/tags twitch.tv/commands")
        self._send_raw(f"JOIN #{self.channel}")

    def _send_raw(self, line: str):
        with self._send_lock:
            self._sock.sendall((line + "\r\n").encode("utf-8"))

    def send_message(self, text: str):
        """Post a chat message. Requires authenticated mode (bot_username + oauth_token)."""
        if not (self.bot_username and self.oauth_token):
            return
        if not self._sock:
            return
        text = text.strip().replace("\r", " ").replace("\n", " ")
        if not text:
            return
        # Twitch caps PRIVMSG at ~500 chars. Chunk on sentence boundaries when long.
        for chunk in _chunk_for_chat(text, 450):
            try:
                self._send_raw(f"PRIVMSG #{self.channel} :{chunk}")
            except Exception as e:
                print(f"[twitch] send err: {e}", flush=True)
                return

    def _loop(self):
        buf = ""
        while not self._stop.is_set():
            data = self._sock.recv(4096)
            if not data:
                raise ConnectionError("twitch closed connection")
            buf += data.decode("utf-8", errors="ignore")
            while "\r\n" in buf:
                line, _, buf = buf.partition("\r\n")
                self._handle(line)

    def _handle(self, line: str):
        if line.startswith("PING "):
            self._send_raw("PONG " + line.split(" ", 1)[1])
            return
        # IRCv3 tags vor dem eigentlichen Message-Body extrahieren falls vorhanden.
        tags = {}
        if line.startswith("@"):
            tm = TAGS_RE.match(line)
            if tm:
                tags = _parse_tags(tm.group(1))
                line = tm.group(2)
        # USERNOTICE = Sub / Resub / Subgift / Raid / Ritual etc.
        un = USERNOTICE_RE.match(line)
        if un and self.on_event:
            msg_id = tags.get("msg-id", "")
            user = tags.get("display-name") or tags.get("login") or "(unbekannt)"
            data = {
                "msg": un.group("msg") or "",
                "tier": tags.get("msg-param-sub-plan", ""),
                "months": tags.get("msg-param-cumulative-months", "") or tags.get("msg-param-months", ""),
                "viewers": tags.get("msg-param-viewerCount", ""),
                "raw_tags": tags,
            }
            try:
                self.on_event(msg_id, user, data)
            except Exception as e:
                print(f"[twitch] event-handler err: {e}", flush=True)
            return
        # PRIVMSG normal — falls bits-Tag gesetzt ist, separat als bits-Event.
        m = PRIVMSG_RE.match(line)
        if not m:
            return
        user = m.group("user")
        msg = m.group("msg")
        try:
            self.on_message(user, msg)
        except Exception as e:
            print(f"[twitch] handler err: {e}", flush=True)
        bits = tags.get("bits", "")
        if bits and self.on_event:
            try:
                self.on_event("bits", user, {"amount": int(bits) if bits.isdigit() else 0, "msg": msg})
            except Exception as e:
                print(f"[twitch] bits-handler err: {e}", flush=True)
