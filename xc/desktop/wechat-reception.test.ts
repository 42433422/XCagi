import { describe, expect, it, vi } from 'vitest'

vi.mock('electron', () => ({ app: { getPath: () => '/tmp' } }))

import { csShouldHandleChat, csUnreadCandidate, isGroupChatTitle, latestIncoming, parseCsImConfig } from './wechat-reception'

type RawItem = { t: string; x: number; y: number; w: number; h: number; selfMsg?: boolean; orange?: boolean }

function makeScan(items: RawItem[]) {
  return { ok: true, width: 1307, height: 625, inputTop: 477, items }
}

const cardBoxes = [
  { t: '¥100.00', x: 558, y: 92, w: 54, h: 14 },
  { t: '已收款', x: 558, y: 114, w: 40, h: 14 },
  { t: '微信转账', x: 512, y: 142, w: 50, h: 12 },
]

describe('wechat transfer card grouping and direction', () => {
  it('aggregates amount/status/footer into one incoming message instead of footer only', () => {
    const items: RawItem[] = cardBoxes.map(b => ({ ...b, selfMsg: false, orange: true }))
    const inc = latestIncoming(makeScan(items), 433, 845)
    expect(inc).not.toBeNull()
    expect(inc!.text).toContain('¥100.00')
    expect(inc!.text).toContain('已收款')
    expect(inc!.text).toContain('微信转账')
    expect(inc!.text).toContain('对方付钱给我方')
    expect(inc!.text).not.toBe('微信转账')
  })

  it('ignores self-sent orange card at bottom (发钱不再被当成对方收钱)', () => {
    const items: RawItem[] = cardBoxes.map(b => ({ ...b, selfMsg: true, orange: true }))
    expect(latestIncoming(makeScan(items), 433, 845)).toBeNull()

    const withLaterMsg = latestIncoming(makeScan([
      ...items,
      { t: '谢谢老板，钱收到了', x: 520, y: 200, w: 120, h: 16, selfMsg: false },
    ]), 433, 845)
    expect(withLaterMsg).not.toBeNull()
    expect(withLaterMsg!.text).toBe('谢谢老板，钱收到了')
    const selfHistory = withLaterMsg!.history.find(h => h.startsWith('我：'))
    expect(selfHistory).toContain('我方付钱给对方')
    expect(selfHistory).toContain('¥100.00')
  })

  it('keeps two consecutive transfer cards separate when gap exceeds intra-card line gap', () => {
    const items: RawItem[] = [
      { t: '¥100.00', x: 558, y: 80, w: 54, h: 14, selfMsg: false, orange: true },
      { t: '微信转账', x: 512, y: 102, w: 50, h: 12, selfMsg: false, orange: true },
      { t: '¥50.00', x: 558, y: 156, w: 54, h: 14, selfMsg: false, orange: true },
      { t: '微信转账', x: 512, y: 178, w: 50, h: 12, selfMsg: false, orange: true },
    ]
    const inc = latestIncoming(makeScan(items), 433, 845)
    expect(inc).not.toBeNull()
    expect(inc!.text).toContain('¥50.00')
    expect(inc!.text).not.toContain('¥100.00')
  })
})

