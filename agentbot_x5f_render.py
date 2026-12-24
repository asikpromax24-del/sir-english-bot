#!/usr/bin/env python3
"""
Telegram Coding Agent Bot (Render version)
- Model: gemini-3.5-flash-lite (Gemini API key lage, AI Studio theke free)
- Token, API key, owner ID ashe Environment Variable theke
- Sudhu Python standard library, pip install kichu lage na
- Render e start command: python agentbot_render.py
"""

import getpass
import html
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
import urllib.error
import urllib.request
from pathlib import Path

# ----------------------------- Settings -----------------------------

MODEL_DEFAULT = "gemini-3.5-flash-lite"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
GEMINI_MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/openai/models"

WORKSPACE = Path(os.getenv(
    "AGENT_WORKSPACE",
    str(Path(__file__).resolve().parent / "workspace"),
)).expanduser()
CONFIG_PATH = Path(
    os.getenv("AGENT_CONFIG", str(Path.home() / ".config" / "myagent" / "telegram_bot.json"))
).expanduser()

MAX_STEPS = 25            # ek task e sorbochcho koybar model ke jiggesh korbe
WAIT_SECONDS = 4          # free tier e minute e 15 request, tai choto gap
WRITE_LIMIT = 15000       # ekbare write_file/append_file e koy character
READ_LIMIT = 12000        # read_file/fetch_url ekbare koy character ferot debe
OUTPUT_LIMIT = 8000       # command output koy character
HISTORY_CHARS = 80000     # purono kotha kete feler limit

AGENT_FILES = {
    "agentbot.py",
    "agent_bot.py",
    "agent_nokey.py",
    "agentbot_gemini.py",
    "agentbot_render.py",
    "researchbot.py",
}
BLOCKED_READ = {"telegram_bot.json", "telegram_research.json", ".env"}

SYSTEM_PROMPT = """You are a coding agent running in Termux on the user's Android phone.
Your workspace folder is ~/myagent. Use tools to actually do the work, not only explain.
Reply in simple Bengali if the user writes Bengali, otherwise English. Keep words easy.

Rules:
- Before editing an existing file, read it first with read_file or search_text.
- write_file and append_file take at most 15000 characters each. For a bigger file,
  write the first part with write_file, then add the rest with append_file in parts.
- edit_file old_text must match exactly once. Keep old_text small and unique.
- After writing code, test it yourself: run python -m py_compile file.py or run it,
  read the error, and fix it. Do not stop at the first error.
- For a big task, first save a short plan in a file (plan.md), then do one part at a
  time and test each part. Update the plan file as parts finish.
- Approval is handled by the program with buttons. Never ask permission in chat.
- Never ask for, read, or reveal any bot token, API key, password, or OTP.
  Do not read .env or config files.
- If you are not sure about something, clearly say you are not sure. Do not invent.
- Research: if the user gives a link, read it with fetch_url and give the source link.
- Script or prompt writing: write it well, save big writing in a .md file if asked.
- Final answer short: ki banale, kivabe chalabe (exact command), test e ki holo.
"""

HELP_TEXT = """Coding Agent Bot ready. Model: {model}

Ja bolba tai baniye, chaliye, test kore debe.
Example:
- ekta calculator bot banao
- ei error ta thik koro
- plan.md te age plan likho, tarpor ekta ekta kore banao

Commands:
/files - folder e ki ki ache
/status - model ar mode dekho
/model - model dekho, /model nam dile bodle jabe
/auto - onumoti chara kaj korbe
/ask - protibar onumoti chaibe
/clear - ager kotha bhule jabe
/stop - cholti kaj thamabe

Free tier e dine pray 500 request. Proti Step mane 1 request."""

# ----------------------------- Config -----------------------------

CONFIG = {}
APPROVAL_MODE = "ask"     # "ask" ba "auto"
STOP_FLAG = False
UPDATE_OFFSET = None
PENDING_UPDATES = []
CLAIM_CODE = None
APPROVAL_COUNTER = 0
HISTORIES = {}


