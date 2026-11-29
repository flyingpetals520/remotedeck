# -*- coding: utf-8 -*-
"""RemoteDeck — 本地论文/GPU/文件控制台（Flask，直接读写文件，不调用 agent/模型）。

启动:
    python app.py
默认监听 config.json 里的 host/port（默认 0.0.0.0:8787）。
首次启动会生成 config.json（含随机访问 token）。
"""
import argparse
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import psutil

try:
    from winpty import PtyProcess
except Exception:
    PtyProcess = None
from flask import (Flask, jsonify, make_response, redirect, render_template,
                   request, send_file, url_for)

BASE = Path(__file__).resolve().parent
CONFIG_PATH = BASE / "config.json"
LAST_PDF_FILE = BASE / "last_pdf.json"
WORKSPACE_STATE_FILE = BASE / "workspace_state.json"
DEFAULT_PAPER = BASE / "example_paper"
DEFAULT_MAIN = "main.tex"
DEFAULT_PDF = "main.pdf"
HOME = Path.home()

TEXT_EXT = {".tex", ".bib", ".md", ".txt", ".py", ".json", ".yaml", ".yml",
            ".log", ".csv", ".sty", ".cls", ".cfg", ".toml", ".ini",
            ".js", ".ts", ".tsx", ".jsx", ".html", ".css", ".scss",
            ".sh", ".bat", ".ps1", ".c", ".h", ".cpp", ".hpp", ".java",
            ".go", ".rs", ".xml", ".conf", ".gitignore", ".gitattributes"}
READ_EXT = TEXT_EXT | {".pdf"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".jfif", ".gif", ".webp", ".bmp", ".svg", ".ico", ".avif"}
IMAGE_MIME = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".jfif": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
    ".svg": "image/svg+xml", ".ico": "image/x-icon", ".avif": "image/avif",
}
MAX_EDIT_BYTES = 2 * 1024 * 1024
MAX_PDF_BYTES = 80 * 1024 * 1024
MAX_IMAGE_BYTES = 80 * 1024 * 1024

