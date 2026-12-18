// Offline check of the Host half: settings, the ttsReply projection fold,
// Markdown-to-speech cleaning, payload shape, and the authenticated speak route
// against a loopback OpenAI-compatible TTS server. No network beyond loopback.
import assert from 'node:assert/strict'
import http from 'node:http'
import {
  INTENT_PATH,
  PROJECTION_KEY,
  ROUTE_PATH,
  VOICE_CONFIG_PATH,
  buildSpeechPayload,
  classifyStopIntent,
  createIntentHandler,
  createSpeakHandler,
  createVoiceConfigHandler,
  extractAssistantText,
  extractIntentAction,
  fallbackStopIntent,
  markdownToSpeech,
  parseChatContent,
  prepareSpeechText,
  redactSecrets,
  replyProjection,
  resolveIntentKey,
  resolveSettings,
  truncateForSpeech,
} from '../index.js'

const checks = []
async function check(name, fn) {
  try {
    await fn()
    checks.push({ name, ok: true })
  } catch (error) {
    checks.push({ name, ok: false, error })
  }
}

/* ------------------------------------------------------------------ *
 * Settings
 * ------------------------------------------------------------------ */

await check('default settings use the direct Fish TTS endpoint', () => {
  const settings = resolveSettings({})
  assert.equal(settings.endpoint, 'http://fish-s2-pro.project-user-andrew-bydlon.svc.cluster.local/v1/audio/speech')
  assert.equal(settings.host, 'fish-s2-pro.project-user-andrew-bydlon.svc.cluster.local')
  assert.equal(settings.model, 'fishaudio/s2-pro')
  assert.equal(settings.voice, 'fran-english')
  assert.equal(settings.language, 'en')
  assert.equal(settings.apiKeyEnv, 'FISH_API_KEY')
})

await check('configured model, voice and language resolve', () => {
  const settings = resolveSettings({ model: 'fishaudio/s2-pro', voice: 'alys', language: 'fr' })
  assert.equal(settings.model, 'fishaudio/s2-pro')
  assert.equal(settings.voice, 'alys')
  assert.equal(settings.language, 'fr')
})

await check('language accepts an explicit empty string to omit the field', () => {
  const settings = resolveSettings({ language: '' })
  assert.equal(settings.language, '')
})

await check('a relative endpoint is rejected at activation', () => {
  assert.throws(() => resolveSettings({ endpoint: '/v1/audio/speech' }), /not a valid absolute URL/)
})

await check('a non-http endpoint is rejected at activation', () => {
  assert.throws(() => resolveSettings({ endpoint: 'ftp://tts.example/v1/audio/speech' }), /must use http or https/)
})

await check('embedded URL credentials are rejected at activation', () => {
  assert.throws(() => resolveSettings({ endpoint: 'http://user:pass@tts.example/v1/audio/speech' }), /must not embed credentials/)
})

await check('malformed headers are rejected at activation', () => {
  assert.throws(() => resolveSettings({ headers: { 'bad name': 'x' } }), /not a valid HTTP header name/)
  assert.throws(() => resolveSettings({ headers: { 'X-Test': 'line\nbreak' } }), /must not contain a line break/)
  assert.throws(() => resolveSettings({ headers: [] }), /mapping of header names/)
})

await check('maxSpeakChars clamps to its accepted range', () => {
  assert.equal(resolveSettings({ maxSpeakChars: -5 }).maxSpeakChars, 0)
  assert.equal(resolveSettings({ maxSpeakChars: 999999 }).maxSpeakChars, 200000)
  assert.equal(resolveSettings({ maxSpeakChars: 1234.9 }).maxSpeakChars, 1234)
})

await check('hands-free VAD and intent defaults resolve', () => {
  const settings = resolveSettings({})
  assert.equal(settings.vadThreshold, 0.012)
  assert.equal(settings.vadSilenceMs, 1400)
  assert.equal(settings.vadMinSpeechMs, 350)
  assert.equal(settings.vadPreRollMs, 300)
  assert.equal(settings.vadMaxUtteranceMs, 30000)
  assert.equal(settings.intentEnabled, true)
  assert.equal(settings.intentModel, 'Qwen4-35B-A3B')
  assert.equal(settings.intentApiKeyEnv, 'PCAI_LLM_KEY')
  assert.equal(settings.intentEndpoint, 'http://pcai-llm-gateway-service.pcai-llm.svc.cluster.local:9200/v1/chat/completions')
})

