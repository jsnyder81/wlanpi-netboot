"""WLAN Pi netboot: image store, arm/disarm control and HTTP server."""

import argparse
import getpass
import gzip
import hashlib
import io
import json
import lzma
import os
import re
import secrets
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

DATA = Path(os.environ.get("NB_DATA", "/data"))
TFTP = DATA / "tftp"
SRC = Path(os.environ.get("NB_SRC", "/app/installer"))
DROP = Path(os.environ.get("NB_DROP", "/drop"))
CUSTOM = Path(os.environ.get("NB_CUSTOM", "/custom"))
SERVER = os.environ.get("SERVER_IP", "")
PORT = int(os.environ.get("HTTP_PORT") or 8069)
API = os.environ.get("GITHUB_API") or f"https://api.github.com/repos/{os.environ.get('GITHUB_REPO') or 'WLAN-Pi/pi-gen'}"
IMAGES, JOBS, REPORTS, SEEN = DATA / "images", DATA / "jobs", DATA / "reports", DATA / "seen"
UPGRADES = DATA / "upgrades"
TFTP_LOG = DATA / "log" / "tftp.log"
SERIAL = re.compile(r"[0-9a-f]{8}")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def die(msg):
    sys.exit(f"error: {msg}")


def now():
    return datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%SZ")


def write_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}-{secrets.token_hex(3)}.tmp")
    tmp.write_text(json.dumps(obj, indent=1))
    tmp.replace(path)


def read_json(path, default=None):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


# ---------- images ----------


def images():
    return {p.stem: read_json(p) for p in sorted(IMAGES.glob("*.json"))}


def default_image():
    d = read_json(DATA / "default.json", {}).get("image")
    return d if d in images() else None


def api(path):
    req = urllib.request.Request(API + path, headers={"Accept": "application/vnd.github+json", "User-Agent": "wlanpi-netboot"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        die(f"GitHub API: HTTP {e.code} for {path}")


def pick_asset(rel, kind):
    names = [a for a in rel["assets"] if re.search(r"\.(img\.gz|img\.xz|zip|img)$", a["name"])]
    return next((a for a in names if f"-{kind}." in a["name"]), None)


def find_release(tag):
    if tag in ("latest", "latest-pre"):
        rels = [r for r in api("/releases?per_page=30") or [] if not r.get("draft")]
        if tag == "latest":
            rels = [r for r in rels if not r["prerelease"]]
        rels = [r for r in rels if pick_asset(r, "full")]
        if not rels:
            die(f"no release with a full image found for '{tag}'")
        return max(rels, key=lambda r: r["published_at"])
    rel = api(f"/releases/tags/{tag}")
    if not rel:
        die(f"no release '{tag}'. Run: ./netboot releases")
    return rel


def download(url, dest, size):
    done, last = 0, 0
    with (
        urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "wlanpi-netboot"}), timeout=60) as r,
        open(dest, "wb") as f,
    ):
        while chunk := r.read(1 << 20):
            f.write(chunk)
            done += len(chunk)
            if time.time() - last > 5:
                last = time.time()
                print(f"  downloaded {done >> 20} of {(size or 0) >> 20} MiB", flush=True)
    if size and done != size:
        die(f"download stopped early ({done} of {size} bytes)")


