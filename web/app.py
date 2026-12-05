"""Glow Up web page: buttons for the glowup command, with live output.

Every button runs the same command you could type (glowup, glowup <apps>, glowup rollback <app>) and
streams its output. Read-only details (what's waiting, where apps live, snapshots, history) come from
glowup's own files and functions. Only one command runs at a time.
"""
import asyncio, base64, hmac, json, os, re, sys, time
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
import glowup as G  # noqa: E402

GLOWUP = [sys.executable, os.path.join(ROOT, "glowup.py")]
WEB = G.CFG["web"]
ALLOW = {ip.strip() for ip in (os.environ.get("GLOWUP_ALLOW_IPS") or ",".join(WEB.get("allow_ips", []))).split(",") if ip.strip()}
USER = os.environ.get("GLOWUP_USERNAME") or WEB.get("username", "")
PASSWORD = os.environ.get("GLOWUP_PASSWORD") or WEB.get("password", "")
CHECK_EVERY = float(WEB.get("check_every_hours", 6)) * 3600
RUNS = os.path.join(G.DATA, "runs.jsonl")
LEDGER = os.path.join(G.DATA, "history.jsonl")  # versions before/after each run started here
PUBLIC = ("/healthz", "/static/logo.svg")
app = FastAPI(docs_url=None, redoc_url=None)


def cfg():
    """Settings, re-read when the file changes (so edits apply without a restart)."""
    try:
        mt = os.path.getmtime(G.CONFIG)
    except FileNotFoundError:
        mt = 0
    if mt != cfg.mtime:
        G.CFG = G.load_config()
        cfg.mtime = mt
    return G.CFG


cfg.mtime = -1


@app.middleware("http")
async def guard(request: Request, call_next):
    if request.url.path in PUBLIC:
        return await call_next(request)
    if ALLOW and request.client and request.client.host not in ALLOW:
        return JSONResponse({"detail": "Not allowed from this address."}, status_code=403)
    if USER and PASSWORD:
        h = request.headers.get("authorization", "")
        try:
            u, _, p = base64.b64decode(h[6:]).decode().partition(":") if h.startswith("Basic ") else ("", "", "")
        except ValueError:
            u = p = ""
        if not (hmac.compare_digest(u, USER) and hmac.compare_digest(p, PASSWORD)):
            return Response("Login required", status_code=401, headers={"WWW-Authenticate": 'Basic realm="Glow Up"'})
    return await call_next(request)


# ---------------------------------------------------------------- runs (one at a time)
RUN = {"id": 0, "cmd": None, "started": None, "ended": None, "rc": None, "lines": [], "kind": None}
LOCK = asyncio.Lock()
FIELDS = ("id", "cmd", "started", "ended", "rc", "kind")


def save_run():
    os.makedirs(G.DATA, exist_ok=True)
    with open(RUNS, "a") as f:
        f.write(json.dumps({k: RUN[k] for k in (*FIELDS, "lines")}) + "\n")
    lines = open(RUNS).read().splitlines()[-100:]  # keep the last 100 runs
    open(RUNS, "w").write("\n".join(lines) + "\n")


def versions():
    """app → running version(s) from the last check, e.g. "7.0.3" or "db 10.11.20, app 2.1.0"."""
    out = {}
    for a in status()["apps"]:
        sv = [s for s in a.get("services", []) if s.get("version")]
        out[a["name"]] = (sv[0]["version"] if len(sv) == 1 else
                          ", ".join(f'{s["container"]} {s["version"]}' for s in sv)) or None
    return out


LOGLINE = re.compile(r"(\S+ \S+) (OK|FAIL|ROLLBACK) (\S+)\s*(.*)")


def write_ledger(run_id, started, before, after):
    """Pair every log line written during this run with the app's version before and after."""
    rows = []
    try:
        for line in open(G.LOG).read().splitlines()[-200:]:
            m = LOGLINE.match(line)
            if m and time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")) >= int(started):
                a = m.group(3)
                rows.append({"key": line, "run": run_id, "app": a, "from": before.get(a), "to": after.get(a)})
    except FileNotFoundError:
        return
    if rows:
        with open(LEDGER, "a") as f:
            f.write("".join(json.dumps(r) + "\n" for r in rows))