await check('VAD and intent values clamp to their bounds', () => {
  const settings = resolveSettings({
    vadThreshold: 2,
    vadSilenceMs: 10,
    vadMinSpeechMs: 99999,
    vadPreRollMs: -5,
    vadMaxUtteranceMs: 1,
    intentTimeoutMs: 1,
    intentEnabled: false,
  })
  assert.equal(settings.vadThreshold, 0.5)
  assert.equal(settings.vadSilenceMs, 300)
  assert.equal(settings.vadMinSpeechMs, 5000)
  assert.equal(settings.vadPreRollMs, 0)
  assert.equal(settings.vadMaxUtteranceMs, 1000)
  assert.equal(settings.intentTimeoutMs, 500)
  assert.equal(settings.intentEnabled, false)
})

await check('a malformed intent endpoint is rejected at activation', () => {
  assert.throws(() => resolveSettings({ intentEndpoint: 'not-a-url' }), /intentEndpoint.*not a valid absolute URL/)
})

await check('parseChatContent reads SSE chunks and a plain JSON completion', () => {
  const sse = [
    'data: {"choices":[{"delta":{"content":"{\\"action\\":"}}]}',
    '',
    'data: {"choices":[{"delta":{"content":"\\"stop\\"}"}}]}',
    '',
    'data: [DONE]',
    '',
  ].join('\n')
  assert.equal(parseChatContent(sse), '{"action":"stop"}')
  assert.equal(parseChatContent('{"choices":[{"message":{"content":"{\\"action\\":\\"continue\\"}"}}]}'), '{"action":"continue"}')
  assert.equal(parseChatContent(''), '')
  assert.equal(parseChatContent('not json'), '')
})

await check('extractIntentAction normalizes model answers', () => {
  assert.equal(extractIntentAction('{"action":"stop"}'), 'stop')
  assert.equal(extractIntentAction('```json\n{"action":"continue"}\n```'), 'continue')
  assert.equal(extractIntentAction('Sure: {"action":"disable"}'), 'stop')
  assert.equal(extractIntentAction('{"action":"continue"}'), 'continue')
  assert.equal(extractIntentAction('maybe later'), null)
  assert.equal(extractIntentAction(''), null)
})

await check('fallbackStopIntent catches clear stop phrases but not unrelated stops', () => {
  for (const text of [
    'stop listening',
    'stop listening now',
    'turn off hands-free mode',
    'disable hands free',
    'that is all for now, thanks',
    "that's all",
    "I'm done talking",
    'you can stop listening now',
  ]) {
    assert.equal(fallbackStopIntent(text), true, `${JSON.stringify(text)} should be a stop`)
  }
  for (const text of [
    'what is the weather',
    'please stop the timer',
    'stop the download',
    'that is all the information I have, now write the report',
    '',
  ]) {
    assert.equal(fallbackStopIntent(text), false, `${JSON.stringify(text)} should not be a stop`)
  }
})

await check('resolveIntentKey prefers the environment variable', () => {
  const settings = resolveSettings({ intentApiKey: 'literal-intent-key', intentApiKeyEnv: 'INTENT_KEY' })
  assert.equal(resolveIntentKey(settings, { INTENT_KEY: 'env-intent-key' }), 'env-intent-key')
  assert.equal(resolveIntentKey(settings, {}), 'literal-intent-key')
})

/* ------------------------------------------------------------------ *
 * ttsReply projection
 * ------------------------------------------------------------------ */

const event = (type, seq, data) => ({ type, seq, data })
const assistant = (seq, text, extra = {}) => event('assistant/message', seq, {
  turn: extra.turn ?? 1,
  step: 1,
  message: { content: [{ type: 'text', text }] },
  ...(extra.interrupted ? { interrupted: true } : {}),
})
const turnStart = (turn, seq = 1) => event('turn/start', seq, { turn })
const turnEnd = (turn, seq, kind = 'completed') => event('turn/end', seq, { turn, reason: { kind } })

