# Troubleshooting

Start with `docker compose ps` and `docker compose logs`. Every service but `setup` should be up. `setup` should have exited with code 0.

## Setup Fails

`docker compose logs setup` names the setting to fix in `.env`. Then run `docker compose up -d` again.

## DHCP Is Not Running

`docker compose logs dhcp` names the other DHCP server that answered. Either turn that one off, or keep it and follow [Using Your Own DHCP Server](README.md#using-your-own-dhcp-server). `DHCP_IGNORE_OTHERS=1` skips the check, for example when the other server ignores the Pis.

## A Pi Does Not Netboot

Watch what reaches the server while the Pi boots with no SD card:

```bash
sudo tcpdump -ni any port 67 or port 68 or port 69
```

| What you see | Likely cause |
|---|---|
| Nothing | Network is not in the boot order, or a cable or switch port problem |
| DHCP but no TFTP | The DHCP server does not send option 66, or sends a name instead of an address |
| TFTP requests with no answer | A firewall is blocking UDP 69 |
| `file ... not found` in `data/log/tftp.log` | Netboot works, and the Pi is not armed |

Boards with two Ethernet ports may only netboot from the one built into the Pi or Compute Module.

## An Install Fails

`./netboot status` shows the reason. The card is left unbootable on purpose, so the Pi netboots and tries again. After three tries it waits until you disarm it and arm it again.

| Reason | Meaning |
|---|---|
| `no-sd-card` | No SD card was found. eMMC, NVMe and USB disks are not used. |
| `checksum-mismatch` | The image was damaged on the way to the Pi |
| `customize.sh-exit-N` | Your script failed. `./netboot log SERIAL` shows its output. |
| `custom-download` | `custom/` has a problem. `./netboot custom` shows it. |

## SSH Asks for a New Password

WLAN Pi OS expires its default password. Set your own with `./netboot password` before the next install.

## The Server's Address Changed

Change `SERVER_IP` in `.env` and run `docker compose up -d`. The installer is rebuilt for the new address. Pis installed earlier with remote start still have the old address, so reinstall them once with the command from the web page.
