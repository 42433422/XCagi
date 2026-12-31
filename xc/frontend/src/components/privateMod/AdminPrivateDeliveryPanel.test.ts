import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import Panel from './AdminPrivateDeliveryPanel.vue'

const api = vi.hoisted(() => ({
  listUserCustomEmployees: vi.fn(),
  getUserPrivateDelivery: vi.fn(),
  sendCustomEmployee: vi.fn(),
}))
vi.mock('@/api/xcmaxAdmin', () => ({ xcmaxAdminApi: api }))

const pack = { id: 'acct', name: '定制会计', version: '1', payload_sha256: 'a'.repeat(64) }
const receipt = {
  attempt_id: 'attempt',
  market_user_id: 1,
  mod_id: 'acct',
  version: '1',
  payload_sha256: 'a'.repeat(64),
  delivery_status: 'delivered',
  sent_at: '2026-12-01',
  note: '甲方售后',
}
const sent = { ...pack, sent: true, sent_record: receipt }
const accepted = {
  success: true,
  data: { delivered: true, market_user_id: 1, mod_id: 'acct', assignment: { attempt_id: 'attempt' }, track: { status: 'delivered' } },
}
function rows(employees: unknown[], assignments: unknown[] = [], uid = 1) {
  return { success: true, data: { market_user_id: uid, employees, assignments } }
}
async function open() {
  const wrapper = mount(Panel, { props: { userId: 1, username: '甲' } })
  await flushPromises()
  return wrapper
}
async function clickSend(wrapper: Awaited<ReturnType<typeof open>>) {
  await wrapper.get('select').setValue('acct')
  await wrapper.get('input').setValue('备注')
  await wrapper.get('.btn-primary').trigger('click')
  await flushPromises()
}
beforeEach(() => {
  vi.resetAllMocks()
  api.getUserPrivateDelivery.mockResolvedValue({ data: { projects: [] } })
  api.listUserCustomEmployees.mockResolvedValue(rows([pack]))
})

