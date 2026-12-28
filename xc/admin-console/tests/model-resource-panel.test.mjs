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
const modView = path.resolve(root, '../mods/tools/xcagi-ai-quota-manager/frontend/views')
const { quotaRingModel } = load(fs.readFileSync(path.join(modView,'quotaRingModel.ts'),'utf8'))
function loadVue(file, api) {
  const {descriptor, errors} = parse(fs.readFileSync(file,'utf8'), {filename:file}); assert.deepEqual(errors, [])
  const script=compileScript(descriptor,{id:file,inlineTemplate:true})
  return load(script.content, name => name === 'vue' ? vue : name === '@/api/core' ? api : name.endsWith('.css') ? {} : name.endsWith('quotaRingModel') ? {quotaRingModel} : name.endsWith('.vue') ? {__esModule:true,default:loadVue(path.resolve(path.dirname(file),name),api)} : req(name)).default
}
const known = (remaining, limit=100) => ({
  label: '5小时', unit:'Credit', remaining, used:limit-remaining, limit,
  sampled_at:'2026-12-29T00:00:00Z', resets_at:'2026-12-29T05:00:00Z',
  verified:true, refresh_window:'5h',
})
test('quota rings use verified same-unit numbers and do not fabricate unknown values', () => {
  assert.equal(quotaRingModel(known(100)).percent, 100)
  assert.equal(quotaRingModel(known(100)).color, 'var(--admin-primary,var(--xc-color-primary))')
  assert.equal(quotaRingModel(known(20)).color, 'var(--admin-warning-text,var(--xc-color-warning))')
  assert.equal(quotaRingModel(known(2)).color, 'var(--admin-danger-text,var(--xc-color-danger))')
  assert.equal(quotaRingModel(known(0)).percent, 0)
  for (const w of [known(0,0), {...known(90),verified:false}, {...known(90),remaining:null},
    {...known(90),used:99}, {...known(90),sampled_at:null}]) {
    assert.equal(quotaRingModel(w).percent, null)
  }
})

test('real Vue component renders multiple independent windows, accessible unknown and no stale data after denial', async () => {
  const file = path.join(root, 'src/components/admin/AdminModelResourcesPanel.vue')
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
  const component = loadVue(file, api)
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
  assert.match(fs.readFileSync(path.join(modView,'ModelResourcesView.vue'),'utf8'),/quotaRingModel\(window\)\.color/)
  assert.match(fs.readFileSync(path.join(modView,'model-resources.css'),'utf8'),/minmax\(min\(100%,220px\),1fr\)/)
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


test('customer wrapper only uses own Mod status and never presents admin payload', async () => {
  let seen = 0
  let payload = { success: true, scope: 'customer_byok', sampled_at: '2026-12-29T00:00:00Z',
    providers: [{ provider: 'moonshot', sample_tokens: null, quota_windows: [], estimated_work_seconds: null }],
    ledger: { total_tokens: 99999999 }, task_budget: { remaining_cost_units: 12345 } }
  const sdk = { signal: new AbortController().signal, request: async (path, init) => {
    assert.equal(path, '/status'); assert.equal(init.method, 'GET'); seen++
    return { ok: true, json: async () => payload }
  }}
  const view = loadVue(path.join(modView, 'CustomerModelResourcesView.vue'), null)
  const host = document.createElement('div'); document.body.appendChild(host)
  const app = vue.createApp(view, { sdk }); app.mount(host)
  await new Promise(resolve=>setTimeout(resolve,0)); await vue.nextTick()
  assert.match(host.textContent, /moonshot/)
  assert.doesNotMatch(host.textContent, /99,999,999|12,345|平台经营/)
  payload = { ...payload, scope: 'platform_admin' }
  host.querySelector('button').click(); await new Promise(resolve=>setTimeout(resolve,0)); await vue.nextTick()
  assert.doesNotMatch(host.textContent, /moonshot/)
  assert.match(host.textContent, /自有模型状态暂不可用/)
  assert.equal(seen,2)
  app.unmount(); host.remove()
})
