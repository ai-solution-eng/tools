// Offline check of the browser half: loads client.js the way the Harness
// module loader does, runs apply() against a stub context, renders the voice
// controls with stub slot props/hooks, and exercises the pure VAD and WAV
// helpers. No network, no running Harness, no DOM or microphone.
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const here = path.dirname(fileURLToPath(import.meta.url))
const source = fs.readFileSync(path.join(here, '..', 'client.js'), 'utf8')

// --- React stub: descriptors plus just enough hook behavior for render. -----
const React = {
  Fragment: Symbol('Fragment'),
  createElement(type, props, ...children) {
    return {
      type,
      props: props || {},
      children: children.flat(Infinity).filter((c) => c !== null && c !== undefined && c !== false),
    }
  },
  useState(initial) {
    return [typeof initial === 'function' ? initial() : initial, () => {}]
  },
  useRef(initial) {
    return { current: initial }
  },
  useEffect() {},
  useCallback(fn) {
    return fn
  },
  useMemo(fn) {
    return fn()
  },
}

// --- Minimal localStorage so the per-session enabled flag can be tested. ----
const storage = new Map()
const localStorage = {
  getItem: (key) => (storage.has(key) ? storage.get(key) : null),
  setItem: (key, value) => { storage.set(key, String(value)) },
  removeItem: (key) => { storage.delete(key) },
}

// --- window.__ModuleLoader__ stub ------------------------------------------
let loaded = null
const window = {
  __ModuleLoader__: { load(def) { loaded = def } },
  localStorage,
}
new Function('window', source)(window)

const checks = []
const check = (name, condition) => {
  try {
    checks.push({ name, ok: typeof condition === 'function' ? condition() === true : condition === true })
  } catch (error) {
    checks.push({ name, ok: false, error })
  }
}

check('module registered', !!loaded)
check('module id is the package name', loaded?.id === '@local/dsh-tts-speaker')

const plugin = loaded.factory((name) => {
  if (name === 'react') return React
  throw new Error(`unexpected require: ${name}`)
})
check('factory returns inject + apply', Array.isArray(plugin.inject) && typeof plugin.apply === 'function')
check('injects remote, slots and locale',
  plugin.inject.includes('remote') && plugin.inject.includes('slots') && plugin.inject.includes('locale'))

// --- stub ctx --------------------------------------------------------------
const registrations = []
const dictionaries = []
const slotInjections = []
const serviceInjections = []
const effects = []
const fakeSpeech = {
  // Mirrors the generated Remote: methods resolve to RemoteResult<T>.
  catalog: async () => ({
    ok: true,
    value: {
      selection: { providerId: 'asr-endpoint', language: 'en' },
      providers: [{ id: 'asr-endpoint', preparation: { phase: 'ready' } }],
      maxDurationSeconds: 60,
      maxAudioBytes: 16000000,
    },
  }),
  transcribe: async () => ({ ok: true, value: { text: 'hello' } }),
}
const ctx = {
  effect(fn, label) { effects.push(label); return fn() },
  locale: { register(ns, dict) { dictionaries.push({ ns, dict }); return () => {} } },
  inject(deps, callback) {
    serviceInjections.push(deps)
    if (deps.includes('remote.speech')) {
      callback({
        remote: { speech: fakeSpeech },
        effect(fn) { return fn() },
      })
    }
  },
  slots: {
    inject(slot, fn) { slotInjections.push(slot); fn(); return () => {} },
    register(options, component) { registrations.push({ options, component }); return () => {} },
  },
}

plugin.apply(ctx)