def sha256(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def import_image(src, name, origin):
    """Store src as <name>.img.gz and record its checksum and unpacked size."""
    # The files opened below are closed by "with reader" and out.close().
    dest = IMAGES / f"{name}.img.gz"
    tmp = IMAGES / f".{name}.importing"
    print("checking the image...", flush=True)
    try:
        if src.name.endswith(".gz"):
            reader = gzip.open(src, "rb")  # noqa: SIM115
        elif src.name.endswith(".xz"):
            reader = lzma.open(src, "rb")  # noqa: SIM115
        elif src.name.endswith(".zip"):
            z = zipfile.ZipFile(src)
            inner = [n for n in z.namelist() if n.endswith(".img")]
            if len(inner) != 1:
                die("the zip must hold exactly one .img")
            reader = z.open(inner[0])
        else:
            reader = open(src, "rb")  # noqa: SIM115
        recompress = not src.name.endswith(".gz")
        raw, head = 0, b""
        out = gzip.open(tmp, "wb", compresslevel=4) if recompress else None  # noqa: SIM115
        with reader:
            while chunk := reader.read(4 << 20):
                head = head or chunk[:512]
                raw += len(chunk)
                if out:
                    out.write(chunk)
        if out:
            out.close()
    except (OSError, EOFError, lzma.LZMAError, zipfile.BadZipFile) as e:
        tmp.unlink(missing_ok=True)
        die(f"the image is damaged: {e}")
    if len(head) < 512 or head[510:512] != b"\x55\xaa" or head[450] not in (0x0B, 0x0C):
        tmp.unlink(missing_ok=True)
        die("this isn't a Raspberry Pi disk image (no FAT boot partition)")
    if not recompress:
        if src.parent == IMAGES:
            src.replace(tmp)
        else:
            shutil.copyfile(src, tmp)
    tmp.replace(dest)
    write_json(IMAGES / f"{name}.json", {"sha256": sha256(dest), "raw_size": raw, "origin": origin, "added": now()})


def add(what, kind="full", name=None):
    IMAGES.mkdir(parents=True, exist_ok=True)
    local = DROP / Path(what).name
    if re.search(r"\.(img|gz|xz|zip)$", what):
        if not local.is_file():
            die(f"{local.name} isn't in the drop/ folder")
        name = name or re.sub(r"(\.img)?(\.(gz|xz|zip|img))?$", "", local.name)
        if not NAME.fullmatch(name):
            die("use --as with a name made of letters, digits, dots, dashes and underscores")
        import_image(local, name, f"local file {local.name}")
    else:
        rel = find_release(what)
        name = name or rel["tag_name"] + ("" if kind == "full" else f"-{kind}")
        if not NAME.fullmatch(name):
            die(f"bad image name '{name}'")
        if name in images():
            print(f"{name} is already here")
            return name
        asset = pick_asset(rel, kind)
        if not asset:
            die(f"{rel['tag_name']} has no {kind} image. Its files: {', '.join(a['name'] for a in rel['assets']) or 'none'}")
        digest = (asset.get("digest") or "").removeprefix("sha256:")
        if not digest:
            sums = next((a for a in rel["assets"] if a["name"].endswith("SHA256SUMS")), None)
            if sums:
                with urllib.request.urlopen(sums["browser_download_url"], timeout=30) as r:
                    for line in r.read().decode().splitlines():
                        h, _, n = line.partition(" ")
                        if n.strip(" *") == asset["name"]:
                            digest = h
        if not digest:
            die("GitHub gives no checksum for this file. Download it, check it, and add it from drop/")
        tmp = IMAGES / f".download-{asset['name']}"
        print(f"downloading {asset['name']}", flush=True)
        try:
            download(asset["browser_download_url"], tmp, asset["size"])
            if sha256(tmp) != digest:
                die("the download doesn't match GitHub's checksum")
            print("checksum OK")
            import_image(tmp, name, f"GitHub release {rel['tag_name']}")
        finally:
            tmp.unlink(missing_ok=True)
    if not default_image():
        write_json(DATA / "default.json", {"image": name})
    ensure_installer(name)
    print(f"added {name}")
    return name


# ---------- installer ----------


def initramfs():
    out, ino = bytearray(), 0

    def entry(name, mode, data=b"", rdev=(0, 0)):
        nonlocal ino
        ino += 1
        n = name.encode() + b"\0"
        out.extend(b"070701" + "".join(f"{v:08x}" for v in (ino, mode, 0, 0, 1, 0, len(data), 0, 0, *rdev, len(n), 0)).encode())
        for part in (n, data):
            out.extend(part)
            out.extend(b"\0" * (-len(out) % 4))

    for d in ("bin", "dev", "proc", "sys", "tmp", "mnt"):
        entry(d, 0o040755)
    entry("dev/console", 0o020600, rdev=(5, 1))
    entry("bin/busybox", 0o100755, (SRC / "busybox").read_bytes())
    entry("init", 0o100755, (SRC / "init").read_bytes())
    entry("udhcpc.sh", 0o100755, (SRC / "udhcpc.sh").read_bytes())
    entry("TRAILER!!!", 0)
    return gzip.compress(bytes(out), 9)


CONFIG = """\
# WLAN Pi netboot installer. Generated by: ./netboot build-installer
arm_64bit=1
camera_auto_detect=0
display_auto_detect=0
initramfs installer.img followkernel
[pi4]
kernel=kernel8.img
[pi5]
kernel=kernel_2712.img
[all]
"""


def installer_key():
    """Changes when the installer's files or this server's address change."""
    h = hashlib.sha256(f"{SERVER}:{PORT}{CONFIG}".encode())
    for f in ("busybox", "init", "udhcpc.sh"):
        h.update((SRC / f).read_bytes())
    return h.hexdigest()[:16]


def ensure_installer(image):
    """Build the installer if it's missing or out of date, keeping its kernel."""
    built = read_json(TFTP / "installer" / "built-from.json", {})
    if built.get("key") != installer_key():
        build_installer(built["image"] if built.get("image") in images() else image)


def build_installer(image):
    """Take the firmware and kernels from an image and add our initramfs."""
    print(f"building the installer from {image}", flush=True)
    new, cur, old = TFTP / ".installer.new", TFTP / "installer", TFTP / ".installer.old"
    for d in (new, old):
        shutil.rmtree(d, ignore_errors=True)
    new.mkdir(parents=True)
    with tempfile.TemporaryDirectory(dir=DATA) as t:
        fat = Path(t) / "boot.fat"
        with gzip.open(IMAGES / f"{image}.img.gz", "rb") as f:
            start, count = struct.unpack("<II", f.read(512)[454:462])
            f.seek(start * 512)
            left = count * 512
            with open(fat, "wb") as o:
                while left and (chunk := f.read(min(left, 4 << 20))):
                    o.write(chunk)
                    left -= len(chunk)

        def grab(pattern, dest):
            subprocess.run(["mcopy", "-s", "-n", "-i", str(fat), f"::{pattern}", str(dest)], check=True, capture_output=True, timeout=120)

        try:
            for p in ("start4.elf", "fixup4.dat", "bcm2711*.dtb", "bcm2712*.dtb", "overlays"):
                grab(p, new)
            for k in ("kernel8.img", "kernel_2712.img"):
                grab(f"wlanpi-{k}", Path(t) / k)
                data = (Path(t) / k).read_bytes()
                # Compressed kernels load much faster over TFTP.
                (new / k).write_bytes(data if data[:2] == b"\x1f\x8b" else gzip.compress(data, 9))
        except subprocess.CalledProcessError as e:
            shutil.rmtree(new, ignore_errors=True)
            die(f"{image} lacks a boot file the installer needs: {e.stderr.decode().strip()}")
    (new / "installer.img").write_bytes(initramfs())
    (new / "config.txt").write_text(CONFIG)
    (new / "cmdline.txt").write_text(f"console=serial0,115200 console=tty1 panic=30 nb_server={SERVER}:{PORT}\n")
    write_json(new / "built-from.json", {"image": image, "built": now(), "key": installer_key()})
    for p in [new, *new.rglob("*")]:
        p.chmod(0o755 if p.is_dir() else 0o644)
    if cur.exists():
        cur.rename(old)
    new.rename(cur)
    shutil.rmtree(old, ignore_errors=True)


# ---------- customization ----------

KEY = re.compile(
    r"(.+ )?(ssh-(rsa|ed25519)|ecdsa-sha2-nistp(256|384|521)|sk-(ssh-ed25519|ecdsa-sha2-nistp256)@openssh\.com) AAAA[0-9A-Za-z+/]+={0,3}( .*)?"
)


def parse_keys(text):
    """Return the key lines in text. Raises ValueError on anything else."""
    lines = [x.strip() for x in text.splitlines()]
    lines = [x for x in lines if x and not x.startswith("#")]
    if "PRIVATE KEY" in text:
        raise ValueError("That's a PRIVATE key. Use the contents of the .pub file instead")
    for n, x in enumerate(lines, 1):
        if not KEY.fullmatch(x):
            raise ValueError(f"SSH key {n} isn't a valid public key")
    return lines


def custom_keys():
    f = CUSTOM / "authorized_keys"
    return parse_keys(f.read_text()) if f.is_file() else []


def password_hash():
    f = CUSTOM / "password-hash"
    h = f.read_text().strip() if f.is_file() else ""
    if h and not re.fullmatch(r"\$6\$[./0-9A-Za-z]+\$[./0-9A-Za-z]{86}", h):
        raise ValueError("custom/password-hash is damaged. Set the password again")
    return h


def set_password(password):
    """Keep only the hash. An empty password goes back to the image's default."""
    f = CUSTOM / "password-hash"
    if not password:
        f.unlink(missing_ok=True)
        return
    if len(password) < 8 or "\n" in password:
        raise ValueError("Use at least 8 characters")
    r = subprocess.run(["openssl", "passwd", "-6", "-stdin"], input=password + "\n", text=True, capture_output=True, check=True, timeout=30)
    f.touch(mode=0o600)
    f.write_text(r.stdout)


# Optional: lets this server restart an armed Pi into the installer by SSH. The
# key only works for one command on the Pi, and that command checks it's armed.
KEYFILE = DATA / "ssh" / "id_ed25519"


def remote_start_on():
    return (CUSTOM / "remote-start").exists() and KEYFILE.exists()


def make_key(keyfile, comment):
    if not keyfile.exists():
        keyfile.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", str(keyfile)],
            check=True,
            capture_output=True,
            timeout=30,
        )


