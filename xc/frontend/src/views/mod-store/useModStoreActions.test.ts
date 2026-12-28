import { beforeEach, describe, expect, it, vi } from 'vitest'
import { apiFetch } from '@/utils/apiBase'
import { appAlert, appConfirm } from '@/utils/appDialog'
import { useModStoreActions } from './useModStoreActions'
import { useModStoreState, type StoreModRow } from './useModStoreState'

vi.mock('@/utils/apiBase', () => ({ apiFetch: vi.fn() }))
vi.mock('@/utils/appDialog', () => ({ appAlert: vi.fn(async () => undefined), appConfirm: vi.fn(async () => true) }))
vi.mock('@/api/modStore', () => ({ installHostFoundation: vi.fn() }))
vi.mock('@/utils/workflowEmployeeOnboard', () => ({ autoOnboardInstalledMarketItem: vi.fn(async () => ({ onboardedIds: [] })) }))

describe('useModStoreActions uninstall feedback', () => {
  const loadMods = vi.fn(async () => undefined)
  const refresh = vi.fn(async () => undefined)
  const deps = {
    modsStore: { refresh } as never,
    catalog: { loadMods },
    meta: {
      isEmployeePackItem: () => false,
      installSuccessMessage: () => '安装成功',
      marketItemKindLabel: () => '模块',
    },
  }

  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('shows backend message on uninstall rejection instead of undefined', async () => {
    vi.mocked(apiFetch).mockResolvedValueOnce(new Response(JSON.stringify({
      success: false,
      message: '扩展归属或卸载权限未通过校验，拒绝删除',
    })))
    const state = useModStoreState()
    const actions = useModStoreActions(state, deps)
    const mod = { id: 'demo-mod', name: '演示模块', is_installed: true } as StoreModRow

    await actions.uninstallMod(mod)

    expect(appAlert).toHaveBeenCalledWith('卸载失败：扩展归属或卸载权限未通过校验，拒绝删除')
    expect(String(vi.mocked(appAlert).mock.calls[0][0])).not.toContain('undefined')
    expect(mod.is_installed).toBe(true)
    expect(loadMods).not.toHaveBeenCalled()
  })

  it('marks uninstalled and refreshes on success', async () => {
    vi.mocked(apiFetch).mockResolvedValueOnce(new Response(JSON.stringify({ success: true, message: 'ok' })))
    const state = useModStoreState()
    const actions = useModStoreActions(state, deps)
    const mod = { id: 'demo-mod', name: '演示模块', is_installed: true } as StoreModRow

    await actions.uninstallMod(mod)

    expect(mod.is_installed).toBe(false)
    expect(appConfirm).toHaveBeenCalled()
    expect(loadMods).toHaveBeenCalledWith(true)
    expect(refresh).toHaveBeenCalled()
  })

  it('waits for host mods and routes refresh before showing install success', async () => {
    vi.mocked(apiFetch).mockResolvedValueOnce(new Response(JSON.stringify({ success: true, message: 'ok' })))
    let finishRefresh: (() => void) | undefined
    const pendingRefresh = vi.fn(() => new Promise<void>((resolve) => { finishRefresh = resolve }))
    const state = useModStoreState()
    const actions = useModStoreActions(state, {
      ...deps,
      modsStore: { refresh: pendingRefresh } as never,
    })
    const mod = { id: 'demo-mod', name: '演示模块', is_installed: false } as StoreModRow

    const installing = actions.installMod(mod)
    await vi.waitFor(() => expect(pendingRefresh).toHaveBeenCalled())
    expect(appAlert).not.toHaveBeenCalled()

    finishRefresh?.()
    await installing
    expect(appAlert).toHaveBeenCalledWith('安装成功')
  })
})