DENY_PARTS = {
    "appdata", "windows", "program files", "program files (x86)", "programdata",
    "$recycle.bin", "system volume information", "recovery", "perflogs",
    ".ssh", ".aws", ".gnupg", ".lark-channel", ".claude", ".git",
    "node_modules", "__pycache__", ".venv", "venv", "site-packages",
    ".cache", ".npm", ".conda", "conda-meta",
}
DENY_FILE_PREFIX = ("secrets", "credentials", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519")
DENY_FILE_SUFFIX = {".key", ".pem", ".p12", ".pfx", ".kdbx", ".env"}

app = Flask(__name__, template_folder=str(BASE / "templates"))
app.config["SECRET_KEY"] = secrets.token_hex(32)
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.jinja_env.auto_reload = True
app.config["MAX_CONTENT_LENGTH"] = 12 * 1024 * 1024

def send_file_compat(path, mimetype=None, as_attachment=False, filename=None, conditional=False):
    kwargs = dict(mimetype=mimetype, as_attachment=as_attachment, conditional=conditional)
    try:
        return send_file(str(path), download_name=filename, max_age=0, **kwargs)
    except TypeError:
        return send_file(str(path), attachment_filename=filename, cache_timeout=0, **kwargs)


cfg = {}
PAPER_DIR = DEFAULT_PAPER
MAIN_TEX = DEFAULT_MAIN
PDF_NAME = DEFAULT_PDF
BUILD_LOCK = threading.Lock()


def load_config():
    global cfg, PAPER_DIR, MAIN_TEX, PDF_NAME
    default = {
        "token": secrets.token_urlsafe(24),
        "paper_dir": str(DEFAULT_PAPER),
        "main_tex": DEFAULT_MAIN,
        "pdf": DEFAULT_PDF,
        "host": "127.0.0.1",
        "port": 8787,
        "favorites": [
            {"name": "Example paper", "path": str(DEFAULT_PAPER)},
            {"name": "Home", "path": str(HOME)},
        ],
    }
    if CONFIG_PATH.is_file():
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            cfg = {}
    else:
        cfg = default
    changed = False
    for k, v in default.items():
        if k not in cfg:
            cfg[k] = v
            changed = True
    if "favorites" not in cfg:
        cfg["favorites"] = []
        changed = True
    favs = cfg["favorites"]
    if changed or not CONFIG_PATH.is_file():
        CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    PAPER_DIR = Path(cfg["paper_dir"]).resolve()
    MAIN_TEX = cfg["main_tex"]
    PDF_NAME = cfg["pdf"]


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def token_ok(token=None):
    token = token or request.cookies.get("h5_token") or request.args.get("token") or request.headers.get("X-Token")
    return bool(token) and hmac.compare_digest(str(token), str(cfg.get("token")))


def auth_required(fn):
    def wrapper(*a, **kw):
        if not token_ok():
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        return fn(*a, **kw)
    wrapper.__name__ = fn.__name__
    return wrapper


def is_denied(p: Path) -> bool:
    try:
        p = p.resolve()
    except Exception:
        return True
    parts = [x.lower() for x in p.parts]
    if any(x in DENY_PARTS for x in parts):
        return True
    n = p.name.lower()
    if n.startswith(DENY_FILE_PREFIX):
        return True
    if any(n.endswith(s) for s in DENY_FILE_SUFFIX):
        return True
    return False


def in_write_root(p: Path) -> bool:
    try:
        p = p.resolve()
    except Exception:
        return False
    drive = p.drive.upper()
    if drive in ("D:", "E:"):
        return True
    if p == HOME or HOME in p.parents:
        return True
    # The repository (including example_paper) should always be editable.
    if p == BASE or BASE in p.parents:
        return True
    # The configured paper directory is writable even on drives outside D:/E:.
    try:
        if p == PAPER_DIR or PAPER_DIR in p.parents:
            return True
    except NameError:
        pass
    for extra in cfg.get("write_dirs", []):
        try:
            root = Path(extra).expanduser().resolve()
            if p == root or root in p.parents:
                return True
        except Exception:
            continue
    return False


def safe_path(raw: str) -> Path:
    raw = (raw or "").strip()
    if not raw:
        p = PAPER_DIR
    else:
        if re.match(r"^[A-Za-z]:$", raw):
            raw = raw + "/"
        q = Path(raw)
        if not q.is_absolute():
            q = PAPER_DIR / raw
        p = q.resolve()
    if is_denied(p):
        raise ValueError("path is blocked")
    return p


TERM_SESSIONS = {}
TERM_LOCK = threading.Lock()
TERM_MAX_SESSIONS = 8
TERM_CWD = str(HOME)


def term_shell_specs():
    specs = []
    system_root = os.environ.get("SystemRoot", "")
    cmd = shutil.which("cmd.exe")
    if not cmd and system_root:
        cmd = str(Path(system_root) / "System32" / "cmd.exe")
    if cmd and Path(cmd).is_file():
        specs.append({"id": "cmd", "name": "CMD", "argv": [cmd, "/Q"]})
    enable_windows_powershell = os.environ.get("H5_TERM_POWERSHELL", "1").lower() not in ("0", "false", "no")
    ps = shutil.which("powershell.exe")
    if not ps and system_root:
        ps = str(Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")
    if enable_windows_powershell and ps and Path(ps).is_file():
        specs.append({"id": "powershell", "name": "PowerShell", "argv": [ps, "-NoLogo"]})
    pwsh = shutil.which("pwsh.exe") or shutil.which("pwsh")
    if pwsh:
        specs.append({"id": "pwsh", "name": "PowerShell 7", "argv": [pwsh, "-NoLogo"]})
    bash = shutil.which("bash.exe") or shutil.which("bash")
    if bash and "system32" not in bash.lower():
        specs.append({"id": "bash", "name": "Bash", "argv": [bash, "-i"]})
    return specs


TERM_SHELLS = {x["id"]: x for x in term_shell_specs()}


class TermSession:
    def __init__(self, shell_id):
        spec = TERM_SHELLS[shell_id]
        self.id = secrets.token_hex(8)
        self.shell_id = shell_id
        self.name = spec["name"]
        self.proc = PtyProcess.spawn(spec["argv"], cwd=TERM_CWD, dimensions=(30, 120))
        self.text = ""
        self.lock = threading.Lock()
        self.alive = True
        self.last_access = time.time()
        threading.Thread(target=self._read_loop, daemon=True).start()
        threading.Thread(target=self._init_shell, daemon=True).start()

    def _read_loop(self):
        while True:
            try:
                chunk = self.proc.read(8192)
            except Exception:
                break
            if not chunk:
                break
            if isinstance(chunk, bytes):
                chunk = chunk.decode("utf-8", errors="replace")
            with self.lock:
                self.text += chunk
        self.alive = False

    def _init_shell(self):
        try:
            time.sleep(0.15)
            if self.shell_id == "cmd":
                self.write("chcp 65001>nul\r\n")
                time.sleep(0.2)
                self.write("cls\r\n")
            elif self.shell_id in ("powershell", "pwsh"):
                self.write("$OutputEncoding = [Console]::OutputEncoding = [System.Text.Encoding]::UTF8\r\n")
                time.sleep(0.2)
                self.write("Clear-Host\r\n")
            elif self.shell_id == "bash":
                self.write("export LANG=C.UTF-8 LC_ALL=C.UTF-8\r\n")
                time.sleep(0.15)
                self.write("clear\r\n")
        except Exception:
            pass

    def write(self, data):
        self.last_access = time.time()
        if not self.alive:
            return
        try:
            self.proc.write(data)
        except Exception:
            self.alive = False

    def read_since(self, offset):
        self.last_access = time.time()
        try:
            offset = max(0, int(offset))
        except Exception:
            offset = 0
        with self.lock:
            text = self.text
            if offset > len(text):
                offset = len(text)
            out = text[offset:]
            if len(out) > 400000:
                out = out[:400000]
            return out, offset + len(out), self.alive

    def resize(self, cols, rows):
        self.last_access = time.time()
        try:
            self.proc.setwinsize(int(rows), int(cols))
        except Exception:
            pass

    def stop(self):
        self.alive = False
        try:
            self.proc.terminate()
        except Exception:
            pass
        try:
            self.proc.close()
        except Exception:
            pass


def cleanup_term_sessions():
    now = time.time()
    with TERM_LOCK:
        for sid, sess in list(TERM_SESSIONS.items()):
            idle = now - sess.last_access
            if idle > 7200 or (not sess.alive and idle > 300):
                sess.stop()
                TERM_SESSIONS.pop(sid, None)


def can_edit(p: Path) -> bool:
    return (p.suffix.lower() in TEXT_EXT and p.is_file() and not is_denied(p)
            and in_write_root(p) and p.stat().st_size <= MAX_EDIT_BYTES)


def can_write_file(p: Path) -> bool:
    return (p.suffix.lower() in TEXT_EXT and not is_denied(p)
            and in_write_root(p) and (not p.exists() or p.is_file()))


def can_read_file(p: Path) -> bool:
    if not p.is_file() or is_denied(p):
        return False
    suf = p.suffix.lower()
    if suf not in READ_EXT:
        return False
    if suf == ".pdf":
        return p.stat().st_size <= MAX_PDF_BYTES
    return p.stat().st_size <= MAX_EDIT_BYTES


def run(cmd, cwd=None, timeout=60):
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=timeout)


def gpu_data():
    try:
        out = run(["nvidia-smi", "--query-gpu=index,uuid,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw",
                   "--format=csv,noheader,nounits"]).stdout
    except Exception:
        out = ""
    gpus = []
    for line in out.splitlines():
        parts = [x.strip() for x in line.split(",")]
        if len(parts) < 8:
            continue
        idx, uuid, name, util, used, total, temp, power = parts[:8]
        gpus.append({"index": idx, "uuid": uuid, "name": name, "util": util,
                     "mem_used": used, "mem_total": total, "temp": temp, "power": power})
    try:
        apps_out = run(["nvidia-smi", "--query-compute-apps=gpu_uuid,pid,process_name,used_gpu_memory",
                        "--format=csv,noheader,nounits"]).stdout
    except Exception:
        apps_out = ""
    apps = []
    for line in apps_out.splitlines():
        parts = [x.strip() for x in line.split(",")]
        if len(parts) < 4:
            continue
        uuid, pid, pname, mem = parts[:4]
        cmd, cwd = "", ""
        try:
            proc = psutil.Process(int(pid))
            cmd = " ".join(proc.cmdline())[:240]
            try:
                cwd = proc.cwd()
            except Exception:
                pass
        except Exception:
            pass
        apps.append({"gpu_uuid": uuid, "pid": pid, "name": pname, "mem": mem, "cmd": cmd, "cwd": cwd})
    for a in apps:
        a["gpu"] = next((g["index"] for g in gpus if g["uuid"] == a["gpu_uuid"]), "?")
    jobs = []
    jobs_dir = Path(cfg.get("bgjobs_dir") or (BASE / "bgjobs"))
    if jobs_dir.is_dir():
        for d in jobs_dir.iterdir():
            st = d / "status.json"
            if not st.is_file():
                continue
            try:
                data = json.loads(st.read_text(encoding="utf-8"))
            except Exception:
                continue
            if data.get("state") in ("running", "failed", "exited-unknown"):
                jobs.append({k: data.get(k) for k in ("id", "name", "state", "pid", "started_at", "exit_code")})
    jobs.sort(key=lambda x: x.get("started_at") or "", reverse=True)
    vm = psutil.virtual_memory()
    system = {
        "cpu_percent": psutil.cpu_percent(interval=0.1),
        "cpu_count": psutil.cpu_count(logical=True),
        "memory_percent": vm.percent,
        "memory_used_mb": round(vm.used / 1048576, 1),
        "memory_total_mb": round(vm.total / 1048576, 1),
    }
    return {"time": now(), "system": system, "gpus": gpus, "apps": apps, "jobs": jobs[:20]}


def list_tree(path: Path):
    if not path.is_dir():
        raise ValueError("not a directory")
    if is_denied(path):
        raise ValueError("path is blocked")
    entries = []
    scan_truncated = False
    try:
        it = os.scandir(str(path))
    except OSError as e:
        raise ValueError(f"cannot list: {e}")
    with it:
        for entry in it:
            if len(entries) >= 5000:
                scan_truncated = True
                break
            name = entry.name
            p = Path(entry.path)
            if is_denied(p):
                continue
            try:
                if entry.is_symlink():
                    continue
                st = entry.stat(follow_symlinks=False)
                if entry.is_dir(follow_symlinks=False):
                    entries.append({"kind": "dir", "name": name, "path": str(p),
                                    "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%m-%d %H:%M"),
                                    "writable": in_write_root(p)})
                elif entry.is_file(follow_symlinks=False):
                    suf = p.suffix.lower()
                    if suf == ".pdf":
                        limit = MAX_PDF_BYTES
                    elif suf in IMAGE_EXT:
                        limit = MAX_IMAGE_BYTES
                    else:
                        limit = MAX_EDIT_BYTES
                    too_large = st.st_size > limit
                    supported = suf in READ_EXT or suf in IMAGE_EXT
                    readable = supported and not too_large
                    reason = None if readable else ("too_large" if supported else "unsupported")
                    entries.append({"kind": "file", "name": name, "path": str(p),
                                    "size": st.st_size, "ext": suf,
                                    "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%m-%d %H:%M"),
                                    "readable": readable, "reason": reason,
                                    "editable": can_edit(p) if suf in TEXT_EXT else False,
                                    "pdf": suf == ".pdf", "image": suf in IMAGE_EXT})
            except OSError:
                continue
    entries.sort(key=lambda x: (0 if x["kind"] == "dir" else 1, x["name"].lower()))
    truncated = scan_truncated or len(entries) > 2000
    return {"path": str(path), "parent": str(path.parent) if path.parent != path else None,
            "entries": entries[:2000], "truncated": truncated}


