// Offline check of the status-only bundle: one Host apply() registers only the
// status route, the browser bundle registers once under the package name, and
// the manifest carries no connector half.
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { apply, inject } from '../index.js'

const here = path.dirname(fileURLToPath(import.meta.url))
const root = path.dirname(here)
const results = []
let failed = 0
const check = (name, fn) => {
  try {
    const problem = fn()
    if (problem) {
      failed += 1
      results.push('FAIL ' + name + ': ' + problem)
      return
    }
    results.push('ok   ' + name)
  } catch (error) {
    failed += 1
    results.push('FAIL ' + name + ': ' + error.message)
  }
}

check('host declares the services the status half needs', () => {
  if (!inject.includes('connection')) return 'connection missing'
  if (!inject.includes('tools')) return 'tools missing'
})

const routes = []
const ctx = {
  effect(fn) {
    return fn()
  },
  get() {
    return undefined
  },
  logger: { debug() {}, info() {}, warn() {}, error() {} },
  connection: { fetch: { register(route) { routes.push(route); return () => {} } } },
  tools: { schemas: () => [] },
}

check('one apply() registers only the status route', () => {
  apply(ctx, {})
  const paths = routes.map((route) => route.path)
  if (paths.length !== 1) return 'expected 1 route, got ' + JSON.stringify(paths)
  if (paths[0] !== '/api/mcp-status') return 'unexpected route ' + paths[0]
  if (!Array.isArray(routes[0].methods) || routes[0].methods[0] !== 'GET') return 'status route is not GET'
})

check('manifest is status-only', () => {
  const manifest = JSON.parse(fs.readFileSync(path.join(root, 'package.json'), 'utf8'))
  if (!manifest.exports || manifest.exports['./client'] !== './client.js') return 'client export missing'
  if (!manifest.exports['./locale/*.json']) return 'locale export missing'
  if (!manifest.exports['./icon']) return 'icon export missing'
  const files = Array.isArray(manifest.files) ? manifest.files : []
  if (files.some((entry) => entry.includes('servers'))) return 'connector files still listed'
  if (files.some((entry) => entry.includes('scripts'))) return 'compose scripts still listed'
  const clientInject = manifest.dsh?.client?.inject ?? []
  if (clientInject.includes('@deepseek-ai/dsh-client-ui-settings')) return 'settings client inject still listed'
})

check('client bundle registers once under the bundle name', () => {
  const client = fs.readFileSync(path.join(root, 'client.js'), 'utf8')
  const loads = client.match(/__ModuleLoader__\.load\(/g) ?? []
  if (loads.length !== 1) return 'expected 1 module registration, got ' + loads.length
  if (!client.includes("id: '@local/dsh-mcp'")) return 'the registration id is not the bundle name'
})

check('client bundle renders only the status chip', () => {
  const client = fs.readFileSync(path.join(root, 'client.js'), 'utf8')
  if (!client.includes("'mcp-status'")) return 'status locale namespace missing'
  if (!client.includes("'conversation.composer.dock'")) return 'composer dock slot missing'
  if (client.includes("'mcp-servers'")) return 'connector locale namespace still present'
})

check('bundle patch inserts exactly one status row', () => {
  const patch = fs.readFileSync(path.join(root, 'cordis.patch.yml'), 'utf8')
  const ids = patch.match(/^\s+- id:/gm) ?? []
  if (ids.length !== 1) return 'expected one inserted row, got ' + ids.length
  if (!patch.includes("name: '@local/dsh-mcp'")) return 'row does not name the bundle'
})

check('runtime resources exist', () => {
  for (const file of ['index.js', 'client.js', 'cordis.patch.yml', 'icon.svg', 'locale/en.json', 'locale/zh.json']) {
    if (!fs.existsSync(path.join(root, file))) return file + ' missing'
  }
})

for (const line of results) console.log(line)
console.log('')
console.log('bundle-check: ' + (results.length - failed) + '/' + results.length + ' checks passed')
process.exitCode = failed === 0 ? 0 : 1
