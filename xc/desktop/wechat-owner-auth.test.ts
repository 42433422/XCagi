import { describe, expect, it } from 'vitest'
import { receptionCookie, receptionOwner, sameReceptionOwner } from './wechat-owner-auth'
const resp = (kind='admin', local='owner-a', tenant='tenant-a', market='market-a') =>
  ({ success:true, data:{ account_kind:kind, local_user_id:local, tenant_id:tenant, market_user_id:market, market_is_admin:kind==='admin', impersonating_market_user_id:null } })
const cookies = [{name:'session_id',value:'fiction-enterprise'}, {name:'admin_session_id',value:'fiction-admin'},{name:'csrf_token',value:'fiction-csrf'}]
describe('reception identity binding',()=>{
 it('selects exact shell regardless of cookie order',()=>{
  expect(receptionCookie('admin',cookies).sid).toBe('fiction-admin')
  expect(receptionCookie('enterprise',[...cookies].reverse()).sid).toBe('fiction-enterprise')
 })
 it('rejects logout or ambiguous cookie',()=>{
  expect(()=>receptionCookie('admin', cookies.filter(c=>c.name!=='admin_session_id'))).toThrow()
  expect(()=>receptionCookie('admin',[...cookies,cookies[1]])).toThrow()
  expect(()=>receptionCookie('enterprise',cookies.filter(c=>c.name!=='csrf_token'))).toThrow()
 })
 it('rejects wrong shell, missing identity and impersonation',()=>{
  expect(()=>receptionOwner('admin',resp('enterprise'))).toThrow()
  expect(()=>receptionOwner('enterprise',resp())).toThrow()
  expect(()=>receptionOwner('admin',resp('admin','owner-a','','market-a'))).toThrow()
  expect(()=>receptionOwner('admin',resp('admin','owner-a','tenant-a',''))).toThrow()
  const value=resp(); expect(()=>receptionOwner('admin',{...value,data:{...value.data,impersonating_market_user_id:99}})).toThrow()
  expect(()=>receptionOwner('admin',{success:false})).toThrow()
 })
 it('never equates other owners or tenants after account changes',()=>{
  const original=receptionOwner('admin',resp())
  expect(sameReceptionOwner(original,receptionOwner('admin',resp()))).toBe(true)
  expect(sameReceptionOwner(original,receptionOwner('admin',resp('admin','owner-b')))).toBe(false)
  expect(sameReceptionOwner(original,receptionOwner('admin',resp('admin','owner-a','tenant-b')))).toBe(false)
  expect(sameReceptionOwner(original,receptionOwner('admin',resp('admin','owner-a','tenant-a','market-b')))).toBe(false)
 })
})

import { ReceptionLease } from './wechat-owner-auth'
describe('single physical listener',()=>{
 it('rejects concurrent starts and stale release, permits only drained handover',()=>{
  const lease=new ReceptionLease()
  const old=lease.claim()
  expect(()=>lease.claim()).toThrow()
  expect(lease.owns(old)).toBe(true)
  lease.release(Symbol())
  expect(()=>lease.claim()).toThrow()
  lease.release(old)
  const next=lease.claim()
  expect(lease.owns(old)).toBe(false)
  lease.release(old)
  expect(lease.owns(next)).toBe(true)
  expect(()=>lease.claim()).toThrow()
 })
})

import { ownerPeer, ownerChatBody } from './wechat-owner-auth'
it('binds both ends of a private event and never projects external context into admin chat', () => {
 const item = {is_group:false, verified_peer:'a', username:'a', receiving_account:'b'}
 expect(ownerPeer(item)).toBeTruthy()
 expect(ownerPeer({...item, receiving_account:'c'})).not.toBe(ownerPeer(item))
 for(const changed of [{is_group:true},{username:'x'},{verified_peer:''},{receiving_account:'a'}, {verified_peer:'x@chatroom',username:'x@chatroom'}]){
   expect(ownerPeer({...item,...changed})).toBe('')
 }
 expect(ownerChatBody('你可以派工不','turn')).toEqual({message:'你可以派工不',context:{turn_id:'turn'},source:'wechat_owner'})
})

import { answerParts, ownerAnswer, ownerPreview } from './wechat-owner-auth'
it('delivers the answer verbatim in bounded Unicode-safe messages and rejects internal calls', () => {
 const text = '好'.repeat(1799) + '🧑‍💻\n' + '第一行\n第二行'.repeat(800)
 const parts = answerParts(ownerAnswer({response:text, message:'已受理'}))
 expect(parts.join('')).toBe(text)
 expect(parts.every(s=>s.length <= 1800 && !/[\uD800-\uDBFF]$/.test(s))).toBe(true)
 expect(ownerAnswer({response:'<tool_call><function=example>'})).toBe('')
 expect(ownerAnswer({success:false, message:'error'})).toBe('')
 expect(ownerAnswer({message:'正文'})).toBe('正文')
})
it('checks the actual bound chat rather than just the display name', () => {
 const entry = {username:'a',name:'同名',is_group:false,summary:'小X · 112233'}
 const data = {ok:true,items:[entry]}
 expect(ownerPreview(data,'a',entry.summary)).toBe(true)
 expect(ownerPreview(data,'b',entry.summary)).toBe(false)
 expect(ownerPreview(data,'a','小X · 113344')).toBe(false)
 expect(ownerPreview({ok:true,items:[{...entry,is_group:true}]},'a',entry.summary)).toBe(false)
})