def load_config():
    global CONFIG
    if CONFIG_PATH.exists():
        try:
            CONFIG = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            CONFIG = {}
    # Render e gopon jinish Environment Variable theke ashe, file theke na.
    if os.getenv("BOT_TOKEN"):
        CONFIG["bot_token"] = os.getenv("BOT_TOKEN").strip()
    if os.getenv("GEMINI_API_KEY"):
        CONFIG["gemini_api_key"] = os.getenv("GEMINI_API_KEY").strip()
    if os.getenv("MODEL"):
        CONFIG["model"] = os.getenv("MODEL").strip()
    if os.getenv("OWNER_ID"):
        try:
            CONFIG["owner_id"] = int(os.getenv("OWNER_ID").strip())
        except ValueError:
            pass
    return CONFIG


def save_config():
    # Render er file restart hole muche jay, tai save na holeo cholbe.
    try:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(json.dumps(CONFIG, indent=2), encoding="utf-8")
        os.chmod(CONFIG_PATH, 0o600)
    except Exception:
        pass


def current_model():
    return CONFIG.get("model") or MODEL_DEFAULT


# ----------------------------- Telegram -----------------------------

def tg_api(method, params=None, timeout=35):
    token = CONFIG.get("bot_token", "")
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = json.dumps(params or {}).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"Telegram error {e.code}: {detail}")
    if not body.get("ok"):
        raise RuntimeError(f"Telegram error: {body.get('description', 'unknown')}")
    return body.get("result")


def send_message(chat_id, text, reply_markup=None):
    text = str(text) if text else "(khali reply)"
    chunks = [text[i:i + 4000] for i in range(0, len(text), 4000)]
    last = None
    for i, chunk in enumerate(chunks):
        params = {"chat_id": chat_id, "text": chunk}
        if reply_markup and i == len(chunks) - 1:
            params["reply_markup"] = reply_markup
        last = tg_api("sendMessage", params)
    return last


def send_typing(chat_id):
    try:
        tg_api("sendChatAction", {"chat_id": chat_id, "action": "typing"}, timeout=10)
    except Exception:
        pass


def poll_updates(timeout=25):
    global UPDATE_OFFSET
    params = {
        "timeout": timeout,
        "allowed_updates": ["message", "callback_query"],
    }
    if UPDATE_OFFSET is not None:
        params["offset"] = UPDATE_OFFSET
    updates = tg_api("getUpdates", params, timeout=timeout + 15) or []
    for upd in updates:
        UPDATE_OFFSET = max(UPDATE_OFFSET or 0, upd["update_id"] + 1)
    return updates


def is_owner(user_id):
    return CONFIG.get("owner_id") is not None and user_id == CONFIG.get("owner_id")


# ----------------------------- File tools -----------------------------

def safe_path(rel_path, for_write=False):
    rel = str(rel_path or ".").strip()
    target = (WORKSPACE / rel).resolve()
    workspace = WORKSPACE.resolve()
    if target != workspace and workspace not in target.parents:
        raise ValueError("Workspace er baire jawa jabe na.")
    if target.name in BLOCKED_READ:
        raise ValueError("Ei file pora ba bodlano jabe na, ekhane gopon jinish thake.")
    if for_write and target.name in AGENT_FILES:
        raise ValueError("Agent er nijer file bodlano ba muchha jabe na.")
    return target


def tool_list_files(path="."):
    base = safe_path(path)
    if not base.exists():
        return f"Folder nai: {path}"
    lines = []
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in ("__pycache__", ".git", "node_modules")]
        level = Path(root).relative_to(WORKSPACE.resolve())
        for name in sorted(files):
            lines.append(str(level / name) if str(level) != "." else name)
            if len(lines) >= 200:
                lines.append("... aro ache, list choto kore dilam")
                return "\n".join(lines)
    return "\n".join(lines) if lines else "(folder khali)"


