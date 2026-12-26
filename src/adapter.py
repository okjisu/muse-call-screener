#!/usr/bin/env python3
"""Asterisk AudioSocket (8kHz) <-> assistant-call bridge (48kHz) adapter.

Runs in its own host-network container `assistant-adapter` on the host.
Listens 127.0.0.1:8094 (AudioSocket, ext 723). On session start:
  1. caller hears hold tones immediately
  2. docker-start assistant-call, wait CDP, inject bridge, click Call
  3. when virtual call connected, open audio both ways
     caller 8k -> upsample 48k -> bridge 8098 (assistant mic)
     bridge 8099 (assistant voice) -> downsample 8k -> caller, paced 20ms
Warm standby : assistant-call stays running, Chromium
signed in + thread loaded + bridge injected, NO live call while idle.
Watchdog re-warms/restarts if page/session dies. On caller hangup:
end virtual call only, return to warm standby. On setup failure: play
fallback message, terminate. One session at a time; a second caller
gets the fallback message.
Docker control via /var/run/docker.sock (mounted), allowlisted
operations on one fixed container only (still host-equivalent if
the adapter itself is compromised; see SECURITY.md). Bridge PCM
ports use BRIDGE_TOKEN when set; adapter binds loopback only.
"""
try:
    import audioop
except ImportError:  # Python 3.13+ removed audioop; use the backport
    import audioop_lts as audioop
import http.client, json, math, os, re, socket, struct, threading, uuid
import time, urllib.request, wave

AS_HOST, AS_PORT = "127.0.0.1", 8094
BRIDGE_HOST = os.environ.get("BRIDGE_HOST", "192.0.2.10")
CDP = os.environ.get("CDP_URL", "http://127.0.0.1:9223")
SETUP_TIMEOUT = int(os.environ.get("SETUP_TIMEOUT", "90"))
MAX_CALL_S = int(os.environ.get("MAX_CALL_S", "185"))  # hard cap ~3min
INJECT = os.environ.get("INJECT_JS", "/bridge/inject.js")
FALLBACK_WAV = os.environ.get("FALLBACK_WAV", "/bridge/fallback-8k.wav")
HOLD_WAV = os.environ.get("HOLD_WAV", "/bridge/connecting-8k.wav")
FAIL_DIR = os.environ.get("FAIL_DIR", "/spool")
BRIDGE_TOKEN = os.environ.get("BRIDGE_TOKEN", "")
CONTAINER = os.environ.get("BROWSER_CONTAINER", "assistant-call")
if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", CONTAINER):
    raise SystemExit("invalid BROWSER_CONTAINER")
# Call recording: OFF by default. Enabled only while
# /bridge/record-calls.enabled exists; toggle by creating/removing it.
REC_FLAG = os.environ.get("REC_FLAG", "/bridge/record-calls.enabled")
REC_DIR = os.environ.get("REC_DIR", "/spool/recordings")  # /bridge is ro
session_lock = threading.Lock()
session_active = threading.Event()
warm_lock = threading.Lock()

def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)

# ---------- docker via unix socket ----------
class DockerHTTP(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout if isinstance(self.timeout,(int,float)) else 30)
        self.sock.connect("/var/run/docker.sock")

ALLOWED_POSTS = {"/containers/%s/start" % CONTAINER,
                 "/containers/%s/restart?t=5" % CONTAINER}
ALLOWED_EXECS = {("python3", "/bridge/orchestrate.py", m)
                 for m in ("warm", "warm-reload", "start", "stop")}
CDP_PROBE = ("python3", "-c",
             "import urllib.request;print(urllib.request.urlopen("
             "'http://127.0.0.1:9222/json/list',timeout=3).status)")
ALLOWED_EXECS.add(CDP_PROBE)

def docker_post(path):
    if path not in ALLOWED_POSTS:
        raise ValueError("docker operation not allowlisted: %r" % path)
    c = DockerHTTP("localhost")
    c.request("POST", path)
    r = c.getresponse(); r.read(); c.close()
    return r.status