check('registers one dictionary', dictionaries.length === 1)
check('dictionary namespace is tts-speaker', dictionaries[0]?.ns === 'tts-speaker')
check('dictionary has en and zh', !!dictionaries[0]?.dict?.en && !!dictionaries[0]?.dict?.zh)
check('dictionary has speaker and hands-free strings',
  !!dictionaries[0]?.dict?.en?.['action.enable']
  && !!dictionaries[0]?.dict?.en?.['action.disable']
  && !!dictionaries[0]?.dict?.en?.['action.handsFree.enable']
  && !!dictionaries[0]?.dict?.en?.['action.handsFree.disable']
  && !!dictionaries[0]?.dict?.en?.['handsfree.stopped']
  && !!dictionaries[0]?.dict?.zh?.['action.handsFree.enable'])
check('registers exactly one slot cell', registrations.length === 1)
check('injects into conversation.input.right', slotInjections[0] === 'conversation.input.right')
check('does not touch the single activity/mic slot', !slotInjections.includes('conversation.input.activity'))
check('subscribes to the speech remote when it becomes available', serviceInjections.some((deps) => deps.includes('remote.speech')))

const reg = registrations[0]
check('registers into conversation.input.right', reg?.options?.name === 'conversation.input.right')
check('cell id is tts-speaker', reg?.options?.id === 'tts-speaker')
check('cell order is 100', reg?.options?.order === 100)
check('cell carries the locale namespace', reg?.options?.locale === 'tts-speaker')
check('cell injects its actions', typeof reg?.options?.inject === 'function')
const actions = reg?.options?.inject?.() || {}
check('actions expose the speech catalog and transcribe', typeof actions.getSpeechCatalog === 'function' && typeof actions.transcribe === 'function')
check('actions expose the intent gate and voice config', typeof actions.classifyIntent === 'function' && typeof actions.loadVoiceConfig === 'function')
check('speech catalog action reaches the mounted remote', (await actions.getSpeechCatalog())?.selection?.providerId === 'asr-endpoint')

// --- render helpers --------------------------------------------------------
const t = (key, values) => {
  const template = dictionaries[0].dict.en[key] ?? key
  if (!values) return template
  return Object.entries(values).reduce((text, [name, value]) => text.replaceAll(`{${name}}`, String(value)), template)
}
const makeSessionHook = (snapshot = { subagent: null, removed: false, running: false }) => (selector) => selector(snapshot)
const makeProjectionHook = (value = { reply: 'Hello **world**', turn: 1, seq: 3 }) => (key) => (key === 'ttsReply' ? value : undefined)
const inputActions = { setDraft() {}, submit() {} }

const emptyInput = { draft: '', attachmentIds: [], occurrences: [], phase: 'plain' }
const makeInputHook = (state = emptyInput) => (selector) => selector(state)

function render({ sessionId = 'session-1', snapshot, projection, withT = true, input = emptyInput } = {}) {
  const props = {
    sessionId,
    useSession: makeSessionHook(snapshot),
    useProjection: makeProjectionHook(projection),
    useInput: makeInputHook(input),
    inputActions,
    ...actions,
    ...(withT ? { t } : {}),
  }
  return reg.component(props)
}
function buttonsOf(tree) {
  return tree.children.filter((child) => child?.type === 'button')
}
function buttonOf(tree, action) {
  return buttonsOf(tree).find((button) => button.props['data-action'] === action)
}
function messageOf(tree) {
  return tree.children.find((child) => child?.type === 'span' && child.props?.className === 'dsh-tts-speaker__message')
}

// --- render, disabled (fresh localStorage) ---------------------------------
storage.clear()
const off = render()
check('renders a root span', off?.type === 'span' && off.props.className === 'dsh-tts-speaker')
check('root reports disabled, idle, hands-free off',
  off.props['data-enabled'] === 'false' && off.props['data-phase'] === 'idle' && off.props['data-hands-free'] === 'false')
