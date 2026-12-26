import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import DutyCronHandoffs from '../../../admin-console/src/components/workflow/dutyRoster/DutyCronHandoffs.vue'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'

const { get, post, openTask } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), openTask: vi.fn() }))
vi.mock('@/api/core', () => ({ default: { get, post } }))
vi.mock('@/stores/agentTaskCenter', () => ({ useAgentTaskCenterStore: () => ({ openTask }) }))
const order = { task_id: 'cron-staff-duty-99', params: { employee_id: 'staff', task: '检查存储',
  input: { management_source_ref: { job_run_id: 72, scheduled_for: '2024-02-01', job_id: 'employee_cron:staff', contract_sha256: 'digest' } } } }
const path = '/api/xcmax/market-proxy/admin/duty-graph/handoffs'
async function choose(canAccept = true, existing = 404) {
  get.mockResolvedValueOnce({ kind: 'cron', records: [72] })
    .mockResolvedValueOnce({ original_order: order, can_accept: canAccept })
  if (canAccept && existing === 200) get.mockResolvedValueOnce({ success: true })
  else if (canAccept) get.mockRejectedValueOnce({ status: existing })
  const wrapper = mount(DutyCronHandoffs)
  expect(get).not.toHaveBeenCalled()
  await wrapper.get('button').trigger('click')
  await flushPromises()
  expect(get).toHaveBeenCalledWith(path, expect.objectContaining({ kind: 'cron' }), expect.anything())
  await wrapper.get('select').setValue('72')
  await flushPromises()
  expect(get.mock.calls[1][0]).toBe(path + '/cron/72')
  expect(post).not.toHaveBeenCalled()
  return wrapper
}

describe('scheduled handoff', () => {
  beforeEach(() => {
    vi.resetAllMocks()
  })
  it('rejects another employee returned by a stale market service', async () => {
    get.mockResolvedValueOnce({ kind: 'cron', records: [72] }).mockResolvedValueOnce({ original_order: order, can_accept: true })
    const w = mount(DutyCronHandoffs, { props: { employeeId: 'other' } })
    await w.get('button').trigger('click')
    await flushPromises()
    expect(get.mock.calls[0][1].employee_id).toBe('other')
    await w.get('select').setValue('72')
    await flushPromises()
    expect(w.text()).not.toContain('交给小 X')
    expect(post).not.toHaveBeenCalled()
    w.unmount()
  })
  it('keeps an inspection-only receipt readable without offering dispatch', async () => {
    const w = await choose(false)
    expect(w.text()).toContain(order.task_id)
    expect(w.text()).toContain('只能预览')
    expect(w.text()).not.toContain('交给小 X')
    expect(get).toHaveBeenCalledTimes(2)
    w.unmount()
  })
  it('never resubmits on lost ack and reads back by the original ID', async () => {
    post.mockRejectedValueOnce(new Error('lost'))
    const w = await choose()
    const send = w.findAll('button').find(b => b.text() === '交给小 X')!
    await Promise.all([send.trigger('click'), send.trigger('click')])
    await flushPromises()
    expect(post).toHaveBeenCalledOnce()
    expect(post).toHaveBeenCalledWith('/api/agent/tasks', order,
      expect.objectContaining({ retry: false, authRetried: true }))
    expect(w.text()).toContain('未确认受理')
    await w.findAll('button').find(b => b.text() === '核对原任务')!.trigger('click')
    expect(openTask).toHaveBeenCalledWith(order.task_id)
    expect(post).toHaveBeenCalledOnce()
    w.unmount()
  })
  it.each([401, 403, 422])('distinguishes a definite rejection (%s) from a lost response', async status => {
    post.mockRejectedValueOnce({ status })
    const w = await choose()
    await w.findAll('button').find(b => b.text() === '交给小 X')!.trigger('click')
    await flushPromises()
    expect(w.text()).not.toContain('未确认受理')
    expect(w.text()).not.toContain('核对原任务')
    expect(w.text()).not.toContain('交给小 X')
    expect(w.text()).toContain(status === 403 ? '派工权限' : status === 401 ? '登录已失效' : '格式无效')
    expect(post).toHaveBeenCalledOnce()
    w.unmount()
  })
  it('only opens an existing original and clears the preview on operator change', async () => {
    const w = await choose(true, 200)
    expect(w.text()).toContain('已有原任务')
    expect(w.text()).not.toContain('交给小 X')
    productReadAccountEpoch.value++
    await flushPromises()
    expect(w.text()).not.toContain(order.task_id)
    w.unmount()
  })
  it('does not interpret an unreachable host as a missing task', async () => {
    const w = await choose(true, 503)
    expect(w.text()).not.toContain('交给小 X')
    expect(w.text()).toContain('无法确认原任务状态')
    w.unmount()
  })
  it.each(['new', 'revoked', 'changed', 'existing', 'logout', 'lost'])('scopes automatic admission to the reviewed contract (%s)', async scenario => {
    vi.useFakeTimers()
    const w = await choose()
    try {
      get.mockResolvedValueOnce({ kind: 'cron', records: [72] })
      await w.findAll('button').find(b => b.text().includes('后续轮次'))!.trigger('click')
      await flushPromises()
      expect(post).not.toHaveBeenCalled()
      const next = structuredClone(order)
      next.task_id = 'cron-staff-duty-100'
      const source = next.params.input.management_source_ref
      source.job_run_id = 73
      source.scheduled_for = new Date(Date.now() + 30_000).toISOString()
      if (scenario === 'changed') source.contract_sha256 = 'other'
      get.mockResolvedValueOnce({ kind: 'cron', records: [73, 72] })
        .mockResolvedValueOnce({ original_order: next, can_accept: scenario !== 'revoked' })
      if (scenario === 'existing') get.mockResolvedValueOnce({})
      else get.mockImplementationOnce(() => {
        if (scenario === 'logout') productReadAccountEpoch.value++
        return Promise.reject({ status: 404 })
      })
      if (scenario === 'lost') post.mockRejectedValueOnce(new Error('lost'))
      else post.mockResolvedValueOnce({ success: true, data: { run_id: 'run' } })
      await vi.advanceTimersByTimeAsync(60_000)
      if (scenario === 'new' || scenario === 'lost') {
        expect(post).toHaveBeenCalledWith('/api/agent/tasks', next, expect.objectContaining({ retry: false }))
        if (scenario === 'lost') {
          expect(w.text()).toContain('已暂停')
          await vi.advanceTimersByTimeAsync(60_000)
        }
        expect(post).toHaveBeenCalledOnce()
      } else expect(post).not.toHaveBeenCalled()
    } finally {
      productReadAccountEpoch.value++
      w.unmount()
      vi.useRealTimers()
    }
  })
})

it('only offers manual admission after previewing a maintenance handoff', async () => {
  vi.resetAllMocks()
  const item = { ...order, task_id: 'maintenance-' + 'a'.repeat(32), params: { ...order.params,
    input: { management_source_ref: { kind: 'self_maintenance', request_id: 'a'.repeat(32) } } } }
  get.mockResolvedValueOnce({ original_order: item }).mockRejectedValueOnce({ status: 404 })
  const w = mount(DutyCronHandoffs, { props: { maintenance: true } })
  await w.get('button').trigger('click')
  await flushPromises()
  expect(w.text()).toContain(item.params.task)
  expect(w.text()).not.toContain('自动接取')
  expect(post).not.toHaveBeenCalled()
  await w.findAll('button').find(button => button.text() === '交给小 X')!.trigger('click')
  expect(post).toHaveBeenCalledWith('/api/agent/tasks', item, expect.objectContaining({ retry: false }))
  w.unmount()
})
