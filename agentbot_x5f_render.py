#!/usr/bin/env python3
"""
Agent Bot v2
- Owner: full power (code, command, python run, delete with approval)
- Public user: own workspace, code lekha, file, PDF, research link pora.
  Command run / delete parbe na, jate token/key churi na hoy.
- Boro code chat e na diye document hisebe pathay, line vangbe na.
- make_pdf tool diye PDF baniye document hisebe pathate pare.
"""
import os
import sys
import time
import json
import re
import html
import uuid
import socket
import shutil
import threading
import subprocess
import urllib.request
import urllib.parse
import urllib.error
import http.server
import socketserver
from datetime import datetime
from pathlib import Path

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
OWNER_ID = os.environ.get("OWNER_ID", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
PORT = int(os.environ.get("PORT", "10000"))
AUTO_APPROVE = os.environ.get("AUTO_APPROVE", "0") == "1"
PUBLIC_DAILY_TASKS = int(os.environ.get("PUBLIC_DAILY_TASKS", "20"))
BASE_WORKSPACE = Path(os.environ.get("AGENT_WORKSPACE", Path(__file__).parent / "workspace"))

SECRETS = [s for s in (BOT_TOKEN, GEMINI_API_KEY) if s]
histories = {}
history_lock = threading.Lock()
active_users = set()
active_lock = threading.Lock()
task_semaphore = threading.Semaphore(3)
public_task_times = {}
pending_approvals = {}
approval_lock = threading.Lock()
_last_gemini_call = 0.0
_gemini_lock = threading.Lock()


def log(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def redact(text):
    out = str(text)
    for secret in SECRETS:
        out = out.replace(secret, "[REDACTED]")
    return out


# ---------------- Health server (Render) ----------------
class HealthHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, format, *args):
        pass


class HealthServer(socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


def run_health_server():
    try:
        with HealthServer(("", PORT), HealthHandler) as httpd:
            log(f"Health server running on port {PORT}")
            httpd.serve_forever()
    except Exception as e:
        log(f"Health server error: {e}")


# ---------------- Telegram ----------------
def telegram_api(method, data, timeout=30):
    if not BOT_TOKEN:
        return None
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(data).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        log(f"Telegram API error ({method}): {e}")
        return None


def send_message(chat_id, text, markdown=False, reply_markup=None):
    data = {"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": True}
    if markdown:
        data["parse_mode"] = "Markdown"
    if reply_markup:
        data["reply_markup"] = reply_markup
    res = telegram_api("sendMessage", data)
    if markdown and (not res or not res.get("ok")):
        data.pop("parse_mode", None)
        res = telegram_api("sendMessage", data)
    return res


def edit_message(chat_id, message_id, text):
    return telegram_api(
        "editMessageText",
        {"chat_id": chat_id, "message_id": message_id, "text": text[:4000]},
    )


def send_document(chat_id, file_path, caption=""):
    path = Path(file_path)
    if not path.is_file():
        return None
    if path.stat().st_size > 45 * 1024 * 1024:
        send_message(chat_id, "ফাইলটা 45 MB-এর বেশি, Telegram-এ পাঠানো যাবে না।")
        return None
    boundary = "----AgentBot" + uuid.uuid4().hex
    chunks = []

    def field(name, value):
        chunks.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode("utf-8")
        )

    field("chat_id", str(chat_id))
    if caption:
        field("caption", caption[:1000])
    chunks.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="document"; '
        f'filename="{path.name}"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode()
    )
    chunks.append(path.read_bytes())
    chunks.append(f"\r\n--{boundary}--\r\n".encode())
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendDocument"
    try:
        req = urllib.request.Request(
            url,
            data=b"".join(chunks),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        log(f"Send document error: {e}")
        return None


def split_chunks(text, limit=4000):
    chunks, current = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) + 1 > limit:
            chunks.append(current)
            current = line
        else:
            current = current + "\n" + line if current else line
    if current:
        chunks.append(current)
    return chunks or [""]