describe('客户定制员工归档', () => {
  it('archives only on matching success and fresh receipt, clears selection, never resends on refresh', async () => {
    const wrapper = await open()
    api.sendCustomEmployee.mockResolvedValue(accepted)
    api.listUserCustomEmployees.mockResolvedValue(rows([sent], [receipt]))
    await clickSend(wrapper)
    expect(api.sendCustomEmployee).toHaveBeenCalledWith(1, { mod_id: 'acct', expected_version: '1', expected_payload_sha256: 'a'.repeat(64), username: '甲', note: '备注' })
    expect(wrapper.get('select').text()).toContain('暂无待发送')
    expect(wrapper.get('.btn-primary').attributes('disabled')).toBeDefined()
    expect(wrapper.get('summary').text()).toContain('已交付（1）')
    expect(wrapper.get('[role=status]').text()).toContain('已发送')
    await wrapper.get('.btn-secondary').trigger('click')
    await flushPromises()
    expect(api.sendCustomEmployee).toHaveBeenCalledTimes(1)
    expect(wrapper.get('details').text()).toContain('甲方售后')
  })
  it.each(['failed', 'pending', 'rework', 'unknown'])('does not archive %s assignments', async (delivery_status) => {
    const row = { ...receipt, delivery_status }
    api.listUserCustomEmployees.mockResolvedValue(rows([{ ...sent, sent_record: row }], [row]))
    const wrapper = await open()
    expect(wrapper.get('select').text()).toContain('定制会计')
    expect(wrapper.get('summary').text()).toContain('（0）')
    expect(wrapper.get('option[value=acct]').attributes('disabled')).toBeDefined()
  })
  it('shows an upgrade and a removed pack receipt but never offers a removed pack for sending', async () => {
    api.listUserCustomEmployees.mockResolvedValue(rows([{ ...sent, version: '2' }], [receipt, { ...receipt, mod_id: 'gone' }]))
    const wrapper = await open()
    expect(wrapper.get('select').text()).toContain('v2')
    expect(wrapper.get('select').text()).not.toContain('gone')
    expect(wrapper.get('summary').text()).toContain('（2）')
    expect(wrapper.get('details').text()).toContain('本机未安装')
    expect(api.sendCustomEmployee).not.toHaveBeenCalled()
  })
  it('blocks a same-version changed payload instead of allowing re-send', async () => {
    api.listUserCustomEmployees.mockResolvedValue(rows(
      [{ ...sent, payload_sha256: 'b'.repeat(64) }], [receipt]))
    const wrapper = await open()
    expect(wrapper.get('option[value=acct]').attributes('disabled')).toBeDefined()
    expect(api.sendCustomEmployee).not.toHaveBeenCalled()
  })
  it('does not offer a send from an old API without confirmed payload identity', async () => {
    api.listUserCustomEmployees.mockResolvedValue(rows([{ ...pack, payload_sha256: undefined }]))
    const wrapper = await open()
    expect(wrapper.get('option[value=acct]').attributes('disabled')).toBeDefined()
    expect(api.sendCustomEmployee).not.toHaveBeenCalled()
  })
  it('keeps foreign records out even for identical package IDs', async () => {
    api.listUserCustomEmployees.mockResolvedValue(rows([sent], [receipt], 2))
    const wrapper = mount(Panel, { props: { userId: 2, username: '甲' } })
    await flushPromises()
    expect(wrapper.get('select').text()).toContain('定制会计')
    expect(wrapper.text()).not.toContain('甲方售后')
  })
  it('discards both delayed reads when switching customers', async () => {
    let lateList!: (data: unknown) => void
    let lateProject!: (data: unknown) => void
    api.listUserCustomEmployees
      .mockReturnValueOnce(
        new Promise((resolve) => {
          lateList = resolve
        }),
      )
      .mockResolvedValue(rows([pack], [], 2))
    api.getUserPrivateDelivery.mockReturnValueOnce(
      new Promise((resolve) => {
        lateProject = resolve
      }),
    )
    const wrapper = await open()
    await wrapper.setProps({ userId: 2, username: '乙' })
    await flushPromises()
    lateList(rows([sent], [receipt]))
    lateProject({ data: { projects: [{ mod_id: 'acct', name: '甲方售后' }] } })
    await flushPromises()
    expect(wrapper.text()).not.toContain('甲方售后')
    expect(wrapper.get('select').text()).toContain('定制会计')
  })
  it('does not apply a stale successful send to the next customer', async () => {
    let finish!: (data: unknown) => void
    api.sendCustomEmployee.mockReturnValue(
      new Promise((resolve) => {
        finish = resolve
      }),
    )
    const wrapper = await open()
    await clickSend(wrapper)
    api.listUserCustomEmployees.mockResolvedValue(rows([pack], [], 2))
    await wrapper.setProps({ userId: 2, username: '乙' })
    await flushPromises()
    finish(accepted)
    await flushPromises()
    expect(wrapper.text()).not.toContain('已发送')
    expect(wrapper.get('input').element.value).toBe('')
    expect(api.listUserCustomEmployees).toHaveBeenCalledTimes(2)
    expect(wrapper.get('select').text()).toContain('定制会计')
  })
  it.each([false, true])('blocks another send after a failed or unconfirmed send (%s)', async (ok) => {
    const wrapper = await open()
    api.sendCustomEmployee.mockResolvedValue(ok ? accepted : { success: false, detail: '拒绝发送' })
    await clickSend(wrapper)
    expect(wrapper.get('[role=alert]').text()).toContain(ok ? '尚未核实' : '拒绝发送')
    expect(wrapper.get('option[value=acct]').attributes('disabled')).toBeDefined()
    await wrapper.get('select').setValue('acct')
    await wrapper.get('.btn-primary').trigger('click')
    expect(api.sendCustomEmployee).toHaveBeenCalledTimes(1)
    expect(wrapper.get('summary').text()).toContain('（0）')
  })
  it('distinguishes an empty account from a failed read', async () => {
    api.listUserCustomEmployees.mockResolvedValueOnce(rows([])).mockRejectedValueOnce(new Error('offline'))
    const wrapper = await open()
    expect(wrapper.get('select').attributes('disabled')).toBeDefined()
    await wrapper.get('.btn-secondary').trigger('click')
    await flushPromises()
    expect(wrapper.get('[role=alert]').text()).toContain('回执读取失败')
    expect(wrapper.find('.btn-primary').exists()).toBe(false)
  })
})
