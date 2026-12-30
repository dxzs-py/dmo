import { describe, it, expect } from 'vitest'
import {
  buildRenderBlocks,
  ensureToolBlock,
  applyReasoningEvent,
  applyBlocksSnapshot,
} from '../timeline'

describe('timeline 工具（统一有序工作流）', () => {
  it('buildRenderBlocks 保留时间线顺序并补齐缺失的工具块', () => {
    const blocks = [
      { id: 'r1', type: 'reasoning', content: '思考', duration: 1, finished: true },
      { id: 't1', type: 'text', content: '正文' },
      { id: 'tool-1', type: 'tool', toolCallId: 'call_1' },
    ]
    const result = buildRenderBlocks(blocks, [
      { id: 'call_1' },
      { id: 'call_2' },
    ])
    expect(result.map(b => b.type)).toEqual(['reasoning', 'text', 'tool', 'tool'])
    expect(result[3].toolCallId).toBe('call_2')
    expect(result).toHaveLength(4)
  })

  it('ensureToolBlock 按 toolCallId 幂等插入工具块', () => {
    const target = { blocks: [] }
    expect(ensureToolBlock(target, 'call_1')).toBe(true)
    expect(ensureToolBlock(target, 'call_1')).toBe(false)
    expect(target.blocks).toEqual([{ id: 'tool-call_1', type: 'tool', toolCallId: 'call_1' }])
  })

  it('applyReasoningEvent 使用 blocks 快照并更新完成态', () => {
    const target = { blocks: [] }
    const blocks = [
      { id: 'r1', type: 'reasoning', content: '完整思考', duration: 2.5, finished: true },
    ]
    applyReasoningEvent(target, {
      blockId: 'r1',
      content: '完整思考',
      duration: 2.5,
      finished: true,
      blocks,
    })
    expect(target.blocks).toHaveLength(1)
    expect(target.blocks[0].finished).toBe(true)
    expect(target.reasoning).toEqual({ content: '完整思考', duration: 2.5 })
  })

  it('applyBlocksSnapshot 忽略空快照', () => {
    const target = { blocks: [{ id: 't1', type: 'text', content: 'x' }] }
    expect(applyBlocksSnapshot(target, [])).toBe(false)
    expect(target.blocks).toHaveLength(1)
  })
})
