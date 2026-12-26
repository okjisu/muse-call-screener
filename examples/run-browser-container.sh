#!/bin/sh
# Recreate assistant-call container on the host.
# Chromium sandbox stays on (no --no-sandbox); if your host kernel/
# Docker seccomp profile cannot run it, that is a deliberate, documented
# downgrade to make locally, not the default. --disable-web-security
# remains because the assistant site's CSP blocks the loopback bridge
# WebSocket; use a dedicated profile that visits nothing else, and
# keep this container on its own network where possible. CDP binds
# loopback inside the container and is not published.
# Warm standby: restart unless-stopped, Chromium signed in + thread
# loaded, bridge injected by adapter watchdog, NO live call while idle.
# Call thread: dedicated screener thread (placeholder below).
# VNC password: /srv/call-bridge-secrets/vnc-password.txt
# (mode 600, dir 700; mounted read-only as /run/secrets/vnc-pass).
export DOCKER_CONFIG=/tmp/docker-config
# Required: bridge PCM ports are published on the LAN address below.
# Generate once (openssl rand -hex 32), store mode 600, and give the
# adapter the same BRIDGE_TOKEN. The browser WebSocket (8097) only
# accepts loopback peers inside the container regardless.
: "${BRIDGE_TOKEN:?set BRIDGE_TOKEN}"
D=docker
$D rm -f assistant-call
$D run -d --name assistant-call --restart unless-stopped \
  -p 127.0.0.1:6081:6080 \
  -e BRIDGE_HOST=0.0.0.0 -e BRIDGE_TOKEN="$BRIDGE_TOKEN" --shm-size=1g \
  -p 192.0.2.10:8097:8097 -p 192.0.2.10:8098:8098 -p 192.0.2.10:8099:8099 \
  -v /srv/call-bridge/profile:/profile \
  -v /srv/call-bridge:/bridge:ro \
  -v /srv/call-bridge-secrets/vnc-password.txt:/run/secrets/vnc-pass:ro \
  --entrypoint sh call-bridge-browser:latest -c "rm -f /tmp/.X99-lock /profile/Singleton*; python3 /bridge/bridge.py > /tmp/bridge.log 2>&1 & Xvfb :99 -screen 0 800x600x24 & sleep 2; DISPLAY=:99 x11vnc -display :99 -forever -shared -passwdfile /run/secrets/vnc-pass -rfbport 5900 -bg -o /tmp/vnc.log; websockify --web=/usr/share/novnc 6080 localhost:5900 & DISPLAY=:99 chromium --window-size=800,600 --disable-gpu --disable-threaded-animation --disable-extensions --no-first-run --disable-web-security --disable-background-timer-throttling --disable-renderer-backgrounding --disable-backgrounding-occluded-windows --user-data-dir=/profile --remote-debugging-port=9222 --remote-debugging-address=127.0.0.1 --use-fake-ui-for-media-stream --use-fake-device-for-media-stream --autoplay-policy=no-user-gesture-required https://muse.ai/thread/<THREAD_ID>"
