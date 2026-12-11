/**
 * Web Audio 播放器（队列版，2026-12-09）
 *
 * 为什么不用 <audio>：手机上反复给同一个元素设 src 不可靠（第一段播一半断、
 * 第二段只剩两个字）。Web Audio 解码一次、排队播放，不碰 src。
 *
 * 这一版从「只管播一段」改成**队列**：
 *   - `beginTurn()` 开一轮（作废旧轮次），`enqueue()` 把解码好的段排进时间轴；
 *   - 调度按 `ctx.currentTime` 累加：第 i 段紧接第 i-1 段，中间不留缝；
 *   - 段来晚了（合成没跟上）就记一次 underrun，从当下接着播，**不丢内容**；
 *   - `waitUntilIdle()` 等这一轮播完；`stop()` 立刻停声并清空队列。
 *
 * 顾问提的三个细节，这里逐条对上：
 *   1. **AudioContext 的启动权限**：手机浏览器要求用户手势。`unlock()` 必须在
 *      pointerdown / click 这类真实手势里调，不能假设随时能响。
 *   2. **decodeAudioData 的异步竞态**：解码是异步的，解完要再查一次 sessionId，
 *      否则「解码中途被打断」的音频会突然冒出来。
 *   3. **打断**：每轮一个 sessionId，stop() 会停掉所有在播的 source 并作废旧任务。
 *
 * 另外：`source.stop()` 只能停已经建好的节点，**取消不了还在云端的合成请求**——
 * 那个要靠调用方自己的 AbortController / DELETE 任务，不归这里管。
 */
(function (global) {
  'use strict';

  const LEAD = 0.06;      // 第一段给 60ms 起步余量，避免一上来就 underrun

  class AudioPlayer {
    constructor() {
      this.ctx = null;
      this.sources = [];        // 已排进时间轴的 BufferSource
      this.sessionId = 0;       // 每轮对话一个，旧的一律丢弃
      this.unlocked = false;
      this.nextAt = 0;          // 下一段该在 ctx.currentTime 的第几秒开播
      this.outstanding = 0;     // 已入队但还没播完的段数
      this.stats = { segments: 0, underruns: 0, gapMs: 0 };
    }

    /** 建 ctx。必须在用户手势里调（或至少 resume 一次）。 */
    unlock() {
      const AC = global.AudioContext || global.webkitAudioContext;
      if (!AC) return false;
      if (!this.ctx) this.ctx = new AC();
      if (this.ctx.state === 'suspended') {
        // 不等它 resolve——手势同步链里 await 会丢掉「用户激活」的资格
        this.ctx.resume().catch(() => {});
      }
      this.unlocked = true;
      return true;
    }

    /** 开一轮：作废旧轮次、停掉在播的、清空队列。返回新的 sessionId。 */
    beginTurn() {
      this.sessionId += 1;
      for (const src of this.sources) {
        try { src.stop(); } catch (e) { /* 已经停了 */ }
        try { src.disconnect(); } catch (e) {}
      }
      this.sources = [];
      this.nextAt = 0;
      this.outstanding = 0;
      this.stats = { segments: 0, underruns: 0, gapMs: 0 };   // 每轮单独统计
      return this.sessionId;
    }

    /** 立刻停声（插话、切轮次、关页面）。 */
    stop() {
      return this.beginTurn();
    }

    _settle(mySession) {
      if (this.outstanding > 0) this.outstanding -= 1;
    }

    /**
     * 把一段音频排进时间轴。blob 可以是 Blob / ArrayBuffer。
     * 返回 Promise<boolean>：排上了 true，解码失败/被作废 false。
     */
    enqueue(blob, sessionId) {
      if (!this.ctx) this.unlock();
      if (!this.ctx) return Promise.resolve(false);
      const mySession = (sessionId === undefined) ? this.sessionId : sessionId;
      this.outstanding += 1;

      return (async () => {
        let buffer;
        try {
          const data = blob instanceof ArrayBuffer ? blob : await blob.arrayBuffer();
          buffer = await this.ctx.decodeAudioData(data.slice(0));
        } catch (e) {
          this._settle(mySession);
          return false;                     // 解不出来就算了，别把流程带崩
        }
        if (mySession !== this.sessionId) {   // 解码期间被打断了
          this._settle(mySession);
          return false;
        }
        if (this.ctx.state === 'suspended') this.ctx.resume().catch(() => {});

        const now = this.ctx.currentTime;
        let start = this.nextAt > 0 ? this.nextAt : now + LEAD;
        if (start < now + 0.02) {            // 上一段已经播完/超时：记一次断顿
          this.stats.underruns += 1;
          this.stats.gapMs += Math.max(0, (now + 0.02 - start)) * 1000;
          start = now + 0.02;
        }

        const src = this.ctx.createBufferSource();
        src.buffer = buffer;
        src.connect(this.ctx.destination);
        this.sources.push(src);
        this.nextAt = start + buffer.duration;
        this.stats.segments += 1;

        src.onended = () => {
          const i = this.sources.indexOf(src);
          if (i >= 0) this.sources.splice(i, 1);
          try { src.disconnect(); } catch (e) {}
          this._settle(mySession);
        };
        try {
          src.start(start);
        } catch (e) {
          this._settle(mySession);
          return false;
        }
        return true;
      })();
    }

    /** 等这一轮播完：true=正常播完，false=被打断/换轮次了。 */
    waitUntilIdle(sessionId) {
      const mySession = (sessionId === undefined) ? this.sessionId : sessionId;
      return new Promise((resolve) => {
        const check = () => {
          if (mySession !== this.sessionId) return resolve(false);
          const playing = this.ctx && this.nextAt > this.ctx.currentTime + 0.005;
          if (this.outstanding === 0 && !playing) return resolve(true);
          setTimeout(check, 100);
        };
        check();
      });
    }

    /** 兼容老调用：一轮只有一段（整段模式仍走这里）。 */
    async play(blob) {
      const sid = this.beginTurn();
      await this.enqueue(blob, sid);
      return this.waitUntilIdle(sid);
    }

    /** 页面切后台：浏览器会挂起 ctx，回来要 resume。 */
    suspend() {
      if (this.ctx && this.ctx.state === 'running') {
        this.ctx.suspend().catch(() => {});
      }
    }

    resume() {
      if (this.ctx && this.ctx.state === 'suspended') {
        this.ctx.resume().catch(() => {});
      }
    }

    /** 彻底释放（退出连续对话时调）。 */
    dispose() {
      this.stop();
      if (this.ctx) {
        try { this.ctx.close(); } catch (e) {}
        this.ctx = null;
      }
      this.unlocked = false;
    }
  }

  global.AudioPlayer = AudioPlayer;
  global.__audioPlayerClass = AudioPlayer;
}(window));