def paper_status():
    tex = PAPER_DIR / MAIN_TEX
    pdf = PAPER_DIR / PDF_NAME
    def info(p):
        if not p.is_file():
            return None
        return {"path": str(p), "mtime": datetime.fromtimestamp(p.stat().st_mtime).strftime("%m-%d %H:%M"),
                "size": p.stat().st_size}
    return {"dir": str(PAPER_DIR), "main": MAIN_TEX, "tex": info(tex), "pdf": info(pdf)}


def build_pdf(path: Path = None):
    tex = (path or (PAPER_DIR / MAIN_TEX)).resolve()
    if not tex.is_file():
        return {"ok": False, "error": f"missing {tex}"}
    if tex.suffix.lower() != ".tex":
        return {"ok": False, "error": "not a .tex file"}
    if not in_write_root(tex) or is_denied(tex):
        return {"ok": False, "error": "not writable/allowed"}
    workdir = tex.parent
    exe = shutil.which("pdflatex")
    if not exe or not Path(exe).is_file():
        return {"ok": False, "error": "pdflatex not found in PATH (install TeX Live/MiKTeX and add its bin directory to PATH)"}
    log_path = workdir / ("_h5_build_" + tex.stem + ".log")
    with BUILD_LOCK:
        last = None
        for _ in range(2):
            try:
                last = run([exe, "-interaction=nonstopmode", "-halt-on-error", "-synctex=1", tex.name], cwd=workdir, timeout=300)
            except Exception as e:
                return {"ok": False, "error": f"pdflatex failed: {e}"}
            log_path.write_text((last.stdout or "") + "\n" + (last.stderr or ""), encoding="utf-8", errors="replace")
            if last.returncode != 0:
                break
    text = log_path.read_text(encoding="utf-8", errors="replace")
    errors = [ln for ln in text.splitlines() if ln.startswith("! ")]
    undef = len(re.findall(r"undefined", text, flags=re.I))
    pdf = tex.with_suffix(".pdf")
    ok = bool(last and last.returncode == 0)
    pdf_ok = pdf.is_file()
    pdf_mtime = datetime.fromtimestamp(pdf.stat().st_mtime).strftime("%m-%d %H:%M") if pdf_ok else None
    if ok and pdf_ok:
        try:
            LAST_PDF_FILE.write_text(json.dumps({"path": str(pdf), "mtime": pdf_mtime}, ensure_ascii=False),
                                     encoding="utf-8")
        except OSError:
            pass
    return {"ok": ok, "errors": errors[:10], "undefined": undef,
            "log": str(log_path), "pdf": str(pdf) if pdf_ok else None,
            "pdf_mtime": pdf_mtime}


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        if token_ok(request.form.get("token")):
            resp = make_response(redirect(url_for("index")))
            resp.set_cookie("h5_token", cfg["token"], httponly=True, samesite="Lax", max_age=30 * 86400)
            return resp
        error = "token 不正确"
    return render_template("login.html", error=error)


