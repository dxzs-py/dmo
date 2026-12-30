/**
 * 统一有序工作流时间线工具（前端 camelCase 视图）
 *
 * 时间线 blocks 是过程展示的唯一真源（后端 ChatMessage.blocks /
 * ResearchTask.blocks / subagent_contents[thread_id].blocks 同构）：
 * - reasoning: { id, type, content, duration, finished }
 * - text:      { id, type, content }
 * - tool:      { id, type, toolCallId }
 * - divider:   { id, type, label }
 */

const VALID_TYPES = new Set(['reasoning', 'text', 'tool', 'divider'])

export function normalizeBlocks(raw) {
  if (!Array.isArray(raw)) return []
  return raw.filter((block) => block && typeof block === 'object' && VALID_TYPES.has(block.type))
}

export function ensureBlocksArray(target) {
  if (!target || typeof target !== 'object') return []
  if (!Array.isArray(target.blocks)) target.blocks = []
  return target.blocks
}

/** 用后端/事件快照更新目标对象的 blocks（非空数组才覆盖）。 */
export function applyBlocksSnapshot(target, blocks) {
  if (!target || !Array.isArray(blocks) || blocks.length === 0) return false
  const normalized = normalizeBlocks(blocks)
  if (normalized.length === 0) return false
  target.blocks = normalized
  const ver = target.versions?.[target.currentVersion]
  if (ver && target.currentVersion !== undefined) {
    ver.blocks = normalized
  }
  return true
}

/**
 * 确保工具调用在 blocks 中有对应工具块（按 toolCallId 幂等）。
 * 用于工具事件先于 blocks 快照到达时的实时渲染顺序补齐。
 */
export function ensureToolBlock(target, toolCallId) {
  if (!target || !toolCallId) return false
  const blocks = ensureBlocksArray(target)
  if (blocks.some((b) => b.type === 'tool' && b.toolCallId === toolCallId)) return false
  blocks.push({ id: `tool-${toolCallId}`, type: 'tool', toolCallId })
  return true
}

/**
 * 渲染前补齐：把所有尚未出现在 blocks 中的工具调用按给定顺序补到末尾，
 * 保证工具卡不会因事件时序（工具事件先到/快照滞后）而消失。
 */
export function buildRenderBlocks(blocks, toolCalls = []) {
  const list = normalizeBlocks(blocks).map((b) => ({ ...b }))
  const known = new Set(list.filter((b) => b.type === 'tool').map((b) => b.toolCallId))
  for (const tc of toolCalls || []) {
    const id = tc?.id || tc?.toolCallId
    if (!id || known.has(id)) continue
    list.push({ id: `tool-${id}`, type: 'tool', toolCallId: id })
    known.add(id)
  }
  return list
}

function makeBlockId(prefix) {
  return `${prefix}-${Math.random().toString(36).slice(2, 10)}`
}

/**
 * 应用 reasoning 事件到目标对象的 blocks：
 * - 有 blocks 快照：直接使用快照；
 * - 无快照：按 blockId 定位更新，否则新建思考块。
 */
export function applyReasoningEvent(target, data = {}) {
  if (!target) return null
  if (Array.isArray(data.blocks) && data.blocks.length > 0) {
    applyBlocksSnapshot(target, data.blocks)
  }
  const blockId = data.blockId || data.block_id
  const content = data.content || ''
  if (!blockId && !content) return null
  const blocks = ensureBlocksArray(target)
  let block = blockId ? blocks.find((b) => b.id === blockId) : null
  if (!block) {
    if (Array.isArray(data.blocks) && data.blocks.length > 0) {
      block = blocks.find((b) => b.type === 'reasoning' && (blockId ? b.id === blockId : b.content === content))
    }
    if (!block) {
      block = {
        id: blockId || makeBlockId('reasoning'),
        type: 'reasoning',
        content: '',
        duration: 0,
        finished: false,
      }
      blocks.push(block)
    }
  }
  if (content) block.content = content
  if (typeof data.duration === 'number') block.duration = data.duration
  if (data.finished === true) block.finished = true
  if (data.finished === false) block.finished = false
  // 兼容详情面板/旧读取点：保留单条 reasoning 摘要
  target.reasoning = { content: block.content || content, duration: block.duration || 0 }
  return block
}

/** 应用正文增量到 blocks（无 blocks 快照时的实时兜底路径）。 */
export function applyTextChunk(target, delta, blockId) {
  if (!target || !delta) return null
  const blocks = ensureBlocksArray(target)
  let block = blockId ? blocks.find((b) => b.id === blockId) : null
  if (!block) {
    const last = blocks[blocks.length - 1]
    if (!blockId && last && last.type === 'text') {
      block = last
    } else {
      block = { id: blockId || makeBlockId('text'), type: 'text', content: '' }
      blocks.push(block)
    }
  }
  block.content = (block.content || '') + delta
  return block
}

export function isReasoningBlockStreaming(block, messageStreaming = false) {
  if (!block || block.type !== 'reasoning') return false
  if (block.finished === true) return false
  return messageStreaming
}