await check('projection commits the latest reply on a completed turn', () => {
  let state = replyProjection.init({}, 0)
  const empty = state.view
  state = replyProjection.apply(state, turnStart(1, 1))
  state = replyProjection.apply(state, assistant(2, 'Hello **world**'))
  assert.equal(state.view, empty, 'draft-only update must keep the previous view reference')
  state = replyProjection.apply(state, turnEnd(1, 3))
  assert.notEqual(state.view, empty)
  assert.equal(state.view.reply, 'Hello **world**')
  assert.equal(state.view.turn, 1)
  assert.equal(state.view.seq, 3)
  assert.equal(state.draft, '')
  assert.equal(replyProjection.wire.view(state), state.view)
  assert.equal(replyProjection.wire.viewSchema.parse(state.view).reply, 'Hello **world**')
  assert.equal(replyProjection.stateSchema.parse(state).view.seq, 3)
})

await check('multiple assistant messages in one turn: the newest text wins', () => {
  let state = replyProjection.init({}, 0)
  state = replyProjection.apply(state, turnStart(1, 1))
  state = replyProjection.apply(state, assistant(2, 'Narration before a tool call'))
  state = replyProjection.apply(state, assistant(3, 'Final answer'))
  state = replyProjection.apply(state, turnEnd(1, 4))
  assert.equal(state.view.reply, 'Final answer')
})

await check('a tool-only assistant message keeps the earlier text draft', () => {
  let state = replyProjection.init({}, 0)
  state = replyProjection.apply(state, turnStart(1, 1))
  state = replyProjection.apply(state, assistant(2, 'Final answer'))
  state = replyProjection.apply(state, {
    type: 'assistant/message',
    seq: 3,
    data: { turn: 1, step: 2, message: { content: [{ type: 'tool-call', name: 'read' }] } },
  })
  assert.equal(state.draft, 'Final answer')
  state = replyProjection.apply(state, turnEnd(1, 4))
  assert.equal(state.view.reply, 'Final answer')
})

await check('interrupted assistant prefixes are never committed', () => {
  let state = replyProjection.init({}, 0)
  state = replyProjection.apply(state, turnStart(1, 1))
  const baseline = state.view
  state = replyProjection.apply(state, assistant(2, 'Partial prefix', { interrupted: true }))
  assert.equal(state.draft, '')
  state = replyProjection.apply(state, turnEnd(1, 3))
  assert.equal(state.view, baseline)
  assert.equal(state.view.seq, -1)
})

await check('failed and aborted turns keep the previous reply', () => {
  let state = replyProjection.init({}, 0)
  state = replyProjection.apply(state, turnStart(1, 1))
  state = replyProjection.apply(state, assistant(2, 'Good reply'))
  state = replyProjection.apply(state, turnEnd(1, 3))
  const good = state.view

  state = replyProjection.apply(state, turnStart(2, 4))
  state = replyProjection.apply(state, assistant(5, 'Partial failure', { turn: 2 }))
  state = replyProjection.apply(state, turnEnd(2, 6, 'error'))
  assert.equal(state.view, good)
  assert.equal(state.draft, '')

  state = replyProjection.apply(state, turnStart(3, 7))
  state = replyProjection.apply(state, assistant(8, 'Aborted partial', { turn: 3 }))
  state = replyProjection.apply(state, turnEnd(3, 9, 'aborted'))
  assert.equal(state.view, good)
})

await check('extractAssistantText joins text blocks and drops non-text blocks', () => {
  assert.equal(extractAssistantText([
    { type: 'reasoning', text: 'hidden' },
    { type: 'text', text: 'Hello' },
    { type: 'tool-call', name: 'x' },
    { type: 'text', text: 'World' },
  ]), 'Hello\n\nWorld')
  assert.equal(extractAssistantText([{ type: 'reasoning', text: 'only thoughts' }]), '')
  assert.equal(extractAssistantText('plain string'), 'plain string')
})

/* ------------------------------------------------------------------ *
 * Speech text
 * ------------------------------------------------------------------ */

