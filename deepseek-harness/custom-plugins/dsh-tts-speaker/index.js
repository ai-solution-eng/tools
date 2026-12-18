/**
 * TTS speaker — Host half.
 *
 * Two coordinated pieces of Host state:
 *
 * 1. A `ttsReply` session projection that folds the session log into the
 *    latest final assistant reply. It commits at `turn/end` only when the turn
 *    ended `completed` and the assistant message was not interrupted, so a
 *    failed or cancelled turn never gets read aloud. The wire view carries
 *    `{ reply, turn, seq }`; the full reply lives in the projection state and
 *    the Host route reads it from the projection handle, so the browser never
 *    has to replay the session log itself.
 *
 * 2. An authenticated `POST /api/tts-speaker/speak` route. It takes
 *    `{ sessionId }`, reads that live session's latest commit from the
 *    projection, turns the Markdown reply into speech-friendly text, posts it
 *    to the configured OpenAI-compatible `/v1/audio/speech` endpoint, and
 *    returns the upstream audio bytes to the browser. The API key stays on
 *    the Host and is read from the configured environment variable at request
 *    time, never from the browser.
 *
 * The browser half (`./client.js`) owns the little speaker button, the
 * per-session enabled flag, and audio playback. It never sees the TTS
 * credential.
 *
 * Nothing here imports a `@deepseek-ai/*` package. A `link:`-ed third-party
 * package resolves only its own `node_modules`, where no DSH tree exists, so
 * the module uses Node builtins and globals (`fetch`, `URL`, `AbortSignal`,
 * `Response`) and applies its own config defaults — hence no `Config` export.
 *
 * @module
 */

/* ------------------------------------------------------------------ *
 * Accepted settings
 * ------------------------------------------------------------------ */

/** Longest delay `AbortSignal.timeout` accepts. */
const MAX_TIMER_DELAY_MS = 2147483647

/** Longest upstream error body excerpt quoted back in a message. */
const BODY_SNIPPET_LIMIT = 512

/** Longest upstream error body read before truncating. */
const ERROR_BODY_READ_LIMIT = 4096

/** Replacement used for every credential in an error message. */
const REDACTED = '[redacted]'

/** Authenticated routes the browser half calls. Must stay in sync with client.js. */
export const ROUTE_PATH = '/api/tts-speaker/speak'
export const INTENT_PATH = '/api/tts-speaker/intent'
export const VOICE_CONFIG_PATH = '/api/tts-speaker/voice-config'

/** Projection key registered on `ctx.sessionProjections`. */
export const PROJECTION_KEY = 'ttsReply'

/** Default prompt for the hands-free stop-intent gate. */
const INTENT_SYSTEM_PROMPT = [
  'You are the intent gate for a hands-free voice assistant. The user just spoke a transcript.',
  'Decide whether the user is asking to STOP or DISABLE hands-free listening.',
  'Reply with strict JSON only: {"action":"stop"} or {"action":"continue"}.',
  'Choose "stop" when the user asks to stop listening, turn off or disable hands-free / voice mode, says they are done, or says that is all for now.',
  'Choose "continue" for an ordinary message, including one that asks to stop something else (for example a timer, a task, or a download).',
  'Examples: "stop listening" -> {"action":"stop"}; "that is all for now, thanks" -> {"action":"stop"}; "you can stop listening, I am done" -> {"action":"stop"}; "what is the weather" -> {"action":"continue"}; "please stop the timer" -> {"action":"continue"}.',
  'If ambiguous, choose "continue". Return only the JSON object, with no explanation.',
].join(' ')

