# Read-aloud speaker and hands-free voice

Contributed plugin — the collection's [README](../README.md) has the install/contribution guide.

A **Host + Client** Harness bundle that adds two adjacent controls to the composer toolbar:

- a **speaker button** that reads the current Session's latest completed assistant reply aloud
  through an OpenAI-compatible `/v1/audio/speech` endpoint;
- a **hands-free button** that keeps the microphone listening, submits the message when you pause,
  reads the reply back, and uses an LLM stop-intent gate so saying “stop listening” (or “that’s all
  for now”, “I’m done”, etc.) disables hands-free without sending that utterance to DSH.

```
speaker button ──POST /api/tts-speaker/speak──▶ Host route
                                                  │ reads ttsReply projection
                                                  ▼
                                 latest completed assistant reply
                                                  │
                                                  ▼  POST /v1/audio/speech
                              MLIS Fish TTS predictor ──▶ audio bytes ──▶ browser

hands-free button ── mic ──VAD pause──▶ WAV ──remote.speech.transcribe──▶ transcript
                                                             │
                                                             ▼  POST /api/tts-speaker/intent
                                                      LLM stop-intent gate
                                                       │              │
                                             stop ◀────┘              └────▶ continue
                                              │                               │
                                  disable hands-free;              composer setDraft + submit
                                  do not submit                    (reply auto-reads; mic paused)
```

The TTS and intent credentials stay on the Host. The browser posts `{ sessionId }` to the speak
route, `{ transcript }` to the intent route, and gets the safe VAD tuning from the voice-config
route; the credentials never enter the browser bundle.

## What it does

- Adds **two adjacent buttons** to `conversation.input.right`, the additive list slot in the composer
  toolbar beside the other controls: a headset (hands-free) and a speaker (read-aloud). They are
  **not** in `conversation.input.activity`: that slot is a single-occupant cell owned by the
  microphone/ASR UI, so registering there would replace the manual mic. The manual mic keeps working
  unchanged; the human chooses manual ASR or the hands-free loop with the headset button.
- **Hands-free loop.** Clicking the headset starts continuous microphone capture with an in-page
  energy VAD. You speak, then pause; after `vadSilenceMs` of trailing silence the utterance is
  encoded as 16 kHz mono PCM16 WAV and sent to the existing ASR speech Remote. The transcript is
  checked by the LLM stop-intent gate; if it is an ordinary message it is written to the composer
  and submitted with `inputActions.setDraft()` + `inputActions.submit()`. The agent turn runs, the
  reply is spoken (the speaker is armed automatically for the loop; an old reply is not replayed),
  and the microphone resumes after the turn and TTS have settled.
- **Fail-fast preflight and a clean-composer guard.** Before opening the microphone, hands-free
  checks that the speech Remote has a selected provider in a usable phase (`ready`, `standby`, or
  `waking`, matching the shipped voice-input rule); an absent or still-preparing provider is
  reported immediately instead of recording a dead utterance.
  It also refuses to start when the composer already holds text, reference chips, attachments, or an
  in-flight submission, and it checks again right before submitting. A voice utterance therefore
  only ever auto-submits into an empty plain composer; typed content and attachments are never
  replaced or sent by accident.
- **Hands-free is pause-to-send, not click-to-record.** `vadThreshold`, `vadSilenceMs`,
  `vadMinSpeechMs`, `vadPreRollMs` and `vadMaxUtteranceMs` are configurable in `cordis.patch.yml`
  and exposed to the browser through the authenticated `GET /api/tts-speaker/voice-config` route.
  The pre-roll keeps the first word; a short click/cough below `vadMinSpeechMs` is discarded; a long
  utterance is capped at `vadMaxUtteranceMs`; a hidden tab pauses capture.
- **LLM stop-intent gate.** Every non-empty transcript is first checked by a lightweight chat model
  through the in-cluster gateway (`intentEndpoint`, `intentModel`, `intentApiKeyEnv`). The model
  returns strict JSON `{"action":"stop"}` or `{"action":"continue"}`. On `stop`, the plugin disables
  hands-free, stops the microphone, restores an auto-enabled speaker, and does **not** submit the
  stop command. On `continue`, the transcript is submitted. If the gate is unreachable or its answer
  is unreadable, a conservative client/Server phrase fallback handles explicit commands
  (`stop listening`, `turn off hands-free`, `that’s all for now`, `I’m done`), and ordinary speech
  still submits. “Please stop the timer” is deliberately **not** treated as a stop-listening command.