# ---------------- Workspace ----------------
def workspace_for(user_id, is_owner):
    folder = BASE_WORKSPACE / ("owner" if is_owner else f"user_{user_id}")
    folder.mkdir(parents=True, exist_ok=True)
    if is_owner:
        # Purono version er file workspace er mule thakle owner folder e niye aso
        try:
            for source in (BASE_WORKSPACE, Path(__file__).parent):
                for old in source.iterdir():
                    if old.is_file() and old.name != Path(__file__).name \
                            and old.suffix.lower() in (".py", ".md", ".txt", ".pdf", ".html", ".js", ".css", ".json") \
                            and old.stat().st_size < 1000000 \
                            and not (folder / old.name).exists():
                        shutil.copy2(old, folder / old.name)
        except Exception as e:
            log(f"Purono file ana gelo na: {e}")
    return folder


def safe_path(workspace, rel):
    rel = str(rel or ".").strip().replace("\\", "/")
    if rel.startswith("/"):
        rel = rel.lstrip("/")
    target = (workspace / rel).resolve()
    root = workspace.resolve()
    if target != root and root not in target.parents:
        raise ValueError("Workspace er baire jawa jabe na.")
    return target


# ---------------- PDF ----------------
def _download_bengali_font(folder):
    font_path = folder / "NotoSansBengali-Regular.ttf"
    if font_path.is_file() and font_path.stat().st_size > 50000:
        return font_path
    urls = [
        "https://github.com/googlefonts/noto-fonts/raw/main/hinted/ttf/"
        "NotoSansBengali/NotoSansBengali-Regular.ttf",
        "https://github.com/notofonts/bengali/raw/main/fonts/NotoSansBengali/"
        "hinted/ttf/NotoSansBengali-Regular.ttf",
    ]
    for url in urls:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "AgentBot/2.0"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read()
            if len(data) > 50000:
                folder.mkdir(parents=True, exist_ok=True)
                font_path.write_bytes(data)
                return font_path
        except Exception as e:
            log(f"Bengali font download fail: {e}")
    return None