def set_remote_start(on):
    if on:
        make_key(KEYFILE, "netboot-server")
        (CUSTOM / "remote-start").touch()
    else:
        (CUSTOM / "remote-start").unlink(missing_ok=True)


def remote_start_script():
    pub = KEYFILE.with_suffix(".pub").read_text().strip()
    return f"""cat > /usr/local/sbin/netboot-now <<'END-OF-NETBOOT-NOW'
{GO.replace("@S@", f"{SERVER}:{PORT}")}END-OF-NETBOOT-NOW
chmod 755 /usr/local/sbin/netboot-now
install -d -m 700 /root/.ssh
echo 'command="/usr/local/sbin/netboot-now",restrict {pub}' >> /root/.ssh/authorized_keys
chmod 600 /root/.ssh/authorized_keys
"""


def ssh(keyfile, s, *command):
    """Run the one command that keyfile allows on a Pi and return its output."""
    seen = read_json(SEEN / f"{s}.json")
    if not seen or not re.fullmatch(r"[\d.]{7,15}", seen["ip"]):
        die(f"no address known for {s}")
    # Host keys change with every install, and nothing secret is sent.
    options = (
        "IdentitiesOnly=yes",
        "BatchMode=yes",
        "StrictHostKeyChecking=no",
        "UserKnownHostsFile=/dev/null",
        "ConnectTimeout=8",
        "LogLevel=ERROR",
    )
    line = [
        "ssh",
        "-i",
        str(keyfile),
        "-p",
        os.environ.get("NB_SSH_PORT", "22"),
        *(f"-o{x}" for x in options),
        f"root@{seen['ip']}",
        *command,
    ]
    # A failure shows up as missing output, and a reboot can end ssh with an error.
    r = subprocess.run(line, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=100, check=False)
    return seen["ip"], (r.stdout + r.stderr).strip()


def start(s):
    job = read_json(JOBS / f"{s}.json")
    if not job or not job["armed"]:
        die(f"{s} isn't armed")
    if not job.get("remote"):
        die(f"{s} wasn't installed with remote start on, so this server can't reach it. Use the /go command on the Pi this time")
    ip, out = ssh(KEYFILE, s)
    if "rebooting into" not in out:
        die(f"{s} at {ip} didn't restart: {out.splitlines()[-1] if out else 'no answer'}")
    job = read_json(JOBS / f"{s}.json")
    if job["armed"] and job["state"] == "armed":
        write_json(JOBS / f"{s}.json", {**job, "detail": "restarting", "time": now()})
    print(f"{s} is restarting into the installer")


# Optional: lets this server run wlanpi-update on installed Pis. It has its own
# key, so turning it on doesn't widen what the remote start key can do.
UPGRADE_KEY = DATA / "ssh" / "upgrade_ed25519"
UPGRADE_LIMIT = 3600  # seconds before an upgrade that never reported back can be tried again