/** Conservative phrase fallback used only when the LLM gate is unavailable or unreadable. */
const STOP_INTENT_PATTERNS = [
  /\b(?:stop|quit|end|exit|disable|turn off|switch off)\s+(?:the\s+)?(?:listening|hands[-\s]?free|voice mode|voice interaction)\b/i,
  /\b(?:stop|quit|end|exit)\s+listening(?:\s+now)?\b/i,
  /\bhands[-\s]?free\s+(?:off|disabled|stop)\b/i,
  /\b(?:that'?s|that is)\s+all(?:\s+for\s+now)?(?:\s*,?\s*(?:thanks|thank you|ok|okay))?\s*[.!?]*$/i,
  /\b(?:i'?m|i am)\s+done(?:\s+(?:talking|for now))?(?:\s*,?\s*(?:thanks|thank you))?\s*[.!?]*$/i,
  /\byou\s+can\s+stop(?:\s+listening)?\s+now\b/i,
]

/** Accepted settings and their defaults. */
const DEFAULT_SETTINGS = {
  /** Absolute http(s) URL of an OpenAI-compatible speech endpoint. */
  endpoint: 'http://fish-s2-pro.project-user-andrew-bydlon.svc.cluster.local/v1/audio/speech',
  /** Model field sent to the speech endpoint (gateway alias or served model). */
  model: 'fishaudio/s2-pro',
  /** Voice id sent to the speech endpoint; required at request time. */
  voice: 'fran-english',
  /** Language hint sent as `language`; empty omits it. */
  language: 'en',
  /** Literal key; discouraged in favour of `apiKeyEnv`. */
  apiKey: '',
  /** Environment variable read at request time; wins over `apiKey`. */
  apiKeyEnv: 'FISH_API_KEY',
  /** Request header carrying the key. */
  authHeader: 'Authorization',
  /** Prefix placed before the key; the trailing space is deliberate. */
  authScheme: 'Bearer ',
  /** Extra headers sent upstream. */
  headers: {},
  /** Extra JSON fields merged into the speech request body. */
  extraFields: {},
  /** Optional `response_format` value; empty omits it. */
  responseFormat: '',
  /** Optional `speed` value; omitted when unset. */
  speed: null,
  /** Speak at most this many characters; 0 means no cap. */
  maxSpeakChars: 6000,
  /** Strip common Markdown syntax before speaking; false sends the reply raw. */
  cleanMarkdown: true,
  /** Per-request deadline in milliseconds. */
  requestTimeoutMs: 120000,
  /** Largest audio response buffered from upstream. */
  maxResponseBytes: 32 * 1024 * 1024,

  /** Hands-free browser VAD: RMS amplitude that counts as speech. */
  vadThreshold: 0.012,
  /** Hands-free browser VAD: trailing silence that ends an utterance. */
  vadSilenceMs: 1400,
  /** Hands-free browser VAD: minimum voiced audio for a real utterance. */
  vadMinSpeechMs: 350,
  /** Hands-free browser VAD: audio retained before speech onset. */
  vadPreRollMs: 300,
  /** Hands-free browser VAD: hard cap on one utterance. */
  vadMaxUtteranceMs: 30000,

  /** Whether the LLM stop-intent gate runs before submitting a transcript. */
  intentEnabled: true,
  /** OpenAI-compatible chat-completions endpoint for the intent gate. */
  intentEndpoint: 'http://pcai-llm-gateway-service.pcai-llm.svc.cluster.local:9200/v1/chat/completions',
  /** Model used for the intent gate. */
  intentModel: 'Qwen4-35B-A3B',
  /** Environment variable read at request time for the intent gateway. */
  intentApiKeyEnv: 'PCAI_LLM_KEY',
  /** Literal intent key; discouraged in favour of `intentApiKeyEnv`. */
  intentApiKey: '',
  /** Per-request deadline for the intent gate. */
  intentTimeoutMs: 8000,
}

/** Numeric bounds applied to configured settings. */
const BOUNDS = {
  maxSpeakChars: [0, 200000],
  requestTimeoutMs: [1, MAX_TIMER_DELAY_MS],
  maxResponseBytes: [1024, 128 * 1024 * 1024],
  vadThreshold: [0.001, 0.5],
  vadSilenceMs: [300, 10000],
  vadMinSpeechMs: [50, 5000],
  vadPreRollMs: [0, 2000],
  vadMaxUtteranceMs: [1000, 120000],
  intentTimeoutMs: [500, 120000],
}

/* ------------------------------------------------------------------ *
 * Errors
 * ------------------------------------------------------------------ */

/**
 * Build an Error carrying a stable machine-readable code.
 * @param {string} code - `TTS_*` code used in logs, tests, and route errors.
 * @param {string} message - human-readable, credential-free message.
 * @param {unknown} [cause] - underlying failure, kept off the message.
 * @returns {Error & { code: string }} the error.
 */
function ttsError(code, message, cause) {
  const error = new Error(message, cause === undefined ? undefined : { cause })
  error.code = code
  return error
}

/* ------------------------------------------------------------------ *
 * Settings resolution
 * ------------------------------------------------------------------ */

/**
 * Coerce a configured value to a trimmed non-empty string.
 * @param {unknown} value - raw config value.
 * @param {string} fallback - value used when absent or blank.
 * @returns {string} the string.
 */
function stringOf(value, fallback) {
  return typeof value === 'string' && value.trim() ? value.trim() : fallback
}

/**
 * Clamp a configured number into its accepted range.
 * @param {unknown} value - raw config value.
 * @param {number} fallback - value used when absent or not finite.
 * @param {[number, number]} bounds - inclusive range.
 * @returns {number} the integer setting.
 */
function integerOf(value, fallback, bounds) {
  if (typeof value !== 'number' || !Number.isFinite(value)) return fallback
  return Math.min(bounds[1], Math.max(bounds[0], Math.floor(value)))
}

/**
 * Clamp a configured finite number into its accepted range.
 * @param {unknown} value - raw config value.
 * @param {number} fallback - value used when absent or not finite.
 * @param {[number, number]} bounds - inclusive range.
 * @returns {number} the numeric setting.
 */
function numberOf(value, fallback, bounds) {
  if (typeof value !== 'number' || !Number.isFinite(value)) return fallback
  return Math.min(bounds[1], Math.max(bounds[0], value))
}

/** Header names must be HTTP tokens; anything else would inject a header line. */
const HEADER_NAME = /^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$/

/**
 * Normalize a header map, rejecting values that cannot be sent.
 * @param {unknown} value - raw header config.
 * @returns {Record<string, string>} header map.
 * @throws when a name is not an HTTP token or a value is not a single-line string.
 */
function headersOf(value) {
  if (value === undefined || value === null) return {}
  if (typeof value !== 'object' || Array.isArray(value)) {
    throw ttsError('TTS_INVALID_HEADERS', 'tts-speaker: `headers` must be a mapping of header names to values')
  }
  const headers = {}
  for (const [name, raw] of Object.entries(value)) {
    if (!HEADER_NAME.test(name)) {
      throw ttsError('TTS_INVALID_HEADERS', `tts-speaker: ${JSON.stringify(name)} is not a valid HTTP header name`)
    }
    if (typeof raw !== 'string' && typeof raw !== 'number' && typeof raw !== 'boolean') {
      throw ttsError('TTS_INVALID_HEADERS', `tts-speaker: header ${JSON.stringify(name)} must be a string`)
    }
    const text = String(raw)
    if (/[\r\n]/.test(text)) {
      throw ttsError('TTS_INVALID_HEADERS', `tts-speaker: header ${JSON.stringify(name)} must not contain a line break`)
    }
    headers[name] = text
  }
  return headers
}

/**
 * Normalize the optional extra JSON body fields.
 * @param {unknown} value - raw `extraFields` config value.
 * @returns {Record<string, unknown>} extra fields.
 * @throws when the value is not a plain mapping.
 */
function fieldsOf(value) {
  if (value === undefined || value === null) return {}
  if (typeof value !== 'object' || Array.isArray(value)) {
    throw ttsError('TTS_INVALID_FIELDS', 'tts-speaker: `extraFields` must be a mapping of JSON field names to values')
  }
  return { ...value }
}

/**
 * Normalize a raw Loader config into accepted settings, validating the parts
 * that cannot be repaired. Called from `apply()`, so a bad row fails at
 * activation with a message naming the offending key.
 * @param {unknown} config - row config.
 * @returns {typeof DEFAULT_SETTINGS & { host: string, headers: Record<string, string>, extraFields: Record<string, unknown> }} resolved settings.
 * @throws when `endpoint` is missing, relative, non-http(s), or carries credentials;
 *   when `headers`, `extraFields`, or `authHeader` are malformed.
 */
export function resolveSettings(config) {
  const raw = config && typeof config === 'object' ? config : {}

  const endpointRaw = raw.endpoint === undefined
    ? DEFAULT_SETTINGS.endpoint
    : typeof raw.endpoint === 'string'
      ? raw.endpoint.trim()
      : ''
  if (!endpointRaw) {
    throw ttsError('TTS_INVALID_ENDPOINT', 'tts-speaker: `endpoint` is required and must be an absolute http(s) URL')
  }
  let url
  try {
    url = new URL(endpointRaw)
  } catch {
    throw ttsError('TTS_INVALID_ENDPOINT', `tts-speaker: \`endpoint\` is not a valid absolute URL: ${JSON.stringify(endpointRaw)}`)
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') {
    throw ttsError('TTS_INVALID_ENDPOINT', `tts-speaker: \`endpoint\` must use http or https, not ${url.protocol}`)
  }
  if (url.username || url.password) {
    throw ttsError(
      'TTS_INVALID_ENDPOINT',
      'tts-speaker: `endpoint` must not embed credentials (Node fetch rejects them anyway); set `apiKeyEnv` instead',
    )
  }

  const headers = headersOf(raw.headers)
  const extraFields = fieldsOf(raw.extraFields)
  const authHeader = stringOf(raw.authHeader, DEFAULT_SETTINGS.authHeader)
  if (!HEADER_NAME.test(authHeader)) {
    throw ttsError('TTS_INVALID_HEADERS', `tts-speaker: \`authHeader\` is not a valid HTTP header name: ${JSON.stringify(raw.authHeader)}`)
  }
  const model = raw.model === undefined
    ? DEFAULT_SETTINGS.model
    : typeof raw.model === 'string'
      ? raw.model.trim()
      : ''
  const speed = typeof raw.speed === 'number' && Number.isFinite(raw.speed) && raw.speed > 0
    ? raw.speed
    : null

  const intentEndpointRaw = raw.intentEndpoint === undefined
    ? DEFAULT_SETTINGS.intentEndpoint
    : typeof raw.intentEndpoint === 'string'
      ? raw.intentEndpoint.trim()
      : ''
  if (intentEndpointRaw) {
    let intentUrl
    try {
      intentUrl = new URL(intentEndpointRaw)
    } catch {
      throw ttsError(
        'TTS_INVALID_ENDPOINT',
        `tts-speaker: \`intentEndpoint\` is not a valid absolute URL: ${JSON.stringify(intentEndpointRaw)}`,
      )
    }
    if (intentUrl.protocol !== 'http:' && intentUrl.protocol !== 'https:') {
      throw ttsError('TTS_INVALID_ENDPOINT', `tts-speaker: \`intentEndpoint\` must use http or https, not ${intentUrl.protocol}`)
    }
    if (intentUrl.username || intentUrl.password) {
      throw ttsError(
        'TTS_INVALID_ENDPOINT',
        'tts-speaker: `intentEndpoint` must not embed credentials; set `intentApiKeyEnv` instead',
      )
    }
  }

  return {
    endpoint: endpointRaw,
    host: url.host,
    model,
    voice: raw.voice === undefined
      ? DEFAULT_SETTINGS.voice
      : typeof raw.voice === 'string'
        ? raw.voice.trim()
        : '',
    language: typeof raw.language === 'string' ? raw.language.trim() : DEFAULT_SETTINGS.language,
    apiKey: stringOf(raw.apiKey, DEFAULT_SETTINGS.apiKey),
    apiKeyEnv: raw.apiKeyEnv === undefined
      ? DEFAULT_SETTINGS.apiKeyEnv
      : typeof raw.apiKeyEnv === 'string'
        ? raw.apiKeyEnv.trim()
        : '',
    authHeader,
    // Not trimmed: the trailing space in `Bearer ` is part of the header value.
    authScheme: typeof raw.authScheme === 'string' ? raw.authScheme : DEFAULT_SETTINGS.authScheme,
    headers,
    extraFields,
    responseFormat: typeof raw.responseFormat === 'string' ? raw.responseFormat.trim() : DEFAULT_SETTINGS.responseFormat,
    speed,
    maxSpeakChars: integerOf(raw.maxSpeakChars, DEFAULT_SETTINGS.maxSpeakChars, BOUNDS.maxSpeakChars),
    cleanMarkdown: raw.cleanMarkdown !== false,
    requestTimeoutMs: integerOf(raw.requestTimeoutMs, DEFAULT_SETTINGS.requestTimeoutMs, BOUNDS.requestTimeoutMs),
    maxResponseBytes: integerOf(raw.maxResponseBytes, DEFAULT_SETTINGS.maxResponseBytes, BOUNDS.maxResponseBytes),

    vadThreshold: numberOf(raw.vadThreshold, DEFAULT_SETTINGS.vadThreshold, BOUNDS.vadThreshold),
    vadSilenceMs: integerOf(raw.vadSilenceMs, DEFAULT_SETTINGS.vadSilenceMs, BOUNDS.vadSilenceMs),
    vadMinSpeechMs: integerOf(raw.vadMinSpeechMs, DEFAULT_SETTINGS.vadMinSpeechMs, BOUNDS.vadMinSpeechMs),
    vadPreRollMs: integerOf(raw.vadPreRollMs, DEFAULT_SETTINGS.vadPreRollMs, BOUNDS.vadPreRollMs),
    vadMaxUtteranceMs: integerOf(raw.vadMaxUtteranceMs, DEFAULT_SETTINGS.vadMaxUtteranceMs, BOUNDS.vadMaxUtteranceMs),

    intentEnabled: raw.intentEnabled !== false,
    intentEndpoint: intentEndpointRaw,
    intentModel: raw.intentModel === undefined
      ? DEFAULT_SETTINGS.intentModel
      : typeof raw.intentModel === 'string'
        ? raw.intentModel.trim()
        : '',
    intentApiKeyEnv: raw.intentApiKeyEnv === undefined
      ? DEFAULT_SETTINGS.intentApiKeyEnv
      : typeof raw.intentApiKeyEnv === 'string'
        ? raw.intentApiKeyEnv.trim()
        : '',
    intentApiKey: stringOf(raw.intentApiKey, DEFAULT_SETTINGS.intentApiKey),
    intentTimeoutMs: integerOf(raw.intentTimeoutMs, DEFAULT_SETTINGS.intentTimeoutMs, BOUNDS.intentTimeoutMs),
  }
}

/* ------------------------------------------------------------------ *
 * Reply projection
 * ------------------------------------------------------------------ */

/** Stable empty view: the client compares `seq` to detect a new reply. */
const EMPTY_VIEW = Object.freeze({ reply: '', turn: 0, seq: -1 })

const INITIAL_STATE = Object.freeze({ view: EMPTY_VIEW, draft: '', draftTurn: 0 })

/**
 * Extract the text blocks of an assistant message as one speech string.
 * Non-text blocks (reasoning, tool calls) are deliberately excluded.
 * @param {unknown} content - the assistant message's content blocks.
 * @returns {string} joined, trimmed text, or '' when there is no text.
 */
export function extractAssistantText(content) {
  if (typeof content === 'string') return content.trim()
  if (!Array.isArray(content)) return ''
  const parts = []
  for (const block of content) {
    if (block && block.type === 'text' && typeof block.text === 'string' && block.text.trim()) {
      parts.push(block.text)
    }
  }
  return parts.join('\n\n').trim()
}

/** Minimal schema implementing the `.parse` surface the projection registry calls. */
const stateSchema = {
  parse(value) {
    if (!value || typeof value !== 'object' || Array.isArray(value)) {
      throw new Error('ttsReply projection state must be an object')
    }
    const { view, draft, draftTurn } = value
    if (!view || typeof view !== 'object' || Array.isArray(view)) {
      throw new Error('ttsReply projection view must be an object')
    }
    if (typeof view.reply !== 'string') throw new Error('ttsReply view.reply must be a string')
    if (!Number.isSafeInteger(view.turn) || view.turn < 0) throw new Error('ttsReply view.turn must be a non-negative integer')
    if (!Number.isSafeInteger(view.seq) || view.seq < -1) throw new Error('ttsReply view.seq must be an integer >= -1')
    if (typeof draft !== 'string') throw new Error('ttsReply draft must be a string')
    if (!Number.isSafeInteger(draftTurn) || draftTurn < 0) throw new Error('ttsReply draftTurn must be a non-negative integer')
    return value
  },
}

const viewSchema = {
  parse(value) {
    if (!value || typeof value !== 'object' || Array.isArray(value)) {
      throw new Error('ttsReply wire view must be an object')
    }
    if (typeof value.reply !== 'string') throw new Error('ttsReply wire view.reply must be a string')
    if (!Number.isSafeInteger(value.turn) || value.turn < 0) throw new Error('ttsReply wire view.turn must be a non-negative integer')
    if (!Number.isSafeInteger(value.seq) || value.seq < -1) throw new Error('ttsReply wire view.seq must be an integer >= -1')
    return value
  },
}

/**
 * The `ttsReply` projection unit: the latest completed assistant reply.
 *
 * The newest text-bearing, non-interrupted `assistant/message` of an open turn
 * buffers as `draft`. `turn/end` commits it only for `reason.kind ===
 * 'completed'`, creating a new immutable view object (so the registry's
 * identity gate publishes exactly once per completed reply). Draft-only and
 * failed-turn updates keep the previous view reference, which keeps the
 * client's auto-speak trigger quiet.
 */
export const replyProjection = {
  key: PROJECTION_KEY,
  stateVersion: 1,
  stateSchema,
  init: () => INITIAL_STATE,
  apply: (state, event) => {
    switch (event.type) {
      case 'turn/start': {
        const turn = event.data && typeof event.data.turn === 'number' ? event.data.turn : 0
        if (state.draft === '' && state.draftTurn === turn) return state
        return { view: state.view, draft: '', draftTurn: turn }
      }
      case 'assistant/message': {
        // Interrupted prefixes are not completed replies; skip them so a
        // cancelled turn is never spoken. An empty-text message (for example a
        // tool-only step) leaves the previous text draft in place.
        if (event.data && event.data.interrupted === true) return state
        const text = extractAssistantText(event.data?.message?.content)
        if (text === '' || text === state.draft) return state
        const turn = event.data && typeof event.data.turn === 'number' ? event.data.turn : state.draftTurn
        return { view: state.view, draft: text, draftTurn: turn }
      }
      case 'turn/end': {
        const reason = event.data && event.data.reason && event.data.reason.kind
        if (reason !== 'completed' || state.draft === '') {
          return state.draft === '' ? state : { view: state.view, draft: '', draftTurn: state.draftTurn }
        }
        const turn = event.data && typeof event.data.turn === 'number' ? event.data.turn : state.draftTurn
        const view = { reply: state.draft, turn, seq: event.seq }
        return { view, draft: '', draftTurn: turn }
      }
      default:
        return state
    }
  },
  wire: {
    viewSchema,
    view: state => state.view,
    summary: false,
  },
}

/* ------------------------------------------------------------------ *
 * Speech text preparation
 * ------------------------------------------------------------------ */

/**
 * Turn common Markdown into text that sounds reasonable when spoken. This is
 * deliberately conservative: it strips formatting markers while keeping the
 * words (including code-block contents) intact.
 * @param {unknown} value - reply text.
 * @returns {string} speech-friendly text.
 */
export function markdownToSpeech(value) {
  let text = String(value ?? '')
  text = text.replace(/\r\n?/g, '\n')
  // Fenced code fences disappear; the code text between them stays.
  text = text.replace(/^\s{0,3}(?:```|~~~)[^\n]*$/gm, '')
  // Images keep their alt text; links keep their label.
  text = text.replace(/!\[([^\]]*)\]\([^)]*\)/g, '$1')
  text = text.replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
  // Inline code markers disappear; the code span stays.
  text = text.replace(/`([^`\n]+)`/g, '$1')
  // Block syntax.
  text = text.replace(/^\s{0,3}#{1,6}\s+/gm, '')
  text = text.replace(/^\s{0,3}>\s?/gm, '')
  text = text.replace(/^\s{0,3}(?:[-*+]|\d+[.)])\s+/gm, '')
  text = text.replace(/^\s{0,3}(?:[-*_]\s*){3,}$/gm, '')
  // Emphasis markers.
  text = text.replace(/\*\*([^*\n]+)\*\*/g, '$1')
  text = text.replace(/__([^_\n]+)__/g, '$1')
  text = text.replace(/(^|[\s(])\*([^*\n]+)\*(?=$|[\s).,;:!?])/g, '$1$2')
  text = text.replace(/(^|[\s(])_([^_\n]+)_(?=$|[\s).,;:!?])/g, '$1$2')
  // Simple HTML tags are inaudible; drop the tags, keep the inner text.
  text = text.replace(/<\/?[A-Za-z][^>]*>/g, '')
  text = text.replace(/[ \t]+/g, ' ')
  text = text.replace(/ *\n */g, '\n')
  text = text.replace(/\n{3,}/g, '\n\n')
  return text.trim()
}

/**
 * Normalize whitespace without removing any Markdown.
 * @param {string} text - raw text.
 * @returns {string} normalized text.
 */
function normalizeSpeechWhitespace(text) {
  return text
    .replace(/\r\n?/g, '\n')
    .replace(/[ \t]+/g, ' ')
    .replace(/ *\n */g, '\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim()
}

/**
 * Cap speech text at a sentence or word boundary so a long reply does not
 * produce an unbounded TTS request.
 * @param {string} text - normalized text.
 * @param {number} maxChars - maximum characters; 0 disables the cap.
 * @returns {string} possibly shortened text.
 */
export function truncateForSpeech(text, maxChars) {
  if (!Number.isFinite(maxChars) || maxChars <= 0 || text.length <= maxChars) return text
  const window = text.slice(0, maxChars)
  const floor = Math.floor(maxChars * 0.5)
  let cut = -1
  for (const match of window.matchAll(/[.!?。！？](?=\s|$)/g)) cut = match.index + 1
  if (cut >= floor) return window.slice(0, cut).trim()
  const newline = window.lastIndexOf('\n')
  if (newline >= floor) return window.slice(0, newline).trim()
  const space = window.lastIndexOf(' ')
  if (space >= floor) return window.slice(0, space).trim()
  return window.trim()
}

/**
 * Prepare one reply for the speech endpoint: optional Markdown cleanup,
 * whitespace normalization, and the configured character cap.
 * @param {unknown} reply - raw committed assistant reply.
 * @param {ReturnType<typeof resolveSettings>} settings - resolved settings.
 * @returns {string} text to send as `input`; '' when nothing remains.
 */
export function prepareSpeechText(reply, settings) {
  const raw = String(reply ?? '')
  const cleaned = settings.cleanMarkdown ? markdownToSpeech(raw) : normalizeSpeechWhitespace(raw)
  return truncateForSpeech(cleaned, settings.maxSpeakChars)
}

/* ------------------------------------------------------------------ *
 * Credentials and redaction
 * ------------------------------------------------------------------ */

/**
 * Resolve the credential used for the speech request.
 * `apiKeyEnv` wins over the literal `apiKey` when it resolves to a value.
 * @param {ReturnType<typeof resolveSettings>} settings - resolved settings.
 * @param {Record<string, string | undefined>} env - environment to read.
 * @returns {string} the credential, or an empty string when none is configured.
 */
export function resolveApiKey(settings, env) {
  if (settings.apiKeyEnv) {
    const value = env?.[settings.apiKeyEnv]
    if (typeof value === 'string' && value.trim()) return value.trim()
  }
  return settings.apiKey
}

/**
 * Every string that must never appear in a message: the literal key, the
 * environment value, the composed auth header, and the configured headers.
 * @param {ReturnType<typeof resolveSettings>} settings - resolved settings.
 * @param {Record<string, string | undefined>} env - environment to read.
 * @returns {string[]} secrets.
 */
function secretsOf(settings, env) {
  const secrets = []
  const key = resolveApiKey(settings, env)
  if (key) {
    secrets.push(key)
    secrets.push(`${settings.authScheme}${key}`)
  }
  if (settings.apiKeyEnv) {
    const value = env?.[settings.apiKeyEnv]
    if (typeof value === 'string' && value) secrets.push(value)
  }
  for (const value of Object.values(settings.headers)) secrets.push(value)
  return secrets
}

/**
 * Remove every known secret from a message and mask labelled credentials that
 * were not configured here (for example a server echoing its own token).
 * @param {string} text - message or response snippet.
 * @param {Iterable<string>} secrets - exact values to replace.
 * @returns {string} the scrubbed text.
 */
export function redactSecrets(text, secrets) {
  let result = typeof text === 'string' ? text : ''
  for (const secret of secrets) {
    if (typeof secret !== 'string' || secret.length < 4) continue
    result = result.split(secret).join(REDACTED)
  }
  result = result.replace(
    /("(?:api[_-]?key|authorization|token|secret|password)"\s*:\s*")([^"]{4,})"/gi,
    (_match, prefix) => `${prefix}${REDACTED}"`,
  )
  result = result.replace(
    /(^|\r?\n)(\s*(?:api[_-]?key|authorization|token|secret|password)\s*[:=]\s*)([^\r\n]{4,})/gi,
    (_match, lineStart, prefix) => `${lineStart}${prefix}${REDACTED}`,
  )
  return result
}

/* ------------------------------------------------------------------ *
 * Request building
 * ------------------------------------------------------------------ */

/**
 * Build the JSON body for an OpenAI-compatible `/v1/audio/speech` request.
 * @param {ReturnType<typeof resolveSettings>} settings - resolved settings.
 * @param {string} text - speech text.
 * @returns {Record<string, unknown>} request body.
 */
export function buildSpeechPayload(settings, text) {
  const payload = { ...settings.extraFields, model: settings.model, input: text, voice: settings.voice }
  if (settings.language) payload.language = settings.language
  if (settings.responseFormat) payload.response_format = settings.responseFormat
  if (typeof settings.speed === 'number') payload.speed = settings.speed
  return payload
}

/**
 * Copy a header map without one header, compared case-insensitively.
 * @param {Record<string, string>} headers - source headers.
 * @param {string} name - header to drop.
 * @returns {Record<string, string>} filtered headers.
 */
function withoutHeader(headers, name) {
  const lower = name.toLowerCase()
  const copy = {}
  for (const [key, value] of Object.entries(headers)) {
    if (key.toLowerCase() !== lower) copy[key] = value
  }
  return copy
}

/**
 * Compose the upstream request headers: configured headers, then the
 * credential, then the JSON content type and audio accept.
 * @param {ReturnType<typeof resolveSettings>} settings - resolved settings.
 * @param {Record<string, string | undefined>} env - environment to read.
 * @returns {Record<string, string>} headers to send.
 */
function requestHeaders(settings, env) {
  let headers = withoutHeader(settings.headers, 'content-type')
  headers = withoutHeader(headers, 'accept')
  const key = resolveApiKey(settings, env)
  if (key) {
    headers = withoutHeader(headers, settings.authHeader)
    headers[settings.authHeader] = `${settings.authScheme}${key}`
  }
  headers['content-type'] = 'application/json'
  headers['accept'] = 'audio/*, application/json'
  return headers
}

/**
 * Read at most `limit` characters from a response body.
 * @param {Response} response - upstream response.
 * @param {number} limit - character cap.
 * @returns {Promise<string>} decoded text.
 */
async function readTextCapped(response, limit) {
  if (!response.body) return ''
  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let text = ''
  try {
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      text += decoder.decode(value, { stream: true })
      if (text.length >= limit) break
    }
    text += decoder.decode()
  } finally {
    await reader.cancel().catch(() => {})
    reader.releaseLock()
  }
  return text.slice(0, limit)
}

/**
 * Pull a human-readable detail out of an upstream error body.
 * @param {string} body - response text.
 * @returns {string} detail, or '' when nothing useful is present.
 */
function upstreamDetailOf(body) {
  const text = String(body ?? '').trim()
  if (!text) return ''
  try {
    const parsed = JSON.parse(text)
    if (parsed && typeof parsed === 'object') {
      const nested = parsed.error && typeof parsed.error === 'object' ? parsed.error.message : undefined
      if (typeof nested === 'string' && nested.trim()) return nested.trim()
      if (typeof parsed.message === 'string' && parsed.message.trim()) return parsed.message.trim()
      if (typeof parsed.detail === 'string' && parsed.detail.trim()) return parsed.detail.trim()
    }
  } catch {
    // Plain-text (or HTML) error: fall through to the snippet.
  }
  return text.replace(/\s+/g, ' ').trim()
}

/**
 * Map a failed fetch onto the failure the browser should report.
 * @param {ReturnType<typeof resolveSettings>} settings - resolved settings.
 * @param {unknown} error - thrown value.
 * @param {AbortSignal | undefined} callerSignal - browser cancellation signal.
 * @param {AbortSignal} timeoutSignal - deadline signal.
 * @param {Record<string, string | undefined>} env - environment to read.
 * @returns {Error & { code: string }} the error to report.
 */
function requestFailure(settings, error, callerSignal, timeoutSignal, env) {
  const secrets = secretsOf(settings, env)
  if (callerSignal?.aborted) {
    return ttsError('TTS_CANCELLED', 'Read-aloud request cancelled')
  }
  if (timeoutSignal.aborted) {
    return ttsError(
      'TTS_TIMEOUT',
      redactSecrets(`TTS endpoint ${settings.host} did not answer within ${settings.requestTimeoutMs} ms`, secrets),
    )
  }
  const cause = error && typeof error === 'object' ? error.cause : undefined
  const detail = cause && typeof cause === 'object'
    ? [cause.code, cause.message].filter((part) => typeof part === 'string' && part).join(' ')
    : ''
  const message = error instanceof Error ? error.message : String(error)
  return ttsError(
    'TTS_UNREACHABLE',
    redactSecrets(`TTS request to ${settings.host} failed: ${message}${detail ? ` (${detail})` : ''}`, secrets),
    error,
  )
}

/* ------------------------------------------------------------------ *
 * HTTP route
 * ------------------------------------------------------------------ */

/**
 * Build a JSON response.
 * @param {unknown} value - response body.
 * @param {number} [status] - HTTP status.
 * @returns {Response} the response.
 */
function jsonResponse(value, status = 200) {
  return new Response(JSON.stringify(value), {
    status,
    headers: {
      'content-type': 'application/json; charset=utf-8',
      'cache-control': 'no-store',
    },
  })
}

/**
 * Build a JSON error response.
 * @param {number} status - HTTP status.
 * @param {string} code - machine-readable code.
 * @param {string} message - human-readable message.
 * @param {Record<string, unknown>} [extra] - additional fields.
 * @returns {Response} the response.
 */
function jsonError(status, code, message, extra = {}) {
  return jsonResponse({ ok: false, code, message, ...extra }, status)
}

/**
 * Map a TTS error to the route's HTTP status.
 * @param {Error & { code?: string }} error - the failure.
 * @returns {number} HTTP status.
 */
function statusForTtsError(error) {
  switch (error.code) {
    case 'TTS_CONFIG':
      return 400
    case 'TTS_TIMEOUT':
      return 504
    case 'TTS_CANCELLED':
      return 499
    case 'TTS_UNREACHABLE':
    case 'TTS_HTTP_ERROR':
    case 'TTS_BAD_RESPONSE':
      return 502
    default:
      return 500
  }
}

/**
 * Create the authenticated `POST /api/tts-speaker/speak` handler.
 *
 * The handler is exported separately from `apply()` so offline tests can call
 * it with a loopback TTS server and a fake session/projection handle.
 *
 * @param {object} deps - handler dependencies.
 * @param {ReturnType<typeof resolveSettings>} deps.settings - resolved settings.
 * @param {{ stateOf: (session: unknown) => { view?: { reply?: string } } }} deps.handle - projection handle.
 * @param {{ get?: (id: string) => unknown }} deps.sessions - live session store.
 * @param {{ warn?: (message: string) => void }} [deps.logger] - optional logger for projection failures.
 * @param {{ env?: Record<string, string | undefined> }} [deps.runtime] - environment override for tests.
 * @returns {(request: Request) => Promise<Response>} route fetch handler.
 */
export function createSpeakHandler({ settings, handle, sessions, logger, runtime = {} }) {
  const env = runtime.env ?? process.env

  return async function speak(request) {
    let body
    try {
      body = await request.json()
    } catch {
      return jsonError(400, 'TTS_INVALID_REQUEST', 'Expected a JSON body with a "sessionId" field')
    }
    const sessionId = body && typeof body === 'object' && typeof body.sessionId === 'string'
      ? body.sessionId.trim()
      : ''
    if (!sessionId) {
      return jsonError(400, 'TTS_INVALID_REQUEST', 'A "sessionId" string is required')
    }

    if (!settings.model) {
      return jsonError(
        400,
        'TTS_CONFIG',
        'tts-speaker: `model` is not configured; set it on the tts-speaker row in cordis.patch.yml',
      )
    }
    if (!settings.voice) {
      return jsonError(
        400,
        'TTS_CONFIG',
        'tts-speaker: `voice` is not configured; set it on the tts-speaker row in cordis.patch.yml',
      )
    }

    const session = typeof sessions?.get === 'function' ? sessions.get(sessionId) : undefined
    if (!session) {
      return jsonError(
        409,
        'TTS_SESSION_NOT_LIVE',
        'This session is not live, so there is no reply to read aloud',
      )
    }

    let state
    try {
      state = handle.stateOf(session)
    } catch (error) {
      try {
        logger?.warn?.(`tts-speaker: could not read the reply projection: ${error instanceof Error ? error.message : String(error)}`)
      } catch {
        // Diagnostics must never hide the request's own failure.
      }
      return jsonError(500, 'TTS_PROJECTION_FAILED', 'Could not read the session reply')
    }
    const reply = state && state.view && typeof state.view.reply === 'string' ? state.view.reply : ''
    if (!reply) {
      return jsonError(
        409,
        'TTS_NO_REPLY',
        'This session has no completed assistant reply yet. The speaker will read the next completed reply.',
      )
    }

    const text = prepareSpeechText(reply, settings)
    if (!text) {
      return jsonError(
        409,
        'TTS_NO_REPLY',
        'The latest assistant reply has no speakable text. The speaker will read the next completed reply.',
      )
    }

    const payload = buildSpeechPayload(settings, text)
    const headers = requestHeaders(settings, env)
    const timeoutSignal = AbortSignal.timeout(settings.requestTimeoutMs)
    const callerSignal = request.signal instanceof AbortSignal ? request.signal : undefined
    const signal = callerSignal === undefined ? timeoutSignal : AbortSignal.any([callerSignal, timeoutSignal])
    const secrets = secretsOf(settings, env)

    let response
    try {
      response = await fetch(settings.endpoint, {
        method: 'POST',
        headers,
        body: JSON.stringify(payload),
        signal,
      })
    } catch (error) {
      const failure = error && typeof error === 'object' && typeof error.code === 'string' && error.code.startsWith('TTS_')
        ? error
        : requestFailure(settings, error, callerSignal, timeoutSignal, env)
      return jsonError(statusForTtsError(failure), failure.code, failure.message)
    }

    if (!response.ok) {
      let detail = ''
      try {
        detail = upstreamDetailOf(await readTextCapped(response, ERROR_BODY_READ_LIMIT))
      } catch {
        // A broken error body must not hide the upstream status.
      }
      const statusText = response.statusText ? ` ${response.statusText}` : ''
      const clean = redactSecrets(detail, secrets).slice(0, BODY_SNIPPET_LIMIT)
      return jsonError(
        502,
        'TTS_HTTP_ERROR',
        `TTS endpoint ${settings.host} responded ${response.status}${statusText}${clean ? `: ${clean}` : ''}`,
        { upstreamStatus: response.status },
      )
    }

    const contentType = response.headers.get('content-type') || 'audio/wav'
    const lowerType = contentType.toLowerCase()
    if (lowerType.includes('application/json') || lowerType.startsWith('text/')) {
      let detail = ''
      try {
        detail = upstreamDetailOf(await readTextCapped(response, ERROR_BODY_READ_LIMIT))
      } catch {
        // Ignore; the type alone identifies the failure.
      }
      const clean = redactSecrets(detail, secrets).slice(0, BODY_SNIPPET_LIMIT)
      return jsonError(
        502,
        'TTS_BAD_RESPONSE',
        `TTS endpoint ${settings.host} returned ${contentType || 'text'} instead of audio${clean ? `: ${clean}` : ''}`,
      )
    }

    let audio
    try {
      audio = new Uint8Array(await response.arrayBuffer())
    } catch (error) {
      if (callerSignal?.aborted) {
        return jsonError(499, 'TTS_CANCELLED', 'Read-aloud request cancelled')
      }
      if (timeoutSignal.aborted) {
        return jsonError(
          504,
          'TTS_TIMEOUT',
          redactSecrets(`TTS endpoint ${settings.host} did not finish sending audio within ${settings.requestTimeoutMs} ms`, secrets),
        )
      }
      const message = error instanceof Error ? error.message : String(error)
      return jsonError(
        502,
        'TTS_BAD_RESPONSE',
        redactSecrets(`Could not read audio from ${settings.host}: ${message}`, secrets),
      )
    }
    if (audio.byteLength === 0) {
      return jsonError(502, 'TTS_BAD_RESPONSE', `TTS endpoint ${settings.host} returned an empty audio response`)
    }
    if (audio.byteLength > settings.maxResponseBytes) {
      return jsonError(
        502,
        'TTS_BAD_RESPONSE',
        `TTS endpoint ${settings.host} returned ${audio.byteLength} bytes; the configured maxResponseBytes limit is ${settings.maxResponseBytes}`,
      )
    }

    return new Response(audio, {
      status: 200,
      headers: {
        'content-type': contentType,
        'cache-control': 'no-store',
        'content-length': String(audio.byteLength),
      },
    })
  }
}

/* ------------------------------------------------------------------ *
 * Hands-free stop-intent gate
 * ------------------------------------------------------------------ */

/**
 * Resolve the credential used for the intent gate.
 * `intentApiKeyEnv` wins over the literal `intentApiKey` when it resolves.
 * @param {ReturnType<typeof resolveSettings>} settings - resolved settings.
 * @param {Record<string, string | undefined>} env - environment to read.
 * @returns {string} the credential, or an empty string when none is configured.
 */
export function resolveIntentKey(settings, env) {
  if (settings.intentApiKeyEnv) {
    const value = env?.[settings.intentApiKeyEnv]
    if (typeof value === 'string' && value.trim()) return value.trim()
  }
  return settings.intentApiKey
}

/**
 * Read the assistant text from one chat-completion object or SSE stream.
 * The gateway streams `/v1/chat/completions` even when `stream` is false, so
 * both a normal JSON body and `data: {...}` lines are accepted.
 * @param {unknown} raw - response body text.
 * @returns {string} concatenated assistant content, or '' when absent.
 */
export function parseChatContent(raw) {
  const text = typeof raw === 'string' ? raw : ''

  const contentOf = (obj) => {
    if (!obj || typeof obj !== 'object') return ''
    let out = ''
    const choices = Array.isArray(obj.choices) ? obj.choices : []
    for (const choice of choices) {
      if (!choice || typeof choice !== 'object') continue
      const message = choice.message && typeof choice.message === 'object' ? choice.message : null
      const delta = choice.delta && typeof choice.delta === 'object' ? choice.delta : null
      const content = (message && message.content) ?? (delta && delta.content)
      if (typeof content === 'string') out += content
      else if (Array.isArray(content)) {
        for (const block of content) {
          if (block && block.type === 'text' && typeof block.text === 'string') out += block.text
        }
      }
      if (typeof choice.text === 'string') out += choice.text
    }
    return out
  }

  const trimmed = text.trim()
  if (!trimmed) return ''
  if (!trimmed.startsWith('data:') && !text.split(/\r?\n/).some(line => line.startsWith('data:'))) {
    try {
      return contentOf(JSON.parse(trimmed))
    } catch {
      return ''
    }
  }
  let out = ''
  for (const line of text.split(/\r?\n/)) {
    if (!line.startsWith('data:')) continue
    const payload = line.slice(5).trim()
    if (!payload || payload === '[DONE]') continue
    try {
      out += contentOf(JSON.parse(payload))
    } catch {
      // A malformed or keep-alive line is skipped; later chunks still count.
    }
  }
  if (out) return out
  try {
    return contentOf(JSON.parse(trimmed))
  } catch {
    return ''
  }
}

/**
 * Normalize the intent model's text answer to a stop/continue action.
 * @param {unknown} content - assistant content produced by the gate.
 * @returns {'stop' | 'continue' | null} action, or null when unreadable.
 */
export function extractIntentAction(content) {
  const text = String(content ?? '').trim()
  if (!text) return null
  const cleaned = text.replace(/^```(?:json)?\s*/i, '').replace(/\s*```$/i, '').trim()
  let parsed = null
  try {
    parsed = JSON.parse(cleaned)
  } catch {
    const match = cleaned.match(/\{[\s\S]*?"action"[\s\S]*?\}/)
    if (match) {
      try {
        parsed = JSON.parse(match[0])
      } catch {
        parsed = null
      }
    }
  }
  if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
    const action = String(parsed.action ?? parsed.intent ?? '').trim().toLowerCase()
    if (['stop', 'disable', 'off', 'quit', 'end', 'deactivate', 'stop_listening'].includes(action)) return 'stop'
    if (['continue', 'submit', 'send', 'on', 'keep', 'none', 'listen'].includes(action)) return 'continue'
  }
  if (/"action"\s*:\s*"stop"/i.test(cleaned)) return 'stop'
  if (/"action"\s*:\s*"continue"/i.test(cleaned)) return 'continue'
  return null
}

/**
 * Conservative phrase fallback. Used when the intent gate is disabled, the
 * gateway is unreachable, or the model answers something unreadable. The LLM
 * gate is the primary interpreter; this only catches explicit commands.
 * @param {unknown} transcript - transcribed utterance.
 * @returns {boolean} true when it clearly asks to stop hands-free listening.
 */
export function fallbackStopIntent(transcript) {
  const text = String(transcript ?? '').replace(/\s+/g, ' ').trim()
  if (!text) return false
  return STOP_INTENT_PATTERNS.some(pattern => pattern.test(text))
}

/**
 * Ask the configured chat model whether one transcript asks to stop hands-free
 * listening. Returns a conservative phrase fallback on any failure.
 * @param {ReturnType<typeof resolveSettings>} settings - resolved settings.
 * @param {string} transcript - transcribed utterance.
 * @param {{ env?: Record<string, string | undefined>, logger?: { warn?: (m: string) => void } }} [runtime] - environment/logger override.
 * @param {AbortSignal} [callerSignal] - browser cancellation.
 * @returns {Promise<{ action: 'stop' | 'continue', source: 'llm' | 'fallback' }>} decision.
 */
export async function classifyStopIntent(settings, transcript, runtime = {}, callerSignal) {
  const env = runtime.env ?? process.env
  const fallback = () => ({
    action: fallbackStopIntent(transcript) ? 'stop' : 'continue',
    source: 'fallback',
  })
  if (!settings.intentEnabled || !settings.intentEndpoint || !settings.intentModel) return fallback()

  const key = resolveIntentKey(settings, env)
  const headers = {
    'content-type': 'application/json',
    accept: 'application/json, text/event-stream',
  }
  if (key) headers.Authorization = `Bearer ${key}`

  const timeoutSignal = AbortSignal.timeout(settings.intentTimeoutMs)
  const signal = callerSignal === undefined ? timeoutSignal : AbortSignal.any([callerSignal, timeoutSignal])
  try {
    const response = await fetch(settings.intentEndpoint, {
      method: 'POST',
      headers,
      body: JSON.stringify({
        model: settings.intentModel,
        stream: false,
        temperature: 0,
        max_tokens: 40,
        messages: [
          { role: 'system', content: INTENT_SYSTEM_PROMPT },
          { role: 'user', content: `Utterance: ${transcript}` },
        ],
      }),
      signal,
    })
    if (!response.ok) {
      try {
        await readTextCapped(response, ERROR_BODY_READ_LIMIT)
      } catch {
        // The status is enough for the warning; the body is not needed.
      }
      runtime.logger?.warn?.(`tts-speaker: intent gate answered HTTP ${response.status}; using the phrase fallback`)
      return fallback()
    }
    const content = parseChatContent(await readTextCapped(response, 65536))
    const action = extractIntentAction(content)
    if (action === 'stop') return { action: 'stop', source: 'llm' }
    // An explicit stop phrase wins over a model "continue" so a known command
    // can never be submitted just because the gate misread it; the patterns
    // are narrow enough that "stop the timer" still continues.
    if (fallbackStopIntent(transcript)) return { action: 'stop', source: 'fallback' }
    if (action === 'continue') return { action: 'continue', source: 'llm' }
    runtime.logger?.warn?.('tts-speaker: intent gate returned no readable action; using the phrase fallback')
    return fallback()
  } catch (error) {
    if (!(callerSignal?.aborted)) {
      const message = error instanceof Error ? error.message : String(error)
      runtime.logger?.warn?.(`tts-speaker: intent gate failed (${message}); using the phrase fallback`)
    }
    return fallback()
  }
}

/**
 * Build the authenticated `POST /api/tts-speaker/intent` handler.
 * @param {object} deps - handler dependencies.
 * @param {ReturnType<typeof resolveSettings>} deps.settings - resolved settings.
 * @param {{ warn?: (message: string) => void }} [deps.logger] - optional logger.
 * @param {{ env?: Record<string, string | undefined> }} [deps.runtime] - environment override for tests.
 * @returns {(request: Request) => Promise<Response>} route fetch handler.
 */
export function createIntentHandler({ settings, logger, runtime = {} }) {
  return async function intent(request) {
    let body
    try {
      body = await request.json()
    } catch {
      return jsonError(400, 'TTS_INVALID_REQUEST', 'Expected a JSON body with a "transcript" field')
    }
    const transcript = body && typeof body === 'object' && typeof body.transcript === 'string'
      ? body.transcript.trim()
      : ''
    if (!transcript) {
      return jsonError(400, 'TTS_INVALID_REQUEST', 'A "transcript" string is required')
    }
    const result = await classifyStopIntent(
      settings,
      transcript,
      { env: runtime.env ?? process.env, logger },
      request.signal instanceof AbortSignal ? request.signal : undefined,
    )
    return jsonResponse({ ok: true, action: result.action, source: result.source })
  }
}

/**
 * Build the authenticated `GET /api/tts-speaker/voice-config` handler exposing
 * browser VAD settings without exposing credentials or endpoints.
 * @param {object} deps - handler dependencies.
 * @param {ReturnType<typeof resolveSettings>} deps.settings - resolved settings.
 * @returns {(request: Request) => Promise<Response>} route fetch handler.
 */
export function createVoiceConfigHandler({ settings }) {
  return async function voiceConfig() {
    return jsonResponse({
      ok: true,
      vad: {
        threshold: settings.vadThreshold,
        silenceMs: settings.vadSilenceMs,
        minSpeechMs: settings.vadMinSpeechMs,
        preRollMs: settings.vadPreRollMs,
        maxUtteranceMs: settings.vadMaxUtteranceMs,
      },
      intentEnabled: settings.intentEnabled,
    })
  }
}

/**
 * Registration
 * ------------------------------------------------------------------ */

/** Loader row name, for diagnostics. */
export const name = 'tts-speaker'

/** Services the Host half requires before it can serve the route and fold the log. */
export const inject = ['connection', 'sessionProjections', 'sessions']

/**
 * Register the `ttsReply` projection and the authenticated speak, hands-free
 * intent, and voice-config routes for the lifetime of this row.
 * @param {import('@deepseek-ai/cordis').Context} ctx - plugin context.
 * @param {unknown} config - row config.
 * @returns {Promise<void>} when all registrations are installed.
 * @throws when the row config is unusable or a projection/route cannot register.
 */
export async function apply(ctx, config) {
  const settings = resolveSettings(config)
  const handle = await ctx.sessionProjections.register(replyProjection)
  const handler = createSpeakHandler({
    settings,
    handle,
    sessions: ctx.sessions,
    logger: ctx.logger,
    runtime: { env: process.env },
  })
  const intentHandler = createIntentHandler({
    settings,
    logger: ctx.logger,
    runtime: { env: process.env },
  })
  const configHandler = createVoiceConfigHandler({ settings })
  const speakRoute = {
    path: ROUTE_PATH,
    methods: ['POST'],
    requestBody: 'buffered',
    fetch: handler,
  }
  const intentRoute = {
    path: INTENT_PATH,
    methods: ['POST'],
    requestBody: 'buffered',
    fetch: intentHandler,
  }
  const configRoute = {
    path: VOICE_CONFIG_PATH,
    methods: ['GET'],
    requestBody: 'buffered',
    fetch: configHandler,
  }
  ctx.effect(() => ctx.connection.fetch.register(speakRoute), 'tts-speaker: speak route')
  ctx.effect(() => ctx.connection.fetch.register(intentRoute), 'tts-speaker: intent route')
  ctx.effect(() => ctx.connection.fetch.register(configRoute), 'tts-speaker: voice config route')
  try {
    ctx.logger?.debug?.(`tts-speaker: ${settings.model || '(no model)'} / ${settings.voice || '(no voice)'} → ${settings.host}`)
    if (!settings.model) {
      ctx.logger?.warn?.('tts-speaker: `model` is not set; requests will fail until it is configured')
    }
    if (!settings.voice) {
      ctx.logger?.warn?.('tts-speaker: `voice` is not set; requests will fail until it is configured')
    }
    if (settings.apiKeyEnv && !process.env[settings.apiKeyEnv]) {
      ctx.logger?.warn?.(
        `tts-speaker: apiKeyEnv ${JSON.stringify(settings.apiKeyEnv)} is not set in the dsh process environment; requests will be sent without a credential`,
      )
    }
    if (settings.intentEnabled && settings.intentEndpoint && settings.intentModel && !resolveIntentKey(settings, process.env)) {
      ctx.logger?.warn?.(
        `tts-speaker: intentApiKeyEnv ${JSON.stringify(settings.intentApiKeyEnv)} is not set in the dsh process environment; the hands-free stop-intent gate will fall back to its phrase matcher`,
      )
    }
  } catch {
    // Diagnostics must never prevent registration.
  }
}
