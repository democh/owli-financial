/**
 * Agent 元数据 Store
 *
 * 管理 Agent 配置、技能、会话、Token、计划等低频更新数据。
 * 与 chatStore 分离，使 TopBar 等组件不受消息流高频更新影响。
 *
 * 会话管理：
 * - sessions / activeSessionId：会话列表与活跃 ID
 */
import { create } from 'zustand'
import type {
  ServerEvent,
  SessionSummary,
  SkillSummary,
} from '@/lib/types'

// ── 纯函数：对单个事件应用 agent 状态变更 ──

// 分析工具组→面板映射：Agent 调用相应工具时自动激活对应面板。
const FUNDAMENTAL_TOOLS = new Set([
  'get_financials', 'get_financial_indicators', 'get_valuation',
  'get_earnings_forecast', 'get_shareholders', 'get_dividends', 'compare_peers',
])
const MACRO_TOOLS = new Set([
  'get_macro_indicator', 'get_industry_data', 'get_sector_flow',
  'get_market_overview', 'get_economic_calendar',
  'get_macro_news', 'get_industry_news',
])
const RESEARCH_TOOLS = new Set([
  'get_research_reports', 'get_analyst_consensus', 'get_announcements',
  'get_company_news', 'get_stock_news', 'get_dragon_tiger',
])
const SENTIMENT_TOOLS = new Set(['analyze_sentiment'])

/**
 * 对纯数据状态应用单个事件，返回需要更新的字段。
 * 这是一个纯函数，不调用 set()，便于批量处理和会话回放。
 * 与 chatStore 的 applyEvent 对齐，确保实时与回放使用完全相同的逻辑。
 */
function applyAgentEvent(
  state: Pick<AgentState, 'planSteps' | 'marketActive' | 'fundamentalActive' | 'macroActive' | 'researchActive' | 'sentimentActive' | 'totalTokens' | 'tokenWarning' | 'model' | 'workspace' | 'tools' | 'skills'>,
  ev: ServerEvent,
): Partial<AgentState> {
  switch (ev.type) {
    case 'plan_created': {
      return {
        planSteps: {
          steps: ev.steps,
          statuses: ev.steps.map((_, i) => (i === 0 ? 'active' : 'pending')),
        },
      }
    }
    case 'plan_update': {
      const p = state.planSteps
      if (!p || !ev.steps) return {}
      const statuses = [...p.statuses]
      const statusMap: Record<string, string> = {
        completed: 'done', in_progress: 'active', pending: 'pending',
      }
      const normalize = (s: string) => s.toLowerCase().replace(/\s+/g, '')
      const normExisting = p.steps.map(normalize)
      ev.steps.forEach((u, uIdx) => {
        const normDesc = normalize(u.step)
        let matched = false
        for (let i = 0; i < p.steps.length && i < statuses.length; i++) {
          if (p.steps[i] === u.step || normExisting[i] === normDesc) {
            statuses[i] = statusMap[u.status] ?? u.status
            matched = true
            break
          }
        }
        if (!matched) {
          for (let i = 0; i < normExisting.length && i < statuses.length; i++) {
            if (normDesc && (normExisting[i].includes(normDesc) || normDesc.includes(normExisting[i]))) {
              statuses[i] = statusMap[u.status] ?? u.status
              matched = true
              break
            }
          }
        }
        if (!matched && uIdx < statuses.length) {
          statuses[uIdx] = statusMap[u.status] ?? u.status
        }
      })
      return { planSteps: { ...p, statuses } }
    }
    case 'analysis_result':
      return { marketActive: true }
    case 'tool_call': {
      // Agent 调用行情工具时激活行情面板；调用分析工具时激活对应分析面板
      const toolName = (ev as { name?: string }).name || ''
      if (FUNDAMENTAL_TOOLS.has(toolName)) return { fundamentalActive: true }
      if (MACRO_TOOLS.has(toolName)) return { macroActive: true }
      if (RESEARCH_TOOLS.has(toolName)) return { researchActive: true }
      if (SENTIMENT_TOOLS.has(toolName)) return { sentimentActive: true }
      if (toolName.startsWith('get_kline') || toolName.startsWith('get_index_kline') ||
          toolName.startsWith('draw_') ||
          toolName.startsWith('add_annotation') || toolName.startsWith('emit_signal') ||
          toolName.startsWith('run_strategy') || toolName.startsWith('fetch_history') ||
          toolName.startsWith('detect_') || toolName.startsWith('get_indicators') ||
          toolName.startsWith('list_symbols') || toolName.startsWith('list_indices') ||
          toolName.startsWith('apply_drawing_playbook') ||
          toolName.startsWith('annotate_patterns') || toolName.startsWith('clear_analysis') ||
          toolName.startsWith('analyze_symbol')) {
        return { marketActive: true }
      }
      return {}
    }
    case 'token_warning':
      return { tokenWarning: { usage_pct: ev.usage_pct, message: ev.message } }
    case 'compress_result':
      return {
        totalTokens: ev.after_tokens ?? state.totalTokens,
        tokenWarning: ev.compressed ? null : state.tokenWarning,
      }
    case 'info': {
      // 回放时 info 事件可能不存在于事件流中，但若存在则处理
      return {
        model: ev.model ?? state.model,
        workspace: ev.workspace ?? state.workspace,
        tools: ev.tools ?? state.tools,
        skills: ev.skills ?? state.skills,
        totalTokens: ev.total_tokens ?? state.totalTokens,
      }
    }
    default:
      return {}
  }
}