# Installed on the Pi. The upgrade runs as its own systemd unit, so losing the
# network halfway can't interrupt dpkg. wlanpi-update asks one question.
UPGRADE = """#!/bin/sh
# Runs wlanpi-update for the netboot server and reports the result to it.
if [ "$1" = run ]; then
    SERIAL=$(tr -d '\\0' < /proc/device-tree/serial-number | tail -c 8)
    CONF=/etc/apt/apt.conf.d/99netboot-upgrade
    D=$(mktemp -d)
    trap 'rm -rf "$D" "$CONF"' EXIT
    # Nobody is there to answer. Packages get their default answers, and config
    # files that were changed on this Pi stay. Without a pty, a package script
    # that insists on a terminal fails instead of waiting forever.
    echo 'DPkg::Options {"--force-confdef";"--force-confold";}; DPkg::Use-Pty "0"; DPkg::Lock::Timeout "300";' > "$CONF"
    export DEBIAN_FRONTEND=noninteractive APT_LISTCHANGES_FRONTEND=none
    # wlanpi-update calls sudo, which would drop those two. This is root already.
    printf '#!/bin/sh\\nexec "$@"\\n' > "$D/sudo"
    chmod 755 "$D/sudo"
    echo y | PATH="$D:$PATH" wlanpi-update -u > "$D/log" 2>&1
    { echo "$2 $?"; tail -c 500000 "$D/log"; } > "$D/out"
    curl -fsS -m 30 --retry 20 --retry-delay 15 --retry-all-errors -o /dev/null --data-binary "@$D/out" "http://@S@/upgrade/$SERIAL"
    exit
fi
case "$SSH_ORIGINAL_COMMAND" in "" | *[!0-9a-f]*) echo "bad request"; exit 1 ;; esac
command -v wlanpi-update > /dev/null || { echo "wlanpi-update isn't on this Pi"; exit 1; }
systemd-run --quiet --collect --unit=netboot-upgrade /usr/local/sbin/netboot-upgrade run "$SSH_ORIGINAL_COMMAND" || exit 1
echo "upgrade started"
"""


def remote_upgrade_on():
    return (CUSTOM / "remote-upgrade").exists() and UPGRADE_KEY.exists()


def set_remote_upgrade(on):
    if on:
        make_key(UPGRADE_KEY, "netboot-upgrade")
        (CUSTOM / "remote-upgrade").touch()
    else:
        (CUSTOM / "remote-upgrade").unlink(missing_ok=True)


def remote_upgrade_script():
    pub = UPGRADE_KEY.with_suffix(".pub").read_text().strip()
    return f"""cat > /usr/local/sbin/netboot-upgrade <<'END-OF-NETBOOT-UPGRADE'
{UPGRADE.replace("@S@", f"{SERVER}:{PORT}")}END-OF-NETBOOT-UPGRADE
chmod 755 /usr/local/sbin/netboot-upgrade
install -d -m 700 /root/.ssh
touch /root/.ssh/authorized_keys
sed -i '/netboot-upgrade/d' /root/.ssh/authorized_keys
echo 'command="/usr/local/sbin/netboot-upgrade",restrict {pub}' >> /root/.ssh/authorized_keys
chmod 600 /root/.ssh/authorized_keys
"""


def allow_upgrade_script():
    """For a Pi that was installed before remote upgrade was turned on."""
    return f"""#!/bin/sh
# Usage on the Pi: curl -s http://{SERVER}:{PORT}/allow-upgrade | sudo sh
set -e
S=http://{SERVER}:{PORT}
[ "$(id -u)" = 0 ] || {{ echo "run with sudo"; exit 1; }}
SERIAL=$(tr -d '\\0' < /proc/device-tree/serial-number | tail -c 8)
{remote_upgrade_script()}curl -fsS -m 10 -o /dev/null "$S/add/$SERIAL/$(hostname)"
curl -fsS -m 10 -o /dev/null "$S/upgrade-ready/$SERIAL"
echo "the netboot server can now upgrade this Pi"
"""


def upgrade_state(s):
    u = read_json(UPGRADES / f"{s}.json", {})
    if u.get("state") == "running" and time.time() - u["started"] > UPGRADE_LIMIT:
        u.update(state="error", detail="the Pi never reported back")
    return u


def upgrade(s):
    u, job = upgrade_state(s), read_json(JOBS / f"{s}.json")
    if job and job["armed"]:
        die(f"{s} is armed for a reinstall. Disarm it first")
    if not u.get("ready"):
        die(f"{s} doesn't let this server upgrade it yet. Turn on remote upgrade, then run the /allow-upgrade command on the Pi")
    if u.get("state") == "running":
        die(f"{s} is already upgrading")
    # Saved first, because the Pi may report back before ssh returns.
    u = {"ready": True, "id": secrets.token_hex(6), "state": "running", "detail": "", "started": int(time.time()), "time": now()}
    write_json(UPGRADES / f"{s}.json", u)
    try:
        ip, out = ssh(UPGRADE_KEY, s, u["id"])
        if "upgrade started" not in out:
            die(f"{s} at {ip} didn't start the upgrade: {out.splitlines()[-1] if out else 'no answer'}")
    except (SystemExit, subprocess.SubprocessError) as e:
        write_json(UPGRADES / f"{s}.json", {**u, "state": "error", "detail": "couldn't start it on the Pi", "time": now()})
        if isinstance(e, SystemExit):
            raise
        die(f"{s} didn't answer in time")
    print(f"{s} is upgrading its WLAN Pi packages")


def upgrade_result(code, log):
    """wlanpi-update exits 0 even when apt fails, so its output decides."""
    errors = re.findall(r"^(?:E|Error): (.+)$", log, re.MULTILINE)
    if code != "0" or errors:
        return "error", errors[0][:200] if errors else f"wlanpi-update stopped with exit code {code}"
    n = len(re.findall(r"^Setting up ", log, re.MULTILINE))
    return "done", f"{n} package{'' if n == 1 else 's'} upgraded" if n else "already up to date"


