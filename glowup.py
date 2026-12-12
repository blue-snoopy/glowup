#!/usr/bin/env python3
"""glowup: container upgrades with a do-over, for Docker Compose apps on Proxmox + ZFS.

  glowup                   list apps with an update waiting (pulls new images, restarts nothing)
  glowup <app> [<app>...]  snapshot the guest's disk, pull + recreate, check it comes back up
  glowup safe              upgrade every app with an update that isn't protected
  glowup rollback <app>    restore the guest to its last pre-upgrade snapshot
  glowup apps              show where every app lives
  glowup doctor            check the connection to your Proxmox hosts and settings
  glowup keygen            create the SSH key (if missing) and print the public half
  glowup --notify          one ntfy summary of waiting updates (for cron)
  glowup --json            like `glowup`, as JSON

Apps are Docker Compose projects running inside Proxmox LXCs (reached with `pct exec`)
or VMs (reached with ssh). Before an upgrade, glowup takes a plain ZFS snapshot of the
guest's own disk; a rollback stops the guest and restores that snapshot. Bind mounts
and network shares are never snapshotted or rolled back.

Settings: $GLOWUP_CONFIG (default ~/.config/glowup/config.toml). See config.example.toml.
"""
import concurrent.futures as cf
import json, os, re, shlex, subprocess, sys, time, tomllib

VERSION = "1.0.3"

# ---------------------------------------------------------------- settings
CONFIG = os.path.expanduser(os.environ.get("GLOWUP_CONFIG", "~/.config/glowup/config.toml"))
DATA = os.path.expanduser(os.environ.get("GLOWUP_DATA", "~/.local/state/glowup"))
SSH_DIR = os.path.expanduser(os.environ.get("GLOWUP_SSH_DIR", ""))  # set in the container: /config/ssh

DEFAULT_PROTECTED = [  # a bad upgrade of these can lock you out or lose data: always ask first
    "nextcloud", "immich", "paperless", "vaultwarden", "pihole", "adguardhome", "unbound",
    "caddy", "traefik", "nginx-proxy-manager", "authelia", "authentik", "tinyauth",
    "homeassistant", "home-assistant",
]
DEFAULT_DB_IMAGES = ["postgres", "mariadb", "mysql", "redis", "valkey", "mongo", "couchdb", "meilisearch", "pgvecto"]


def load_config():
    try:
        with open(CONFIG, "rb") as f:
            c = tomllib.load(f)
    except FileNotFoundError:
        c = {}
    px, ap, sn, nt, ssh = (c.get(k, {}) for k in ("proxmox", "apps", "snapshots", "notify", "ssh"))
    return {
        "exists": os.path.exists(CONFIG),
        "hosts": list(px.get("hosts", [])),
        "cluster": px.get("discover_cluster", True),
        "user": ssh.get("user", "root"),
        "key": os.path.expanduser(ssh.get("key", "")),
        "vms": [{"ssh": v["ssh"], "vmid": int(v["vmid"]), "name": v.get("name", "")} for v in c.get("vm", [])],
        "protected": set(ap.get("protected", DEFAULT_PROTECTED)),
        "skip": set(ap.get("skip", [])),
        "db_images": tuple(ap.get("database_images", DEFAULT_DB_IMAGES)),
        "keep": int(sn.get("keep", 3)),
        "ntfy_url": nt.get("ntfy_url", ""),
        "ntfy_token": nt.get("ntfy_token", "") or os.environ.get("GLOWUP_NTFY_TOKEN", ""),
        "page_url": nt.get("page_url", ""),
        "web": c.get("web", {}),
    }


CFG = load_config()
INVENTORY = os.path.join(DATA, "inventory.json")
STATUS = os.path.join(DATA, "status.json")
LOG = os.path.join(DATA, "glowup.log")


def log(msg):
    os.makedirs(DATA, exist_ok=True)
    with open(LOG, "a") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")


# ---------------------------------------------------------------- ssh
def ssh_key():
    if CFG["key"]:
        return CFG["key"]
    if SSH_DIR:
        return os.path.join(SSH_DIR, "id_ed25519")
    return ""


def target(host):
    """'pve1' → 'root@pve1' (unless a user is already given)."""
    return host if "@" in host or not CFG["user"] else f"{CFG['user']}@{host}"


