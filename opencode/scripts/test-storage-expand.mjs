#!/usr/bin/env node
// Regression tests for the Data Manager self-service personal-workspace
// expansion: storage payload (expandable/maxGi), ?refresh=1 cache bypass, the
// env-driven cap default, and the rendered UI controls/endpoint call.
//
// The Data Manager is a rendered ConfigMap subPath mount, so these tests run
// against the RENDERED data_manager.mjs / data_manager.html (extracted by
// scripts/test-security-hardening.sh). The mjs is loaded with fsp.statfs
// stubbed and server.listen disabled.
import fs from 'node:fs'
import path from 'node:path'
import { pathToFileURL } from 'node:url'
import vm from 'node:vm'

const dmSrcPath = process.argv[2]
const dmHtmlPath = process.argv[3]
if (!dmSrcPath || !dmHtmlPath) {
  console.error('usage: test-storage-expand.mjs <rendered-data_manager.mjs> <rendered-data_manager.html>')
  process.exit(2)
}

const fails = []
function check(cond, msg) { if (!cond) fails.push(msg) }
function eq(a, b, msg) { if (a !== b) fails.push(msg + ': got ' + JSON.stringify(a) + ', want ' + JSON.stringify(b)) }

const GIB = 1024 ** 3
let statfsTotals = {
  '/workspace/personal': 5 * GIB,
  '/workspace/shared': 20 * GIB,
  '/var/opencode/home/.config': 2 * GIB,
  '/var/opencode': 2 * GIB,
}
globalThis.__statfs = async (p) => {
  const total = statfsTotals[p]
  if (total === undefined) throw new Error('ENOENT: ' + p)
  const bsize = 4096
  const blocks = Math.round(total / bsize)
  const usedBlocks = Math.round((total * 0.05) / bsize)
  const free = blocks - usedBlocks
  return { bsize, blocks, bfree: free, bavail: free, files: 1000, ffree: 900 }
}

const source = fs.readFileSync(dmSrcPath, 'utf8')
if (!source.includes('fsp.statfs(')) throw new Error('data_manager.mjs changed: fsp.statfs not found')
if (!source.includes('server.listen(PORT, HOST, () => {')) throw new Error('data_manager.mjs changed: server.listen not found')
let transformed = source.replaceAll('fsp.statfs(', 'globalThis.__statfs(')
transformed = transformed.replace('server.listen(PORT, HOST, () => {', 'if (false) server.listen(PORT, HOST, () => {')
transformed += '\nexport { handleStorage, MAX_WORKSPACE_GI, ROOTS }\n'
const testable = path.join(path.dirname(dmSrcPath), 'data_manager-testable.mjs')
fs.writeFileSync(testable, transformed)

function makeRes() {
  return {
    statusCode: null,
    body: '',
    writeHead(code) { this.statusCode = code },
    end(chunk) { if (chunk !== undefined) this.body += String(chunk) },
  }
}
function makeUrl(q = '') { return new URL('http://internal/data-manager/api/storage' + q) }
async function getStorage(mod, q = '') {
  const res = makeRes()
  await mod.handleStorage({}, res, makeUrl(q))
  if (res.statusCode !== 200) throw new Error('handleStorage returned ' + res.statusCode + ': ' + res.body)
  return JSON.parse(res.body)
}

// 1) DATA_MANAGER_MAX_WORKSPACE_GI is honored; personal row is expandable and
//    carries maxGi; shared/config/state rows are unchanged.
process.env.DATA_MANAGER_MAX_WORKSPACE_GI = '37'
const mod = await import(pathToFileURL(testable).href + '?run=env')
eq(mod.MAX_WORKSPACE_GI, 37, 'MAX_WORKSPACE_GI honors DATA_MANAGER_MAX_WORKSPACE_GI')
let payload = await getStorage(mod)
check(Array.isArray(payload) && payload.length === 4, 'storage payload has the four base roots')
const personal = payload.find((i) => i.key === 'personal')
const shared = payload.find((i) => i.key === 'shared')
check(!!personal, 'payload has a personal row')
eq(personal && personal.expandable, true, 'personal row expandable:true')
eq(personal && personal.maxGi, 37, 'personal row maxGi from env')
eq(personal && personal.total, 5 * GIB, 'personal total bytes')
check(!!shared && !('expandable' in shared) && !('maxGi' in shared), 'shared row must not be expandable / carry maxGi')
for (const item of payload.filter((i) => i.key !== 'personal')) {
  check(!('expandable' in item) && !('maxGi' in item), 'non-personal row ' + item.key + ' must not be expandable')
}

