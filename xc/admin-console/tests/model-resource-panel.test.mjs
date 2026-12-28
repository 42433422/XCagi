import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'
import test from 'node:test'

const root = fileURLToPath(new URL('..', import.meta.url))
const deps = process.env.XCAGI_ADMIN_TEST_NODE_MODULES || path.join(root, '../frontend/node_modules')
const req = createRequire(path.join(deps, '.xcagi-admin-test.cjs'))
const ts = req('typescript')
const { JSDOM } = req('jsdom')
const dom = new JSDOM('<!doctype html><html><body></body></html>')
for (const key of ['window', 'document', 'Element', 'HTMLElement', 'SVGElement', 'Node']) {
  globalThis[key] = key === 'window' ? dom.window : dom.window[key]
}
const vue = req('vue')
const { parse, compileScript } = req('@vue/compiler-sfc')
function load(source, resolve = req) {
  const code = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, esModuleInterop: true },
  }).outputText
  const mod = { exports: {} }
  new Function('require', 'module', 'exports', code)(resolve, mod, mod.exports)
  return mod.exports
}
const { quotaRingModel } = load(fs.readFileSync(path.join(root,'src/utils/quotaRingModel.ts'),'utf8'))
const known = (remaining, limit=100) => ({
  label: '5小时', unit:'Credit', remaining, used:limit-remaining, limit,
  sampled_at:'2026-12-29T00:00:00Z', resets_at:'2026-12-29T05:00:00Z',
  verified:true, refresh_window:'5h',
})
test('quota rings use verified same-unit numbers and do not fabricate unknown values', () => {
  assert.equal(quotaRingModel(known(100)).percent, 100)
  assert.equal(quotaRingModel(known(100)).color, 'var(--admin-primary)')
  assert.equal(quotaRingModel(known(20)).color, 'var(--admin-warning-text)')
  assert.equal(quotaRingModel(known(2)).color, 'var(--admin-danger-text)')
  assert.equal(quotaRingModel(known(0)).percent, 0)
  for (const w of [known(0,0), {...known(90),verified:false}, {...known(90),remaining:null},
    {...known(90),used:99}, {...known(90),sampled_at:null}]) {
    assert.equal(quotaRingModel(w).percent, null)
  }
})

test('real Vue component renders multiple independent windows, accessible unknown and no stale data after denial', async () => {
  const file = path.join(root, 'src/components/admin/AdminModelResourcesPanel.vue')
  const source = fs.readFileSync(file, 'utf8')
  const {descriptor, errors} = parse(source, {filename:file})
  assert.deepEqual(errors, [])
  const script = compileScript(descriptor, {id:'model-resource-panel', inlineTemplate:true})
  let response = {
    success:true, scope:'platform_admin', sampled_at:'2026-12-29T00:00:00Z',
    ledger:{total_tokens:125, prompt_tokens:100, completion_tokens:25},
    task_budget:{remaining_cost_units:null},
    providers:[
      {provider:'fixture A',sample_tokens:100,quota_windows:[known(100),{...known(0),label:'周'}],estimated_work_seconds:null},
      {provider:'fixture B',sample_tokens:null,quota_windows:[],estimated_work_seconds:null},
    ],
  }
  const api = {get: async endpoint => { assert.equal(endpoint,'/api/xcmax/admin/model-resources'); if (!response) throw new Error('403'); return response }}
  const component = load(script.content, name => name === 'vue' ? vue
    : name === '@/api/core' ? api : name.endsWith('quotaRingModel') ? {quotaRingModel} : req(name)).default
  const host = document.createElement('div')
  document.body.appendChild(host)
  const mounted = vue.createApp(component).mount(host)
  await new Promise(resolve=>setTimeout(resolve,0))
  await vue.nextTick()
  assert.equal(host.querySelectorAll('svg[role=img]').length,2)
  assert.equal(host.querySelectorAll('svg[aria-label="剩余 100%"] circle').length,2)
  assert.equal(host.querySelectorAll('svg[aria-label="剩余 0%"] circle').length,1)
  assert.equal(host.querySelectorAll('[aria-label="余额未知"]').length,1)
  assert.match(host.textContent,/fixture A/)
  assert.match(host.textContent,/fixture B/)
  assert.match(host.textContent,/不是供应商余额/)
  assert.match(source,/var\(--admin-primary|quotaRingModel\(window\)\.color/)
  assert.match(source,/minmax\(min\(100%,220px\),1fr\)/)
  response = null
  host.querySelector('button').click()
  await new Promise(resolve=>setTimeout(resolve,0))
  await vue.nextTick()
  assert.equal(host.querySelectorAll('svg[role=img]').length,0)
  assert.doesNotMatch(host.textContent,/fixture A/)
  assert.match(host.textContent,/管理员登录/)
  mounted.$.appContext.app.unmount()
  host.remove()
})
