FROM ghcr.io/anomalyco/opencode:2.4.4

RUN apk add --no-cache ca-certificates git curl bash python3

COPY opencode.actor.jsonc /etc/opencode/opencode.jsonc
COPY actor-supervisor.py /usr/local/bin/actor-supervisor.py
COPY entrypoint.sh /usr/local/bin/opencode-actor-entrypoint.sh
RUN chmod +x /usr/local/bin/opencode-actor-entrypoint.sh /usr/local/bin/actor-supervisor.py

ENV OPENCODE_CONFIG=/etc/opencode/opencode.jsonc \
    HOME=/workspace/home \
    XDG_DATA_HOME=/workspace/xdg-data \
    XDG_STATE_HOME=/workspace/xdg-state \
    XDG_CACHE_HOME=/workspace/xdg-cache

EXPOSE 4096 4097
ENTRYPOINT ["/usr/local/bin/opencode-actor-entrypoint.sh"]
