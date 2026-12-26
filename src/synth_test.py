#!/usr/bin/env python3
"""Synthetic AudioSocket caller -> adapter 8094. Feeds testcall.wav
downsampled to 8k after hold period, captures reply, prints RMS.
Usage: synth_test.py [hold_wait_s] [capture_s]"""
import audioop, math, socket, struct, sys, threading, time, uuid, wave

hold_wait = float(sys.argv[1]) if len(sys.argv) > 1 else 45
capture_s = float(sys.argv[2]) if len(sys.argv) > 2 else 75
src = sys.argv[3] if len(sys.argv) > 3 else "/bridge/testcall.wav"
w = wave.open(src)
pcm = w.readframes(w.getnframes()); sr = w.getframerate()
pcm8, _ = audioop.ratecv(pcm, 2, 1, sr, 8000, None) if sr != 8000 else (pcm, None)

s = socket.create_connection(("127.0.0.1", 8094), timeout=10)
s.sendall(struct.pack(">BH", 0x01, 16) + uuid.uuid4().bytes)
recv = bytearray(); stop = time.time() + capture_s
def reader():
    buf = b""
    s.settimeout(1.0)
    while time.time() < stop:
        try: data = s.recv(8192)
        except socket.timeout: continue
        except OSError: break
        if not data: break
        buf += data
        while len(buf) >= 3:
            typ, ln = struct.unpack(">BH", buf[:3])
            if len(buf) < 3 + ln: break
            payload, buf = buf[3:3+ln], buf[3+ln:]
            if typ == 0x10: recv.extend(payload)
            if typ == 0x00: return
threading.Thread(target=reader, daemon=True).start()

def rms(b):
    n = len(b) // 2
    if not n: return 0
    v = struct.unpack("<%dh" % n, b[:n*2])
    return math.sqrt(sum(x*x for x in v) / n)

t0 = time.time()
print("waiting hold %.0fs (adapter starting virtual call)" % hold_wait, flush=True)
while time.time() - t0 < hold_wait:
    time.sleep(5)
    print("t+%.0f recv=%dB rms=%.0f" % (time.time()-t0, len(recv), rms(bytes(recv[-16000:]))), flush=True)
mark = len(recv)
print("feeding speech %d bytes 8k" % len(pcm8), flush=True)
for i in range(0, len(pcm8), 320):
    s.sendall(struct.pack(">BH", 0x10, len(pcm8[i:i+320])) + pcm8[i:i+320])
    time.sleep(0.02)
for _ in range(50):  # 1s silence
    s.sendall(struct.pack(">BH", 0x10, 320) + b"\0" * 320); time.sleep(0.02)
while time.time() < stop:
    time.sleep(5)
    seg = bytes(recv[mark:])
    print("t+%.0f post-feed recv=%dB rms=%.0f" % (time.time()-t0, len(seg), rms(seg)), flush=True)
s.sendall(struct.pack(">BH", 0x00, 0)); s.close()
seg = bytes(recv[mark:])
# per-second RMS after feed to show reply burst
for i in range(0, len(seg), 16000):
    print("sec %d rms=%.0f" % (i // 16000, rms(seg[i:i+16000])))
o = wave.open("/tmp/synth-capture-8k.wav", "wb"); o.setnchannels(1)
o.setsampwidth(2); o.setframerate(8000); o.writeframes(bytes(recv)); o.close()
print("DONE total recv=%dB post-feed rms=%.0f" % (len(recv), rms(seg)))