await check('Markdown markers are stripped while words stay intact', () => {
  const text = markdownToSpeech([
    '## Result',
    '',
    '**Bold** and __also bold__ with `inline code` and a [link](https://example.com).',
    '',
    '- first item',
    '1. second item',
    '',
    '> quoted line',
    '',
    '```js',
    'const answer = 42',
    '```',
    '',
    '<b>html</b> text',
  ].join('\n'))
  assert.match(text, /^Result/)
  assert.match(text, /Bold and also bold with inline code and a link\./)
  assert.match(text, /first item/)
  assert.match(text, /second item/)
  assert.match(text, /quoted line/)
  assert.match(text, /const answer = 42/)
  assert.doesNotMatch(text, /\*\*|__|`|##|<\/?b>/)
})

await check('truncateForSpeech prefers a sentence boundary', () => {
  const text = 'One sentence. Two sentence. Three sentence. Four sentence.'
  const cut = truncateForSpeech(text, 32)
  assert.ok(cut.length <= 32)
  assert.equal(cut, 'One sentence. Two sentence.')
})

await check('prepareSpeechText applies cleanMarkdown and maxSpeakChars', () => {
  const settings = resolveSettings({ cleanMarkdown: true, maxSpeakChars: 20 })
  assert.equal(prepareSpeechText('**Hello** world. More words here.', settings), 'Hello world.')
  const raw = resolveSettings({ cleanMarkdown: false, maxSpeakChars: 0 })
  assert.equal(prepareSpeechText('**Hello** world.', raw), '**Hello** world.')
})

/* ------------------------------------------------------------------ *
 * Payload and redaction
 * ------------------------------------------------------------------ */

await check('buildSpeechPayload includes model, voice, language and extras', () => {
  const settings = resolveSettings({
    model: 'm',
    voice: 'v',
    language: 'en',
    responseFormat: 'wav',
    speed: 1.25,
    extraFields: { instructions: 'calm', model: 'ignored' },
  })
  const payload = buildSpeechPayload(settings, 'hello')
  assert.deepEqual(payload, {
    instructions: 'calm',
    model: 'm',
    input: 'hello',
    voice: 'v',
    language: 'en',
    response_format: 'wav',
    speed: 1.25,
  })
})

await check('buildSpeechPayload omits unset optional fields', () => {
  const settings = resolveSettings({ model: 'm', voice: 'v', language: '' })
  assert.deepEqual(buildSpeechPayload(settings, 'hello'), { model: 'm', input: 'hello', voice: 'v' })
})

await check('redactSecrets scrubs exact values and labelled credentials', () => {
  const secret = 'sk-test-very-secret'
  const redacted = redactSecrets(`bad key ${secret} and Authorization: Bearer ${secret} and {"api_key":"${secret}"}`, [secret])
  assert.doesNotMatch(redacted, new RegExp(secret))
  assert.match(redacted, /\[redacted\]/)
})

/* ------------------------------------------------------------------ *
 * Route against a loopback TTS server
 * ------------------------------------------------------------------ */

let mode = 'ok'
let calls = 0
let lastRequest = null

const server = http.createServer((req, res) => {
  const chunks = []
  req.on('data', (chunk) => chunks.push(chunk))
  req.on('end', () => {
    calls += 1
    const raw = Buffer.concat(chunks).toString('utf8')
    let body = null
    try {
      body = raw ? JSON.parse(raw) : null
    } catch {
      body = raw
    }
    lastRequest = { method: req.method, url: req.url, headers: req.headers, body }
    if (mode === 'ok') {
      res.writeHead(200, { 'content-type': 'audio/wav' })
      res.end(Buffer.from('RIFF-mock-audio'))
      return
    }
    if (mode === 'error') {
      res.writeHead(404, { 'content-type': 'application/json' })
      res.end(JSON.stringify({ error: { message: 'The model `fish-s2-pro` does not exist.', type: 'NotFoundError' } }))
      return
    }
    if (mode === 'echo-secret') {
      res.writeHead(500, { 'content-type': 'application/json' })
      res.end(JSON.stringify({ error: { message: `bad key ${lastRequest.headers.authorization}` } }))
      return
    }
    if (mode === 'json-ok') {
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end('{"audio":""}')
      return
    }
    if (mode === 'delay') {
      setTimeout(() => {
        res.writeHead(200, { 'content-type': 'audio/wav' })
        res.end(Buffer.from('RIFF-late'))
      }, 150)
      return
    }
    if (mode === 'intent-stop' || mode === 'intent-continue') {
      const action = mode === 'intent-stop' ? 'stop' : 'continue'
      res.writeHead(200, { 'content-type': 'text/event-stream' })
      res.write(`data: {"choices":[{"delta":{"content":"{\\"action\\":"}}]}\n\n`)
      res.write(`data: {"choices":[{"delta":{"content":"\\"${action}\\"}"}}]}\n\n`)
      res.write('data: [DONE]\n\n')
      res.end()
      return
    }
    if (mode === 'intent-garbage') {
      res.writeHead(200, { 'content-type': 'text/event-stream' })
      res.write('data: {"choices":[{"delta":{"content":"I am not sure"}}]}\n\n')
      res.write('data: [DONE]\n\n')
      res.end()
      return
    }
    if (mode === 'intent-500') {
      res.writeHead(500, { 'content-type': 'application/json' })
      res.end(JSON.stringify({ error: { message: 'intent upstream unavailable' } }))
      return
    }
    res.writeHead(500, { 'content-type': 'text/plain' })
    res.end('unknown mock mode')
  })
})

await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
const port = server.address().port
const endpoint = `http://127.0.0.1:${port}/v1/audio/speech`
const SECRET = 'sk-loopback-secret-1234'

const baseSettings = resolveSettings({
  endpoint,
  model: 'test-tts-model',
  voice: 'test-voice',
  language: 'en',
  apiKeyEnv: 'TEST_TTS_KEY',
})
const env = { TEST_TTS_KEY: SECRET }
const session = { id: 'session-1' }
const sessions = { get: (id) => (id === 'session-1' ? session : undefined) }

function makeHandler({ settings = baseSettings, state = { view: { reply: '## Done\n\n**Hello** from the test.', turn: 1, seq: 7 } }, runtime = { env } } = {}) {
  return createSpeakHandler({ settings, handle: { stateOf: () => state }, sessions, runtime })
}

function post(sessionId = 'session-1') {
  return new Request(`http://localhost${ROUTE_PATH}`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ sessionId }),
  })
}