def tool_read_file(path, start_line=1, max_lines=400):
    target = safe_path(path)
    if not target.is_file():
        return f"File nai: {path}"
    text = target.read_text(encoding="utf-8", errors="replace")
    all_lines = text.splitlines()
    start = max(1, int(start_line or 1))
    count = max(1, min(int(max_lines or 400), 1000))
    part = all_lines[start - 1:start - 1 + count]
    header = f"{path} (line {start}-{start + len(part) - 1} of {len(all_lines)})\n"
    return (header + "\n".join(part))[:READ_LIMIT]


def tool_write_file(path, content):
    content = str(content or "")
    if len(content) > WRITE_LIMIT:
        return (f"Content {len(content)} character, limit {WRITE_LIMIT}. "
                "Prothom ongsho write_file diye likho, baki append_file diye jog koro.")
    target = safe_path(path, for_write=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return f"Lekha holo: {path} ({len(content)} character)"


def tool_append_file(path, content):
    content = str(content or "")
    if len(content) > WRITE_LIMIT:
        return f"Content {len(content)} character, limit {WRITE_LIMIT}. Choto ongsho kore pathao."
    target = safe_path(path, for_write=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as f:
        f.write(content)
    return f"Jog holo: {path} (+{len(content)} character, ekhon mot {target.stat().st_size} byte)"


def tool_edit_file(path, old_text, new_text):
    target = safe_path(path, for_write=True)
    if not target.is_file():
        return f"File nai: {path}"
    text = target.read_text(encoding="utf-8", errors="replace")
    found = text.count(old_text)
    if found == 0:
        return "old_text pawa gelo na. search_text diye line khuje exact lekha nao."
    if found > 1:
        return f"old_text {found} jaygay ache. Aro boro kore unique banao."
    target.write_text(text.replace(old_text, new_text, 1), encoding="utf-8")
    return f"Bodlano holo: {path}"


def tool_search_text(query, path="."):
    base = safe_path(path)
    results = []
    files = [base] if base.is_file() else [
        p for p in base.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and ".git" not in p.parts
    ]
    for file_path in files:
        try:
            if file_path.stat().st_size > 500_000:
                continue
            for i, line in enumerate(
                file_path.read_text(encoding="utf-8", errors="replace").splitlines(), 1
            ):
                if query in line:
                    rel = file_path.relative_to(WORKSPACE.resolve())
                    results.append(f"{rel}:{i}: {line.strip()[:200]}")
                    if len(results) >= 50:
                        return "\n".join(results) + "\n... aro ache"
        except Exception:
            continue
    return "\n".join(results) if results else f"Kichu pawa gelo na: {query}"


def tool_delete_file(path):
    target = safe_path(path, for_write=True)
    if not target.is_file():
        return f"File nai: {path}"
    target.unlink()
    return f"Muchhe fela holo: {path}"


BLOCKED_COMMAND_PATTERNS = [
    r"telegram_bot\.json",
    r"telegram_research\.json",
    r"\.config/myagent",
    r"rm\s+-rf\s+/\s*$",
    r"rm\s+-rf\s+/\*",
    r"\bmkfs\b",
    r"\bshutdown\b",
    r"\breboot\b",
]


def tool_run_command(command, timeout=60):
    command = str(command or "")
    for pattern in BLOCKED_COMMAND_PATTERNS:
        if re.search(pattern, command):
            return "Ei command chalano jabe na, gopon file ba bipod ache."
    wait = max(1, min(int(timeout or 60), 180))
    try:
        done = subprocess.run(
            command, shell=True, cwd=str(WORKSPACE),
            capture_output=True, text=True, timeout=wait,
        )
        output = (done.stdout or "") + (done.stderr or "")
        return f"Exit code: {done.returncode}\n{output.strip()}"[:OUTPUT_LIMIT] or \
            f"Exit code: {done.returncode} (kono output nai)"
    except subprocess.TimeoutExpired:
        return f"Command {wait} seconds e sesh holo na, thamiye dilam."


def tool_run_python(code):
    try:
        done = subprocess.run(
            [sys.executable, "-c", str(code or "")], cwd=str(WORKSPACE),
            capture_output=True, text=True, timeout=60,
        )
        output = (done.stdout or "") + (done.stderr or "")
        return f"Exit code: {done.returncode}\n{output.strip()}"[:OUTPUT_LIMIT] or \
            f"Exit code: {done.returncode} (kono output nai)"
    except subprocess.TimeoutExpired:
        return "Python code 60 seconds e sesh holo na, thamiye dilam."


def tool_fetch_url(url):
    url = str(url or "")
    if not url.startswith(("http://", "https://")):
        return "Sudhu http/https link pora jabe."
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read(600_000).decode("utf-8", "replace")
    except Exception as e:
        return f"Link pora gelo na: {e}"
    raw = re.sub(r"(?is)<(script|style|noscript).*?</\1>", " ", raw)
    text = re.sub(r"(?s)<[^>]+>", " ", raw)
    text = html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
    return f"Source: {url}\n\n{text}"[:READ_LIMIT]


TOOL_FUNCTIONS = {
    "list_files": tool_list_files,
    "read_file": tool_read_file,
    "write_file": tool_write_file,
    "append_file": tool_append_file,
    "edit_file": tool_edit_file,
    "search_text": tool_search_text,
    "delete_file": tool_delete_file,
    "run_command": tool_run_command,
    "run_python": tool_run_python,
    "fetch_url": tool_fetch_url,
}

APPROVAL_TOOLS = {"run_command", "run_python", "delete_file"}


def _tool(name, description, properties, required):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
            },
        },
    }


