import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import AiOpenInputStatus from './AiOpenInputStatus.vue'

const { req } = vi.hoisted(() => ({ req: vi.fn() }))
vi.mock('@/utils/safeJsonRequest', () => ({ safeJsonRequest: req }))
vi.mock('@/utils/authSessionCache', async () => {
  const { ref } = await import('vue')
  const epoch = ref(0)
  return {
    getAuthSessionEpoch: () => epoch.value,
    captureAuthSession: () => { const start = epoch.value; return () => epoch.value === start },
  }
})
vi.mock('@/utils/productReadAccountScope', async () => {
  const { ref } = await import('vue')
  return { productReadAccountEpoch: ref(0) }
})
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'
const proposal = { id:'x-docs', documentation:'https://docs.x.com/tools/mcp', config:{transport:'http'} }
const status = (active = false, revision = 0, employee = '') => ({
  ok:true, status:200, data:{success:true, enabled:true, sampled_at:null, servers:[], proposals:[proposal], owner_grant:{active,revision,employee_id:employee}},
})
beforeEach(() => { req.mockReset(); productReadAccountEpoch.value = 0 })

describe('reviewed fixed MCP input owner UX', () => {
  it('mounts read-only and only real click submits exact revision and selected employee', async () => {
    req.mockResolvedValueOnce(status()).mockResolvedValueOnce({ok:true,data:{success:true}}).mockResolvedValueOnce(status(true,1,'employee-a'))
    const w=mount(AiOpenInputStatus); await flushPromises()
    expect(req).toHaveBeenCalledExactlyOnceWith('/api/aiopen/input/status')
    await w.get('input').setValue('employee-a')
    // Explicit action by visible label, not generic confirmation.
    const approve=w.findAll('button').find(b=>b.text()==='批准固定文档服务')
    expect(approve).toBeDefined()
    await approve!.trigger('click'); await flushPromises()
    const post=req.mock.calls.find(a=>a[0]==='/api/aiopen/input/x-docs/decision')
    expect(post).toBeDefined()
    expect(JSON.parse(post![1].body)).toEqual({expected_revision:0,active:true,employee_id:'employee-a'})
    expect(w.text()).toContain('本人已授权'); w.unmount()
  })
  it('no owner grant cannot enable or discover', async () => {
    const s=status(); req.mockResolvedValueOnce({...s,data:{...s.data,owner_grant:null}})
    const w=mount(AiOpenInputStatus); await flushPromises()
    expect(w.text()).not.toContain('批准固定文档服务'); expect(w.text()).not.toContain('测试工具发现')
    expect(req.mock.calls).toHaveLength(1); w.unmount()
  })
  it('late reply after account switch is discarded and cannot authorize old owner', async () => {
    let complete!: (v:unknown)=>void
    req.mockReturnValueOnce(new Promise(resolve=>{complete=resolve}))
    const w=mount(AiOpenInputStatus)
    productReadAccountEpoch.value++
    complete(status()); await flushPromises()
    expect(w.text()).toContain('账号已变化'); expect(w.text()).not.toContain('批准固定文档服务')
    expect(req.mock.calls).toHaveLength(1); w.unmount()
  })
  it('discovery remains a distinct explicit POST and revocation uses immutable revision', async () => {
    req.mockResolvedValueOnce(status(true,7,'employee-a')).mockResolvedValueOnce({ok:true,status:200,data:{success:true,tools:['search_x']}}).mockResolvedValueOnce({ok:true,data:{success:true}}).mockResolvedValueOnce(status(false,8))
    const w=mount(AiOpenInputStatus); await flushPromises()
    expect(req.mock.calls).toHaveLength(1)
    await w.findAll('button').find(b=>b.text()==='测试工具发现')!.trigger('click'); await flushPromises()
    expect(req.mock.calls[1]).toEqual(['/api/aiopen/input/x-docs/test',{method:'POST'}])
    expect(w.text()).toContain('尚未执行工具')
    await w.findAll('button').find(b=>b.text()==='撤销本人授权')!.trigger('click'); await flushPromises()
    expect(JSON.parse(req.mock.calls[2][1].body)).toEqual({expected_revision:7,active:false,employee_id:''})
    expect(w.text()).toContain('本人尚未授权'); w.unmount()
  })
})
