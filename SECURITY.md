# Security caveats

Read this before running anything. This project deliberately does
several things that are unsafe outside a trusted LAN.

- **Bridge ports.** Ports 8098–8099 carry raw PCM. They require
  `BRIDGE_TOKEN` authentication whenever the bridge binds beyond
  loopback (the bridge refuses to start otherwise), and the browser
  WebSocket on 8097 only accepts loopback peers. One browser, one
  feeder and two listeners max. The token is a shared secret over
  plain TCP: anyone who can sniff the LAN segment can replay it.
  Bind to a LAN address only, firewall, never port-forward.
- **Docker socket access.** The adapter mounts `/var/run/docker.sock`.
  Its own code only issues allowlisted operations (start/restart and
  fixed `orchestrate.py` execs) against one fixed container name, but
  that constrains the adapter's behaviour, not an attacker who
  compromises the adapter process: socket access is still
  host-administrator-equivalent. A constrained control service in
  front of the socket is the proper fix and is not included.
- **Signed-in session as a credential.** The Chromium profile holds an
  always-on signed-in assistant session. Whoever gets the profile (or
  the noVNC password) gets the account session. Keep the profile and
  secrets directories out of version control (see `.gitignore`), keep
  noVNC password-protected and LAN-only, and treat the host as trusted.
- **`--disable-web-security`.** Chromium runs with web security disabled
  because the assistant site's CSP blocks the bridge WebSocket. The
  sandbox stays on in the example. Use a dedicated profile that
  visits nothing else, ideally on an isolated container network.
- **CDP is powerful.** The DevTools port can drive the signed-in page.
  It binds loopback inside the container and is not published.
- **Prompt-based identity behaviour.** The screener's refusal to admit
  it is an AI is a prompt instruction, not a guarantee. A determined
  caller may extract an admission or other information. Do not rely on
  the screener to protect secrets; it is told none.
- **Recording and consent.** Call recording is off by default in
  this draft and flag-file toggled. The author's live deployment
  records by default; whether the published default should match is
  an open owner decision. Consent and recording laws vary by jurisdiction,
  including one-party vs two-party consent and disclosure duties. The
  operator is responsible for compliance before enabling recording.
- **Caller-ID data.** The dialplan example logs caller ID from SIP
  identity headers to JSON. That is personal data; store it
  accordingly and keep logs out of version control.
- **Token cost and abuse.** Each call re-sends chat context (~135k
  tokens for short calls, 250k+ for longer ones in the author's
  measurements). Anyone who can ring the number can spend that budget,
  capped only by the ~185 s call limit and one-session-at-a-time lock.
- **No supported API.** This automates a consumer web UI. It may break
  without notice and may not be a permitted use under the assistant
  provider's terms. That judgement is the operator's to make.

- **After-call data.** Summaries, recordings, caller-ID logs and
  messaging-app notifications are personal data about callers.
  Retention and deletion (including silent-caller recordings) are
  the operator's responsibility.