def sh(host, cmd, timeout=900):
    args = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8"]
    if ssh_key():
        args += ["-i", ssh_key(), "-o", "IdentitiesOnly=yes"]
    if SSH_DIR:
        args += ["-o", f"UserKnownHostsFile={os.path.join(SSH_DIR, 'known_hosts')}", "-o", "StrictHostKeyChecking=accept-new"]
    try:
        r = subprocess.run(args + [target(host), cmd], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {timeout}s"
    return r.returncode, r.stdout, r.stderr


def in_guest(app, cmd):
    """Run a shell command inside the app's guest (LXC via pct exec, VM via its own ssh)."""
    if app["kind"] == "lxc":
        return sh(app["host"], f"pct exec {app['id']} -- sh -c {shlex.quote(cmd)}")
    return sh(app["ssh"], cmd)


def keygen():
    key = ssh_key() or os.path.expanduser("~/.ssh/id_ed25519")
    if not os.path.exists(key):
        os.makedirs(os.path.dirname(key), exist_ok=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "glowup", "-f", key], check=True)
    if os.path.exists(key + ".pub"):
        return open(key + ".pub").read().strip()
    return subprocess.run(["ssh-keygen", "-y", "-f", key], capture_output=True, text=True, check=True).stdout.strip()


# ---------------------------------------------------------------- Proxmox nodes and storage
def nodes():
    """{node name: ssh host} for every Proxmox node glowup should scan."""
    out = {}
    for h in CFG["hosts"]:
        rc, name, _ = sh(h, "hostname", timeout=20)
        if rc == 0 and name.strip():
            out[name.strip()] = h
    if CFG["cluster"] and out:
        first = next(iter(out.values()))
        rc, js, _ = sh(first, "pvesh get /cluster/status --output-format json", timeout=30)
        for n in json.loads(js or "[]") if rc == 0 else []:
            if n.get("type") == "node" and n.get("online") and n["name"] not in out and n.get("ip"):
                out[n["name"]] = n["ip"]
    return out


_pools = {}


def zfs_pool(host, storage):
    """Proxmox storage id (e.g. local-zfs) → ZFS dataset (e.g. rpool/data), or '' if it isn't ZFS."""
    if (host, storage) not in _pools:
        rc, js, _ = sh(host, f"pvesh get /storage/{shlex.quote(storage)} --output-format json", timeout=30)
        try:
            s = json.loads(js) if rc == 0 else {}
        except ValueError:
            s = {}
        _pools[(host, storage)] = s.get("pool", "") if s.get("type") == "zfspool" else ""
    return _pools[(host, storage)]


def dataset_of(host, volume):
    """'local-zfs:subvol-221-disk-0' → ('rpool/data/subvol-221-disk-0', 'rpool/data')."""
    if ":" not in volume:
        return "", ""
    storage, vol = volume.split(":", 1)
    pool = zfs_pool(host, storage)
    return (f"{pool}/{vol}", pool) if pool else ("", "")


def node_of(vmid, host):
    rc, js, _ = sh(host, "pvesh get /cluster/resources --type vm --output-format json", timeout=30)
    for g in json.loads(js or "[]") if rc == 0 else []:
        if g.get("vmid") == int(vmid):
            return g["node"], g.get("status"), bool(g.get("hastate"))
    return None, None, False


