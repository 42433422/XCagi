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
