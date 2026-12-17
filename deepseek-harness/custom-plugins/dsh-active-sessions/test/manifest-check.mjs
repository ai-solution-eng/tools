// Offline check for the bundle manifest, metadata, icon, and patch row.
// Run with `node test/manifest-check.mjs`.
import assert from 'node:assert/strict'
import { existsSync, readFileSync, statSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'

const root = join(dirname(fileURLToPath(import.meta.url)), '..')
const manifest = JSON.parse(readFileSync(join(root, 'package.json'), 'utf8'))
assert.equal(manifest.name, '@local/dsh-active-sessions')
assert.equal(manifest.type, 'module')
assert.equal(manifest.exports['./client'], './client.js')
assert.equal(manifest.exports['./locale/*.json'], './locale/*.json')
assert.equal(manifest.exports['./icon'], './icon.svg')
assert.equal(manifest.dsh.bundle.patch, './cordis.patch.yml')
assert.equal(manifest.dsh.client.platform, 'web')
assert.ok(manifest.dsh.client.inject.includes('@deepseek-ai/dsh-client-ui-workspace'))
assert.match(manifest.engines.dsh, /0\.3\.0-rc\.4/)

for (const file of [
  'index.js', 'client.js', 'cordis.patch.yml', 'icon.svg', 'locale/en.json', 'locale/zh.json',
  'SETUP.md', 'ui-workspace-virtual-sections.patch', 'apply-and-build.sh',
]) {
  assert.ok(existsSync(join(root, file)), `missing ${file}`)
  assert.ok(manifest.files.some(entry => {
    if (entry.endsWith('/*.json')) return file.startsWith(entry.slice(0, -'*.json'.length))
    if (entry.endsWith('/*.mjs')) return file.startsWith(entry.slice(0, -'*.mjs'.length))
    return entry === file
  }), `${file} is not covered by package.json files[]`)
}

const patch = readFileSync(join(root, 'cordis.patch.yml'), 'utf8')
assert.match(patch, /- insert:/)
assert.match(patch, /id: active-sessions/)
assert.match(patch, /name: '@local\/dsh-active-sessions'/)

for (const locale of ['en', 'zh']) {
  const meta = JSON.parse(readFileSync(join(root, 'locale', `${locale}.json`), 'utf8'))
  assert.ok(meta.meta?.title?.trim(), `${locale} title is empty`)
  assert.ok(meta.meta?.description?.trim(), `${locale} description is empty`)
}

const icon = readFileSync(join(root, 'icon.svg'), 'utf8')
assert.match(icon.trimStart(), /^<svg\b/)
assert.match(icon, /<\/svg>\s*$/)
assert.ok(statSync(join(root, 'icon.svg')).size <= 256 * 1024, 'icon exceeds 256 KiB')

const index = readFileSync(join(root, 'index.js'), 'utf8')
assert.match(index, /export function apply/)

const sourcePatch = readFileSync(join(root, 'ui-workspace-virtual-sections.patch'), 'utf8')
assert.match(sourcePatch, /packages\/client\/ui-workspace\/src\/client\/sections\.ts/)
assert.match(sourcePatch, /registerSection/)
console.log('manifest-check: ok')
