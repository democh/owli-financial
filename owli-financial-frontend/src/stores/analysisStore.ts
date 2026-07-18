/**
 * 分析 Store（基本面 / 宏观 / 研报）
 *
 * 数据来源双通道：
 * - REST 主动拉取：`/api/analysis/{fundamental|macro|research}/{tool_name}`（GET，query 传参）
 *   面板点击 section 按钮时调用，返回 { success, section, data, ... }。
 * - 事件被动联动：Agent 调用 fundamental/macro/research 工具时，后端经 `/ws/market`
 *   广播 `fundamental_result` / `macro_result` / `research_result`，由 marketStore.handleEvent
 *   转发到本 store（见 marketStore）。二者写入同一份 section 数据，实现「Agent 分析即时上屏」。
 *
 * 数据形状（data: Any，由 section 决定）统一交给 AnalysisDataView 自适应渲染。
 *
 * 宏观指标缓存键：
 *  宏观组的 `get_macro_indicator` 工具按 indicator 参数分槽缓存，键形如
 *  `macro_indicator:cpi` / `macro_indicator:ppi`，使切换指标时每个指标
 *  独立命中、独立 loading/error，避免旧缓存挡住新请求。
 */
import { create } from 'zustand'

// ── 端点辅助（与 marketStore 保持一致） ──
function apiBase(): string {
  const envUrl = import.meta.env.VITE_API_URL as string | undefined
  if (envUrl) return envUrl.replace(/\/+$/, '')
  const proto = window.location.protocol === 'https:' ? 'https' : 'http'
  return `${proto}://${window.location.hostname}:8000`
}

// ── 类型 ──

export type AnalysisGroup = 'fundamental' | 'macro' | 'research' | 'sentiment'

export interface SectionEntry {
  section: string
  data: unknown
  extra?: Record<string, unknown>
  updatedAt: number
}

// fundamental / research 按 symbol -> section 归档；macro 无 symbol，用固定 key '_'
type SymbolSections = Record<string, Record<string, SectionEntry>>

interface AnalysisState {
  fundamental: SymbolSections
  macro: Record<string, SectionEntry>
  research: SymbolSections
  sentiment: SymbolSections
  // 每组的加载状态：key = `${group}:${tool}`（宏观指标工具追加 :indicator）
  loading: Record<string, boolean>
  error: Record<string, string | null>
  // 工具发现（/api/analysis/tools）
  tools: Record<AnalysisGroup, string[]>
  toolsLoaded: boolean

  fetchTools: () => Promise<void>
  fetchSection: (group: AnalysisGroup, tool: string, args?: Record<string, string>) => Promise<void>
  ingestEvent: (group: AnalysisGroup, symbol: string | null, section: string, data: unknown, extra?: Record<string, unknown>, macroIndicator?: string) => void
  clearSymbol: (group: AnalysisGroup, symbol: string | null) => void
}

const MACRO_KEY = '_'

function normSymbolKey(symbol: string | null | undefined): string {
  const s = (symbol || '').trim().toUpperCase()
  return s || MACRO_KEY
}

/** 宏观 section 键（按 indicator 分槽）。其他 section 原样返回。 */
function macroSectionKey(section: string, indicator?: string): string {
  return indicator ? `${section}:${indicator}` : section
}

export const useAnalysisStore = create<AnalysisState>((set, get) => ({
  fundamental: {},
  macro: {},
  research: {},
  sentiment: {},
  loading: {},
  error: {},
  tools: { fundamental: [], macro: [], research: [], sentiment: [] },
  toolsLoaded: false,

  fetchTools: async () => {
    if (get().toolsLoaded) return
    try {
      const resp = await fetch(`${apiBase()}/api/analysis/tools`)
      if (!resp.ok) return
      const data = await resp.json()
      const groups = (data.groups || {}) as Record<string, string[]>
      set({
        tools: {
          fundamental: groups.fundamental || [],
          macro: groups.macro || [],
          research: groups.research || [],
          sentiment: groups.sentiment || [],
        },
        toolsLoaded: true,
      })
    } catch { /* ignore */ }
  },

  fetchSection: async (group, tool, args = {}) => {
    // 宏观指标按 indicator 分槽（独立 loading/error/缓存），切换指标不会互相阻塞
    const macroInd = group === 'macro' && tool === 'get_macro_indicator' ? (args.indicator || '') : undefined
    const lk = macroInd ? `${group}:${tool}:${macroInd}` : `${group}:${tool}`
    set((s) => ({ loading: { ...s.loading, [lk]: true }, error: { ...s.error, [lk]: null } }))
    try {
      const params = new URLSearchParams(args)
      const qs = params.toString()
      const url = `${apiBase()}/api/analysis/${group}/${tool}${qs ? `?${qs}` : ''}`
      const resp = await fetch(url)
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`)
      const payload = await resp.json()
      if (payload && payload.success === false) {
        throw new Error(String(payload.message || payload.error || payload.detail || '工具执行失败'))
      }
      const section = (payload.section as string) || tool
      const symbol = (payload.symbol as string) || args.symbol || null
      const { section: _s, symbol: _sy, data, success: _ok, ...extra } = payload || {}
      void _s; void _sy; void _ok
      get().ingestEvent(group, group === 'macro' ? null : symbol, section, data, extra, macroInd)
    } catch (e) {
      set((s) => ({ error: { ...s.error, [lk]: String(e instanceof Error ? e.message : e) } }))
    } finally {
      set((s) => ({ loading: { ...s.loading, [lk]: false } }))
    }
  },

  ingestEvent: (group, symbol, section, data, extra, macroIndicator) => {
    const entry: SectionEntry = { section, data, extra, updatedAt: Date.now() }
    if (group === 'macro') {
      const key = macroSectionKey(section, macroIndicator)
      set((s) => ({ macro: { ...s.macro, [key]: entry } }))
      return
    }
    const key = normSymbolKey(symbol)
    set((s) => {
      const bucket = group === 'fundamental' ? s.fundamental : group === 'research' ? s.research : s.sentiment
      const prevSections = bucket[key] || {}
      const nextBucket: SymbolSections = { ...bucket, [key]: { ...prevSections, [section]: entry } }
      if (group === 'fundamental') return { fundamental: nextBucket }
      if (group === 'research') return { research: nextBucket }
      return { sentiment: nextBucket }
    })
  },

  clearSymbol: (group, symbol) => {
    if (group === 'macro') { set({ macro: {} }); return }
    const key = normSymbolKey(symbol)
    set((s) => {
      const bucket = group === 'fundamental' ? { ...s.fundamental } : group === 'research' ? { ...s.research } : { ...s.sentiment }
      delete bucket[key]
      if (group === 'fundamental') return { fundamental: bucket }
      if (group === 'research') return { research: bucket }
      return { sentiment: bucket }
    })
  },
}))
