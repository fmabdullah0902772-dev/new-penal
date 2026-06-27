"""
Pro VPS Panel - Railway deployable (Single file with templates)
Owner: shappno / shappno_codex
"""
import os, json, time, uuid, shutil, subprocess, threading, signal, secrets
from collections import deque
from pathlib import Path
from functools import wraps
from flask import (
    Flask, request, redirect, url_for, session,
    render_template_string, jsonify, Response, send_from_directory, abort
)
from werkzeug.utils import secure_filename

# ========== ENVIRONMENT VARIABLES (secure) ==========
OWNER_USER = os.getenv("OWNER_USER", "admin")
OWNER_PASS = os.getenv("OWNER_PASS", "admin123")
SECRET_KEY = os.getenv("SECRET_KEY", secrets.token_hex(32))

APP_DIR = Path(__file__).parent
DATA_DIR = APP_DIR / "data"
USERS_FILE = DATA_DIR / "users.json"
PRICING_FILE = DATA_DIR / "pricing.json"
FILES_ROOT = APP_DIR / "user_files"
DATA_DIR.mkdir(exist_ok=True)
FILES_ROOT.mkdir(exist_ok=True)

DEFAULT_PRICING = {
    "currency": "₹",
    "contact": "Telegram: @shappno_044x",
    "plans": [
        {"name": "Starter", "duration": "24 Hours",  "price": "49",  "features": "1 file run, 512MB RAM, Real-time logs"},
        {"name": "Basic",   "duration": "7 Days",    "price": "199", "features": "Multi-file upload, pip/npm install, 24/7 uptime"},
        {"name": "Pro",     "duration": "30 Days",   "price": "599", "features": "Unlimited modules, Priority support, Auto-restart"},
        {"name": "Premium", "duration": "Lifetime",  "price": "1999","features": "All features, Custom domain, Dedicated help"},
    ],
}

app = Flask(__name__)
app.secret_key = SECRET_KEY
app.config["MAX_CONTENT_LENGTH"] = 200 * 1024 * 1024  # 200MB

# ---------- storage ----------
_lock = threading.Lock()

def load_users():
    if not USERS_FILE.exists():
        return {}
    try:
        return json.loads(USERS_FILE.read_text())
    except Exception:
        return {}

def save_users(u):
    with _lock:
        USERS_FILE.write_text(json.dumps(u, indent=2))

def load_pricing():
    if not PRICING_FILE.exists():
        save_pricing(DEFAULT_PRICING)
        return DEFAULT_PRICING
    try:
        return json.loads(PRICING_FILE.read_text())
    except Exception:
        return DEFAULT_PRICING

def save_pricing(p):
    with _lock:
        PRICING_FILE.write_text(json.dumps(p, indent=2))

def user_dir(username):
    d = FILES_ROOT / username
    d.mkdir(parents=True, exist_ok=True)
    return d

# ---------- process manager ----------
PROCS = {}

def _reader(username, proc):
    buf = PROCS[username]["logs"]
    try:
        for line in iter(proc.stdout.readline, b""):
            try:
                txt = line.decode("utf-8", errors="replace").rstrip()
            except Exception:
                txt = str(line)
            buf.append(f"[{time.strftime('%H:%M:%S')}] {txt}")
    except Exception as e:
        buf.append(f"[reader-error] {e}")
    finally:
        buf.append(f"[exit] process ended with code {proc.poll()}")

def start_process(username, filename):
    stop_process(username)
    udir = user_dir(username)
    fpath = udir / filename
    if not fpath.exists():
        return False, "File not found"
    ext = fpath.suffix.lower()
    if ext == ".py":
        cmd = ["python", "-u", str(fpath)]
    elif ext in (".js", ".mjs", ".cjs"):
        cmd = ["node", str(fpath)]
    elif ext == ".sh":
        cmd = ["bash", str(fpath)]
    else:
        return False, f"Unsupported file type: {ext}"
    try:
        proc = subprocess.Popen(
            cmd, cwd=str(udir),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            bufsize=1,
        )
    except FileNotFoundError as e:
        return False, f"Runtime not installed: {e}"
    logs = deque(maxlen=2000)
    logs.append(f"[start] {' '.join(cmd)}")
    PROCS[username] = {"proc": proc, "logs": logs, "file": filename}
    t = threading.Thread(target=_reader, args=(username, proc), daemon=True)
    t.start()
    PROCS[username]["thread"] = t
    return True, "started"