async def run(args, kind):
    if LOCK.locked():
        raise HTTPException(409, f"Already running: {' '.join(RUN['cmd'])}")
    await LOCK.acquire()
    RUN.update(id=int(time.time() * 1000), cmd=["glowup", *args], started=time.time(), ended=None, rc=None, lines=[], kind=kind)

    async def sub(a):
        p = await asyncio.create_subprocess_exec(*GLOWUP, *a, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                                                 env={**os.environ, "PYTHONUNBUFFERED": "1"})
        async for line in p.stdout:
            RUN["lines"].append(line.decode(errors="replace").rstrip("\n"))
        return await p.wait()

    async def go():
        before = versions()
        try:
            RUN["rc"] = await sub(args)
            if kind in ("upgrade", "rollback"):
                # refresh the list so finished upgrades drop off (a failed check doesn't fail the run)
                RUN["lines"] += ["", "↻ Checking for updates so the list is current…"]
                await sub([])
                write_ledger(RUN["id"], RUN["started"], before, versions())
        except Exception as e:
            RUN["lines"].append(f"✗ couldn't run: {e}")
            RUN["rc"] = -1
        finally:
            RUN["ended"] = time.time()
            if kind != "auto":  # automatic checks don't clutter History
                save_run()
            LOCK.release()

    asyncio.create_task(go())
    return {k: RUN[k] for k in ("id", "cmd", "started")}


def status():
    try:
        return json.load(open(G.STATUS))
    except Exception:
        return {"checked": None, "apps": []}


def inventory():
    try:
        return G.inventory()
    except Exception:
        return []


def known(name):
    apps = status()["apps"] or inventory()
    a = next((a for a in apps if a["name"] == name), None)
    if not a:
        raise HTTPException(404, f"No app called {name!r}. Check for updates first.")
    return a


# ---------------------------------------------------------------- pages
@app.get("/")
async def index():
    return FileResponse(os.path.join(HERE, "static", "index.html"))


@app.get("/static/logo.svg")
async def logo():
    return FileResponse(os.path.join(HERE, "static", "logo.svg"), media_type="image/svg+xml")


@app.get("/healthz")
async def healthz():
    return {"ok": True, "version": G.VERSION}


# ---------------------------------------------------------------- setup
@app.get("/api/setup")
async def api_setup():
    c = cfg()
    try:
        pub = await asyncio.to_thread(G.keygen)
    except Exception as e:
        pub = f"(couldn't create a key: {e})"
    return {"configured": bool(c["hosts"]), "config": G.CONFIG, "exists": c["exists"], "pubkey": pub,
            "hosts": c["hosts"], "version": G.VERSION, "login": bool(USER and PASSWORD), "allow": sorted(ALLOW)}


@app.post("/api/doctor")
async def api_doctor():
    cfg()
    return await run(["doctor"], "doctor")


# ---------------------------------------------------------------- API
@app.get("/api/status")
async def api_status():
    c, s = cfg(), status()
    waiting = [a for a in s["apps"] if a.get("update")]
    return {"checked": s["checked"], "waiting": waiting, "total": len(s["apps"]), "configured": bool(c["hosts"]),
            "local": [a["name"] for a in s["apps"] if a.get("local")],
            "errors": [a["name"] for a in s["apps"] if a.get("pull_error")],
            "open": not (USER and PASSWORD) and not ALLOW,
            "running": LOCK.locked(), "run": {k: RUN[k] for k in FIELDS}}


@app.get("/api/run")
async def api_run(since: int = 0):
    return {**{k: RUN[k] for k in FIELDS}, "running": LOCK.locked(), "lines": RUN["lines"][since:], "total": len(RUN["lines"])}