# ---------- orchestration via docker exec (CDP loopback-only) ----------
def docker_exec(cmd, timeout=100):
    if tuple(cmd) not in ALLOWED_EXECS:
        raise ValueError("docker exec not allowlisted: %r" % (cmd,))
    c = DockerHTTP("localhost")
    body = json.dumps({"AttachStdout": True, "AttachStderr": True,
                       "Cmd": cmd}).encode()
    c.request("POST", "/containers/%s/exec" % CONTAINER, body,
              {"Content-Type": "application/json"})
    r = c.getresponse(); eid = json.loads(r.read())["Id"]; c.close()
    c = DockerHTTP("localhost", timeout=timeout)
    body = json.dumps({"Detach": False, "Tty": False}).encode()
    c.request("POST", "/exec/%s/start" % eid, body,
              {"Content-Type": "application/json"})
    r = c.getresponse(); raw = r.read(); c.close()
    # strip docker multiplexed stream headers (8 bytes per frame)
    out = b""; i = 0
    while i + 8 <= len(raw):
        n = struct.unpack(">I", raw[i+4:i+8])[0]
        out += raw[i+8:i+8+n]; i += 8 + n
    return out.decode("utf-8", "replace")

def container_running():
    try:
        c = DockerHTTP("localhost")
        c.request("GET", "/containers/%s/json" % CONTAINER)
        r = c.getresponse(); d = json.loads(r.read()); c.close()
        return bool(d.get("State", {}).get("Running"))
    except Exception:
        return False

def warm_standby(reason=""):
    """Ensure assistant-call running + page loaded + bridge injected, no call."""
    if not warm_lock.acquire(timeout=120):
        log("warm: lock timeout", reason); return False
    try:
        return _warm_standby(reason)
    finally:
        warm_lock.release()

def _warm_standby(reason=""):
        mode = "warm" if reason == "watchdog" else "warm-reload"
        if not container_running():
            log("warm: docker start assistant-call", reason,
                docker_post("/containers/%s/start" % CONTAINER))
        out = docker_exec(["python3", "/bridge/orchestrate.py", mode], 90)
        ok = "WARM" in out
        log("warm:", "ok" if ok else "FAILED", out.strip().replace("\n", " | ")[-300:])
        return ok

def watchdog():
    while True:
        time.sleep(120)
        if session_active.is_set() or session_lock.locked():
            continue
        try:
            if not warm_standby("watchdog"):
                log("watchdog: restarting assistant-call")
                docker_post("/containers/%s/restart?t=5" % CONTAINER)
                time.sleep(10)
                warm_standby("watchdog-restart")
        except Exception as e:
            log("watchdog error:", type(e).__name__)

def start_virtual_call(deadline):
    t0 = time.time()
    if container_running():
        log("assistant-call warm (already running)")
    else:
        log("docker start assistant-call:", docker_post("/containers/%s/start" % CONTAINER))
    # wait CDP inside container via exec probe
    while time.time() < deadline:
        try:
            out = docker_exec(["python3", "-c",
                "import urllib.request;print(urllib.request.urlopen("
                "'http://127.0.0.1:9222/json/list',timeout=3).status)"], 15)
            if "200" in out: break
        except Exception as e:
            log("waiting cdp:", type(e).__name__)
        time.sleep(2)
    else:
        raise TimeoutError("CDP never came up")
    out = docker_exec(["python3", "/bridge/orchestrate.py", "start"], 100)
    log("orchestrate %.1fs:" % (time.time() - t0),
        out.strip().replace("\n", " | ")[-500:])
    if "READY" not in out:
        raise RuntimeError("virtual call not ready")

def stop_virtual_call(cdp=None):
    try:
        out = docker_exec(["python3", "/bridge/orchestrate.py", "stop"], 20)
        log("orchestrate stop:", out.strip()[-200:])
    except Exception as e:
        log("hangup exec failed:", type(e).__name__)
    # warm standby: container/page stay up for next call; re-verify inject
    threading.Thread(target=lambda: warm_standby("post-call"),
                     daemon=True).start()  # async: next caller waits on warm_lock

