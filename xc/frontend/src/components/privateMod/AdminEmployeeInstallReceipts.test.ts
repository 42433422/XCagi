import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import Panel from './AdminPrivateDeliveryPanel.vue'

const api = vi.hoisted(() => ({
  listUserCustomEmployees: vi.fn(),
  getUserPrivateDelivery: vi.fn(),
  getUserEmployeeInstallReceipts: vi.fn(),
  sendCustomEmployee: vi.fn(),
  authorizeUserEmployeeInstallReceipt: vi.fn(),
}))
vi.mock('@/api/xcmaxAdmin', () => ({ xcmaxAdminApi: api }))

const pkg = { id: 'acct', name: '会计', version: '2' }
const receipt = {
  market_user_id: 1,
  receipt_id: 'receipt-1',
  artifact_id: 'acct',
  installed_version: '1',
  package_sha256: 'a'.repeat(64),
  stage: 'installed',
  verification_status: 'pending_verification',
}
beforeEach(() => {
  vi.resetAllMocks()
  api.getUserPrivateDelivery.mockResolvedValue({ data: { projects: [] } })
  api.listUserCustomEmployees.mockImplementation((id) => ({
    success: true,
    data: { market_user_id: id, employees: [pkg], assignments: [] },
  }))
})
function result(id: number, receipts: unknown[], next_after: number | null = null) {
  return { success: true, data: { market_user_id: id, receipts, next_after } }
}
describe('独立客户安装回传', () => {
  it('does not claim a verified install or remove pending send options', async () => {
    api.getUserEmployeeInstallReceipts
      .mockResolvedValueOnce(result(1, [receipt], 100))
      .mockResolvedValueOnce(result(1, [{ ...receipt, receipt_id: 'receipt-2', stage: 'uninstalled' }]))
    const wrapper = mount(Panel, { props: { userId: 1 } })
    await flushPromises()
    const details = wrapper.findAll('details')[1]
    expect(details.text()).toContain('待核验')
    expect(details.text()).toContain('客户端报告安装成功')
    expect(wrapper.get('select').text()).toContain('会计')
    expect(wrapper.findAll('summary')[0].text()).toContain('已交付（0）')
    await details.findAll('button').at(-1)!.trigger('click')
    await flushPromises()
    expect(api.getUserEmployeeInstallReceipts).toHaveBeenCalledWith(1, '100')
    expect(details.text()).toContain('客户端报告卸载')
    expect(api.sendCustomEmployee).not.toHaveBeenCalled()
  })
  it('renders 101 real-contract receipt rows across numeric SQL cursor 100', async () => {
    const first = Array.from({ length: 100 }, (_, i) => ({
      ...receipt,
      receipt_id: `receipt-${i + 1}`,
      observed_at: '2026-12-31T09:00:00Z',
      received_at: '2026-12-31T09:00:02+00:00',
    }))
    api.getUserEmployeeInstallReceipts
      .mockResolvedValueOnce(result(1, first, 100))
      .mockResolvedValueOnce(result(1, [{ ...receipt, receipt_id: 'receipt-101', stage: 'uninstalled' }], null))
    const wrapper = mount(Panel, { props: { userId: 1 } })
    await flushPromises()
    const details = wrapper.findAll('details')[1]
    expect(details.findAll('article')).toHaveLength(100)
    await details.findAll('button').at(-1)!.trigger('click')
    await flushPromises()
    expect(api.getUserEmployeeInstallReceipts).toHaveBeenLastCalledWith(1, '100')
    expect(details.findAll('article')).toHaveLength(101)
    expect(details.text()).toContain('客户端报告卸载')
    expect(details.text()).not.toContain('加载更多回传')
  })
  it.each([
    { success: false, data: { market_user_id: 1, receipts: [receipt], next_after: null } },
    { success: true, data: { market_user_id: 1, receipts: [{ ...receipt, market_user_id: 2 }], next_after: null } },
    { success: true, data: { market_user_id: 1, receipts: [{ ...receipt, verification_status: 'verified' }], next_after: null } },
    { success: true, data: { market_user_id: 1, receipts: [receipt], next_after: '100' } },
    { success: true, data: { market_user_id: 1, receipts: [receipt], next_after: -1 } },
  ])('rejects malformed and foreign receipt pages', async (response) => {
    api.getUserEmployeeInstallReceipts.mockResolvedValue(response)
    const wrapper = mount(Panel, { props: { userId: 1 } })
    await flushPromises()
    const details = wrapper.findAll('details')[1]
    expect(details.findAll('article')).toHaveLength(0)
    expect(details.text()).toContain('读取失败')
    expect(details.text()).not.toContain('服务端已核验')
  })
  it('only authorizes a selected package after the explicit button click', async () => {
    api.getUserEmployeeInstallReceipts.mockResolvedValue(result(1, []))
    api.authorizeUserEmployeeInstallReceipt.mockResolvedValue({ success: true, data: { market_user_id: 1 } })
    const wrapper = mount(Panel, { props: { userId: 1 } })
    await flushPromises()
    const details = wrapper.findAll('details')[1]
    const input = details.get('input[type=file]')
    const file = new File([new Uint8Array([1, 2, 3])], 'sample.xcemp')
    Object.defineProperty(file, 'arrayBuffer', { value: async () => Uint8Array.from([1, 2, 3]).buffer })
    Object.defineProperty(input.element, 'files', { value: [file] })
    await input.trigger('change')
    expect(api.authorizeUserEmployeeInstallReceipt).not.toHaveBeenCalled()
    await details.get('button').trigger('click')
    await flushPromises()
    expect(api.authorizeUserEmployeeInstallReceipt).toHaveBeenCalledWith(1, 'AQID')
    expect(details.text()).toContain('仍需等待客户电脑回传')
  })
  it('discards a late response when switching accounts', async () => {
    let finish!: (body: unknown) => void
    api.getUserEmployeeInstallReceipts
      .mockReturnValueOnce(
        new Promise((resolve) => {
          finish = resolve
        }),
      )
      .mockResolvedValueOnce(result(2, []))
    const wrapper = mount(Panel, { props: { userId: 1 } })
    await flushPromises()
    await wrapper.setProps({ userId: 2 })
    await flushPromises()
    finish(result(1, [receipt]))
    await flushPromises()
    expect(wrapper.findAll('details')[1].text()).not.toContain('acct')
    expect(wrapper.text()).toContain('暂无客户电脑回传')
  })
})
