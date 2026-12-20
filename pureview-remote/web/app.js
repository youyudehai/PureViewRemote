/* PureView Remote — WebCodecs + MSE fallback, Opus/PCM AudioWorklet, FPS Pointer Lock & Mobile Touch */
(() => {
  "use strict";

  const PKT_VIDEO_WEBCODECS = 0x01;
  const PKT_VIDEO_MSE = 0x02;
  const PKT_AUDIO_OPUS = 0x03;
  const PKT_AUDIO_PCM = 0x04;

  const IN_MOUSE_ABS = 0x10;
  const IN_MOUSE_REL = 0x11;
  const IN_MOUSE_BTN = 0x12;
  const IN_MOUSE_WHEEL = 0x13;
  const IN_FRAME_ACK = 0x14;

  const $ = (id) => document.getElementById(id);

  const els = {
    loginScreen: $("login-screen"),
    authMode: $("auth-mode"),
    usePassword: $("use-password"),
    pinInput: $("pin-input"),
    passwordInput: $("password-input"),
    connectBtn: $("connect-btn"),
    loginStatus: $("login-status"),
    stage: $("stage"),
    viewport: $("viewport"),
    canvas: $("video-canvas"),
    mseVideo: $("mse-video"),
    toolbarWrap: $("toolbar-wrap"),
    connDot: $("conn-dot"),
    miniStats: $("mini-stats"),
    tbToggleHud: $("tb-toggle-hud"),
    statsHud: $("stats-hud"),
    hudRes: $("hud-res"),
    hudFps: $("hud-fps"),
    hudRtt: $("hud-rtt"),
    hudKbps: $("hud-kbps"),
    hudCodec: $("hud-codec"),
    hudDrop: $("hud-drop"),
    lockBanner: $("lock-banner"),
    btnPointerLock: $("btn-pointer-lock"),
    btnAudio: $("btn-audio"),
    btnKeys: $("btn-keys"),
    btnTouchMode: $("btn-touch-mode"),
    btnVpad: $("btn-vpad"),
    btnClip: $("btn-clip"),
    btnFullscreen: $("btn-fullscreen"),
    btnSettings: $("btn-settings"),
    keysBar: $("keys-bar"),
    imeInput: $("ime-input"),
    imeSendBtn: $("ime-send-btn"),
    imeCloseBtn: $("ime-close-btn"),
    keyChips: $("key-chips"),
    vpadOverlay: $("vpad-overlay"),
    drawerBackdrop: $("drawer-backdrop"),
    settingsDrawer: $("settings-drawer"),
    closeDrawer: $("close-drawer"),
    selMonitor: $("sel-monitor"),
    selRes: $("sel-res"),
    selCodec: $("sel-codec"),
    selFps: $("sel-fps"),
    rngBitrate: $("rng-bitrate"),
    valBitrate: $("val-bitrate"),
    chkAbr: $("chk-abr"),
    selChroma: $("sel-chroma"),
    btnHdr: $("btn-hdr"),
    btnHdrCpu: $("btn-hdr-cpu"),
    hdrHint: $("hdr-hint"),
    hdrStatus: $("hdr-status"),
    hdrPrompt: $("hdr-prompt"),
    selPreset: $("sel-preset"),
    selFit: $("sel-fit"),
    selAudioCodec: $("sel-audio-codec"),
    rngSens: $("rng-sens"),
    valSens: $("val-sens"),
    chkGamepad: $("chk-gamepad"),
    btnApplyVideo: $("btn-apply-video"),
    btnRefreshIdr: $("btn-refresh-idr"),
    preGame: $("pre-game"),
    preUltra: $("pre-ultra"),
    preWan: $("pre-wan"),
    netEtStatus: $("net-et-status"),
    netEtPeers: $("net-et-peers"),
    etName: $("et-name"),
    etSecret: $("et-secret"),
    etPeers: $("et-peers"),
    etKcp: $("et-kcp"),
    btnEtCopy: $("btn-et-copy"),
    btnEtSave: $("btn-et-save"),
    netUrls: $("net-urls"),
    qrImg: $("qr-img"),
    qrCaption: $("qr-caption"),
    btnLockPc: $("btn-lock-pc"),
    btnDisconnect: $("btn-disconnect"),
    toast: $("toast"),
  };

  const state = {
    ws: null,
    ctrlWs: null,
    connected: false,
    authenticated: false,
    pairToken: "",
    mode: typeof window.VideoDecoder === "function" ? "webcodecs" : "mse",
    audioWanted: false, // starts muted until user clicks to satisfy browser autoplay policy
    audioMeta: { enabled: true, codec: "opus", sample_rate: 48000, channels: 2 },
    videoWidth: 1920,
    videoHeight: 1080,
    videoCodecLabel: "-",
    videoFormSnapshot: null,
    serverVideo: null,
    hdrMode: null,
    hdrTimer: null,
    hdrSeen: new Set(),
    hdrPromptMonitor: null,
    decoder: null,
    waitingKey: true,
    ctx2d: null,
    // MSE fallback state
    mediaSource: null,
    sourceBuffer: null,
    mseQueue: [],
    mseReady: false,
    // Audio state
    audioCtx: null,
    audioWorkletNode: null,
    audioDecoder: null,
    audioTimestampUs: 0,
    // Input state
    pointerLocked: false,
    mouseDownButtons: new Set(),
    touchMode: "direct", // direct | trackpad
    sens: 1.0,
    heldMods: new Set(),
    zoomScale: 1.0,
    panX: 0,
    panY: 0,
    // Stats
    framesRendered: 0,
    bytesInWindow: 0,
    lastStatTime: performance.now(),
    clientFps: 0,
    serverFps: 0,
    rttMs: 0,
    mbps: 0,
    dropped: 0,
    pingTimer: null,
    toolbarIdleTimer: null,
    gamepadRaf: null,
    gpPrevButtons: [],
    gpKeysHeld: new Set(),
  };

  // Pre-allocated small binary buffers for zero-GC mouse events
  const bufAbs = new ArrayBuffer(5);
  const dvAbs = new DataView(bufAbs);
  dvAbs.setUint8(0, IN_MOUSE_ABS);

  const bufRel = new ArrayBuffer(5);
  const dvRel = new DataView(bufRel);
  dvRel.setUint8(0, IN_MOUSE_REL);

  const bufBtn = new ArrayBuffer(3);
  const dvBtn = new DataView(bufBtn);
  dvBtn.setUint8(0, IN_MOUSE_BTN);

  const bufWheel = new ArrayBuffer(5);
  const dvWheel = new DataView(bufWheel);
  dvWheel.setUint8(0, IN_MOUSE_WHEEL);

  const bufAck = new ArrayBuffer(5);
  const dvAck = new DataView(bufAck);
  dvAck.setUint8(0, IN_FRAME_ACK);

  function getCtrlSocket() {
    if (state.ctrlWs && state.ctrlWs.readyState === WebSocket.OPEN) return state.ctrlWs;
    if (state.ws && state.ws.readyState === WebSocket.OPEN) return state.ws;
    return null;
  }

  function sendFrameAck(seq) {
    const sock = getCtrlSocket();
    if (!sock) return;
    dvAck.setUint32(1, seq >>> 0, false);
    sock.send(bufAck);
  }

  let toastTimer = null;
  function showToast(msg, ms = 2400) {
    els.toast.textContent = msg;
    els.toast.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => els.toast.classList.remove("show"), ms);
  }

  function b64ToBytes(b64) {
    const bin = atob(b64);
    const arr = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
    return arr;
  }

  function sendJson(obj) {
    const sock = getCtrlSocket();
    if (sock) {
      sock.send(JSON.stringify(obj));
    }
  }

  function sendMouseAbs(nx, ny) {
    const sock = getCtrlSocket();
    if (!sock) return;
    const x = Math.max(0, Math.min(65535, Math.round(nx * 65535)));
    const y = Math.max(0, Math.min(65535, Math.round(ny * 65535)));
    dvAbs.setUint16(1, x, false);
    dvAbs.setUint16(3, y, false);
    sock.send(bufAbs);
  }

  function sendMouseRel(dx, dy) {
    const sock = getCtrlSocket();
    if (!sock) return;
    const ix = Math.max(-32767, Math.min(32767, Math.round(dx * state.sens)));
    const iy = Math.max(-32767, Math.min(32767, Math.round(dy * state.sens)));
    if (ix === 0 && iy === 0) return;
    dvRel.setInt16(1, ix, false);
    dvRel.setInt16(3, iy, false);
    sock.send(bufRel);
  }

  function sendMouseBtn(button, down) {
    const sock = getCtrlSocket();
    if (!sock) return;
    dvBtn.setUint8(1, button & 0xff);
    dvBtn.setUint8(2, down ? 1 : 0);
    sock.send(bufBtn);
  }

  function sendMouseWheel(dx, dy) {
    const sock = getCtrlSocket();
    if (!sock) return;
    const ix = Math.max(-1200, Math.min(1200, Math.round(dx)));
    const iy = Math.max(-1200, Math.min(1200, Math.round(dy)));
    dvWheel.setInt16(1, ix, false);
    dvWheel.setInt16(3, iy, false);
    sock.send(bufWheel);
  }

  // -------------------- WebCodecs Video Pipeline --------------------
  function initCanvasContext() {
    if (!state.ctx2d) {
      state.ctx2d = els.canvas.getContext("2d", {
        alpha: false,
        desynchronized: true,
      });
    }
  }

  function destroyVideoDecoder() {
    if (state.decoder) {
      try { state.decoder.close(); } catch (_) {}
      state.decoder = null;
    }
  }

  async function configureWebCodecsVideo(streamMeta, runtime) {
    initCanvasContext();
    destroyVideoDecoder();
    state.waitingKey = true;

    const w = streamMeta.width || 1920;
    const h = streamMeta.height || 1080;
    state.videoWidth = w;
    state.videoHeight = h;
    els.canvas.width = w;
    els.canvas.height = h;

    const desc = streamMeta.description_b64 ? b64ToBytes(streamMeta.description_b64) : undefined;
    const cfg = {
      codec: streamMeta.codec,
      codedWidth: w,
      codedHeight: h,
      optimizeForLatency: true,
      hardwareAcceleration: "prefer-hardware",
    };
    if (desc && desc.length > 0) {
      cfg.description = desc;
    }

    let support = { supported: false };
    try {
      support = await VideoDecoder.isConfigSupported(cfg);
      if (!support.supported) {
        // Retry without prefer-hardware constraint (e.g. 4:4:4 software WebCodecs decode)
        cfg.hardwareAcceleration = "no-preference";
        support = await VideoDecoder.isConfigSupported(cfg);
      }
    } catch (_) {}

    if (!support.supported) {
      showToast(`当前浏览器不支持 ${streamMeta.codec} 硬解，正在自动切换兼容模式...`, 3500);
      if (streamMeta.codec.startsWith("hvc") || streamMeta.codec.startsWith("hev") || streamMeta.codec.startsWith("av01")) {
        sendJson({ type: "set_video", codec: "h264", chroma: "420" });
        return;
      }
      switchToMseFallback(streamMeta);
      return;
    }

    els.canvas.classList.remove("hidden");
    els.mseVideo.classList.add("hidden");
    state.videoCodecLabel = `${streamMeta.codec.split(".")[0].toUpperCase()} · WebCodecs${runtime?.chroma === "444" ? " 4:4:4" : ""}`;

    state.decoder = new VideoDecoder({
      output: (frame) => {
        try {
          if (els.canvas.width !== frame.displayWidth || els.canvas.height !== frame.displayHeight) {
            els.canvas.width = frame.displayWidth;
            els.canvas.height = frame.displayHeight;
            state.videoWidth = frame.displayWidth;
            state.videoHeight = frame.displayHeight;
          }
          state.ctx2d.drawImage(frame, 0, 0);
          state.framesRendered++;
        } finally {
          frame.close();
        }
      },
      error: (err) => {
        console.warn("VideoDecoder error:", err);
        state.waitingKey = true;
        sendJson({ type: "request_keyframe" });
      },
    });
    state.decoder.configure(cfg);
  }

  function handleWebCodecsVideoPacket(dv, bytes) {
    if (bytes.length < 18) return;
    const flags = dv.getUint8(1);
    const isKey = (flags & 1) !== 0;
    const frameSeq = dv.getUint32(2, false);
    const tsUs = Number(dv.getBigUint64(10, false));
    const sample = bytes.subarray(18);

    // Immediately acknowledge receipt over dedicated control channel for zero-bloat pacing
    sendFrameAck(frameSeq);

    if (!state.decoder || state.decoder.state !== "configured") return;
    if (state.waitingKey && !isKey) return;
    if (isKey) state.waitingKey = false;

    // Anti-lag: drop delta frames if decode queue backs up
    if (state.decoder.decodeQueueSize > 2 && !isKey) {
      state.waitingKey = true;
      return;
    }

    try {
      state.decoder.decode(new EncodedVideoChunk({
        type: isKey ? "key" : "delta",
        timestamp: tsUs,
        data: sample,
      }));
    } catch (err) {
      state.waitingKey = true;
      sendJson({ type: "request_keyframe" });
    }
  }

  // -------------------- MSE Fallback Pipeline --------------------
  function switchToMseFallback(streamMeta) {
    state.mode = "mse";
    sendJson({ type: "set_mode", mode: "mse" });
    configureMseVideo(streamMeta);
  }

  function configureMseVideo(streamMeta) {
    destroyVideoDecoder();
    els.canvas.classList.add("hidden");
    els.mseVideo.classList.remove("hidden");
    state.videoWidth = streamMeta.width || 1920;
    state.videoHeight = streamMeta.height || 1080;
    state.videoCodecLabel = `${streamMeta.codec.split(".")[0].toUpperCase()} · MSE`;
    state.mseQueue = [];
    state.mseReady = false;

    const MSE = window.MediaSource || window.ManagedMediaSource;
    if (!MSE) {
      showToast("当前浏览器不支持 WebCodecs 或 MSE，请使用最新版 Chrome/Edge/Safari", 5000);
      return;
    }

    const ms = new MSE();
    state.mediaSource = ms;
    els.mseVideo.src = URL.createObjectURL(ms);
    els.mseVideo.play().catch(() => {});

    ms.addEventListener("sourceopen", () => {
      try {
        const mime = streamMeta.mime_type || 'video/mp4; codecs="avc1.640033"';
        const sb = ms.addSourceBuffer(mime);
        sb.mode = "sequence";
        state.sourceBuffer = sb;
        sb.addEventListener("updateend", () => {
          flushMseQueue();
          // Chase live edge aggressively to keep MSE latency minimal
          if (els.mseVideo.buffered.length > 0) {
            const end = els.mseVideo.buffered.end(els.mseVideo.buffered.length - 1);
            if (end - els.mseVideo.currentTime > 0.08) {
              els.mseVideo.currentTime = Math.max(0, end - 0.02);
            }
          }
        });
        state.mseReady = true;
        if (streamMeta.init_b64) {
          state.mseQueue.push(b64ToBytes(streamMeta.init_b64));
          flushMseQueue();
        }
      } catch (err) {
        console.error("MSE init error:", err);
      }
    });
  }

  function flushMseQueue() {
    if (!state.mseReady || !state.sourceBuffer || state.sourceBuffer.updating || state.mseQueue.length === 0) return;
    const chunk = state.mseQueue.shift();
    try {
      state.sourceBuffer.appendBuffer(chunk);
    } catch (_) {
      state.mseQueue = [];
    }
  }

  function handleMseVideoPacket(dv, bytes) {
    if (bytes.length < 10) return;
    sendFrameAck(dv.getUint32(2, false));
    const frag = bytes.subarray(10);
    if (state.mseQueue.length > 4) state.mseQueue = [];
    state.mseQueue.push(frag);
    flushMseQueue();
    state.framesRendered++;
  }

  // -------------------- Audio Pipeline (Opus WebCodecs + PCM AudioWorklet) --------------------
  async function ensureAudioEngine() {
    if (!state.audioCtx) {
      const AC = window.AudioContext || window.webkitAudioContext;
      state.audioCtx = new AC({ sampleRate: state.audioMeta.sample_rate || 48000, latencyHint: "interactive" });
      await state.audioCtx.audioWorklet.addModule("/audio-worklet.js");
      state.audioWorkletNode = new AudioWorkletNode(state.audioCtx, "pureview-audio-processor", {
        numberOfInputs: 0,
        numberOfOutputs: 1,
        outputChannelCount: [2],
      });
      state.audioWorkletNode.connect(state.audioCtx.destination);
    }
    if (state.audioCtx.state === "suspended") {
      await state.audioCtx.resume();
    }
    await setupAudioDecoderIfNeeded();
  }

  async function setupAudioDecoderIfNeeded() {
    if (state.audioDecoder) {
      try { state.audioDecoder.close(); } catch (_) {}
      state.audioDecoder = null;
    }
    if (!state.audioWanted || state.audioMeta.codec !== "opus") return;

    if (typeof window.AudioDecoder !== "function") {
      // Browser lacks WebCodecs AudioDecoder (e.g. plain HTTP or legacy iOS) -> auto-switch server to PCM!
      sendJson({ type: "set_audio", enabled: true, codec: "pcm" });
      return;
    }

    const cfg = {
      codec: "opus",
      sampleRate: state.audioMeta.sample_rate || 48000,
      numberOfChannels: state.audioMeta.channels || 2,
    };
    let supported = false;
    try {
      const res = await AudioDecoder.isConfigSupported(cfg);
      supported = res.supported;
    } catch (_) {}

    if (!supported) {
      sendJson({ type: "set_audio", enabled: true, codec: "pcm" });
      return;
    }

    state.audioDecoder = new AudioDecoder({
      output: (audioData) => {
        try {
          if (!state.audioWorkletNode) return;
          const frames = audioData.numberOfFrames;
          const left = new Float32Array(frames);
          const right = new Float32Array(frames);
          const fmt = audioData.format || "";
          if (fmt.includes("planar")) {
            audioData.copyTo(left, { planeIndex: 0, format: "f32-planar" });
            if (audioData.numberOfChannels > 1) {
              audioData.copyTo(right, { planeIndex: 1, format: "f32-planar" });
            } else {
              right.set(left);
            }
          } else {
            const inter = new Float32Array(frames * audioData.numberOfChannels);
            audioData.copyTo(inter, { planeIndex: 0, format: "f32" });
            const ch = audioData.numberOfChannels;
            for (let i = 0; i < frames; i++) {
              left[i] = inter[i * ch];
              right[i] = ch > 1 ? inter[i * ch + 1] : left[i];
            }
          }
          state.audioWorkletNode.port.postMessage(
            { type: "planar", left, right },
            [left.buffer, right.buffer]
          );
        } catch (_) {
        } finally {
          audioData.close();
        }
      },
      error: (err) => console.warn("AudioDecoder error:", err),
    });
    state.audioDecoder.configure(cfg);
  }

  function handleAudioPacket(pktType, bytes) {
    if (!state.audioWanted || !state.audioWorkletNode) return;
    const payload = bytes.subarray(5);
    if (pktType === PKT_AUDIO_OPUS) {
      if (state.audioDecoder && state.audioDecoder.state === "configured") {
        try {
          state.audioTimestampUs += 20000;
          state.audioDecoder.decode(new EncodedAudioChunk({
            type: "key",
            timestamp: state.audioTimestampUs,
            data: payload,
          }));
        } catch (_) {}
      }
    } else if (pktType === PKT_AUDIO_PCM) {
      const aligned = payload.slice();
      const s16 = new Int16Array(aligned.buffer, aligned.byteOffset, aligned.byteLength >> 1);
      state.audioWorkletNode.port.postMessage({ type: "interleaved_s16", samples: s16 }, [s16.buffer]);
    }
  }

  async function toggleAudio() {
    state.audioWanted = !state.audioWanted;
    if (state.audioWanted) {
      try {
        await ensureAudioEngine();
        sendJson({ type: "set_client_audio", enabled: true });
        els.btnAudio.textContent = "🔊 声音";
        els.btnAudio.classList.add("active");
        showToast("已开启远程电脑声音");
      } catch (err) {
        state.audioWanted = false;
        showToast("音频启动失败: " + err.message, 3000);
      }
    } else {
      sendJson({ type: "set_client_audio", enabled: false });
      if (state.audioWorkletNode) state.audioWorkletNode.port.postMessage({ type: "clear" });
      els.btnAudio.textContent = "🔇 声音";
      els.btnAudio.classList.remove("active");
      showToast("已静音");
    }
  }

  // -------------------- Connection & Protocol --------------------
  function setLoginStatus(msg, isErr = false) {
    els.loginStatus.textContent = msg;
    els.loginStatus.classList.toggle("err", isErr);
  }

  function openControlChannel(sessionId) {
    if (state.ctrlWs) {
      try { state.ctrlWs.close(); } catch (_) {}
      state.ctrlWs = null;
    }
    if (!sessionId) return;
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const cws = new WebSocket(`${proto}//${location.host}/ws/ctrl?sid=${encodeURIComponent(sessionId)}`);
    cws.binaryType = "arraybuffer";
    state.ctrlWs = cws;
    cws.onmessage = async (ev) => {
      if (typeof ev.data === "string") {
        await handleControlMessage(JSON.parse(ev.data));
      }
    };
    cws.onclose = () => {
      if (state.ctrlWs === cws) state.ctrlWs = null;
    };
  }

  function setLoginBusy(busy) {
    const blocked = els.usePassword.checked && !browserAuth.secure;
    els.authMode.disabled = busy;
    els.connectBtn.disabled = busy || blocked;
    els.pinInput.disabled = busy || els.usePassword.checked;
    els.passwordInput.disabled = busy || !els.usePassword.checked || blocked;
  }

  async function connect({ pin = "", token = "", clientName = "", password = false } = {}) {
    // A pending local approval belongs to the existing connection.
    if (els.connectBtn.disabled || (state.ws && state.ws.readyState !== WebSocket.CLOSED)) return;
    if (state.ctrlWs) {
      try { state.ctrlWs.close(); } catch (_) {}
      state.ctrlWs = null;
    }
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const wsUrl = `${proto}//${location.host}/ws`;
    setLoginBusy(true);
    setLoginStatus("正在连接电脑...");
    let auth = { type: "auth", client_name: clientName, mode: state.mode, audio: state.audioWanted };
    let proofKey = null;
    let proofSent = false;
    let ws;
    try {
      if (password) {
        const pendingKey = browserAuth.passwordBase(els.passwordInput.value);
        els.passwordInput.value = "";
        proofKey = await pendingKey;
        auth.proof_mode = "password";
      } else {
        els.pinInput.value = "";
        Object.assign(auth, { pin, token });
        const identity = await browserAuth.device();
        if (identity) {
          proofKey = identity.privateKey;
          Object.assign(auth, { proof_mode: "device", public_key: identity.publicKey });
        }
      }
      ws = new WebSocket(wsUrl);
    } catch (_) {
      els.passwordInput.value = "";
      setLoginBusy(false);
      setLoginStatus("无法建立连接，请检查浏览器版本和站点安全设置。", true);
      return;
    }
    ws.binaryType = "arraybuffer";
    state.ws = ws;

    ws.onopen = () => {
      state.connected = true;
      ws.send(JSON.stringify(auth));
    };

    ws.onmessage = async (ev) => {
      if (ws !== state.ws || ws.readyState !== WebSocket.OPEN) return;
      if (typeof ev.data === "string") {
        const msg = JSON.parse(ev.data);
        if (msg.type === "auth_challenge") {
          // Sign only once and only for the socket and method chosen at login.
          const request = auth;
          auth = null;
          try {
            const signing = browserAuth.sign(proofKey, request?.proof_mode, msg);
            proofKey = null;
            const signature = await signing;
            if (state.ws !== ws || ws.readyState !== WebSocket.OPEN) return;
            ws.send(JSON.stringify({ ...request, nonce: msg.nonce, signature }));
            proofSent = true;
          } catch (_) {
            if (state.ws === ws && ws.readyState === WebSocket.OPEN) {
              setLoginStatus("无法验证连接请求，请确认双方版本并使用支持 Ed25519 的浏览器。", true);
              ws.close();
            }
          }
          return;
        }
        if (msg.type === "auth_ok" || msg.type === "auth_fail" || msg.type === "auth_pending") {
          auth = proofKey = null;
          if (password && !proofSent && msg.type !== "auth_fail") {
            setLoginStatus("被控电脑未完成密码验证，请检查服务端版本。", true);
            ws.close();
            return;
          }
        }
        await handleControlMessage(msg);
      } else {
        const bytes = new Uint8Array(ev.data);
        if (bytes.length < 2) return;
        state.bytesInWindow += bytes.length;
        const pktType = bytes[0];
        if (pktType === PKT_VIDEO_WEBCODECS) {
          handleWebCodecsVideoPacket(new DataView(ev.data), bytes);
        } else if (pktType === PKT_VIDEO_MSE) {
          handleMseVideoPacket(new DataView(ev.data), bytes);
        } else if (pktType === PKT_AUDIO_OPUS || pktType === PKT_AUDIO_PCM) {
          handleAudioPacket(pktType, bytes);
        }
      }
    };

    ws.onclose = (ev) => {
      auth = proofKey = null;
      if (ws !== state.ws) return;
      setLoginBusy(false);
      state.connected = false;
      state.pairToken = "";
      if (state.ctrlWs) {
        try { state.ctrlWs.close(); } catch (_) {}
        state.ctrlWs = null;
      }
      clearInterval(state.pingTimer);
      state.hdrSeen.clear();
      els.hdrStatus.textContent = "";
      syncHdr(null);
      els.connDot.className = "dot err";
      els.miniStats.textContent = "已断开";
      if (!state.authenticated) {
        if (!els.loginStatus.classList.contains("err")) {
          setLoginStatus(`连接已关闭 (${ev.reason || ev.code})`, true);
        }
      } else {
        showToast("与电脑的连接已断开，请重新连接", 3500);
        els.loginScreen.classList.remove("hidden");
        els.stage.classList.add("hidden");
        els.toolbarWrap.classList.add("hidden");
        els.statsHud.classList.add("hidden");
        state.authenticated = false;
      }
    };

    ws.onerror = () => {
      setLoginStatus("无法连接到服务端，请确认电脑端已启动且证书已信任", true);
    };
  }

  async function handleControlMessage(msg) {
    switch (msg.type) {
      case "auth_pending":
        setLoginStatus("⏳ " + (msg.message || "等待远端电脑确认授权..."), false);
        break;
      case "auth_fail":
        setLoginStatus(msg.reason || "验证失败", true);
        break;
      case "auth_ok":
        state.authenticated = true;
        state.pairToken = msg.pair_token || "";
        if (msg.session_id) openControlChannel(msg.session_id);
        setLoginStatus("");
        els.loginScreen.classList.add("hidden");
        els.stage.classList.remove("hidden");
        els.toolbarWrap.classList.remove("hidden");
        els.connDot.className = "dot";
        populateServerState(msg);
        startPingAndStatsLoop();
        els.canvas.focus();
        showToast("已连接！点击「声音」可开启电脑音频", 2800);
        break;
      case "video_init":
        updateHdrRuntime(msg.runtime || {});
        if (state.mode === "webcodecs") {
          await configureWebCodecsVideo(msg.stream, msg.runtime);
        } else {
          configureMseVideo(msg.stream);
        }
        if (msg.runtime?.backend === "hdr_gpu") state.videoCodecLabel += " · HDR→SDR";
        else if (msg.runtime?.backend === "hdr_software") state.videoCodecLabel += " · HDR→SDR 软转换";
        else if (msg.runtime?.hdr_fallback) showToast("当前显示器无法采集 HDR，已回退普通画面", 4000);
        break;
      case "audio_meta":
        state.audioMeta = msg.audio || state.audioMeta;
        if (state.audioWanted) await setupAudioDecoderIfNeeded();
        break;
      case "config_updated":
        if (msg.audio_config) syncAudioConfigUI(msg.audio_config);
        if (msg.video_config) {
          // HDR is independent of the main form. Its acknowledgement or capture
          // fallback must not reset edits the user hasn't applied yet.
          const vc = msg.video_config;
          if (state.serverVideo && Object.keys(state.videoFormSnapshot).every(
            key => !(key in vc) || vc[key] === state.serverVideo[key]
          )) {
            syncHdr(vc.hdr_mode);
            break;
          }
          syncVideoConfigUI(vc);
        }
        showToast("画质/音频配置已热更新");
        break;
      case "state":
        populateServerState(msg);
        break;
      case "pong":
        state.rttMs = Math.max(0, Math.round(performance.now() - (msg.t || 0)));
        state.serverFps = msg.server_fps || 0;
        state.dropped = msg.dropped || 0;
        break;
      case "clipboard":
        if (msg.text) {
          try {
            await navigator.clipboard.writeText(msg.text);
            showToast("已将电脑剪贴板复制到本设备");
          } catch (_) {
            els.imeInput.value = msg.text;
            els.keysBar.classList.remove("hidden");
            showToast("已读取电脑剪贴板到输入框");
          }
        } else {
          showToast("电脑剪贴板为空");
        }
        break;
      case "clipboard_ack":
        showToast(msg.ok ? "已将本机剪贴板同步到电脑（可按 Ctrl+V 粘贴）" : "剪贴板写入失败");
        break;
      case "notice":
        showToast(msg.message, 3200);
        break;
    }
  }

  function populateServerState(data) {
    // Monitors
    if (Array.isArray(data.monitors)) {
      els.selMonitor.innerHTML = "";
      data.monitors.forEach((m) => {
        const opt = document.createElement("option");
        opt.value = String(m.index);
        opt.textContent = m.name;
        els.selMonitor.appendChild(opt);
      });
    }
    if (data.video_config) syncVideoConfigUI(data.video_config);
    if (data.audio_config) syncAudioConfigUI(data.audio_config);
    if (data.easytier_config) syncEasyTierConfigUI(data.easytier_config);
    if (data.network) renderNetworkInfo(data.network, data.easytier);
  }

  function syncEasyTierConfigUI(ec) {
    els.etName.value = ec.network_name || "";
    els.etSecret.value = ec.network_secret || "";
    els.etPeers.value = Array.isArray(ec.peers) ? ec.peers.join(", ") : (ec.peers || "");
    els.etKcp.checked = ec.enable_kcp !== false;
  }

  function syncVideoConfigUI(vc) {
    els.selMonitor.value = String(vc.monitor_index ?? 0);
    const resKey = `${vc.width || 0}x${vc.height || 0}`;
    if ([...els.selRes.options].some((o) => o.value === resKey)) {
      els.selRes.value = resKey;
    } else {
      els.selRes.value = "0x0";
    }
    els.selCodec.value = vc.codec || "h264";
    els.selFps.value = String(vc.fps || 60);
    els.rngBitrate.value = String(vc.bitrate_mbps || 12);
    els.valBitrate.textContent = `${vc.bitrate_mbps || 12} Mbps`;
    els.chkAbr.checked = vc.auto_bitrate !== false;
    els.selChroma.value = vc.chroma || "420";
    syncHdr(vc.hdr_mode);
    els.selPreset.value = vc.preset || "ull";
    state.serverVideo = vc;
    state.videoFormSnapshot = readVideoForm();
  }

  function syncAudioConfigUI(ac) {
    if (!ac.enabled) {
      els.selAudioCodec.value = "off";
    } else {
      els.selAudioCodec.value = ac.codec || "opus";
    }
  }

  function renderNetworkInfo(net, et) {
    if (et) {
      els.netEtStatus.textContent = (et.running ? "✅ " : "⚠️ ") + (et.note || "EasyTier 未启动");
      const peerList = Array.isArray(et.connected_peers) ? et.connected_peers.filter((p) => p.ipv4) : [];
      if (peerList.length > 0) {
        els.netEtPeers.textContent = "在线设备: " + peerList.map((p) => `${p.hostname || p.ipv4} (${p.cost || "relay"} ${p.lat_ms ? p.lat_ms + "ms" : ""})`).join(" · ");
      } else {
        els.netEtPeers.textContent = et.running ? "等待手机或其他电脑加入同一 EasyTier 网络..." : "";
      }
    } else if (net.easytier_running) {
      els.netEtStatus.textContent = `✅ EasyTier 外网组网运行中 (${net.easytier_ip})`;
    } else {
      els.netEtStatus.textContent = "⚠️ EasyTier 未启动（局域网直连正常可用）";
    }

    const allLinks = [
      ...(net.urls?.remote || []),
      ...(net.urls?.lan || []),
    ];
    els.netUrls.innerHTML = "";
    allLinks.forEach((item) => {
      const row = document.createElement("div");
      row.className = "net-url-item";
      row.innerHTML = `
        <div style="min-width:0">
          <div style="color:#94a3b8;font-size:11px">${item.label}</div>
          <div class="net-url-text">${item.url}</div>
        </div>
        <button class="key-chip" style="flex-shrink:0">复制/二维码</button>
      `;
      row.querySelector("button").addEventListener("click", () => {
        navigator.clipboard?.writeText(item.pair_url).catch(() => {});
        updateQrCode(item.pair_url, `${item.label}（扫码免密直连）`);
        showToast("已复制连接地址并切换二维码");
      });
      els.netUrls.appendChild(row);
    });

    const preferred = (net.easytier_running && net.urls?.remote && net.urls.remote[0])
      || (net.urls?.lan && net.urls.lan[0])
      || (net.urls?.remote && net.urls.remote[0])
      || (net.urls?.local && net.urls.local[0]);
    if (preferred) {
      updateQrCode(preferred.pair_url, `${preferred.label}（手机扫码直连）`);
    }
  }

  function updateQrCode(url, caption) {
    const q = `/api/qr?token=${encodeURIComponent(state.pairToken)}&url=${encodeURIComponent(url)}`;
    els.qrImg.src = q;
    els.qrCaption.textContent = caption;
  }

  // -------------------- Live Stats & Ping Loop --------------------
  function startPingAndStatsLoop() {
    clearInterval(state.pingTimer);
    state.lastStatTime = performance.now();
    state.framesRendered = 0;
    state.bytesInWindow = 0;

    state.pingTimer = setInterval(() => {
      if (!state.connected) return;
      sendJson({ type: "ping", t: performance.now(), rtt: state.rttMs });

      const now = performance.now();
      const dt = (now - state.lastStatTime) / 1000;
      if (dt >= 0.8) {
        state.clientFps = Math.round(state.framesRendered / dt);
        state.mbps = Number(((state.bytesInWindow * 8) / (dt * 1_000_000)).toFixed(1));
        state.framesRendered = 0;
        state.bytesInWindow = 0;
        state.lastStatTime = now;

        els.miniStats.textContent = `${state.videoWidth}×${state.videoHeight} · ${state.clientFps}fps · ${state.rttMs}ms`;
        els.hudRes.textContent = `${state.videoWidth}×${state.videoHeight}`;
        els.hudFps.textContent = `${state.clientFps} / ${state.serverFps} fps`;
        els.hudRtt.textContent = `${state.rttMs} ms`;
        els.hudKbps.textContent = `${state.mbps} Mbps`;
        els.hudCodec.textContent = state.videoCodecLabel;
        els.hudDrop.textContent = String(state.dropped);
        els.connDot.className = state.rttMs > 120 ? "dot warn" : "dot";
      }
    }, 1000);
  }

  // -------------------- Mouse & Keyboard Control (Desktop) --------------------
  function getVideoElement() {
    return state.mode === "mse" ? els.mseVideo : els.canvas;
  }

  function clientPosToNormalized(clientX, clientY) {
    const el = getVideoElement();
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return null;
    const nx = (clientX - rect.left) / rect.width;
    const ny = (clientY - rect.top) / rect.height;
    return {
      nx: Math.max(0, Math.min(1, nx)),
      ny: Math.max(0, Math.min(1, ny)),
    };
  }

  let lastMoveSent = 0;
  function bindDesktopInput(targetEl) {
    targetEl.addEventListener("contextmenu", (e) => e.preventDefault());

    targetEl.addEventListener("mousemove", (e) => {
      if (!state.authenticated) return;
      if (state.pointerLocked) {
        sendMouseRel(e.movementX, e.movementY);
        return;
      }
      const now = performance.now();
      if (now - lastMoveSent < 6) return; // up to ~165Hz smooth move rate
      lastMoveSent = now;
      const pos = clientPosToNormalized(e.clientX, e.clientY);
      if (pos) sendMouseAbs(pos.nx, pos.ny);
    });

    targetEl.addEventListener("mousedown", (e) => {
      if (!state.authenticated) return;
      e.preventDefault();
      targetEl.focus();
      if (!state.pointerLocked) {
        const pos = clientPosToNormalized(e.clientX, e.clientY);
        if (pos) sendMouseAbs(pos.nx, pos.ny);
      }
      state.mouseDownButtons.add(e.button);
      sendMouseBtn(e.button, true);
    });

    window.addEventListener("mouseup", (e) => {
      if (!state.authenticated) return;
      if (state.mouseDownButtons.has(e.button) || e.target === targetEl || state.pointerLocked) {
        state.mouseDownButtons.delete(e.button);
        sendMouseBtn(e.button, false);
      }
    });

    targetEl.addEventListener("wheel", (e) => {
      if (!state.authenticated) return;
      e.preventDefault();
      // Normalize trackpad / mouse wheel deltas to standard Win32 WHEEL_DELTA (120)
      const scale = e.deltaMode === 1 ? 40 : 1.2;
      sendMouseWheel(e.deltaX * scale, e.deltaY * scale);
    }, { passive: false });
  }

  bindDesktopInput(els.canvas);
  bindDesktopInput(els.mseVideo);

  // Keyboard handling
  function isTypingInUI() {
    const active = document.activeElement;
    return active && (active.tagName === "INPUT" || active.tagName === "TEXTAREA" || active.tagName === "SELECT");
  }

  window.addEventListener("keydown", (e) => {
    if (!state.authenticated || isTypingInUI()) return;

    // Local hotkey: Ctrl+Shift+L toggles FPS Pointer Lock
    if (e.ctrlKey && e.shiftKey && e.code === "KeyL") {
      e.preventDefault();
      togglePointerLock();
      return;
    }

    e.preventDefault();
    if (e.repeat && (e.code.startsWith("Control") || e.code.startsWith("Shift") || e.code.startsWith("Alt") || e.code.startsWith("Meta"))) {
      return;
    }
    sendJson({ type: "key", code: e.code, down: true });
  });

  window.addEventListener("keyup", (e) => {
    if (!state.authenticated || isTypingInUI()) return;
    e.preventDefault();
    sendJson({ type: "key", code: e.code, down: false });
  });

  window.addEventListener("blur", () => {
    if (state.authenticated) sendJson({ type: "release_all" });
  });

  // Pointer Lock (FPS 3D Gaming Mode)
  function togglePointerLock() {
    if (document.pointerLockElement) {
      document.exitPointerLock();
    } else {
      const el = getVideoElement();
      if (el.requestPointerLock) {
        el.requestPointerLock();
      } else {
        showToast("当前设备浏览器不支持指针锁定");
      }
    }
  }

  document.addEventListener("pointerlockchange", () => {
    state.pointerLocked = Boolean(document.pointerLockElement);
    renderHdrPrompt();
    els.btnPointerLock.classList.toggle("active", state.pointerLocked);
    els.lockBanner.classList.toggle("hidden", !state.pointerLocked);
    if (state.pointerLocked) {
      setTimeout(() => els.lockBanner.classList.add("hidden"), 2500);
      if (navigator.keyboard && navigator.keyboard.lock) {
        navigator.keyboard.lock(["Escape", "Tab", "MetaLeft"]).catch(() => {});
      }
    } else {
      if (navigator.keyboard && navigator.keyboard.unlock) {
        try { navigator.keyboard.unlock(); } catch (_) {}
      }
      sendJson({ type: "release_all" });
    }
  });

  // -------------------- Mobile Touch (Direct + Trackpad + Pinch Zoom) --------------------
  const touch = {
    active: false,
    moved: false,
    draggingLeft: false,
    longPressTimer: null,
    longPressed: false,
    startX: 0,
    startY: 0,
    lastX: 0,
    lastY: 0,
    lastTapTime: 0,
    twoFingerDist: 0,
    twoFingerMidY: 0,
    twoFingerMidX: 0,
    twoFingerMoved: false,
  };

  function spawnRipple(x, y) {
    const d = document.createElement("div");
    d.className = "touch-ripple";
    d.style.left = `${x}px`;
    d.style.top = `${y}px`;
    document.body.appendChild(d);
    setTimeout(() => d.remove(), 480);
  }

  function applyZoomTransform() {
    if (state.zoomScale <= 1.01) {
      state.zoomScale = 1.0;
      state.panX = 0;
      state.panY = 0;
      els.viewport.style.transform = "";
    } else {
      els.viewport.style.transform = `translate(${state.panX}px, ${state.panY}px) scale(${state.zoomScale})`;
    }
  }

  function bindTouchInput(targetEl) {
    targetEl.addEventListener("touchstart", (e) => {
      if (!state.authenticated) return;
      e.preventDefault();
      clearTimeout(touch.longPressTimer);

      if (e.touches.length === 1) {
        const t = e.touches[0];
        touch.active = true;
        touch.moved = false;
        touch.longPressed = false;
        touch.draggingLeft = false;
        touch.startX = touch.lastX = t.clientX;
        touch.startY = touch.lastY = t.clientY;

        if (state.touchMode === "direct") {
          const pos = clientPosToNormalized(t.clientX, t.clientY);
          if (pos) sendMouseAbs(pos.nx, pos.ny);
          // Long-press = Right Click
          touch.longPressTimer = setTimeout(() => {
            if (!touch.moved && touch.active) {
              touch.longPressed = true;
              spawnRipple(t.clientX, t.clientY);
              sendMouseBtn(2, true);
              setTimeout(() => sendMouseBtn(2, false), 45);
            }
          }, 480);
        }
      } else if (e.touches.length === 2) {
        touch.active = false;
        clearTimeout(touch.longPressTimer);
        const [t1, t2] = [e.touches[0], e.touches[1]];
        touch.twoFingerDist = Math.hypot(t2.clientX - t1.clientX, t2.clientY - t1.clientY);
        touch.twoFingerMidX = (t1.clientX + t2.clientX) / 2;
        touch.twoFingerMidY = (t1.clientY + t2.clientY) / 2;
        touch.twoFingerMoved = false;
      }
    }, { passive: false });

    targetEl.addEventListener("touchmove", (e) => {
      if (!state.authenticated) return;
      e.preventDefault();

      if (e.touches.length === 1 && touch.active) {
        const t = e.touches[0];
        const dx = t.clientX - touch.lastX;
        const dy = t.clientY - touch.lastY;
        const totalDist = Math.hypot(t.clientX - touch.startX, t.clientY - touch.startY);
        touch.lastX = t.clientX;
        touch.lastY = t.clientY;

        if (totalDist > 8) {
          touch.moved = true;
          clearTimeout(touch.longPressTimer);
        }

        if (state.touchMode === "trackpad") {
          sendMouseRel(dx * 1.4, dy * 1.4);
        } else if (touch.moved && !touch.longPressed) {
          if (!touch.draggingLeft) {
            touch.draggingLeft = true;
            sendMouseBtn(0, true);
          }
          const pos = clientPosToNormalized(t.clientX, t.clientY);
          if (pos) sendMouseAbs(pos.nx, pos.ny);
        }
      } else if (e.touches.length === 2) {
        const [t1, t2] = [e.touches[0], e.touches[1]];
        const dist = Math.hypot(t2.clientX - t1.clientX, t2.clientY - t1.clientY);
        const midX = (t1.clientX + t2.clientX) / 2;
        const midY = (t1.clientY + t2.clientY) / 2;

        const scaleRatio = dist / Math.max(10, touch.twoFingerDist);
        if (Math.abs(scaleRatio - 1) > 0.04) {
          touch.twoFingerMoved = true;
          state.zoomScale = Math.max(1.0, Math.min(3.5, state.zoomScale * scaleRatio));
          touch.twoFingerDist = dist;
          applyZoomTransform();
        } else {
          const dmx = midX - touch.twoFingerMidX;
          const dmy = midY - touch.twoFingerMidY;
          if (Math.hypot(dmx, dmy) > 4) {
            touch.twoFingerMoved = true;
            if (state.zoomScale > 1.05) {
              state.panX += dmx;
              state.panY += dmy;
              applyZoomTransform();
            } else {
              sendMouseWheel(-dmx * 3, -dmy * 4);
            }
            touch.twoFingerMidX = midX;
            touch.twoFingerMidY = midY;
          }
        }
      }
    }, { passive: false });

    targetEl.addEventListener("touchend", (e) => {
      if (!state.authenticated) return;
      e.preventDefault();
      clearTimeout(touch.longPressTimer);

      if (e.touches.length === 0) {
        if (touch.draggingLeft) {
          sendMouseBtn(0, false);
          touch.draggingLeft = false;
        } else if (touch.active && !touch.moved && !touch.longPressed) {
          // Single tap -> Left click
          spawnRipple(touch.startX, touch.startY);
          sendMouseBtn(0, true);
          setTimeout(() => sendMouseBtn(0, false), 35);
          touch.lastTapTime = performance.now();
        } else if (!touch.active && !touch.twoFingerMoved && e.changedTouches.length >= 1) {
          // Two-finger tap -> Right click
          sendMouseBtn(2, true);
          setTimeout(() => sendMouseBtn(2, false), 45);
        }
        touch.active = false;
      }
    }, { passive: false });
  }

  bindTouchInput(els.canvas);
  bindTouchInput(els.mseVideo);

  // -------------------- Virtual Gamepad Overlay & Physical Gamepad API --------------------
  els.vpadOverlay.querySelectorAll(".vkey").forEach((el) => {
    const key = el.dataset.vkey;
    const mbtn = el.dataset.vmouse;
    const down = (e) => {
      e.preventDefault();
      el.classList.add("pressed");
      if (key) sendJson({ type: "key", code: key, down: true });
      if (mbtn !== undefined) sendMouseBtn(Number(mbtn), true);
    };
    const up = (e) => {
      e.preventDefault();
      el.classList.remove("pressed");
      if (key) sendJson({ type: "key", code: key, down: false });
      if (mbtn !== undefined) sendMouseBtn(Number(mbtn), false);
    };
    el.addEventListener("touchstart", down, { passive: false });
    el.addEventListener("touchend", up, { passive: false });
    el.addEventListener("touchcancel", up, { passive: false });
    el.addEventListener("mousedown", down);
    el.addEventListener("mouseup", up);
  });

  function pollGamepadLoop() {
    if (!els.chkGamepad.checked || !state.authenticated) {
      state.gamepadRaf = null;
      return;
    }
    const pads = navigator.getGamepads ? navigator.getGamepads() : [];
    const gp = pads && [...pads].find((p) => p && p.connected);
    if (gp) {
      const wantKeys = new Set();
      if (gp.axes[1] < -0.35) wantKeys.add("KeyW");
      if (gp.axes[1] > 0.35) wantKeys.add("KeyS");
      if (gp.axes[0] < -0.35) wantKeys.add("KeyA");
      if (gp.axes[0] > 0.35) wantKeys.add("KeyD");

      const btnMap = { 0: "Space", 1: "ControlLeft", 2: "KeyR", 3: "KeyE", 4: "KeyQ", 5: "KeyF", 9: "Escape" };
      for (const [idxStr, code] of Object.entries(btnMap)) {
        if (gp.buttons[Number(idxStr)]?.pressed) wantKeys.add(code);
      }
      for (const k of wantKeys) {
        if (!state.gpKeysHeld.has(k)) {
          sendJson({ type: "key", code: k, down: true });
          state.gpKeysHeld.add(k);
        }
      }
      for (const k of [...state.gpKeysHeld]) {
        if (!wantKeys.has(k)) {
          sendJson({ type: "key", code: k, down: false });
          state.gpKeysHeld.delete(k);
        }
      }
      // Right stick -> relative mouse camera look
      const rx = Math.abs(gp.axes[2] || 0) > 0.14 ? gp.axes[2] * 16 : 0;
      const ry = Math.abs(gp.axes[3] || 0) > 0.14 ? gp.axes[3] * 16 : 0;
      if (rx || ry) sendMouseRel(rx, ry);

      // Triggers LT(6) = Right Click, RT(7) = Left Click
      const rt = Boolean(gp.buttons[7]?.pressed);
      const lt = Boolean(gp.buttons[6]?.pressed);
      if (rt !== Boolean(state.gpPrevButtons[7])) sendMouseBtn(0, rt);
      if (lt !== Boolean(state.gpPrevButtons[6])) sendMouseBtn(2, lt);
      state.gpPrevButtons[7] = rt;
      state.gpPrevButtons[6] = lt;
    }
    state.gamepadRaf = requestAnimationFrame(pollGamepadLoop);
  }

  // -------------------- UI Event Bindings --------------------
  function updateLoginMode() {
    const password = els.usePassword.checked;
    els.pinInput.value = els.passwordInput.value = "";
    $("pin-field").hidden = password;
    $("password-field").hidden = !password;
    setLoginBusy(false);
    if (password && !browserAuth.secure) {
      setLoginStatus("连接密码需要安全环境，请使用受信任的 HTTPS 地址。", true);
      return;
    }
    setLoginStatus("");
    (password ? els.passwordInput : els.pinInput).focus();
  }

  els.authMode.addEventListener("change", updateLoginMode);
  els.connectBtn.addEventListener("click", () => {
    const password = els.usePassword.checked;
    const pin = password ? "" : els.pinInput.value.trim();
    if (password ? !els.passwordInput.value : !pin) {
      setLoginStatus(password ? "请输入连接密码" : "请输入连接码 (PIN)", true);
      return;
    }
    connect({ pin, password });
  });

  for (const field of [els.pinInput, els.passwordInput]) {
    field.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.isComposing) els.connectBtn.click();
    });
  }

  els.tbToggleHud.addEventListener("click", () => els.statsHud.classList.toggle("hidden"));
  els.btnPointerLock.addEventListener("click", togglePointerLock);
  els.btnAudio.addEventListener("click", toggleAudio);
  els.btnKeys.addEventListener("click", () => {
    els.keysBar.classList.toggle("hidden");
    els.btnKeys.classList.toggle("active", !els.keysBar.classList.contains("hidden"));
  });
  els.imeCloseBtn.addEventListener("click", () => {
    els.keysBar.classList.add("hidden");
    els.btnKeys.classList.remove("active");
  });

  els.btnTouchMode.addEventListener("click", () => {
    state.touchMode = state.touchMode === "direct" ? "trackpad" : "direct";
    els.btnTouchMode.textContent = state.touchMode === "direct" ? "👆 直触" : "🖱️ 触控板";
    showToast(state.touchMode === "direct" ? "已切换：手指直触定位模式" : "已切换：笔记本触控板模式（单指滑动移光标）");
  });

  els.btnVpad.addEventListener("click", () => {
    els.vpadOverlay.classList.toggle("hidden");
    els.btnVpad.classList.toggle("active", !els.vpadOverlay.classList.contains("hidden"));
  });

  els.btnClip.addEventListener("click", async () => {
    try {
      const localText = await navigator.clipboard.readText();
      if (localText) {
        sendJson({ type: "clipboard_set", text: localText });
        return;
      }
    } catch (_) {}
    sendJson({ type: "clipboard_get" });
  });

  els.btnFullscreen.addEventListener("click", () => {
    if (!document.fullscreenElement) {
      document.documentElement.requestFullscreen?.().catch(() => {});
    } else {
      document.exitFullscreen?.().catch(() => {});
    }
  });

  function openDrawer() {
    els.drawerBackdrop.classList.remove("hidden");
    els.settingsDrawer.classList.remove("hidden");
    sendJson({ type: "action", action: "refresh_network" });
  }
  function closeDrawer() {
    els.drawerBackdrop.classList.add("hidden");
    els.settingsDrawer.classList.add("hidden");
  }
  els.btnSettings.addEventListener("click", openDrawer);
  els.closeDrawer.addEventListener("click", closeDrawer);
  els.drawerBackdrop.addEventListener("click", closeDrawer);

  // IME text send
  function sendImeText() {
    const txt = els.imeInput.value;
    if (!txt) return;
    sendJson({ type: "text", text: txt });
    els.imeInput.value = "";
    showToast("已发送到电脑");
  }
  els.imeSendBtn.addEventListener("click", sendImeText);
  els.imeInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.isComposing) {
      e.preventDefault();
      sendImeText();
    }
  });

  // Key chips (modifier toggle + instant key + combo)
  els.keyChips.addEventListener("click", (e) => {
    const btn = e.target.closest(".key-chip");
    if (!btn) return;
    const mod = btn.dataset.mod;
    const code = btn.dataset.code;
    const combo = btn.dataset.combo;
    if (mod) {
      if (state.heldMods.has(mod)) {
        state.heldMods.delete(mod);
        btn.classList.remove("held");
        sendJson({ type: "key", code: mod, down: false });
      } else {
        state.heldMods.add(mod);
        btn.classList.add("held");
        sendJson({ type: "key", code: mod, down: true });
      }
    } else if (code) {
      sendJson({ type: "key", code, down: true });
      setTimeout(() => sendJson({ type: "key", code, down: false }), 30);
    } else if (combo) {
      sendJson({ type: "combo", codes: combo.split(",") });
    }
  });

  // Settings controls
  els.rngBitrate.addEventListener("input", () => {
    els.valBitrate.textContent = `${els.rngBitrate.value} Mbps`;
  });
  els.rngSens.addEventListener("input", () => {
    state.sens = Number(els.rngSens.value);
    els.valSens.textContent = `${state.sens.toFixed(1)}x`;
  });

  els.selFit.addEventListener("change", () => {
    els.stage.classList.remove("fit-contain", "fit-native", "fit-fill");
    els.stage.classList.add(`fit-${els.selFit.value}`);
    state.zoomScale = 1.0;
    applyZoomTransform();
  });

  els.selAudioCodec.addEventListener("change", () => {
    const val = els.selAudioCodec.value;
    if (val === "off") {
      sendJson({ type: "set_audio", enabled: false });
    } else {
      sendJson({ type: "set_audio", enabled: true, codec: val });
    }
  });

  els.chkGamepad.addEventListener("change", () => {
    if (els.chkGamepad.checked && !state.gamepadRaf) {
      pollGamepadLoop();
      showToast("已开启蓝牙/USB 手柄键鼠映射");
    }
  });

  function renderHdrPrompt() {
    const visible = state.authenticated && state.hdrMode === "off"
      && state.hdrPromptMonitor !== null && !state.pointerLocked && !state.hdrTimer;
    els.hdrPrompt.classList.toggle("hidden", !visible);
  }

  function updateHdrRuntime(runtime) {
    const monitor = runtime.monitor?.index ?? state.serverVideo?.monitor_index ?? 0;
    const path = runtime.backend === "hdr_gpu" ? "GPU" : runtime.backend === "hdr_software" ? "CPU" : "";
    let source = typeof runtime.hdr_detected === "boolean" ? "未检测到 HDR" : "未提供 HDR 检测结果";
    if (runtime.hdr_detected === true) {
      source = "检测到 HDR";
      const white = runtime.hdr_white_nits;
      if (Number.isFinite(white) && white > 0 && white < 10000) source += ` · SDR 参考白 ${Math.round(white)} 尼特`;
    }
    const actual = path ? `${path} 正在将 HDR 转为 SDR`
      : runtime.hdr_fallback ? "转换失败，已恢复普通画面" : "未转换";
    els.hdrStatus.textContent = source + " · " + actual;

    if (path || runtime.hdr_fallback || state.hdrMode === "sdr" || state.hdrMode === "software") {
      state.hdrSeen.add(monitor);
      state.hdrPromptMonitor = null;
    } else if (runtime.hdr_detected !== true || state.hdrMode !== "off") {
      state.hdrPromptMonitor = null;
    } else if (state.hdrPromptMonitor !== monitor) {
      state.hdrPromptMonitor = state.hdrSeen.has(monitor) ? null : monitor;
      state.hdrSeen.add(monitor);
    }
    renderHdrPrompt();
  }

  function syncHdr(mode) {
    clearTimeout(state.hdrTimer);
    state.hdrTimer = null;
    state.hdrMode = ["off", "sdr", "software"].includes(mode) ? mode : null;
    if (state.hdrMode !== "off") state.hdrPromptMonitor = null;
    renderHdrPrompt();
    els.btnHdr.disabled = els.btnHdrCpu.disabled = !state.hdrMode;
    els.btnHdr.textContent = mode === "sdr" || mode === "software" ? "关闭 HDR → SDR" : "开启 HDR → SDR";
    els.btnHdrCpu.textContent = mode === "software" ? "改用 GPU 转换" : "CPU 兼容转换";
    els.hdrHint.textContent = state.hdrMode
      ? "立即切换，仅本次连接有效。CPU 兼容转换占用较高。"
      : "请升级被控端后使用 HDR 转 SDR。";
  }

  function toggleHdr(compatibility) {
    if (!state.authenticated || !state.hdrMode || state.hdrTimer) return;
    state.hdrSeen.add(state.serverVideo?.monitor_index ?? 0);
    state.hdrPromptMonitor = null;
    renderHdrPrompt();
    const target = compatibility
      ? (state.hdrMode === "software" ? "sdr" : "software")
      : (state.hdrMode === "off" ? "sdr" : "off");
    els.btnHdr.disabled = els.btnHdrCpu.disabled = true;
    els.hdrHint.textContent = "正在切换…";
    state.hdrTimer = setTimeout(() => {
      syncHdr(state.hdrMode);
      showToast("未收到被控端确认，请重试");
    }, 4000);
    sendJson({ type: "set_video", hdr_mode: target, persist: false });
  }

  els.btnHdr.addEventListener("click", () => toggleHdr(false));
  els.btnHdrCpu.addEventListener("click", () => toggleHdr(true));
  $("hdr-enable").addEventListener("click", () => {
    if (state.hdrPromptMonitor !== null && state.hdrMode === "off") toggleHdr(false);
  });
  $("hdr-dismiss").addEventListener("click", () => {
    state.hdrPromptMonitor = null;
    renderHdrPrompt();
  });

  function readVideoForm() {
    const [w, h] = (els.selRes.value || "0x0").split("x").map(Number);
    return {
      codec: els.selCodec.value,
      width: w,
      height: h,
      fps: Number(els.selFps.value),
      bitrate_mbps: Number(els.rngBitrate.value),
      auto_bitrate: els.chkAbr.checked,
      chroma: els.selChroma.value,
      preset: els.selPreset.value,
      monitor_index: Number(els.selMonitor.value || 0),
    };
  }

  function applyVideoSettings(override = null) {
    // Keep automatic relay/ABR limits out of a saved profile on partial edits.
    const payload = override || Object.fromEntries(
      Object.entries(readVideoForm()).filter(([key, value]) => state.videoFormSnapshot?.[key] !== value)
    );
    if (!Object.keys(payload).length) {
      showToast("画质设置没有变化");
      return;
    }
    // A temporary fit for this viewer must not become the next desktop's default.
    const resize = "width" in payload || "height" in payload;
    sendJson({ type: "set_video", ...payload, ...(resize ? { persist: false } : {}) });
    showToast("正在应用新画质参数...");
  }

  els.btnApplyVideo.addEventListener("click", () => applyVideoSettings());
  els.btnRefreshIdr.addEventListener("click", () => {
    state.waitingKey = true;
    sendJson({ type: "request_keyframe", force_restart: true });
    showToast("正在重新同步原画关键帧...");
  });

  els.preGame.addEventListener("click", () => applyVideoSettings({
    codec: "h264", width: 0, height: 0, fps: 60, bitrate_mbps: 40, chroma: "420", preset: "ull", monitor_index: Number(els.selMonitor.value || 0),
  }));
  els.preUltra.addEventListener("click", () => applyVideoSettings({
    codec: "h264", width: 0, height: 0, fps: 60, bitrate_mbps: 60, chroma: "444", preset: "hq", monitor_index: Number(els.selMonitor.value || 0),
  }));
  els.preWan.addEventListener("click", () => applyVideoSettings({
    codec: "hevc", width: 0, height: 0, fps: 60, bitrate_mbps: 14, chroma: "420", preset: "ull", monitor_index: Number(els.selMonitor.value || 0),
  }));

  els.btnEtCopy.addEventListener("click", () => {
    const summary = [
      "EasyTier 手机/电脑端填写参数：",
      `网络名称: ${els.etName.value.trim()}`,
      `网络密钥: ${els.etSecret.value.trim()}`,
      `公共节点: ${els.etPeers.value.trim()}`,
      "开启后浏览器打开上方 EasyTier 固定地址即可 2K 原画控制",
    ].join("\n");
    navigator.clipboard?.writeText(summary).then(
      () => showToast("已复制 EasyTier 组网参数，可直接发到手机填写"),
      () => showToast("复制失败，请手动复制输入框内容")
    );
  });

  els.btnEtSave.addEventListener("click", () => {
    sendJson({
      type: "set_easytier",
      enabled: true,
      auto_start: true,
      peers: els.etPeers.value.trim(),
      enable_kcp: els.etKcp.checked,
    });
    showToast("正在重载 EasyTier 组网...");
  });

  els.btnLockPc.addEventListener("click", () => {
    sendJson({ type: "action", action: "lock" });
    showToast("已锁定远程电脑屏幕");
  });

  els.btnDisconnect.addEventListener("click", () => {
    closeDrawer();
    if (state.ws) state.ws.close(1000, "User disconnect");
  });

  // Auto-dim toolbar when mouse is idle during gaming
  function bumpToolbarVisibility() {
    els.toolbarWrap.classList.remove("dimmed");
    clearTimeout(state.toolbarIdleTimer);
    state.toolbarIdleTimer = setTimeout(() => {
      if (state.authenticated && els.settingsDrawer.classList.contains("hidden")) {
        els.toolbarWrap.classList.add("dimmed");
      }
    }, 5000);
  }
  window.addEventListener("mousemove", bumpToolbarVisibility);
  window.addEventListener("touchstart", bumpToolbarVisibility);

  // Auto-pair from QR URL query (?pair=...) or Desktop EXE URL hash (#pin=...&name=...)
  function initializeLogin() {
    try { sessionStorage.removeItem("pv_pin"); } catch (_) {} // Clear older clients' cached PIN.
    const params = new URLSearchParams(location.search);
    const hash = new URLSearchParams(location.hash.slice(1));
    const pin = hash.get("pin") || "";
    const token = pin ? "" : params.get("pair") || "";
    if (pin || token) {
      history.replaceState(null, "", "/");
      document.querySelector('#auth-mode input[value="pin"]').checked = true;
      connect({ pin, token, clientName: hash.get("name") || "" });
    } else {
      updateLoginMode();
    }
  }
  initializeLogin();
})();