# ---------------------------------------------------------------- inventory
def discover():
    apps, nmap = [], nodes()

    def lxcs(node, host):
        rc, out, _ = sh(host, "pct list | awk 'NR>1 && $2==\"running\"{print $1}'")

        def one(cid):
            found = []
            rc, cfg, _ = sh(host, f"pct config {cid}")
            name = next((l.split(": ", 1)[1] for l in cfg.splitlines() if l.startswith("hostname:")), cid)
            disk = next((l.split(": ", 1)[1].split(",")[0] for l in cfg.splitlines() if l.startswith("rootfs:")), "")
            ds, pool = dataset_of(host, disk)
            rc, js, _ = sh(host, f"pct exec {cid} -- docker compose ls --format json 2>/dev/null")
            try:
                projects = json.loads(js or "[]")
            except ValueError:
                projects = []
            for p in projects:
                found.append({"name": p["Name"], "kind": "lxc", "host": host, "node": node, "id": int(cid), "guest": name,
                              "file": p["ConfigFiles"].split(",")[0], "dataset": ds, "pool": pool})
            return found

        with cf.ThreadPoolExecutor(8) as ex2:
            return [a for r in ex2.map(one, out.split()) for a in r]

    def vm(v):
        node, _, _ = node_of(v["vmid"], next(iter(nmap.values()))) if nmap else (None, None, False)
        host = nmap.get(node)
        if not host:
            return []
        rc, js, _ = sh(v["ssh"], "docker compose ls --format json 2>/dev/null")
        rc, cfg, _ = sh(host, f"qm config {v['vmid']}")
        disks = [l.split(": ", 1)[1].split(",")[0] for l in cfg.splitlines()
                 if re.match(r"(scsi|virtio|sata|ide)\d+:", l) and "media=cdrom" not in l]
        ds, pool = dataset_of(host, disks[0]) if disks else ("", "")
        try:
            projects = json.loads(js or "[]")
        except ValueError:
            projects = []
        return [{"name": p["Name"], "kind": "vm", "host": host, "node": node, "id": v["vmid"], "guest": v["name"] or re.sub(r"^ssh://|:\d+$", "", v["ssh"]).split("@")[-1],
                 "ssh": v["ssh"], "file": p["ConfigFiles"].split(",")[0], "dataset": ds, "pool": pool, "disks": len(disks)}
                for p in projects]

    with cf.ThreadPoolExecutor(4) as ex:
        jobs = [ex.submit(lxcs, n, h) for n, h in nmap.items()] + [ex.submit(vm, v) for v in CFG["vms"]]
        for j in jobs:
            apps += j.result()
    apps = [a for a in apps if a["name"] not in CFG["skip"]]
    dup = {a["name"] for a in apps if sum(b["name"] == a["name"] for b in apps) > 1}
    for a in apps:  # same project name in two guests → name@guest
        if a["name"] in dup:
            a["name"] = f"{a['name']}@{a['guest'].removeprefix('lxc-')}"
    for a in apps:
        a["dir"] = os.path.dirname(a["file"])
    os.makedirs(DATA, exist_ok=True)
    json.dump({"nodes": nmap, "apps": apps}, open(INVENTORY, "w"), indent=1)
    return apps


def inventory(refresh=False):
    if not refresh and os.path.exists(INVENTORY) and time.time() - os.path.getmtime(INVENTORY) < 86400:
        return json.load(open(INVENTORY))["apps"]
    return discover()


def node_host(node):
    try:
        return json.load(open(INVENTORY))["nodes"].get(node)
    except (FileNotFoundError, ValueError, KeyError):
        return None


def find(apps, name):
    m = [a for a in apps if a["name"] == name] or [a for a in apps if name in a["name"]]
    if len(m) != 1:
        m2 = [a for a in discover() if a["name"] == name]
        if len(m2) == 1:
            return m2[0]
        sys.exit(f"'{name}': " + ("no such app" if not m else "matches " + ", ".join(a["name"] for a in m)))
    return m[0]


def compose(app):
    return f"cd {shlex.quote(app['dir'])} && docker compose -f {shlex.quote(app['file'])}"


# ---------------------------------------------------------------- checks
CHECK = r'''S=$({c} ps --services --status running | xargs)
[ -z "$S" ] && exit 0
{c} pull -q --ignore-buildable $S >/dev/null 2>&1; rc=$?
for id in $({c} ps -q $S); do
  n=$(docker inspect -f '{{{{.Name}}}}' $id | tr -d /); img=$(docker inspect -f '{{{{.Config.Image}}}}' $id)
  run=$(docker inspect -f '{{{{.Image}}}}' $id); new=$(docker image inspect -f '{{{{.Id}}}}' "$img" 2>/dev/null)
  # containerd image store: a container can record the platform image's id while the tag's id is the
  # multi-arch index, so equal images get different ids. Same creation time + layers = same image.
  if [ -n "$new" ] && [ "$run" != "$new" ]; then
    fp='{{{{.Created}}}} {{{{.RootFS.Layers}}}}'
    [ "$(docker image inspect -f "$fp" "$run" 2>/dev/null)" = "$(docker image inspect -f "$fp" "$img" 2>/dev/null)" ] && new=$run
  fi
  rv=$(docker inspect -f '{{{{index .Config.Labels "org.opencontainers.image.version"}}}}' $id 2>/dev/null)
  nv=$(docker image inspect -f '{{{{index .Config.Labels "org.opencontainers.image.version"}}}}' "$img" 2>/dev/null)
  echo "$n|$img|$run|$new|$rv|$nv"
done; exit $rc'''