@app.route("/")
def index():
    if not token_ok():
        return redirect(url_for("login"))
    resp = make_response(render_template("index.html"))
    if request.args.get("token"):
        resp.set_cookie("h5_token", cfg["token"], httponly=True, samesite="Lax", max_age=30 * 86400)
    return resp


@app.route("/api/roots")
@auth_required
def api_roots():
    drives = []
    for letter in ("C:", "D:", "E:"):
        p = Path(letter + "/")
        if p.exists():
            drives.append({"name": letter, "path": str(p)})
    return jsonify({"ok": True, "data": {"drives": drives, "favorites": cfg.get("favorites", [])}})


@app.route("/api/favorites/add", methods=["POST"])
@auth_required
def api_favorites_add():
    body = request.get_json(silent=True) or {}
    try:
        p = safe_path(body.get("path", ""))
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    if p.is_file():
        p = p.parent
    if not p.is_dir() or is_denied(p):
        return jsonify({"ok": False, "error": "not a directory"}), 400
    path = str(p)
    favs = cfg.setdefault("favorites", [])
    def norm_fav(x):
        return str(x or "").replace("\\", "/").lower()
    if not any(norm_fav(f.get("path")) == norm_fav(path) for f in favs):
        name = str(body.get("name") or "").strip()[:80] or (p.name or path)
        favs.append({"name": name, "path": path})
        CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return jsonify({"ok": True, "data": {"favorites": favs}})


