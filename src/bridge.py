#!/usr/bin/env python3
"""assistant-call PCM bridge. Stdlib only.
Ports (publish LAN-only on the host 192.0.2.10):
  8097 WebSocket  browser page <-> bridge (binary s16le mono 48kHz both ways)
  8098 TCP        PCM in  (caller/feeder -> browser mic), raw s16le mono 48kHz
  8099 TCP        PCM out (assistant voice -> listeners), raw s16le mono 48kHz
Multiple in-feeders/listeners allowed; one browser expected (latest wins).
"""
import socket, threading, hashlib, base64, struct, sys, os

# Loopback by default. Set BRIDGE_HOST to a specific LAN address only
# if the adapter runs on another host/container network namespace.
# These ports are unauthenticated: never expose them beyond a trusted
# private network (see SECURITY.md).
HOST = os.environ.get("BRIDGE_HOST", "127.0.0.1")
browser_sock = None
browser_lock = threading.Lock()
listeners = set()
listeners_lock = threading.Lock()
stats = {"in_bytes": 0, "out_bytes": 0}

def ws_send(sock, data, opcode=0x2):
    header = bytes([0x80 | opcode])
    n = len(data)
    if n < 126: header += bytes([n])
    elif n < 65536: header += bytes([126]) + struct.pack(">H", n)
    else: header += bytes([127]) + struct.pack(">Q", n)
    sock.sendall(header + data)

def ws_recv(sock):
    """Return (opcode, payload) or (None, b'') on close."""
    def read(n):
        buf = b""
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk: raise ConnectionError("closed")
            buf += chunk
        return buf
    b1, b2 = read(2)
    opcode = b1 & 0x0F
    masked = b2 & 0x80
    n = b2 & 0x7F
    if n == 126: n = struct.unpack(">H", read(2))[0]
    elif n == 127: n = struct.unpack(">Q", read(8))[0]
    mask = read(4) if masked else b"\0\0\0\0"
    payload = bytearray(read(n)) if n else bytearray()
    for i in range(n): payload[i] ^= mask[i % 4]
    return opcode, bytes(payload)

def handle_browser(conn, addr):
    global browser_sock
    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    try:
        req = b""
        while b"\r\n\r\n" not in req:
            chunk = conn.recv(4096)
            if not chunk: return
            req += chunk
        key = ""
        for line in req.decode("latin1").split("\r\n"):
            if line.lower().startswith("sec-websocket-key:"):
                key = line.split(":", 1)[1].strip()
        accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        conn.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                      "Connection: Upgrade\r\nSec-WebSocket-Accept: %s\r\n\r\n" % accept).encode())
        with browser_lock: browser_sock = conn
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
    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    print("pcm-in feeder", addr, flush=True)
    try:
        while True:
            data = conn.recv(8192)
            if not data: break
            stats["in_bytes"] += len(data)
            with browser_lock: b = browser_sock
            if b:
                try:
                    with browser_lock: ws_send(b, data)
                except OSError: pass
    except OSError: pass
    finally:
        conn.close(); print("pcm-in done stats", stats, flush=True)

def handle_out(conn, addr):
    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    print("pcm-out listener", addr, flush=True)
    with listeners_lock: listeners.add(conn)
    try:
        while conn.recv(4096): pass
    except OSError: pass
    finally:
        with listeners_lock: listeners.discard(conn)
        conn.close()

def serve(port, handler):
    s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((HOST, port)); s.listen(8)
    print("listening", port, flush=True)
    while True:
        conn, addr = s.accept()
        threading.Thread(target=handler, args=(conn, addr), daemon=True).start()

if __name__ == "__main__":
    for port, h in [(8097, handle_browser), (8098, handle_in), (8099, handle_out)]:
        threading.Thread(target=serve, args=(port, h), daemon=True).start()
    threading.Event().wait()