- **No self-transcription.** While the agent is running, while TTS is preparing/playing, or while a
  submitted voice turn is awaiting its reply, the VAD is paused (`setListening(false)`) and any
  in-progress speech is discarded. After the TTS phase ends there is a short settle delay before
  listening resumes. The browser’s echo cancellation/noise suppression/AGC are requested, and the
  capture graph is muted to the speakers (gain 0). The microphone stream stays open across pauses so
  the permission prompt appears once per hands-free session.
- **Manual speaker behaviour is unchanged.** The speaker button still reads the latest completed
  reply on enable and auto-follows while enabled; it is independent of the headset except that
  enabling hands-free silently arms the speaker if it was off (and hands-free restores it off when
  leaving if the user did not take over the speaker).
- **Speak now + auto-follow, per Session.** Clicking the speaker enables it for that Session and
  immediately reads the latest completed assistant reply. While enabled, each later completed Turn's
  new reply is fetched and played automatically. Clicking again stops any in-flight request or
  playback and disables the Session.
- **Only the current Session speaks or listens.** Switching Sessions unmounts the previous toolbar
  cell, stops its audio, releases its microphone stream and aborts any in-flight transcription or
  intent request. Embedded subagent chats in the right sidebar do not get the cell, so a child
  Session cannot talk over the current ordinary Session.
- **Hands-free state is intentional, not persisted.** A page reload or Session switch leaves
  hands-free off (microphone access never auto-starts without a click); the speaker’s per-Session
  enabled flag still persists in `localStorage`.
- **What is read:** the newest text-bearing, non-interrupted `assistant/message` of a Turn that ends
  `completed`. Failed, aborted, blocked, interrupted, and max-token Turns keep the previous reply and
  are not spoken. Non-text blocks (reasoning, tool calls) are never read. The full reply is cleaned
  of common Markdown markers (`**`, headings, links, inline code markers, list markers, HTML tags)
  and capped at `maxSpeakChars`; set `cleanMarkdown: false` for raw text.
- **State:** the enabled flag is per Session and kept in `localStorage`
  (`dsh.tts-speaker.enabled`). Reloading a page does not replay an already-committed reply; the
  Session stays armed and speaks the next completed reply. Turning the speaker on is always an
  explicit "speak now".
- **Playback and capture:** one shared Web Audio context is primed by the enabling click (both
  buttons), so later automatic Turn playback and continuous capture are allowed under browser
  autoplay rules. A response the context cannot decode falls back to an `<audio>` element. The
  hands-free listener adds a muted (gain 0) ScriptProcessor path to that same context and removes it
  when hands-free stops; the context stays alive for the speaker. If the browser still blocks
  playback, the button shows a localized "Click the speaker to allow sound" notice.
- **Feedback:** both buttons are pressed toggles (`aria-pressed`) with active colour. The hands-free
  button animates while hearing speech and is `aria-busy` while starting/transcribing; the speaker
  animates while speaking. A short inline status line shows `Starting mic…`, `Listening…`,
  `Hearing you…`, `Transcribing…`, `Waiting for reply…`, `Preparing audio…`, `Speaking…`, or
  `Paused (tab hidden)`; with hands-free off, the speaker alone shows `Preparing audio…` /
  `Speaking…` while active. Errors appear inline as a truncated message with the full text in its
  tooltip; the no-reply hint is shown separately. Status text is capped at 180px so the toolbar
  stays compact on narrow layouts.

## Install

Per profile, like any other bundle (see the collection README):

1. Install `deepseek-harness/custom-plugins/dsh-tts-speaker` as a bundle
   (`plugin_manager install_bundle`, or **Plugins → Add plugin** with that directory).
2. Reload the page / open a new Session so the Client half and the new `ttsReply` projection appear
   in the session baseline.
3. Open a Session and click the speaker button to read the latest reply, or the headset button to
   start hands-free. The shipped config calls the MLIS Fish TTS predictor with `voice: fran-english`;
   `FISH_API_KEY` must exist in the dsh process environment (`$DSH_HOME/.env`; the supervisor
   restarts dsh when that file changes). Hands-free additionally needs the ASR voice-input bundle
   active (it reuses `ctx.remote.speech`) and the in-cluster gateway key `PCAI_LLM_KEY` for the
   intent gate. Wrong endpoints/credentials show the upstream error inline.
