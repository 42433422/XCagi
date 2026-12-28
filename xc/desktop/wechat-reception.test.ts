import { describe, expect, it, vi } from 'vitest'

vi.mock('electron', () => ({ app: { getPath: () => '/tmp' } }))

import { latestIncoming } from './wechat-reception'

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