def _norm_fav_path(x):
    return str(x or "").replace("\\", "/").rstrip("/").lower()


@app.route("/api/favorites/update", methods=["POST"])
@auth_required
def api_favorites_update():
    body = request.get_json(silent=True) or {}
    old = _norm_fav_path(body.get("path"))
    raw_new = body.get("new_path") or body.get("path") or ""
    try:
        p = safe_path(raw_new)
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    if p.is_file():
        p = p.parent
    if not p.is_dir() or is_denied(p):
        return jsonify({"ok": False, "error": "not a directory"}), 400
    favs = cfg.setdefault("favorites", [])
    idx = next((i for i, f in enumerate(favs) if _norm_fav_path(f.get("path")) == old), None)
    if idx is None:
        return jsonify({"ok": False, "error": "favorite not found"}), 404
    new_path = str(p)
    if any(i != idx and _norm_fav_path(f.get("path")) == _norm_fav_path(new_path)
           for i, f in enumerate(favs)):
        return jsonify({"ok": False, "error": "该路径已在收藏中"}), 409
    name = str(body.get("name") or "").strip()[:80] or (p.name or new_path)
    favs[idx] = {"name": name, "path": new_path}
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return jsonify({"ok": True, "data": {"favorites": favs}})


@app.route("/api/favorites/remove", methods=["POST"])
@auth_required
def api_favorites_remove():
    body = request.get_json(silent=True) or {}
    target = _norm_fav_path(body.get("path"))
    favs = cfg.setdefault("favorites", [])
    kept = [f for f in favs if _norm_fav_path(f.get("path")) != target]
    if len(kept) == len(favs):
        return jsonify({"ok": False, "error": "favorite not found"}), 404
    cfg["favorites"] = kept
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return jsonify({"ok": True, "data": {"favorites": kept}})


@app.route("/api/tree")
@auth_required
def api_tree():
    raw = request.args.get("path", "")
    try:
        p = safe_path(raw)
        data = list_tree(p)
        return jsonify({"ok": True, "data": data})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/gpu")
@auth_required
def api_gpu():
    try:
        return jsonify({"ok": True, "data": gpu_data()})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/paper")