4. If a stale browser bundle is still showing only the speaker, reload the page once after updating
   the plugin files. The Host half must also be reloaded (a dsh restart, or a Plugins toggle that
   recomposes the row) so the new routes and VAD config exist.

The bundle inserts one Host row:

| Row id | Package | Why |
|---|---|---|
| `tts-speaker` | `@local/dsh-tts-speaker` | Host projection + authenticated speak route; Client half is selected by `dsh.client` in the same package |

## Configuration

Edit `config` on the `tts-speaker` row in this plugin's `cordis.patch.yml` (or override the row in
the profile's `cordis.patch.yml`). The Host row config is **replaced wholesale** when overridden:
include every key you still need, not just the changed one. The defaults in `index.js` fill omitted
keys and match this deployment's working Fish TTS configuration, including `voice: fran-english`.

| Field | Default / shipped value | Meaning |
|---|---|---|
| `endpoint` | `http://fish-s2-pro.project-user-andrew-bydlon.svc.cluster.local/v1/audio/speech` | Absolute `http`/`https` OpenAI-compatible speech URL |
| `model` | `fishaudio/s2-pro` | JSON `model` field sent to the endpoint |
| `voice` | `fran-english` | JSON `voice` field; **required at request time** (an explicit empty value fails with a clear error) |
| `language` | `en` | JSON `language` field; empty string omits it |
| `apiKeyEnv` | `FISH_API_KEY` | Environment variable read in the dsh process at request time; wins over `apiKey`; add it to `$DSH_HOME/.env` |
| `apiKey` | `''` | Literal key (discouraged — it lands in the profile) |
| `authHeader` | `Authorization` | Header carrying the key |
| `authScheme` | `'Bearer '` | Prefix before the key (trailing space kept) |
| `headers` | `{}` | Extra upstream request headers |
| `extraFields` | `{}` | Extra JSON fields merged into the speech body (the core `model`/`input`/`voice` fields win) |
| `responseFormat` | `''` | Optional JSON `response_format`; empty omits it |
| `speed` | unset | Optional JSON `speed` when a finite number > 0 |
| `maxSpeakChars` | `6000` | Cap spoken text (sentence/word boundary preferred); `0` disables the cap |
| `cleanMarkdown` | `true` | Strip common Markdown markers before speaking |
| `requestTimeoutMs` | `120000` | Per-request TTS deadline |
| `maxResponseBytes` | `33554432` | Largest audio response buffered from upstream |
| `vadThreshold` | `0.012` | Browser VAD RMS amplitude that counts as speech (0.001–0.5) |
| `vadSilenceMs` | `1400` | Trailing silence that ends an utterance (300–10000 ms) |
| `vadMinSpeechMs` | `350` | Minimum voiced audio for a real utterance; shorter clicks are discarded (50–5000 ms) |
| `vadPreRollMs` | `300` | Audio retained before speech onset so the first word is not clipped (0–2000 ms) |
| `vadMaxUtteranceMs` | `30000` | Hard cap on one utterance; capped further by ASR `maxDurationSeconds` (1000–120000 ms) |
| `intentEnabled` | `true` | Run the LLM stop-intent gate before submitting a transcript |
| `intentEndpoint` | `http://pcai-llm-gateway-service.pcai-llm.svc.cluster.local:9200/v1/chat/completions` | OpenAI-compatible chat-completions endpoint for the intent gate |
| `intentModel` | `Qwen4-35B-A3B` | Fast gateway chat model used for the stop/continue classification |
| `intentApiKeyEnv` | `PCAI_LLM_KEY` | Environment variable read for the intent gateway |
| `intentApiKey` | `''` | Literal intent key (discouraged) |
| `intentTimeoutMs` | `8000` | Per-request intent-gate deadline; on timeout/error the phrase fallback runs |

The TTS and intent API keys are never included in an error message or log line: the plugin scrubs
the literal keys, the environment values, the composed auth header, and every configured header
value, and masks labelled credentials a server echoes back. The browser-facing voice-config route
exposes only VAD numbers and `intentEnabled`, never endpoints or credentials.

### Hands-free request flow

1. The headset button calls `getUserMedia` on a click, primes the shared Web Audio context, fetches
   the ASR catalog, and starts a muted capture graph. `ScriptProcessor` blocks are fed to the energy
   VAD; `vadPreRollMs` of audio before the speech onset is retained.
