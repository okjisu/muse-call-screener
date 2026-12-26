// assistant-call browser injection: virtual mic from bridge PCM-in, tap remote
// audio to bridge PCM-out. s16le mono 48kHz both ways.
(() => {
  if (window.__assistantBridge) return 'already';
  const SR = 48000;
  // idle trim: page rAF loop spins renderer ~60fps; throttle to 1fps until call
  const rafOrig = window.requestAnimationFrame.bind(window);
  window.requestAnimationFrame = (cb) => setTimeout(() => cb(performance.now()), 1000);
  const ctx = new AudioContext({sampleRate: SR});
  const dest = ctx.createMediaStreamDestination();
  const state = {version: 6, ws: 'connecting', inBytes: 0, outBytes: 0, tracks: [], ctxState: ctx.state, tapMode: 'pending'};
  window.__assistantBridge = state;
  let ws;
  function connectWs() {
    ws = new WebSocket('ws://127.0.0.1:8097/');
    ws.binaryType = 'arraybuffer';
    state.wsObj = ws;
    ws.onopen = () => { state.ws = 'open'; };
    ws.onclose = () => { state.ws = 'closed'; setTimeout(connectWs, 1000); };
    ws.onerror = () => { state.ws = 'error'; try { ws.close(); } catch (e) {} };
    ws.onmessage = onPcm;
  }
  // ---- PCM in -> mic ----
  let queue = []; // Float32Array chunks
  let qOff = 0;
  function onPcm(ev) { if (ctx.state !== 'running') ctx.resume();
    const i16 = new Int16Array(ev.data);
    state.inBytes += ev.data.byteLength;
    const f = new Float32Array(i16.length);
    for (let i = 0; i < i16.length; i++) f[i] = i16[i] / 32768;
    queue.push(f);
    // drop stale caller audio: keep at most ~500ms queued
    let total = queue.reduce((a, c) => a + c.length, 0) - qOff;
    while (total > 24000 && queue.length > 1) {
      total -= queue[0].length - qOff; queue.shift(); qOff = 0;
      state.dropped = (state.dropped || 0) + 1;
    }
  }
  connectWs();
  // 2048-sample buffers (was 256): ScriptProcessor runs on the main
  // thread; 256 gave it 5.3ms slack and the tap spliced at 128-sample
  // boundaries, heard as clicky/crackly reply starts ().
  const micProc = ctx.createScriptProcessor(2048, 0, 1);
  micProc.onaudioprocess = (e) => {
    const out = e.outputBuffer.getChannelData(0);
    let pos = 0;
    while (pos < out.length && queue.length) {
      const chunk = queue[0];
      const n = Math.min(out.length - pos, chunk.length - qOff);
      out.set(chunk.subarray(qOff, qOff + n), pos);
      pos += n; qOff += n;
      if (qOff >= chunk.length) { queue.shift(); qOff = 0; }
    }
    if (pos < out.length) out.fill(0, pos);
    state.queued = queue.reduce((a, c) => a + c.length, 0);
  };
  micProc.connect(dest);
  const mute = ctx.createGain(); mute.gain.value = 0;
  micProc.connect(mute); mute.connect(ctx.destination);
  // ---- getUserMedia override ----
  const origGUM = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
  navigator.mediaDevices.getUserMedia = async (constraints) => {
    window.requestAnimationFrame = rafOrig;
    ctx.resume();
    if (constraints && constraints.audio && !constraints.video) {
      state.gum = 'bridge-mic';
      return dest.stream;
    }
    if (constraints && constraints.audio && constraints.video) {
      const v = await origGUM({video: constraints.video});
      const s = new MediaStream([...v.getVideoTracks(), ...dest.stream.getAudioTracks()]);
      state.gum = 'bridge-mic+video';
      return s;
    }
    return origGUM(constraints);
  };
  // ---- remote audio tap ----
  // AudioWorklet tap (): ScriptProcessor runs on the main
  // thread and spliced the waveform at 128-sample boundaries, heard
  // as clicky/crackly. Worklet runs on the audio thread. Falls back
  // to ScriptProcessor if the module fails to load.
  const tapped = new Set();
  const pendingTaps = [];
  let workletReady = false;
  const workletCode = `
    class assistantTap extends AudioWorkletProcessor {
      constructor() { super(); this.buf = new Float32Array(2048); this.n = 0; }
      process(inputs) {
        const ch = inputs[0] && inputs[0][0];
        if (ch) {
          let off = 0;
          while (off < ch.length) {
            const take = Math.min(2048 - this.n, ch.length - off);
            this.buf.set(ch.subarray(off, off + take), this.n);
            this.n += take; off += take;
            if (this.n === 2048) {
              const i16 = new Int16Array(2048);
              for (let i = 0; i < 2048; i++) {
                const v = Math.max(-1, Math.min(1, this.buf[i]));
                i16[i] = v * 32767;
              }
              this.port.postMessage(i16.buffer, [i16.buffer]);
              this.n = 0;
            }
          }
        }
        return true;
      }
    }
    registerProcessor('assistant-tap', assistantTap);`;
  if (ctx.audioWorklet) {
    const url = URL.createObjectURL(new Blob([workletCode], {type: 'application/javascript'}));
    ctx.audioWorklet.addModule(url).then(() => {
      workletReady = true; state.tapMode = 'worklet';
      pendingTaps.splice(0).forEach(([t, l]) => tapTrackNow(t, l));
    }).catch(() => {
      state.tapMode = 'script-fallback';
      pendingTaps.splice(0).forEach(([t, l]) => tapTrackNow(t, l));
    });
  } else {
    state.tapMode = 'script-fallback';
  }
  function tapTrack(track, label) {
    if (!track || track.kind !== 'audio' || tapped.has(track.id)) return;
    tapped.add(track.id);
    state.currentTrack = track.id;  // only latest track sends (warm standby: old taps must not flood)
    state.tracks.push(label + ':' + track.id.slice(0, 8));
    if (!workletReady && state.tapMode === 'pending') { pendingTaps.push([track, label]); return; }
    tapTrackNow(track, label);
  }
  function tapTrackNow(track, label) {
    const src = ctx.createMediaStreamSource(new MediaStream([track]));
    const g = ctx.createGain(); g.gain.value = 0;
    if (workletReady) {
      const node = new AudioWorkletNode(ctx, 'assistant-tap');
      node.port.onmessage = (ev) => {
        if (ws.readyState !== 1 || state.currentTrack !== track.id) return;
        state.outBytes += ev.data.byteLength;
        ws.send(ev.data);
      };
      src.connect(node); node.connect(g); g.connect(ctx.destination);
    } else {
      const proc = ctx.createScriptProcessor(2048, 1, 1);
      proc.onaudioprocess = (e) => {
        if (ws.readyState !== 1 || state.currentTrack !== track.id) return;
        const ch = e.inputBuffer.getChannelData(0);
        const i16 = new Int16Array(ch.length);
        for (let i = 0; i < ch.length; i++) {
          const v = Math.max(-1, Math.min(1, ch[i]));
          i16[i] = v * 32767;
        }
        state.outBytes += i16.byteLength;
        ws.send(i16.buffer);
      };
      src.connect(proc); proc.connect(g); g.connect(ctx.destination);
    }
  }
  const OrigPC = window.RTCPeerConnection;
  if (OrigPC) {
    // class-extends keeps statics (generateCertificate) the voice stack uses
    window.RTCPeerConnection = class extends OrigPC {
      constructor(...args) {
        super(...args);
        this.addEventListener('track', (ev) => tapTrack(ev.track, 'rtc'));
        state.pcs = (state.pcs || 0) + 1;
      }
    };
  }
  // Fallback: tap any <audio>/<video> element with a srcObject stream.
  setInterval(() => {
    document.querySelectorAll('audio,video').forEach((el) => {
      if (el.srcObject && el.srcObject.getAudioTracks)
        el.srcObject.getAudioTracks().forEach((t) => tapTrack(t, 'element'));
    });
    state.ctxState = ctx.state;
  }, 1000);
  const st=document.createElement('style');st.textContent='*{animation-play-state:paused!important;transition:none!important}video{display:none!important}';document.head.append(st);
  setTimeout(()=>{if(!state.gum)ctx.suspend();},2000);
  return 'injected sr=' + ctx.sampleRate;
})()
