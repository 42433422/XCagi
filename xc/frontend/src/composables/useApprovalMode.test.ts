import { beforeEach, describe, expect, it } from 'vitest'
import { useApprovalMode } from './useApprovalMode'

describe('useApprovalMode', () => {
  beforeEach(() => {
    const { setEnabled, setMode } = useApprovalMode()
    setEnabled(false)
    setMode('manual')
  })

  it('defaults to disabled manual mode', () => {
    const { state } = useApprovalMode()
    expect(state.enabled).toBe(false)
    expect(state.mode).toBe('manual')
  })

  it('setEnabled toggles enabled', () => {
    const { state, setEnabled } = useApprovalMode()
    setEnabled(true)
    expect(state.enabled).toBe(true)
  })

  it('setMode switches between manual, auto and full', () => {
    const { state, setMode } = useApprovalMode()
    setMode('auto')
    expect(state.mode).toBe('auto')
    setMode('full')
    expect(state.mode).toBe('full')
    setMode('manual')
    expect(state.mode).toBe('manual')
  })

  it.each([
    [true, 'full', false, 'manual'],
    [false, 'full', false, 'manual'],
    [true, 'unknown', false, 'manual'],
    [true, 'auto', true, 'auto'],
    [false, 'auto', false, 'auto'],
    [true, 'manual', true, 'manual'],
  ])('restores saved enabled=%s mode=%s as enabled=%s mode=%s', async (
    enabled, mode, expectedEnabled, expectedMode,
  ) => {
    localStorage.setItem('xcagi_approval_mode', JSON.stringify({ enabled, mode }))
    const { vi } = await import('vitest')
    vi.resetModules()
    const { useApprovalMode } = await import('./useApprovalMode')
    expect(useApprovalMode().state).toEqual({ enabled: expectedEnabled, mode: expectedMode })
  })

  it('requires a fresh confirmation after disable and never persists an active full mode', () => {
    const mode = useApprovalMode()
    mode.setEnabled(true)
    mode.beginFullConfirmation()()
    expect(mode.state.mode).toBe('full')
    expect(localStorage.getItem('xcagi_approval_mode')).toBeNull()
    mode.setEnabled(false)
    mode.setEnabled(true)
    expect(mode.state.mode).toBe('manual')
  })

  it('discards a delayed dialog after a scope change or a different mode choice', () => {
    const mode = useApprovalMode()
    mode.setEnabled(true)
    const beforeSwitch = mode.beginFullConfirmation()
    mode.invalidateFullConfirmation()
    beforeSwitch()
    expect(mode.state.mode).toBe('manual')
    const beforeChoice = mode.beginFullConfirmation()
    mode.setMode('auto')
    beforeChoice()
    expect(mode.state.mode).toBe('auto')
  })

  it('uses disabled manual mode when saved JSON is malformed', async () => {
    localStorage.setItem('xcagi_approval_mode', '{invalid-json')
    const { vi } = await import('vitest')
    vi.resetModules()
    const { useApprovalMode } = await import('./useApprovalMode')
    expect(useApprovalMode().state).toEqual({ enabled: false, mode: 'manual' })
  })
})

async function loadApproval(saved?: string) {
  const { vi } = await import('vitest')
  localStorage.removeItem('xcagi_approval_mode')
  if (saved !== undefined) localStorage.setItem('xcagi_approval_mode', saved)
  vi.resetModules()
  return import('./useApprovalMode')
}

describe('local admin default approval', () => {
  it('selects enabled auto (not full) and sends chat_approval_mode=auto for new local-admin turns', async () => {
    const { useApprovalMode } = await loadApproval()
    const approval = useApprovalMode()
    approval.setLocalAdminDefault(true)
    expect(approval.state).toEqual({ enabled: true, mode: 'auto' })
    expect(approval.approvalContext()).toEqual({ chat_approval_mode: 'auto' })
    expect(localStorage.getItem('xcagi_approval_mode')).toBeNull()
  })

  it('keeps an explicit manual choice and does not attach approval context', async () => {
    const saved = JSON.stringify({ enabled: true, mode: 'manual' })
    const { useApprovalMode } = await loadApproval(saved)
    const approval = useApprovalMode()
    approval.setLocalAdminDefault(true)
    expect(approval.state).toEqual({ enabled: true, mode: 'manual' })
    expect(approval.approvalContext()).toEqual({})
  })

  it('keeps an explicit disabled auto choice turned off', async () => {
    const saved = JSON.stringify({ enabled: false, mode: 'auto' })
    const { useApprovalMode } = await loadApproval(saved)
    const approval = useApprovalMode()
    approval.setLocalAdminDefault(true)
    expect(approval.state).toEqual({ enabled: false, mode: 'auto' })
    expect(approval.approvalContext()).toEqual({})
  })

  it('does not enable anything when local admin eligibility is false (enterprise or unauthenticated)', async () => {
    const { useApprovalMode } = await loadApproval()
    const approval = useApprovalMode()
    approval.setLocalAdminDefault(false)
    expect(approval.state).toEqual({ enabled: false, mode: 'manual' })
    expect(approval.approvalContext()).toEqual({})
  })

  it('resets the implicit default after leaving local admin scope, while explicit choices persist', async () => {
    const { useApprovalMode } = await loadApproval()
    const approval = useApprovalMode()
    approval.setLocalAdminDefault(true)
    expect(approval.state.mode).toBe('auto')
    approval.setLocalAdminDefault(false)
    expect(approval.state).toEqual({ enabled: false, mode: 'manual' })
    expect(approval.implicitDefault.value).toBe(false)

    approval.setLocalAdminDefault(true)
    approval.setMode('manual')
    expect(localStorage.getItem('xcagi_approval_mode')).toBe(JSON.stringify({ enabled: true, mode: 'manual' }))
    approval.setLocalAdminDefault(false)
    approval.setLocalAdminDefault(true)
    expect(approval.state).toEqual({ enabled: true, mode: 'manual' })
  })
})
