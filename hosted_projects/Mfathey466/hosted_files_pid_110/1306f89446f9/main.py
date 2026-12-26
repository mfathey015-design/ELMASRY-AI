import os as _os_top
TOKEN = _os_top.environ.get("TELEGRAM_TOKEN", "9194430309:AAF7EgrTanncwb1zCSfNZGKAgP5HuN4hk80")
OWNER_ID = int(_os_top.environ.get("OWNER_ID", "5608455904"))  # ايدي المالك (رقمه فقط)

# ============================================================
#  بوت استضافة عام: مواقع (html / js / node) + بايثون + zip + صور
#  التثبيت:  pip install "python-telegram-bot>=22.7" aiohttp
#  التشغيل:  python hosting_bot.py        (بايثون 3.10 فما فوق)
#  لمواقع Node.js يجب تثبيت node و npm على السيرفر
#  اختياري: متغير BASE_URL (مثل https://example.com) و PORT
# ============================================================

import os, re, sys, ast, json, html, uuid, shutil, signal, socket, sqlite3, asyncio, logging, zipfile
from pathlib import Path
from urllib.parse import urlparse

import aiohttp
from aiohttp import web
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest
from telegram.ext import (Application, CommandHandler, MessageHandler,
                          CallbackQueryHandler, ContextTypes, filters)

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
log = logging.getLogger("hosting")

DATA = Path(__file__).resolve().parent / "hosting_data"
UPLOADS, PROJECTS, IMAGES, LOGS = (DATA / n for n in ("uploads", "projects", "images", "logs"))
for _d in (UPLOADS, PROJECTS, IMAGES, LOGS):
    _d.mkdir(parents=True, exist_ok=True)

# وضع الاستضافة على بوت آخر (مثل PyHost): البورت الأساسي يكون مشغولاً غالباً ببوت الاستضافة،
# لذلك سيرفر الويب هنا اختياري ولن يُوقف البوت عند فشل ربط البورت.
DISABLE_WEB = os.environ.get("DISABLE_WEB", "").lower() in ("1", "true", "yes")
# افتراضياً لا ننشئ venv لكل مشروع عند الاستضافة على بوت آخر؛ البوت المضيف يثبت المكتبات
# في بيئته المشتركة. فعّل CREATE_VENV=1 فقط عند التشغيل المستقل على سيرفر خاص.
CREATE_VENV = os.environ.get("CREATE_VENV", "").lower() in ("1", "true", "yes")
WEB_PORT = int(os.environ.get("WEB_PORT", "0") or "0") or int(os.environ.get("PORT", "18080"))
MAX_FILE = 20 * 1024 * 1024          # حد تحميل الملفات من تيليجرام
MAX_PER_USER = 10                    # عدد الملفات لكل مستخدم عادي
IMG_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
SKIP_DIRS = {"node_modules", "__MACOSX", ".venv", "venv", "__pycache__", ".git"}
BASE = ""
HOST = ""

# ---------------- قاعدة البيانات ----------------
db = sqlite3.connect(DATA / "hosting.db", check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY, user_id INTEGER, kind TEXT, name TEXT,
    root TEXT, cmd TEXT, port INTEGER, status TEXT, url TEXT);
