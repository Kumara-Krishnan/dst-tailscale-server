# Don't Starve Together dedicated server (64-bit), installed and updated by SteamCMD at runtime.
FROM ubuntu:24.04

RUN dpkg --add-architecture i386 \
 && apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates curl tini procps \
      lib32gcc-s1 lib32stdc++6 libcurl3t64-gnutls \
 && rm -rf /var/lib/apt/lists/*

# SteamCMD from Valve's CDN; it self-updates into /opt/steamcmd (a volume) on first run.
RUN mkdir -p /opt/steamcmd-dist \
 && curl -fsSL https://cdn.steamstatic.com/client/installer/steamcmd_linux.tar.gz \
    | tar -xz -C /opt/steamcmd-dist \
 && mkdir -p /opt/steamcmd /dst/game /dst/saves /dst/ugc /dst/config /home/ubuntu/Steam \
 && chown -R 1000:1000 /opt/steamcmd /opt/steamcmd-dist /dst /home/ubuntu

COPY --chmod=0755 run.sh /usr/local/bin/run.sh

USER 1000:1000
ENV HOME=/home/ubuntu
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/run.sh"]
