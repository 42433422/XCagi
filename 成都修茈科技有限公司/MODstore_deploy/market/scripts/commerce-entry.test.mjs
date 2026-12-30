// Run after npm run build. All auth, sign, checkout and payment responses below
// are synthetic and confined to loopback. No actual third-party payment.
import assert from 'node:assert/strict'
import { createServer } from 'node:http'
import { readFileSync, existsSync, statSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium } from 'playwright'

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const dist = path.join(root, 'dist')
const line = readFileSync(path.join(root, 'nginx.conf'), 'utf8').split('\n').find(value => value.includes('location ~ ^/market/(account-plans'))
const commerce = new RegExp(line.trim().slice('location ~ '.length, -2).trim())
const plans = [
  { id: 'saas-trial-30', name: '30 天企业体验', price: 99, amount_cents: 9900, license_type: 'trial', duration_days: 30, features: ['企业版'] },
  { id: 'saas-permanent-standard', name: '企业永久买断', price: 3000, amount_cents: 300000, license_type: 'permanent', features: ['标准版'] },
]
const products = [
  { id: 1, pkg_id: 'excel-fixture', name: '测试表格员工', version: '1.0', description: '表格处理', industry: '通用', price: 0 },
  { id: 2, pkg_id: 'inventory-fixture', name: '测试库存员工', version: '1.0', description: '库存处理', industry: '制造业', price: 89 },
]
let paid = false, signs = 0, checkouts = 0, activePlan = null
let order = null
const server = createServer(async (req, res) => {
  const url = new URL(req.url, 'http://localhost')
  const p = url.pathname
  const body = []
  for await (const chunk of req) body.push(chunk)
  const json = (data, status=200) => { res.writeHead(status, {'Content-Type':'application/json'}); res.end(JSON.stringify(data)) }
  if (p === '/api/market/catalog') return json({items:products})
  if (p === '/api/market/catalog/1') return json({...products[0], capabilities:[{label:'原详情能力'}]})
  if (p === '/api/payment/account-plans') return json({plans, commercial_terms:{customization_from_cents:99900}})
  if (p === '/api/auth/login') return json({access_token:'synthetic-buyer-token',refresh_token:'synthetic-refresh'})
  if (p === '/fhd-api/api/auth/login') return json({ok:true})
  if (p.startsWith('/api/')) {
    if (req.headers.authorization !== 'Bearer synthetic-buyer-token') return json({detail:'此订单不属于你'}, 403)
    if (p === '/api/auth/me') return json({id:9, username:'fixture-buyer', email:'buyer@example.invalid', is_admin:false})
    if (p === '/api/payment/my-plan') return json({membership:{tier:'free'}})
    if (p === '/api/account/bootstrap') return json({user:{email:'buyer@example.invalid'}, account:{active_plan_id:activePlan}})
    const submitted = body.length ? JSON.parse(Buffer.concat(body).toString()) : {}
    if (p === '/api/payment/sign-checkout') {
      signs++
      const plan = plans.find(row => row.id===submitted.plan_id)
      assert.ok(plan)
      assert.equal(submitted.total_amount,0,'client must use server price; never supply price')
      order={out_trade_no:'FIXTURE-ORDER',subject:plan.name,total_amount:plan.price,plan_id:plan.id,order_kind:'plan',status:'pending',created_at:new Date().toISOString(),pay_channel:'alipay'}
      await new Promise(resolve => setTimeout(resolve,200))
      return json({plan_id:plan.id,total_amount:plan.price,item_id:0,subject:plan.name,wallet_recharge:false,request_id:'fixture-checkout',timestamp:1,signature:'fixture-only'})
    }
    if (p === '/api/payment/checkout') {
      checkouts++
      assert.equal(submitted.total_amount,order.total_amount)
      assert.equal(submitted.plan_id,order.plan_id)
      assert.equal(submitted.request_id,'fixture-checkout')
      assert.equal(submitted.currency,'cny')
      return json({ok:true,type:'precreate',order_id:order.out_trade_no})
    }
    if (p === '/api/payment/query/FIXTURE-ORDER') return json({...order,status:paid?'paid':'pending'})
    if (p.startsWith('/api/payment/query/')) return json({detail:'此订单不属于你'},404)
    return json({detail:'fixture route missing'},404)
  }
  let file
  if (commerce.test(p)) file=path.join(dist,'commerce.html')
  else if (p.startsWith('/market/')) {
    const candidate=path.resolve(dist,p.slice('/market/'.length))
    assert.ok(candidate===dist || candidate.startsWith(dist+path.sep))
    file=existsSync(candidate)&&statSync(candidate).isFile()?candidate:path.join(dist,'index.html')
  } else {res.writeHead(404);return res.end()}
  const type=({'.html':'text/html','.js':'text/javascript','.css':'text/css','.jpg':'image/jpeg','.png':'image/png','.svg':'image/svg+xml'})[path.extname(file)]||'application/octet-stream'
  res.writeHead(200,{'Content-Type':type});res.end(readFileSync(file))
})
await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve))
const base='http://127.0.0.1:'+server.address().port
const browser = await chromium.launch({headless:true, ...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?{executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE}:{})})
try {
  const page = await browser.newPage()
  await page.route('**/*',route=>route.request().url().startsWith(base)?route.continue():route.abort())
  await page.goto(base+'/market/')
  await page.locator('.emp-card').first().waitFor()
  assert.equal(await page.locator('.emp-card').count(),2)
  await page.locator('[data-category="office"]').click()
  assert.equal(await page.locator('.emp-card').count(),1)
  await page.locator('[data-action="details"]').click()
  await page.getByText('原详情能力',{exact:true}).waitFor()
  assert.equal(await page.locator('#app').count(),0)
  console.log('PASS original market catalog, category, actual detail')
  await page.goto(base+'/market/account-plans?plan=saas-trial-30&source=official-site')
  await page.locator('.license-card').waitFor()
  assert.match(await page.locator('.license-card').innerText(),/99/)
  assert.equal(await page.locator('.emp-card').count(),0)
  await page.locator('.license-card button').click()
  await page.locator('#login-username').waitFor()
  assert.match(page.url(),/redirect=.*saas-trial-30/)
  assert.equal(checkouts,0)
  console.log('PASS original 99 plan and exact login return, no automatic order')
  await page.locator('#login-username').fill('fixture-buyer')
  await page.locator('#login-password').fill('fixture-password')
  await page.locator('form button').click()
  await page.locator('.license-card button:not([disabled])').waitFor()
  assert.match(page.url(),/saas-trial-30/)
  await page.locator('.license-card button').dblclick()
  await page.getByText('FIXTURE-ORDER',{exact:true}).waitFor()
  assert.equal(signs,1);assert.equal(checkouts,1)
  assert.match(await page.locator('.order-info').innerText(),/99/)
  paid=true
  await page.getByText('付款已确认',{exact:true}).waitFor({timeout:10000})
  console.log('PASS original sign/checkout mount, one order on double click, simulated paid readback')
  await page.goto(base+'/market/checkout/ANOTHER-OWNER')
  await page.getByText('此订单不属于你',{exact:true}).waitFor()
  console.log('PASS wrong-order access error')
  await page.goto(base+'/market/account-plans?plan=saas-permanent-standard&source=official-site')
  await page.locator('.license-card--standard').waitFor()
  assert.match(await page.locator('.license-card--standard').innerText(),/3,000|3000/)
  activePlan='saas-permanent-standard'
  await page.reload()
  await page.getByText('已开通永久使用，无需重复购买软件或体验。',{exact:true}).waitFor()
  assert.equal(await page.locator('.license-card button:enabled').count(),0)
  assert.equal(checkouts,1)
  console.log('PASS original 3000 plan, permanent owner cannot repurchase')
} finally {
  await browser.close()
  await new Promise(resolve=>server.close(resolve))
}