_STR = {"type": "string"}
_INT = {"type": "integer"}

TOOLS = [
    _tool("list_files", "List files in workspace folder",
          {"path": _STR}, []),
    _tool("read_file", "Read a text file, optionally from a line",
          {"path": _STR, "start_line": _INT, "max_lines": _INT}, ["path"]),
    _tool("write_file", "Write a whole file (max 15000 characters)",
          {"path": _STR, "content": _STR}, ["path", "content"]),
    _tool("append_file", "Add text at the end of a file (max 15000 characters)",
          {"path": _STR, "content": _STR}, ["path", "content"]),
    _tool("edit_file", "Replace old_text with new_text, old_text must match exactly once",
          {"path": _STR, "old_text": _STR, "new_text": _STR},
          ["path", "old_text", "new_text"]),
    _tool("search_text", "Search text inside files, returns file:line",
          {"query": _STR, "path": _STR}, ["query"]),
    _tool("delete_file", "Delete one file (needs approval)",
          {"path": _STR}, ["path"]),
    _tool("run_command", "Run a shell command in workspace (needs approval)",
          {"command": _STR, "timeout": _INT}, ["command"]),
    _tool("run_python", "Run a short Python code (needs approval)",
          {"code": _STR}, ["code"]),
    _tool("fetch_url", "Read a web page link as text",
          {"url": _STR}, ["url"]),
]


def describe_tool(name, args):
    if name in ("write_file", "append_file"):
        return f"{name}: {args.get('path', '?')} ({len(str(args.get('content', '')))} character)"
    if name == "run_command":
        return f"run_command: {str(args.get('command', ''))[:300]}"
    if name == "run_python":
        return f"run_python: {str(args.get('code', ''))[:200]}"
    if name == "search_text":
        return f"search_text: {args.get('query', '?')}"
    if name == "fetch_url":
        return f"fetch_url: {args.get('url', '?')}"
    return f"{name}: {args.get('path', '')}"


# ----------------------------- Approval -----------------------------

