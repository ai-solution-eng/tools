/**
 * TTS speaker — browser half.
 *
 * Adds one little speaker button to `conversation.input.right`, the list slot
 * in the composer toolbar just before the model selector. It is additive: the
 * microphone in `conversation.input.activity` (the single-occupant slot) and
 * every other composer control are left alone.
 *
 * Per-session behaviour:
 *   - The button is a per-session toggle stored in localStorage. Only ordinary
 *     sessions get the button; embedded subagent chats in the right sidebar do
 *     not.
 *   - Turning it on speaks the latest completed assistant reply immediately
 *     ("speak now") and keeps the session armed: each later completed turn's
 *     new reply is fetched and played automatically. Turning it off stops any
 *     in-flight request or playback.
 *   - Switching sessions unmounts this cell, which stops its audio. A session
 *     whose speaker is enabled therefore never talks over another session.
 *
 * The browser never sees the TTS endpoint or credential: it posts
 * `{ sessionId }` to the Host's authenticated `/api/tts-speaker/speak` route
 * and receives audio bytes back. The Host projection `ttsReply` tells the
 * button when a new reply has committed; draft-only events do not change its
 * view reference, so they never trigger a request.
 *
 * Playback uses one shared module-level AudioContext (primed by the enabling
 * click, which makes later automatic playback legal in browsers with autoplay
 * restrictions). If the returned format cannot be decoded through Web Audio,
 * it falls back to an `<audio>` element. Only one playback runs at a time.
 *
 * No Harness Client package is imported at runtime: React comes from the
 * browser module table, and everything else is plain DOM/Web Audio.
 *
 * @module
 */