await check('speak route posts the cleaned reply with auth and relays audio', async () => {
  mode = 'ok'
  calls = 0
  lastRequest = null
  const response = await makeHandler()(post())
  assert.equal(response.status, 200)
  assert.equal(response.headers.get('content-type'), 'audio/wav')
  assert.equal(await response.text(), 'RIFF-mock-audio')
  assert.equal(calls, 1)
  assert.equal(lastRequest.method, 'POST')
  assert.equal(lastRequest.url, '/v1/audio/speech')
  assert.equal(lastRequest.headers.authorization, `Bearer ${SECRET}`)
  assert.equal(lastRequest.headers['content-type'], 'application/json')
  assert.deepEqual(lastRequest.body, {
    model: 'test-tts-model',
    input: 'Done\n\nHello from the test.',
    voice: 'test-voice',
    language: 'en',
  })
})

await check('speak route rejects a missing voice before calling upstream', async () => {
  mode = 'ok'
  calls = 0
  const settings = resolveSettings({ endpoint, model: 'm', voice: '' })
  const response = await makeHandler({ settings })(post())
  assert.equal(response.status, 400)
  const body = await response.json()
  assert.equal(body.code, 'TTS_CONFIG')
  assert.match(body.message, /voice.*not configured/)
  assert.equal(calls, 0)
})

await check('speak route rejects a missing model before calling upstream', async () => {
  mode = 'ok'
  calls = 0
  const settings = resolveSettings({ endpoint, model: '', voice: 'v' })
  const response = await makeHandler({ settings })(post())
  assert.equal(response.status, 400)
  assert.equal((await response.json()).code, 'TTS_CONFIG')
  assert.equal(calls, 0)
})

await check('speak route rejects a non-live session', async () => {
  const response = await makeHandler()(post('session-missing'))
  assert.equal(response.status, 409)
  assert.equal((await response.json()).code, 'TTS_SESSION_NOT_LIVE')
})

