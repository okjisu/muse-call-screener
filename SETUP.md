# Setup guide

Placeholder values only. Replace `192.0.2.10` with your host's LAN
address, `<THREAD_ID>` with your dedicated screener thread, and every
`<...>` value with your own. Read [SECURITY.md](SECURITY.md) first.

## Prerequisites

- A trusted always-on host on your LAN (the browser profile is a
  signed-in credential — treat the host accordingly)
- Asterisk with AudioSocket support, plus a SIP gateway phone or trunk
  that can deliver inbound calls to it
- Docker on the host
- Chromium in a container image you build/control, with Xvfb, x11vnc
  and websockify/noVNC if you want visual access to the standby page
- An assistant account with web live voice calls, signed in once in the
  container's browser profile
- Python 3 for the adapter/orchestrator; `websocket-client` for
  `orchestrate.py` (the bridge itself is stdlib-only)
- Two short 8 kHz WAV clips you record/generate yourself:
  a hold message (`connecting-8k.wav`) and a fallback message
  (`fallback-8k.wav`). They are not included in this repo.

## Overview

Three pieces run on the host:

1. **Browser container** — Chromium (signed-in profile, dedicated
   screener thread loaded) + `bridge.py`. Warm standby: page loaded,
   bridge injected, no live call while idle.
2. **Adapter container** — `adapter.py` on host networking, listening
   for Asterisk AudioSocket on `127.0.0.1:8094`, with Docker socket
   access so it can start/stop and exec into the browser container.
3. **Asterisk** — dialplan routes inbound calls to extension 723
   (bridge) with extension 722 as fallback. Examples in `examples/`.

## Steps

1. Copy `src/` to `/srv/call-bridge/` on the host (mounted read-only
   into the browser container at `/bridge`). Create
   `/srv/call-bridge/profile/` for the Chromium profile and
   `/srv/call-bridge-secrets/` (mode 700) holding `vnc-password.txt`
   (mode 600) with a password you choose. Never commit either.
2. Add your `connecting-8k.wav` and `fallback-8k.wav` clips alongside
   the source, or point `HOLD_WAV` / `FALLBACK_WAV` elsewhere.
3. Edit `src/coco-prime.txt` for your screener persona. Note the
   example tells emergency callers to dial 000 — change that to your
   local emergency number.
4. Start the browser container with
   `examples/run-browser-container.sh`, after replacing the image name,
   LAN address and `<THREAD_ID>`. Sign in to the assistant account via
   noVNC once; the profile persists in `/srv/call-bridge/profile`.
5. Configure Asterisk using `examples/extensions.conf.example` and
   `examples/pjsip.conf.example` as a starting point: caller-ID header
   capture to a JSON log, AudioSocket to the adapter on extension 723,
   fallback to 722 on setup failure/busy, and `trust_id_inbound` if
   your gateway sends `P-Asserted-Identity`. These snippets describe
   behaviour, not a tested drop-in config — adapt and test.
6. Run the adapter (host networking, Docker socket mounted, spool and
   recordings directories writable). See the environment table below.
7. Test without a phone call first: `src/synth_test.py` feeds synthetic
   8 kHz audio through AudioSocket and captures the reply.
8. Then place a real test call. Expect ~5–10 s of hold audio while the
   screener connects, a hard cap around 185 s, and hangup after
   goodbye.

## Environment variables (adapter)

| Variable | Default | Meaning |
|---|---|---|
| `BRIDGE_HOST` | `192.0.2.10` | Host running `bridge.py` (LAN address) |
| `CDP_URL` | `http://127.0.0.1:9223` | Chromium DevTools endpoint (host side) |
| `SETUP_TIMEOUT` | `90` | Seconds to wait for screener setup |
| `MAX_CALL_S` | `185` | Hard call cap in seconds |
| `INJECT_JS` | `/bridge/inject.js` | Path to the injection script |
| `HOLD_WAV` | `/bridge/connecting-8k.wav` | Hold message clip (8 kHz) |
| `FALLBACK_WAV` | `/bridge/fallback-8k.wav` | Fallback message clip (8 kHz) |
| `REC_FLAG` | `/bridge/record-calls.enabled` | Recording on only while this file exists |
| `REC_DIR` | `/spool/recordings` | Where mixed call WAVs are written |

## Ports

| Port | Bind | Purpose |
|---|---|---|
| 8094 | loopback | Asterisk AudioSocket → adapter |
| 8097 | LAN only | WebSocket, browser page ↔ bridge |
| 8098 | LAN only | Raw PCM in (caller → virtual mic), s16le mono 48 kHz |
| 8099 | LAN only | Raw PCM out (assistant voice → caller) |
| 6081 | LAN only | noVNC (password-protected) |
| 9223 | loopback | Chromium CDP (host side) |

None of the bridge ports are authenticated. LAN-only is a requirement,
not a suggestion — see [SECURITY.md](SECURITY.md).

## Outbound calling (optional)

1. A job runner writes a job JSON (destination, purpose, limits,
   callback, voicemail behaviour, max minutes) and an Asterisk call
   file that dials via your gateway/trunk, then connects the answered
   channel to a dedicated outbound extension feeding the same
   adapter. Use distinct AudioSocket UUIDs per direction so an
   inbound call can abort a waiting outbound session.
2. Pre-prime: start the voice session and render the outbound prime
   (see `examples/outbound-prime.example.txt`) before dialling.
   Buffer pre-answer speech; replay it on answer for person calls,
   discard and gate it for business/IVR numbers.
3. Guardrails: refuse to dial while a call is live, allowlist
   destinations, no retries. Decide your caller-ID presentation
   policy (shown vs hidden) before first use.
4. Recording and summaries reuse the inbound pipeline, with a job
   sidecar file so the summary can state the call's purpose/outcome.

## After-call summary (not included)

The author's setup polls the recordings folder and caller log, then
posts a dot-point summary and recording attachment to chat, sends a
one-line messaging-app text, and deletes recordings where the caller
never spoke. That hook is deployment-specific and intentionally left
out; build your own against `REC_DIR` and your caller-ID JSON log.
Caller-ID writer gotcha: never join shell commands with `;` inside a
single Asterisk `System()` line — it is parsed as a dialplan comment
and silently truncates the command.