def custom_files():
    root = CUSTOM / "rootfs"
    if not root.is_dir():
        return []
    return [
        "/" + str(p.relative_to(root))
        for p in sorted(root.rglob("*"))
        if (p.is_file() or p.is_symlink()) and p.name not in (".gitkeep", ".DS_Store")
    ]


def custom_tar():
    def add_bytes(name, data):
        i = tarfile.TarInfo(name)
        i.size, i.mode = len(data), 0o600
        t.addfile(i, io.BytesIO(data))

    def as_root(i):
        i.uid = i.gid = 0
        i.uname = i.gname = ""
        return None if Path(i.name).name in (".gitkeep", ".DS_Store") else i

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.GNU_FORMAT) as t:
        keys = custom_keys()
        add_bytes("authorized_keys", "".join(k + "\n" for k in keys).encode())
        # List children so the folder's own mode never lands on the Pi's /.
        root = CUSTOM / "rootfs"
        for p in sorted(root.iterdir()) if root.is_dir() else []:
            t.add(p, f"rootfs/{p.name}", filter=as_root)
        h = password_hash()
        script = f"echo 'wlanpi:{h}' | chpasswd -e\n".encode() if h else b""
        if remote_start_on():
            script += remote_start_script().encode()
        if remote_upgrade_on():
            script += remote_upgrade_script().encode()
        if (CUSTOM / "customize.sh").is_file():
            script += (CUSTOM / "customize.sh").read_bytes()
        if script:
            add_bytes("customize.sh", script)
    return buf.getvalue()


def describe_custom():
    try:
        keys, h = custom_keys(), password_hash()
    except ValueError as e:
        die(e)
    print(f"SSH keys for wlanpi: {len(keys)}")
    for k in keys:
        print(f"  {key_name(k)}")
    print(f"password for wlanpi: {'yours' if h else 'image default, must be changed at first login'}")
    files = custom_files()
    print(f"extra files: {len(files)}")
    for f in files:
        print(f"  {f}")
    print(f"customize.sh: {'yes' if (CUSTOM / 'customize.sh').is_file() else 'no'}")
    print(f"remote start: {'on' if remote_start_on() else 'off'}")
    print(f"remote upgrade: {'on' if remote_upgrade_on() else 'off'}")


def key_name(k):
    m = KEY.fullmatch(k)
    return f"{m[2]} {(m[6] or '').strip() or '(no comment)'}"


# ---------- Pis that have asked for something ----------


def saw(s, ip, when=None, host=None):
    old = read_json(SEEN / f"{s}.json")
    if old or len(list(SEEN.glob("*.json"))) < 200:
        host = host or (old or {}).get("host", "")
        write_json(SEEN / f"{s}.json", {"ip": ip, "time": when or now(), "host": host})


def read_tftp_log():
    """Move new netboot attempts from dnsmasq's log into the seen list."""
    try:
        size = TFTP_LOG.stat().st_size
    except FileNotFoundError:
        return
    mark = TFTP_LOG.with_suffix(".offset")
    start = int(mark.read_text() or 0) if mark.exists() else 0
    if size == start:
        return
    with open(TFTP_LOG, "rb") as f:
        f.seek(start if start < size else 0)
        data = f.read()
    data = data[: data.rfind(b"\n") + 1]
    end = (start if start < size else 0) + len(data)
    found = {}
    for m in re.finditer(
        r"^(\w{3} +\d+ [\d:]{8}) dnsmasq-tftp\[\d+\]: .*/([0-9a-f]{8})/\S+ .*?(?:for|to) ([\d.]+)$",
        data.decode("utf-8", "replace"),
        re.MULTILINE,
    ):
        found[m[2]] = (m[3], m[1])
    for s, (ip, stamp) in found.items():
        t = datetime.strptime(f"{datetime.now(UTC).year} {stamp}", "%Y %b %d %H:%M:%S").replace(tzinfo=UTC)
        if (t - datetime.now(UTC)).days >= 1:
            t = t.replace(year=t.year - 1)
        saw(s, ip, t.strftime("%Y-%m-%d %H:%M:%SZ"))
    if end > 5 << 20 and end == TFTP_LOG.stat().st_size:
        os.truncate(TFTP_LOG, 0)
        end = 0
    mark.write_text(str(end))


# ---------- arming ----------


def serial(s):
    s = s.lower().removeprefix("0x")[-8:]
    if not SERIAL.fullmatch(s):
        die(f"'{s}' isn't an 8-digit serial such as 1a2b3c4d")
    return s


def link_installer(s):
    link = TFTP / s
    if link.is_symlink():
        link.unlink()
    link.symlink_to("installer")


def arm(serials, image, label):
    describe_custom()
    image = image or default_image() or die("no image yet. Run: ./netboot add latest")
    if image not in images():
        image = add(image)
    ensure_installer(image)
    for s in map(serial, serials):
        old = read_json(JOBS / f"{s}.json", {})
        write_json(
            JOBS / f"{s}.json",
            {
                "job": secrets.token_hex(6),
                "image": image,
                "label": label or old.get("label") or (read_json(SEEN / f"{s}.json") or {}).get("host") or s,
                "armed": True,
                "state": "armed",
                "detail": "",
                "time": now(),
                "remote": old.get("remote", False),
            },
        )
        link_installer(s)
        print(f"armed {s}: its SD card will be ERASED and {image} installed the next time it netboots")