def stop_process(username):
    info = PROCS.get(username)
    if not info:
        return False
    p = info["proc"]
    if p.poll() is None:
        try:
            p.terminate()
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                p.kill()
        except Exception:
            pass
        info["logs"].append("[stop] process terminated")
    return True

def is_running(username):
    info = PROCS.get(username)
    return bool(info and info["proc"].poll() is None)

def get_logs(username):
    info = PROCS.get(username)
    if not info:
        return []
    return list(info["logs"])

# ---------- install module ----------
INSTALL_LOGS = {}

def run_install(username, command):
    parts = command.strip().split()
    if not parts:
        return False, "empty command"
    if parts[0] not in ("pip", "pip3", "npm"):
        return False, "Only 'pip install <pkg>' or 'npm install <pkg>' allowed"
    if len(parts) < 3 or parts[1] != "install":
        return False, "Format: pip install <module>  OR  npm install <module>"
    if any(c in command for c in [";", "&", "|", "`", "$(", ">"]):
        return False, "Invalid characters"
    logs = INSTALL_LOGS.setdefault(username, deque(maxlen=1000))
    logs.append(f"[install] $ {command}")
    cwd = str(user_dir(username))
    def worker():
        try:
            p = subprocess.Popen(parts, cwd=cwd,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            for line in iter(p.stdout.readline, b""):
                logs.append(line.decode("utf-8", errors="replace").rstrip())
            p.wait()
            logs.append(f"[install] finished with code {p.returncode}")
        except Exception as e:
            logs.append(f"[install-error] {e}")
    threading.Thread(target=worker, daemon=True).start()
    return True, "installing"

# ---------- auth ----------
def is_owner():
    return session.get("role") == "owner"

def current_user():
    return session.get("username")

def user_valid(username):
    users = load_users()
    u = users.get(username)
    if not u:
        return False, "User not found"
    if u.get("expires_at") and time.time() > u["expires_at"]:
        del users[username]
        save_users(users)
        stop_process(username)
        return False, "Account expired"
    return True, u

def require_owner(f):
    @wraps(f)
    def w(*a, **kw):
        if not is_owner():
            return redirect(url_for("login"))
        return f(*a, **kw)
    return w

def require_user(f):
    @wraps(f)
    def w(*a, **kw):
        u = current_user()
        if not u or session.get("role") != "user":
            return redirect(url_for("login"))
        ok, _ = user_valid(u)
        if not ok:
            session.clear()
            return redirect(url_for("login"))
        return f(*a, **kw)
    return w

# ==================== TEMPLATES (embedded) ====================
LANDING_TEMPLATE = """
<!DOCTYPE html>
<html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Pro VPS Panel</title>
<style>body{font-family:sans-serif;background:#f0f2f5;text-align:center;padding:2rem}h1{color:#1a73e8}.pricing{display:flex;flex-wrap:wrap;justify-content:center;gap:1rem}.plan{background:#fff;border-radius:10px;padding:1.5rem;width:200px;box-shadow:0 2px 8px rgba(0,0,0,0.1)}.plan h3{margin:0}.price{font-size:2rem;color:#1a73e8}.btn{display:inline-block;margin-top:1rem;padding:0.6rem 1.5rem;background:#1a73e8;color:#fff;border-radius:6px;text-decoration:none}.features{list-style:none;padding:0;text-align:left;font-size:0.9rem}
</style></head>
<body><h1>🚀 Pro VPS Panel</h1>
<p>Host your Python/Node scripts with 24/7 uptime</p>
<a href="/login" class="btn">🔐 Login</a>
<h2>💲 Pricing</h2>
<div class="pricing">
{% for p in pricing.plans %}
<div class="plan"><h3>{{ p.name }}</h3><div class="price">{{ pricing.currency }}{{ p.price }}</div><p>{{ p.duration }}</p><ul class="features">{% for f in p.features.split(',') %}<li>✓ {{ f.strip() }}</li>{% endfor %}</ul></div>
{% endfor %}
</div>
<footer><p>Contact: {{ pricing.contact }}</p></footer>
</body></html>
"""

LOGIN_TEMPLATE = """
<!DOCTYPE html><html><head><meta charset="UTF-8"><title>Login</title><style>body{font-family:sans-serif;background:#f0f2f5;display:flex;justify-content:center;align-items:center;height:100vh}form{background:#fff;padding:2rem;border-radius:10px;box-shadow:0 2px 8px rgba(0,0,0,0.1);width:300px}input{width:100%;padding:0.5rem;margin:0.5rem 0;border:1px solid #ccc;border-radius:4px}button{width:100%;padding:0.6rem;background:#1a73e8;color:#fff;border:none;border-radius:4px;cursor:pointer}.error{color:red}</style></head>
<body><form method="POST"><h2>🔐 Login</h2>{% if error %}<p class="error">{{ error }}</p>{% endif %}<input type="text" name="username" placeholder="Username" required><input type="password" name="password" placeholder="Password" required><button type="submit">Login</button><p><a href="/">← Back</a></p></form></body></html>
"""

OWNER_TEMPLATE = """
<!DOCTYPE html><html><head><meta charset="UTF-8"><title>Owner Dashboard</title><style>body{font-family:sans-serif;background:#f0f2f5;padding:2rem}.container{max-width:1200px;margin:auto}.card{background:#fff;padding:1rem;border-radius:8px;margin:1rem 0;box-shadow:0 2px 4px rgba(0,0,0,0.1)}table{width:100%;border-collapse:collapse}th,td{padding:0.5rem;border-bottom:1px solid #ddd}.btn{padding:0.3rem 0.8rem;border-radius:4px;text-decoration:none;color:#fff;background:#1a73e8;border:none;cursor:pointer}.btn-danger{background:#d32f2f}.btn-success{background:#388e3c}.form-inline{display:flex;gap:0.5rem;flex-wrap:wrap}
</style></head>
<body><div class="container"><h1>👑 Owner Panel</h1><p><a href="/logout">Logout</a> | <a href="#pricing">Manage Pricing</a></p>
<h2>Create User</h2><form method="POST" action="/owner/create" class="form-inline"><input type="text" name="username" placeholder="Username" required><input type="text" name="password" placeholder="Password" required><input type="number" name="hours" value="24" step="0.5"><button class="btn">Create</button></form>
<h2>Users</h2><table><tr><th>Username</th><th>Expires</th><th>Link</th><th>Actions</th></tr>
{% for u, info in users.items() %}
<tr><td>{{ u }}</td><td>{% if info.expires_at %}{{ (info.expires_at - now)|int // 3600 }}h left{% else %}∞{% endif %}</td><td><code>{{ base_url }}/auto/{{ info.token }}</code></td>
<td><form method="POST" action="/owner/extend/{{ u }}" class="form-inline"><input type="number" name="hours" value="24" style="width:60px"><button class="btn btn-success">Extend</button></form>
<form method="POST" action="/owner/delete/{{ u }}" style="display:inline"><button class="btn btn-danger">Delete</button></form></td></tr>
{% endfor %}</table>
<a name="pricing"></a>
<h2>Pricing</h2><form method="POST" action="/owner/pricing"><input type="text" name="currency" value="{{ pricing.currency }}" placeholder="Currency"> <input type="text" name="contact" value="{{ pricing.contact }}" placeholder="Contact"><h4>Plans</h4>
<div id="plans">{% for p in pricing.plans %}<div class="form-inline"><input type="text" name="p_name" value="{{ p.name }}" placeholder="Name"><input type="text" name="p_duration" value="{{ p.duration }}" placeholder="Duration"><input type="text" name="p_price" value="{{ p.price }}" placeholder="Price"><input type="text" name="p_features" value="{{ p.features }}" placeholder="Features"></div>{% endfor %}</div>
<button class="btn">Update Pricing</button></form></div></body></html>
"""

USER_TEMPLATE = """
<!DOCTYPE html><html><head><meta charset="UTF-8"><title>User Dashboard</title><style>body{font-family:sans-serif;background:#f0f2f5;padding:2rem}.container{max-width:900px;margin:auto}.card{background:#fff;padding:1rem;margin:1rem 0;border-radius:8px;box-shadow:0 2px 4px rgba(0,0,0,0.1)}.flex{display:flex;gap:0.5rem;flex-wrap:wrap}.btn{padding:0.4rem 1rem;border-radius:4px;border:none;cursor:pointer;color:#fff}.btn-primary{background:#1a73e8}.btn-danger{background:#d32f2f}.btn-success{background:#388e3c}.btn-warning{background:#f57c00}.file-item{display:flex;justify-content:space-between;padding:0.4rem 0;border-bottom:1px solid #eee}.logs{background:#1e1e1e;color:#d4d4d4;padding:0.5rem;border-radius:4px;height:200px;overflow-y:auto;font-family:monospace;font-size:0.8rem}
</style>
</head>
<body><div class="container"><h1>👤 {{ username }}</h1><p>Expires: {% if expires_at %}{{ ((expires_at - now)|int // 3600) }} hours left{% else %}Lifetime{% endif %}</p><p><a href="/logout">Logout</a></p>
<div class="card"><h2>📂 Files</h2><form method="POST" action="/upload" enctype="multipart/form-data"><input type="file" name="files" multiple><button class="btn btn-primary">Upload</button></form>
<div>{% for f in files %}<div class="file-item"><span>{{ f }}</span><span><a href="/file/view/{{ f }}" target="_blank">📄</a><form method="POST" action="/file/delete/{{ f }}" style="display:inline"><button class="btn btn-danger btn-sm" style="padding:0.1rem 0.5rem">×</button></form></span></div>{% endfor %}</div></div>

<div class="card"><h2>⚙️ Server Control</h2>
<div class="flex">
<form method="POST" action="/server/start"><input type="text" name="file" placeholder="main.py" required><button class="btn btn-success">Start</button></form>
<form method="POST" action="/server/stop"><button class="btn btn-warning">Stop</button></form>
<form method="POST" action="/server/restart"><input type="text" name="file" placeholder="main.py"><button class="btn btn-primary">Restart</button></form>
<form method="POST" action="/server/delete"><button class="btn btn-danger">Delete Process</button></form>
</div>
<p>Status: <strong>{% if running %}🟢 Running ({{ running_file }}){% else %}🔴 Stopped{% endif %}</strong></p>
</div>

<div class="card"><h2>📦 Install Module</h2><form method="POST" action="/install" id="install-form"><input type="text" name="command" placeholder="pip install requests" style="width:70%"><button class="btn btn-primary">Install</button></form></div>

<div class="card"><h2>📜 Logs</h2><button onclick="fetchLogs()">Refresh</button><div id="log-container" class="logs">Loading...</div></div>
</div>
<script>
function fetchLogs(){fetch('/logs').then(r=>r.json()).then(d=>{let html=''; d.logs.forEach(l=>html+=l+'\\n'); document.getElementById('log-container').innerText=html;}).catch(e=>document.getElementById('log-container').innerText='Error')}
setInterval(fetchLogs,5000);fetchLogs();
</script>
</body></html>
"""

# ---------- routes ----------
@app.route("/")
def home():
    if is_owner():
        return redirect(url_for("owner_dashboard"))
    if current_user():
        return redirect(url_for("user_dashboard"))
    return render_template_string(LANDING_TEMPLATE, pricing=load_pricing())

@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        u = request.form.get("username", "").strip()
        p = request.form.get("password", "")
        if u == OWNER_USER and p == OWNER_PASS:
            session.clear()
            session["role"] = "owner"
            session["username"] = u
            return redirect(url_for("owner_dashboard"))
        users = load_users()
        info = users.get(u)
        if info and info["password"] == p:
            ok, _ = user_valid(u)
            if not ok:
                error = "Account expired"
            else:
                session.clear()
                session["role"] = "user"
                session["username"] = u
                return redirect(url_for("user_dashboard"))
        else:
            error = "Invalid credentials"
    return render_template_string(LOGIN_TEMPLATE, error=error)

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("home"))