# ---------- audio helpers ----------
def hold_frame(t):
    """20ms of quiet two-tone hold loop at 8kHz (s16le)."""
    out = bytearray()
    for n in range(160):
        tt = t + n / 8000.0
        phase = tt % 1.2
        f = 440 if phase < 0.4 else (554 if phase < 0.8 else 0)
        env = 0.25 if f else 0.0
        out += struct.pack("<h", int(6000 * env * math.sin(2 * math.pi * f * tt)))
    return bytes(out)

def wav_pcm(path):
    try:
        w = wave.open(path)
        assert w.getframerate() == 8000 and w.getnchannels() == 1
        return w.readframes(w.getnframes())
    except Exception:
        return b""

def write_fail_flag(session_id):
    """Per-call flag: dialplan checks assistant-failed-<uuid>.json for
    its own AudioSocket UUID, so a busy-rejected caller cannot flip
    the active call into fallback."""
    if not re.fullmatch(r"[0-9a-f]{32}", session_id or ""):
        return
    try:
        tmp = os.path.join(FAIL_DIR, ".failed-%s.tmp" % session_id)
        with open(tmp, "w") as f:
            f.write(json.dumps({"epoch": time.time(), "session": session_id}))
        os.replace(tmp, os.path.join(
            FAIL_DIR, "assistant-failed-%s.json" % session_id))
    except OSError:
        pass

def read_session_id(conn):
    """Read AudioSocket frames until the UUID frame (type 0x01).
    Returns (session_id_hex, leftover_bytes)."""
    conn.settimeout(2.0)
    buf = b""
    try:
        while True:
            while len(buf) < 3:
                chunk = conn.recv(8192)
                if not chunk: return uuid.uuid4().hex, buf
                buf += chunk
            typ, ln = struct.unpack(">BH", buf[:3])
            while len(buf) < 3 + ln:
                chunk = conn.recv(8192)
                if not chunk: return uuid.uuid4().hex, buf
                buf += chunk
            payload, buf = buf[3:3+ln], buf[3+ln:]
            if typ == 0x01 and ln == 16:
                return payload.hex(), buf
            if typ == 0x00:
                return uuid.uuid4().hex, buf
    except OSError:
        return uuid.uuid4().hex, buf
    finally:
        conn.settimeout(None)

def bridge_connect(port):
    sock = socket.create_connection((BRIDGE_HOST, port), timeout=10)
    if BRIDGE_TOKEN:
        sock.sendall(("AUTH %s\n" % BRIDGE_TOKEN).encode())
    return sock

HOLD_CLIP = wav_pcm(HOLD_WAV)  # preloaded at startup: first frame out is the hold message

# 63-tap Hamming windowed-sinc anti-alias FIR, fc 3.4kHz @48k, for the
# 48k->8k decimation. The 6-sample box average only gave ~4-13dB alias
# rejection above 4kHz; testing still heard reply-start artefact .
# This gives >55dB above 6kHz. Gain 0.65 baked in (peaks were near FS).
def _fir_coeffs():
    fc = 3400.0 / 48000.0; n_taps = 63; mid = (n_taps - 1) / 2.0
    coeffs = []
    for n in range(n_taps):
        x = n - mid
        s = 2 * fc if x == 0 else math.sin(2 * math.pi * fc * x) / (math.pi * x)
        w = 0.54 - 0.46 * math.cos(2 * math.pi * n / (n_taps - 1))
        coeffs.append(s * w)
    total = sum(coeffs)
    return tuple(c / total * 0.65 for c in coeffs)
FIR = _fir_coeffs()

def fallback_pcm():
    try:
        w = wave.open(FALLBACK_WAV)
        assert w.getframerate() == 8000 and w.getnchannels() == 1
        return w.readframes(w.getnframes())
    except Exception:
        return b"".join(hold_frame(i * 0.02) for i in range(50))

