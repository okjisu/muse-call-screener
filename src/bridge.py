#!/usr/bin/env python3
"""assistant-call PCM bridge. Stdlib only.
Ports:
  8097 WebSocket  browser page <-> bridge (loopback peers only)
  8098 TCP        PCM in  (caller/feeder -> browser mic)
  8099 TCP        PCM out (assistant voice -> listeners)
Raw s16le mono 48kHz both ways. One browser, one feeder, two
listeners max. If BRIDGE_HOST is not loopback, BRIDGE_TOKEN is
required and PCM clients must send "AUTH <token>\n" first.
"""
import socket, threading, hashlib, base64, struct, sys, os, hmac

HOST = os.environ.get("BRIDGE_HOST", "127.0.0.1")
TOKEN = os.environ.get("BRIDGE_TOKEN", "")
LOOPBACK = HOST in ("127.0.0.1", "::1", "localhost")
if not LOOPBACK and not TOKEN:
    sys.exit("BRIDGE_TOKEN is required when BRIDGE_HOST is not loopback")
MAX_FRAME = 65536
browser_sock = None
browser_lock = threading.Lock()
listeners = set()
listeners_lock = threading.Lock()
feeders = set()
feeders_lock = threading.Lock()
stats = {"in_bytes": 0, "out_bytes": 0}

def authed(conn):
    """Read AUTH line if a token is configured. Returns leftover bytes
    after the line (usually b''), or None if auth failed."""
    if not TOKEN:
        return b""
    conn.settimeout(5)
    buf = b""
    try:
        while b"\n" not in buf and len(buf) <= 256:
            chunk = conn.recv(256)
            if not chunk:
                return None
            buf += chunk
    except OSError:
        return None
    finally:
        conn.settimeout(None)
    line, _, rest = buf.partition(b"\n")
    want = ("AUTH " + TOKEN).encode()
    return rest if hmac.compare_digest(line.strip(), want) else None

def ws_send(sock, data, opcode=0x2):
    header = bytes([0x80 | opcode])
    n = len(data)
    if n < 126: header += bytes([n])
    elif n < 65536: header += bytes([126]) + struct.pack(">H", n)
    else: header += bytes([127]) + struct.pack(">Q", n)
    sock.sendall(header + data)

def ws_recv(sock):
    """Return (opcode, payload). Enforces client masking, FIN set
    (no fragmentation), no RSV bits, and a frame-size cap."""
    def read(n):
        buf = b""
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk: raise ConnectionError("closed")
            buf += chunk
        return buf
    b1, b2 = read(2)
    if not b1 & 0x80 or b1 & 0x70:
        raise ConnectionError("fragmented or RSV frame rejected")
    opcode = b1 & 0x0F
    if opcode not in (0x1, 0x2, 0x8, 0x9, 0xA):
        raise ConnectionError("bad opcode")
    if not b2 & 0x80:
        raise ConnectionError("unmasked client frame rejected")
    n = b2 & 0x7F
    if n == 126: n = struct.unpack(">H", read(2))[0]
    elif n == 127: n = struct.unpack(">Q", read(8))[0]
    if n > MAX_FRAME:
        raise ConnectionError("frame too large")
    mask = read(4)
    payload = bytearray(read(n)) if n else bytearray()
    for i in range(n): payload[i] ^= mask[i % 4]
    return opcode, bytes(payload)

def handle_browser(conn, addr):
    global browser_sock
    if addr[0] not in ("127.0.0.1", "::1"):
        print("browser rejected, non-loopback peer", addr, flush=True)
        conn.close(); return
    with browser_lock:
        if browser_sock is not None:
            print("browser rejected, one already connected", addr, flush=True)
            conn.close(); return
        browser_sock = conn  # claim slot before handshake
    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    try:
        conn.settimeout(5)
        req = b""
        while b"\r\n\r\n" not in req:
            chunk = conn.recv(4096)
            if not chunk: return
            req += chunk
            if len(req) > 16384: return
        conn.settimeout(None)
        lines = req.decode("latin1").split("\r\n")
        if not lines[0].startswith("GET / "):
            return
        key = ""
        for line in lines:
            if line.lower().startswith("sec-websocket-key:"):
                key = line.split(":", 1)[1].strip()
        if not key:
            return
        accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        conn.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                      "Connection: Upgrade\r\nSec-WebSocket-Accept: %s\r\n\r\n" % accept).encode())
        print("browser connected", addr, flush=True)
        while True:
            opcode, payload = ws_recv(conn)
            if opcode == 0x8: break
            if opcode == 0x9:
                with browser_lock: ws_send(conn, payload, 0xA)
                continue
            if opcode in (0x1, 0x2) and payload:
                stats["out_bytes"] += len(payload)
                with listeners_lock: targets = list(listeners)
                for t in targets:
                    try: t.sendall(payload)
                    except OSError:
                        with listeners_lock: listeners.discard(t)
    except (ConnectionError, OSError) as e:
        print("browser gone:", e, flush=True)
    finally:
        with browser_lock:
            if browser_sock is conn: browser_sock = None
        try: conn.close()
        except OSError: pass
        print("browser disconnected stats", stats, flush=True)

def handle_in(conn, addr):
    with feeders_lock:
        if len(feeders) >= 1:
            conn.close(); print("feeder rejected, busy", addr, flush=True); return
        feeders.add(conn)
    try:
        rest = authed(conn)
        if rest is None:
            print("feeder auth failed", addr, flush=True); return
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        print("pcm-in feeder", addr, flush=True)
        pending = rest
        while True:
            data = pending or conn.recv(8192)
            pending = b""
            if not data: break
            stats["in_bytes"] += len(data)
            with browser_lock: b = browser_sock
            if b:
                try:
                    with browser_lock: ws_send(b, data)
                except OSError: pass
    except OSError: pass
    finally:
        with feeders_lock: feeders.discard(conn)
        conn.close(); print("pcm-in done stats", stats, flush=True)

def handle_out(conn, addr):
    with listeners_lock:
        if len(listeners) >= 2:
            conn.close(); print("listener rejected, full", addr, flush=True); return
        listeners.add(conn)
    try:
        if authed(conn) is None:
            print("listener auth failed", addr, flush=True); return
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        print("pcm-out listener", addr, flush=True)
        while conn.recv(4096): pass
    except OSError: pass
    finally:
        with listeners_lock: listeners.discard(conn)
        conn.close()

def serve(port, handler):
    s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((HOST, port)); s.listen(8)
    print("listening", HOST, port, flush=True)
    while True:
        conn, addr = s.accept()
        threading.Thread(target=handler, args=(conn, addr), daemon=True).start()

if __name__ == "__main__":
    for port, h in [(8097, handle_browser), (8098, handle_in), (8099, handle_out)]:
        threading.Thread(target=serve, args=(port, h), daemon=True).start()
    threading.Event().wait()