@auth_required
def api_paper():
    return jsonify({"ok": True, "data": paper_status()})


@app.route("/api/file")
@auth_required
def api_file():
    rel = request.args.get("path", "")
    try:
        p = safe_path(rel)
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    if not p.is_file():
        return jsonify({"ok": False, "error": "not found"}), 404
    if p.suffix.lower() == ".pdf":
        return jsonify({"ok": False, "error": "use /api/pdf for pdf"}), 400
    if not can_read_file(p):
        return jsonify({"ok": False, "error": "not editable/readable"}), 400
    raw = p.read_bytes()
    try:
        content = raw.decode("utf-8")
        enc = "utf-8"
    except UnicodeDecodeError:
        content = raw.decode("gbk", errors="replace")
        enc = "gbk"
    return jsonify({"ok": True, "data": {"path": str(p), "content": content, "encoding": enc,
                                         "mtime": datetime.fromtimestamp(p.stat().st_mtime).strftime("%m-%d %H:%M"),
                                         "editable": can_edit(p)}})


@app.route("/api/save", methods=["POST"])
@auth_required
def api_save():
    body = request.get_json(silent=True) or {}
    content = body.get("content", "")
    try:
        p = safe_path(body.get("path", ""))
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    if not can_write_file(p):
        return jsonify({"ok": False, "error": "file is not editable"}), 403
    if len(content.encode("utf-8")) > MAX_EDIT_BYTES:
        return jsonify({"ok": False, "error": "content too large"}), 400
    backup = None
    if p.is_file():
        backup = p.with_name(p.name + ".bak_h5_" + datetime.now().strftime("%Y%m%d_%H%M%S"))
        shutil.copy2(p, backup)
    with open(p, "w", encoding="utf-8", newline="") as f:
        f.write(content)
    return jsonify({"ok": True, "data": {"path": str(p), "backup": str(backup) if backup else None,
                                         "mtime": datetime.fromtimestamp(p.stat().st_mtime).strftime("%m-%d %H:%M")}})


@app.route("/api/build", methods=["POST"])
@auth_required
def api_build():
    body = request.get_json(silent=True) or {}
    raw = body.get("path") or ""
    try:
        p = safe_path(raw) if raw else (PAPER_DIR / MAIN_TEX)
        return jsonify({"ok": True, "data": build_pdf(p)})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


def sanitize_workspace(data):
    data = data if isinstance(data, dict) else {}
    out = {"active": str(data.get("active") or "gpu")[:1024], "tabs": []}
    seen = set()
    items = data.get("tabs")
    if not isinstance(items, list):
        items = []
    for item in items[:50]:
        if not isinstance(item, dict):
            continue
        try:
            p = safe_path(str(item.get("path") or ""))
        except Exception:
            continue
        if p.suffix.lower() != ".tex" or not p.is_file() or is_denied(p):
            continue
        key = str(p).lower()
        if key in seen:
            continue
        seen.add(key)
        pdf_path = None
        raw_pdf = item.get("pdf")
        if raw_pdf:
            try:
                q = safe_path(str(raw_pdf))
                if q.suffix.lower() == ".pdf" and q.is_file() and not is_denied(q):
                    pdf_path = str(q)
            except Exception:
                pdf_path = None
        build_text = item.get("buildText")
        if not isinstance(build_text, str):
            build_text = ""
        out["tabs"].append({"path": str(p), "pdf": pdf_path,
                            "buildText": build_text[:20000],
                            "buildOk": bool(item.get("buildOk"))})
    return out


def _synctex_exe():
    name = "synctex.exe" if os.name == "nt" else "synctex"
    exe = shutil.which(name)
    if exe and Path(exe).is_file() and Path(exe).suffix.lower() in ("", ".exe"):
        return exe
    return None


def _synctex_file(pdf: Path) -> Path:
    for suf in (".synctex.gz", ".synctex"):
        p = pdf.with_suffix(suf)
        if p.is_file():
            return p
    return None