2. When trailing silence reaches `vadSilenceMs` (or the utterance hits `vadMaxUtteranceMs`), the
   captured samples are downsampled to 16 kHz mono, encoded as PCM16 WAV, and posted to the existing
   speech Remote as `{ audioBase64, providerId?, language? }` (the selection comes from
   `catalog.selection`). Recordings over `catalog.maxAudioBytes` or `catalog.maxDurationSeconds` are
   trimmed/rejected before sending.
3. The transcript goes to `POST /api/tts-speaker/intent` with `{ transcript }`. The Host asks the
   configured chat model for strict JSON (`{"action":"stop"}` / `{"action":"continue"}`), parsing
   both normal JSON and the gateway's SSE stream. On stop the browser disables hands-free and
   discards the utterance; on continue it writes the transcript through
   `inputActions.setDraft(transcript)` and submits with `inputActions.submit()`.
4. The VAD is paused while the turn runs (`useSession(s => s.running)`) and while TTS is
   loading/playing; the reply is auto-read because hands-free arms the speaker. After the turn and
   TTS settle (plus a short delay), listening resumes. If the reply takes no TTS, the microphone
   resumes after the same settle delay. The microphone stream stays open between utterances.
5. If the LLM gate is disabled, unreachable, or unreadable, the conservative phrase fallback in both
   the Host route and the client handles explicit stop commands; ordinary utterances still submit.

The VAD tuning is intentionally energy-based and runs locally in the page (no audio is uploaded until
an utterance ends). It is not a learned VAD; in a very noisy room raise `vadThreshold` or
`vadMinSpeechMs`, and lower `vadSilenceMs` if it waits too long to send.

### Direct Fish MLIS endpoint (why the shipped config bypasses the gateway)

The in-cluster PCAI LLM gateway advertises `fish-s2-pro` as a voice model, but its
`POST /v1/audio/speech` route forwards the JSON body **unchanged** while the Fish server is served
as `fishaudio/s2-pro`. A request with the gateway alias therefore reaches the Fish server and
returns:

```json
{"error":{"message":"The model `fish-s2-pro` does not exist.","type":"NotFoundError","param":"model","code":404}}
```

That 404 is upstream, not an ACL error; the model listing only proves the gateway registered the
alias. `GET /v1/audio/voices` is also not proxied by the gateway (404).

The shipped config therefore points at the Fish predictor directly, which was verified live:

```yaml
endpoint: http://fish-s2-pro.project-user-andrew-bydlon.svc.cluster.local/v1/audio/speech
model: fishaudio/s2-pro
voice: fran-english
language: en
apiKeyEnv: FISH_API_KEY
```

The predictor answers `200 audio/wav` to that body. `FISH_API_KEY` is read from
`$DSH_HOME/.env` in the dsh process; the profile supervisor watches that file and restarts dsh when
it changes.

If the gateway's audio route is later fixed to rewrite the pool alias to the endpoint's served id,
switch `endpoint` back to the in-cluster gateway URL and set `model: fish-s2-pro` (the plugin needs
no code change). Direct MLIS calls bypass the gateway's usage ledger, ACLs and quotas for TTS.

If your TTS server rejects the `language` field, set `language: ''` to omit it.

## Request shape

`POST /api/tts-speaker/speak`, JSON body `{ "sessionId": "<session-id>" }`. The Host route:

1. rejects missing `model`/`voice` (`400`, code `TTS_CONFIG`);
2. looks up the live Session and its `ttsReply` projection (`409` when not live or no completed
   reply yet, codes `TTS_SESSION_NOT_LIVE` / `TTS_NO_REPLY`);
3. builds the OpenAI speech body:

```json
{"model":"fishaudio/s2-pro","input":"The latest assistant reply…","voice":"fran-english","language":"en"}
```

4. sends it to `endpoint` with `content-type: application/json`, `accept: audio/*, application/json`
   and the bearer credential;
5. relays the audio bytes with the upstream content type on `200`, or returns a JSON
   `{ ok:false, code, message }` failure (`502` for upstream HTTP errors, unreachable endpoints and
   unusable bodies; `504` for the deadline; `499` when the browser aborted).

The browser treats `TTS_NO_REPLY` as an informational hint rather than an error.

Two more authenticated same-origin routes support hands-free:

- `POST /api/tts-speaker/intent` — JSON body `{ "transcript": "<text>" }`; returns
  `{ ok: true, action: "stop" | "continue", source: "llm" | "fallback" }`. The Host asks the
  configured chat model for strict JSON and falls back to the phrase matcher on any failure. It
  never returns the model's raw text or credentials.
- `GET /api/tts-speaker/voice-config` — returns
  `{ ok: true, vad: { threshold, silenceMs, minSpeechMs, preRollMs, maxUtteranceMs }, intentEnabled }`
  so the browser uses the Host-configured VAD tuning without exposing endpoints or keys.

## Failure modes

| Situation | What the user sees |
|---|---|
| `voice` or `model` not set | Inline: `Read-aloud failed: tts-speaker: \`voice\` is not configured; set it on the tts-speaker row in cordis.patch.yml` |
| TTS server returns 4xx/5xx | Inline: `Read-aloud failed: TTS endpoint <host> responded 401/404/…: …` |
| No completed reply yet | Short info hint: `No assistant reply yet. The next completed reply will be read aloud.` |
| Endpoint unreachable / timeout | Inline error naming the host and the deadline |
| Audio blocked by the browser | Inline: `The browser blocked audio playback. Click the speaker to allow sound.` |
| Audio format not decodable | Automatic `<audio>` element fallback; if that also fails, an inline error |
| Session switched / button turned off | In-flight fetch and playback stop; microphone stream released; hands-free off |
| Microphone permission denied / device missing | Inline: `Microphone access is blocked…` / `Microphone unavailable.`; hands-free turns off and an auto-enabled speaker is restored off |
| Speech recognition unavailable / not ready at start | Fail-fast before the microphone opens: inline `Speech recognition is unavailable. Enable the ASR voice-input plugin.` or `Speech recognition is not ready yet. Open the voice settings and finish setup.`; hands-free turns off |
| Composer has a draft, chips, attachments, or is submitting | Start refuses before opening the mic; if text appears while listening, the utterance is not sent — inline `Clear the composer draft and attachments before using hands-free.` and hands-free turns off, leaving the draft untouched |
| No speech recognized from an utterance | Short info: `No speech recognized. Still listening…`; VAD resumes |
| Transcript rejected as a stop command | Hands-free turns off; inline: `Hands-free stopped.`; the stop utterance is not submitted |
| Intent gate model fails / is unreadable | Host logs a warning and returns the phrase fallback; ordinary utterances still submit |
| User says “stop listening” while none is playing | Classifier returns stop; hands-free disables without submitting. “Stop the timer”/“stop the download” continue to the agent. |
| User turns speaker off while hands-free is on | Read-aloud stops; hands-free keeps listening and resumes after the current turn; audio feedback is silent until re-enabled |

## Files

| File | Role |
|---|---|
| `index.js` | Host half: config resolution, `ttsReply` projection fold, speech-text preparation, credential redaction, `/api/tts-speaker/speak`, `/api/tts-speaker/intent`, `/api/tts-speaker/voice-config` |
| `client.js` | Browser half: `conversation.input.right` hands-free + speaker cell, energy VAD/pre-roll and WAV encoding, speech-Remote transcription, gateway intent call, auto-submit, per-session toggle, projection-driven auto-speak, shared audio/player |
| `cordis.patch.yml` | The one Loader row and every tunable, commented with its working values and gateway caveat |
| `locale/{en,zh}.json` | Plugin-manager metadata (`meta.title` / `meta.description`) |
| `icon.svg` | Plugin-manager icon (`currentColor`, so it follows the theme) |
| `test/host-check.mjs` | Offline checks: settings/VAD/intent bounds, projection fold, Markdown cleaning, payload shape, TTS route round-trip/failures, intent SSE + fallback paths, voice-config redaction |
| `test/client-check.mjs` | Offline checks: module registration, locale dictionaries, slot cell/actions, rendered hands-free + speaker states, glyphs, pure VAD/downsampling/WAV helpers and phrase fallback |

No `@deepseek-ai/*` package is imported at runtime: a `link:`-ed third-party package resolves only
its own `node_modules`, so the Host uses Node builtins/globals and the Client uses React from the
browser module table plus plain DOM/Web Audio.

## Tests

Both run with plain `node` — no network beyond loopback, no running Harness:

```bash
node --check index.js
node --check client.js
node test/host-check.mjs
node test/client-check.mjs
```

## Verification status

Verified against the running deployment (not just mocks):