class Session:
    def __init__(self, conn, addr):
        self.conn, self.addr = conn, addr
        self.alive = True
        self.ready = False
        self.send_lock = threading.Lock()
        self.in_sock = None   # -> bridge 8098
        self.out_sock = None  # -> bridge 8099
        self.session_id = None
        self.pending = b""
        self.threads = []
        self.cleaned = False
        self.out_buf = bytearray()  # 8k PCM from assistant awaiting pacing
        self.out_lock = threading.Lock()
        self.up_state = None; self.down_leftover = b""
        self.down_history = (0,) * 62  # FIR tail across recv chunks
        self.declick_prev = 0  # slew-limiter state across recv chunks
        self.repair_tail = ()  # lookahead tail for splice repair
        self.splice_repairs = 0
        self.assistant_speaking_until = 0.0; self.max_out_buf = 0
        self.started = time.time()
        self.recording = os.path.exists(REC_FLAG)
        self.rec_in = bytearray(); self.rec_out = bytearray()
        self.rec_lock = threading.Lock()

    def save_recording(self):
        if not self.recording:
            return
        try:
            with self.rec_lock:
                a, b = bytes(self.rec_in), bytes(self.rec_out)
            n = max(len(a), len(b)) // 2 * 2
            a += b"\0" * (n - len(a)); b += b"\0" * (n - len(b))
            mixed = audioop.add(audioop.mul(a, 2, 0.9),
                                audioop.mul(b, 2, 0.9), 2)
            os.makedirs(REC_DIR, exist_ok=True)
            name = time.strftime("call-%Y%m%d-%H%M%S.wav",
                                 time.localtime(self.started))
            path = os.path.join(REC_DIR, name)
            with wave.open(path, "wb") as w:
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000)
                w.writeframes(mixed)
            log("recording saved", path, "%.0fs" % (n / 16000))
        except Exception as e:
            log("recording save failed:", type(e).__name__, e)

    def send_frame(self, typ, payload=b""):
        with self.send_lock:
            self.conn.sendall(struct.pack(">BH", typ, len(payload)) + payload)

    def sender(self):
        """Pace 20ms frames to caller: hold tones until ready, then
        assistant audio with silence fill."""
        t_next = time.time(); t_hold = 0.0
        clip = HOLD_CLIP; clip_pos = 0; since_clip = 999.0
        # 1.5s silence first: cellular media path eats the first ~1s+
        # after answer, so an immediate clip is clipped and tones are
        # heard first.
        lead_silence = 100  # 2s of 20ms frames before hold message
        silence_frames = 999; fade_left = 0; fade_total = 1200
        noise_seed = 12345  # comfort noise: keep cellular codec out of DTX
        while self.alive and time.time() - self.started < MAX_CALL_S:
            if self.ready:
                with self.out_lock:
                    chunk = bytes(self.out_buf[:320]); del self.out_buf[:320]
                if len(chunk) < 320: chunk += b"\0" * (320 - len(chunk))
                r = audioop.rms(chunk, 2)
                if r < 30:
                    # Near-silence: send low comfort noise instead of
                    # digital zero so the cellular codec does not drop
                    # into DTX and artefact at the next reply start.
                    vals = []
                    for _ in range(160):
                        noise_seed = (noise_seed * 1103515245 + 12345) & 0x7fffffff
                        vals.append(((noise_seed >> 16) % 71) - 35)
                    chunk = struct.pack("<160h", *vals)
                # 150ms fade-in when speech follows >=300ms of quiet,
                # tracked across frames (soft onsets included).
                if r < 100:
                    silence_frames += 1
                else:
                    if silence_frames >= 15 and fade_left == 0:
                        fade_left = fade_total
                    silence_frames = 0
                if fade_left > 0 and r >= 30:
                    vals = struct.unpack("<160h", chunk)
                    out = []
                    for v in vals:
                        out.append(int(v * (1 - fade_left / fade_total)))
                        if fade_left > 0: fade_left -= 1
                    chunk = struct.pack("<160h", *out)
            else:
                if lead_silence > 0:
                    lead_silence -= 1; chunk = b"\0" * 320
                elif clip and clip_pos < len(clip):
                    # Hold message once, after the 2s delay.
                    chunk = clip[clip_pos:clip_pos+320]; clip_pos += 320
                    if len(chunk) < 320: chunk += b"\0" * (320 - len(chunk))
                else:
                    # Then two-tone repeats continuously until Coco answers.
                    chunk = hold_frame(t_hold); t_hold += 0.02; since_clip += 0.02
            if self.recording:
                with self.rec_lock: self.rec_out += chunk
            try: self.send_frame(0x10, chunk)
            except OSError: break
            t_next += 0.02
            d = t_next - time.time()
            if d > 0: time.sleep(d)
            elif d < -0.2: t_next = time.time()
        self.alive = False

    def assistant_out_reader(self, sock):
        """bridge 8099 48k -> downsample 8k -> out_buf (cap 0.4s, drop stale).
        Decimation through the 63-tap anti-alias FIR (see FIR above):
        ratecv interpolation and then box averaging both aliased, which
        testing heard as artefact at reply starts ."""
        try:
            while self.alive:
                data = sock.recv(8192)
                if not data: break
                data = self.down_leftover + data
                n = len(data) // 12 * 12
                self.down_leftover = data[n:]
                src = struct.unpack("<%dh" % (n // 2), data[:n])
                # Splice repair + de-click. Raw tap waveform has segment splices:
                # jumps >1800 (legit speech p99.99 delta 1565). Hold a
                # 126-sample lookahead tail, interpolate 2ms across
                # each splice, then slew-limit to 900/sample as safety.
                buf = list(self.repair_tail + src)
                if len(buf) <= 126:
                    self.repair_tail = tuple(buf); continue
                self.repair_tail = tuple(buf[-126:])
                buf = buf[:-126]
                i = 49
                while i < len(buf) - 48:
                    if abs(buf[i] - buf[i - 1]) > 1800:
                        a, b = buf[i - 49], buf[i + 48]
                        for k in range(96):
                            buf[i - 48 + k] = int(a + (b - a) * (k + 1) / 97)
                        self.splice_repairs += 1
                        i += 96
                    else:
                        i += 1
                cleaned = []
                prev = self.declick_prev
                for x in buf:
                    d = x - prev
                    if d > 900: x = prev + 900
                    elif d < -900: x = prev - 900
                    cleaned.append(x); prev = x
                self.declick_prev = prev
                src = tuple(cleaned)
                combined = self.down_history + src
                self.down_history = combined[-62:]
                outs = []
                for j in range(len(src) // 6):
                    end = 62 + 6 * j + 6
                    window = combined[end - 63:end]
                    outs.append(int(sum(c * v for c, v in zip(FIR, window))))
                pcm8 = struct.pack("<%dh" % len(outs), *outs)
                if pcm8 and audioop.rms(pcm8, 2) > 500:
                    self.assistant_speaking_until = time.time() + 0.3
                with self.out_lock:
                    self.out_buf += pcm8
                    self.max_out_buf = max(self.max_out_buf, len(self.out_buf))
                    if len(self.out_buf) > 6400:  # 0.4s at 8k: drop stale
                        del self.out_buf[:len(self.out_buf) - 6400]
        except OSError:
            pass
        log("assistant-out reader ended splice_repairs=%d" % self.splice_repairs)
        if self.ready and self.alive:
            # Assistant/bridge gone mid-call: end session instead of
            # sending silence until the call cap.
            log("assistant disconnected, ending session")
            self.alive = False
            try: self.conn.shutdown(socket.SHUT_RDWR)
            except OSError: pass

    def cleanup(self, stop_virtual=True):
        if self.cleaned:
            return
        self.cleaned = True
        self.alive = False
        for sk in (self.in_sock, self.out_sock):
            try:
                if sk: sk.shutdown(socket.SHUT_RDWR)
            except OSError: pass
            try:
                if sk: sk.close()
            except OSError: pass
        for t in self.threads:
            t.join(timeout=2)
        self.save_recording()
        if stop_virtual:
            stop_virtual_call()
        try: self.conn.close()
        except OSError: pass

    def run(self):
        self.session_id, self.pending = read_session_id(self.conn)
        log("audiosocket session", self.addr, self.session_id[:8],
            "recording=on" if self.recording else "recording=off")
        sender = threading.Thread(target=self.sender, daemon=True)
        self.threads.append(sender); sender.start()
        try:
            try:
                with warm_lock:
                    start_virtual_call(time.time() + SETUP_TIMEOUT)
                self.in_sock = bridge_connect(8098)
                self.out_sock = bridge_connect(8099)
                for sk in (self.in_sock, self.out_sock, self.conn):
                    sk.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                reader = threading.Thread(target=self.assistant_out_reader,
                                          args=(self.out_sock,), daemon=True)
                self.threads.append(reader); reader.start()
                self.ready = True
                log("audio open both ways setup=%.1fs" % (time.time() - self.started))
            except Exception as e:
                log("setup failed:", type(e).__name__, e)
                self.ready = False
                write_fail_flag(self.session_id)
                try: self.send_frame(0x00)
                except OSError: pass
                return
            buf = self.pending
            self.conn.settimeout(1.0)
            while self.alive:
                try: data = self.conn.recv(8192)
                except socket.timeout: continue
                if not data: break
                buf += data
                while len(buf) >= 3:
                    typ, ln = struct.unpack(">BH", buf[:3])
                    if len(buf) < 3 + ln: break
                    payload, buf = buf[3:3+ln], buf[3+ln:]
                    if typ == 0x00:
                        self.alive = False; break
                    if typ == 0x10 and payload:
                        if self.recording:
                            with self.rec_lock: self.rec_in += payload
                        if time.time() < self.assistant_speaking_until:
                            payload = audioop.mul(payload, 2, 0.25)  # echo gate
                        pcm48, self.up_state = audioop.ratecv(
                            payload, 2, 1, 8000, 48000, self.up_state)
                        try: self.in_sock.sendall(pcm48)
                        except OSError: self.alive = False
        except OSError as e:
            log("session error:", e)
        finally:
            self.cleanup()
            log("session ended", self.addr, "max_out_buf=%dB" % self.max_out_buf)

def flag_mirror():
    """Coco writes /fallback-data/transfer.json; Asterisk container cannot
    see the shared volume, so mirror fresh flags to its spool dir for dialplan."""
    src = "/fallback-data/transfer.json"; dst = "/spool/transfer.json"
    seen = 0
    while True:
        try:
            m = os.path.getmtime(src)
            if m != seen and time.time() - m < 60:
                seen = m
                with open(dst, "w") as f: f.write(open(src).read())
                os.utime(dst, (m, m)); log("transfer flag mirrored")
        except OSError:
            pass
        time.sleep(0.5)

def serve():
    threading.Thread(target=flag_mirror, daemon=True).start()
    threading.Thread(target=lambda: (warm_standby("startup"), watchdog()),
                     daemon=True).start()
    srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((AS_HOST, AS_PORT)); srv.listen(2)
    log("adapter listening", AS_HOST, AS_PORT)
    while True:
        conn, addr = srv.accept()
        if not session_lock.acquire(blocking=False):
            log("busy, fallback for", addr)
            def reject(c=conn):
                sid, _ = read_session_id(c)
                write_fail_flag(sid)
                try:
                    c.sendall(struct.pack(">BH", 0x00, 0))
                except OSError: pass
                c.close()
            threading.Thread(target=reject, daemon=True).start()
            continue
        def run_locked(c=conn, a=addr):
            session_active.set()
            try: Session(c, a).run()
            finally:
                session_active.clear(); session_lock.release()
        threading.Thread(target=run_locked, daemon=True).start()

if __name__ == "__main__":
    serve()
