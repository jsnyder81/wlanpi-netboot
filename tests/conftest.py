import gzip
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

REPO = Path(__file__).parent.parent
TMP = Path(tempfile.mkdtemp(prefix="netboot-test-"))
shutil.copytree(REPO / "installer", TMP / "installer")
(TMP / "installer" / "busybox").write_bytes(b"not a real busybox")
os.environ.update(
    NB_DATA=str(TMP / "data"),
    NB_SRC=str(TMP / "installer"),
    NB_CUSTOM=str(TMP / "custom"),
    NB_DROP=str(TMP / "drop"),
    SERVER_IP="192.0.2.10",
    COMPOSE_PROFILES="dhcp",
    PYTHONDONTWRITEBYTECODE="1",
)
sys.path.insert(0, str(REPO / "app"))

import server


def make_image(path):
    """A tiny Raspberry Pi style image: an MBR, a FAT boot partition and nothing else."""
    fat = path.with_suffix(".fat")
    boot = path.parent / "boot"
    (boot / "overlays").mkdir(parents=True, exist_ok=True)
    for name in ("start4.elf", "fixup4.dat", "bcm2711-rpi-cm4.dtb", "bcm2712-rpi-5-b.dtb", "wlanpi-kernel8.img", "wlanpi-kernel_2712.img"):
        (boot / name).write_bytes(name.encode() * 10)
    (boot / "overlays" / "x.dtbo").write_bytes(b"x")
    with open(fat, "wb") as f:
        f.truncate(40 << 20)
    subprocess.run(["mkfs.vfat", "-F", "32", str(fat)], check=True, capture_output=True, timeout=30)
    subprocess.run(["mcopy", "-s", "-i", str(fat), *map(str, boot.iterdir()), "::"], check=True, capture_output=True, timeout=30)
    mbr = bytearray(512)
    mbr[446:462] = struct.pack("<B3sB3sII", 0, bytes(3), 0x0C, bytes(3), 8192, (40 << 20) // 512)
    mbr[510:] = b"\x55\xaa"
    with gzip.open(path, "wb", compresslevel=1) as f:
        f.write(mbr + bytes((4 << 20) - 512) + fat.read_bytes())


@pytest.fixture(autouse=True)
def clean():
    for d in ("data", "custom", "drop"):
        shutil.rmtree(TMP / d, ignore_errors=True)
        (TMP / d).mkdir()
    for d in (server.IMAGES, server.JOBS, server.SEEN, server.REPORTS, server.TFTP, server.UPGRADES):
        d.mkdir(parents=True)


@pytest.fixture(scope="session")
def image_file():
    path = TMP / "made" / "test.img.gz"
    path.parent.mkdir()
    make_image(path)
    return path


@pytest.fixture
def image(image_file):
    shutil.copy(image_file, server.DROP / "test.img.gz")
    return server.add("test.img.gz", name="test")


@pytest.fixture
def serve():
    """Start an HTTP handler on a free port and return its address."""
    running = []

    def start(handler):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        running.append(httpd)
        return f"http://127.0.0.1:{httpd.server_port}"

    yield start
    for httpd in running:
        httpd.shutdown()
        httpd.server_close()