- `POST /api/tts-speaker/speak` on the live Session returned `200 audio/wav` from the Fish MLIS
  endpoint with `model: fishaudio/s2-pro`, `voice: fran-english`, `language: en` and
  `FISH_API_KEY`; a missing Session returns `409 TTS_SESSION_NOT_LIVE`.
- `GET /api/tts-speaker/voice-config` returned the configured VAD values and `intentEnabled`
  without endpoints or credentials.
- `POST /api/tts-speaker/intent` returned `stop` for “stop listening now”, “that’s all for now,
  thanks”, “you can stop listening, I am done” and “turn off hands-free mode”, and `continue` for
  “what is the weather” and “please stop the timer”, using `Qwen4-35B-A3B` through the gateway.
- The served client bundle contains the two-button cell and the `tts-speaker` slot occupant is
  active in the connected page; the Host module and client revision were reloaded through the
  Plugin Manager recomposition.
- Offline tests: `node --check`, 46 Host checks, 80 client checks.

**Not verified by automation:** the actual browser microphone permission prompt, live VAD
sensitivity in the room, audio playback through the user’s speakers, and the end-to-end
speak → pause → submit → reply → listen loop require a page reload and a human test. The VAD
threshold/silence values are energy-based defaults and may need tuning for the room/microphone.

## Limitations

- **Latest reply, not a generated summary.** The plugin deliberately does not call a summarization
  model: it reads the latest completed assistant reply (cleaned of Markdown). A long reply is capped
  at `maxSpeakChars`.
- **No background playback.** The speaker is tied to the mounted Session composer; navigating away
  stops audio. The right-sidebar subagent chat has no speaker cell.
- **No replay of an old reply on reload/session return.** After reload, a session remains armed but
  speaks only the next completed reply; click the speaker to read the current reply again.
- **Energy VAD, not a learned speech detector.** The browser VAD is RMS-based with pre-roll and a
  silence window; background noise, very quiet speech, or long thinking pauses can cause missed or
  split utterances. Tune `vadThreshold`/`vadSilenceMs`/`vadMinSpeechMs`; there is no neural VAD in
  the page.
- **Audio depends on the browser's autoplay policy.** The enabling click primes Web Audio; later
  automatic Turn playback can still be blocked after a reload until the user interacts with the page.
- **Hands-free only submits a clean, idle composer.** A voice utterance is written with
  `setDraft(transcript)` and submitted immediately only when the composer has no draft, chips,
  attachments and is in the `plain` phase; otherwise hands-free refuses (before starting if the
  composer is already dirty, or at submit time if text appeared while listening), stops, and leaves
  the draft untouched. `submit()` is fire-and-forget: if the Host rejects the prompt, the transcript
  stays in the composer and the normal composer error state is the feedback. The VAD is paused while
  a turn or TTS runs, and resumed after it settles; there is no barge-in during agent execution or
  speech playback.
- **The manual microphone is separate, not a full mode lock.** The shipped mic in
  `conversation.input.activity` is not disabled or hidden while hands-free is active. Its activity
  expansion hides the ordinary toolbar controls (this cell) while recording; a `ResizeObserver` on
  our own root notices the cell being hidden and stops hands-free after ~150 ms, so the manual
  recording and voice loop do not race for long. The manual mic is not blocked outright — a true
  mode lock would require taking over the single-activity slot, which this bundle deliberately
  avoids; click the manual mic to switch to manual (hands-free stops), or stop hands-free before
  using the mic.
- **The stop-intent gate is a separate LLM request.** Every non-empty utterance costs one fast
  gateway call (`Qwen4-35B-A3B` by default) before submission; if the gateway is unavailable, the
  phrase fallback decides. Stop commands are not forwarded to the agent, so the agent never sees
  “stop listening”.
- **Hands-free needs ASR and network access.** It reuses the existing speech Remote, so the ASR
  voice-input bundle must be active; the browser must allow microphone access; TTS needs the
  configured Fish MLIS endpoint and `FISH_API_KEY`; the intent gate needs `PCAI_LLM_KEY`.
- **No auto-start on load/Session switch.** Hands-free is deliberately off until the headset button
  is clicked (microphone access never starts without a user gesture); switching Sessions releases
  the microphone and stops audio.
- **The shipped gateway `fish-s2-pro` path remains non-functional** (upstream model alias mismatch);
  the default config uses the direct Fish MLIS endpoint and `fishaudio/s2-pro`, which was verified
  live. See the caveat above.
