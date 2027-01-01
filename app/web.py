"""Web page for netboot. Runs the same commands as ./netboot, behind a password."""

import base64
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
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

import mcp_api
import server as nb
import settings

PORT = int(os.environ.get("UI_PORT") or 8070)
HERE = Path(__file__).parent
UPLOADS = nb.DATA / "uploads"
NAMES = nb.DATA / "names.json"
LOCK = threading.Lock()
ARMING = threading.Lock()
TASK = {"id": 0, "title": "", "running": False, "ok": True, "lines": []}
RELEASES = {"time": 0, "list": []}


class Problem(Exception):
    """Shown to the person as is."""


def secret(setting, filename, label):
    p = os.environ.get(setting, "")
    if p:
        return p.encode()
    f = nb.DATA / filename
    if not f.exists():
        f.touch(mode=0o600)
        f.write_text(secrets.token_urlsafe(18) + "\n")
    p = f.read_text().strip()
    print(f"{label}: {p}   (set {setting} in .env to choose your own)", flush=True)
    return p.encode()


def cli(*args, **env):
    return subprocess.Popen(
        [sys.executable, str(HERE / "server.py"), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env={**os.environ, "PYTHONUNBUFFERED": "1", **env},
    )


def run(*args):
    p = cli(*args)
    out = p.communicate(timeout=120)[0].strip()
    if p.returncode:
        raise Problem(out.splitlines()[-1].removeprefix("error: ") if out else "the command failed")
    return out


def start_task(title, *args, after=None, **env):
    with LOCK:
        if TASK["running"]:
            raise Problem(f"Still busy: {TASK['title']}")
        TASK.update(id=TASK["id"] + 1, title=title, running=True, ok=True, lines=[])

    def work():
        rc = 1
        try:
            p = cli(*args, **env)
            for line in p.stdout:
                TASK["lines"] = (TASK["lines"] + [line.rstrip()])[-50:]
            rc = p.wait()
        finally:
            if after:
                after()
            TASK.update(running=False, ok=rc == 0)

    threading.Thread(target=work, daemon=True).start()


def releases():
    if time.time() - RELEASES["time"] > 300:
        try:
            found = nb.api("/releases?per_page=30") or []
        except (SystemExit, OSError) as e:
            raise Problem(f"Can't reach GitHub: {e}") from None
        RELEASES["list"] = sorted(
            (
                {"tag": r["tag_name"], "date": r["published_at"][:10], "pre": r["prerelease"], "mb": a["size"] >> 20}
                for r in found
                if r.get("published_at") and (a := nb.pick_asset(r, "full"))
            ),
            key=lambda r: r["date"],
            reverse=True,
        )
        RELEASES["time"] = time.time()
    return RELEASES["list"]


def state():
    nb.read_tftp_log()
    names = nb.read_json(NAMES, {})
    pis = {}
    for f in nb.SEEN.glob("*.json"):
        if j := nb.read_json(f):
            pis[f.stem] = {"ip": j["ip"], "seen": j["time"], "host": j.get("host", "")}
    for f in nb.JOBS.glob("*.json"):
        if j := nb.read_json(f):
            pis.setdefault(f.stem, {}).update({k: j[k] for k in ("armed", "state", "detail", "image", "time")}, label=j["label"])
            pis[f.stem]["remote"] = j.get("remote", False)
            pis[f.stem]["log"] = (nb.DATA / "logs" / f"{f.stem}.log").exists()
    for s in names:
        pis.setdefault(s, {})
    for s, p in pis.items():
        u = nb.upgrade_state(s)
        p["upgrade"] = {"ready": u.get("ready", False), **{k: u.get(k, "") for k in ("state", "detail", "time")}}
        p["upgrade"]["log"] = (nb.DATA / "logs" / f"{s}.upgrade.log").exists()
    default = nb.default_image()
    script = nb.CUSTOM / "customize.sh"
    problem = ""
    try:
        keys = [nb.key_name(k) for k in nb.custom_keys()]
        has_password = bool(nb.password_hash())
    except ValueError as e:
        keys, has_password, problem = [], False, str(e)
    keyfile = nb.CUSTOM / "authorized_keys"
    return {
        "server": f"{nb.SERVER}:{nb.PORT}",
        "dhcp": {
            "here": settings.dhcp_here(),
            "problem": settings.DHCP_PROBLEM.read_text().strip() if settings.DHCP_PROBLEM.exists() else "",
        },
        "free": shutil.disk_usage(nb.DATA).free,
        "pis": [
            {"serial": s, "name": names.get(s) or (p.get("label") if p.get("label") != s else "") or p.get("host", ""), **p}
            for s, p in sorted(pis.items())
        ],
        "images": [
            {
                "name": n,
                "added": m["added"],
                "origin": m["origin"],
                "default": n == default,
                "bytes": (nb.IMAGES / f"{n}.img.gz").stat().st_size,
            }
            for n, m in nb.images().items()
            if (nb.IMAGES / f"{n}.img.gz").exists()
        ],
        "drop": sorted(p.name for p in nb.DROP.glob("*") if re.search(r"\.(img|gz|xz|zip)$", p.name)),
        "custom": {
            "keys": keys,
            "keytext": keyfile.read_text() if keyfile.is_file() else "",
            "password": has_password,
            "files": nb.custom_files(),
            "script": script.read_text() if script.is_file() else "",
            "problem": problem,
            "remote": nb.remote_start_on(),
            "upgrade": nb.remote_upgrade_on(),
        },
        "task": TASK,
    }


def need(body, key, pattern):
    v = body.get(key)
    if not isinstance(v, str) or not pattern.fullmatch(v):
        raise Problem(f"Bad {key}")
    return v


def known_image(body):
    n = need(body, "image", nb.NAME)
    if n not in nb.images():
        raise Problem(f"{n} isn't on this server")
    return n


def need_serials(body):
    """Several Pis at once. Only ones in the list, so a stale page or a typo can't reach others."""
    v = body.get("serials")
    if not isinstance(v, list) or not v or not all(isinstance(s, str) and nb.SERIAL.fullmatch(s) for s in v):
        raise Problem("Bad serials")
    pis = {p["serial"]: p for p in state()["pis"]}
    if unknown := [s for s in v if s not in pis]:
        raise Problem(f"Not in the list: {', '.join(unknown)}. Nothing was changed")
    return [pis[s] for s in dict.fromkeys(v)]


def each(pis, work, at_once=1):
    """Run work(serial) for every Pi. One failure doesn't stop the others."""

    def one(p):
        try:
            work(p["serial"])
            return {"serial": p["serial"], "ok": True, "error": ""}
        except (Problem, OSError, subprocess.SubprocessError) as e:
            return {"serial": p["serial"], "ok": False, "error": str(e)}

    with ThreadPoolExecutor(at_once) as pool:
        return list(pool.map(one, pis))


def arm_one(s, image):
    name = nb.read_json(NAMES, {}).get(s)
    run("arm", s, "--image", image, *(["--name", name] if name else []))


def arm_many(b):
    image = known_image(b)
    with ARMING:
        pis = need_serials(b)
        # Arming again replaces the job, which would cut off an install under way.
        if armed := [p["name"] or p["serial"] for p in pis if p.get("armed")]:
            raise Problem(f"Already armed: {', '.join(armed)}. Nothing was changed")
        if busy := [p["name"] or p["serial"] for p in pis if p["upgrade"]["state"] == "running"]:
            raise Problem(f"Upgrading now: {', '.join(busy)}. Nothing was changed")
        return each(pis, lambda s: arm_one(s, image))


def start_many(b):
    pis = need_serials(b)
    writing = {p["serial"] for p in pis if p.get("armed") and p.get("state") == "writing"}

    def work(s):
        if s in writing:
            raise Problem(f"{s} is already being installed")
        run("start", s)

    # A Pi that's off takes 8 seconds to give up on, so don't wait for them in turn.
    return each(pis, work, at_once=16)


def write_custom(name, text):
    f = nb.CUSTOM / name
    if text.strip():
        f.write_text(text.replace("\r\n", "\n").rstrip("\n") + "\n")
    else:
        f.unlink(missing_ok=True)


def action(what, b):
    """Do what the page asked. Actions on several Pis return a result for each."""
    if what == "add":
        tag = need(b, "tag", nb.NAME)
        start_task(f"Adding {tag}", "add", tag)
    elif what == "add-drop":
        name = need(b, "file", re.compile(r"[^/\\\0]+"))
        if name not in state()["drop"]:
            raise Problem(f"{name} isn't in the drop folder")
        start_task(f"Adding {name}", "add", name, "--as", need(b, "as", nb.NAME))
    elif what == "rebuild":
        start_task("Rebuilding the installer", "build-installer", known_image(b))
    elif what == "default":
        run("default", known_image(b))
    elif what == "remove":
        run("remove", known_image(b))
    elif what == "arm":
        arm_one(need(b, "serial", nb.SERIAL), known_image(b))
    elif what == "arm-many":
        return arm_many(b)
    elif what == "start-many":
        return start_many(b)
    elif what == "disarm-many":
        return each(need_serials(b), lambda s: run("disarm", s))
    elif what == "disarm":
        run("disarm", need(b, "serial", nb.SERIAL))
    elif what == "name":
        s, name = need(b, "serial", nb.SERIAL), b.get("name", "")
        if name and not (isinstance(name, str) and nb.NAME.fullmatch(name) and len(name) < 64):
            raise Problem("Use letters, digits, dots, dashes and underscores in names")
        with LOCK:
            names = nb.read_json(NAMES, {})
            names[s] = name
            nb.write_json(NAMES, names)
    elif what == "forget":
        s = need(b, "serial", nb.SERIAL)
        if (nb.read_json(nb.JOBS / f"{s}.json") or {}).get("armed"):
            raise Problem("Disarm it first")
        with LOCK:
            names = nb.read_json(NAMES, {})
            names.pop(s, None)
            nb.write_json(NAMES, names)
        for d in (nb.JOBS, nb.SEEN, nb.UPGRADES):
            (d / f"{s}.json").unlink(missing_ok=True)
    elif what == "start":
        run("start", need(b, "serial", nb.SERIAL))
    elif what == "remote-start":
        nb.set_remote_start(b.get("on") is True)
    elif what == "upgrade":
        run("upgrade", need(b, "serial", nb.SERIAL))
    elif what == "remote-upgrade":
        nb.set_remote_upgrade(b.get("on") is True)
    elif what in ("keys", "script", "password"):
        text = b.get("text")
        if not isinstance(text, str):
            raise Problem("Nothing to save")
        try:
            if what == "password":
                nb.set_password(text)
            elif what == "keys":
                nb.parse_keys(text)
                write_custom("authorized_keys", text)
            else:
                write_custom("customize.sh", text)
        except ValueError as e:
            raise Problem(str(e)) from None
    else:
        raise Problem("Unknown action")
    return None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        if "/api/state" not in str(args[0]):
            print(nb.now(), self.client_address[0], fmt % args, flush=True)

    def reply(self, code, body, ctype="application/json", **headers):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        for k, v in {
            "Content-Type": ctype,
            "Content-Length": str(len(data)),
            "Cache-Control": "no-store",
            "X-Frame-Options": "DENY",
            "X-Content-Type-Options": "nosniff",
            **headers,
        }.items():
            self.send_header(k.replace("_", "-"), v)
        self.end_headers()
        self.wfile.write(data)

    def allowed(self):
        given = self.headers.get("Authorization", "")
        try:
            pw = base64.b64decode(given.removeprefix("Basic ")).partition(b":")[2]
        except ValueError:
            pw = b""
        if given.startswith("Basic ") and hmac.compare_digest(pw, PASSWORD):
            return True
        if given:
            time.sleep(1)
        self.reply(401, {"error": "Password needed"}, WWW_Authenticate='Basic realm="WLAN Pi netboot", charset="UTF-8"')
        return False

    def do_GET(self):
        if self.path == "/mcp":
            return self.reply(405, {"error": "POST only"}, Allow="POST")
        if not self.allowed():
            return
        try:
            if self.path == "/":
                return self.reply(
                    200,
                    (HERE / "ui.html").read_bytes(),
                    "text/html; charset=utf-8",
                    Content_Security_Policy="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; img-src data:; form-action 'none'; base-uri 'none'",
                )
            if self.path == "/api/state":
                return self.reply(200, state())
            if self.path == "/api/releases":
                return self.reply(200, releases())
            m = re.fullmatch(r"/api/log/([0-9a-f]{8}(\.upgrade)?)", self.path)
            f = m and nb.DATA / "logs" / f"{m[1]}.log"
            if f and f.exists():
                return self.reply(200, f.read_bytes(), "text/plain; charset=utf-8")
            self.reply(404, {"error": "Not found"})
        except Problem as e:
            self.reply(502, {"error": str(e)})

    # Browsers won't send this header from another site without asking first,
    # so a page elsewhere can't arm a Pi using a saved password.
    def same_site(self):
        if self.headers.get("X-Netboot") == "1":
            return True
        self.reply(403, {"error": "Use the web page"})
        return False

    def mcp(self):
        """Stateless MCP over HTTP, so a gateway needn't keep a session."""
        given = self.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(given, b"Bearer " + MCP_TOKEN):
            time.sleep(1)
            return self.reply(401, {"error": "MCP token needed"}, WWW_Authenticate="Bearer")
        try:
            n = int(self.headers.get("Content-Length") or 0)
            msg = json.loads(self.rfile.read(n)) if n <= 1 << 20 else None
        except ValueError:
            msg = None
        if not isinstance(msg, dict):
            return self.reply(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "send one JSON-RPC message"}})
        answer = mcp_api.handle(msg, sys.modules["__main__"])
        self.reply(200, answer) if answer else self.reply(202, b"")

    def do_POST(self):
        if self.path == "/mcp":
            return self.mcp()
        if not self.allowed() or not self.same_site():
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 1 << 20:
                raise Problem("Too large")
            body = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(body, dict):
                raise Problem("Bad request")
            results = action(self.path.removeprefix("/api/"), body)
            self.reply(200, {**state(), "results": results})
        except (Problem, ValueError, subprocess.SubprocessError) as e:
            self.reply(400, {"error": str(e)})

    def do_PUT(self):
        """Upload an image: the body is the file."""
        if not self.allowed() or not self.same_site():
            return
        part = None
        try:
            name = unquote(self.path.removeprefix("/api/upload/"))
            size = int(self.headers.get("Content-Length") or 0)
            if not nb.NAME.fullmatch(name) or not re.search(r"\.(img|gz|xz|zip)$", name):
                raise Problem("Choose a .img, .img.gz, .img.xz or .zip with a plain file name")
            if TASK["running"]:
                raise Problem(f"Still busy: {TASK['title']}")
            if size * 2 + (1 << 30) > shutil.disk_usage(nb.DATA).free:
                raise Problem("Not enough free space on the server")
            UPLOADS.mkdir(parents=True, exist_ok=True)
            part, dest, left = UPLOADS / f"{secrets.token_hex(4)}.part", UPLOADS / name, size
            with open(part, "wb") as f:
                while left and (chunk := self.rfile.read(min(left, 1 << 20))):
                    f.write(chunk)
                    left -= len(chunk)
            if left or not size:
                raise Problem("The upload was cut off")
            part.replace(dest)
            short = re.sub(r"^wlanpi-os-|(-full)?(\.img)?(\.(gz|xz|zip|img))?$", "", name) or "upload"
            try:
                start_task(f"Adding {name}", "add", name, "--as", short, after=lambda: dest.unlink(missing_ok=True), NB_DROP=str(UPLOADS))
            except Problem:
                dest.unlink(missing_ok=True)
                raise
            self.reply(200, state())
        except (Problem, ValueError) as e:
            self.close_connection = True
            self.reply(400, {"error": str(e)})
        finally:
            if part:
                part.unlink(missing_ok=True)


if __name__ == "__main__":
    for d in (nb.IMAGES, nb.JOBS, nb.SEEN):
        d.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(UPLOADS, ignore_errors=True)
    PASSWORD = secret("UI_PASSWORD", "ui-password", "web page password")
    MCP_TOKEN = secret("MCP_TOKEN", "mcp-token", "MCP token")
    release = os.environ.get("RELEASE", "")
    if release and not nb.images():
        start_task(f"Adding {release}", "add", release)
    print(
        f"web page: http://{nb.SERVER}:{PORT}   MCP: http://{nb.SERVER}:{PORT}/mcp (changes {'allowed' if mcp_api.ALLOW_WRITE else 'off'})",
        flush=True,
    )
    ThreadingHTTPServer(("", PORT), Handler).serve_forever()