check('renders two buttons: hands-free and speaker', buttonsOf(off).length === 2)
const offHandsFree = buttonOf(off, 'hands-free')
const offSpeaker = buttonOf(off, 'speaker')
check('hands-free button is an unpressed toggle', offHandsFree?.props['aria-pressed'] === false)
check('hands-free button is labelled for starting', offHandsFree?.props['aria-label'] === 'Start hands-free voice')
check('hands-free button has the hands-free hint', offHandsFree?.props.title === dictionaries[0].dict.en['hint.handsFree.disabled'])
check('hands-free button uses type=button', offHandsFree?.props.type === 'button')
check('hands-free button explains it is idle', offHandsFree?.props['data-mic'] === 'idle')
check('speaker button is an unpressed toggle', offSpeaker?.props['aria-pressed'] === false)
check('speaker button carries the phase for its playing/loading styling', offSpeaker?.props['data-phase'] === 'idle')
check('speaker button says "Read latest assistant reply aloud"', offSpeaker?.props['aria-label'] === 'Read latest assistant reply aloud')
check('speaker button has the enable hint as title', offSpeaker?.props.title === dictionaries[0].dict.en['hint.disabled'])
check('speaker button uses type=button', offSpeaker?.props.type === 'button')
check('both buttons prevent editor blur on mousedown',
  typeof offHandsFree?.props.onMouseDown === 'function' && typeof offSpeaker?.props.onMouseDown === 'function')
check('both buttons have click handlers',
  typeof offHandsFree?.props.onClick === 'function' && typeof offSpeaker?.props.onClick === 'function')
check('no status message is rendered when idle', messageOf(off) === undefined)

const handsFreeGlyph = offHandsFree.children[0]?.type({ active: false })
check('hands-free glyph renders an svg', handsFreeGlyph?.type === 'svg')
check('hands-free glyph is aria-hidden', handsFreeGlyph.props['aria-hidden'] === true)
check('hands-free glyph shows a headset (two earcups)',
  handsFreeGlyph.children.filter((node) => node?.type === 'rect').length === 2)
check('hands-free glyph adds a mic dot when active',
  offHandsFree.children[0].type({ active: true }).children.some((node) => node?.type === 'circle'))

const glyph = offSpeaker.children[0]?.type({ active: false })
check('speaker glyph renders an svg', glyph?.type === 'svg')
check('speaker glyph has two sound arcs', glyph.children.filter((node) => node?.type === 'path').length === 3)
check('speaker glyph is aria-hidden', glyph.props['aria-hidden'] === true)

