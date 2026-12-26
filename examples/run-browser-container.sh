#!/bin/sh
# Recreate assistant-call container on the host (run on the host host).
# Warm standby: restart unless-stopped, Chromium signed in + thread
# loaded, bridge injected by adapter watchdog, NO live call while idle.
# Call thread: dedicated screener thread (placeholder below).
# VNC password: /srv/call-bridge-secrets/vnc-password.txt
# (mode 600, dir 700; mounted read-only as /run/secrets/vnc-pass).
export DOCKER_CONFIG=/tmp/docker-config
D=docker
$D rm -f assistant-call
$D run -d --name assistant-call --restart unless-stopped \
  -p 127.0.0.1:6081:6080 -p 127.0.0.1:9223:9222 \
  -p 192.0.2.10:8097:8097 -p 192.0.2.10:8098:8098 -p 192.0.2.10:8099:8099 \
  -v /srv/call-bridge/profile:/profile \
  -v /srv/call-bridge:/bridge:ro \
  -v /srv/call-bridge-secrets/vnc-password.txt:/run/secrets/vnc-pass:ro \
  --entrypoint sh call-bridge-browser:latest -c "rm -f /tmp/.X99-lock /profile/Singleton*; python3 /bridge/bridge.py > /tmp/bridge.log 2>&1 & Xvfb :99 -screen 0 800x600x24 & sleep 2; DISPLAY=:99 x11vnc -display :99 -forever -shared -passwdfile /run/secrets/vnc-pass -rfbport 5900 -bg -o /tmp/vnc.log; websockify --web=/usr/share/novnc 6080 localhost:5900 & DISPLAY=:99 chromium --window-size=800,600 --disable-gpu --disable-threaded-animation --disable-extensions --no-first-run --no-sandbox --disable-dev-shm-usage --disable-web-security --disable-background-timer-throttling --disable-renderer-backgrounding --disable-backgrounding-occluded-windows --user-data-dir=/profile --remote-debugging-port=9222 --remote-debugging-address=0.0.0.0 --use-fake-ui-for-media-stream --use-fake-device-for-media-stream --autoplay-policy=no-user-gesture-required https://muse.ai/thread/<THREAD_ID>"
