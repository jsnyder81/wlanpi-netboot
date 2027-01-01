# One image for every service. Debian 13 matches WLAN Pi OS and runs on amd64 and arm64.
FROM debian:trixie-slim

# busybox-static goes into the installer that runs on the Pis, so it is always
# arm64, whatever this server is. It is only unpacked here, never run.
RUN dpkg --add-architecture arm64 \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates dnsmasq-base iproute2 kea-dhcp4-server mtools openssh-client openssl python3 \
    && cd /tmp \
    && apt-get download busybox-static:arm64 \
    && dpkg-deb -x busybox-static_*_arm64.deb /tmp/busybox \
    && mkdir -p /app/installer \
    && cp /tmp/busybox/usr/bin/busybox /app/installer/busybox \
    && rm -rf /tmp/busybox* /var/lib/apt/lists/*

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY app/ ./
COPY installer/ ./installer/