@app.route("/auto/<token>")
def auto_login(token):
    users = load_users()
    for uname, info in users.items():
        if info.get("token") == token:
            ok, _ = user_valid(uname)
            if not ok:
                return "Account expired", 403
            session.clear()
            session["role"] = "user"
            session["username"] = uname
            return redirect(url_for("user_dashboard"))
    return "Invalid link", 404

# ---------- owner ----------
@app.route("/owner")
@require_owner
def owner_dashboard():
    users = load_users()
    now = time.time()
    changed = False
    for uname in list(users.keys()):
        if users[uname].get("expires_at") and now > users[uname]["expires_at"]:
            del users[uname]
            stop_process(uname)
            changed = True
    if changed:
        save_users(users)
    base = request.host_url.rstrip("/")
    return render_template_string(OWNER_TEMPLATE, users=users, now=now, base_url=base, pricing=load_pricing())

@app.route("/owner/create", methods=["POST"])
@require_owner
def owner_create():
    u = request.form.get("username", "").strip()
    p = request.form.get("password", "").strip()
    try:
        hours = float(request.form.get("hours", "24"))
    except ValueError:
        hours = 24
    if not u or not p:
        return redirect(url_for("owner_dashboard"))
    if u == OWNER_USER:
        return redirect(url_for("owner_dashboard"))
    users = load_users()
    users[u] = {
        "password": p,
        "created_at": time.time(),
        "expires_at": time.time() + hours * 3600 if hours > 0 else 0,
        "token": secrets.token_urlsafe(16),
    }
    save_users(users)
    user_dir(u)
    return redirect(url_for("owner_dashboard"))