@app.route("/api/synctex/forward", methods=["POST"])
@auth_required
def api_synctex_forward():
    body = request.get_json(silent=True) or {}
    try:
        tex = safe_path(body.get("tex", ""))
        pdf = safe_path(body.get("pdf", ""))
        line = max(1, int(body.get("line") or 1))
        col = max(1, int(body.get("column") or 1))
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    if tex.suffix.lower() != ".tex" or pdf.suffix.lower() != ".pdf":
        return jsonify({"ok": False, "error": "tex/pdf required"}), 400
    if not tex.is_file() or not pdf.is_file() or is_denied(pdf):
        return jsonify({"ok": False, "error": "file not found"}), 404
    if not _synctex_file(pdf):
        return jsonify({"ok": False, "error": "请先重新编译生成 SyncTeX（pdflatex -synctex=1）"}), 409
    exe = _synctex_exe()
    if not exe:
        return jsonify({"ok": False, "error": "synctex executable not found"}), 500
    try:
        rel = os.path.relpath(str(tex), str(pdf.parent))
    except Exception:
        rel = tex.name
    try:
        proc = run([exe, "view", "-i", "%d:%d:%s" % (line, col, rel), "-o", pdf.name],
                   cwd=pdf.parent, timeout=30)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    m = re.search(r"Page:\s*(\d+)\s+[^P]*?x:\s*([-\d.]+)\s+[^x]*?y:\s*([-\d.]+)", proc.stdout or "", re.S)
    if not m:
        return jsonify({"ok": False, "error": "SyncTeX 未找到对应 PDF 位置，请重新编译"}), 422
    return jsonify({"ok": True, "data": {"page": int(m.group(1)), "x": float(m.group(2)),
                                         "y": float(m.group(3))}})


@app.route("/api/synctex/reverse", methods=["POST"])
@auth_required
def api_synctex_reverse():
    body = request.get_json(silent=True) or {}
    try:
        pdf = safe_path(body.get("pdf", ""))
        page = max(1, int(body.get("page") or 1))
        x = float(body.get("x") or 0)
        y = float(body.get("y") or 0)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    if pdf.suffix.lower() != ".pdf" or not pdf.is_file() or is_denied(pdf):
        return jsonify({"ok": False, "error": "pdf not found"}), 404
    if not _synctex_file(pdf):
        return jsonify({"ok": False, "error": "请先重新编译生成 SyncTeX（pdflatex -synctex=1）"}), 409
    exe = _synctex_exe()
    if not exe:
        return jsonify({"ok": False, "error": "synctex executable not found"}), 500
    try:
        proc = run([exe, "edit", "-o", "%d:%.3f:%.3f:%s" % (page, x, y, pdf.name)],
                   cwd=pdf.parent, timeout=30)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    text = proc.stdout or ""
    mi = re.search(r"Input:\s*(.+)", text)
    ml = re.search(r"Line:\s*(-?\d+)", text)
    mc = re.search(r"Column:\s*(-?\d+)", text)
    if not mi or not ml:
        return jsonify({"ok": False, "error": "SyncTeX 未找到对应源码位置，请重新编译"}), 422
    raw = mi.group(1).strip()
    src = Path(raw)
    if not src.is_absolute():
        src = pdf.parent / raw
    try:
        src = src.resolve()
    except Exception:
        pass
    if not src.is_file() or is_denied(src):
        return jsonify({"ok": False, "error": "源码文件不存在或被屏蔽"}), 404
    line = int(ml.group(1))
    col = int(mc.group(1)) if mc else -1
    return jsonify({"ok": True, "data": {"file": str(src), "line": line, "column": col}})


