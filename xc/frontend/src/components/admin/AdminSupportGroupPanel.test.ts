import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import AdminSupportGroupPanel from './AdminSupportGroupPanel.vue'

const { request } = vi.hoisted(() => ({ request: vi.fn() }))
vi.mock('@/utils/safeJsonRequest', () => ({ safeJsonRequest: request }))
vi.mock('@/utils/authSessionCache', () => ({ captureAuthSession: () => () => true, getAuthSessionEpoch: () => 1 }))
vi.mock('@/utils/productReadAccountScope', async () => {
  const { ref } = await import('vue')
  return { productReadAccountEpoch: ref(1) }
})

const group = { group_binding_id: 1, stable_group_id: 'synthetic-id', revision: 1, active: true }
const result = (directoryAvailable: boolean, groups: unknown[] = []) => ({
  ok: true, data: {
    success: true, owner_id: 30, market_user_id: 300, customer_tenant_id: 3,
    company_name: 'Synthetic enterprise', groups, name_groups: [],
    directory_available: directoryAvailable,
    directory_message: '未接通正规群标识验证入口',
    candidates: directoryAvailable ? [{ stable_group_id: 'synthetic-id', display_name: 'Synthetic group' }] : [],
  },
})

describe('AdminSupportGroupPanel', () => {
  beforeEach(() => request.mockReset())
  it('does not issue a guessed group request when the authorized directory is missing', async () => {
    request.mockResolvedValue(result(false))
    const wrapper = mount(AdminSupportGroupPanel, { props: { marketUserId: 300 } })
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(request).toHaveBeenCalledOnce()
    expect(wrapper.text()).toContain('未接通正规群标识验证入口')
    expect(wrapper.find('select').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('确认关联到当前企业')
    wrapper.unmount()
  })
  it('sends only the selected provider reference after explicit confirmation, then reads back', async () => {
    request.mockResolvedValueOnce(result(true))
      .mockResolvedValueOnce({ ok: true, data: { success: true } })
      .mockResolvedValueOnce(result(true, [group]))
    const wrapper = mount(AdminSupportGroupPanel, { props: { marketUserId: 300 } })
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(request.mock.calls[0][0]).toBe('/api/xcmax/admin/support-groups/market-users/300/selection')
    expect(wrapper.text()).toContain('Synthetic enterprise')
    const select = wrapper.get('select')
    await select.setValue('synthetic-id')
    expect(request).toHaveBeenCalledTimes(1)
    await wrapper.findAll('button').find(button => button.text().includes('确认关联'))!.trigger('click')
    await flushPromises()
    expect(request.mock.calls[1][0]).toBe('/api/xcmax/admin/support-groups/30')
    expect(JSON.parse(request.mock.calls[1][1].body)).toEqual({ stable_group_id: 'synthetic-id' })
    expect(request.mock.calls[2][0]).toContain('/market-users/300/selection')
    expect(wrapper.text()).toContain('已核实群归属关联')
    wrapper.unmount()
  })
  it('discards directory responses from the previous selected account', async () => {
    let complete: (value: ReturnType<typeof result>) => void = () => {}
    request.mockReturnValueOnce(new Promise(resolve => { complete = resolve }))
    const wrapper = mount(AdminSupportGroupPanel, { props: { marketUserId: 300 } })
    await wrapper.get('button').trigger('click')
    await wrapper.setProps({ marketUserId: 400 })
    complete(result(true))
    await flushPromises()
    expect(wrapper.find('select').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('Synthetic enterprise')
    wrapper.unmount()
  })

  it('does not claim a binding when the mutation succeeds but readback lacks the group', async () => {
    request.mockResolvedValueOnce(result(true))
      .mockResolvedValueOnce({ ok: true, data: { success: true } })
      .mockResolvedValueOnce(result(true))
    const wrapper = mount(AdminSupportGroupPanel, { props: { marketUserId: 300 } })
    await wrapper.get('button').trigger('click')
    await flushPromises()
    await wrapper.get('select').setValue('synthetic-id')
    await wrapper.findAll('button').find(button => button.text().includes('确认关联'))!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('变更未确认')
    expect(wrapper.text()).not.toContain('已核实群归属关联')
    expect(request).toHaveBeenCalledTimes(3)
    wrapper.unmount()
  })
  it('does not claim a revocation if readback still contains the active group', async () => {
    request.mockResolvedValueOnce(result(true, [group]))
      .mockResolvedValueOnce({ ok: true, data: { success: true } })
      .mockResolvedValueOnce(result(true, [group]))
    const wrapper = mount(AdminSupportGroupPanel, { props: { marketUserId: 300 } })
    await wrapper.get('button').trigger('click')
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text().includes('撤销归属'))!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('变更未确认')
    expect(wrapper.text()).not.toContain('已核实群归属撤销')
    expect(request).toHaveBeenCalledTimes(3)
    wrapper.unmount()
  })
  it('confirms a revocation only after same-company readback removes the group', async () => {
    request.mockResolvedValueOnce(result(true, [group]))
      .mockResolvedValueOnce({ ok: true, data: { success: true } })
      .mockResolvedValueOnce(result(true))
    const wrapper = mount(AdminSupportGroupPanel, { props: { marketUserId: 300 } })
    await wrapper.get('button').trigger('click')
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text().includes('撤销归属'))!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('已核实群归属撤销')
    expect(request).toHaveBeenCalledTimes(3)
    wrapper.unmount()
  })

  it('does not claim success when readback resolves a different company owner', async () => {
    const mismatched = result(true, [group])
    mismatched.data.owner_id = 31
    request.mockResolvedValueOnce(result(true))
      .mockResolvedValueOnce({ ok: true, data: { success: true } })
      .mockResolvedValueOnce(mismatched)
    const wrapper = mount(AdminSupportGroupPanel, { props: { marketUserId: 300 } })
    await wrapper.get('button').trigger('click')
    await flushPromises()
    await wrapper.get('select').setValue('synthetic-id')
    await wrapper.findAll('button').find(button => button.text().includes('确认关联'))!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('变更未确认')
    expect(wrapper.text()).not.toContain('已核实群归属关联')
    wrapper.unmount()
  })

  it('stores only the explicitly confirmed full group name as a business note', async () => {
    const before = result(false)
    const after = result(false)
    after.data.name_groups = [{ group_binding_id: 1, group_name: 'Synthetic group', revision: 1,
      active: true, reference_method: 'user_confirmed_name' }] as never[]
    request.mockResolvedValueOnce(before)
      .mockResolvedValueOnce({ ok: true, data: { success: true } })
      .mockResolvedValueOnce(after)
    const wrapper = mount(AdminSupportGroupPanel, { props: { marketUserId: 300 } })
    await wrapper.get('button').trigger('click')
    await flushPromises()
    await wrapper.get('input[type="text"], input:not([type])').setValue('Synthetic group')
    const button = wrapper.findAll('button').find(b => b.text() === '确认群名归属')!
    expect(button.attributes('disabled')).toBeDefined()
    await wrapper.get('input[type="checkbox"]').setValue(true)
    await button.trigger('click')
    await flushPromises()
    expect(request.mock.calls[1][0]).toBe('/api/xcmax/admin/support-groups/30/confirmed-name')
    expect(JSON.parse(request.mock.calls[1][1].body)).toEqual({ group_name: 'Synthetic group', confirmed: true })
    expect(wrapper.text()).toContain('已核实人工确认群名归属')
    expect(wrapper.find('select').exists()).toBe(false)
    wrapper.unmount()
  })

})