await check('speak route rejects a session with no completed reply', async () => {
  const response = await makeHandler({ state: { view: { reply: '', turn: 0, seq: -1 } } })(post())
  assert.equal(response.status, 409)
  assert.equal((await response.json()).code, 'TTS_NO_REPLY')
})

await check('speak route rejects a malformed body', async () => {
  const response = await makeHandler()(new Request(`http://localhost${ROUTE_PATH}`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: 'not json',
  }))
  assert.equal(response.status, 400)
  assert.equal((await response.json()).code, 'TTS_INVALID_REQUEST')
})

await check('upstream 404 is reported with the upstream detail and code', async () => {
  mode = 'error'
  const response = await makeHandler()(post())
  assert.equal(response.status, 502)
  const body = await response.json()
  assert.equal(body.code, 'TTS_HTTP_ERROR')
  assert.equal(body.upstreamStatus, 404)
  assert.match(body.message, /responded 404/)
  assert.match(body.message, /fish-s2-pro/)
})

await check('a credential echoed by upstream is redacted', async () => {
  mode = 'echo-secret'
  const response = await makeHandler()(post())
  assert.equal(response.status, 502)
  const body = await response.json()
  assert.ok(!JSON.stringify(body).includes(SECRET), 'the API key must not be present in the error body')
  assert.match(body.message, /\[redacted\]/)
})

await check('a JSON 200 from upstream is treated as a bad audio response', async () => {
  mode = 'json-ok'
  const response = await makeHandler()(post())
  assert.equal(response.status, 502)
  assert.equal((await response.json()).code, 'TTS_BAD_RESPONSE')
})

await check('a slow upstream hits the configured deadline', async () => {
  mode = 'delay'
  const settings = resolveSettings({ endpoint, model: 'm', voice: 'v', requestTimeoutMs: 30 })
  const response = await makeHandler({ settings })(post())
  assert.equal(response.status, 504)
  assert.equal((await response.json()).code, 'TTS_TIMEOUT')
})

/* ------------------------------------------------------------------ *
 * Hands-free intent gate and voice config
 * ------------------------------------------------------------------ */

const INTENT_SECRET = 'sk-intent-secret-5678'
const intentSettings = resolveSettings({
  endpoint,
  model: 'test-tts-model',
  voice: 'test-voice',
  intentEndpoint: `http://127.0.0.1:${port}/v1/chat/completions`,
  intentModel: 'test-intent-model',
  intentApiKeyEnv: 'TEST_INTENT_KEY',
  intentTimeoutMs: 5000,
})
const intentEnv = { TEST_INTENT_KEY: INTENT_SECRET }

function intentHandlerFor(settings = intentSettings, env = intentEnv) {
  return createIntentHandler({ settings, runtime: { env } })
}

function postIntent(transcript) {
  return new Request(`http://localhost${INTENT_PATH}`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ transcript }),
  })
}

await check('intent route asks the chat model and returns stop from its answer', async () => {
  mode = 'intent-stop'
  calls = 0
  lastRequest = null
  const response = await intentHandlerFor()(postIntent('stop listening now'))
  assert.equal(response.status, 200)
  assert.deepEqual(await response.json(), { ok: true, action: 'stop', source: 'llm' })
  assert.equal(calls, 1)
  assert.equal(lastRequest.url, '/v1/chat/completions')
  assert.equal(lastRequest.headers.authorization, `Bearer ${INTENT_SECRET}`)
  assert.equal(lastRequest.body.model, 'test-intent-model')
  assert.equal(lastRequest.body.stream, false)
  assert.equal(lastRequest.body.temperature, 0)
  assert.equal(lastRequest.body.messages[0].role, 'system')
  assert.match(lastRequest.body.messages[0].content, /hands-free/i)
  assert.match(lastRequest.body.messages[1].content, /stop listening now/)
})

await check('intent route returns continue from a normal utterance', async () => {
  mode = 'intent-continue'
  const response = await intentHandlerFor()(postIntent('what is the weather'))
  assert.equal(response.status, 200)
  assert.deepEqual(await response.json(), { ok: true, action: 'continue', source: 'llm' })
})

await check('an explicit stop phrase wins over a model continue', async () => {
  mode = 'intent-continue'
  const response = await intentHandlerFor()(postIntent('stop listening now'))
  assert.equal(response.status, 200)
  assert.deepEqual(await response.json(), { ok: true, action: 'stop', source: 'fallback' })
})

