// Browser integration for the built original website consultation bundle.
// All replies, employees and errors are synthetic loopback HTTP fixtures.
import assert from 'node:assert/strict'
import { createServer } from 'node:http'
import { readFileSync, existsSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium } from 'playwright'

const root=path.resolve(path.dirname(fileURLToPath(import.meta.url)),'..')
const bundle=path.resolve(root,'../../corp-butler')
const calls=[]
const products={
  '88':{id:88,pkg_id:'excel-fixture',name:'Excel 读取员',artifact:'employee_pack',price:0,version:'1.1.1',license_scope_label:'企业级',compliance_status:'approved'},
  '89':{id:89,pkg_id:'second-fixture',name:'表格复核员',artifact:'employee_pack',price:0,compliance_status:'approved'},
}
const server=createServer(async(req,res)=>{
  const p=new URL(req.url,'http://localhost').pathname
  const chunks=[]
  for await(const chunk of req)chunks.push(chunk)
  const json=(data,status=200)=>{res.writeHead(status,{'Content-Type':'application/json'});res.end(JSON.stringify(data))}
  if(p==='/solutions.html'){
    res.writeHead(200,{'Content-Type':'text/html'})
    return res.end('<!doctype html><meta charset="utf-8"><div id="xc-corp-butler-root"></div><div id="xc-career-advisor"></div><script type="module" src="/corp-butler/corp-butler.js"></script>')
  }
  if(p.startsWith('/corp-butler/')){
    const file=path.resolve(bundle,p.slice('/corp-butler/'.length))
    assert.ok(file.startsWith(bundle+path.sep))
    if(!existsSync(file))return json({detail:'missing'},404)
    res.writeHead(200,{'Content-Type':({'.js':'text/javascript','.css':'text/css','.jpg':'image/jpeg','.png':'image/png','.svg':'image/svg+xml'})[path.extname(file)]||'application/octet-stream'})
    return res.end(readFileSync(file))
  }
  if(p==='/api/agent/butler/corp-chat/stream'){
    const content='推荐 [Excel 读取员](/market/catalog/88) 和 [表格复核员](/market/catalog/89)。'
    res.writeHead(200,{'Content-Type':'text/event-stream'})
    res.end('data: '+JSON.stringify({type:'result',result:{success:true,content}})+'\n\n')
    return
  }
  if(p==='/api/market/catalog/88'||p==='/api/market/catalog/89')return json(products[p.split('/').at(-1)])
  if(p.startsWith('/api/market/employees/')){
    const body=JSON.parse(Buffer.concat(chunks).toString())
    calls.push({path:p,body})
    if(p.includes('second-fixture'))return json({detail:'在线体验额度已用完'},429)
    assert.equal(p,'/api/market/employees/excel-fixture/trial-chat')
    return json({content:'本次模拟回复：已收到文件。'})
  }
  return json({detail:'fixture route unavailable'},404)
})
await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve))
const base='http://127.0.0.1:'+server.address().port
const browser=await chromium.launch({headless:true,...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?{executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE}:{})})
try {
 const page=await browser.newPage()
 await page.route('**/*',route=>route.request().url().startsWith(base)?route.continue():route.abort())
 await page.goto(base+'/solutions.html')
 await page.locator('#career-advisor-input').fill('推荐可以读取表格的员工')
 await page.locator('.career-advisor-form button[type=submit]').click()
 await page.getByRole('link',{name:'Excel 读取员',exact:true}).waitFor()
 await page.locator('#career-advisor-input').fill('尚未发送的客户草稿')
 const oldConversation=await page.locator('.career-advisor-messages').innerText()
 await page.getByRole('link',{name:'Excel 读取员',exact:true}).click()
 await page.getByRole('heading',{name:'Excel 读取员',exact:true}).waitFor()
 assert.equal(page.url(),base+'/solutions.html')
 assert.equal(calls.length,0,'opening the dialog must not send model calls')
 assert.equal(await page.locator('.advisor-catalog-dialog .trial-log').innerText(),'')
 await page.locator('#advisor-catalog-question').fill('帮我读取这个表')
 await page.locator('.advisor-catalog-dialog input[type=file]').setInputFiles({name:'fixture.csv',mimeType:'text/csv',buffer:Buffer.from('编号,数量\n1,2\n')})
 await page.locator('.advisor-catalog-dialog button[type=submit]').click()
 await page.getByText('本次模拟回复：已收到文件。',{exact:true}).waitFor()
 assert.equal(calls.length,1)
 assert.deepEqual(calls[0].body.messages,[{role:'user',content:'帮我读取这个表'}])
 assert.equal(calls[0].body.file.name,'fixture.csv')
 assert.match(calls[0].body.file.content_base64,/^data:text\/csv;base64,/)
 console.log('PASS original advisor link opens real employee dialog, no navigation or automatic send, original trial endpoint with file')
 await page.getByRole('button',{name:'关闭员工体验'}).click()
 await page.locator('.advisor-catalog-dialog').waitFor({state:'detached'})
 assert.equal(await page.locator('#career-advisor-input').inputValue(),'尚未发送的客户草稿')
 assert.equal(await page.locator('.career-advisor-messages').innerText(),oldConversation)
 await page.getByRole('link',{name:'表格复核员',exact:true}).click()
 await page.getByRole('heading',{name:'表格复核员',exact:true}).waitFor()
 await page.locator('#advisor-catalog-question').fill('测试第二员工')
 await page.locator('.advisor-catalog-dialog button[type=submit]').click()
 await page.getByRole('alert').filter({hasText:'在线体验额度已用完'}).waitFor()
 assert.equal(calls.length,2)
 assert.deepEqual(calls[1].body.messages,[{role:'user',content:'测试第二员工'}])
 assert.equal(page.url(),base+'/solutions.html')
 console.log('PASS original conversation/draft preserved, distinct employee context, real backend denial displayed without fake reply or automatic retry')
} finally {
 await browser.close()
 await new Promise(resolve=>server.close(resolve))
}