def check(app):
    rc, out, err = in_guest(app, CHECK.format(c=compose(app)))
    svcs = []
    for line in out.splitlines():
        p = line.split("|")
        if len(p) >= 4:
            ver = lambda v: "" if not v or v == "<no value>" else v.strip()
            cur, new = (ver(p[4]), ver(p[5])) if len(p) >= 6 else ("", "")
            svcs.append({"container": p[0], "image": p[1], "update": bool(p[3]) and p[2] != p[3],
                         "version": cur, "new_version": new, "major": is_major(cur, new)})
    app["services"] = svcs
    app["update"] = any(s["update"] for s in svcs)
    # images built locally (tagged localhost/...) have nothing to pull; rebuild those yourself
    app["local"] = bool(svcs) and all(s["image"].startswith("localhost/") for s in svcs)
    app["pull_error"] = rc != 0 and not app["local"]
    app["protected"] = protected_reason(app)
    return app


def is_major(cur, new):
    """True when the first version number goes up (6.4.4 → 7.0.3). Unknown or non-numeric → False."""
    def first(v):
        m = re.match(r"[vV]?(\d+)", v or "")
        return int(m.group(1)) if m else None
    a, b = first(cur), first(new)
    return a is not None and b is not None and b > a


def protected_reason(app):
    base = app["name"].split("@")[0]
    if base in CFG["protected"]:
        return "protected app"
    dbs = [s["image"].split("/")[-1].split(":")[0] for s in app.get("services", [])
           if any(d in s["image"] for d in CFG["db_images"])]
    return f"has database ({', '.join(sorted(set(dbs)))})" if dbs else ""


def check_all(apps):
    with cf.ThreadPoolExecutor(4) as ex:
        apps = list(ex.map(check, apps))
    for a in apps:
        a["major"] = any(s.get("major") for s in a["services"] if s["update"])
    os.makedirs(DATA, exist_ok=True)
    tmp = STATUS + ".tmp"
    json.dump({"checked": time.time(), "apps": apps}, open(tmp, "w"), indent=1)
    os.replace(tmp, STATUS)
    return apps


def vers(s):
    """'6.4.4 → 7.0.3' for an updated service, or '' if the image has no version label."""
    if s.get("version") and s.get("new_version") and s["version"] != s["new_version"]:
        return f"{s['version']} → {s['new_version']}"
    return s.get("new_version") or ""


# ---------------------------------------------------------------- snapshots
def snap_name(app):
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in app["name"])  # no @ in ZFS snapshot names
    return f"upg_{time.strftime('%Y%m%d_%H%M%S')}_{safe}"


def snapshot(app):
    if not app.get("dataset"):
        raise RuntimeError("the guest's disk isn't on ZFS storage, so it can't be snapshotted; not upgrading")
    if app.get("disks", 1) > 1:
        raise RuntimeError("the VM has more than one disk; glowup only snapshots single-disk VMs; not upgrading")
    name = snap_name(app)
    rc, _, err = sh(app["host"], f"zfs snapshot {shlex.quote(app['dataset'] + '@' + name)}")
    if rc:
        raise RuntimeError(f"snapshot failed: {err.strip()}")
    rc, out, _ = sh(app["host"], f"zfs list -H -t snapshot -o name -s creation {shlex.quote(app['dataset'])}")
    for s in [s for s in out.split() if "@upg_" in s][:-CFG["keep"]]:  # keep the newest N
        sh(app["host"], f"zfs destroy {shlex.quote(s)}")
    return name


def last_snapshot(app):
    rc, out, _ = sh(app["host"], f"zfs list -H -t snapshot -o name -s creation {shlex.quote(app['dataset'])}")
    s = [x for x in out.split() if "@upg_" in x]
    return s[-1] if s else None