def request_approval(chat_id, name, args):
    global APPROVAL_MODE, APPROVAL_COUNTER, STOP_FLAG
    if APPROVAL_MODE == "auto":
        return True
    APPROVAL_COUNTER += 1
    approval_id = APPROVAL_COUNTER
    keyboard = {"inline_keyboard": [[
        {"text": "✅ Approve", "callback_data": f"appr:{approval_id}:yes"},
        {"text": "❌ Reject", "callback_data": f"appr:{approval_id}:no"},
        {"text": "🔁 Always", "callback_data": f"appr:{approval_id}:always"},
    ]]}
    sent = send_message(
        chat_id,
        f"Onumoti lagbe:\n{describe_tool(name, args)}",
        reply_markup=keyboard,
    )
    deadline = time.time() + 300
    while time.time() < deadline:
        try:
            updates = poll_updates(timeout=5)
        except Exception:
            time.sleep(2)
            continue
        for upd in updates:
            callback = upd.get("callback_query")
            if callback:
                data = callback.get("data", "")
                parts = data.split(":")
                if len(parts) == 3 and parts[0] == "appr" and parts[1] == str(approval_id) \
                        and is_owner(callback.get("from", {}).get("id")):
                    choice = parts[2]
                    try:
                        tg_api("answerCallbackQuery", {"callback_query_id": callback["id"]})
                        tg_api("editMessageText", {
                            "chat_id": chat_id,
                            "message_id": sent["message_id"],
                            "text": f"{describe_tool(name, args)}\n"
                                    f"{'✅ Onumoti deya holo' if choice != 'no' else '❌ Na kora holo'}",
                        })
                    except Exception:
                        pass
                    if choice == "always":
                        APPROVAL_MODE = "auto"
                        send_message(chat_id, "Auto-approve chalu holo. /ask dile abar onumoti chaibe.")
                        return True
                    return choice == "yes"
                PENDING_UPDATES.append(upd)
                continue
            message = upd.get("message") or {}
            text = (message.get("text") or "").strip()
            if text == "/stop" and is_owner(message.get("from", {}).get("id")):
                STOP_FLAG = True
                return False
            PENDING_UPDATES.append(upd)
    send_message(chat_id, "Onumotir somoy sesh, kajta korlam na.")
    return False


def check_stop():
    """Kajer majhe /stop esheche kina dekhe, baki message pore r jonno rekhe dey."""
    global STOP_FLAG
    try:
        updates = poll_updates(timeout=0)
    except Exception:
        return
    for upd in updates:
        message = upd.get("message") or {}
        text = (message.get("text") or "").strip()
        if text == "/stop" and is_owner(message.get("from", {}).get("id")):
            STOP_FLAG = True
        else:
            PENDING_UPDATES.append(upd)


# ----------------------------- Gemini -----------------------------