@app.route("/owner/delete/<username>", methods=["POST"])
@require_owner
def owner_delete(username):
    users = load_users()
    if username in users:
        stop_process(username)
        del users[username]
        save_users(users)
        d = FILES_ROOT / username
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)
    return redirect(url_for("owner_dashboard"))

@app.route("/owner/extend/<username>", methods=["POST"])
@require_owner
def owner_extend(username):
    try:
        hours = float(request.form.get("hours", "24"))
    except ValueError:
        hours = 24
    users = load_users()
    if username in users:
        base = max(users[username].get("expires_at") or time.time(), time.time())
        users[username]["expires_at"] = base + hours * 3600
        save_users(users)
    return redirect(url_for("owner_dashboard"))

@app.route("/owner/pricing", methods=["POST"])
@require_owner
def owner_pricing():
    pricing = load_pricing()
    pricing["currency"] = request.form.get("currency", "₹").strip() or "₹"
    pricing["contact"] = request.form.get("contact", "").strip()
    plans = []
    names = request.form.getlist("p_name")
    durs = request.form.getlist("p_duration")
    prices = request.form.getlist("p_price")
    feats = request.form.getlist("p_features")
    for i in range(len(names)):
        if not names[i].strip():
            continue
        plans.append({
            "name": names[i].strip(),
            "duration": durs[i].strip() if i < len(durs) else "",
            "price": prices[i].strip() if i < len(prices) else "0",
            "features": feats[i].strip() if i < len(feats) else "",
        })
    pricing["plans"] = plans
    save_pricing(pricing)
    return redirect(url_for("owner_dashboard") + "#pricing")