# ---------------------------------------------------------------- actions
def wait_healthy(app, svcs, timeout=180):
    rows = []
    end = time.time() + timeout
    while time.time() < end:
        rc, out, _ = in_guest(app, f"{compose(app)} ps -a --format '{{{{.Service}}}}|{{{{.Name}}}}|{{{{.State}}}}|{{{{.Health}}}}'")
        rows = [l.split("|")[1:] for l in out.splitlines() if l.count("|") == 3 and l.split("|")[0] in svcs]
        bad = [r for r in rows if r[1] != "running" or r[2] in ("unhealthy",)]
        starting = [r for r in rows if r[2] == "starting"]
        if rows and not bad and not starting:
            return True, rows
        if any(r[1] in ("exited", "dead", "restarting") for r in rows) and time.time() > end - timeout + 45:
            return False, rows
        time.sleep(5)
    return False, rows


def upgrade(app):
    print(f"→ {app['name']} ({app['guest']} {app['kind'].upper()} {app['id']} on {app.get('node') or app['host']})")
    try:
        snap = snapshot(app)
    except RuntimeError as e:
        print(f"  ✗ {e} (nothing changed)")
        log(f"FAIL {app['name']} {e}")
        return False
    print(f"  snapshot {snap}")
    c = compose(app)
    rc, out, err = in_guest(app, f'S=$({c} ps --services --status running | xargs); [ -n "$S" ] || {{ echo "nothing running"; exit 1; }}; '
                                 f'echo "services: $S"; {c} pull -q --ignore-buildable $S && {c} up -d --no-deps $S 2>&1')
    if rc:
        print(f"  ✗ pull/up failed:\n{(out + err).strip()[-800:]}")
        log(f"FAIL {app['name']} pull/up rc={rc} snap={snap}")
        print(f"  roll back with: glowup rollback {app['name']}")
        return False
    svcs = next((l.split(": ", 1)[1].split() for l in out.splitlines() if l.startswith("services: ")), [])
    ok, rows = wait_healthy(app, svcs)
    for r in rows:
        print(f"  {'✓' if r[1] == 'running' and r[2] != 'unhealthy' else '✗'} {r[0]}: {r[1]}{' (' + r[2] + ')' if r[2] else ''}")
    if not ok:
        print(f"  ✗ {app['name']} didn't come up cleanly. Roll back with: glowup rollback {app['name']}")
        log(f"FAIL {app['name']} unhealthy snap={snap}")
        return False
    in_guest(app, "docker image prune -f >/dev/null 2>&1")
    log(f"OK {app['name']} snap={snap}")
    print(f"  ✓ {app['name']} upgraded")
    return True


def guest_state(app):
    """Which node the guest runs on now (HA can move it), its status, and whether HA manages it."""
    return node_of(app["id"], app["host"])


def wait_status(app, want, timeout=240):
    end = time.time() + timeout
    while time.time() < end:
        _, status, _ = guest_state(app)
        if status == want:
            return True
        time.sleep(5)
    return False


