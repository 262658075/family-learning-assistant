/**
 * 伪双工语音交互（Pseudo-Duplex Voice Interaction）
 *
 * 设计来源：docs/VOICE-DUPLEX-DESIGN.md（顾问 2026-12-08 版）
 *
 * 三条硬约束（顾问特别强调的）：
 *   1. **插话检测 ≠ VAD**。VAD 只知道「有声音」，分不清是孩子说话还是扬声器回声。
 *   2. **中断不能只 pause()**。要清音频队列、取消在途请求、用任务号挡住旧回调。
 *   3. **不能假设手机浏览器后台还能监听**。页面不可见就停，回来再问。
 *
 * 这一版只做前台页面内的伪双工（唤醒词不做——浏览器里没有可用的离线方案）。
 *
 * 状态机：
 *   IDLE ──点麦克风──► LISTENING ──静音 500ms──► PROCESSING ──拿到答复──► SPEAKING
 *                          ▲                                                  │
 *                          └──────────── 检测到孩子开口 500ms ── INTERRUPTING ─┘
 */
(function (global) {
  'use strict';

  // ---------- 可调参数 ----------
  const CONFIG = {
    // VAD：声音多大算「在说话」。
    // 0.018 太低——环境噪音（风扇、键盘、远处说话）就能过线，导致孩子没开口也被判定说完、
    // 自动发出去一句空话。0.03 是实测下来「轻声说话能过、背景噪音过不了」的位置。
    voiceRms: 0.03,
    // 说完判定：连续这么久没声音，就认为说完了。
    // 500ms 对小孩子太短——他停下来想词就被切断了。800ms 更接近自然说话的气口。
    silenceMs: 800,
    // 插话确认：连续这么久有人声，才打断助理（顾问建议 500ms，避免回声误触）
    bargeInMs: 500,
    // 最短说多久才算一句话，防止咳嗽、开关门这种短促声音触发
    minSpeechMs: 400,
    // 最长一句，兜底防止一直录
    maxSpeechMs: 30000,
  };

  const STATE = {
    IDLE: 'idle',
    LISTENING: 'listening',
    PROCESSING: 'processing',
    SPEAKING: 'speaking',
    INTERRUPTING: 'interrupting',
    ERROR: 'error',
  };

  class VoiceDuplex {
    constructor(opts) {
      opts = opts || {};
      this.cfg = Object.assign({}, CONFIG, opts.config || {});
      this.onState = opts.onState || function () {};
      this.onSpeechEnd = opts.onSpeechEnd || function () {};   // (blob) 说完一句
      this.onBargeIn = opts.onBargeIn || function () {};       // 孩子插话
      this.onError = opts.onError || function () {};

      this.state = STATE.IDLE;
      this.taskId = 0;              // 当前任务号：旧回调回来一律丢掉
      this.stream = null;
      this.ctx = null;
      this.analyser = null;
      this.recorder = null;
      this.chunks = [];
      this.raf = null;

      this.speechStartedAt = 0;
      this.lastVoiceAt = 0;
      this.bargeInSince = 0;
      this._buf = new Float32Array(1024);
    }

    setState(next) {
      if (this.state === next) return;
      this.state = next;
      try { this.onState(next); } catch (e) { /* 回调炸了别把状态机带崩 */ }
    }

    /** 开麦。返回 false 表示拿不到权限。 */
    async open() {
      if (this.stream) return true;
      try {
        this.stream = await navigator.mediaDevices.getUserMedia({
          audio: {
            echoCancellation: true,   // 回声消除：算过不算数，得真机验
            noiseSuppression: true,
            autoGainControl: true,
            channelCount: 1,
          },
        });
      } catch (e) {
        this.onError('拿不到麦克风权限：' + (e && e.message ? e.message : e));
        this.setState(STATE.ERROR);
        return false;
      }
      this.ctx = new (global.AudioContext || global.webkitAudioContext)();
      const src = this.ctx.createMediaStreamSource(this.stream);
      this.analyser = this.ctx.createAnalyser();
      this.analyser.fftSize = 1024;
      src.connect(this.analyser);
      this._tick();
      return true;
    }

    close() {
      this._stopLoop();
      if (this.stream) {
        this.stream.getTracks().forEach((t) => t.stop());
        this.stream = null;
      }
      if (this.ctx) {
        try { this.ctx.close(); } catch (e) {}
        this.ctx = null;
      }
      this.analyser = null;
      this.recorder = null;
      this.setState(STATE.IDLE);
    }

    _rms() {
      if (!this.analyser) return 0;
      this.analyser.getFloatTimeDomainData(this._buf);
      let sum = 0;
      for (let i = 0; i < this._buf.length; i += 1) sum += this._buf[i] * this._buf[i];
      return Math.sqrt(sum / this._buf.length);
    }

    _stopLoop() {
      if (this.raf) { cancelAnimationFrame(this.raf); this.raf = null; }
    }

    _tick() {
      this.raf = requestAnimationFrame(() => this._tick());
      const now = performance.now();
      const rms = this._rms();
      const voiced = rms > this.cfg.voiceRms;

      if (voiced) this.lastVoiceAt = now;

      if (this.state === STATE.SPEAKING) {
        // 只在助理说话时判插话：连续 500ms 有人声才算，防回声误触
        if (voiced) {
          if (!this.bargeInSince) this.bargeInSince = now;
          else if (now - this.bargeInSince >= this.cfg.bargeInMs) {
            this.bargeInSince = 0;
            this.setState(STATE.INTERRUPTING);
            try { this.onBargeIn(); } catch (e) {}
            this.startListening();
          }
        } else {
          this.bargeInSince = 0;
        }
        return;
      }

      if (this.state !== STATE.LISTENING) return;

      // 录着但还没开口：等第一声
      if (!this.speechStartedAt) {
        if (voiced) this.speechStartedAt = now;
        return;
      }
      const spokeFor = this.lastVoiceAt - this.speechStartedAt;
      const quietFor = now - this.lastVoiceAt;
      const tooLong = now - this.speechStartedAt > this.cfg.maxSpeechMs;

      if (tooLong || (quietFor >= this.cfg.silenceMs && spokeFor >= this.cfg.minSpeechMs)) {
        this._finishUtterance();
      }
    }

    /** 开始听（新的一句）。 */
    startListening() {
      if (!this.stream) return;
      this.taskId += 1;
      const myTask = this.taskId;
      this.chunks = [];
      this.speechStartedAt = 0;
      this.lastVoiceAt = performance.now();
      this.bargeInSince = 0;
      this.setState(STATE.LISTENING);

      try {
        this.recorder = new MediaRecorder(this.stream);
        this.recorder.ondataavailable = (e) => {
          if (myTask === this.taskId && e.data && e.data.size) this.chunks.push(e.data);
        };
        this.recorder.start();
      } catch (e) {
        this.onError('录音起不来：' + (e && e.message ? e.message : e));
      }
    }

    _finishUtterance() {
      const myTask = this.taskId;
      if (!this.recorder || this.recorder.state !== 'recording') {
        this.setState(STATE.IDLE);
        return;
      }
      this.recorder.onstop = () => {
        if (myTask !== this.taskId) return;   // 已经换了一轮，别把旧声音送上去
        if (!this.chunks.length) { this.setState(STATE.IDLE); return; }
        const blob = new Blob(this.chunks, { type: this.recorder.mimeType || 'audio/webm' });
        this.chunks = [];
        this.setState(STATE.PROCESSING);
        try { this.onSpeechEnd(blob, myTask); } catch (e) {}
      };
      try { this.recorder.stop(); } catch (e) { this.setState(STATE.IDLE); }
      this.speechStartedAt = 0;
    }

    /** 助理开始说话（此时仍开麦，只做插话检测）。 */
    startSpeaking() {
      this.bargeInSince = 0;
      this.setState(STATE.SPEAKING);
    }

    /** 说完了 / 被停下，回到听的状态。 */
    finishSpeaking() {
      if (this.state !== STATE.SPEAKING && this.state !== STATE.INTERRUPTING) return;
      this.startListening();
    }

    /** 当前任务号，调用方存下来，异步回来时比对。 */
    currentTask() { return this.taskId; }

    isTaskCurrent(id) { return id === this.taskId; }

    /** 页面切后台：浏览器会冻结音频，别假装还在听。 */
    suspend() {
      this._stopLoop();
      if (this.state === STATE.LISTENING) this.setState(STATE.IDLE);
    }

    resume() {
      if (!this.raf && this.analyser) this._tick();
    }
  }

  global.VoiceDuplex = VoiceDuplex;
  global.VOICE_STATE = STATE;
}(window));