@app.route("/api/workspace", methods=["GET", "POST"])
@auth_required
def api_workspace():
    if request.method == "GET":
        data = {"active": "gpu", "tabs": []}
        if WORKSPACE_STATE_FILE.is_file():
            try:
                data = json.loads(WORKSPACE_STATE_FILE.read_text(encoding="utf-8"))
            except Exception:
                data = {"active": "gpu", "tabs": []}
        return jsonify({"ok": True, "data": sanitize_workspace(data)})
    body = request.get_json(silent=True) or {}
    data = sanitize_workspace(body)
    try:
        tmp = WORKSPACE_STATE_FILE.with_name(WORKSPACE_STATE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(str(tmp), str(WORKSPACE_STATE_FILE))
    except OSError as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    return jsonify({"ok": True, "data": data})


@app.route("/api/lastpdf")
@auth_required
def api_lastpdf():
    path = None
    if LAST_PDF_FILE.is_file():
        try:
            data = json.loads(LAST_PDF_FILE.read_text(encoding="utf-8"))
            p = safe_path(data.get("path") or "")
            if p.suffix.lower() == ".pdf" and p.is_file() and not is_denied(p):
                path = str(p)
        except Exception:
            path = None
    return jsonify({"ok": True, "data": {"path": path}})


@app.route("/api/term/shells")
@auth_required
def api_term_shells():
    cleanup_term_sessions()
    return jsonify({"ok": True, "data": [
        {"id": k, "name": v["name"]} for k, v in TERM_SHELLS.items()
    ]})


@app.route("/api/term/start", methods=["POST"])
@auth_required
def api_term_start():
    if PtyProcess is None:
        return jsonify({"ok": False, "error": "winpty unavailable"}), 503
    body = request.get_json(silent=True) or {}
    shell = str(body.get("shell") or "cmd")
    if shell not in TERM_SHELLS:
        return jsonify({"ok": False, "error": "unknown shell"}), 400
    cleanup_term_sessions()
    with TERM_LOCK:
        if len(TERM_SESSIONS) >= TERM_MAX_SESSIONS:
            return jsonify({"ok": False, "error": "too many terminal sessions"}), 429
    try:
        sess = TermSession(shell)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    with TERM_LOCK:
        TERM_SESSIONS[sess.id] = sess
    return jsonify({"ok": True, "data": {"id": sess.id, "shell": shell,
                                         "name": sess.name, "cwd": TERM_CWD}})


@app.route("/api/term/input", methods=["POST"])
@auth_required
def api_term_input():
    body = request.get_json(silent=True) or {}
    sid = str(body.get("id") or "")
    data = body.get("data")
    if not isinstance(data, str):
        data = ""
    if len(data) > 20000:
        return jsonify({"ok": False, "error": "input too large"}), 400
    with TERM_LOCK:
        sess = TERM_SESSIONS.get(sid)
    if not sess:
        return jsonify({"ok": False, "error": "terminal not found"}), 404
    sess.write(data)
    return jsonify({"ok": True, "data": {"alive": sess.alive}})


@app.route("/api/term/output")
@auth_required
def api_term_output():
    sid = request.args.get("id", "")
    offset = request.args.get("offset", "0")
    with TERM_LOCK:
        sess = TERM_SESSIONS.get(sid)
    if not sess:
        return jsonify({"ok": False, "error": "terminal not found"}), 404
    out, nxt, alive = sess.read_since(offset)
    return jsonify({"ok": True, "data": {"output": out, "offset": nxt, "alive": alive}})


@app.route("/api/term/resize", methods=["POST"])
@auth_required
def api_term_resize():
    body = request.get_json(silent=True) or {}
    sid = str(body.get("id") or "")
    try:
        cols = max(20, min(300, int(body.get("cols") or 120)))
        rows = max(5, min(120, int(body.get("rows") or 30)))
    except Exception:
        return jsonify({"ok": False, "error": "bad size"}), 400
    with TERM_LOCK:
        sess = TERM_SESSIONS.get(sid)
    if not sess:
        return jsonify({"ok": False, "error": "terminal not found"}), 404
    sess.resize(cols, rows)
    return jsonify({"ok": True, "data": {"cols": cols, "rows": rows}})


@app.route("/api/term/stop", methods=["POST"])
@auth_required
def api_term_stop():
    body = request.get_json(silent=True) or {}
    sid = str(body.get("id") or "")
    with TERM_LOCK:
        sess = TERM_SESSIONS.pop(sid, None)
    if sess:
        sess.stop()
    return jsonify({"ok": True, "data": {"stopped": bool(sess)}})


@app.route("/api/image")
@auth_required
def api_image():
    raw = request.args.get("path", "")
    try:
        p = safe_path(raw)
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    suf = p.suffix.lower()
    if suf not in IMAGE_EXT or not p.is_file() or is_denied(p):
        return jsonify({"ok": False, "error": "image not found"}), 404
    if p.stat().st_size > MAX_IMAGE_BYTES:
        return jsonify({"ok": False, "error": "image too large"}), 413
    as_attachment = request.args.get("download") == "1"
    return send_file_compat(p, mimetype=IMAGE_MIME.get(suf), as_attachment=as_attachment,
                            filename=p.name, conditional=not as_attachment)


@app.route("/api/pdf")
@auth_required
def api_pdf():
    raw = request.args.get("path", "")
    try:
        p = safe_path(raw) if raw else (PAPER_DIR / PDF_NAME)
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    if p.suffix.lower() != ".pdf" or not p.is_file() or is_denied(p):
        return jsonify({"ok": False, "error": "pdf not found"}), 404
    as_attachment = request.args.get("download") == "1"
    return send_file_compat(p, mimetype="application/pdf", as_attachment=as_attachment,
                            filename=p.name, conditional=not as_attachment)


def main():
    load_config()
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=cfg.get("host", "0.0.0.0"))
    ap.add_argument("--port", type=int, default=int(cfg.get("port", 8787)))
    args = ap.parse_args()
    print("RemoteDeck: http://%s:%s/" % (args.host, args.port))
    app.run(host=args.host, port=args.port, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()