def rollback(app):
    node, _, ha = guest_state(app)
    if node and node != app.get("node"):
        host = node_host(node)  # HA moved it since the last scan
        if not host:
            sys.exit(f"{app['name']}: the guest is now on {node}, which glowup can't reach. Add it to [proxmox] hosts.")
        app = dict(app, host=host, node=node)
    snap = last_snapshot(app)
    if not snap:
        sys.exit(f"{app['name']}: no pre-upgrade snapshot found on {app.get('node') or app['host']}")
    others = [a["name"] for a in inventory() if a["id"] == app["id"] and a["guest"] == app["guest"] and a["name"] != app["name"]]
    print(f"Rolling back {app['guest']} ({app['kind'].upper()} {app['id']} on {app.get('node') or app['host']}) to {snap.split('@')[1]}")
    if others:
        print(f"  note: also rolls back {', '.join(others)} (same guest)")
    sid = f"{'ct' if app['kind'] == 'lxc' else 'vm'}:{app['id']}"
    if ha:
        # under HA, pct/qm stop is only a request; HA would restart the guest mid-rollback
        sh(app["host"], f"ha-manager set {sid} --state stopped")
    else:
        sh(app["host"], f"pct stop {app['id']}" if app["kind"] == "lxc" else f"qm shutdown {app['id']} --timeout 180")
    if not wait_status(app, "stopped"):
        sys.exit("  ✗ the guest didn't stop; nothing rolled back")
    rc, _, err = sh(app["host"], f"zfs rollback -r {shlex.quote(snap)}")
    if rc:
        print(f"  ✗ rollback failed: {err.strip()}")
    # `rollback -r` deletes the newer replication snapshot, so a replica on another node no longer
    # shares a base with this disk. Remove that stale replica; the replication job then does a full sync.
    rc2, out, _ = sh(app["host"], "pvesr list --output-format json")
    jobs = json.loads(out or "[]") if rc2 == 0 else []
    for job in jobs:
        if str(job.get("guest")) == str(app["id"]) and not rc and job["target"] != app.get("node") and app.get("pool"):
            tgt = node_host(job["target"])
            if not tgt:
                print(f"  ✗ can't reach {job['target']} to clear its stale replica; replication will report an error")
                continue
            pool = app["pool"]
            rcd, _, e = sh(tgt, f"zfs list -H -o name -r {shlex.quote(pool)} | grep -E '^{re.escape(pool)}/(vm|subvol)-{int(app['id'])}-' "
                                f"| xargs -r -n1 zfs destroy -r")
            print(f"  {'✓ cleared stale replica on ' + job['target'] if not rcd else '✗ clearing the replica on ' + job['target'] + ' failed: ' + e.strip()}")
    sh(app["host"], f"ha-manager set {sid} --state started" if ha else
       (f"pct start {app['id']}" if app["kind"] == "lxc" else f"qm start {app['id']}"))
    if rc:
        sys.exit("  the guest was restarted unchanged")
    synced = False
    for job in jobs:
        if str(job.get("guest")) == str(app["id"]):
            sh(app["host"], f"pvesr schedule-now {shlex.quote(job['id'])}")
            synced = True
    log(f"ROLLBACK {app['name']} to {snap}")
    print("  ✓ restored and started" + (" (replication resyncing)" if synced else ""))


# ---------------------------------------------------------------- notify, doctor
def summary_text(apps):
    upd = [a for a in apps if a["update"]]
    if not upd:
        return None
    lines = []
    for a in sorted(upd, key=lambda a: (bool(a["protected"]), a["name"])):
        imgs = ", ".join(s["image"].split("/")[-1] for s in a["services"] if s["update"])
        lines.append(f"{'🔒' if a['protected'] else '•'} {a['name']}: {imgs}")
    lines.append("")
    lines.append(f"Upgrade them at {CFG['page_url']}" if CFG["page_url"] else "Run `glowup` to see them.")
    return "\n".join(lines)


def notify(apps):
    txt = summary_text(apps)
    if not txt or not CFG["ntfy_url"]:
        return
    n = sum(1 for a in apps if a["update"])
    hdr = ["-H", f"Title: {n} container update{'s' if n != 1 else ''} waiting", "-H", "Tags: package", "-H", "Priority: 2"]
    if CFG["ntfy_token"]:
        hdr += ["-H", f"Authorization: Bearer {CFG['ntfy_token']}"]
    if CFG["page_url"]:
        hdr += ["-H", f"Click: {CFG['page_url']}"]
    subprocess.run(["curl", "-s", "-m", "15", "-o", "/dev/null", *hdr, "--data-binary", txt, CFG["ntfy_url"]])