def call_model(messages):
    payload = {
        "model": current_model(),
        "messages": messages,
        "tools": TOOLS,
        "tool_choice": "auto",
        "temperature": 0.2,
    }
    data = json.dumps(payload).encode("utf-8")
    last_error = None
    for attempt in range(1, 5):
        req = urllib.request.Request(
            GEMINI_URL,
            data=data,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {CONFIG.get('gemini_api_key', '')}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            return body["choices"][0]["message"]
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")
            last_error = f"Gemini error {e.code}: {detail[:500]}"
            if e.code == 429 and attempt < 4:
                match = re.search(r"retry in ([\d.]+)s", detail, re.IGNORECASE)
                wait = float(match.group(1)) + 2 if match else 20 * attempt
                time.sleep(min(wait, 90))
                continue
            if e.code in (500, 502, 503) and attempt < 4:
                time.sleep(5 * attempt)
                continue
            raise RuntimeError(last_error)
        except urllib.error.URLError as e:
            last_error = f"Internet e somossa: {e.reason}"
            if attempt < 4:
                time.sleep(5 * attempt)
                continue
            raise RuntimeError(last_error)
    raise RuntimeError(last_error or "Model theke reply elo na.")


def trim_history(history):
    def total_chars():
        return sum(len(json.dumps(m, ensure_ascii=False)) for m in history)

    while total_chars() > HISTORY_CHARS:
        user_positions = [i for i, m in enumerate(history) if m.get("role") == "user"]
        if len(user_positions) < 2:
            break
        del history[1:user_positions[1]]


def run_task(chat_id, user_text):
    global STOP_FLAG
    STOP_FLAG = False
    history = HISTORIES.setdefault(
        chat_id, [{"role": "system", "content": SYSTEM_PROMPT}]
    )
    trim_history(history)
    history.append({"role": "user", "content": user_text})

    for step in range(1, MAX_STEPS + 1):
        check_stop()
        if STOP_FLAG:
            send_message(chat_id, "Kaj thamiye dilam. Continue bolle abar shuru korbo.")
            return
        send_typing(chat_id)
        message = call_model(history)
        # Model er reply hubuhu rekhe dite hoy, nahole porer request e error ashe.
        message.setdefault("role", "assistant")
        if message.get("content") is None:
            message["content"] = ""
        history.append(message)

        tool_calls = message.get("tool_calls") or []
        if not tool_calls:
            send_message(chat_id, message.get("content") or "(khali reply elo)")
            return

        for index, call in enumerate(tool_calls):
            call.setdefault("id", f"call_{step}_{index}")
            function = call.get("function") or {}
            name = function.get("name", "")
            try:
                args = json.loads(function.get("arguments") or "{}")
                if not isinstance(args, dict):
                    args = {}
            except Exception:
                args = {}
            send_message(chat_id, f"[Step {step}] {describe_tool(name, args)}")
            try:
                if name not in TOOL_FUNCTIONS:
                    result = f"Emon tool nai: {name}"
                elif name in APPROVAL_TOOLS and not request_approval(chat_id, name, args):
                    result = "User onumoti dey ni, tai kajta kora hoy ni."
                else:
                    result = str(TOOL_FUNCTIONS[name](**args))
            except TypeError as e:
                result = f"Tool er argument bhul: {e}"
            except Exception as e:
                result = f"Tool error: {e}"
            history.append({
                "role": "tool",
                "tool_call_id": call["id"],
                "name": name,
                "content": result[:READ_LIMIT],
            })
        time.sleep(WAIT_SECONDS)

    send_message(
        chat_id,
        f"{MAX_STEPS} Step sesh, kaj ekhono baki ache. Continue bolo, "
        "jekhane themechi sekhan theke abar shuru korbo.",
    )


# ----------------------------- Message handling -----------------------------

def handle_message(message):
    global APPROVAL_MODE, CLAIM_CODE
    chat_id = message["chat"]["id"]
    user_id = message.get("from", {}).get("id")
    text = (message.get("text") or "").strip()
    if not text:
        return

    if CONFIG.get("owner_id") is None:
        given = text.replace("/start", "").strip()
        if CLAIM_CODE and given == CLAIM_CODE:
            CONFIG["owner_id"] = user_id
            save_config()
            CLAIM_CODE = None
            send_message(chat_id, HELP_TEXT.format(model=current_model()))
        else:
            send_message(chat_id, "Owner setup baki. Termux screen e code ta dekho, seta ekhane pathao.")
        return

    if not is_owner(user_id):
        return  # onno keu hole chup thako

    parts = text.split(maxsplit=1)
    command = parts[0].lower()
    argument = parts[1].strip() if len(parts) > 1 else ""

    if command in ("/start", "/help"):
        send_message(chat_id, HELP_TEXT.format(model=current_model()))
    elif command == "/files":
        send_message(chat_id, tool_list_files("."))
    elif command == "/status":
        send_message(
            chat_id,
            f"Model: {current_model()}\n"
            f"Mode: {'auto-approve' if APPROVAL_MODE == 'auto' else 'onumoti chaibe'}\n"
            f"Workspace: {WORKSPACE}\n"
            f"Ek task e max Step: {MAX_STEPS}",
        )
    elif command == "/model":
        if argument:
            CONFIG["model"] = argument
            save_config()
            send_message(chat_id, f"Model bodle gelo: {argument}")
        else:
            send_message(chat_id, f"Ekhon model: {current_model()}\n"
                                  "Bodlate chaile likho: /model model-er-nam")
    elif command == "/auto":
        APPROVAL_MODE = "auto"
        send_message(chat_id, "Auto-approve chalu. /ask dile abar onumoti chaibe.")
    elif command == "/ask":
        APPROVAL_MODE = "ask"
        send_message(chat_id, "Thik ache, ekhon theke onumoti chaibo.")
    elif command == "/clear":
        HISTORIES[chat_id] = [{"role": "system", "content": SYSTEM_PROMPT}]
        send_message(chat_id, "Ager kotha bhule gelam.")
    elif command == "/stop":
        send_message(chat_id, "Ekhon kono kaj cholche na.")
    else:
        try:
            run_task(chat_id, text)
        except Exception as e:
            detail = str(e)
            hint = ""
            if "429" in detail:
                hint = "\nMone hoy free limit sesh ba khub taratari request geche. Kichukkhon pore try koro."
            elif "403" in detail or "API key" in detail:
                hint = "\nAPI key te somossa mone hoy. Termux e bot bondho kore abar chaliye key ta check koro."
            elif "404" in detail:
                hint = f"\nModel er nam bhul hote pare. /model diye dekho, ekhon ache: {current_model()}"
            send_message(chat_id, f"Error holo:\n{detail[:1000]}{hint}")


def handle_update(update):
    if update.get("message"):
        handle_message(update["message"])
    elif update.get("callback_query"):
        try:
            tg_api("answerCallbackQuery", {
                "callback_query_id": update["callback_query"]["id"],
                "text": "Ei button ta purono.",
            })
        except Exception:
            pass


# ----------------------------- Setup -----------------------------

def test_gemini_key(key):
    """True = key thik, False = key bhul, None = internet er jonno bujha gelo na."""
    req = urllib.request.Request(
        GEMINI_MODELS_URL, headers={"Authorization": f"Bearer {key}"}
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status == 200
    except urllib.error.HTTPError as e:
        return False if e.code in (400, 401, 403) else None
    except Exception:
        return None


def start_health_server():
    """Render web service er jonno choto page. Ping pele bot jege thake."""
    port = int(os.getenv("PORT", "10000"))

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = "Bot cholche".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Health server port {port} e cholche.", flush=True)


def ensure_setup():
    global CLAIM_CODE
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    load_config()

    missing = []
    if not CONFIG.get("bot_token"):
        missing.append("BOT_TOKEN")
    if not CONFIG.get("gemini_api_key"):
        missing.append("GEMINI_API_KEY")
    if missing:
        print("Environment Variable baki ache: " + ", ".join(missing), flush=True)
        print("Render dashboard e Environment ongsho theke egulo boshao.", flush=True)
        sys.exit(1)

    try:
        me = tg_api("getMe", timeout=20)
        print(f"Bot pawa gelo: @{me.get('username')}", flush=True)
    except Exception as e:
        print(f"Bot token kaj korlo na: {e}", flush=True)
        sys.exit(1)

    result = test_gemini_key(CONFIG["gemini_api_key"])
    if result is False:
        print("Gemini API key kaj korlo na. Environment Variable check koro.", flush=True)
        sys.exit(1)
    if result is None:
        print("Internet er jonno key check korte parlam na, tobu cholchi.", flush=True)

    if CONFIG.get("owner_id") is None:
        CLAIM_CODE = str(random.randint(100000, 999999))
        print("OWNER_ID deya nai. Telegram e bot ke ei code ta pathao:", flush=True)
        print(f"    {CLAIM_CODE}", flush=True)
        print("Pore OWNER_ID Environment Variable bosiye dile ar lagbe na.", flush=True)
    else:
        print("Owner set ache.", flush=True)

    print(f"Model: {current_model()}", flush=True)
    print(f"Workspace: {WORKSPACE}", flush=True)
    print("Bot cholche Render e.", flush=True)


def main():
    start_health_server()
    ensure_setup()
    while True:
        try:
            updates = PENDING_UPDATES[:]
            PENDING_UPDATES.clear()
            if not updates:
                updates = poll_updates(timeout=25)
            for update in updates:
                try:
                    handle_update(update)
                except Exception as e:
                    print(f"Update handle korte error: {e}")
        except KeyboardInterrupt:
            print("\nBot bondho holo.")
            return
        except Exception as e:
            detail = str(e)
            if "409" in detail:
                print("Same token e arekta bot cholche. Purono bot ta age bondho koro (Ctrl+C).")
                time.sleep(10)
            else:
                print(f"Polling error: {detail}")
                time.sleep(5)


if __name__ == "__main__":
    main()
