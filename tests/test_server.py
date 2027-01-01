import io
import subprocess
import tarfile
import urllib.error
import urllib.request

import pytest
import server

PI = "1a2b3c4d"
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOIhBjdnwyVG1saeoJmUARfLtiabcdefghijklmnopq me@laptop"


def fetch(url, data=None):
    try:
        with urllib.request.urlopen(url, data=data, timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def tar_contents():
    with tarfile.open(fileobj=io.BytesIO(server.custom_tar())) as t:
        return {m.name: t.extractfile(m).read().decode() for m in t if m.isfile()}


def test_import_builds_the_installer(image):
    made = {p.name for p in (server.TFTP / "installer").iterdir()}
    assert {"config.txt", "cmdline.txt", "installer.img", "kernel8.img", "kernel_2712.img", "start4.elf", "overlays"} <= made
    assert "nb_server=192.0.2.10:8069" in (server.TFTP / "installer" / "cmdline.txt").read_text()
    assert server.default_image() == "test"


def test_installer_is_rebuilt_when_the_address_changes(image, monkeypatch):
    monkeypatch.setattr(server, "SERVER", "192.0.2.99")
    server.ensure_installer(image)
    assert "nb_server=192.0.2.99:8069" in (server.TFTP / "installer" / "cmdline.txt").read_text()


def test_damaged_and_foreign_files_are_refused(image_file):
    (server.DROP / "cut.img.gz").write_bytes(image_file.read_bytes()[:5000])
    (server.DROP / "other.img").write_bytes(bytes(4096))
    for name in ("cut.img.gz", "other.img", "missing.img"):
        with pytest.raises(SystemExit):
            server.add(name)
    assert server.images() == {}


def test_only_an_armed_pi_gets_a_job(image, serve):
    url = serve(server.Handler)
    assert fetch(f"{url}/job/{PI}")[0] == 404
    assert not (server.TFTP / PI).exists()
    server.arm([PI], None, None)
    status, body = fetch(f"{url}/job/{PI}")
    assert status == 200 and b"IMAGE=test.img.gz" in body
    assert (server.TFTP / PI / "config.txt").exists()
    assert fetch(f"{url}/job/aaaaaaaa")[0] == 404


def test_done_disarms_but_only_for_the_right_job(image, serve):
    url = serve(server.Handler)
    server.arm([PI], None, None)
    assert fetch(f"{url}/status/{PI}", b"job=wrong&state=done")[0] == 409
    assert server.read_json(server.JOBS / f"{PI}.json")["armed"]
    job = server.read_json(server.JOBS / f"{PI}.json")["job"]
    assert fetch(f"{url}/status/{PI}", f"job={job}&state=done".encode())[0] == 200
    assert not server.read_json(server.JOBS / f"{PI}.json")["armed"]
    assert not (server.TFTP / PI).is_symlink()


def test_files_outside_the_image_store_are_not_served(image, serve):
    url = serve(server.Handler)
    for path in ("/images/../jobs/x.json", "/images/nope.img.gz", "/boot/config.txt", "/ui-password", "/ssh/id_ed25519"):
        assert fetch(url + path)[0] == 404


def test_private_keys_are_refused():
    assert server.parse_keys(f"# mine\n{KEY}\n") == [KEY]
    with pytest.raises(ValueError, match="PRIVATE"):
        server.parse_keys("-----BEGIN OPENSSH PRIVATE KEY-----\n")
    with pytest.raises(ValueError, match="key 2"):
        server.parse_keys(f"{KEY}\nssh-ed25519 nonsense\n")


def test_customization_reaches_the_pi():
    (server.CUSTOM / "authorized_keys").write_text(KEY + "\n")
    (server.CUSTOM / "rootfs" / "etc").mkdir(parents=True)
    (server.CUSTOM / "rootfs" / "etc" / "a.conf").write_text("a")
    (server.CUSTOM / "customize.sh").write_text("touch /x\n")
    server.set_password("a good password")
    files = tar_contents()
    assert files["authorized_keys"] == KEY + "\n"
    assert files["rootfs/etc/a.conf"] == "a"
    assert files["customize.sh"].startswith("echo 'wlanpi:$6$") and files["customize.sh"].endswith("touch /x\n")


def test_remote_start_key_is_limited_to_one_command():
    server.set_remote_start(True)
    script = tar_contents()["customize.sh"]
    assert 'command="/usr/local/sbin/netboot-now",restrict ssh-ed25519 ' in script
    assert "PRIVATE" not in script
    server.set_remote_start(False)
    assert "customize.sh" not in tar_contents()


@pytest.mark.parametrize(
    "script", [server.GO, server.BLANK, server.UPGRADE, (server.SRC / "init").read_text(), (server.SRC / "udhcpc.sh").read_text()]
)
def test_shell_scripts_parse(script):
    subprocess.run(["sh", "-n"], input=script, text=True, check=True, timeout=10)


def test_tftp_log_fills_the_seen_list():
    server.TFTP_LOG.parent.mkdir()
    server.TFTP_LOG.write_text(f"Jan  1 10:00:00 dnsmasq-tftp[7]: file /data/tftp/{PI}/start4.elf not found for 192.0.2.50\n")
    server.read_tftp_log()
    assert server.read_json(server.SEEN / f"{PI}.json")["ip"] == "192.0.2.50"


def test_a_pi_can_add_itself_with_its_hostname(image, serve):
    url = serve(server.Handler)
    assert fetch(f"{url}/add/{PI}/wlanpi-abc.local")[0] == 200
    assert fetch(f"{url}/add/{PI}/%3Cscript%3E")[0] == 400
    assert fetch(f"{url}/add/nope/wlanpi-abc")[0] == 404
    fetch(f"{url}/job/{PI}")  # Later contact without a hostname keeps the name.
    assert server.read_json(server.SEEN / f"{PI}.json")["host"] == "wlanpi-abc"
    server.arm([PI], None, None)
    assert server.read_json(server.JOBS / f"{PI}.json")["label"] == "wlanpi-abc"


def allow_upgrades(url):
    server.set_remote_upgrade(True)
    server.saw(PI, "192.0.2.50")
    assert fetch(f"{url}/upgrade-ready/{PI}")[0] == 200


def test_upgrade_key_is_separate_and_limited_to_one_command(serve):
    url = serve(server.Handler)
    assert fetch(f"{url}/allow-upgrade")[0] == 404
    server.set_remote_upgrade(True)
    script = tar_contents()["customize.sh"]
    assert 'command="/usr/local/sbin/netboot-upgrade",restrict ssh-ed25519 ' in script
    assert "netboot-now" not in script and "PRIVATE" not in script
    allow = fetch(f"{url}/allow-upgrade")[1].decode()
    assert "PRIVATE" not in allow and "\0" not in allow
    subprocess.run(["sh", "-n"], input=allow, text=True, check=True, timeout=10)


def test_upgrade_needs_permission_and_a_disarmed_pi(image, serve, monkeypatch):
    monkeypatch.setattr(server, "ssh", lambda *a: ("192.0.2.50", "upgrade started"))
    with pytest.raises(SystemExit, match="allow-upgrade"):
        server.upgrade(PI)
    allow_upgrades(serve(server.Handler))
    server.arm([PI], None, None)
    with pytest.raises(SystemExit, match="armed"):
        server.upgrade(PI)
    server.disarm(PI)
    server.upgrade(PI)
    with pytest.raises(SystemExit, match="already upgrading"):
        server.upgrade(PI)
    monkeypatch.setattr(server, "UPGRADE_LIMIT", -1)
    assert server.upgrade_state(PI)["state"] == "error"


def test_upgrade_result_counts_only_for_the_right_upgrade(serve, monkeypatch):
    url = serve(server.Handler)
    sent = []
    monkeypatch.setattr(server, "ssh", lambda key, s, token: sent.append(token) or ("192.0.2.50", "upgrade started"))
    allow_upgrades(url)
    server.upgrade(PI)
    assert fetch(f"{url}/upgrade/{PI}", b"wrong 0\n")[0] == 409
    assert fetch(f"{url}/upgrade/{PI}", f"{sent[0]} 0\nSetting up wlanpi-common (1.1.68) ...\n".encode())[0] == 200
    u = server.upgrade_state(PI)
    assert (u["state"], u["detail"], u["ready"]) == ("done", "1 package upgraded", True)
    assert fetch(f"{url}/upgrade/{PI}", f"{sent[0]} 0\n".encode())[0] == 409


def test_a_pi_that_cannot_be_reached_is_not_left_upgrading(serve, monkeypatch):
    monkeypatch.setattr(server, "ssh", lambda *a: ("192.0.2.50", "Connection refused"))
    allow_upgrades(serve(server.Handler))
    with pytest.raises(SystemExit, match="Connection refused"):
        server.upgrade(PI)
    assert server.upgrade_state(PI)["state"] == "error"


@pytest.mark.parametrize(
    "code, log, want",
    [
        ("0", "All WLAN Pi packages are up-to-date\n", ("done", "already up to date")),
        ("1", "Error: Failed to check for available updates\n", ("error", "Failed to check for available updates")),
        ("0", "Setting up a\nE: Sub-process dpkg returned an error code (1)\n", ("error", "Sub-process dpkg returned an error code (1)")),
        ("127", "", ("error", "wlanpi-update stopped with exit code 127")),
    ],
)
def test_upgrade_result_comes_from_the_output(code, log, want):
    assert server.upgrade_result(code, log) == want


def test_a_reinstall_resets_upgrade_permission(image, serve):
    url = serve(server.Handler)
    allow_upgrades(url)
    server.set_remote_upgrade(False)
    server.arm([PI], None, None)
    assert fetch(f"{url}/custom/{PI}")[0] == 200
    assert not server.upgrade_state(PI)["ready"]


def test_upgrade_never_waits_for_an_answer(tmp_path):
    """Packages must see the noninteractive settings, which a real sudo would drop."""
    fake = {
        "sudo": "echo real sudo was used",
        "wlanpi-update": 'read a; sudo sh -c "echo answer=$a \\$DEBIAN_FRONTEND \\$APT_LISTCHANGES_FRONTEND"; cat "$CONF"',
        "curl": 'for a; do case "$a" in @*) cat "${a#@}" ;; esac; done',
    }
    for name, text in fake.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{text}\n")
        (tmp_path / name).chmod(0o755)
    conf = tmp_path / "apt.conf"
    script = server.UPGRADE.replace("/etc/apt/apt.conf.d/99netboot-upgrade", str(conf)).replace(
        "/proc/device-tree/serial-number", "/dev/null"
    )
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "CONF": str(conf)}
    r = subprocess.run(["sh", "-c", script, "x", "run", "ab12"], env=env, text=True, capture_output=True, timeout=10, check=False)
    assert r.stdout.startswith("ab12 0\nanswer=y noninteractive none\n"), r
    assert 'DPkg::Use-Pty "0"' in r.stdout and "--force-confold" in r.stdout
    assert not conf.exists()