def _simple_pdf(path, title, content):
    """ReportLab na thakle ASCII text diye choto PDF banay."""
    lines = []
    for raw in (title + "\n\n" + content).split("\n"):
        raw = raw.encode("ascii", "replace").decode("ascii")
        while len(raw) > 95:
            lines.append(raw[:95])
            raw = raw[95:]
        lines.append(raw)
    pages = [lines[i:i + 45] for i in range(0, len(lines), 45)] or [[""]]
    objects = []
    page_ids = []
    next_id = 4
    content_ids = []
    for _ in pages:
        page_ids.append(next_id)
        content_ids.append(next_id + 1)
        next_id += 2
    kids = " ".join(f"{i} 0 R" for i in page_ids)
    objects.append((1, "<< /Type /Catalog /Pages 2 0 R >>"))
    objects.append((2, f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>"))
    objects.append((3, "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"))
    for page_id, content_id, page_lines in zip(page_ids, content_ids, pages):
        stream_lines = ["BT /F1 11 Tf 50 800 Td 15 TL"]
        for line in page_lines:
            esc = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            stream_lines.append(f"({esc}) Tj T*")
        stream_lines.append("ET")
        stream = "\n".join(stream_lines)
        objects.append(
            (page_id,
             f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
             f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>")
        )
        objects.append((content_id, f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream"))
    out = bytearray(b"%PDF-1.4\n")
    offsets = {}
    for obj_id, body in sorted(objects):
        offsets[obj_id] = len(out)
        out += f"{obj_id} 0 obj\n{body}\nendobj\n".encode("ascii", "replace")
    xref = len(out)
    max_id = max(offsets) + 1
    out += f"xref\n0 {max_id}\n0000000000 65535 f \n".encode()
    for i in range(1, max_id):
        out += f"{offsets.get(i, 0):010d} 00000 n \n".encode()
    out += f"trailer << /Size {max_id} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode()
    path.write_bytes(bytes(out))


def make_pdf_file(workspace, filename, title, content):
    if not filename.lower().endswith(".pdf"):
        filename += ".pdf"
    path = safe_path(workspace, filename)
    path.parent.mkdir(parents=True, exist_ok=True)
    content = str(content)[:80000]
    title = str(title or path.stem)[:200]
    has_bengali = bool(re.search(r"[\u0980-\u09FF]", title + content))
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle
        from reportlab.lib.units import mm
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        from reportlab.platypus import Paragraph, Preformatted, SimpleDocTemplate, Spacer

        font_name = "Helvetica"
        note = ""
        if has_bengali:
            font_path = _download_bengali_font(workspace / "fonts")
            if font_path:
                try:
                    pdfmetrics.registerFont(TTFont("NotoBengali", str(font_path)))
                    font_name = "NotoBengali"
                    note = "Bangla font use hoyeche, jukto okkhor majhe majhe ektu vanga dekhate pare."
                except Exception as e:
                    log(f"Bengali font register fail: {e}")
                    note = "Bangla font bosano jay nai, Bangla lekha PDF e thik nao dekhate pare."
        styles = {
            "title": ParagraphStyle("t", fontName=font_name, fontSize=18, leading=24, spaceAfter=10),
            "h": ParagraphStyle("h", fontName=font_name, fontSize=14, leading=19, spaceBefore=12, spaceAfter=6),
            "body": ParagraphStyle("b", fontName=font_name, fontSize=11, leading=16, spaceAfter=6),
            "code": ParagraphStyle("c", fontName="Courier", fontSize=9, leading=12, leftIndent=8, spaceAfter=6),
        }
        story = [Paragraph(html.escape(title), styles["title"])]
        in_code = False
        code_lines = []
        for raw in content.split("\n"):
            line = raw.rstrip()
            if line.strip().startswith("```"):
                if in_code:
                    story.append(Preformatted("\n".join(code_lines), styles["code"]))
                    code_lines = []
                in_code = not in_code
                continue
            if in_code:
                code_lines.append(line)
            elif line.startswith("#"):
                story.append(Paragraph(html.escape(line.lstrip("# ").strip()), styles["h"]))
            elif line.strip():
                text = html.escape(line)
                text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
                story.append(Paragraph(text, styles["body"]))
            else:
                story.append(Spacer(1, 3 * mm))
        if code_lines:
            story.append(Preformatted("\n".join(code_lines), styles["code"]))
        SimpleDocTemplate(
            str(path), pagesize=A4,
            leftMargin=18 * mm, rightMargin=18 * mm,
            topMargin=16 * mm, bottomMargin=16 * mm,
            title=title,
        ).build(story)
        return f"PDF banano hoyeche: {path.name} ({path.stat().st_size} bytes). {note}".strip()
    except ImportError:
        _simple_pdf(path, title, content)
        note = "ReportLab nai, simple PDF banano hoyeche."
        if has_bengali:
            note += " Bangla lekha ei PDF e asbe na, requirements e reportlab lagbe."
        return f"PDF banano hoyeche: {path.name} ({path.stat().st_size} bytes). {note}"


# ---------------- Tools ----------------
def clean_env(workspace):
    env = {k: v for k, v in os.environ.items()
           if k not in ("BOT_TOKEN", "GEMINI_API_KEY")}
    env["HOME"] = str(workspace)
    return env


BLOCKED_COMMAND_PARTS = (
    "printenv", "/proc/self/environ", "bot_token", "gemini_api_key",
    "rm -rf /", "mkfs", "shutdown", "reboot", ":(){",
)


def request_approval(ctx, title, detail):
    if AUTO_APPROVE:
        return True
    approval_id = uuid.uuid4().hex[:12]
    event = threading.Event()
    with approval_lock:
        pending_approvals[approval_id] = {"event": event, "approved": False}
    markup = {"inline_keyboard": [[
        {"text": "✅ Approve", "callback_data": f"approve:{approval_id}"},
        {"text": "❌ Reject", "callback_data": f"reject:{approval_id}"},
    ]]}
    send_message(ctx["chat_id"], f"⚠️ {title}\n\n{detail[:1500]}\n\nApprove করলে চলবে।",
                 reply_markup=markup)
    event.wait(timeout=240)
    with approval_lock:
        result = pending_approvals.pop(approval_id, {"approved": False})
    return bool(result.get("approved"))


def fetch_url_text(url):
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return "Error: thik moto http/https link dao."
    host = parsed.hostname.lower()
    if host in ("localhost",) or host.startswith("169.254.") or host.startswith("10.") \
            or host.startswith("192.168.") or host.startswith("127."):
        return "Error: ei link khola jabe na."
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 AgentBot/2.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read(400000).decode("utf-8", errors="ignore")
        text = re.sub(r"<script.*?</script>", " ", raw, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r"<style.*?</style>", " ", text, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", html.unescape(text)).strip()
        return text[:12000] or "Page e text pawa jay nai."
    except Exception as e:
        return f"Error: link khola gelo na: {e}"


def execute_tool(ctx, name, args):
    workspace = ctx["workspace"]
    is_owner = ctx["is_owner"]
    try:
        if name == "list_files":
            folder = safe_path(workspace, args.get("path", "."))
            if not folder.exists():
                return "Folder nai."
            lines = []
            for p in sorted(folder.rglob("*")):
                if len(lines) >= 100:
                    lines.append("... aro ache")
                    break
                rel = p.relative_to(workspace)
                lines.append(f"{rel}/" if p.is_dir() else f"{rel} ({p.stat().st_size} bytes)")
            return "\n".join(lines) or "Workspace khali."

        if name == "read_file":
            path = safe_path(workspace, args["path"])
            text = path.read_text(encoding="utf-8", errors="replace")
            lines = text.split("\n")
            start = max(1, int(args.get("start_line", 1)))
            end = int(args.get("end_line", 0)) or len(lines)
            chunk = "\n".join(lines[start - 1:end])
            return f"{path.name}: mot {len(lines)} line\n" + chunk[:12000]

        if name in ("write_file", "append_file"):
            content = str(args.get("content", ""))
            if len(content) > 15000:
                return "Error: ekbare 15000 character er beshi lekha jabe na. Tukra kore append koro."
            path = safe_path(workspace, args["path"])
            path.parent.mkdir(parents=True, exist_ok=True)
            if name == "write_file":
                path.write_text(content, encoding="utf-8")
            else:
                with path.open("a", encoding="utf-8") as f:
                    f.write(content)
            total = len(path.read_text(encoding="utf-8", errors="replace").split("\n"))
            return f"Lekha hoyeche: {path.relative_to(workspace)} (ekhon mot {total} line)"

        if name == "edit_file":
            path = safe_path(workspace, args["path"])
            text = path.read_text(encoding="utf-8")
            old, new = str(args["old_text"]), str(args["new_text"])
            count = text.count(old)
            if count == 0:
                return "Error: old_text file e pawa jay nai. Age read_file diye dekho."
            if count > 1:
                return f"Error: old_text {count} jaygay ache. Aro boro ongsho diye nirdisto koro."
            path.write_text(text.replace(old, new), encoding="utf-8")
            return f"Edit hoyeche: {path.relative_to(workspace)}"

        if name == "search_text":
            query = str(args["query"]).lower()
            hits = []
            for p in workspace.rglob("*"):
                if not p.is_file() or p.stat().st_size > 500000:
                    continue
                try:
                    for i, line in enumerate(p.read_text(encoding="utf-8", errors="ignore").split("\n"), 1):
                        if query in line.lower():
                            hits.append(f"{p.relative_to(workspace)}:{i}: {line.strip()[:160]}")
                            if len(hits) >= 40:
                                return "\n".join(hits)
                except Exception:
                    continue
            return "\n".join(hits) or "Kichu pawa jay nai."

        if name == "delete_file":
            if not is_owner:
                return "Error: public user file delete korte parbe na."
            path = safe_path(workspace, args["path"])
            if not request_approval(ctx, "ফাইল delete করতে চাইছে", str(path.relative_to(workspace))):
                return "Owner approve kore nai, delete holo na."
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
            return "Delete hoyeche."

        if name == "run_command":
            if not is_owner:
                return "Error: public user command chalate parbe na. Eta nirapottar jonno bondho."
            command = str(args["command"])
            low = command.lower()
            if any(part in low for part in BLOCKED_COMMAND_PARTS):
                return "Error: ei command chalano jabe na."
            if not request_approval(ctx, "Command চালাতে চাইছে", command):
                return "Owner approve kore nai, command chollo na."
            timeout = min(180, max(5, int(args.get("timeout", 60))))
            proc = subprocess.run(
                command, shell=True, cwd=workspace, env=clean_env(workspace),
                capture_output=True, text=True, timeout=timeout,
            )
            out = (proc.stdout + "\n" + proc.stderr).strip()
            return redact(f"Exit code: {proc.returncode}\n{out[:8000]}")

        if name == "run_python":
            if not is_owner:
                return "Error: public user code run korte parbe na. Code likhe file pathiye dite paro."
            code = str(args["code"])
            temp = workspace / "_run_temp.py"
            temp.write_text(code, encoding="utf-8")
            try:
                proc = subprocess.run(
                    [sys.executable, str(temp)], cwd=workspace, env=clean_env(workspace),
                    capture_output=True, text=True, timeout=60,
                )
                out = (proc.stdout + "\n" + proc.stderr).strip()
                return redact(f"Exit code: {proc.returncode}\n{out[:8000]}")
            finally:
                temp.unlink(missing_ok=True)

        if name == "fetch_url":
            return fetch_url_text(str(args["url"]))

        if name == "make_pdf":
            return make_pdf_file(
                workspace, str(args["filename"]),
                str(args.get("title", "")), str(args["content"]),
            )

        if name == "send_file":
            path = safe_path(workspace, args["path"])
            if not path.is_file():
                return "Error: file nai. Age list_files diye dekho."
            res = send_document(ctx["chat_id"], path, str(args.get("caption", ""))[:1000])
            if res and res.get("ok"):
                return f"File document hisebe pathano hoyeche: {path.name}"
            return "Error: file pathano gelo na."

        return f"Error: ajana tool {name}"
    except subprocess.TimeoutExpired:
        return "Error: somoy sesh, kaj ta theme geche."
    except Exception as e:
        return f"Error: {e}"


def tool_declarations(is_owner):
    def decl(name, desc, props, required):
        return {"name": name, "description": desc,
                "parameters": {"type": "OBJECT", "properties": props, "required": required}}

    s = {"type": "STRING"}
    i = {"type": "INTEGER"}
    tools = [
        decl("list_files", "Workspace er file list dekho", {"path": s}, []),
        decl("read_file", "File poro", {"path": s, "start_line": i, "end_line": i}, ["path"]),
        decl("write_file", "Notun file lekho ba purono muche lekho, max 15000 character",
             {"path": s, "content": s}, ["path", "content"]),
        decl("append_file", "File er seshe jog koro, max 15000 character",
             {"path": s, "content": s}, ["path", "content"]),
        decl("edit_file", "File er nirdisto ongsho bodlao",
             {"path": s, "old_text": s, "new_text": s}, ["path", "old_text", "new_text"]),
        decl("search_text", "Sob file e lekha khujo", {"query": s}, ["query"]),
        decl("fetch_url", "Link khule text poro", {"url": s}, ["url"]),
        decl("make_pdf", "Text theke PDF file banao",
             {"filename": s, "title": s, "content": s}, ["filename", "title", "content"]),
        decl("send_file", "Workspace er file user ke document hisebe pathao. "
             "Boro code ba PDF hole obosshoi eta use koro, chat e code block dio na",
             {"path": s, "caption": s}, ["path"]),
    ]
    if is_owner:
        tools += [
            decl("delete_file", "File delete koro, owner approval lagbe", {"path": s}, ["path"]),
            decl("run_command", "Shell command chalao, owner approval lagbe",
                 {"command": s, "timeout": i}, ["command"]),
            decl("run_python", "Python code chaliye test koro", {"code": s}, ["code"]),
        ]
    return [{"functionDeclarations": tools}]


SYSTEM_PROMPT = """Tumi ekta Telegram coding agent. User ja bole, mon diye shono ar sei onujayi kaj koro.

LANGUAGE:
- User Bangla ba Banglish, jekono vabe likhuk, uttor SOB SOMOY Bangla script e dao.
- Banglish e uttor debe na. User English bujhe na.
- Shudhu code, file er nam, command ar technical word English e thakbe.
- User nije English e uttor chaile tokhon English e dao.
- Sohoj kore bolo, user beginner.

KAJER NIYOM:
1. User code, bot, script, file, PDF banate bolle shudhu bornona dio na. Tool diye sotti sotti file banao.
2. Boro kaj hole age plan.md file e choto plan lekho, tarpor ekta ekta kore koro.
3. File 15000 character er beshi hole prothom ongsho write_file, baki append_file diye tukra tukra lekho.
4. Code lekhar por test koro. Owner hole run_python ba run_command diye py_compile chalao. Error ele nije thik kore abar test koro.
5. Boro code (120 line er beshi) ba PDF chat e code block e pathabe na, line venge jay. send_file tool diye document hisebe pathao.
6. User PDF chaile make_pdf tool diye PDF banao, tarpor send_file diye pathao.
7. User er kotha bujhte na parle choto kore jiggesh koro. Kintu choto bisoye assumption niye kaj shuru kore dao, bar bar proshno koro na.
8. Kaj sesh na hole success bolo na. Ja test korecho shudhu setai bolo. Fail hole porishkar bolo kothay atkecho.
9. Sesh uttore bolo: ki banale, file er nam, test e ki holo, user ekhon ki korbe. Choto kore bolo.
10. Token, API key, password kokhono chaibe na, code eo likhbe na. Env variable use korte bolo.
11. Workspace er baire jete chaibe na. Path sob somoy relative rakho.
12. Link dile fetch_url diye pore nao. Na pore baniye bolo na.
13. User jodi ager kaj continue korte bole, age list_files ar plan.md pore nao, tarpor sekhan theke shuru koro.
14. User 'code ta', 'file ta', 'oita' bolle proshno korar age list_files diye workspace khujo. Ekta matro code file thakle setai dhore niye kaj koro. Kichui na pele tokhon jiggesh koro.
"""


def system_prompt_for(is_owner):
    if is_owner:
        role = (
            "\nROLE: Ei user bot er OWNER. Tar sob kotha shono. Command run, python run, "
            "delete korte paro, kintu command ar delete e approval button asbe, seta savabik."
        )
    else:
        role = (
            "\nROLE: Ei user public user. Tar nijer alada workspace ache. Code lekha, file, "
            "PDF, link pora sob korte paro. Kintu command run, python run, delete korte parbe na, "
            "nirapottar jonno code diye bondho kora ache. User chaile sohoj kore bujhiye bolo, "
            "code file document hisebe pathiye dao jate se nije chalate pare."
        )
    return SYSTEM_PROMPT + role


# ---------------- Gemini ----------------
def call_gemini(contents, system_prompt, tools):
    global _last_gemini_call
    if not GEMINI_API_KEY:
        return None, "GEMINI_API_KEY bosano hoy nai."
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    )
    payload = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": contents,
        "tools": tools,
    }
    data = json.dumps(payload).encode("utf-8")
    delay = 5
    for attempt in range(5):
        with _gemini_lock:
            wait = 3 - (time.time() - _last_gemini_call)
            if wait > 0:
                time.sleep(wait)
            _last_gemini_call = time.time()
        try:
            req = urllib.request.Request(
                url, data=data, headers={"Content-Type": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=120) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            candidates = body.get("candidates", [])
            if candidates and candidates[0].get("content"):
                return candidates[0]["content"], ""
            return None, "Gemini khali uttor dilo."
        except urllib.error.HTTPError as e:
            err = e.read().decode("utf-8", errors="ignore")[:400]
            log(f"Gemini HTTPError {e.code}: {err}")
            if e.code in (429, 500, 502, 503):
                time.sleep(delay)
                delay *= 2
            else:
                return None, f"Gemini error {e.code}: {err}"
        except Exception as e:
            log(f"Gemini error: {e}")
            time.sleep(delay)
            delay *= 2
    return None, "Gemini onekbar try koreo uttor dilo na. Limit sesh hote pare."


def run_agent(ctx, user_text, status_msg_id):
    chat_id = ctx["chat_id"]
    max_steps = 25 if ctx["is_owner"] else 12
    with history_lock:
        history = list(histories.get(chat_id, []))
    contents = history + [{"role": "user", "parts": [{"text": user_text}]}]
    tools = tool_declarations(ctx["is_owner"])
    system_prompt = system_prompt_for(ctx["is_owner"])
    final_text = ""
    for step in range(1, max_steps + 1):
        edit_message(chat_id, status_msg_id, f"⏳ কাজ করছি... ধাপ {step}/{max_steps}")
        content, error = call_gemini(contents, system_prompt, tools)
        if content is None:
            final_text = error
            break
        contents.append(content)
        parts = content.get("parts", [])
        calls = [p["functionCall"] for p in parts if "functionCall" in p]
        if not calls:
            final_text = "".join(p.get("text", "") for p in parts).strip()
            break
        response_parts = []
        for call in calls:
            name = call.get("name", "")
            args = call.get("args", {}) or {}
            edit_message(chat_id, status_msg_id,
                         f"⏳ ধাপ {step}/{max_steps}: {name} চলছে...")
            result = execute_tool(ctx, name, args)
            log(f"Tool {name} -> {str(result)[:120]}")
            func_response = {"name": name, "response": {"result": redact(result)[:10000]}}
            if call.get("id"):
                func_response["id"] = call["id"]
            response_parts.append({"functionResponse": func_response})
        contents.append({"role": "user", "parts": response_parts})
    else:
        final_text = (
            f"{max_steps} ধাপ শেষ হয়ে গেল, কাজ পুরোপুরি শেষ হয়নি। "
            "'continue' লিখলে যেখানে থেমেছি সেখান থেকে আবার শুরু করব।"
        )
    if not final_text:
        final_text = "উত্তর বানাতে পারলাম না। আবার try করো।"
    with history_lock:
        old = histories.get(chat_id, [])
        old = old + [
            {"role": "user", "parts": [{"text": user_text[:2000]}]},
            {"role": "model", "parts": [{"text": final_text[:2000]}]},
        ]
        histories[chat_id] = old[-20:]
    return final_text


# ---------------- Message handling ----------------
def public_limit_ok(user_id):
    now = time.time()
    times = [t for t in public_task_times.get(user_id, []) if now - t < 86400]
    if len(times) >= PUBLIC_DAILY_TASKS:
        public_task_times[user_id] = times
        return False
    times.append(now)
    public_task_times[user_id] = times
    return True


def handle_message(msg):
    chat_id = msg["chat"]["id"]
    user = msg.get("from", {})
    user_id = str(user.get("id", ""))
    text = (msg.get("text") or "").strip()
    if not text:
        return
    is_owner = bool(OWNER_ID) and user_id == OWNER_ID
    workspace = workspace_for(user_id, is_owner)
    ctx = {"chat_id": chat_id, "user_id": user_id,
           "is_owner": is_owner, "workspace": workspace}

    if text == "/start" or text == "/help":
        if is_owner:
            send_message(chat_id,
                         "🤖 Agent Bot v2\n\nতুমি OWNER, সব ক্ষমতা আছে।\n"
                         "Code লেখা, command run, PDF বানানো, ফাইল document হিসেবে পাঠানো, সব হবে।\n\n"
                         "/files : ফাইলের list\n/get <file> : ফাইল নাও\n"
                         "/reset : কথা ভুলে যাও\n/whoami : তোমার id আর role")
        else:
            send_message(chat_id,
                         "🤖 Agent Bot\n\nআমি code লিখতে পারি, ফাইল আর PDF বানিয়ে document হিসেবে দিতে পারি।\n"
                         "যা বানাতে চাও বলো, যেমন: একটা calculator.py বানাও\n\n"
                         "/files : তোমার ফাইলের list\n/get <file> : ফাইল নাও\n/reset : কথা ভুলে যাও")
        return
    if text == "/whoami":
        send_message(chat_id, f"তোমার ID: {user_id}\nRole: {'OWNER' if is_owner else 'Public user'}")
        return
    if text == "/reset":
        with history_lock:
            histories.pop(chat_id, None)
        send_message(chat_id, "ঠিক আছে, আগের কথা ভুলে গেলাম।")
        return
    if text == "/files":
        send_message(chat_id, execute_tool(ctx, "list_files", {})[:4000])
        return
    if text.startswith("/get "):
        name = text[5:].strip()
        try:
            path = safe_path(workspace, name)
        except Exception as e:
            send_message(chat_id, str(e))
            return
        if path.is_file():
            send_document(chat_id, path, path.name)
        else:
            send_message(chat_id, "এই নামে ফাইল নেই। /files দিয়ে দেখো।")
        return
    if text.startswith("/"):
        return

    if not is_owner and not public_limit_ok(user_id):
        send_message(chat_id,
                     f"আজকের {PUBLIC_DAILY_TASKS}টা কাজের limit শেষ। কাল আবার try করো।")
        return

    with active_lock:
        if user_id in active_users:
            send_message(chat_id, "তোমার আগের কাজ এখনো চলছে। শেষ হলে আবার বলো।")
            return
        active_users.add(user_id)
    try:
        with task_semaphore:
            init = send_message(chat_id, "⏳ কাজ শুরু করছি...")
            if not init or not init.get("ok"):
                return
            status_id = init["result"]["message_id"]
            try:
                answer = run_agent(ctx, text, status_id)
            except Exception as e:
                log(f"Agent error: {e}")
                answer = f"কাজের মাঝে error হলো: {e}"
            telegram_api("deleteMessage", {"chat_id": chat_id, "message_id": status_id})
            for chunk in split_chunks(redact(answer)):
                send_message(chat_id, chunk, markdown=True)
    finally:
        with active_lock:
            active_users.discard(user_id)


def handle_callback(callback):
    data = callback.get("data", "")
    telegram_api("answerCallbackQuery", {"callback_query_id": callback["id"]})
    if ":" not in data:
        return
    action, approval_id = data.split(":", 1)
    with approval_lock:
        pending = pending_approvals.get(approval_id)
    if not pending:
        return
    pending["approved"] = action == "approve"
    pending["event"].set()
    msg = callback.get("message", {})
    if msg:
        edit_message(msg["chat"]["id"], msg["message_id"],
                     "✅ Approve হয়েছে, চলছে..." if action == "approve"
                     else "❌ Reject হয়েছে।")


def polling():
    offset = 0
    log("Agent bot v2 polling started...")
    log(f"Owner ID set: {bool(OWNER_ID)}, model: {GEMINI_MODEL}")
    while True:
        try:
            data = telegram_api("getUpdates", {"offset": offset, "timeout": 30}, timeout=45)
            if not data or not data.get("ok"):
                time.sleep(3)
                continue
            for update in data.get("result", []):
                offset = update["update_id"] + 1
                if "callback_query" in update:
                    handle_callback(update["callback_query"])
                elif "message" in update:
                    threading.Thread(
                        target=handle_message, args=(update["message"],), daemon=True
                    ).start()
        except Exception as e:
            log(f"Polling error: {e}")
            time.sleep(5)


if __name__ == "__main__":
    threading.Thread(target=run_health_server, daemon=True).start()
    if not BOT_TOKEN:
        log("BOT_TOKEN bosano hoy nai.")
        while True:
            time.sleep(60)
    if not GEMINI_API_KEY:
        log("GEMINI_API_KEY bosano hoy nai.")
    if not OWNER_ID:
        log("OWNER_ID bosano hoy nai. Sobai public user hobe, command keu chalate parbe na.")
    BASE_WORKSPACE.mkdir(parents=True, exist_ok=True)
    polling()
