"""Check .env, write the dnsmasq and Kea configuration, and start Kea safely."""

import ipaddress
import json
import os
import secrets
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

DATA = Path(os.environ.get("NB_DATA", "/data"))
CONF = DATA / "conf"
DHCP_PROBLEM = CONF / "dhcp-problem"


class SettingsError(Exception):
    """A problem in .env, worded for the person who has to fix it."""


def dhcp_here():
    return "dhcp" in os.environ.get("COMPOSE_PROFILES", "").replace(" ", "").split(",")


def _ip_json(*args):
    out = subprocess.run(["ip", "-j", "-4", *args], capture_output=True, text=True, check=True, timeout=10).stdout
    return json.loads(out or "[]")


def _address(name, value):
    try:
        return ipaddress.IPv4Address(value.strip())
    except ValueError:
        raise SettingsError(f"{name}: '{value}' isn't an IPv4 address") from None


def _port(name, default):
    value = os.environ.get(name, "") or default
    if not value.isdigit() or not 0 < int(value) < 65536:
        raise SettingsError(f"{name}: '{value}' isn't a port number")
    return int(value)


def check_server():
    """Return (interface name, interface address with prefix) for SERVER_IP."""
    value = os.environ.get("SERVER_IP", "")
    if not value:
        raise SettingsError("SERVER_IP is empty. Set it to this machine's address on the Pis' network")
    server = _address("SERVER_IP", value)
    ports = [_port("HTTP_PORT", "8069"), _port("UI_PORT", "8070")]
    if ports[0] == ports[1]:
        raise SettingsError("HTTP_PORT and UI_PORT must be different")
    found = []
    for link in _ip_json("addr"):
        for a in link.get("addr_info", []):
            if a.get("local") == str(server):
                return link["ifname"], ipaddress.IPv4Interface(f"{server}/{a['prefixlen']}")
            if link["ifname"] != "lo" and a.get("local"):
                found.append(f"{a['local']} ({link['ifname']})")
    raise SettingsError(f"SERVER_IP: {server} isn't an address of this machine. It has: {', '.join(found) or 'none'}")


def kea_config(interface, iface_address):
    """Return Kea's configuration for the one subnet that SERVER_IP is on."""
    net, server = iface_address.network, iface_address.ip
    pool = os.environ.get("DHCP_POOL", "")
    first, dash, last = pool.partition("-")
    if not dash:
        raise SettingsError(f"DHCP_POOL is empty or incomplete. Use first-last, within {net}")
    first, last = _address("DHCP_POOL", first), _address("DHCP_POOL", last)
    if first > last or first not in net or last not in net:
        raise SettingsError(f"DHCP_POOL: {pool} must go from low to high and stay within {net}")
    options = [{"name": "tftp-server-name", "code": 66, "data": str(server), "always-send": True}]
    router = os.environ.get("DHCP_ROUTER", "")
    if router:
        router = _address("DHCP_ROUTER", router)
        if router not in net:
            raise SettingsError(f"DHCP_ROUTER: {router} isn't in {net}")
        options.append({"name": "routers", "data": str(router)})
    for name, taken in (("this server", server), ("the router", router)):
        if taken and first <= taken <= last:
            raise SettingsError(f"DHCP_POOL: {pool} includes {name}, {taken}")
    dns = [str(_address("DHCP_DNS", d)) for d in os.environ.get("DHCP_DNS", "").split(",") if d.strip()]
    if dns:
        options.append({"name": "domain-name-servers", "data": ", ".join(dns)})
    lease = os.environ.get("DHCP_LEASE_SECONDS", "") or "43200"
    if not lease.isdigit() or int(lease) < 120:
        raise SettingsError("DHCP_LEASE_SECONDS must be 120 or more")
    return {
        "Dhcp4": {
            "interfaces-config": {"interfaces": [interface]},
            "lease-database": {"type": "memfile", "persist": True, "name": "/var/lib/kea/kea-leases4.csv"},
            "valid-lifetime": int(lease),
            "subnet4": [
                {
                    "id": 1,
                    "subnet": str(net),
                    "interface": interface,
                    "pools": [{"pool": f"{first}-{last}"}],
                    "option-data": options,
                }
            ],
            "loggers": [{"name": "kea-dhcp4", "severity": "INFO", "output_options": [{"output": "stdout"}]}],
        }
    }