// 2) ?refresh=1 bypasses the short storage cache; normal reads stay cached;
//    the refresh also updates the cache for subsequent normal reads.
statfsTotals['/workspace/personal'] = 10 * GIB
const cached = await getStorage(mod)
eq(cached.find((i) => i.key === 'personal').total, 5 * GIB, 'normal read within the cache window serves cached storage')
const refreshed = await getStorage(mod, '?refresh=1')
eq(refreshed.find((i) => i.key === 'personal').total, 10 * GIB, '?refresh=1 bypasses the storage cache')
eq(refreshed.find((i) => i.key === 'personal').maxGi, 37, 'refreshed personal row keeps maxGi')
const afterRefresh = await getStorage(mod)
eq(afterRefresh.find((i) => i.key === 'personal').total, 10 * GIB, 'refresh updates the cache for later reads')

// 3) Default cap is 50 when the env is absent (and when it is invalid).
delete process.env.DATA_MANAGER_MAX_WORKSPACE_GI
statfsTotals['/workspace/personal'] = 5 * GIB
const modDefault = await import(pathToFileURL(testable).href + '?run=default')
eq(modDefault.MAX_WORKSPACE_GI, 50, 'MAX_WORKSPACE_GI defaults to 50 when the env is absent')
const defPayload = await getStorage(modDefault)
eq(defPayload.find((i) => i.key === 'personal').maxGi, 50, 'personal row maxGi defaults to 50')
eq(defPayload.find((i) => i.key === 'personal').expandable, true, 'personal row is expandable under the default cap')
process.env.DATA_MANAGER_MAX_WORKSPACE_GI = 'not-a-number'
const modBad = await import(pathToFileURL(testable).href + '?run=invalid')
eq(modBad.MAX_WORKSPACE_GI, 50, 'invalid DATA_MANAGER_MAX_WORKSPACE_GI falls back to 50')

// 4) UI controls / endpoint call / refresh / disabled state / toast / hints.
const html = fs.readFileSync(dmHtmlPath, 'utf8')
const need = [
  ['function storageExpandRow(item)', 'UI defines the expand-row builder'],
  ["if (item.key === 'personal' && item.expandable && Number(item.maxGi) > 0)", 'UI renders the expand row for the personal item only'],
  ["input.type = 'number'", 'UI uses a number input for GiB'],
  ["button.textContent = 'Expand'", 'UI labels the action button Expand'],
  ['Math.min(maxGi, currentGi + 5)', 'UI defaults the input to min(maxGi, currentGi + 5)'],
  ["api('/storage/expand'", 'UI posts to the root-relative /storage/expand endpoint'],
  ["method: 'POST'", 'UI posts with POST'],
  ["'Content-Type': 'application/json'", 'UI sends the JSON content type'],
  ['JSON.stringify({ sizeGi })', 'UI sends only sizeGi in the body'],
  ["api('/storage' + (refresh ? '?refresh=1' : ''))", 'loadStorage(refresh) appends ?refresh=1'],
  ['loadStorage(true)', 'UI triggers a refreshing loadStorage after expand'],
  ['}, 4000)', 'UI refreshes the panel after ~4s'],
  ['}, 10000)', 'UI refreshes the panel again after ~10s'],
  ['button.disabled = true', 'UI disables the button while in flight'],
  ['input.disabled = true', 'UI disables the input while in flight'],
  ["toast('Expand failed: ' + e.message, 'error')", 'UI surfaces failures via toast'],
  ["'success')", 'UI surfaces success via toast'],
  ['increase only; up to ', 'UI shows the increase-only hint'],
  ['resize may take a few seconds', 'UI shows the resize wait hint'],
  ['.si-expand {', 'UI ships CSS for the expand row'],
  ["input.id = 'storage-expand-gi'", 'UI gives the GiB input a stable id'],
]
for (const [needle, msg] of need) check(html.includes(needle), msg)
check(html.includes('!/^\\d+$/.test(raw)'), 'UI validates whole-GiB input')
check(html.includes('sizeGi <= currentGi || sizeGi > maxGi'), 'UI enforces > current and <= max before posting')
check(html.includes('input.min = String(currentGi + 1)') && html.includes('input.max = String(maxGi)'), 'UI bounds the number input')

// Every inline script in the rendered page must at least parse (catches a
// broken edit inside the giant ConfigMap HTML literal).
const scriptRe = /<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/gi
let match
let inlineCount = 0
while ((match = scriptRe.exec(html))) {
  inlineCount++
  try {
    new vm.Script(match[1], { filename: 'data_manager.html#inline-' + inlineCount })
  } catch (e) {
    fails.push('inline script #' + inlineCount + ' does not parse: ' + e.message)
  }
}
check(inlineCount > 0, 'data_manager.html contains inline scripts')
check(html.includes('async function loadStorage(refresh)'), 'loadStorage accepts a refresh flag')
check(html.includes(".si-expand-hint"), 'UI ships the expand hint style')

if (fails.length) {
  console.error('FAILURES:')
  for (const f of fails) console.error(' - ' + f)
  process.exit(1)
}
console.log('PASS: Data Manager storage payload (expandable/maxGi), ?refresh=1 cache bypass, default 50 cap, UI expand controls/endpoint call (' + inlineCount + ' inline scripts parse)')