@app.post("/api/check")
async def api_check(auto: int = 0, max_age: int = 3600):
    """auto=1: quiet check, only if the last one is older than max_age seconds and nothing is running."""
    if not cfg()["hosts"]:
        raise HTTPException(409, "Set up your Proxmox hosts first.")
    if auto:
        if LOCK.locked() or time.time() - (status().get("checked") or 0) < max_age:
            return {"checking": False}
        return {**await run([], "auto"), "checking": True}
    return await run([], "check")


async def auto_checker():
    await asyncio.sleep(60)
    while CHECK_EVERY > 0:
        try:
            if cfg()["hosts"] and not LOCK.locked() and time.time() - (status().get("checked") or 0) > CHECK_EVERY:
                await run([], "auto")
        except Exception:
            pass
        await asyncio.sleep(900)


@app.on_event("startup")
async def _start():
    asyncio.create_task(auto_checker())


@app.post("/api/upgrade")
async def api_upgrade(body: dict):
    names = body.get("apps") or []
    if not names:
        raise HTTPException(400, "Pick at least one app.")
    apps = [known(n) for n in names]
    prot = [a["name"] for a in apps if a.get("protected")]
    if prot and not body.get("confirm_protected"):
        raise HTTPException(400, f"Protected: {', '.join(prot)}. Confirm to continue.")
    return await run(names, "upgrade")


@app.post("/api/routine")
async def api_routine():
    names = [a["name"] for a in status()["apps"] if a.get("update") and not a.get("protected") and not a.get("major")]
    if not names:
        raise HTTPException(409, "No routine updates waiting.")
    return await run(names, "upgrade")


@app.get("/api/rollback/{name}")
async def api_rollback_info(name: str):
    a = known(name)
    node, _, ha = await asyncio.to_thread(G.guest_state, a)
    if node and node != a.get("node"):
        a = dict(a, host=G.node_host(node) or a["host"], node=node)
    snap = await asyncio.to_thread(G.last_snapshot, a) if a.get("dataset") else None
    when = None
    m = re.search(r"@upg_(\d{8})_(\d{6})_", snap or "")
    if m:
        when = time.mktime(time.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S"))
    others = [b["name"] for b in inventory() if b["id"] == a["id"] and b["guest"] == a["guest"] and b["name"] != name]
    return {"app": name, "guest": a["guest"], "kind": a["kind"], "id": a["id"], "host": a.get("node") or a["host"], "ha": ha,
            "snapshot": snap.split("@")[1] if snap else None, "taken": when, "others": others}


@app.post("/api/rollback/{name}")
async def api_rollback(name: str, body: dict):
    known(name)
    if not body.get("confirm"):
        raise HTTPException(400, "Confirm the rollback.")
    return await run(["rollback", name], "rollback")


@app.get("/api/apps")
async def api_apps():
    s = {a["name"]: a for a in status()["apps"]}
    return [{**a, **{k: s.get(a["name"], {}).get(k) for k in ("update", "protected", "major", "services")}}
            for a in sorted(inventory(), key=lambda a: a["name"])]


@app.get("/api/history")
async def api_history():
    out, ver = [], {}
    try:
        for l in open(LEDGER):
            r = json.loads(l); ver[r["key"]] = r
    except FileNotFoundError:
        pass
    try:
        for line in open(G.LOG).read().splitlines()[-1000:]:
            m = LOGLINE.match(line)
            if m:
                v = ver.get(line, {})
                out.append({"t": time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")), "what": m.group(2),
                            "app": m.group(3), "detail": m.group(4), "from": v.get("from"), "to": v.get("to"), "run": v.get("run")})
    except FileNotFoundError:
        pass
    runs = []
    try:
        for line in open(RUNS).read().splitlines()[-30:]:
            r = json.loads(line)
            runs.append({k: r[k] for k in FIELDS} | {"lines": r["lines"][-400:]})
    except FileNotFoundError:
        pass
    return {"events": list(reversed(out)), "runs": list(reversed(runs))}