DNSMASQ = """\
port=0
enable-tftp
tftp-root=/data/tftp
tftp-single-port
user=root
log-facility=/data/log/tftp.log
"""


def setup():
    interface, address = check_server()
    for d in (CONF, DATA / "log", DATA / "tftp", DATA / "kea"):
        d.mkdir(parents=True, exist_ok=True)
    (CONF / "dnsmasq.conf").write_text(DNSMASQ)
    DHCP_PROBLEM.unlink(missing_ok=True)
    if dhcp_here():
        (CONF / "kea-dhcp4.conf").write_text(json.dumps(kea_config(interface, address), indent=2) + "\n")
        print(f"settings OK: DHCP, TFTP and images for {address.network} on {interface}")
    else:
        print(f"settings OK. Set option 66 to {address.ip} on your own DHCP server")


def _checksum(data):
    if len(data) % 2:
        data += b"\0"
    total = sum(struct.unpack(f"!{len(data) // 2}H", data))
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return ~total & 0xFFFF


def other_dhcp_server(interface, own, wait=6):
    """Ask for a DHCP offer. Return the address of any server but ours."""
    mac = bytes.fromhex(Path(f"/sys/class/net/{interface}/address").read_text().strip().replace(":", ""))
    xid = secrets.token_bytes(4)
    bootp = struct.pack("!BBBB4sHH", 1, 1, 6, 0, xid, 0, 0x8000) + bytes(16) + mac + bytes(10 + 64 + 128)
    bootp += bytes.fromhex("63825363") + b"\x35\x01\x01\x37\x03\x01\x03\x36\xff"
    bootp += bytes(max(0, 300 - len(bootp)))
    udp = struct.pack("!HHHH", 68, 67, 8 + len(bootp), 0) + bootp
    ip = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(udp), 0, 0, 64, 17, 0, bytes(4), b"\xff" * 4)
    ip = ip[:10] + struct.pack("!H", _checksum(ip)) + ip[12:]
    with socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x0800)) as s:
        s.bind((interface, 0x0800))
        end, resend = time.monotonic() + wait, 0
        while (now := time.monotonic()) < end:
            if now >= resend:
                s.send(b"\xff" * 6 + mac + b"\x08\x00" + ip + udp)
                resend = now + 2
            s.settimeout(max(0.05, min(end, resend) - now))
            try:
                frame = s.recv(2048)[14:]
            except TimeoutError:
                continue
            head = (frame[0] & 15) * 4 if frame else 0
            if len(frame) < head + 8 + 240 or frame[9] != 17 or frame[head : head + 4] != b"\x00\x43\x00\x44":
                continue
            reply = frame[head + 8 :]
            if reply[0] != 2 or reply[4:8] != xid:
                continue
            server, i = socket.inet_ntoa(frame[12:16]), 240
            while i + 1 < len(reply) and reply[i] != 255:
                if reply[i] == 0:
                    i += 1
                    continue
                if reply[i] == 54:
                    server = socket.inet_ntoa(reply[i + 2 : i + 6])
                i += 2 + reply[i + 1]
            if server != own:
                return server
    return None


def run_dhcp():
    """Start Kea, unless another DHCP server already answers on this network."""
    interface, address = check_server()
    if os.environ.get("DHCP_IGNORE_OTHERS") != "1":
        other = other_dhcp_server(interface, str(address.ip))
        if other:
            text = (
                f"DHCP isn't running: {other} is already a DHCP server on this network. Turn that one off, or use it "
                f"instead: remove 'dhcp' from COMPOSE_PROFILES in .env and set its option 66 to {address.ip}"
            )
            DHCP_PROBLEM.write_text(text + "\n")
            time.sleep(30)  # Slows the restart loop.
            raise SettingsError(text)
    DHCP_PROBLEM.unlink(missing_ok=True)
    Path("/run/kea").mkdir(exist_ok=True)
    Path("/run/kea/kea-dhcp4.kea-dhcp4.pid").unlink(missing_ok=True)
    os.execvp("kea-dhcp4", ["kea-dhcp4", "-c", str(CONF / "kea-dhcp4.conf")])


if __name__ == "__main__":
    try:
        run_dhcp() if sys.argv[1:] == ["run-dhcp"] else setup()
    except SettingsError as e:
        sys.exit(f"error in .env: {e}" if sys.argv[1:] != ["run-dhcp"] else str(e))