const styleNode = off.children.find((child) => child?.type === 'style')
const css = styleNode?.children[0] || ''
check('styles are emitted inside the component', typeof css === 'string' && css.length > 100)
check('styles use host theme tokens', css.includes('var(--dsw-alias-') && css.includes('var(--dsw-radius-sm'))
check('styles contain no literal hex colors', !/#[0-9a-f]{3,8}/i.test(css))
check('styles use the error token for error messages', css.includes('--dsw-alias-state-error-primary'))
check('styles respect reduced motion', css.includes('prefers-reduced-motion'))
check('styles include the hearing animation', css.includes('dsh-tts-speaker__button[data-mic="speech"]'))

// --- render, enabled from localStorage -------------------------------------
storage.set('dsh.tts-speaker.enabled', JSON.stringify({ 'session-1': true }))
const on = render()
check('root reports enabled', on.props['data-enabled'] === 'true')
const onSpeaker = buttonOf(on, 'speaker')
check('enabled speaker button is pressed', onSpeaker.props['aria-pressed'] === true)
check('enabled speaker button says "Stop reading aloud"', onSpeaker.props['aria-label'] === 'Stop reading aloud')
check('enabled speaker button has the enabled hint', onSpeaker.props.title === dictionaries[0].dict.en['hint.enabled'])
storage.clear()

// --- render with an active phase -------------------------------------------
const loading = render({ projection: { reply: 'hi', turn: 1, seq: 4 } })
check('initial render does not auto-speak or enter loading', loading.props['data-phase'] === 'idle')
check('projection does not render the reply text in the toolbar', messageOf(loading) === undefined)

// --- render, subagent chat (right sidebar) ---------------------------------
const subagent = render({ snapshot: { subagent: { address: { mode: 'continuable' } }, removed: false, running: false } })
check('no buttons for an embedded subagent session', subagent === null)

// --- render, removed session -----------------------------------------------
const removed = render({ snapshot: { subagent: null, removed: true, running: false } })
check('no buttons for a removed session', removed === null)

// --- missing t (defensive) -------------------------------------------------
const noT = render({ withT: false })
check('renders without a t function', !!noT && buttonsOf(noT).length === 2)
check('missing t falls back to the key', buttonOf(noT, 'speaker').props['aria-label'] === 'action.enable')
check('missing t falls back for hands-free', buttonOf(noT, 'hands-free').props['aria-label'] === 'action.handsFree.enable')

// --- pure VAD and WAV helpers ---------------------------------------------
const { VoiceActivity, encodeWav, downsampleTo16k, looksLikeStop, rmsOf, assertSpeechReady, composerHasDraft } = plugin.__test
const block = (amplitude, count = 160, sampleRate = 16000) => {
  const samples = new Float32Array(count)
  for (let i = 0; i < count; i += 1) {
    samples[i] = amplitude * Math.sin((2 * Math.PI * 440 * i) / sampleRate)
  }
  return samples
}
const silent = (count = 160) => new Float32Array(count)
const feed = (vad, blocks, sampleRate = 16000) => {
  let result = null
  for (const samples of blocks) {
    const next = vad.push(samples, sampleRate)
    if (next) result = next
  }
  return result
}

check('rmsOf is zero for silence and positive for a tone', rmsOf(silent(160)) === 0 && rmsOf(block(0.2)) > 0.1)

check('VAD waits for speech and returns one utterance after trailing silence', () => {
  const vad = new VoiceActivity({ threshold: 0.01, silenceMs: 300, minSpeechMs: 100, preRollMs: 200, maxUtteranceMs: 5000 })
  const first = feed(vad, [silent(), silent(), silent(), block(0.2), block(0.2)])
  check('no utterance before speech ends', first === null && vad.inSpeech === true)
  const result = feed(vad, [...Array(10).fill(block(0.2)), ...Array(30).fill(silent())])
  check('utterance completes after the silence window', result !== null)
  check('utterance retains the pre-roll before speech', result?.samples.length === 45 * 160)
  check('VAD resets after the utterance', vad.inSpeech === false)
  return result !== null && result.samples.length === 45 * 160
})

check('VAD rejects a short click below minSpeechMs', () => {
  const vad = new VoiceActivity({ threshold: 0.01, silenceMs: 100, minSpeechMs: 200, preRollMs: 0, maxUtteranceMs: 5000 })
  const result = feed(vad, [block(0.2), ...Array(20).fill(silent())])
  return result === null && vad.inSpeech === false
})

check('VAD caps an utterance at maxUtteranceMs', () => {
  const vad = new VoiceActivity({ threshold: 0.01, silenceMs: 1000, minSpeechMs: 100, preRollMs: 0, maxUtteranceMs: 500 })
  const result = feed(vad, Array(80).fill(block(0.2)))
  return result !== null && Math.abs(result.durationMs - 500) < 1
})

check('VAD never triggers on constant background below threshold', () => {
  const vad = new VoiceActivity({ threshold: 0.05, silenceMs: 100, minSpeechMs: 100, preRollMs: 0, maxUtteranceMs: 5000 })
  const result = feed(vad, Array(50).fill(block(0.01)))
  return result === null && vad.inSpeech === false
})

check('downsampleTo16k produces the expected 16 kHz length', () => {
  const native = new Float32Array(48000)
  for (let i = 0; i < native.length; i += 1) native[i] = Math.sin((2 * Math.PI * 220 * i) / 48000)
  const out = downsampleTo16k(native, 48000)
  return out.length === 16000 && rmsOf(out) > 0.1
})

check('encodeWav writes a canonical 16 kHz mono PCM16 WAV header', () => {
  const wav = encodeWav(new Float32Array([0, 0.5, -0.5]))
  const view = new DataView(wav.buffer)
  const ascii = (start, length) => String.fromCharCode(...wav.subarray(start, start + length))
  check('RIFF/WAVE magic', ascii(0, 4) === 'RIFF' && ascii(8, 4) === 'WAVE' && ascii(12, 4) === 'fmt ')
  check('PCM mono 16 kHz 16-bit format', view.getUint16(20, true) === 1 && view.getUint16(22, true) === 1
    && view.getUint32(24, true) === 16000 && view.getUint16(34, true) === 16)
  check('sample payload length', wav.length === 44 + 6 && view.getUint32(40, true) === 6)
  check('PCM samples are signed little-endian', view.getInt16(44, true) === 0 && view.getInt16(46, true) === 16384)
  return ascii(0, 4) === 'RIFF' && wav.length === 50 && view.getInt16(46, true) === 16384
})

check('looksLikeStop catches clear commands but not unrelated requests', () => {
  const stops = ['stop listening', 'turn off hands-free mode', "that's all for now, thanks", "I'm done talking"]
  const continues = ['what is the weather', 'please stop the timer', 'stop the download', 'that is all the information I have, now write the report']
  return stops.every((text) => looksLikeStop(text) === true) && continues.every((text) => looksLikeStop(text) === false)
})

check('assertSpeechReady accepts ready, standby and waking providers', () => {
  const catalog = {
    selection: { providerId: 'asr-endpoint', language: 'en' },
    providers: [{ id: 'asr-endpoint', preparation: { phase: 'ready' } }],
  }
  const standby = {
    selection: { providerId: 'sensevoice', language: 'en' },
    providers: [{ id: 'sensevoice', preparation: { phase: 'standby' } }],
  }
  const waking = {
    selection: { providerId: 'sensevoice', language: 'en' },
    providers: [{ id: 'sensevoice', preparation: { phase: 'waking' } }],
  }
  return assertSpeechReady(catalog) === catalog && assertSpeechReady(standby) === standby && assertSpeechReady(waking) === waking
})

check('assertSpeechReady rejects a missing provider with ASR_UNAVAILABLE', () => {
  try {
    assertSpeechReady({ selection: { providerId: 'missing' }, providers: [] })
    return false
  } catch (error) {
    return error?.code === 'ASR_UNAVAILABLE'
  }
})

check('assertSpeechReady rejects an unready provider with ASR_NOT_READY', () => {
  try {
    assertSpeechReady({
      selection: { providerId: 'sensevoice' },
      providers: [{ id: 'sensevoice', preparation: { phase: 'downloading' } }],
    })
    return false
  } catch (error) {
    return error?.code === 'ASR_NOT_READY'
  }
})

check('composerHasDraft refuses typed text, attachments, chips and locked phases', () => {
  const clean = { draft: '', attachmentIds: [], occurrences: [], phase: 'plain' }
  return composerHasDraft(clean) === false
    && composerHasDraft({ ...clean, draft: 'hello' }) === true
    && composerHasDraft({ ...clean, attachmentIds: ['a'] }) === true
    && composerHasDraft({ ...clean, occurrences: [{}] }) === true
    && composerHasDraft({ ...clean, phase: 'sending' }) === true
    && composerHasDraft(null) === false
})

// --- report ----------------------------------------------------------------
// Nested `check` calls inside the VAD/WAV blocks are recorded too; flatten
// the boolean results so the summary reports every assertion.
let failed = 0
for (const { name, ok } of checks) {
  if (!ok) failed += 1
  console.log(`  ${ok ? 'PASS' : 'FAIL'}  ${name}`)
}
console.log(failed === 0 ? `\nall ${checks.length} checks passed` : `\n${failed} of ${checks.length} FAILED`)
process.exit(failed === 0 ? 0 : 1)