def disarm(s, state="disarmed", detail=""):
    job = read_json(JOBS / f"{s}.json")
    link = TFTP / s
    if link.is_symlink():
        link.unlink()
    if job:
        write_json(JOBS / f"{s}.json", {**job, "armed": False, "state": state, "detail": detail, "time": now()})


# Runs on a WLAN Pi that still boots its own OS. Starts the installer once.
GO = """#!/bin/sh
# Usage on the Pi: curl -s http://@S@/go | sudo sh
set -e
S=http://@S@
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
SERIAL=$(tr -d '\\0' < /proc/device-tree/serial-number | tail -c 8)
curl -fs -m 10 -o /dev/null "$S/add/$SERIAL/$(hostname)" || true
curl -fs -m 10 -o /dev/null "$S/job/$SERIAL" || { echo "$SERIAL isn't armed. Arm it in the web page, or on the server run: ./netboot arm $SERIAL"; exit 1; }
if tr '\\0' '\\n' < /proc/device-tree/compatible | grep -q bcm2712; then
    ts=$(od -An -tu1 /proc/device-tree/chosen/bootloader/build-timestamp | awk '{print $1*16777216+$2*65536+$3*256+$4}')
    [ "$ts" -ge 1736812800 ] || { echo "bootloader is older than January 2025; update it first"; exit 1; }
    vcmailbox 0x0003808b 4 4 0xf4612 > /dev/null   # network first, next boot only
    echo "rebooting into the network installer"
    systemctl reboot
elif tr '\\0' '\\n' < /proc/device-tree/compatible | grep -q bcm2711; then
    B=/boot/firmware
    mountpoint -q $B || { echo "$B isn't mounted"; exit 1; }
    mkdir -p $B/netboot
    for f in kernel8.img installer.img cmdline.txt; do curl -fsS -o $B/netboot/$f "$S/boot/$f"; done
    printf 'arm_64bit=1\\ncamera_auto_detect=0\\ndisplay_auto_detect=0\\nkernel=netboot/kernel8.img\\ncmdline=netboot/cmdline.txt\\ninitramfs netboot/installer.img followkernel\\n' > $B/tryboot.txt
    sync
    echo "rebooting into the installer"
    systemctl reboot --reboot-argument='0 tryboot'
else
    echo "unsupported board"; exit 1
fi
"""


