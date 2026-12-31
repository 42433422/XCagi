import { EventEmitter } from 'node:events'
import { describe, expect, it, vi, afterEach } from 'vitest'
const realDelay = (ms: number) => new Promise(resolve => setTimeout(resolve, ms))
const mock = vi.hoisted(() => ({
  authStatus: 200, actor: 'fixture-admin', session: 'fixture-session', netError: '',
  calls: [] as string[], native: [] as string[],
}))
vi.mock('electron', () => ({ app: { getPath: () => '/synthetic' } }))
vi.mock('./backend-env', () => ({ desktopWorkspaceToken: 'synthetic-test-only' }))
vi.mock('./desktop-config', () => ({ DEFAULT_PORT: 0 }))
vi.mock('node:fs', () => ({
  existsSync: () => true, mkdirSync: () => {},
  promises: { stat: async () => ({ mtimeMs: 1 }),
    readFile: async (path: string) => path.endsWith('allowlist.json') ? '["demo"]' : '{}',
    appendFile: async () => {}, writeFile: async () => {} },
}))
vi.mock('node:child_process', () => ({
  execFile: vi.fn(),
  spawn: () => {
    const proc = Object.assign(new EventEmitter(), {
      stdout: Object.assign(new EventEmitter(), { setEncoding: () => {} }),
      stderr: new EventEmitter(), exitCode: null, killed: false,
      kill: () => {},
      stdin: { write: (value: string) => {
        const { id, cmd } = JSON.parse(value)
        mock.native.push(cmd)
        const result = cmd === 'status' ? { screenPreflight: true, axTrusted: true, running: true, window: true }
          : cmd === 'watch' ? { ok: false } : { ok: true }
        proc.stdout.emit('data', JSON.stringify({ id, ...result }) + '\n')
      }},
    })
    return proc
  },
}))
vi.mock('node:http', () => ({
  request: (options: {path: string}, receive: (response: EventEmitter) => void) => {
    const req = Object.assign(new EventEmitter(), {
      setTimeout: () => {}, destroy: () => {},
      end: () => {
        mock.calls.push(options.path)
        if (mock.netError) {
          const code = mock.netError
          setTimeout(() => req.emit('error', Object.assign(new Error(`connect ${code}`), { code })), 5)
          return
        }
        const auth = options.path === '/api/auth/me'
        const res = Object.assign(new EventEmitter(), { statusCode: auth ? mock.authStatus : 200 })
        receive(res)
        const body = auth ? { success: true, data: {
          local_user_id: mock.actor, tenant_id: 'fixture-tenant', market_user_id: 'fixture-market',
          account_kind: 'admin', market_is_admin: true,
        }} : { ok: true, items: [] }
        res.emit('data', Buffer.from(JSON.stringify(body)))
        res.emit('end')
      },
    })
    return req
  },
}))
import { wechatReception } from './wechat-reception'

let stop: (() => Promise<unknown>) | undefined
async function start(backendLive = () => true, recover: () => Promise<void> = async () => {}) {
  const frame = {}
  let handle!: (e: unknown, body: unknown) => Promise<Record<string, unknown>>
  const admin = {
    ipc: { handle: (_: string, handler: typeof handle) => { handle = handler } },
    mainFrame: frame, isDestroyed: () => false, once: () => {}, on: () => {}, send: () => {},
    session: { cookies: { get: async () => [
      ...(mock.session ? [{ name: 'admin_session_id', value: mock.session }] : []),
      { name: 'csrf_token', value: 'synthetic' },
    ] } },
  }
  wechatReception(admin as never, backendLive, recover, 'admin')
  const call = (action: string) => handle({ senderFrame: frame }, { action })
  stop = () => call('stop')
  expect((await call('start')).running).toBe(true)
  return call
}
async function pause(call: Awaited<ReturnType<typeof start>>) {
  mock.authStatus = 503
  // Simulate an idle wake after the identity refresh interval expired.
  vi.setSystemTime(Date.now() + 6000)
  await vi.advanceTimersByTimeAsync(10)
  const status = await call('status')
  expect(status.running).toBe(true)
  expect(String(status.status)).toContain('已暂停')
}
afterEach(async () => {
  await stop?.()
  stop = undefined
  vi.useRealTimers()
  mock.authStatus = 200
  mock.netError = ''
  mock.actor = 'fixture-admin'
  mock.session = 'fixture-session'
  mock.calls.length = mock.native.length = 0
})
describe('actual reception IPC lifecycle with a synthetic backend/native agent', () => {
  it('does no business I/O during pause; resumes only after same owner/session auth', async () => {
    vi.useFakeTimers()
    const call = await start()
    await pause(call)
    mock.calls.length = mock.native.length = 0
    await vi.advanceTimersByTimeAsync(6000)
    expect(mock.calls.length).toBeGreaterThan(0)
    expect(mock.calls.every(p => p === '/api/auth/me')).toBe(true)
    expect(mock.native).toEqual([])
    mock.authStatus = 200
    await vi.advanceTimersByTimeAsync(3000)
    const status = await call('status')
    expect(status.running).toBe(true)
    expect(String(status.status)).not.toContain('已暂停')
    expect(mock.calls).toContain('/api/desktop/automation/wechat-local-inbox')
  })
  it.each(['401', '403', 'owner', 'session', 'logout', 'timeout', 'clock-backward'] as const)('stops, rather than resumes, after %s', async cause => {
    vi.useFakeTimers()
    const call = await start()
    await pause(call)
    mock.calls.length = mock.native.length = 0
    mock.authStatus = cause === '401' ? 401 : cause === '403' ? 403 : cause === 'timeout' ? 503 : 200
    if (cause === 'owner') mock.actor = 'other-fixture-admin'
    if (cause === 'session') mock.session = 'other-fixture-session'
    if (cause === 'logout') mock.session = ''
    if (cause === 'clock-backward') vi.setSystemTime(Date.now() - 10_000)
    await vi.advanceTimersByTimeAsync(cause === 'timeout' ? 65_000 : 3000)
    const status = await call('status')
    expect(status.running).toBe(false)
    expect(String(status.status)).toContain('请重新开启')
    expect(mock.calls.every(p => p === '/api/auth/me')).toBe(true)
    expect(mock.native).toEqual([])
  })
})