// ── 辅助函数：会话列表去重 + 时间戳归一化 ──

function normalizeSessions(sessions: SessionSummary[]): SessionSummary[] {
  const seen = new Set<string>()
  return sessions
    .filter((s) => {
      if (seen.has(s.session_id)) return false
      seen.add(s.session_id)
      return true
    })
    .map((s) => ({
      ...s,
      // 后端返回 updated_at 为秒级时间戳，前端统一为毫秒
      updated_at: s.updated_at < 1e12 ? s.updated_at * 1000 : s.updated_at,
    }))
}

// ── Store 定义 ──

export interface PlanState {
  steps: string[]
  statuses: string[]
}

interface AgentState {
  model: string
  workspace: string
  tools: string[]
  skills: SkillSummary[]
  totalTokens: number
  tokenWarning: { usage_pct: number; message: string } | null
  memoryResult: string | null
  marketActive: boolean
  fundamentalActive: boolean
  macroActive: boolean
  researchActive: boolean
  sentimentActive: boolean
  activeMarketKey: string | null
  planSteps: PlanState | null
  // 会话
  sessions: SessionSummary[]
  activeSessionId: string | null
  // actions
  handleEvent: (ev: ServerEvent) => void
  reset: () => void
}

export const useAgentStore = create<AgentState>((set) => ({
  model: '',
  workspace: '',
  tools: [],
  skills: [],
  totalTokens: 0,
  tokenWarning: null,
  memoryResult: null,
  marketActive: false,
  fundamentalActive: false,
  macroActive: false,
  researchActive: false,
  sentimentActive: false,
  activeMarketKey: null,
  planSteps: null,
  // 会话
  sessions: [],
  activeSessionId: null,

  handleEvent: (ev) => {
    // session 管理类事件单独处理（不在事件流中，不会被回放）
    switch (ev.type) {
      case 'session_list': {
        const deduped = normalizeSessions(ev.sessions)
        set({ sessions: deduped })
        return
      }
      case 'session_created': {
        try { localStorage.setItem('lastActiveSessionId', ev.session_id) } catch {}
        set({ activeSessionId: ev.session_id })
        return
      }
      case 'session_switched': {
        try { localStorage.setItem('lastActiveSessionId', ev.session_id) } catch {}

        // 直接从权威 turns 的 blocks 派生面板状态（不再事件回放）
        // 确保刷新后/历史加载时与实时对话渲染完全一致
        let planSteps: PlanState | null = null
        for (const turn of ev.turns ?? []) {
          for (const block of turn.blocks ?? []) {
            if (block.type === 'plan') {
              planSteps = { steps: block.steps, statuses: block.statuses }
            }
          }
        }
        set({
          activeSessionId: ev.session_id,
          totalTokens: ev.metadata?.total_tokens ?? 0,
          planSteps,
          marketActive: false,
          fundamentalActive: false,
          macroActive: false,
          researchActive: false,
          sentimentActive: false,
          tokenWarning: null,
        })
        return
      }
      case 'skill_list':
        set({ skills: ev.skills })
        return
      case 'memory_list_result':
        set({ memoryResult: ev.result })
        return
      default:
        // 会话相关事件统一走 applyAgentEvent 纯函数
        set((s) => applyAgentEvent(s, ev))
    }
  },

  reset: () => {
    set({
      model: '',
      tools: [],
      skills: [],
      totalTokens: 0,
      tokenWarning: null,
      memoryResult: null,
      marketActive: false,
      fundamentalActive: false,
      macroActive: false,
      researchActive: false,
      sentimentActive: false,
      activeMarketKey: null,
      planSteps: null,
      activeSessionId: null,
    })
  },
}))
