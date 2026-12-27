# Muse call screener

Leverage Muse AI to answer your phone. Muse can't receive calls, so
this bridges a real phone number into Muse's live voice chat and lets
Muse screen your callers: it answers as "Coco" (in the example prime
prompt), asks who is calling and why, takes a message and callback
number, and closes within about three minutes. After the call, the
operator gets a dot-point summary plus the recording in chat, and a
short message on a messaging app. The after-call hook is
deployment-specific and not included. Its behaviour is documented
below so you can build your own.

Optional: Tailscale (or another VPN) for remote admin access to
noVNC — do not publish it to the LAN or internet.

Install: see [SETUP.md](SETUP.md). Security caveats: [SECURITY.md](SECURITY.md).

> **Status: personal hack.** It works for the author. Expect breakage,
> especially when the assistant's web UI changes. No supported
> telephony API is involved. See [Limitations](#limitations) and
> [SECURITY.md](SECURITY.md) before running any of this.

## Why a bridge?

The assistant's live voice call has no telephony API. So caller audio is
bridged into a headless Chromium running the assistant's web live-call
UI, and the assistant's voice is tapped back out to the phone line:

- `inject.js` overrides `getUserMedia` in the page with a virtual
  microphone fed by caller audio, and taps the remote audio track.
- `bridge.py` moves raw PCM between the browser and the phone side.
- `adapter.py` connects Asterisk (AudioSocket, 8 kHz) to the bridge
  (48 kHz), plays hold audio while the screener connects, and enforces
  a hard call cap.
- `orchestrate.py` drives Chromium over CDP: warm standby page, inject
  the bridge, send the screener prime prompt, click Call.

## Potential uses

Built-in phone screening asks one fixed question. Here the prompt is yours to write, so the same number can do different jobs. A shop can take orders and callback numbers after hours. A tradie can collect the job, address and urgency, with a tidy brief waiting in chat. Support calls can start with the order number, with only refunds passed to a human. Rental enquiries can be asked budget, move-in date and household size before anyone rings back.

It also works defensively. An elderly parent's line can let family ring through and screen out scams. A second number for selling online can screen buyers and keep your address private until you approve giving it out.

## Features

**Telephony**
- Asterisk integration over AudioSocket, real-time audio both ways
- Caller ID captured from SIP headers before the screener answers
- Busy-call handling and a hard call-duration cap

**Conversation**
- Editable screener prompt, so the same number can take messages, bookings or orders
- Warm standby browser page, so callers wait seconds, not a cold start
- Hold audio while the screener connects

**Audio**
- 8 kHz phone audio converted to 48 kHz browser audio and back
- Anti-alias filtering, splice repair and de-clicking
- Bounded buffering with paced 20 ms frames

**Testing**
- Synthetic AudioSocket test, no phone line needed
- Adapter and bridge kept separate, so each can be tested alone

## Architecture

```mermaid
flowchart LR
    Caller --> Gateway["Mobile gateway phone (SIP)"]
    Gateway --> Asterisk
    Asterisk -->|"ext 723: caller-ID header capture"| Adapter["adapter.py<br/>AudioSocket 8 kHz"]
    Adapter -->|"hold sequence, 8k→48k upsample"| Bridge["bridge.py<br/>WS 8097, PCM TCP 8098/8099"]
    Bridge --> Inject["inject.js in Chromium<br/>virtual mic + audio tap"]
    Inject --> Assistant["Assistant live voice call<br/>dedicated chat thread"]
    Orchestrate["orchestrate.py<br/>CDP control"] --> Inject
    Asterisk -.->|"ext 722 fallback screener"| Fallback["Separate LLM screener"]
```

## How a call flows

1. A call arrives via a SIP gateway/trunk into Asterisk.
2. Extension 723 captures caller ID from SIP identity headers
   (`P-Asserted-Identity` etc.) into a JSON log, then hands audio to
   `adapter.py` over AudioSocket. Example dialplan snippets are in
   [`examples/`](examples/) — adapt them; they are not a turnkey config.
3. The caller hears a hold sequence: two seconds of silence, a hold
   message clip once, then a continuous two-tone (440/554 Hz) until the
   screener answers. Warm-standby setup takes roughly 5–10 seconds.
4. `orchestrate.py` primes the assistant with the screener prompt
   ([`src/coco-prime.txt`](src/coco-prime.txt)) and clicks Call.
5. Audio flows both ways: caller 8 kHz upsampled to 48 kHz into the
   virtual mic; assistant voice downsampled 48 kHz → 8 kHz through a
   63-tap anti-alias FIR, with splice repair, de-click, paced 20 ms
   frames and comfort noise.
6. The screener is warm but hurried: one question at a time, never
   discloses operator details, deflects identity probes, wraps up by
   2:30, hangs up after goodbye. A hard cap (~185 s) ends the call
   regardless.
7. On setup failure or a busy screener, calls fall back to extension
   722, a separate LLM screener with deterministic identity-probe
   handling (not included in this repo).

Call recording (mixed caller+screener WAV) is **off by default** in
this draft's `adapter.py` and enabled only while a flag file exists.
The author's live deployment runs with recording on by default —
that is an operator decision, not a recommendation.
Recording laws vary by jurisdiction — see [SECURITY.md](SECURITY.md).

## After-call pipeline (documented, not included)

- Caller-ID capture: identity headers (`P-Asserted-Identity`,
  `P-Preferred-Identity`, `From`) plus `CALLERID(num)` written to a
  JSON log per call. Gotcha that cost a day: joining two shell
  commands with `;` inside one Asterisk `System()` line truncates
  the line — Asterisk treats `;` as a dialplan comment. Use separate
  `System()` lines.
- Summary: after each call, a dot-point summary (caller, name/company,
  reason, callback, outcome) with the recording attached is posted
  to the operator's chat, plus a 1–2 line messaging-app text.
- Silent-caller recordings (robocalls that hang up after the
  greeting) are deleted automatically; if unsure whether the caller
  spoke, the recording is kept.

## Repository layout

- `src/adapter.py` — Asterisk AudioSocket ↔ bridge adapter
- `src/bridge.py` — WebSocket + raw PCM TCP bridge (stdlib only)
- `src/inject.js` — in-page virtual microphone and remote-audio tap
- `src/orchestrate.py` — CDP control: warm / start / stop
- `src/coco-prime.txt` — example screener prime prompt
- `src/synth_test.py` — synthetic AudioSocket test (no phone call)
- `examples/` — example dialplan, PJSIP notes, container run script,
  environment variables
- `SETUP.md` — step-by-step setup with placeholder values only

## Screenshots / diagram

<!-- Placeholder: add a screenshot of the warm-standby page and a photo
     or diagram of the gateway hardware here. Do not include real
     caller numbers, thread IDs, or signed-in account details. -->

## Limitations

- Depends on the Muse web UI's internals (DOM, Call button, audio
  tracks, and a CSP workaround via `--disable-web-security`). It will
  break when the UI changes. No supported API is used.
- Bridge PCM ports require `BRIDGE_TOKEN` when bound beyond loopback
  and the browser WebSocket only accepts loopback peers. The adapter
  still has Docker socket access (allowlisted operations only, but
  see SECURITY.md). Never expose any of this to the internet.
- A signed-in assistant session sits always-on in the container
  profile. noVNC is password-protected, but the profile itself is a
  credential. Treat the host as trusted.
- Screener identity behaviour is prompt-based, not guaranteed: a
  determined caller may get the assistant to admit it is an AI. The
  fallback screener handles probes deterministically in code.
- Recording callers: consent/recording laws vary by jurisdiction. The
  operator is responsible for compliance.
- Latency: setup ~5–10 s warm (hold message and tones cover it); turn
  latency is dominated by the assistant, the bridge adds ~10–30 ms.
- Token cost: each call re-sends the chat context. Short calls have
  measured ~135k tokens; longer screening calls 250k+.
- Known rough edges: the opening greeting occasionally duplicates;
  a determined caller may get an AI admission despite the prime.

## Licence

MIT — see [LICENSE](LICENSE).