describe('用户客服员工接线目标与群聊判定', () => {
  const allow = ['泷', '变树']

  it('接管名单与专属名单里的人，排除系统号/新闻号和搜一搜噪声', () => {
    const cfg = parseCsImConfig({ wechat_contacts: ['蒋客户'] })
    expect(csShouldHandleChat('蒋客户', false, cfg, allow)).toBe(true)
    expect(csUnreadCandidate('蒋客户', cfg, allow)).toBe(true)
    expect(csShouldHandleChat('张玉龙', false, cfg, ['泷', '变树', '张玉龙'])).toBe(true)
    expect(csShouldHandleChat('张玉龙', false, cfg, allow)).toBe(false)
    expect(csUnreadCandidate('博安D1打印群', cfg, allow)).toBe(false)
    expect(csShouldHandleChat('文件传输助手', false, cfg, allow)).toBe(false)
    expect(csShouldHandleChat('騰讯新闻', false, cfg, allow)).toBe(false)
    expect(csShouldHandleChat('六搜一搜', false, cfg, allow)).toBe(false)
  })

  it('只接业务相关对应群聊，任何带群字但未指派的群不当私聊', () => {
    const cfg = parseCsImConfig({ wechat_groups: ['启航项目对接'], wechat_dm: true })
    expect(csShouldHandleChat('启航项目对接 (128)', true, cfg, allow)).toBe(true)
    expect(csShouldHandleChat('修茈客户交流群 (45)', true, cfg, allow)).toBe(true)
    expect(csUnreadCandidate('客户售后对接…', cfg, allow)).toBe(true)
    expect(csShouldHandleChat('博安D1打印群', true, cfg, allow)).toBe(false)
    expect(csShouldHandleChat('博安D1打印群', false, cfg, allow)).toBe(false)
    expect(csShouldHandleChat('老同学群 (23)', true, cfg, allow)).toBe(false)
    expect(csShouldHandleChat('一家人', true, cfg, allow)).toBe(false)
  })

  it('带 AI 的群不区分大小写接入，私聊人名含 AI 不被误当群', () => {
    const cfg = parseCsImConfig({})
    expect(csShouldHandleChat('AI实战交流群 (88)', true, cfg, allow)).toBe(true)
    expect(csShouldHandleChat('ai工具研习社 (120)', true, cfg, allow)).toBe(true)
    expect(csShouldHandleChat('Ai 应用先锋圈', true, cfg, allow)).toBe(true)
    expect(csUnreadCandidate('AI玩家大本营', cfg, allow)).toBe(true)
    expect(csShouldHandleChat('家人AI闲聊群', true, cfg, allow)).toBe(false)
    expect(csShouldHandleChat('博安D1打印群', true, cfg, allow)).toBe(false)
    expect(csShouldHandleChat('AI小张', false, cfg, allow)).toBe(false)
  })

  it('微信群标题带人数后缀（分两个OCR块）时正确识别为群聊', () => {
    const cfg = parseCsImConfig({})
    const scan = {
      ok: true, width: 1307, height: 625,
      items: [
        { t: '修茈客户对接', x: 450, y: 20, w: 90, h: 16, selfMsg: false },
        { t: '(123)', x: 545, y: 20, w: 40, h: 16, selfMsg: false },
      ],
    }
    expect(isGroupChatTitle(scan, 433, '修茈客户对接', cfg)).toBe(true)
    expect(isGroupChatTitle({ ok: true, width: 1307, height: 625, items: [{ t: '张玉龙', x: 450, y: 20, w: 50, h: 16 }] }, 433, '张玉龙', cfg)).toBe(false)
  })
})

describe('bounded idle identity recovery', () => {
  it('pauses only classified transport errors within the same active session', async () => {
    const { idleReceptionRecoveryAllowed: allowed, ReceptionBackendUnavailable } = await import('./wechat-reception')
    const transient = new ReceptionBackendUnavailable('temporary')
    expect(allowed(transient, 100, undefined, true, true)).toBe(true)
    expect(allowed(transient, 60_099, 100, true, true)).toBe(true)
    expect(allowed(transient, 60_100, 100, true, true)).toBe(false)
    expect(allowed(transient, 99, 100, true, true)).toBe(false)
    expect(allowed(transient, 100, undefined, false, true)).toBe(false)
    expect(allowed(transient, 100, undefined, true, false)).toBe(false)
    for (const message of ['401', '403', 'invalid identity', '503']) {
      expect(allowed(new Error(message), 100, undefined, true, true)).toBe(false)
    }
  })
})

describe('local inbox consecutive message batching', () => {
  const item = (text: string, create_time: number, local_id: number) => ({
    contact: '变树', text, create_time, local_id, is_group: false,
  })

  it('combines consecutive unread texts instead of only last emoji', async () => {
    const { localInboxBatch } = await import('./wechat-reception')
    const nowSec = Math.floor(Date.now() / 1000)
    const b = localInboxBatch([
      item('新年快乐修辞科技', nowSec - 3, 98),
      item('[捂脸][捂脸][捂脸]', nowSec, 99),
    ])
    expect(b).not.toBeNull()
    expect(b!.text).toBe('新年快乐修辞科技\n[捂脸][捂脸][捂脸]')
    expect(b!.raw.local_id).toBe(99)
  })

  it('excludes messages at or before processed cursor and skips old first-seen backlog', async () => {
    const { localInboxBatch } = await import('./wechat-reception')
    const nowSec = Math.floor(Date.now() / 1000)
    const prevTs = (nowSec - 4) * 1000
    const b = localInboxBatch([
      item('已处理过', nowSec - 5, 1),
      item('新的第一句', nowSec - 2, 2),
      item('新的第二句', nowSec, 3),
    ], prevTs, nowSec * 1000)
    expect(b!.text).toBe('新的第一句\n新的第二句')
    expect(localInboxBatch([item('旧的祝福', nowSec - 7 * 3600, 1)], 0, nowSec * 1000)).toBeNull()
  })

  it('caps burst to latest four messages within ten minutes', async () => {
    const { localInboxBatch } = await import('./wechat-reception')
    const nowSec = Math.floor(Date.now() / 1000)
    const items = [
      item('很早的消息', nowSec - 1200, 0),
      ...[1, 2, 3, 4, 5].map(i => item(`第${i}句`, nowSec - 6 + i, i)),
    ]
    const b = localInboxBatch(items, 0, nowSec * 1000)
    expect(b!.text).toBe('第2句\n第3句\n第4句\n第5句')
  })
})