def doctor():
    """Print what works and what doesn't. Returns True when glowup can do its job."""
    ok = True
    print(f"glowup {VERSION}\nsettings: {CONFIG} ({'found' if CFG['exists'] else 'MISSING'})\ndata:     {DATA}")
    if ssh_key():
        print(f"ssh key:  {ssh_key()} ({'found' if os.path.exists(ssh_key()) else 'MISSING: run glowup keygen'})")
    if not CFG["hosts"]:
        print("✗ no Proxmox hosts set: add them under [proxmox] hosts")
        return False
    for h in CFG["hosts"]:
        rc, out, err = sh(h, "hostname && command -v pct qm zfs pvesh | wc -l", timeout=20)
        lines = out.split()
        if rc != 0:
            ok = False
            print(f"✗ {target(h)}: can't connect ({(err.strip().splitlines() or ['?'])[-1]})")
        elif len(lines) < 2 or lines[1] != "4":
            ok = False
            print(f"✗ {target(h)} ({lines[0] if lines else '?'}): connected, but this doesn't look like a Proxmox host as root")
        else:
            print(f"✓ {target(h)}: Proxmox node {lines[0]}")
    nm = nodes()
    extra = [n for n, h in nm.items() if h not in CFG["hosts"]]
    if extra:
        print(f"✓ cluster: also scanning {', '.join(extra)}")
        for n in extra:
            rc, _, err = sh(nm[n], "true", timeout=20)
            if rc:
                ok = False
                print(f"✗ {n} ({target(nm[n])}): can't connect; add your key there too")
    for v in CFG["vms"]:
        rc, _, err = sh(v["ssh"], "docker compose version >/dev/null && echo ok", timeout=20)
        print(f"{'✓' if rc == 0 else '✗'} VM {v['vmid']} via {target(v['ssh'])}" + ("" if rc == 0 else f": {(err.strip().splitlines() or ['no docker compose'])[-1]}"))
        ok &= rc == 0
    if ok:
        apps = discover()
        nozfs = sorted({a["guest"] for a in apps if not a["dataset"]})
        print(f"✓ found {len(apps)} compose apps in {len({(a['host'], a['id']) for a in apps})} guests")
        if nozfs:
            print(f"! not on ZFS (can be listed, not upgraded): {', '.join(nozfs)}")
    return ok


# ---------------------------------------------------------------- main
def main():
    args = sys.argv[1:]
    if args and args[0] in ("-h", "--help", "help"):
        print(__doc__); return
    if args in (["--version"], ["version"]):
        print(VERSION); return
    if args == ["keygen"]:
        print(keygen()); return
    if args == ["doctor"]:
        sys.exit(0 if doctor() else 1)
    if not CFG["hosts"]:
        sys.exit(f"No Proxmox hosts set up yet. Add them to {CONFIG} (see config.example.toml), then run `glowup doctor`.")
    if args == ["apps"]:
        for a in sorted(inventory(True), key=lambda a: a["name"]):
            print(f"{a['name']:22} {a['guest']:20} {a['kind']} {a['id']:<4} {a.get('node') or a['host']:13} {a['dir']}")
        return
    if not args or args in (["--notify"], ["--json"]):
        apps = check_all(inventory(True))
        if args == ["--notify"]:
            notify(apps); return
        if args == ["--json"]:
            print(json.dumps({"checked": time.time(), "apps": apps})); return
        upd = [a for a in apps if a["update"]]
        errs = [a["name"] for a in apps if a["pull_error"]]
        if not upd:
            print("Everything is up to date.")
        for a in sorted(upd, key=lambda a: (bool(a["protected"]), a["name"])):
            imgs = ", ".join(s["image"] + (f" ({vers(s)})" if vers(s) else "") for s in a["services"] if s["update"])
            print(f"{'PROTECTED ' if a['protected'] else 'MAJOR     ' if a['major'] else 'update    '} {a['name']:20} {imgs}"
                  + (f"   [{a['protected']}]" if a["protected"] else ""))
        local = [a["name"] for a in apps if a.get("local")]
        if local:
            print(f"\nlocally built images, not checked: {', '.join(local)}")
        if errs:
            print(f"\ncouldn't check (pull failed): {', '.join(errs)}")
        return
    if args[0] == "rollback" and len(args) == 2:
        rollback(find(inventory(), args[1])); return
    if args == ["safe"]:
        todo = [a for a in check_all(inventory(True)) if a["update"] and not a["protected"]]
        if not todo:
            print("No unprotected updates waiting."); return
        print("Upgrading: " + ", ".join(a["name"] for a in todo))
        res = {a["name"]: upgrade(a) for a in todo}
        bad = [k for k, v in res.items() if not v]
        print(f"\nDone: {sum(res.values())} ok" + (f", FAILED: {', '.join(bad)}" if bad else ""))
        return
    apps = inventory()
    for name in args:
        upgrade(find(apps, name))


if __name__ == "__main__":
    main()