CREATE TABLE IF NOT EXISTS pending(id TEXT PRIMARY KEY, user_id INTEGER, uname TEXT, file TEXT,
    name TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS admins(user_id INTEGER PRIMARY KEY);
""")
db.commit()


def q(sql, args=(), one=False, commit=False):
    cur = db.execute(sql, args)
    if commit:
        db.commit()
    return cur.fetchone() if one else cur.fetchall()


def is_admin(uid):
    return uid == OWNER_ID or q("select 1 from admins where user_id=?", (uid,), one=True) is not None


esc = html.escape
_tasks = set()


def spawn(coro):
    t = asyncio.create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


def clean_name(n):
    return (re.sub(r"[^\w.\-]", "_", n or "file")[:80]) or "file"


# ---------------- أدوات عامة ----------------
async def run_cmd(cmd, cwd=None, timeout=900):
    try:
        p = await asyncio.create_subprocess_exec(*cmd, cwd=cwd, stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.STDOUT)
    except FileNotFoundError as e:
        return 127, str(e)
    try:
        out, _ = await asyncio.wait_for(p.communicate(), timeout)
        return p.returncode, out.decode("utf-8", "ignore")
    except asyncio.TimeoutError:
        p.kill()
        return 124, "انتهت مهلة التثبيت"


async def pip_install(py, args, cwd=None):
    base = [str(py), "-m", "pip", "install", "--no-input", "--disable-pip-version-check"]
    rc, out = await run_cmd(base + args, cwd)
    if rc != 0 and "externally-managed" in out.lower():
        rc, out = await run_cmd(base + ["--break-system-packages"] + args, cwd)
    return rc, out


def find_root(base, test):
    level = [base]
    for _ in range(4):
        for d in level:
            if test(d):
                return d
        nxt = []
        for d in level:
            try:
                nxt += [x for x in sorted(d.iterdir()) if x.is_dir() and x.name not in SKIP_DIRS]
            except OSError:
                pass
        level = nxt
    return None


def safe_extract(zpath, dest):
    dest = dest.resolve()
    total = 0
    with zipfile.ZipFile(zpath) as z:
        for m in z.infolist():
            total += m.file_size
            if total > 300 * 1024 * 1024:
                raise ValueError("حجم الملفات بعد فك الضغط كبير جدا")
            t = (dest / m.filename).resolve()
            if t != dest and dest not in t.parents:
                raise ValueError("ملف zip غير آمن")
        z.extractall(dest)


# ---------------- بايثون ----------------
PIP_MAP = {"cv2": "opencv-python", "PIL": "pillow", "bs4": "beautifulsoup4", "yaml": "pyyaml",
           "telegram": "python-telegram-bot", "telebot": "pyTelegramBotAPI", "dotenv": "python-dotenv",
           "sklearn": "scikit-learn", "discord": "discord.py", "Crypto": "pycryptodome",
           "dateutil": "python-dateutil", "jwt": "pyjwt", "fitz": "pymupdf", "docx": "python-docx",
           "googleapiclient": "google-api-python-client", "serial": "pyserial", "nacl": "pynacl",
           "git": "gitpython", "magic": "python-magic", "bson": "pymongo", "OpenSSL": "pyopenssl",
           "skimage": "scikit-image", "socks": "pysocks", "attr": "attrs", "psycopg2": "psycopg2-binary",
           "MySQLdb": "mysqlclient"}


def scan_py_imports(root):
    std = getattr(sys, "stdlib_module_names", set())
    files = [f for f in root.rglob("*.py") if not (set(f.parts) & SKIP_DIRS)][:300]
    local = {f.stem for f in files} | {d.name for d in root.rglob("*") if d.is_dir()}
    names = set()
    for f in files:
        try:
            tree = ast.parse(f.read_text("utf-8", "ignore"))
        except Exception:
            continue
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                names.update(a.name.split(".")[0] for a in n.names)
            elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
                names.add(n.module.split(".")[0])
    return sorted({PIP_MAP.get(n, n) for n in names if n not in std and n not in local})


def find_py_entry(root):
    for n in ("main.py", "bot.py", "app.py", "run.py", "index.py", "start.py", "__main__.py"):
        if (root / n).exists():
            return n
    fs = sorted(p.name for p in root.glob("*.py"))
    return fs[0] if fs else None


async def prepare_python(pid, root):
    if CREATE_VENV:
        vdir = PROJECTS / pid / ".venv"
        rc, _ = await run_cmd([sys.executable, "-m", "venv", str(vdir)], timeout=300)
        py = vdir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if rc != 0 or not py.exists():
            py = Path(sys.executable)
    else:
        # بلا venv: نفس بايثون البوت المضيف (المكتبات مثبّتة أصلاً بواسطته)
        py = Path(sys.executable)
    ok = False
    req = root / "requirements.txt"
    if req.exists():
        rc, _ = await pip_install(py, ["-r", str(req)], root)
        ok = rc == 0
        if not ok:
            for line in req.read_text("utf-8", "ignore").splitlines():
                line = line.strip()
                if line and not line.startswith(("#", "-")):
                    await pip_install(py, [line], root)
    if not req.exists() or not ok:
        pkgs = scan_py_imports(root)
        if pkgs:
            rc, _ = await pip_install(py, pkgs, root)
            if rc != 0:
                for p in pkgs:
                    await pip_install(py, [p], root)
    return py


# ---------------- Node.js ----------------
NODE_BUILTIN = {"fs", "path", "http", "https", "os", "url", "util", "events", "stream", "crypto",
                "child_process", "net", "zlib", "buffer", "querystring", "readline", "assert", "cluster",
                "dns", "tls", "vm", "worker_threads", "process", "timers", "module", "perf_hooks"}


def node_cmd(root):
    try:
        pkg = json.loads((root / "package.json").read_text("utf-8"))
    except Exception:
        pkg = {}
    if pkg.get("scripts", {}).get("start"):
        return ["npm", "start"]
    if pkg.get("main") and (root / pkg["main"]).exists():
        return ["node", pkg["main"]]
    for n in ("server.js", "index.js", "app.js", "main.js"):
        if (root / n).exists():
            return ["node", n]
    return None


def scan_js_deps(f):
    code = f.read_text("utf-8", "ignore")
    mods = re.findall(r"require\(\s*['\"]([^'\"]+)['\"]\s*\)", code)
    mods += re.findall(r"(?:from|import)\s+['\"]([^'\"]+)['\"]", code)
    out = set()
    for m in mods:
        if m.startswith((".", "/", "node:")):
            continue
        parts = m.split("/")
        n = "/".join(parts[:2]) if m.startswith("@") else parts[0]
        if n not in NODE_BUILTIN:
            out.add(n)
    return sorted(out)


def alloc_port():
    used = {r["port"] for r in q("select port from projects where port is not null")}
    for port in range(20000, 21000):
        if port in used:
            continue
        with socket.socket() as s:
            try:
                s.bind(("0.0.0.0", port))
                return port
            except OSError:
                continue
    raise RuntimeError("لا توجد منافذ متاحة حاليا")


async def wait_port(port, pid, tries=45):
    for _ in range(tries):
        p = procs.get(pid)
        if p is None or p.returncode is not None:
            return False
        try:
            _, w = await asyncio.open_connection("127.0.0.1", port)
            w.close()
            return True
        except OSError:
            await asyncio.sleep(1)
    return False


# ---------------- تشغيل وإيقاف المشاريع ----------------
procs = {}


def tail(pid, n=1500):
    f = LOGS / f"{pid}.log"
    return f.read_bytes()[-n:].decode("utf-8", "ignore") if f.exists() else ""


async def watch(pid, proc):
    await proc.wait()
    if procs.get(pid) is proc:
        procs.pop(pid, None)
        q("update projects set status='stopped' where id=?", (pid,), commit=True)


async def start_project(pid):
    r = q("select * from projects where id=?", (pid,), one=True)
    if not r or pid in procs:
        return pid in procs
    cmd = json.loads(r["cmd"])
    env = os.environ.copy()
    if r["port"]:
        env["PORT"] = str(r["port"])
    exe = shutil.which(cmd[0]) or cmd[0]
    with open(LOGS / f"{pid}.log", "ab") as lf:
        proc = await asyncio.create_subprocess_exec(
            exe, *cmd[1:], cwd=r["root"], env=env, stdout=lf, stderr=asyncio.subprocess.STDOUT,
            start_new_session=(os.name != "nt"))
    procs[pid] = proc
    q("update projects set status='running' where id=?", (pid,), commit=True)
    spawn(watch(pid, proc))
    await asyncio.sleep(4)
    return proc.returncode is None


async def stop_project(pid, mark=True):
    p = procs.pop(pid, None)
    if p and p.returncode is None:
        def sig(s):
            try:
                if os.name == "nt":
                    p.terminate() if s == signal.SIGTERM else p.kill()
                else:
                    os.killpg(os.getpgid(p.pid), s)
            except (ProcessLookupError, PermissionError):
                pass
        sig(signal.SIGTERM)
        try:
            await asyncio.wait_for(p.wait(), 8)
        except asyncio.TimeoutError:
            sig(signal.SIGKILL)
    if mark:
        q("update projects set status='stopped' where id=?", (pid,), commit=True)


async def delete_project(pid):
    await stop_project(pid)
    r = q("select * from projects where id=?", (pid,), one=True)
    if r and r["kind"] == "img":
        Path(r["root"]).unlink(missing_ok=True)
    shutil.rmtree(PROJECTS / pid, ignore_errors=True)
    (LOGS / f"{pid}.log").unlink(missing_ok=True)
    q("delete from projects where id=?", (pid,), commit=True)


def add_project(pid, uid, kind, name, root, cmd, port, url):
    status = "running" if kind in ("py", "node") else "active"
    q("insert or replace into projects values(?,?,?,?,?,?,?,?,?)",
      (pid, uid, kind, name, str(root), json.dumps(cmd), port, status, url), commit=True)


# ---------------- النشر ----------------
async def deploy_python(pid, uid, name, root):
    entry = find_py_entry(root)
    if not entry:
        raise ValueError("لم أجد ملف بايثون رئيسي")
    py = await prepare_python(pid, root)
    add_project(pid, uid, "py", name, root, [str(py), "-u", entry], None, "")
    if await start_project(pid):
        return f"تم تشغيل <b>{esc(name)}</b> وهو شغال الآن.\nيمكنك إيقافه أو متابعة السجل من «ملفاتي»."
    return (f"تم الرفع لكن الملف توقف بعد التشغيل.\nالسجل:\n<pre>{esc(tail(pid) or 'فارغ')}</pre>")


async def deploy_node(pid, uid, name, root, has_pkg):
    if not shutil.which("node"):
        raise RuntimeError("Node.js غير مثبت على السيرفر")
    npm = shutil.which("npm") or "npm"
    if has_pkg:
        rc, out = await run_cmd([npm, "install", "--no-audit", "--no-fund"], root)
        if rc != 0:
            raise RuntimeError("فشل تثبيت المتطلبات:\n" + out[-800:])
        cmd = node_cmd(root)
    else:
        entry = next((n for n in ("server.js", "index.js", "app.js", "main.js") if (root / n).exists()),
                     sorted(p.name for p in root.glob("*.js"))[0])
        code = (root / entry).read_text("utf-8", "ignore")
        if re.search(r"^\s*(import\s.+from\s|export\s)", code, re.M):
            (root / "package.json").write_text('{"type":"module"}')
        deps = scan_js_deps(root / entry)
        if deps:
            rc, out = await run_cmd([npm, "install", "--no-audit", "--no-fund", *deps], root)
            if rc != 0:
                raise RuntimeError("فشل تثبيت المتطلبات:\n" + out[-800:])
        cmd = ["node", entry]
    port = alloc_port()
    url = f"http://{HOST}:{port}"
    add_project(pid, uid, "node", name, root, cmd, port, url)
    started = await start_project(pid)
    if started and await wait_port(port, pid):
        return "تم رفع الموقع وتشغيله بنجاح."
    return f"تم الرفع لكن الموقع لم يعمل.\nالسجل:\n<pre>{esc(tail(pid) or 'فارغ')}</pre>"


async def deploy_static(pid, uid, name, root):
    if not (root / "index.html").exists():
        first = sorted(root.glob("*.htm*"))[0]
        shutil.copy(first, root / "index.html")
    url = f"{BASE}/site/{pid}/"
    add_project(pid, uid, "static", name, root, [], None, url)
    return "تم رفع الموقع بنجاح."


async def deploy_dir(pid, uid, name, base):
    r = find_root(base, lambda d: (d / "package.json").exists() and node_cmd(d))
    if r:
        return await deploy_node(pid, uid, name, r, True)
    r = find_root(base, lambda d: (d / "requirements.txt").exists() or any(d.glob("*.py")))
    if r:
        return await deploy_python(pid, uid, name, r)
    r = find_root(base, lambda d: (d / "index.html").exists())
    if r:
        return await deploy_static(pid, uid, name, r)
    r = find_root(base, lambda d: any(d.glob("*.js")))
    if r:
        return await deploy_node(pid, uid, name, r, False)
    r = find_root(base, lambda d: any(d.glob("*.htm*")))
    if r:
        return await deploy_static(pid, uid, name, r)
    raise ValueError("لم أجد داخل الملف موقعا أو مشروع بايثون أو Node.js صالحا")


async def deploy(bot, pid):
    p = q("select * from pending where id=?", (pid,), one=True)
    uid, src, name = p["user_id"], Path(p["file"]), p["name"]
    ext = src.suffix.lower()
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("ملفاتي", callback_data="my")]])
    try:
        if ext in IMG_EXT:
            dst = IMAGES / f"{pid}{ext}"
            shutil.copy(src, dst)
            url = f"{BASE}/img/{dst.name}"
            add_project(pid, uid, "img", name, dst, [], None, url)
            text = "تم رفع الصورة بنجاح."
        else:
            base = PROJECTS / pid / "app"
            base.mkdir(parents=True, exist_ok=True)
            if ext == ".zip":
                await asyncio.to_thread(safe_extract, src, base)
            elif ext in (".htm", ".html"):
                shutil.copy(src, base / "index.html")
            else:
                shutil.copy(src, base / name)
            text = await deploy_dir(pid, uid, name, base)
    except Exception as e:
        log.exception("deploy failed")
        await stop_project(pid)
        q("delete from projects where id=?", (pid,), commit=True)
        shutil.rmtree(PROJECTS / pid, ignore_errors=True)
        text = f"فشل الرفع:\n<pre>{esc(str(e))[:1500]}</pre>"
    finally:
        src.unlink(missing_ok=True)
    try:
        await bot.send_message(uid, text, parse_mode="HTML", reply_markup=kb)
    except Exception:
        pass


# ---------------- سيرفر الويب ----------------
def _rewrite(text, prefix):
    text = re.sub(r'''((?:href|src|action|poster)\s*=\s*["'])/(?!/)''', lambda m: m.group(1) + prefix, text)
    return re.sub(r'''(url\(\s*["']?)/(?!/)''', lambda m: m.group(1) + prefix, text)


async def site_redirect(request):
    raise web.HTTPFound(f"/site/{request.match_info['pid']}/")


async def site_handler(request):
    pid = request.match_info["pid"]
    tailp = request.match_info.get("tail", "")
    r = q("select root from projects where id=? and kind='static'", (pid,), one=True)
    if not r:
        raise web.HTTPNotFound()
    base = Path(r["root"]).resolve()
    t = (base / tailp).resolve()
    if t != base and base not in t.parents:
        raise web.HTTPForbidden()
    if t.is_dir():
        t = t / "index.html"
    if not t.is_file():
        raise web.HTTPNotFound()
    if t.suffix.lower() in (".html", ".htm", ".css"):
        try:
            txt = _rewrite(t.read_text("utf-8"), f"/site/{pid}/")
            ctype = "text/css" if t.suffix.lower() == ".css" else "text/html"
            return web.Response(text=txt, content_type=ctype, charset="utf-8")
        except UnicodeDecodeError:
            pass
    return web.FileResponse(t)


async def img_handler(request):
    f = IMAGES / Path(request.match_info["name"]).name
    if not f.is_file():
        raise web.HTTPNotFound()
    return web.FileResponse(f)


async def home_handler(request):
    return web.Response(text="Hosting bot is running")


# ---------------- واجهة البوت ----------------
MENU = InlineKeyboardMarkup([
    [InlineKeyboardButton("رفع موقع", callback_data="m:site", style="primary"),
     InlineKeyboardButton("رفع ملف بايثون", callback_data="m:py", style="success")],
    [InlineKeyboardButton("رفع ملف zip", callback_data="m:zip", style="danger"),
     InlineKeyboardButton("رفع صور", callback_data="m:img", style="primary")],
    [InlineKeyboardButton("ملفاتي", callback_data="my", style="success")],
    [InlineKeyboardButton("المطور", url="https://t.me/mfathey466", style="danger")],
])
BACK = InlineKeyboardMarkup([[InlineKeyboardButton("رجوع", callback_data="home")]])
WELCOME = ("أهلاً بكم في بوت الاستضافة المدفوع\nالمطور: محمد المصري\n\n"
           "ارفع مواقعك وملفات بايثون وملفات zip والصور، وبعد موافقة المالك يبدأ رفع الملف وتشغيله.\n\n"
           "اختر من اللوحة:")
INFO = {
    "site": "أرسل الآن ملف الموقع:\nملف html أو js أو ملف zip (موقع ثابت أو مشروع Node.js).",
    "py": "أرسل الآن ملف بايثون بصيغة .py وسأثبت المتطلبات وأشغله تلقائيا.",
    "zip": "أرسل الآن ملف zip (موقع أو مشروع بايثون أو Node.js) وسأتعرف عليه وأشغله تلقائيا.",
    "img": "أرسل الآن الصور (كصورة أو كملف للحفاظ على الجودة) وسأعطيك رابطا مباشرا لكل صورة.",
}
ALLOWED = {"site": {"site", "zip"}, "py": {"py"}, "zip": {"zip"}, "img": {"img"}}
LABEL = {"img": "صورة", "py": "ملف بايثون", "zip": "ملف zip", "site": "موقع"}
KIND_AR = {"py": "ملف بايثون", "node": "موقع Node.js", "static": "موقع ثابت", "img": "صورة"}


def classify(ext, photo):
    if photo or ext in IMG_EXT:
        return "img"
    if ext == ".py":
        return "py"
    if ext == ".zip":
        return "zip"
    if ext in (".html", ".htm", ".js"):
        return "site"
    return None


async def edit(qy, text, kb=None):
    try:
        await qy.edit_message_text(text, reply_markup=kb, parse_mode="HTML")
    except BadRequest:
        pass


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("mode", None)
    await update.message.reply_text(WELCOME, reply_markup=MENU)


def progress_text(done, total):
    pct = min(100, int(done * 100 / total)) if total else 0
    filled = pct // 10
    bar = "█" * filled + "░" * (10 - filled)
    return f"جاري استلام الملف\n[{bar}] {pct}%"


async def download_with_progress(bot, telegram_file, dest, message):
    total = telegram_file.file_size or 0
    remote_path = telegram_file.file_path
    url = remote_path if remote_path.startswith("http") else (
        f"https://api.telegram.org/file/bot{bot.token}/{remote_path}")
    await message.edit_text(progress_text(0, total))
    done = 0
    last_pct = -1
    last_update = asyncio.get_running_loop().time()
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=120)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as response:
                response.raise_for_status()
                with open(dest, "wb") as output:
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        output.write(chunk)
                        done += len(chunk)
                        pct = min(100, int(done * 100 / total)) if total else 0
                        now = asyncio.get_running_loop().time()
                        if pct >= last_pct + 5 or now - last_update >= 1.2:
                            await message.edit_text(progress_text(done, total))
                            last_pct, last_update = pct, now
        await message.edit_text(progress_text(total or done, total or done) + "\nاكتمل الاستلام.")
    except Exception:
        Path(dest).unlink(missing_ok=True)
        try:
            await message.edit_text("تعذر استلام الملف. حاول إرساله مرة أخرى.")
        except Exception:
            pass
        raise


async def on_upload(update: Update, context: ContextTypes.DEFAULT_TYPE):
    m, u = update.message, update.effective_user
    mode = context.user_data.get("mode")
    if m.photo:
        tf = m.photo[-1]
        name = f"photo_{uuid.uuid4().hex[:6]}.jpg"
    else:
        tf = m.document
        name = clean_name(tf.file_name)
    ext = Path(name).suffix.lower()
    kind = classify(ext, bool(m.photo))
    if kind is None:
        return await m.reply_text("هذا النوع غير مدعوم. المدعوم: html, js, py, zip, وصور.", reply_markup=MENU)
    if mode and kind not in ALLOWED[mode]:
        return await m.reply_text("هذا الملف لا يناسب القسم المختار.\n" + INFO[mode], reply_markup=BACK)
    if (tf.file_size or 0) > MAX_FILE:
        return await m.reply_text("حجم الملف أكبر من 20MB وهو أقصى حجم يسمح به تيليجرام للبوتات.")
    admin = is_admin(u.id)
    if not admin and q("select count(*) c from projects where user_id=?", (u.id,), one=True)["c"] >= MAX_PER_USER:
        return await m.reply_text("وصلت للحد الأقصى من الملفات، احذف بعضها من «ملفاتي» ثم أعد المحاولة.")
    pid = uuid.uuid4().hex[:8]
    path = UPLOADS / f"{pid}_{name}"
    f = await tf.get_file()
    progress_msg = await m.reply_text("جاري تجهيز استلام الملف...")
    try:
        await download_with_progress(context.bot, f, path, progress_msg)
    except Exception as e:
        log.warning("download failed for %s: %s", name, e)
        return
    uname = f"@{u.username}" if u.username else u.full_name
    q("insert into pending values(?,?,?,?,?,?)",
      (pid, u.id, uname, str(path), name, "ok" if admin else "wait"), commit=True)
    if admin:
        await m.reply_text("جاري الرفع والتشغيل...")
        spawn(deploy(context.bot, pid))
        return
    await m.reply_text("تم استلام ملفك وإرساله للمالك للمراجعة، سيصلك إشعار عند اتخاذ القرار.")
    ids = {OWNER_ID} | {r["user_id"] for r in q("select user_id from admins")}
    cap = (f"طلب رفع جديد\nالمستخدم: {esc(u.full_name)} ({esc(uname)})\nالايدي: <code>{u.id}</code>\n"
           f"النوع: {LABEL[kind]}\nالملف: {esc(name)}")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("موافق", callback_data=f"ok:{pid}", style="success"),
                                InlineKeyboardButton("غير موافق", callback_data=f"no:{pid}", style="danger")]])
    fid = None
    for cid in ids:
        try:
            if fid:
                await context.bot.send_document(cid, fid, caption=cap, parse_mode="HTML", reply_markup=kb)
            else:
                with open(path, "rb") as fh:
                    sent = await context.bot.send_document(cid, fh, filename=name, caption=cap,
                                                           parse_mode="HTML", reply_markup=kb)
                fid = sent.document.file_id
        except Exception as e:
            log.warning("could not notify %s: %s", cid, e)


async def decide(update, context, ok, pid):
    qy = update.callback_query
    u = qy.from_user
    if not is_admin(u.id):
        return await qy.answer("غير مصرح لك", show_alert=True)
    p = q("select * from pending where id=?", (pid,), one=True)
    if not p:
        return await qy.answer("الطلب غير موجود", show_alert=True)
    if p["status"] != "wait":
        return await qy.answer("تم البت في هذا الطلب مسبقا", show_alert=True)
    q("update pending set status=? where id=?", ("ok" if ok else "no", pid), commit=True)
    verdict = "تمت الموافقة" if ok else "تم الرفض"
    try:
        await qy.edit_message_caption(
            caption=(qy.message.caption_html or "") + f"\n\n<b>{verdict}</b> بواسطة {esc(u.full_name)}",
            parse_mode="HTML")
    except BadRequest:
        pass
    await qy.answer(verdict)
    if ok:
        await context.bot.send_message(p["user_id"], f"تمت الموافقة على ملفك ({esc(p['name'])})، جاري الرفع...",
                                       parse_mode="HTML")
        spawn(deploy(context.bot, pid))
    else:
        Path(p["file"]).unlink(missing_ok=True)
        try:
            await context.bot.send_message(p["user_id"], f"تم رفض ملفك ({esc(p['name'])}) من قبل المالك.",
                                           parse_mode="HTML")
        except Exception:
            pass


def project_view(r):
    running = r["status"] == "running"
    state = "شغال" if (running or r["kind"] in ("static", "img")) else "متوقف"
    t = f"<b>{esc(r['name'])}</b>\nالنوع: {KIND_AR[r['kind']]}\nالحالة: {state}"
    pid = r["id"]
    rows = []
    if r["url"]:
        rows.append([InlineKeyboardButton("فتح الرابط", url=r["url"], style="primary")])
    if r["kind"] in ("py", "node"):
        rows.append([InlineKeyboardButton("ايقاف" if running else "تشغيل",
                                          callback_data=f"{'stop' if running else 'run'}:{pid}"),
                     InlineKeyboardButton("السجل", callback_data=f"log:{pid}")])
    rows.append([InlineKeyboardButton("حذف", callback_data=f"del:{pid}")])
    rows.append([InlineKeyboardButton("رجوع", callback_data="my")])
    return t, InlineKeyboardMarkup(rows)


async def on_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    uid = qy.from_user.id
    act, _, arg = qy.data.partition(":")
    if act in ("ok", "no"):
        return await decide(update, context, act == "ok", arg)
    await qy.answer()
    if act == "home":
        context.user_data.pop("mode", None)
        return await edit(qy, WELCOME, MENU)
    if act == "m":
        context.user_data["mode"] = arg
        return await edit(qy, INFO[arg], BACK)
    if act == "my":
        rows = q("select id,name from projects where user_id=? order by rowid desc limit 50", (uid,))
        if not rows:
            return await edit(qy, "لا توجد ملفات مرفوعة بعد.", BACK)
        kb = [[InlineKeyboardButton(r["name"][:40], callback_data=f"v:{r['id']}")] for r in rows]
        kb.append([InlineKeyboardButton("رجوع", callback_data="home")])
        return await edit(qy, "ملفاتك:", InlineKeyboardMarkup(kb))
    r = q("select * from projects where id=?", (arg,), one=True)
    if not r or not (r["user_id"] == uid or is_admin(uid)):
        return await edit(qy, "الملف غير موجود.", BACK)
    if act == "run":
        await start_project(arg)
    elif act == "stop":
        await stop_project(arg)
    elif act == "log":
        return await qy.message.reply_text(f"<pre>{esc(tail(arg) or 'لا يوجد سجل')}</pre>", parse_mode="HTML")
    elif act == "del":
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("نعم احذف", callback_data=f"delok:{arg}"),
                                    InlineKeyboardButton("الغاء", callback_data=f"v:{arg}")]])
        return await edit(qy, f"هل تريد حذف <b>{esc(r['name'])}</b> نهائيا؟", kb)
    elif act == "delok":
        await delete_project(arg)
        return await edit(qy, "تم الحذف.", InlineKeyboardMarkup([[InlineKeyboardButton("ملفاتي", callback_data="my")]]))
    r = q("select * from projects where id=?", (arg,), one=True)
    await edit(qy, *project_view(r))


async def cmd_addadmin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    try:
        uid = int(context.args[0])
    except (IndexError, ValueError):
        return await update.message.reply_text("الاستخدام: /addadmin ايدي_الشخص")
    q("insert or ignore into admins values(?)", (uid,), commit=True)
    await update.message.reply_text("تمت إضافة الأدمن.")


async def cmd_deladmin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    try:
        uid = int(context.args[0])
    except (IndexError, ValueError):
        return await update.message.reply_text("الاستخدام: /deladmin ايدي_الشخص")
    q("delete from admins where user_id=?", (uid,), commit=True)
    await update.message.reply_text("تم حذف الأدمن.")


async def cmd_admins(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    ids = [str(r["user_id"]) for r in q("select user_id from admins")]
    await update.message.reply_text("الأدمنية:\n" + ("\n".join(ids) if ids else "لا يوجد"))


# ---------------- التشغيل ----------------
async def start_web_server():
    """يشغّل سيرفر الويب على أول بورت متاح؛ أي فشل يُسجَّل فقط ولا يوقف البوت."""
    global WEB_PORT
    if DISABLE_WEB:
        log.info("web server disabled via DISABLE_WEB")
        return None
    w = web.Application(client_max_size=50 * 1024 * 1024)
    w.add_routes([web.get("/", home_handler),
                  web.get("/site/{pid}", site_redirect),
                  web.get("/site/{pid}/{tail:.*}", site_handler),
                  web.get("/img/{name}", img_handler)])
    runner = web.AppRunner(w)
    await runner.setup()
    port = WEB_PORT
    for _attempt in range(60):
        try:
            await web.TCPSite(runner, "0.0.0.0", port).start()
            WEB_PORT = port
            log.info("web server on port %s", port)
            return runner
        except OSError as e:
            log.warning("port %s is busy (%s); trying next port", port, e)
            port += 1
    log.warning("no free web port found; bot will run without web server (telegram features still work)")
    try:
        await runner.cleanup()
    except Exception:
        pass
    return None


async def post_init(app):
    global BASE, HOST
    from telegram import BotCommand
    try:
        await app.bot.set_my_commands([BotCommand("start", "بدء استخدام البوت")])
    except Exception as e:
        log.warning("set_my_commands failed (bot continues): %s", e)
    BASE = os.environ.get("BASE_URL", "").rstrip("/")
    runner = None
    try:
        runner = await start_web_server()
    except Exception as e:
        log.warning("web server failed to start (bot continues): %s", e)
        runner = None
    if runner is not None:
        app.bot_data["runner"] = runner
    if not BASE:
        ip = "127.0.0.1"
        if runner is not None:
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3)) as s:
                    async with s.get("https://api.ipify.org") as resp:
                        ip = (await resp.text()).strip()
            except Exception:
                log.warning("could not detect public IP, set BASE_URL")
        BASE = f"http://{ip}:{WEB_PORT}"
    HOST = urlparse(BASE).hostname
    log.info("bot ready, BASE=%s", BASE)
    for r in q("select id from projects where status='running' and kind in ('py','node')"):
        spawn(start_project(r["id"]))


async def post_shutdown(app):
    for pid in list(procs):
        await stop_project(pid, mark=False)
    runner = app.bot_data.get("runner")
    if runner:
        await runner.cleanup()


def main():
    app = (Application.builder().token(TOKEN).post_init(post_init).post_shutdown(post_shutdown)
           .concurrent_updates(True).read_timeout(60).write_timeout(120).connect_timeout(30).build())
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("addadmin", cmd_addadmin))
    app.add_handler(CommandHandler("deladmin", cmd_deladmin))
    app.add_handler(CommandHandler("admins", cmd_admins))
    app.add_handler(CallbackQueryHandler(on_cb))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & (filters.Document.ALL | filters.PHOTO), on_upload))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