# ---------- user dashboard ----------
@app.route("/dashboard")
@require_user
def user_dashboard():
    u = current_user()
    users = load_users()
    info = users.get(u, {})
    udir = user_dir(u)
    files = sorted([f.name for f in udir.iterdir() if f.is_file()])
    return render_template_string(USER_TEMPLATE,
        username=u, info=info, files=files,
        running=is_running(u),
        running_file=(PROCS.get(u, {}).get("file") if is_running(u) else None),
        expires_at=info.get("expires_at", 0),
        now=time.time(),
    )

@app.route("/upload", methods=["POST"])
@require_user
def upload():
    u = current_user()
    udir = user_dir(u)
    files = request.files.getlist("files")
    for f in files:
        if not f or not f.filename:
            continue
        name = secure_filename(f.filename)
        if not name:
            continue
        f.save(udir / name)
    return redirect(url_for("user_dashboard"))

@app.route("/file/delete/<name>", methods=["POST"])
@require_user
def file_delete(name):
    u = current_user()
    name = secure_filename(name)
    p = user_dir(u) / name
    if p.exists() and p.is_file():
        p.unlink()
    return redirect(url_for("user_dashboard"))

@app.route("/file/view/<name>")
@require_user
def file_view(name):
    u = current_user()
    name = secure_filename(name)
    return send_from_directory(user_dir(u), name, as_attachment=False)

@app.route("/server/start", methods=["POST"])
@require_user
def server_start():
    u = current_user()
    fname = secure_filename(request.form.get("file", ""))
    ok, msg = start_process(u, fname)
    return jsonify({"ok": ok, "msg": msg})

@app.route("/server/stop", methods=["POST"])
@require_user
def server_stop():
    u = current_user()
    stop_process(u)
    return jsonify({"ok": True})

@app.route("/server/restart", methods=["POST"])
@require_user
def server_restart():
    u = current_user()
    info = PROCS.get(u)
    fname = info["file"] if info else secure_filename(request.form.get("file", ""))
    if not fname:
        return jsonify({"ok": False, "msg": "no file"})
    stop_process(u)
    time.sleep(0.3)
    ok, msg = start_process(u, fname)
    return jsonify({"ok": ok, "msg": msg})

@app.route("/server/delete", methods=["POST"])
@require_user
def server_delete():
    u = current_user()
    stop_process(u)
    PROCS.pop(u, None)
    return jsonify({"ok": True})

@app.route("/logs")
@require_user
def logs_api():
    u = current_user()
    return jsonify({
        "running": is_running(u),
        "file": PROCS.get(u, {}).get("file"),
        "logs": get_logs(u),
        "install": list(INSTALL_LOGS.get(u, [])),
    })

@app.route("/install", methods=["POST"])
@require_user
def install():
    u = current_user()
    cmd = request.form.get("command", "").strip()
    ok, msg = run_install(u, cmd)
    return jsonify({"ok": ok, "msg": msg})

@app.route("/healthz")
def health():
    return "ok"

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