describe('verified backend probe during actual reception IPC pause', () => {
  it('runs the existing verified probe once, remains paused and stops within the deadline even if the probe never returns', async () => {
    vi.useFakeTimers()
    let live = true
    const recover = vi.fn(() => new Promise<void>(() => {}))
    const call = await start(() => live, recover)
    live = false
    mock.calls.length = mock.native.length = 0
    await vi.advanceTimersByTimeAsync(10_000)
    expect(String((await call('status')).status)).toContain('已暂停')
    expect(recover).toHaveBeenCalledTimes(1)
    expect(mock.calls).toEqual([])
    expect(mock.native).toEqual([])
    await vi.advanceTimersByTimeAsync(55_000)
    expect((await call('status')).running).toBe(false)
    expect(String((await call('status')).status)).toContain('请重新开启')
    expect(recover).toHaveBeenCalledTimes(1)
    expect(mock.calls).toEqual([])
    expect(mock.native).toEqual([])
  })
  it.each(['resume', 'stop', 'owner-change'] as const)('checks current identity after a delayed successful probe: %s', async outcome => {
    vi.useFakeTimers()
    let live = true
    let finishProbe!: () => void
    const recover = vi.fn(() => new Promise<void>(resolve => {
      finishProbe = () => { live = true; resolve() }
    }))
    const call = await start(() => live, recover)
    live = false
    mock.calls.length = mock.native.length = 0
    await vi.advanceTimersByTimeAsync(6000)
    expect(String((await call('status')).status)).toContain('已暂停')
    expect(recover).toHaveBeenCalledTimes(1)
    expect(mock.calls).toEqual([])
    expect(mock.native).toEqual([])
    if (outcome === 'stop') await call('stop')
    if (outcome === 'owner-change') mock.actor = 'another-fixture-admin'
    finishProbe()
    await vi.advanceTimersByTimeAsync(3000)
    expect(recover).toHaveBeenCalledTimes(1)
    expect((await call('status')).running).toBe(outcome === 'resume')
    if (outcome === 'resume') {
      expect(mock.calls[0]).toBe('/api/auth/me')
    } else {
      expect(mock.calls.every(p => p === '/api/auth/me')).toBe(true)
      expect(mock.native).toEqual([])
    }
  })
})

describe('active polling loop outage recovery with real timers (no clock jump)', () => {
  it('enters bounded pause and auto-resumes when /api/auth/me returns 503 mid-poll while live() lags', async () => {
    vi.useRealTimers()
    const call = await start() // live() stays true, as cached desktop health flags do briefly
    await realDelay(600) // continuous real-timer polling refreshes lastIdentityCheck every loop
    mock.calls.length = 0
    mock.authStatus = 503
    await realDelay(1200)
    const paused = await call('status')
    expect(paused.running).toBe(true)
    expect(String(paused.status)).toContain('已暂停')
    mock.calls.length = 0
    await realDelay(1500)
    // While paused, business endpoints are not polled; only identity verification continues
    expect(mock.calls.length).toBeGreaterThan(0)
    expect(mock.calls.every(p => p === '/api/auth/me')).toBe(true)
    mock.authStatus = 200
    await realDelay(2500)
    const resumed = await call('status')
    expect(resumed.running).toBe(true)
    expect(String(resumed.status)).not.toContain('已暂停')
    expect(mock.calls).toContain('/api/desktop/automation/wechat-local-inbox')
  })

  it('enters bounded pause and auto-resumes on ECONNREFUSED mid-poll instead of stopping', async () => {
    vi.useRealTimers()
    const call = await start()
    await realDelay(600)
    mock.netError = 'ECONNREFUSED'
    await realDelay(1200)
    const paused = await call('status')
    expect(paused.running).toBe(true)
    expect(String(paused.status)).toContain('已暂停')
    mock.netError = ''
    await realDelay(2500)
    const resumed = await call('status')
    expect(resumed.running).toBe(true)
    expect(String(resumed.status)).not.toContain('已暂停')
  })
})