window.__ModuleLoader__.load({
  id: '@local/dsh-tts-speaker',
  factory(require) {
    const React = require('react')
    const h = React.createElement

    const NS = 'tts-speaker'
    const ENDPOINT = '/api/tts-speaker/speak'
    const INTENT_ENDPOINT = '/api/tts-speaker/intent'
    const VOICE_CONFIG_ENDPOINT = '/api/tts-speaker/voice-config'
    const STORAGE_KEY = 'dsh.tts-speaker.enabled'

    /** Browser-side VAD defaults if the Host config route is unavailable. */
    const DEFAULT_VAD = Object.freeze({
      threshold: 0.012,
      silenceMs: 1400,
      minSpeechMs: 350,
      preRollMs: 300,
      maxUtteranceMs: 30000,
    })

    /** Conservative client fallback when the Host intent route cannot be reached. */
    const STOP_INTENT_PATTERNS = [
      /\b(?:stop|quit|end|exit|disable|turn off|switch off)\s+(?:the\s+)?(?:listening|hands[-\s]?free|voice mode|voice interaction)\b/i,
      /\b(?:stop|quit|end|exit)\s+listening(?:\s+now)?\b/i,
      /\bhands[-\s]?free\s+(?:off|disabled|stop)\b/i,
      /\b(?:that'?s|that is)\s+all(?:\s+for\s+now)?(?:\s*,?\s*(?:thanks|thank you|ok|okay))?\s*[.!?]*$/i,
      /\b(?:i'?m|i am)\s+done(?:\s+(?:talking|for now))?(?:\s*,?\s*(?:thanks|thank you))?\s*[.!?]*$/i,
      /\byou\s+can\s+stop(?:\s+listening)?\s+now\b/i,
    ]

    /* ---------------------------------------------------------------- *
     * Locale dictionaries
     * ---------------------------------------------------------------- */

    const EN = {
      'action.enable': 'Read latest assistant reply aloud',
      'action.disable': 'Stop reading aloud',
      'hint.enabled': 'Read aloud is on for this session. New assistant replies play automatically. Click to stop.',
      'hint.disabled': 'Read the latest assistant reply aloud. New assistant replies play automatically while this session is active.',
      'hint.loading': 'Preparing audio… Click to stop.',
      'hint.playing': 'Speaking… Click to stop.',
      'noReply': 'No assistant reply yet. The next completed reply will be read aloud.',
      'failed': 'Read-aloud failed: {message}',
      'blocked': 'The browser blocked audio playback. Click the speaker to allow sound.',
      'action.handsFree.enable': 'Start hands-free voice',
      'action.handsFree.disable': 'Stop hands-free voice',
      'hint.handsFree.enabled': 'Hands-free is on: pause to send, replies are read aloud, say “stop listening” to end.',
      'hint.handsFree.disabled': 'Hands-free voice: pause speaking to send, replies read aloud, say “stop listening” to end.',
      'handsfree.starting': 'Starting mic…',
      'handsfree.listening': 'Listening…',
      'handsfree.hearing': 'Hearing you…',
      'handsfree.working': 'Transcribing…',
      'handsfree.checking': 'Checking…',
      'handsfree.waiting': 'Waiting for reply…',
      'handsfree.preparing': 'Preparing audio…',
      'handsfree.speaking': 'Speaking…',
      'handsfree.finishing': 'Finishing…',
      'handsfree.hidden': 'Paused (tab hidden)',
      'handsfree.noSpeech': 'No speech recognized. Still listening…',
      'handsfree.stopped': 'Hands-free stopped.',
      'handsfree.failed': 'Hands-free failed: {message}',
      'handsfree.permission': 'Microphone access is blocked. Allow it in browser and system settings.',
      'handsfree.device': 'Microphone unavailable.',
      'handsfree.unavailable': 'This browser cannot capture a microphone.',
      'handsfree.noAsr': 'Speech recognition is unavailable. Enable the ASR voice-input plugin.',
      'handsfree.notReady': 'Speech recognition is not ready yet. Open the voice settings and finish setup.',
      'handsfree.draftBusy': 'Clear the composer draft and attachments before using hands-free.',
    }

    const ZH = {
      'action.enable': '朗读最新助手回复',
      'action.disable': '停止朗读',
      'hint.enabled': '本会话已开启朗读。新的助手回复会自动播放。点击可停止。',
      'hint.disabled': '朗读最新助手回复。会话保持当前时，新的助手回复会自动播放。',
      'hint.loading': '正在准备音频… 点击可停止。',
      'hint.playing': '正在朗读… 点击可停止。',
      'noReply': '还没有助手回复。下一条完成的回复将会被朗读。',
      'failed': '朗读失败：{message}',
      'blocked': '浏览器阻止了音频播放。请点击扬声器以允许声音。',
      'action.handsFree.enable': '开启免提语音',
      'action.handsFree.disable': '关闭免提语音',
      'hint.handsFree.enabled': '免提已开启：停顿即发送，回复会自动朗读，说“停止监听”可结束。',
      'hint.handsFree.disabled': '免提语音：停顿后自动发送，回复自动朗读，说“停止监听”可结束。',
      'handsfree.starting': '正在启动麦克风…',
      'handsfree.listening': '正在监听…',
      'handsfree.hearing': '正在聆听…',
      'handsfree.working': '正在转写…',
      'handsfree.checking': '正在判断…',
      'handsfree.waiting': '等待回复…',
      'handsfree.preparing': '正在准备音频…',
      'handsfree.speaking': '正在朗读…',
      'handsfree.finishing': '正在收尾…',
      'handsfree.hidden': '已暂停（标签页隐藏）',
      'handsfree.noSpeech': '未识别到语音，继续监听…',
      'handsfree.stopped': '免提已停止。',
      'handsfree.failed': '免提失败：{message}',
      'handsfree.permission': '麦克风访问被阻止。请在浏览器和系统设置中允许。',
      'handsfree.device': '麦克风不可用。',
      'handsfree.unavailable': '此浏览器无法采集麦克风。',
      'handsfree.noAsr': '语音识别不可用。请启用 ASR 语音输入插件。',
      'handsfree.notReady': '语音识别尚未就绪。请打开语音设置完成准备。',
      'handsfree.draftBusy': '使用免提前请清空输入框草稿和附件。',
    }

    /* ---------------------------------------------------------------- *
     * Styles — host theme tokens only
     * ---------------------------------------------------------------- */

    const CSS = [
      '.dsh-tts-speaker{display:inline-flex;align-items:center;gap:8px;min-width:0;flex:none}',
      '.dsh-tts-speaker__button{box-sizing:border-box;display:inline-grid;place-items:center;flex:none;',
      'width:28px;height:28px;padding:0;border:none;border-radius:var(--dsw-radius-sm,6px);',
      'background:transparent;color:var(--dsw-alias-label-tertiary);cursor:pointer;font:inherit;',
      'transition:background-color .15s ease,color .15s ease}',
      '@media (hover:hover){.dsh-tts-speaker__button:hover:not(:disabled){',
      'background:var(--dsw-alias-interactive-bg-hover);color:var(--dsw-alias-label-secondary)}}',
      '.dsh-tts-speaker__button:focus-visible{outline:2px solid var(--dsw-alias-state-business-primary);outline-offset:1px}',
      '.dsh-tts-speaker__button[aria-pressed="true"]{color:var(--dsw-alias-state-business-primary);',
      'background:var(--dsw-alias-state-business-tertiary)}',
      '@media (hover:hover){.dsh-tts-speaker__button[aria-pressed="true"]:hover:not(:disabled){',
      'color:var(--dsw-alias-state-business-primary);background:var(--dsw-alias-state-business-tertiary)}}',
      '.dsh-tts-speaker__button:disabled{opacity:.5;cursor:default}',
      '.dsh-tts-speaker__button[data-phase="loading"] svg{animation:dsh-tts-speaker-pulse 1.1s ease-in-out infinite}',
      '.dsh-tts-speaker__button[data-phase="playing"] .dsh-tts-speaker__wave{animation:dsh-tts-speaker-wave 1s ease-in-out infinite}',
      '.dsh-tts-speaker__button[data-phase="playing"] .dsh-tts-speaker__wave--far{animation-delay:.18s}',
      '.dsh-tts-speaker__button[data-mic="speech"] svg{animation:dsh-tts-speaker-hearing .7s ease-in-out infinite}',
      '.dsh-tts-speaker__button--hands-free[aria-pressed="true"]{color:var(--dsw-alias-state-business-primary);',
      'background:var(--dsw-alias-state-business-tertiary)}',
      '@keyframes dsh-tts-speaker-pulse{0%,100%{opacity:1}50%{opacity:.4}}',
      '@keyframes dsh-tts-speaker-wave{0%,100%{opacity:.35}50%{opacity:1}}',
      '@keyframes dsh-tts-speaker-hearing{0%,100%{transform:scale(1)}50%{transform:scale(1.14)}}',
      '.dsh-tts-speaker__message{min-width:0;max-width:180px;overflow:hidden;white-space:nowrap;',
      'text-overflow:ellipsis;font-size:12px;line-height:18px;color:var(--dsw-alias-label-tertiary)}',
      '.dsh-tts-speaker__message[data-kind="error"]{color:var(--dsw-alias-state-error-primary)}',
      '@media (prefers-reduced-motion:reduce){.dsh-tts-speaker__button svg,.dsh-tts-speaker__wave{animation:none!important}}',
    ].join('')

    /* ---------------------------------------------------------------- *
     * Per-session persistence
     * ---------------------------------------------------------------- */

    /**
     * Read whether the speaker is enabled for one session.
     * @param {string} sessionId - Session id.
     * @returns {boolean} enabled state; false when storage is unavailable or malformed.
     */
    function readEnabled(sessionId) {
      try {
        if (typeof window === 'undefined' || !window.localStorage) return false
        const raw = window.localStorage.getItem(STORAGE_KEY)
        if (!raw) return false
        const parsed = JSON.parse(raw)
        if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) return parsed[sessionId] === true
      } catch {
        // Private mode or malformed storage: stay disabled rather than throw.
      }
      return false
    }

    /**
     * Persist one session's enabled flag.
     * @param {string} sessionId - Session id.
     * @param {boolean} enabled - new state.
     * @returns {void}
     */
    function writeEnabled(sessionId, enabled) {
      try {
        if (typeof window === 'undefined' || !window.localStorage) return
        const raw = window.localStorage.getItem(STORAGE_KEY)
        let parsed = null
        try {
          parsed = raw ? JSON.parse(raw) : null
        } catch {
          parsed = null
        }
        const map = parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? { ...parsed } : {}
        if (enabled) map[sessionId] = true
        else delete map[sessionId]
        window.localStorage.setItem(STORAGE_KEY, JSON.stringify(map))
      } catch {
        // Storage is a convenience; in-memory state still drives this mount.
      }
    }

    /* ---------------------------------------------------------------- *
     * Hands-free capture: pure helpers, VAD, and microphone capture
     * ---------------------------------------------------------------- */

    /**
     * Conservative phrase check used only if the Host intent gate cannot be
     * reached (or the speech remote reports no action).
     * @param {string} transcript - recognized text.
     * @returns {boolean} true when it clearly asks to stop hands-free listening.
     */
    function looksLikeStop(transcript) {
      const text = String(transcript ?? '').replace(/\s+/g, ' ').trim()
      if (!text) return false
      return STOP_INTENT_PATTERNS.some((pattern) => pattern.test(text))
    }

    /**
     * Root-mean-square amplitude of one sample block.
     * @param {Float32Array} samples - mono samples.
     * @returns {number} RMS in [0, 1].
     */
    function rmsOf(samples) {
      let sum = 0
      for (let i = 0; i < samples.length; i += 1) sum += samples[i] * samples[i]
      return samples.length === 0 ? 0 : Math.sqrt(sum / samples.length)
    }

    /**
     * Join captured sample blocks into one array.
     * @param {Float32Array[]} chunks - sample blocks.
     * @returns {Float32Array} concatenated samples.
     */
    function concatSamples(chunks) {
      let length = 0
      for (const chunk of chunks) length += chunk.length
      const out = new Float32Array(length)
      let offset = 0
      for (const chunk of chunks) {
        out.set(chunk, offset)
        offset += chunk.length
      }
      return out
    }

    /**
     * Downsample native-rate mono samples to the 16 kHz canonical ASR rate.
     * A short box filter avoids aliasing while preserving speech energy.
     * @param {Float32Array} samples - native-rate samples.
     * @param {number} sampleRate - native sample rate.
     * @returns {Float32Array} 16 kHz samples.
     */
    function downsampleTo16k(samples, sampleRate) {
      if (sampleRate === 16000) return samples
      const ratio = sampleRate / 16000
      const outLength = Math.max(1, Math.floor(samples.length / ratio))
      const out = new Float32Array(outLength)
      const width = Math.max(1, Math.floor(ratio))
      for (let i = 0; i < outLength; i += 1) {
        const start = Math.floor(i * ratio)
        let sum = 0
        let count = 0
        for (let j = 0; j < width; j += 1) {
          const index = start + j
          if (index < samples.length) {
            sum += samples[index]
            count += 1
          }
        }
        out[i] = count > 0 ? sum / count : 0
      }
      return out
    }

    /**
     * Encode 16 kHz mono float samples as canonical PCM16 WAV.
     * @param {Float32Array} samples - 16 kHz mono samples.
     * @returns {Uint8Array} complete WAV bytes.
     */
    function encodeWav(samples) {
      const bytes = new Uint8Array(44 + samples.length * 2)
      const view = new DataView(bytes.buffer)
      const text = (at, value) => {
        for (let i = 0; i < value.length; i += 1) bytes[at + i] = value.charCodeAt(i)
      }
      text(0, 'RIFF')
      view.setUint32(4, bytes.length - 8, true)
      text(8, 'WAVE')
      text(12, 'fmt ')
      view.setUint32(16, 16, true)
      view.setUint16(20, 1, true)
      view.setUint16(22, 1, true)
      view.setUint32(24, 16000, true)
      view.setUint32(28, 32000, true)
      view.setUint16(32, 2, true)
      view.setUint16(34, 16, true)
      text(36, 'data')
      view.setUint32(40, samples.length * 2, true)
      for (let i = 0; i < samples.length; i += 1) {
        const value = Math.max(-1, Math.min(1, samples[i]))
        view.setInt16(44 + i * 2, Math.round(value * (value < 0 ? 32768 : 32767)), true)
      }
      return bytes
    }

    /**
     * Base64-encode bytes without a data-URL prefix.
     * @param {Uint8Array} bytes - recording bytes.
     * @returns {string} base64 text.
     */
    function base64Of(bytes) {
      let text = ''
      for (let i = 0; i < bytes.length; i += 8192) {
        text += String.fromCharCode(...bytes.subarray(i, i + 8192))
      }
      return btoa(text)
    }

    /**
     * Pure energy-based end-of-speech detector. Feed it native-rate blocks;
     * it keeps a pre-roll ring, enters speech when RMS crosses the threshold,
     * and returns one utterance after the configured trailing silence or the
     * hard duration cap. No DOM or timers: deterministic and unit-testable.
     */
    class VoiceActivity {
      constructor(vad = DEFAULT_VAD) {
        this.vad = { ...DEFAULT_VAD, ...vad }
        this.reset()
      }

      reset() {
        this.inSpeech = false
        this.preRoll = []
        this.preRollLength = 0
        this.utterance = []
        this.utteranceLength = 0
        this.voicedLength = 0
        this.silenceLength = 0
      }

      /**
       * Consume one native-rate block.
       * @param {Float32Array} samples - mono block.
       * @param {number} sampleRate - native sample rate.
       * @returns {{ samples: Float32Array, durationMs: number } | null} a finished utterance, or null.
       */
      push(samples, sampleRate) {
        const rate = sampleRate > 0 ? sampleRate : 48000
        const vad = this.vad
        const voiced = rmsOf(samples) >= vad.threshold
        const maxPreRollSamples = Math.max(0, Math.round((vad.preRollMs / 1000) * rate))

        if (!this.inSpeech) {
          if (voiced) {
            this.inSpeech = true
            this.utterance = this.preRoll.slice()
            this.utterance.push(samples)
            this.utteranceLength = this.preRollLength + samples.length
            this.voicedLength = samples.length
            this.silenceLength = 0
            this.preRoll = []
            this.preRollLength = 0
            return null
          }
          this.preRoll.push(samples)
          this.preRollLength += samples.length
          while (this.preRollLength > maxPreRollSamples && this.preRoll.length > 0) {
            this.preRollLength -= this.preRoll[0].length
            this.preRoll.shift()
          }
          return null
        }

        this.utterance.push(samples)
        this.utteranceLength += samples.length
        if (voiced) {
          this.voicedLength += samples.length
          this.silenceLength = 0
        } else {
          this.silenceLength += samples.length
        }
        const silenceMs = (this.silenceLength / rate) * 1000
        const totalMs = (this.utteranceLength / rate) * 1000
        if (silenceMs < vad.silenceMs && totalMs < vad.maxUtteranceMs) return null

        const voicedMs = (this.voicedLength / rate) * 1000
        const result = voicedMs >= vad.minSpeechMs
          ? { samples: concatSamples(this.utterance), durationMs: totalMs }
          : null
        this.reset()
        return result
      }
    }

    /**
     * Map a capture failure to the localized message key the component shows.
     * @param {unknown} error - thrown value.
     * @returns {string} translation key.
     */
    function captureFailureKey(error) {
      const code = error && typeof error === 'object' ? error.code : ''
      if (code === 'MIC_PERMISSION') return 'handsfree.permission'
      if (code === 'MIC_DEVICE') return 'handsfree.device'
      return 'handsfree.unavailable'
    }

    /**
     * Build the typed ASR-unavailable error the component localizes.
     * @param {string} code - `ASR_UNAVAILABLE` or `ASR_NOT_READY`.
     * @param {string} [message] - diagnostic detail.
     * @returns {Error & { code: string }} the error.
     */
    function speechError(code, message) {
      const error = new Error(message || (code === 'ASR_NOT_READY' ? 'Speech recognition is not ready' : 'Speech recognition is unavailable'))
      error.code = code
      return error
    }

    /**
     * Validate that the ASR remote has a selected, ready provider before the
     * microphone is opened, so hands-free fails fast instead of recording an
     * utterance only to discover it cannot transcribe it.
     * @param {any} catalog - speech catalog from the Remote.
     * @returns {any} the validated catalog.
     * @throws with `ASR_UNAVAILABLE` when there is no selectable provider.
     * @throws with `ASR_NOT_READY` when the selected provider is not ready.
     */
    function assertSpeechReady(catalog) {
      if (!catalog || typeof catalog !== 'object') throw speechError('ASR_UNAVAILABLE')
      const providers = Array.isArray(catalog.providers) ? catalog.providers : []
      const selection = catalog.selection && typeof catalog.selection === 'object' ? catalog.selection : {}
      const provider = providers.find((candidate) => candidate && candidate.id === selection.providerId)
      if (!provider) throw speechError('ASR_UNAVAILABLE')
      const phase = provider.preparation && typeof provider.preparation === 'object' ? provider.preparation.phase : 'ready'
      // Match the shipped voice-input usability rule: a local provider that is
      // standing by or waking can still accept a recording; only unprepared /
      // downloading / failed / cancelled states are not usable yet.
      if (!['ready', 'standby', 'waking'].includes(phase)) {
        throw speechError('ASR_NOT_READY', `Speech recognition is ${phase}`)
      }
      return catalog
    }

    /**
     * Whether the composer already holds text, reference chips, attachments or
     * an in-flight submission. Hands-free only auto-submits into a clean plain
     * composer, so it can never replace typed text or send stale attachments.
     * @param {any} state - InputState snapshot, when available.
     * @returns {boolean} true when voice submission must refuse.
     */
    function composerHasDraft(state) {
      if (!state || typeof state !== 'object') return false
      if (state.phase !== undefined && state.phase !== 'plain') return true
      if (Array.isArray(state.attachmentIds) && state.attachmentIds.length > 0) return true
      if (Array.isArray(state.occurrences) && state.occurrences.length > 0) return true
      return typeof state.draft === 'string' && state.draft.trim() !== ''
    }

    /**
     * Continuous microphone capture with pre-roll, VAD and WAV encoding.
     * One instance owns one getUserMedia stream and AudioContext; `setListening`
     * pauses/resumes VAD without dropping the stream (so the permission prompt
     * appears once per hands-free session).
     */
    class HandsFreeCapture {
      constructor({ vad = DEFAULT_VAD, context = null, onUtterance, onState, onError } = {}) {
        this.vad = new VoiceActivity(vad)
        this.sharedContext = context
        this.ownsContext = false
        this.onUtterance = onUtterance
        this.onState = onState
        this.onError = onError
        this.stream = null
        this.context = null
        this.source = null
        this.processor = null
        this.gain = null
        this.sampleRate = 0
        this.listening = false
        this.disposed = false
        this.state = 'idle'
      }

      emitState(state) {
        if (this.state === state) return
        this.state = state
        try {
          this.onState?.(state)
        } catch {
          // A state listener must not break capture.
        }
      }

      fail(error) {
        if (this.disposed) return
        this.listening = false
        this.vad.reset()
        this.emitState('paused')
        try {
          this.onError?.(error)
        } catch {
          // A failure listener must not break cleanup.
        }
      }

      async start() {
        if (this.stream) return
        const media = typeof navigator !== 'undefined' ? navigator.mediaDevices : undefined
        if (!media || typeof media.getUserMedia !== 'function') {
          const error = new Error('Microphone capture is unavailable')
          error.code = 'MIC_UNAVAILABLE'
          throw error
        }
        let stream
        try {
          stream = await media.getUserMedia({
            audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
            video: false,
          })
        } catch (error) {
          const name = error && typeof error === 'object' ? error.name : ''
          const wrapped = new Error('Microphone access failed')
          wrapped.code = name === 'NotAllowedError'
            ? 'MIC_PERMISSION'
            : (name === 'NotFoundError' || name === 'OverconstrainedError' ? 'MIC_DEVICE' : 'MIC_UNAVAILABLE')
          throw wrapped
        }
        if (this.disposed) {
          stream.getTracks().forEach((track) => { track.stop() })
          return
        }
        this.stream = stream
        try {
          const Ctor = window.AudioContext || window.webkitAudioContext
          if (this.sharedContext) {
            this.context = this.sharedContext
            this.ownsContext = false
          } else if (typeof Ctor === 'function') {
            this.context = new Ctor()
            this.ownsContext = true
          } else {
            const error = new Error('Web Audio capture is unavailable')
            error.code = 'MIC_UNAVAILABLE'
            throw error
          }
          this.sampleRate = this.context.sampleRate
          this.source = this.context.createMediaStreamSource(stream)
          this.processor = this.context.createScriptProcessor(1024, 1, 1)
          this.gain = this.context.createGain()
          this.gain.gain.value = 0
          this.processor.onaudioprocess = (event) => { this.process(event) }
          this.source.connect(this.processor)
          this.processor.connect(this.gain)
          this.gain.connect(this.context.destination)
          for (const track of stream.getAudioTracks()) {
            track.addEventListener('ended', () => {
              if (!this.disposed) {
                const error = new Error('Microphone disconnected')
                error.code = 'MIC_INTERRUPTED'
                this.fail(error)
              }
            }, { once: true })
          }
          try {
            await this.context.resume()
          } catch {
            // The context may still run; capture will simply produce no blocks
            // if the browser keeps it suspended, and the user can retry.
          }
          this.emitState(this.listening ? 'listening' : 'paused')
        } catch (error) {
          await this.stop()
          throw error
        }
      }

      /**
       * Process one audio block from the ScriptProcessor.
       * @param {AudioProcessingEvent} event - Web Audio event.
       * @returns {void}
       */
      process(event) {
        if (this.disposed || !this.listening) return
        const input = event.inputBuffer.getChannelData(0)
        const samples = new Float32Array(input.length)
        samples.set(input)
        const wasInSpeech = this.vad.inSpeech
        const result = this.vad.push(samples, this.sampleRate)
        if (!wasInSpeech && this.vad.inSpeech) this.emitState('speech')
        if (!result) return
        this.listening = false
        this.emitState('paused')
        try {
          this.onUtterance?.(result.samples, this.sampleRate, result.durationMs)
        } catch (error) {
          this.fail(error)
        }
      }

      /**
       * Pause or resume VAD on the live stream. Pausing clears any in-progress
       * utterance; resuming resets the VAD and waits for fresh speech.
       * @param {boolean} on - whether the listener should collect speech.
       * @returns {void}
       */
      setListening(on) {
        if (this.disposed) return
        const next = on === true
        if (next === this.listening) {
          if (next) this.emitState(this.vad.inSpeech ? 'speech' : 'listening')
          return
        }
        this.listening = next
        this.vad.reset()
        this.emitState(next ? 'listening' : 'paused')
      }

      async stop() {
        this.disposed = true
        this.listening = false
        this.vad.reset()
        const { processor, source, gain, stream, context } = this
        const ownsContext = this.ownsContext
        this.ownsContext = false
        this.processor = null
        this.source = null
        this.gain = null
        this.stream = null
        this.context = null
        if (processor) {
          try {
            processor.onaudioprocess = null
            processor.disconnect()
          } catch {
            // Already disconnected.
          }
        }
        try { source?.disconnect() } catch { /* already disconnected */ }
        try { gain?.disconnect() } catch { /* already disconnected */ }
        try {
          stream?.getTracks().forEach((track) => { track.stop() })
        } catch {
          // Track may already be stopped.
        }
        try {
          if (ownsContext && context && context.state !== 'closed') await context.close()
        } catch {
          // Closing an already-closed context is safe to ignore.
        }
        this.emitState('idle')
      }
    }

    /* ---------------------------------------------------------------- *
     * Shared audio engine
     * ---------------------------------------------------------------- */

    let audioContext = null
    let activePlayback = null
    let instanceCounter = 0

    /** @returns {AudioContext | null} shared context, created lazily. */
    function getAudioContext() {
      if (typeof window === 'undefined') return null
      const Ctor = window.AudioContext || window.webkitAudioContext
      if (typeof Ctor !== 'function') return null
      if (audioContext === null) {
        try {
          audioContext = new Ctor()
        } catch {
          audioContext = null
        }
      }
      return audioContext
    }

    /**
     * Create/resume the shared AudioContext from a user gesture so later
     * automatic turn playback is allowed by the browser's autoplay policy.
     * @returns {void}
     */
    function primeAudio() {
      const context = getAudioContext()
      if (context && context.state === 'suspended') {
        try {
          const promise = context.resume()
          if (promise && typeof promise.catch === 'function') promise.catch(() => {})
        } catch {
          // Ignore: the fallback player and error notice cover a blocked context.
        }
      }
    }

    /**
     * Stop the current playback/fetch, optionally only when one owner holds it.
     * @param {string} [owner] - stop only if this component owns the active request.
     * @returns {void}
     */
    function stopPlayback(owner) {
      const active = activePlayback
      if (!active) return
      if (owner !== undefined && active.owner !== owner) return
      activePlayback = null
      try {
        active.controller.abort()
      } catch {
        // AbortController.abort does not throw in supported browsers.
      }
      if (typeof active.cleanup === 'function') {
        try {
          active.cleanup()
        } catch {
          // Cleanup is best-effort; the request is already stopped.
        }
      }
    }

    /**
     * Tag an autoplay refusal so the component can localize it.
     * @param {unknown} error - thrown value.
     * @returns {unknown} the original error, or an Error with code AUDIO_BLOCKED.
     */
    function mapAudioError(error) {
      const name = error && typeof error === 'object' ? error.name : ''
      const message = error instanceof Error ? error.message : String(error)
      if (name === 'NotAllowedError' || /not allowed|user gesture|interact/i.test(message)) {
        const blocked = new Error('Audio playback was blocked by the browser')
        blocked.code = 'AUDIO_BLOCKED'
        return blocked
      }
      return error
    }

    /**
     * Play bytes through the shared AudioContext.
     * @param {AudioContext} context - running context.
     * @param {ArrayBuffer} bytes - audio bytes.
     * @param {AbortController} controller - playback cancellation.
     * @param {{ cleanup?: (() => void) | null }} entry - active playback slot.
     * @returns {Promise<boolean>} false when the context cannot decode/play,
     *   so the caller can fall back to an audio element.
     */
    async function playWithContext(context, bytes, controller, entry) {
      if (context.state === 'suspended') {
        try {
          await context.resume()
        } catch {
          return false
        }
      }
      if (controller.signal.aborted) return true
      if (context.state !== 'running') return false

      let buffer
      try {
        buffer = await context.decodeAudioData(bytes.slice(0))
      } catch {
        return false
      }
      if (controller.signal.aborted) return true

      await new Promise((resolve, reject) => {
        const source = context.createBufferSource()
        source.buffer = buffer
        source.connect(context.destination)
        let settled = false
        const cleanup = () => {
          controller.signal.removeEventListener('abort', onAbort)
          source.onended = null
        }
        const finish = () => {
          if (settled) return
          settled = true
          cleanup()
          resolve()
        }
        const onAbort = () => {
          try {
            source.stop()
          } catch {
            // The source may not have started yet.
          }
          finish()
        }
        controller.signal.addEventListener('abort', onAbort, { once: true })
        source.onended = finish
        entry.cleanup = () => {
          try {
            source.stop()
          } catch {
            // Already stopped.
          }
          cleanup()
        }
        try {
          source.start()
        } catch (error) {
          cleanup()
          reject(error)
        }
      })
      return true
    }

    /**
     * Fallback playback through an HTMLAudioElement. Used when the TTS format
     * is not decodable through Web Audio or AudioContext is unavailable.
     * @param {ArrayBuffer} bytes - audio bytes.
     * @param {string} contentType - response content type.
     * @param {AbortController} controller - playback cancellation.
     * @param {{ cleanup?: (() => void) | null }} entry - active playback slot.
     * @returns {Promise<void>} resolves when playback ends or is stopped.
     */
    async function playWithElement(bytes, contentType, controller, entry) {
      if (typeof Audio !== 'function' || typeof Blob !== 'function'
        || typeof URL === 'undefined' || typeof URL.createObjectURL !== 'function') {
        throw new Error('Audio playback is unavailable in this browser')
      }
      const blob = new Blob([bytes], { type: contentType || 'audio/mpeg' })
      const url = URL.createObjectURL(blob)
      const audio = new Audio(url)
      audio.preload = 'auto'
      let cleaned = false
      const cleanup = () => {
        if (cleaned) return
        cleaned = true
        controller.signal.removeEventListener('abort', onAbort)
        audio.onended = null
        audio.onerror = null
        try {
          audio.pause()
        } catch {
          // Already stopped.
        }
        try {
          URL.revokeObjectURL(url)
        } catch {
          // Nothing left to revoke.
        }
      }
      entry.cleanup = cleanup
      await new Promise((resolve, reject) => {
        let settled = false
        const finish = (error) => {
          if (settled) return
          settled = true
          cleanup()
          if (entry.cleanup === cleanup) entry.cleanup = null
          if (error) reject(error)
          else resolve()
        }
        const onAbort = () => finish()
        controller.signal.addEventListener('abort', onAbort, { once: true })
        audio.onended = () => finish()
        audio.onerror = () => finish(new Error('Audio playback failed'))
        let playResult
        try {
          playResult = audio.play()
        } catch (error) {
          finish(mapAudioError(error))
          return
        }
        if (playResult && typeof playResult.catch === 'function') {
          playResult.catch((error) => finish(mapAudioError(error)))
        }
      })
    }

    /**
     * Play one audio response, preferring Web Audio and falling back to an
     * audio element.
     * @param {ArrayBuffer} bytes - audio bytes.
     * @param {string} contentType - upstream content type.
     * @param {AbortController} controller - cancellation.
     * @param {{ cleanup?: (() => void) | null }} entry - active playback slot.
     * @returns {Promise<void>} resolves when playback ends or is stopped.
     */
    async function playAudioBytes(bytes, contentType, controller, entry) {
      const context = getAudioContext()
      if (context) {
        try {
          const used = await playWithContext(context, bytes, controller, entry)
          if (used) return
        } catch (error) {
          if (controller.signal.aborted) return
          // Fall through to the element player for browser/format issues.
        }
      }
      await playWithElement(bytes, contentType, controller, entry)
    }

    /* ---------------------------------------------------------------- *
     * React component
     * ---------------------------------------------------------------- */

    /**
     * Speaker glyph: a small speaker with two sound arcs.
     * @param {{ active: boolean }} props - active styling flag.
     * @returns {ReturnType<typeof h>} the SVG element.
     */
    function SpeakerGlyph({ active }) {
      return h('svg', {
        viewBox: '0 0 24 24',
        width: 18,
        height: 18,
        'aria-hidden': true,
        focusable: false,
        fill: 'none',
        stroke: 'currentColor',
        strokeWidth: 1.6,
        strokeLinecap: 'round',
        strokeLinejoin: 'round',
        style: { display: 'block', overflow: 'visible' },
      },
        h('path', {
          d: 'M4 9.4 H7.1 L11.4 6.1 V17.9 L7.1 14.6 H4 Z',
          fill: active ? 'currentColor' : 'none',
          stroke: 'currentColor',
        }),
        h('path', {
          className: 'dsh-tts-speaker__wave',
          d: 'M14.6 9.1 C15.9 10.2 16.6 11.5 16.6 12 C16.6 12.5 15.9 13.8 14.6 14.9',
        }),
        h('path', {
          className: 'dsh-tts-speaker__wave dsh-tts-speaker__wave--far',
          d: 'M17.5 6.5 C19.5 8.3 20.7 10.1 20.7 12 C20.7 13.9 19.5 15.7 17.5 17.5',
        }),
      )
    }

    /**
     * Hands-free glyph: a headset with a short microphone boom.
     * @param {{ active: boolean }} props - active styling flag.
     * @returns {ReturnType<typeof h>} the SVG element.
     */
    function HandsFreeGlyph({ active }) {
      return h('svg', {
        viewBox: '0 0 24 24',
        width: 18,
        height: 18,
        'aria-hidden': true,
        focusable: false,
        fill: 'none',
        stroke: 'currentColor',
        strokeWidth: 1.6,
        strokeLinecap: 'round',
        strokeLinejoin: 'round',
        style: { display: 'block', overflow: 'visible' },
      },
        h('path', { d: 'M4.6 13.4 V12a7.4 7.4 0 0 1 14.8 0v1.4' }),
        h('rect', {
          x: 3.2, y: 12.2, width: 4.2, height: 6.2, rx: 1.7,
          fill: active ? 'currentColor' : 'none', stroke: 'currentColor',
        }),
        h('rect', {
          x: 16.6, y: 12.2, width: 4.2, height: 6.2, rx: 1.7,
          fill: active ? 'currentColor' : 'none', stroke: 'currentColor',
        }),
        h('path', { d: 'M18.7 18.4c0 1.5-1.5 2.5-3.8 2.9' }),
        active ? h('circle', { cx: 14.7, cy: 21.3, r: 0.8, fill: 'currentColor', stroke: 'none' }) : null,
      )
    }

    /**
     * The composer toolbar cell.
     *
     * Two adjacent buttons share one voice state: the hands-free toggle starts
     * continuous listening (and arms read-aloud), and the speaker toggle keeps
     * its earlier per-session read-aloud behaviour.
     *
     * @param {object} props - standard `conversation.input.right` slot props plus locale and Host actions.
     * @param {string} props.sessionId - bound Session id.
     * @param {(selector: Function) => any} props.useSession - Session snapshot hook.
     * @param {(key: string) => any} props.useProjection - projection hook.
     * @param {{ setDraft: (text: string) => void, submit: () => void }} [props.inputActions] - composer actions.
     * @param {Function} [props.t] - translator for this plugin's namespace.
     * @returns {ReturnType<typeof h> | null} rendered cell.
     */
    function SpeakerButton(props) {
      const { sessionId, useSession, useProjection } = props
      const t = typeof props.t === 'function' ? props.t : (key) => key

      // All hooks run before any conditional return so the cell never changes
      // its hook order between renders.
      const subagent = typeof useSession === 'function' ? useSession((snapshot) => snapshot.subagent) : null
      const removed = typeof useSession === 'function' ? useSession((snapshot) => snapshot.removed) : false
      const running = typeof useSession === 'function' ? useSession((snapshot) => snapshot.running) === true : false
      const reply = typeof useProjection === 'function' ? useProjection('ttsReply') : undefined
      const input = typeof props.useInput === 'function' ? props.useInput((snapshot) => snapshot) : undefined

      const [enabled, setEnabled] = React.useState(() => readEnabled(sessionId))
      const [phase, setPhase] = React.useState('idle')
      const [message, setMessage] = React.useState(null)
      const [handsFree, setHandsFree] = React.useState(false)
      const [handsFreeReady, setHandsFreeReady] = React.useState(false)
      const [pending, setPending] = React.useState(false)
      const [hold, setHold] = React.useState(false)
      const [micState, setMicState] = React.useState('idle')
      const [hidden, setHidden] = React.useState(() => (typeof document !== 'undefined' && document.hidden === true))

      const enabledRef = React.useRef(enabled)
      enabledRef.current = enabled
      const handsFreeRef = React.useRef(handsFree)
      handsFreeRef.current = handsFree
      const pendingRef = React.useRef(pending)
      pendingRef.current = pending
      const holdRef = React.useRef(hold)
      holdRef.current = hold
      const handsFreeReadyRef = React.useRef(handsFreeReady)
      handsFreeReadyRef.current = handsFreeReady
      const runningRef = React.useRef(running)
      runningRef.current = running
      const phaseRef = React.useRef(phase)
      phaseRef.current = phase
      const hiddenRef = React.useRef(hidden)
      hiddenRef.current = hidden
      const knownSeqRef = React.useRef(undefined)
      const ownerRef = React.useRef(null)
      if (ownerRef.current === null) ownerRef.current = `tts-speaker:${++instanceCounter}`
      const tRef = React.useRef(t)
      tRef.current = t
      const listenerRef = React.useRef(null)
      const autoEnabledSpeakerRef = React.useRef(false)
      const configRef = React.useRef({ vad: { ...DEFAULT_VAD } })
      const utteranceControllerRef = React.useRef(null)
      const sawRunningRef = React.useRef(false)
      const inputRef = React.useRef(null)
      inputRef.current = input || null
      const rootRef = React.useRef(null)

      const actionsRef = React.useRef(null)
      actionsRef.current = {
        loadVoiceConfig: props.loadVoiceConfig,
        classifyIntent: props.classifyIntent,
        getSpeechCatalog: props.getSpeechCatalog,
        transcribe: props.transcribe,
        inputActions: props.inputActions,
      }

      // Load the Host's VAD tuning once per Session; the defaults above keep
      // hands-free usable if the Host route is unavailable.
      React.useEffect(() => {
        let cancelled = false
        const load = actionsRef.current.loadVoiceConfig
        if (typeof load !== 'function') return undefined
        Promise.resolve().then(() => load()).then((config) => {
          if (cancelled || !config || typeof config !== 'object') return
          if (config.vad && typeof config.vad === 'object') {
            configRef.current = { ...configRef.current, vad: { ...DEFAULT_VAD, ...config.vad } }
          }
        }).catch(() => {})
        return () => { cancelled = true }
      }, [sessionId])

      // Hidden tabs pause the microphone rather than transcribing background
      // audio; becoming visible again resumes the VAD on the live stream.
      React.useEffect(() => {
        if (typeof document === 'undefined') return undefined
        const onVisibility = () => setHidden(document.hidden === true)
        document.addEventListener('visibilitychange', onVisibility)
        return () => { document.removeEventListener('visibilitychange', onVisibility) }
      }, [])

      /** Stop hands-free capture and any in-flight utterance request. */
      const stopHandsFree = React.useCallback(() => {
        const listener = listenerRef.current
        listenerRef.current = null
        if (listener) listener.stop().catch(() => {})
        setHandsFree(false)
        handsFreeRef.current = false
        setHandsFreeReady(false)
        handsFreeReadyRef.current = false
        setPending(false)
        pendingRef.current = false
        setHold(false)
        holdRef.current = false
        setMicState('idle')
        try {
          utteranceControllerRef.current?.abort()
        } catch {
          // AbortController.abort does not throw in supported browsers.
        }
        utteranceControllerRef.current = null
        if (autoEnabledSpeakerRef.current) {
          autoEnabledSpeakerRef.current = false
          setEnabled(false)
          enabledRef.current = false
          writeEnabled(sessionId, false)
          stopPlayback(ownerRef.current)
          setPhase('idle')
        }
      }, [sessionId])

      /** Transcribe one finished utterance, ask the LLM gate, then submit or stop. */
      const handleUtterance = React.useCallback(async (samples, sampleRate) => {
        if (!handsFreeRef.current) return
        const controller = new AbortController()
        utteranceControllerRef.current = controller
        setPending(true)
        pendingRef.current = true
        setMessage(null)
        const tr = tRef.current
        try {
          const catalog = assertSpeechReady(await actionsRef.current.getSpeechCatalog())
          const catalogSeconds = Number(catalog.maxDurationSeconds)
          const maxSamples = Number.isFinite(catalogSeconds) && catalogSeconds > 0
            ? Math.floor(catalogSeconds * sampleRate)
            : samples.length
          const limited = samples.length > maxSamples ? samples.subarray(0, maxSamples) : samples
          const wav = encodeWav(downsampleTo16k(limited, sampleRate))
          const maxAudioBytes = typeof catalog.maxAudioBytes === 'number' ? catalog.maxAudioBytes : Number.MAX_SAFE_INTEGER
          if (wav.byteLength > maxAudioBytes) throw new Error('The recording is too large for the configured ASR service')
          const selection = catalog.selection && typeof catalog.selection === 'object' ? catalog.selection : {}
          const request = {
            audioBase64: base64Of(wav),
            ...(typeof selection.providerId === 'string' && selection.providerId ? { providerId: selection.providerId } : {}),
            ...(typeof selection.language === 'string' && selection.language ? { language: selection.language } : {}),
          }
          const result = await actionsRef.current.transcribe(request, controller.signal)
          if (controller.signal.aborted) return
          let transcript = ''
          if (result && typeof result === 'object') {
            if (result.ok === false) {
              const detail = result.error && typeof result.error.message === 'string' ? result.error.message : 'Speech recognition failed'
              throw new Error(detail)
            }
            if (result.ok === true && result.value && typeof result.value.text === 'string') transcript = result.value.text
            else if (typeof result.text === 'string') transcript = result.text
            else if (result.value && typeof result.value.text === 'string') transcript = result.value.text
          } else if (typeof result === 'string') {
            transcript = result
          }
          transcript = transcript.trim()
          if (!transcript) {
            setMessage({ kind: 'info', text: tr('handsfree.noSpeech') })
            return
          }

          let action = null
          try {
            action = await actionsRef.current.classifyIntent(transcript, controller.signal)
          } catch (error) {
            if (controller.signal.aborted) return
            action = null
          }
          if (controller.signal.aborted) return
          if (action !== 'stop' && action !== 'continue') action = looksLikeStop(transcript) ? 'stop' : 'continue'
          if (action === 'stop') {
            stopHandsFree()
            setMessage({ kind: 'info', text: tr('handsfree.stopped') })
            return
          }

          const composer = actionsRef.current.inputActions
          if (!composer || typeof composer.setDraft !== 'function' || typeof composer.submit !== 'function') {
            throw new Error('The DSH composer is not available')
          }
          if (composerHasDraft(inputRef.current)) {
            const error = new Error('The composer is not empty')
            error.code = 'DRAFT_BUSY'
            throw error
          }
          sawRunningRef.current = false
          setHold(true)
          holdRef.current = true
          composer.setDraft(transcript)
          composer.submit()
        } catch (error) {
          if (controller.signal.aborted) return
          setHold(false)
          holdRef.current = false
          const detail = error instanceof Error ? error.message : String(error)
          if (error && error.code === 'DRAFT_BUSY') {
            stopHandsFree()
            setMessage({ kind: 'error', text: tr('handsfree.draftBusy') })
          } else if (error && error.code === 'ASR_NOT_READY') {
            stopHandsFree()
            setMessage({ kind: 'error', text: tr('handsfree.notReady') })
          } else if (error && error.code === 'ASR_UNAVAILABLE') {
            stopHandsFree()
            setMessage({ kind: 'error', text: tr('handsfree.noAsr') })
          } else if (error && typeof error.code === 'string' && error.code.startsWith('MIC_')) {
            stopHandsFree()
            setMessage({ kind: 'error', text: tr(captureFailureKey(error)) })
          } else {
            setMessage({ kind: 'error', text: tr('handsfree.failed', { message: detail }) })
          }
        } finally {
          if (utteranceControllerRef.current === controller) utteranceControllerRef.current = null
          setPending(false)
          pendingRef.current = false
        }
      }, [stopHandsFree])

      /** Start the microphone and arm hands-free capture. */
      const startHandsFree = React.useCallback(async () => {
        // Prime the shared AudioContext synchronously inside the click before
        // any await, so the capture graph runs and later auto-playback is legal.
        primeAudio()
        setMessage(null)
        setPending(false)
        pendingRef.current = false
        setHold(false)
        holdRef.current = false
        setMicState('idle')

        // Hands-free auto-submits into a clean composer; refuse before touching
        // the microphone if the user has typed a draft or attached files.
        if (composerHasDraft(inputRef.current)) {
          setMessage({ kind: 'error', text: tRef.current('handsfree.draftBusy') })
          return
        }

        // The voice loop reads replies aloud: if the speaker was off, arm it
        // silently (do not replay an old reply) and remember to restore it if
        // hands-free ends without the user touching the speaker.
        if (!enabledRef.current) {
          autoEnabledSpeakerRef.current = true
          setEnabled(true)
          enabledRef.current = true
          writeEnabled(sessionId, true)
        } else {
          autoEnabledSpeakerRef.current = false
        }

        setHandsFree(true)
        handsFreeRef.current = true
        try {
          // Fail fast when ASR is absent or its provider is still preparing:
          // no microphone permission prompt and no dead "Listening…" state.
          const catalog = assertSpeechReady(await actionsRef.current.getSpeechCatalog())
          const sharedContext = getAudioContext()
          if (!sharedContext) {
            const error = new Error('Web Audio capture is unavailable')
            error.code = 'MIC_UNAVAILABLE'
            throw error
          }
          const config = configRef.current
          const catalogSeconds = Number(catalog.maxDurationSeconds)
          const maxUtteranceMs = Math.min(
            config.vad.maxUtteranceMs,
            Number.isFinite(catalogSeconds) && catalogSeconds > 0 ? catalogSeconds * 1000 : 30000,
          )
          let listener = null
          listener = new HandsFreeCapture({
            vad: { ...config.vad, maxUtteranceMs },
            context: sharedContext,
            onState: (state) => {
              if (listenerRef.current === listener) setMicState(state)
            },
            onError: (error) => {
              if (listenerRef.current !== listener) return
              stopHandsFree()
              setMessage({ kind: 'error', text: tRef.current(captureFailureKey(error)) })
            },
            onUtterance: (samples, sampleRate) => { void handleUtterance(samples, sampleRate) },
          })
          listenerRef.current = listener
          await listener.start()
          if (!handsFreeRef.current || listenerRef.current !== listener) {
            await listener.stop().catch(() => {})
            return
          }
          setHandsFreeReady(true)
          handsFreeReadyRef.current = true
        } catch (error) {
          stopHandsFree()
          if (error && error.code === 'ASR_NOT_READY') {
            setMessage({ kind: 'error', text: tRef.current('handsfree.notReady') })
          } else if (error && error.code === 'ASR_UNAVAILABLE') {
            setMessage({ kind: 'error', text: tRef.current('handsfree.noAsr') })
          } else if (error && typeof error.code === 'string' && error.code.startsWith('MIC_')) {
            setMessage({ kind: 'error', text: tRef.current(captureFailureKey(error)) })
          } else {
            const detail = error instanceof Error ? error.message : String(error)
            setMessage({ kind: 'error', text: tRef.current('handsfree.failed', { message: detail }) })
          }
        }
      }, [sessionId, stopHandsFree, handleUtterance])

      // Switching Sessions (or unmounting) stops audio and hands-free capture
      // and resets the auto-speak baseline; a remount does not replay old text.
      React.useEffect(() => {
        setEnabled(readEnabled(sessionId))
        knownSeqRef.current = undefined
        setPhase('idle')
        setMessage(null)
        stopPlayback(ownerRef.current)
        setHandsFree(false)
        handsFreeRef.current = false
        setHandsFreeReady(false)
        handsFreeReadyRef.current = false
        setPending(false)
        pendingRef.current = false
        setHold(false)
        holdRef.current = false
        setMicState('idle')
        try {
          utteranceControllerRef.current?.abort()
        } catch {
          // Already aborted.
        }
        utteranceControllerRef.current = null
        const listener = listenerRef.current
        listenerRef.current = null
        if (listener) listener.stop().catch(() => {})
        if (autoEnabledSpeakerRef.current) {
          writeEnabled(sessionId, false)
          autoEnabledSpeakerRef.current = false
        }
        return () => {
          stopPlayback(ownerRef.current)
          try {
            utteranceControllerRef.current?.abort()
          } catch {
            // Already aborted.
          }
          utteranceControllerRef.current = null
          const active = listenerRef.current
          listenerRef.current = null
          if (active) active.stop().catch(() => {})
          if (autoEnabledSpeakerRef.current) {
            writeEnabled(sessionId, false)
            autoEnabledSpeakerRef.current = false
          }
        }
      }, [sessionId])

      /** Speak the current reply now. */
      const speak = React.useCallback(async () => {
        const owner = ownerRef.current
        if (!enabledRef.current) return
        stopPlayback()
        const controller = new AbortController()
        const entry = { owner, controller, cleanup: null }
        activePlayback = entry
        setPhase('loading')
        setMessage(null)
        try {
          const response = await fetch(ENDPOINT, {
            method: 'POST',
            credentials: 'same-origin',
            cache: 'no-store',
            headers: { 'content-type': 'application/json', accept: 'audio/*, application/json' },
            body: JSON.stringify({ sessionId }),
            signal: controller.signal,
          })
          if (activePlayback !== entry || controller.signal.aborted) return
          if (!response.ok) {
            let payload = null
            try {
              payload = await response.json()
            } catch {
              payload = null
            }
            const code = payload && typeof payload.code === 'string' ? payload.code : ''
            const messageText = payload && typeof payload.message === 'string' && payload.message
              ? payload.message
              : `HTTP ${response.status}`
            if (code === 'TTS_NO_REPLY') {
              activePlayback = null
              setPhase('idle')
              setMessage({ kind: 'info', text: tRef.current('noReply') })
              return
            }
            const failure = new Error(messageText)
            failure.code = code
            throw failure
          }
          const contentType = response.headers.get('content-type') || 'audio/wav'
          if (contentType.toLowerCase().includes('application/json')
            || contentType.toLowerCase().startsWith('text/')) {
            let payload = null
            try {
              payload = await response.json()
            } catch {
              payload = null
            }
            const detail = payload && typeof payload.message === 'string' && payload.message
              ? payload.message
              : `unexpected ${contentType} response`
            throw new Error(detail)
          }
          const audio = await response.arrayBuffer()
          if (activePlayback !== entry || controller.signal.aborted) return
          if (!audio || audio.byteLength === 0) throw new Error('The TTS response contained no audio')
          setPhase('playing')
          await playAudioBytes(audio, contentType, controller, entry)
          if (activePlayback === entry) {
            activePlayback = null
            setPhase('idle')
          }
        } catch (error) {
          if (activePlayback !== entry) return
          activePlayback = null
          if (controller.signal.aborted) {
            setPhase('idle')
            return
          }
          setPhase('idle')
          if (error && typeof error === 'object' && error.code === 'AUDIO_BLOCKED') {
            setMessage({ kind: 'error', text: tRef.current('blocked') })
            return
          }
          const detail = error instanceof Error ? error.message : String(error)
          setMessage({ kind: 'error', text: tRef.current('failed', { message: detail }) })
        }
      }, [sessionId])

      // Auto-speak only when the projection's committed view *changes* to a
      // newer seq. The first defined value establishes the baseline, so
      // loading the page or switching back to an armed session never replays
      // an old reply; the explicit enable click is what speaks the current one.
      React.useEffect(() => {
        if (!reply || typeof reply.seq !== 'number') return
        if (knownSeqRef.current === undefined) {
          knownSeqRef.current = reply.seq
          return
        }
        if (reply.seq === knownSeqRef.current) return
        const previous = knownSeqRef.current
        knownSeqRef.current = reply.seq
        if (reply.seq > previous && enabledRef.current) void speak()
      }, [reply, speak])

      // After submitting a voice message, wait for the agent turn (and its
      // spoken reply, if any) to settle before listening again. The short
      // trailing delay bridges the gap between `running=false` and the TTS
      // request starting. If no turn ever starts, release after a bounded wait.
      React.useEffect(() => {
        if (!hold) return undefined
        if (running) {
          sawRunningRef.current = true
          return undefined
        }
        if (phase !== 'idle') {
          sawRunningRef.current = true
          return undefined
        }
        if (!sawRunningRef.current) {
          const fallback = setTimeout(() => {
            setHold(false)
            holdRef.current = false
          }, 8000)
          return () => clearTimeout(fallback)
        }
        const timer = setTimeout(() => {
          setHold(false)
          holdRef.current = false
        }, 900)
        return () => clearTimeout(timer)
      }, [hold, running, phase])

      // The only place the microphone VAD is enabled: only while hands-free is
      // armed, nothing is being submitted or awaited, the agent is idle, TTS is
      // silent, the tab is visible, and the cell is an ordinary Session.
      React.useEffect(() => {
        const listener = listenerRef.current
        if (!listener || !handsFreeReady) return
        const want = handsFree && handsFreeReady && !pending && !hold && !running && phase === 'idle'
          && !hidden && !subagent && !removed
        listener.setListening(want)
      }, [handsFree, handsFreeReady, pending, hold, running, phase, hidden, subagent, removed])

      // The shipped manual mic expands `conversation.input.activity`, which
      // hides the ordinary toolbar controls (this whole cell). If that happens
      // while hands-free is listening, stop hands-free so the manual recording
      // and the voice loop never race. Observing our own root avoids touching
      // another plugin's DOM.
      React.useEffect(() => {
        if (!handsFree) return undefined
        const element = rootRef.current
        if (!element || typeof ResizeObserver !== 'function') return undefined
        let hadSize = false
        let timer = null
        const observer = new ResizeObserver((entries) => {
          const rect = entries[0] && entries[0].contentRect
          const visible = !!rect && rect.width > 0 && rect.height > 0
          if (visible) {
            hadSize = true
            if (timer !== null) {
              clearTimeout(timer)
              timer = null
            }
            return
          }
          if (!hadSize || timer !== null) return
          timer = setTimeout(() => {
            timer = null
            if (!handsFreeRef.current) return
            stopHandsFree()
            setMessage({ kind: 'info', text: tRef.current('handsfree.stopped') })
          }, 150)
        })
        observer.observe(element)
        return () => {
          observer.disconnect()
          if (timer !== null) clearTimeout(timer)
        }
      }, [handsFree, stopHandsFree])

      // If the cell disappears because the Session was removed or became a
      // subagent chat, the component still has live effects: release the mic
      // instead of merely hiding the controls.
      React.useEffect(() => {
        if (!subagent && !removed) return
        if (handsFreeRef.current) stopHandsFree()
      }, [subagent, removed, stopHandsFree])

      // Keep transients short-lived: errors long enough to read, short hints
      // shorter. A new click clears the message immediately.
      React.useEffect(() => {
        if (!message) return undefined
        const timer = setTimeout(() => {
          setMessage((current) => (current === message ? null : current))
        }, message.kind === 'error' ? 12000 : 4000)
        return () => clearTimeout(timer)
      }, [message])

      /** Toggle the per-session speaker. */
      const toggle = React.useCallback(() => {
        if (handsFreeRef.current) autoEnabledSpeakerRef.current = false
        const next = !enabledRef.current
        setEnabled(next)
        enabledRef.current = next
        writeEnabled(sessionId, next)
        setMessage(null)
        if (next) {
          primeAudio()
          void speak()
        } else {
          stopPlayback(ownerRef.current)
          setPhase('idle')
        }
      }, [sessionId, speak])

      /** Toggle hands-free voice mode for this Session. */
      const toggleHandsFree = React.useCallback(() => {
        setMessage(null)
        if (handsFreeRef.current) stopHandsFree()
        else void startHandsFree()
      }, [startHandsFree, stopHandsFree])

      // The mic activity expands the toolbar on its own; this cell is hidden
      // there by the owner. Embedded subagent chats in the right sidebar do
      // not get a speaker/hands-free cell, so a child Session can never talk
      // over the current ordinary Session.
      if (subagent || removed) return null

      const label = enabled ? t('action.disable') : t('action.enable')
      const hint = enabled
        ? (phase === 'loading' ? t('hint.loading') : phase === 'playing' ? t('hint.playing') : t('hint.enabled'))
        : t('hint.disabled')
      const handsFreeLabel = handsFree ? t('action.handsFree.disable') : t('action.handsFree.enable')
      const handsFreeHint = handsFree ? t('hint.handsFree.enabled') : t('hint.handsFree.disabled')

      let handsFreeStatus = null
      if (handsFree) {
        if (hidden) handsFreeStatus = t('handsfree.hidden')
        else if (pending) handsFreeStatus = t('handsfree.working')
        else if (phase === 'loading') handsFreeStatus = t('handsfree.preparing')
        else if (phase === 'playing') handsFreeStatus = t('handsfree.speaking')
        else if (running) handsFreeStatus = t('handsfree.waiting')
        else if (hold) handsFreeStatus = t('handsfree.finishing')
        else if (!handsFreeReady) handsFreeStatus = t('handsfree.starting')
        else if (micState === 'speech') handsFreeStatus = t('handsfree.hearing')
        else handsFreeStatus = t('handsfree.listening')
      }
      const speakerStatus = !handsFree && enabled && phase !== 'idle'
        ? (phase === 'loading' ? t('handsfree.preparing') : t('handsfree.speaking'))
        : null
      const displayed = message
        || (handsFreeStatus
          ? { kind: 'status', text: handsFreeStatus }
          : (speakerStatus ? { kind: 'status', text: speakerStatus } : null))

      return h('span', {
        ref: rootRef,
        className: 'dsh-tts-speaker',
        'data-enabled': enabled ? 'true' : 'false',
        'data-phase': phase,
        'data-hands-free': handsFree ? 'true' : 'false',
      },
        h('style', null, CSS),
        h('button', {
          type: 'button',
          className: 'dsh-tts-speaker__button dsh-tts-speaker__button--hands-free',
          'data-action': 'hands-free',
          'aria-label': handsFreeLabel,
          'aria-pressed': handsFree,
          'aria-busy': handsFree && (pending || !handsFreeReady) ? true : undefined,
          'data-mic': handsFree ? (micState === 'idle' ? 'paused' : micState) : 'idle',
          title: handsFreeHint,
          onClick: toggleHandsFree,
          onMouseDown: (event) => { event.preventDefault() },
        }, h(HandsFreeGlyph, { active: handsFree })),
        h('button', {
          type: 'button',
          className: 'dsh-tts-speaker__button',
          'data-action': 'speaker',
          'aria-label': label,
          'aria-pressed': enabled,
          'aria-busy': phase === 'loading' ? true : undefined,
          'data-phase': phase,
          title: hint,
          onClick: toggle,
          onMouseDown: (event) => { event.preventDefault() },
        }, h(SpeakerGlyph, { active: enabled || phase === 'playing' })),
        displayed ? h('span', {
          className: 'dsh-tts-speaker__message',
          'data-kind': displayed.kind,
          role: displayed.kind === 'error' ? 'alert' : 'status',
          title: displayed.text,
        }, displayed.text) : null,
      )
    }

    return {
      inject: ['remote', 'slots', 'locale'],
      apply(ctx) {
        ctx.effect(() => ctx.locale.register(NS, { en: EN, zh: ZH }), 'tts-speaker: dictionaries')

        // The speech remote is mounted by the ASR voice-input client bundle.
        // Cache it whenever it becomes available; a missing remote yields a
        // localized "speech recognition is unavailable" error when hands-free
        // starts rather than taking this whole row down.
        let speech = null
        const currentSpeech = () => {
          if (speech && typeof speech.catalog === 'function' && typeof speech.transcribe === 'function') return speech
          // Fallback for the case where the namespace is already attached to
          // the remote service before this plugin's inject callback runs.
          const remote = typeof ctx.get === 'function' ? ctx.get('remote') : undefined
          const candidate = remote && typeof remote === 'object' ? remote.speech : undefined
          if (candidate && typeof candidate.catalog === 'function' && typeof candidate.transcribe === 'function') return candidate
          return null
        }
        ctx.inject(['remote.speech'], (scope) => {
          speech = scope.remote?.speech ?? null
          scope.effect(() => () => { speech = null }, 'tts-speaker: speech remote presence')
        })

        const actions = {
          loadVoiceConfig: async () => {
            try {
              const response = await fetch(VOICE_CONFIG_ENDPOINT, {
                credentials: 'same-origin',
                cache: 'no-store',
                headers: { accept: 'application/json' },
              })
              if (!response.ok) return { vad: { ...DEFAULT_VAD } }
              const body = await response.json()
              return body && typeof body === 'object' ? body : { vad: { ...DEFAULT_VAD } }
            } catch {
              return { vad: { ...DEFAULT_VAD } }
            }
          },
          classifyIntent: async (transcript, signal) => {
            const response = await fetch(INTENT_ENDPOINT, {
              method: 'POST',
              credentials: 'same-origin',
              cache: 'no-store',
              headers: { 'content-type': 'application/json', accept: 'application/json' },
              body: JSON.stringify({ transcript }),
              signal,
            })
            if (!response.ok) throw new Error(`intent gate answered HTTP ${response.status}`)
            const body = await response.json()
            const action = body && typeof body === 'object' ? body.action : null
            return action === 'stop' || action === 'continue' ? action : null
          },
          getSpeechCatalog: async () => {
            const remote = currentSpeech()
            if (!remote) throw speechError('ASR_UNAVAILABLE')
            const result = await remote.catalog()
            // Generated Remote methods return RemoteResult<T>; accept a bare
            // catalog too for compatibility with a direct/mocked remote.
            if (result && typeof result === 'object' && result.ok === true) return result.value
            if (result && typeof result === 'object' && result.ok === false) {
              const detail = result.error && typeof result.error.message === 'string' ? result.error.message : ''
              throw speechError('ASR_UNAVAILABLE', detail || undefined)
            }
            return result
          },
          transcribe: async (request, signal) => {
            const remote = currentSpeech()
            if (!remote) throw speechError('ASR_UNAVAILABLE')
            return await remote.transcribe(request, signal)
          },
        }

        ctx.slots.inject('conversation.input.right', () => ctx.slots.register({
          name: 'conversation.input.right',
          id: 'tts-speaker',
          order: 100,
          locale: NS,
          inject: () => actions,
        }, SpeakerButton))
      },
      __test: {
        VoiceActivity,
        HandsFreeCapture,
        encodeWav,
        downsampleTo16k,
        looksLikeStop,
        rmsOf,
        assertSpeechReady,
        composerHasDraft,
      },
    }
  },
})
