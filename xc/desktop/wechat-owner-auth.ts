export type ReceptionShell = 'admin' | 'enterprise'
type Cookie = { name: string; value: string }
type PublicIdentity = { shell: ReceptionShell; user: string; tenant: string; market: string }
type ObjectRecord = Record<string, unknown>
const record = (v: unknown): ObjectRecord => v && typeof v === 'object' ? v as ObjectRecord : {}
const identityKey = (v: unknown) => (typeof v === 'number' || typeof v === 'string') && String(v).trim() ? String(v).trim() : ''

export function receptionCookie(shell: ReceptionShell, cookies: readonly Cookie[]) {
  const name = shell === 'admin' ? 'admin_session_id' : 'session_id'
  const matches = cookies.filter(c => c.name === name && c.value)
  const csrf = cookies.filter(c => c.name === 'csrf_token' && c.value)
  if (matches.length !== 1 || csrf.length !== 1) throw new Error('微信接待所属账号未登录或会话不明确，请重新登录后开启')
  return { name, sid: matches[0].value, csrf: decodeURIComponent(csrf[0].value) }
}

export function receptionOwner(shell: ReceptionShell, result: unknown): PublicIdentity {
  const response = record(result)
  const data = record(response.data)
  const user = identityKey(data.local_user_id)
  const tenant = identityKey(data.tenant_id)
  const market = identityKey(data.market_user_id)
  const isAdmin = data.market_is_admin === true
  if (response.success !== true || !user || !tenant || data.impersonating_market_user_id != null ||
      (shell === 'admin' ? data.account_kind !== 'admin' || !isAdmin || !market :
        !['enterprise', 'personal'].includes(String(data.account_kind)) || data.market_is_admin !== false)) {
    throw new Error('微信接待账号与工作台不一致，请重新登录正确账号')
  }
  return { shell, user, tenant, market }
}

export function sameReceptionOwner(a: PublicIdentity, b: PublicIdentity): boolean {
  return a.shell === b.shell && a.user === b.user && a.tenant === b.tenant && a.market === b.market
}

/** One physical WeChat desktop can be served by exactly one controller generation. */
export class ReceptionLease {
  private active: symbol | undefined
  claim(): symbol {
    if (this.active) throw new Error('另一工作台仍在接待或收尾，请在原工作台停止后再开启')
    this.active = Symbol('wechat-reception')
    return this.active
  }
  owns(token: symbol | undefined): boolean { return Boolean(token && token === this.active) }
  release(token: symbol | undefined): void {
    if (this.owns(token)) this.active = undefined
  }
}

// The desktop holds the approved peer for one signed reception run only.
// Never derive the peer from a display name, OCR text or a model response.
export function ownerPeer(item: ObjectRecord): string {
  const peer = identityKey(item.verified_peer)
  const account = identityKey(item.receiving_account)
  return item.is_group === false && peer && account && peer !== account &&
    peer === item.username && !peer.includes('@chatroom') ? JSON.stringify([account, peer]) : ''
}

export function ownerChatBody(message: string, turnId: string) {
  return { message, context: { turn_id: turnId }, source: 'wechat_owner' }
}