await check('intent route falls back to the phrase matcher on an upstream 500', async () => {
  mode = 'intent-500'
  const stop = await intentHandlerFor()(postIntent('turn off hands-free mode'))
  assert.equal(stop.status, 200)
  assert.deepEqual(await stop.json(), { ok: true, action: 'stop', source: 'fallback' })
  const normal = await intentHandlerFor()(postIntent('please stop the timer'))
  assert.equal(normal.status, 200)
  assert.deepEqual(await normal.json(), { ok: true, action: 'continue', source: 'fallback' })
})

await check('intent route falls back when the model answer is unreadable', async () => {
  mode = 'intent-garbage'
  const stop = await intentHandlerFor()(postIntent('stop listening'))
  assert.deepEqual(await stop.json(), { ok: true, action: 'stop', source: 'fallback' })
  const normal = await intentHandlerFor()(postIntent('tell me a joke'))
  assert.deepEqual(await normal.json(), { ok: true, action: 'continue', source: 'fallback' })
})

await check('intent route skips the model when the gate is disabled', async () => {
  mode = 'intent-stop'
  calls = 0
  const settings = resolveSettings({
    endpoint,
    model: 'm',
    voice: 'v',
    intentEnabled: false,
    intentEndpoint: `http://127.0.0.1:${port}/v1/chat/completions`,
    intentModel: 'test-intent-model',
  })
  const response = await intentHandlerFor(settings)(postIntent('stop listening'))
  assert.deepEqual(await response.json(), { ok: true, action: 'stop', source: 'fallback' })
  assert.equal(calls, 0)
})

await check('intent route rejects a missing transcript', async () => {
  const response = await intentHandlerFor()(new Request(`http://localhost${INTENT_PATH}`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ transcript: '' }),
  }))
  assert.equal(response.status, 400)
  assert.equal((await response.json()).code, 'TTS_INVALID_REQUEST')
})

await check('classifyStopIntent falls back when no intent endpoint is configured', async () => {
  const settings = resolveSettings({ endpoint, model: 'm', voice: 'v', intentEndpoint: '', intentModel: '' })
  const stop = await classifyStopIntent(settings, 'stop listening', { env: intentEnv })
  assert.deepEqual(stop, { action: 'stop', source: 'fallback' })
  const normal = await classifyStopIntent(settings, 'what is the weather', { env: intentEnv })
  assert.deepEqual(normal, { action: 'continue', source: 'fallback' })
})

await check('voice-config route exposes VAD settings without credentials or endpoints', async () => {
  const settings = resolveSettings({
    endpoint,
    model: 'm',
    voice: 'v',
    apiKeyEnv: 'TEST_TTS_KEY',
    intentApiKeyEnv: 'TEST_INTENT_KEY',
    vadSilenceMs: 1800,
    vadThreshold: 0.02,
  })
  const response = await createVoiceConfigHandler({ settings })(new Request(`http://localhost${VOICE_CONFIG_PATH}`))
  assert.equal(response.status, 200)
  const body = await response.json()
  assert.deepEqual(body, {
    ok: true,
    vad: { threshold: 0.02, silenceMs: 1800, minSpeechMs: 350, preRollMs: 300, maxUtteranceMs: 30000 },
    intentEnabled: true,
  })
  const text = JSON.stringify(body)
  assert.ok(!text.includes(INTENT_SECRET))
  assert.ok(!text.includes(SECRET))
  assert.ok(!text.includes('/v1/'))
})

server.close()

/* ------------------------------------------------------------------ *
 * Report
 * ------------------------------------------------------------------ */

let failed = 0
for (const { name, ok, error } of checks) {
  if (!ok) {
    failed += 1
    console.log(`  FAIL  ${name}`)
    console.log(`        ${error instanceof Error ? error.stack || error.message : String(error)}`)
  } else {
    console.log(`  PASS  ${name}`)
  }
}
console.log(failed === 0 ? `\nall ${checks.length} checks passed` : `\n${failed} of ${checks.length} FAILED`)
process.exit(failed === 0 ? 0 : 1)
