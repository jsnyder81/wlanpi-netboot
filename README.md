[![CI](https://github.com/jsnyder81/wlanpi-netboot/actions/workflows/ci.yml/badge.svg)](https://github.com/jsnyder81/wlanpi-netboot/actions/workflows/ci.yml) [![License](https://img.shields.io/badge/License-BSD_3--Clause-blue.svg)](LICENSE)

# wlanpi-netboot

Installs WLAN Pi OS on Raspberry Pi based WLAN Pis over the network, so nobody has to pull and flash SD cards. One Docker Compose project provides DHCP, TFTP, the images, a web page and an MCP server. This is a personal project, not an official WLAN Pi release.

## Features

- Netboots a small installer that writes a WLAN Pi OS release to the Pi's SD card, checks it, and reboots into it.
- Erases a Pi only if you armed its serial number. It disarms itself after a successful install.
- Takes any WLAN Pi OS release from 26.x on, or your own build.
- Adds your SSH keys, a password, files and a script to every install.
- Runs Kea for one subnet, or works with the DHCP server you have. Kea won't start if another DHCP server answers on the network.
- Runs on amd64 or arm64.

Supported boards: CM4, CM5 and Raspberry Pi 5, booting from an SD card. The WLAN Pi Go is not supported.

## Installation

You need a Linux machine with a static address on the Pis' wired network, and Docker with Compose 2.24 or later. Docker Desktop on macOS or Windows will not work, because DHCP and TFTP need the host's network.

```bash
git clone https://github.com/jsnyder81/wlanpi-netboot.git
cd wlanpi-netboot
cp .env.example .env
nano .env
docker compose up -d
docker compose logs setup web
```

In `.env`, set at least `SERVER_IP` and `DHCP_POOL`. The `setup` log says if something is wrong. The `web` log shows the password for the web page at `http://SERVER_IP:8070` (any user name). The first start also downloads the latest release, about 1.6 GB.

> [!WARNING]
> Every port is plain HTTP, with no HTTPS. Run this on a secure, trusted network, or put your own HTTPS proxy in front of the web page. See [Security](#security).

### Using Your Own DHCP Server

Set `COMPOSE_PROFILES=` (empty) in `.env`. On your DHCP server, set option 66 (TFTP server name) to `SERVER_IP` for the Pis' subnet. It has to be an address, not a name. Options 43, 60 and 67 are not needed.

The Pis may be on another subnet, as long as they can reach `SERVER_IP` on UDP 69 and TCP 8069.

### Preparing the Pis

A Pi netboots when network is in its boot order and nothing bootable is on its card. Check it on the Pi:

```bash
sudo rpi-eeprom-config | grep BOOT_ORDER
```

The value is read from right to left, and `2` is network.

| Board | Usual value | What to do |
|---|---|---|
| CM4 | `0xf241` or `0xf25641` | Nothing. Without a `2`, it needs a USB `rpiboot` flash. |
| CM5 | Varies | Nothing if it has a `2` |
| Raspberry Pi 5 | `0xf461` | Set `0xf2461` |

To change it on a Raspberry Pi 5:

```bash
sudo rpi-eeprom-config > boot.conf
sed -i 's/^BOOT_ORDER=.*/BOOT_ORDER=0xf2461/' boot.conf
sudo rpi-eeprom-config --apply boot.conf
sudo reboot
```

## Usage

1. Open the web page. A Pi that has tried to netboot is already in the list. Under **Add a Pi**, the page has a command that makes a running Pi add itself, named after its hostname.
2. Press **Arm** and choose an image.
3. Start the installer on the Pi. The page shows the exact command for a Pi that still boots. For a blank card, put it in and power on.
4. Watch the progress on the page.

To install several Pis, tick them (or **Select all**) and press **Arm**. The page names every Pi that will be erased before you confirm. Then press **Start**. It restarts the Pis that were installed with [remote start](#remote-start) on, and shows the command to run on the others.

The same things work from the command line:

```bash
./netboot releases
./netboot arm 1a2b3c4d --name wlanpi-abc --image 26.10-DeadEye
./netboot status
./netboot --help
```

### Your Own Builds

Upload the image on the web page, or copy it to `drop/` and add it:

```bash
./netboot add my-build.img.gz --as my-build
```

### Customizing Installs

Set these on the web page, or edit `custom/`. They apply to the next install.

- `custom/authorized_keys`: public SSH keys for the `wlanpi` user.
- `./netboot password`: the password for the `wlanpi` user. Without it, WLAN Pi OS asks for a new password at the first login, and SSH keys do not work in scripts until then.
- `custom/rootfs/`: files to copy. `custom/rootfs/etc/foo.conf` becomes `/etc/foo.conf`, and `custom/rootfs/boot/firmware/` is the boot partition.
- `custom/customize.sh`: a script that runs as root inside the new system before its first boot. See `customize.sh.example`.

### Remote Start

Off by default. Turn it on with the web page or `./netboot remote-start on`. Each later install then gets an SSH key that lets this server restart the Pi into the installer. On the Pi, the key can only run `/usr/local/sbin/netboot-now`, which does nothing unless the server says that Pi is armed.

### Upgrading Installed Pis

Runs `wlanpi-update` on a Pi, which upgrades its WLAN Pi packages and keeps its data. It doesn't move the Pi to a new WLAN Pi OS release; reinstall for that. The Pi needs internet access.

Off by default. Turn it on with the web page or `./netboot remote-upgrade on`. Each later install then gets a second SSH key that can only run `/usr/local/sbin/netboot-upgrade`. To allow it on a Pi that's already installed, run this on the Pi:

```bash
curl -s http://SERVER_IP:8069/allow-upgrade | sudo sh
```

Then press **Upgrade** on the page, or:

```bash
./netboot upgrade 1a2b3c4d      # or: all
./netboot log --upgrade 1a2b3c4d
```

Config files changed on the Pi are kept. To take the permission back, turning the setting off isn't enough: also delete the `netboot-upgrade` line from `/root/.ssh/authorized_keys` on the Pi.

### MCP Server

The address is `http://SERVER_IP:8070/mcp` (streamable HTTP, stateless), with the bearer token from the `web` log. It is read-only until `MCP_ALLOW_WRITE=1`. It cannot read or change the SSH keys, password or script. For LiteLLM:

```yaml
mcp_servers:
  netboot:
    url: "http://SERVER_IP:8070/mcp"
    transport: "http"
    auth_type: "bearer_token"
    auth_value: os.environ/NETBOOT_MCP_TOKEN
```

### Security

This server has no HTTPS. Passwords, tokens and everything else it sends or receives can be read by anyone who can see the traffic. Run it in a secure environment, such as an isolated provisioning network, and never expose its ports to the internet.

- Port 8069 is HTTP only and has no login, because the Pis use it. Anyone on the network can read the images, your files and script, and the hash of the `wlanpi` password there. Use a strong password.
- Port 8070 (web page and MCP server) needs a login but is HTTP only, so the web password and MCP token cross the network unencrypted.
- Netbooting is not authenticated. Another machine on the same network could pretend to be this server. Use a network you trust.

#### Using an HTTPS Proxy

You can put your own HTTPS reverse proxy in front of port 8070. None is included.

- Give the web page its own host name. It does not work under a path such as `/netboot/`.
- Pass the `Authorization` header through, and allow request bodies as large as the images you upload.
- Use the `https://` address for MCP clients too.
- Block port 8070 in the firewall for everything but the proxy. It listens on all of the server's addresses, so otherwise it can still be reached without HTTPS.

Leave port 8069 as it is. The Pis connect to `SERVER_IP` over plain HTTP and cannot use HTTPS, so a proxy does not protect installs. They still need a trusted network.

## Components

| Service | Purpose |
|---|---|
| `setup` | Checks `.env`, writes the other services' configuration and exits |
| `dhcp` | Kea, only with `COMPOSE_PROFILES=dhcp` |
| `tftp` | dnsmasq, serving the installer to armed Pis |
| `http` | Images and install status for the Pis |
| `web` | Web page, MCP server and the `./netboot` command |

`installer/` holds the part that runs on the Pis. Its kernel comes from the first image you add, so a broken kernel in a later release cannot break the installer. `./netboot build-installer IMAGE` changes it.

## Quick Local Test

```bash
docker compose ps
curl http://SERVER_IP:8069/health
curl tftp://SERVER_IP/test
```

The second command prints `ok`. The third should fail with `File Not Found`, which means TFTP answers. See [TROUBLESHOOTING.md](TROUBLESHOOTING.md) if a Pi does not netboot.

## Development & Contributing

See [WLAN-Pi/developers](https://github.com/WLAN-Pi/developers) for commit conventions and setup guides. Repo-specific commands:

```bash
tox -e lint     # check style
tox -e format   # auto-format
tox             # run tests
```

After changing anything in `app/` or `installer/`, run `docker compose up -d --build`.

## Changelog / Releases

See [Releases](https://github.com/jsnyder81/wlanpi-netboot/releases).

## Open Source Software

The image is built from Debian packages, including [Kea](https://www.isc.org/kea/), [dnsmasq](https://thekelleys.org.uk/dnsmasq/doc.html), [mtools](https://www.gnu.org/software/mtools/) and [BusyBox](https://busybox.net/). Firmware and kernels come from the WLAN Pi OS image you install.

## Authors

- Jake Snyder ([@jsnyder81](https://github.com/jsnyder81))

## License

[BSD 3-Clause](LICENSE)