# Runs on an armed Pi: wipes the start of its SD card so that it netboots.
BLANK = """#!/bin/sh
# Usage on the Pi: curl -s http://@S@/blank | sudo sh
set -e
S=http://@S@
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
SERIAL=$(tr -d '\\0' < /proc/device-tree/serial-number | tail -c 8)
curl -fs -m 10 -o /dev/null "$S/job/$SERIAL" || { echo "$SERIAL isn't armed, so nothing was erased"; exit 1; }
ROOT=$(findmnt -no SOURCE /)
DISK=${ROOT%p[0-9]*}
[ "$(cat "/sys/block/${DISK#/dev/}/device/type" 2>/dev/null)" = SD ] || { echo "this Pi isn't running from an SD card ($ROOT), so nothing was erased"; exit 1; }
if tr '\\0' '\\n' < /proc/device-tree/compatible | grep -q bcm2712; then
    ORDER=$(rpi-eeprom-config | sed -n 's/^BOOT_ORDER=0x//p')
    case "$ORDER" in *2*) ;; *) echo "network isn't in this Pi's boot order (0x$ORDER), so nothing was erased. Use /go instead"; exit 1 ;; esac
fi
echo "erasing the start of $DISK and rebooting into the network installer"
dd if=/dev/zero of="$DISK" bs=1M count=4 conv=fsync 2>/dev/null
systemctl reboot
"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):
        print(now(), self.client_address[0], fmt % args, flush=True)

    def reply(self, code, body=b"", ctype="text/plain"):
        body = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_path(self, path):
        with open(path, "rb") as f:
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(os.fstat(f.fileno()).st_size))
            self.end_headers()
            try:
                shutil.copyfileobj(f, self.wfile, 1 << 20)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def do_GET(self):
        parts = self.path.split("/")[1:]
        if parts == ["health"]:
            return self.reply(200, "ok\n")
        if parts == ["go"]:
            return self.reply(200, GO.replace("@S@", f"{SERVER}:{PORT}"))
        if len(parts) == 3 and parts[0] == "add" and SERIAL.fullmatch(parts[1]):
            host = parts[2].split(".")[0]
            if not NAME.fullmatch(host) or len(host) > 63:
                return self.reply(400, "bad hostname\n")
            # "wlanpi" is the name before first boot, so it says nothing.
            saw(parts[1], self.client_address[0], host=None if host == "wlanpi" else host)
            return self.reply(200, f"{host} ({parts[1]}) is in the netboot list\n")
        if parts == ["blank"]:
            return self.reply(200, BLANK.replace("@S@", f"{SERVER}:{PORT}"))
        if parts == ["allow-upgrade"] and remote_upgrade_on():
            return self.reply(200, allow_upgrade_script())
        if len(parts) == 2 and parts[0] == "upgrade-ready" and SERIAL.fullmatch(parts[1]) and remote_upgrade_on():
            if not (SEEN / f"{parts[1]}.json").exists():
                return self.reply(409, "unknown Pi\n")
            write_json(UPGRADES / f"{parts[1]}.json", {**read_json(UPGRADES / f"{parts[1]}.json", {}), "ready": True})
            return self.reply(200, "ok\n")
        if len(parts) == 2 and parts[0] == "job" and SERIAL.fullmatch(parts[1]):
            saw(parts[1], self.client_address[0])
            job = read_json(JOBS / f"{parts[1]}.json")
            meta = job and job["armed"] and images().get(job["image"])
            if not meta:
                return self.reply(404, "not armed\n")
            return self.reply(
                200,
                f"JOB={job['job']}\nIMAGE={job['image']}.img.gz\nSHA256={meta['sha256']}\nRAW_SIZE={meta['raw_size']}\nLABEL={job['label']}\nTIME={int(time.time())}\n",
            )
        if len(parts) == 2 and parts[0] == "images" and parts[1].removesuffix(".img.gz") in images():
            return self.send_path(IMAGES / parts[1])
        if len(parts) == 2 and parts[0] == "custom" and SERIAL.fullmatch(parts[1]):
            try:
                tar = custom_tar()
                job = read_json(JOBS / f"{parts[1]}.json")
                if job and job["armed"]:
                    write_json(JOBS / f"{parts[1]}.json", {**job, "remote": remote_start_on()})
                    write_json(UPGRADES / f"{parts[1]}.json", {"ready": remote_upgrade_on()})
                return self.reply(200, tar, "application/x-tar")
            except (ValueError, OSError) as e:
                print(f"custom files: {e}", flush=True)
                return self.reply(500, f"{e}\n")
        if len(parts) == 2 and parts[0] == "boot" and parts[1] in ("kernel8.img", "installer.img", "cmdline.txt"):
            return self.send_path(TFTP / "installer" / parts[1])
        self.reply(404, "not found\n")

    def do_POST(self):
        parts = self.path.split("/")[1:]
        body = self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 1 << 20))
        if len(parts) != 2 or not SERIAL.fullmatch(parts[1]):
            return self.reply(404)
        s = parts[1]
        job = read_json(JOBS / f"{s}.json")
        if parts[0] == "status":
            q = {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}
            if not job or q.get("job") != job["job"]:
                return self.reply(409, "unknown job\n")
            state, detail = q.get("state", "")[:20], re.sub(r"[^\w .%-]", "", q.get("detail", ""))[:60]
            if state == "done":
                disarm(s, "installed")
            elif job["armed"]:
                write_json(JOBS / f"{s}.json", {**job, "state": state, "detail": detail, "time": now()})
            return self.reply(200, "ok\n")
        if parts[0] == "log":
            (DATA / "logs").mkdir(parents=True, exist_ok=True)
            (DATA / "logs" / f"{s}.log").write_bytes(body)
            return self.reply(200, "ok\n")
        if parts[0] == "upgrade":
            head, _, log = body.decode("utf-8", "replace").partition("\n")
            token, _, code = head.partition(" ")
            u = read_json(UPGRADES / f"{s}.json", {})
            if u.get("state") != "running" or token != u["id"]:
                return self.reply(409, "unknown upgrade\n")
            (DATA / "logs").mkdir(parents=True, exist_ok=True)
            (DATA / "logs" / f"{s}.upgrade.log").write_text(log)
            result, detail = upgrade_result(code, log)
            write_json(UPGRADES / f"{s}.json", {**u, "state": result, "detail": detail, "time": now()})
            saw(s, self.client_address[0])
            return self.reply(200, "ok\n")
        if parts[0] == "report":
            try:
                rep = json.loads(body)
                if not job or rep["lab"]["request_id"] != job["job"]:
                    return self.reply(409, "unknown job\n")
                failed = ", ".join(map(str, rep.get("failed", [])))[:60]
                result = str(rep["result"])[:20]
            except (ValueError, KeyError, TypeError):
                return self.reply(400, "bad report\n")
            write_json(REPORTS / f"{s}.json", rep)
            saw(s, self.client_address[0])
            write_json(JOBS / f"{s}.json", {**job, "state": f"first boot: {result}", "detail": failed, "time": now()})
            return self.reply(200, "ok\n")
        self.reply(404)


def table(rows):
    w = [max(len(str(r[i])) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        print("  ".join(str(c).ljust(w[i]) for i, c in enumerate(r)).rstrip())


def main():
    p = argparse.ArgumentParser(prog="netboot")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve")
    sub.add_parser("releases", help="list WLAN Pi OS releases on GitHub")
    a = sub.add_parser("add", help="add a release tag, 'latest', 'latest-pre', or a file in drop/")
    a.add_argument("what")
    a.add_argument("--lite", action="store_true", help="use the lite image")
    a.add_argument("--as", dest="name", help="name to store it under")
    sub.add_parser("images", help="list the images on this server")
    a = sub.add_parser("default", help="set the image that arm uses")
    a.add_argument("image")
    a = sub.add_parser("remove", help="delete an image from this server")
    a.add_argument("image")
    a = sub.add_parser("arm", help="let these serials be erased and reinstalled")
    a.add_argument("serial", nargs="+")
    a.add_argument("--image", help="image name or release tag (downloaded if needed)")
    a.add_argument("--name", help="label shown in status")
    a = sub.add_parser("start", help="restart armed Pis into the installer (needs remote start)")
    a.add_argument("serial", nargs="+")
    a = sub.add_parser("remote-start", help="let this server restart Pis it installs from now on")
    a.add_argument("setting", choices=["on", "off"])
    a = sub.add_parser("upgrade", help="run wlanpi-update on installed Pis (needs remote upgrade)")
    a.add_argument("serial", nargs="+", help="serials, or 'all' for every Pi that allows it")
    a = sub.add_parser("remote-upgrade", help="let this server upgrade Pis it installs from now on")
    a.add_argument("setting", choices=["on", "off"])
    a = sub.add_parser("disarm")
    a.add_argument("serial", nargs="+", help="serials, or 'all'")
    sub.add_parser("status", help="show each Pi's progress")
    sub.add_parser("seen", help="list Pis that have tried to netboot")
    sub.add_parser("password", help="set the wlanpi password for every install")
    sub.add_parser("custom", help="show the SSH keys and files every install will get")
    a = sub.add_parser("log", help="show customize.sh output from a Pi")
    a.add_argument("serial")
    a.add_argument("--upgrade", action="store_true", help="show the last upgrade's output instead")
    a = sub.add_parser("build-installer", help="rebuild the installer from an image")
    a.add_argument("image", nargs="?")
    o = p.parse_args()

    if o.cmd == "serve":
        for d in (IMAGES, JOBS, REPORTS, SEEN, TFTP, UPGRADES):
            d.mkdir(parents=True, exist_ok=True)
        if default_image():
            ensure_installer(default_image())
            for f in JOBS.glob("*.json"):
                if read_json(f)["armed"]:
                    link_installer(f.stem)
        print(f"serving on port {PORT}, address given to Pis: {SERVER}:{PORT}", flush=True)
        ThreadingHTTPServer(("", PORT), Handler).serve_forever()
    elif o.cmd == "releases":
        here, rows = images(), [("TAG", "DATE", "TYPE", "IMAGES", "HERE")]
        for r in sorted(api("/releases?per_page=30") or [], key=lambda r: r["published_at"] or "", reverse=True):
            kinds = [k for k in ("full", "lite") if pick_asset(r, k)]
            if kinds:
                rows.append(
                    (
                        r["tag_name"],
                        r["published_at"][:10],
                        "pre-release" if r["prerelease"] else "stable",
                        ",".join(kinds),
                        "yes" if r["tag_name"] in here else "",
                    )
                )
        table(rows)
    elif o.cmd == "add":
        add(o.what, "lite" if o.lite else "full", o.name)
    elif o.cmd == "images":
        d = default_image()
        table([("IMAGE", "ADDED", "FROM", "")] + [(n, m["added"], m["origin"], "default" if n == d else "") for n, m in images().items()])
    elif o.cmd == "default":
        if o.image not in images():
            die(f"no image '{o.image}' here. Run: ./netboot images")
        write_json(DATA / "default.json", {"image": o.image})
        print(f"default is now {o.image}")
    elif o.cmd == "remove":
        if o.image not in images():
            die(f"no image '{o.image}' here")
        busy = [f.stem for f in JOBS.glob("*.json") if (j := read_json(f))["armed"] and j["image"] == o.image]
        if busy:
            die(f"still armed for {', '.join(busy)}. Disarm first")
        (IMAGES / f"{o.image}.json").unlink()
        (IMAGES / f"{o.image}.img.gz").unlink(missing_ok=True)
        print(f"removed {o.image}")
    elif o.cmd == "arm":
        arm(o.serial, o.image, o.name if not o.name or NAME.fullmatch(o.name) else die("bad --name"))
    elif o.cmd == "disarm":
        for s in [f.stem for f in JOBS.glob("*.json") if read_json(f)["armed"]] if o.serial == ["all"] else map(serial, o.serial):
            disarm(s)
            print(f"disarmed {s}")
    elif o.cmd == "status":
        table(
            [("SERIAL", "NAME", "ARMED", "STATE", "DETAIL", "IMAGE", "UPDATED")]
            + [
                (f.stem, j["label"], "YES" if j["armed"] else "no", j["state"], j["detail"], j["image"], j["time"])
                for f in sorted(JOBS.glob("*.json"))
                if (j := read_json(f))
            ]
        )
    elif o.cmd == "custom":
        describe_custom()
    elif o.cmd == "start":
        for s in map(serial, o.serial):
            start(s)
    elif o.cmd == "remote-start":
        set_remote_start(o.setting == "on")
        print(f"remote start is {o.setting} for the next installs")
    elif o.cmd == "upgrade":
        if o.serial == ["all"]:
            o.serial = [f.stem for f in sorted(UPGRADES.glob("*.json")) if read_json(f).get("ready")] or die("no Pi allows upgrades yet")
        failed = []
        for s in map(serial, o.serial):
            try:
                upgrade(s)
            except SystemExit as e:
                failed.append(str(e))
        if failed:
            sys.exit("\n".join(failed))
    elif o.cmd == "remote-upgrade":
        set_remote_upgrade(o.setting == "on")
        print(f"remote upgrade is {o.setting} for the next installs")
        if o.setting == "on":
            print(f"To allow it on a Pi that's already installed, run there: curl -s http://{SERVER}:{PORT}/allow-upgrade | sudo sh")
    elif o.cmd == "seen":
        read_tftp_log()
        table(
            [("SERIAL", "ADDRESS", "LAST SEEN")]
            + [(f.stem, j["ip"], j["time"]) for f in sorted(SEEN.glob("*.json")) if (j := read_json(f))]
        )
    elif o.cmd == "password":
        p1 = getpass.getpass("New password for wlanpi (empty for the image default): ")
        if p1 != getpass.getpass("Again: "):
            die("they don't match")
        try:
            set_password(p1)
        except ValueError as e:
            die(e)
        print("saved for the next installs")
    elif o.cmd == "log":
        f = DATA / "logs" / f"{serial(o.serial)}{'.upgrade' if o.upgrade else ''}.log"
        print(f.read_text(errors="replace") if f.exists() else "no log")
    elif o.cmd == "build-installer":
        image = o.image or default_image() or die("no image yet. Run: ./netboot add latest")
        if image not in images():
            die(f"no image '{image}' here")
        build_installer(image)
        print("installer rebuilt")


if __name__ == "__main__":
    main()
