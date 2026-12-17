// Offline check for the Active Sessions browser half: loads client.js with a
// stubbed Module Loader, applies it to a fake Cordis context, and exercises the
// registered selector's ordering and guards. Run with `node test/section-check.mjs`.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { dirname, join } from 'node:path'

const here = dirname(fileURLToPath(import.meta.url))
const clientPath = join(here, '..', 'client.js')

let loaded
globalThis.window = {
  __ModuleLoader__: {
    load(definition) {
      loaded = definition
    },
  },
}
await import(`${pathToFileURL(clientPath).href}?check=${String(Date.now())}`)
assert.equal(loaded?.id, '@local/dsh-active-sessions')
assert.equal(typeof loaded.factory, 'function')

const plugin = loaded.factory(() => {
  throw new Error('the section plugin should not require any browser module')
})
assert.deepEqual(plugin.inject, ['uiWorkspace', 'locale'])

const node = (id, overrides = {}) => ({
  id,
  title: id,
  blank: false,
  running: false,
  runningSubagentCount: 0,
  completed: false,
  failed: false,
  pinned: false,
  archived: false,
  updatedAt: 0,
  ...overrides,
})

function mountPlugin(uiWorkspace = { registerSection: captureSection }) {
  const effects = []
  const locales = []
  const translations = {
    en: { 'section.label': 'Active Sessions' },
    zh: { 'section.label': '活跃会话' },
  }
  let activeLocale = 'en'
  const ctx = {
    effect(effect, label) {
      const dispose = effect()
      effects.push({ label, dispose })
      return dispose
    },
    locale: {
      register(namespace, dictionaries) {
        locales.push({ namespace, dictionaries })
        return () => {}
      },
      bind(namespace) {
        return key => translations[activeLocale][key] ?? key
      },
    },
    uiWorkspace,
  }
  return {
    ctx,
    effects,
    locales,
    setLocale(locale) { activeLocale = locale },
  }
}

const captured = []
function captureSection(section) {
  captured.push(section)
  return () => {
    const index = captured.indexOf(section)
    if (index !== -1) captured.splice(index, 1)
  }
}

{
  const harness = mountPlugin()
  plugin.apply(harness.ctx)
  assert.equal(captured.length, 1)
  const section = captured[0]
  assert.equal(section.id, 'active-sessions')
  assert.equal(section.order, -100)
  assert.equal(section.label(), 'Active Sessions')
  harness.setLocale('zh')
  assert.equal(section.label(), '活跃会话')
  assert.equal(harness.locales.length, 1)
  assert.equal(harness.locales[0].namespace, 'active-sessions')
  assert.deepEqual(Object.keys(harness.locales[0].dictionaries), ['en', 'zh'])

  const sessions = [
    node('run', { running: true, updatedAt: 10 }),
    node('child', { runningSubagentCount: 1, updatedAt: 20 }),
    node('run-pinned', { running: true, pinned: true, updatedAt: 1 }),
    node('waiting-running', {
      running: true,
      pendingInteraction: 'approval',
      updatedAt: 30,
    }),
    node('waiting-done', {
      completed: true,
      pendingInteraction: 'question',
      updatedAt: 40,
    }),
    node('failed', { completed: true, failed: true, updatedAt: 50 }),
    node('green-new', { completed: true, updatedAt: 60 }),
    node('green-old', { completed: true, updatedAt: 55 }),
    node('green-pinned', { completed: true, pinned: true, updatedAt: 1 }),
    node('green-tie-b', { completed: true, updatedAt: 70 }),
    node('green-tie-a', { completed: true, updatedAt: 70 }),
    node('idle', { updatedAt: 999 }),
    node('blank', { blank: true, completed: true }),
    node('archived', { archived: true, completed: true }),
  ]
  assert.deepEqual(
    section.select({ sessions }),
    [
      'run-pinned', 'child', 'run',
      'waiting-done', 'waiting-running',
      'failed',
      'green-pinned', 'green-tie-a', 'green-tie-b', 'green-new', 'green-old',
    ],
  )
  harness.effects[1].dispose()
  assert.equal(captured.length, 0)
}

{
  const warnings = []
  const originalWarn = console.warn
  console.warn = (...args) => { warnings.push(args.join(' ')) }
  try {
    const harness = mountPlugin({})
    plugin.apply(harness.ctx)
    assert.equal(warnings.length, 1)
    assert.match(warnings[0], /registerSection/)
    assert.equal(harness.effects.length, 0)
    assert.equal(harness.locales.length, 0)
  } finally {
    console.warn = originalWarn
  }
}

const source = readFileSync(clientPath, 'utf8')
assert.match(source, /window\.__ModuleLoader__\.load\(/)
assert.match(source, /id: '@local\/dsh-active-sessions'/)
console.log('section-check: ok')
