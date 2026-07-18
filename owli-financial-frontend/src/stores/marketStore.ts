/**
 * 行情量化 Store（REST 拉取版）
 *
 * 新版数据流：
 * - K 线 / 指标 / 支撑压力：通过 REST `/api/market/kline` 主动拉取，命中缓存 header X-Cache: hit
 * - 标的搜索：REST `/api/market/symbols`
 * - Provider 探测：REST `/api/market/providers`
 * - Agent 划线 / 标记 / 信号：仍通过 `/ws/market` 广播 (analysis_result / analysis_clear)
 * - 服务端主动刷新广播：`market_snapshot`
 *
 * 已废弃：`/ws/ingest`、`market_bar` 增量事件（浏览器插件推送链路已下线）。
 */
import { create } from 'zustand'
import { useAgentStore } from './agentStore'
import { useAnalysisStore, type AnalysisGroup } from './analysisStore'

// ── 类型 ──

export interface Bar {
  ts: number
  open: number
  high: number
  low: number
  close: number
  volume: number
  closed?: boolean
}

export interface TalibFull {
  overlap?: Record<string, number | Record<string, number>>
  momentum?: Record<string, number | Record<string, number>>
  volume?: Record<string, number>
  volatility?: Record<string, number>
  cycle?: Record<string, number | Record<string, number>>
  price?: Record<string, number>
  statistic?: Record<string, number>
  math_transform?: Record<string, number>
  math_operators?: Record<string, number>
}

export interface ChanlunResult {
  pens?: Array<{ start_ts: number; end_ts: number; direction: string; high: number; low: number; start_price?: number; end_price?: number; macd_area?: number }>
  centers?: Array<{ top: number; bottom: number; start_ts: number; end_ts: number; status: string; break_direction?: string; break_ts?: number; pen_count?: number; extended?: boolean }>
  divergences?: Array<{ type: string; ts: number; price: number; area1?: number; area2?: number }>
  buy_points?: Array<{ type: string; ts: number; price: number; center_ref?: number }>
  sell_points?: Array<{ type: string; ts: number; price: number; center_ref?: number }>
  segments?: Array<{ direction: string; start_ts: number; end_ts: number; start_price: number; end_price: number; high?: number; low?: number }>
  trend?: { direction?: 'up' | 'down' | 'range'; segment_direction?: string | null; relation_to_center?: string | null }
}

export interface TrendLineInfo {
  p0: { ts: number; price: number }
  p1: { ts: number; price: number }
  extend?: { ts: number; price: number }
  slope?: number
  touches?: number
  broken?: boolean
}

export interface TrendLinesResult {
  uptrend?: TrendLineInfo | null
  downtrend?: TrendLineInfo | null
  channel?: {
    direction?: 'up' | 'down'
    upper?: { p0: { ts: number; price: number }; p1: { ts: number; price: number } }
    lower?: { p0: { ts: number; price: number }; p1: { ts: number; price: number } }
  } | null
}

export interface MeiKaierduResult {
  phase?: 'none' | 'wave1' | 'pullback' | 'ignition'
  wave1?: { start_ts: number; start_price: number; peak_ts: number; peak_price: number; gain: number; bars: number } | null
  pullback?: { start_ts?: number; low_ts: number; low_price: number; retrace: number; avg_vol_ratio: number; ma20_held: boolean } | null
  neckline?: number | null
  trigger?: { ts: number; price: number; vol_ratio: number } | null
  target?: number | null
  score?: number
}

/** 战法形态通用输出（phase+stop+target+trigger 骨架，具体字段见各检测器文档） */
export interface BattlePatternResult {
  phase?: string
  stop?: number | null
  target?: number | null
  trigger?: { ts: number; price: number; vol_ratio?: number } | null
  // longhuitou
  wave?: { start_ts: number; start_price: number; peak_ts: number; peak_price: number; gain: number } | null
  pullback?: { low_ts: number; low_price: number; avg_vol_ratio: number } | null
  ma_period?: number | null
  ma_value?: number | null
  // laoyatou
  neck_ts?: number | null
  head?: { low_ts: number; low_price: number; ma60_held: boolean } | null
  ma60?: number | null
  // vcp
  contractions?: number[]
  pivot?: number | null
  pivot_ts?: number | null
  vol_declining?: boolean
  // liangzhu
  pillar?: { ts: number; open: number; close: number; high: number; low: number; vol: number; vol_ratio?: number | null; half: number } | null
  guard?: { bars: number; held: boolean; avg_vol_ratio: number } | null
  // cuphandle
  cup?: { left_ts: number; left_price: number; bottom_ts: number; bottom_price: number; right_ts: number; right_price: number; depth: number } | null
  handle?: { low_ts: number; low_price: number; depth: number; avg_vol_ratio: number } | null
  // qixing
  pole?: { start_ts: number; start_price: number; peak_ts: number; peak_price: number; gain: number } | null
  flag?: { high: number; low: number; low_ts: number; bars: number; avg_vol_ratio: number; pennant?: boolean } | null
  // wyckoff
  range?: { support: number; resistance: number; width: number; time_ratio: number } | null
  spring?: { ts: number; low: number; recovered: boolean } | null
}

export interface HarmonicResult {
  pattern?: 'gartley' | 'bat' | 'crab' | null
  direction?: 'bull' | 'bear' | null
  points?: { X: { ts: number; price: number }; A: { ts: number; price: number }; B: { ts: number; price: number }; C: { ts: number; price: number }; D: { ts: number; price: number } } | null
  ratios?: { b_xa: number; d_xa: number; d_bc: number } | null
  prz?: { low: number; high: number } | null
  trigger?: { ts: number; price: number } | null
  stop?: number | null
  target1?: number | null
  target2?: number | null
}

export interface Indicators {
  ma?: Record<string, number | null>
  ema?: Record<string, number | null>
  rsi?: number | null
  macd?: { dif: number; dea: number; macd: number } | null
  boll?: { upper: number; mid: number; lower: number } | null
  atr?: number | null
  kdj?: { k: number; d: number; j: number } | null
  cci?: number | null
  obv?: number | null
  stochRsi?: { k: number; d: number } | null
  patterns?: Array<{ ts: number; name: string; direction: 'bullish' | 'bearish' | 'neutral'; strength: number }>
  structure?: {
    swingHighs?: Array<{ ts: number; price: number; strength?: number }>
    swingLows?: Array<{ ts: number; price: number; strength?: number }>
    bos?: Array<{ ts: number; price: number; direction: 'up' | 'down' }>
    choch?: Array<{ ts: number; price: number; direction: 'up' | 'down' }>
    orderBlocks?: Array<{ from: number; to: number; top: number; bottom: number; direction: 'bull' | 'bear' }>
    fvg?: Array<{ from: number; to: number; top: number; bottom: number; direction: 'bull' | 'bear' }>
  }
  mtf?: Record<string, { trend?: 'up' | 'down' | 'flat'; rsi?: number | null; ma?: Record<string, number | null> }>
  talib_full?: TalibFull
  chanlun?: ChanlunResult
  trendlines?: TrendLinesResult
  meikaierdu?: MeiKaierduResult
  longhuitou?: BattlePatternResult
  laoyatou?: BattlePatternResult
  vcp?: BattlePatternResult
  liangzhu?: BattlePatternResult
  cuphandle?: BattlePatternResult
  qixing?: BattlePatternResult
  wyckoff?: BattlePatternResult
  harmonic?: HarmonicResult
  donchian?: { upper: number; lower: number; mid: number }
  bandwidth?: { bandwidth: number; squeeze: boolean; threshold: number }
  divergence?: { type: string | null; price_low1: number; price_low2: number; rsi_low1: number; rsi_low2: number; ts1?: number; ts2?: number }
}

export interface LevelZone {
  price: number
  touches?: number
  strength?: number
  distancePct?: number
}

export interface Levels {
  support?: number[]
  resistance?: number[]
  supportZones?: LevelZone[]
  resistanceZones?: LevelZone[]
  last?: number
}

export interface Interpret {
  macd?: { cross?: string; hist?: string; text?: string }
  rsi?: { state?: string; value?: number; text?: string }
  kdj?: { cross?: string; state?: string; text?: string }
  boll?: { position?: string; bandwidth?: number; text?: string }
  ma?: { alignment?: string; text?: string }
}

export interface Drawing {
  id: string
  kind: string
  points: Array<{ ts: number; price: number }>
  style?: Record<string, unknown>
  label?: string
  groupId?: string
}

export interface Annotation {
  id: string
  ts: number
  price: number
  text: string
  marker?: string
  groupId?: string
}

export interface Signal {
  symbol: string
  period: string
  ts: number
  direction: string
  confidence: number
  horizon: string
  rationale: string
  keyLevels: number[]
  disclaimer: string
  entry?: number | null
  stopLoss?: number | null
  takeProfit?: number[]
  riskReward?: number | null
}

export interface SymbolSummary {
  symbol: string
  market: string
  name?: string
  period: string
  bars: number
  updated_at: number
}

export interface FetchOptions {
  start?: string
  end?: string
  adjust?: string
  provider?: string
  force?: boolean
}

export interface StrategyInfo {
  name: string
  path?: string
  yaml?: string
  description?: string
  updated_at?: number
  source?: 'file' | 'db'
}

export interface StrategyRunResult {
  success: boolean
  strategy?: string
  facts?: Record<string, unknown>
  signal?: Record<string, unknown> | null
  triggered?: boolean
  drawings_count?: number
  groupId?: string
  llm_hint?: { system_hint?: string; fields?: string[] }
  detail?: string
}

interface MarketState {
  connected: boolean
  symbols: SymbolSummary[]
  activeKey: string | null
  bars: Record<string, Bar[]>
  indicators: Record<string, Indicators>
  interpret: Record<string, Interpret>
  levels: Record<string, Levels>
  drawings: Record<string, Drawing[]>
  annotations: Record<string, Annotation[]>
  signals: Record<string, Signal[]>
  loading: Record<string, boolean>
  source: Record<string, string>
  lastFetchAt: Record<string, number>
  cacheHit: Record<string, boolean>
  availableProviders: string[]
  hiddenGroups: Set<string>
  strategies: StrategyInfo[]
  activeStrategy: string | null
  strategyResult: StrategyRunResult | null
  connect: () => void
  disconnect: () => void
  setActive: (key: string) => void
  closeTab: (key: string) => void
  clearDrawings: (key: string) => void
  handleEvent: (ev: Record<string, unknown>) => void
  fetchKline: (symbol: string, period: string, opts?: FetchOptions) => Promise<void>
  refresh: (symbol: string, period: string, opts?: FetchOptions) => Promise<void>
  fetchProviders: () => Promise<void>
  toggleGroupVisible: (groupId: string) => void
  fetchStrategies: () => Promise<void>
  setActiveStrategy: (name: string | null) => void
  runStrategy: (symbol: string, period: string, strategyName: string, params?: Record<string, unknown>) => Promise<StrategyRunResult>
  applyPlaybook: (symbol: string, period: string, playbook: string) => Promise<{ success: boolean; drawings_count?: number }>
}

// ── 端点辅助 ──

function apiBase(): string {
  const envUrl = import.meta.env.VITE_API_URL as string | undefined
  if (envUrl) return envUrl.replace(/\/+$/, '')
  const proto = window.location.protocol === 'https:' ? 'https' : 'http'
  return `${proto}://${window.location.hostname}:8000`
}

function wsBase(): string {
  return apiBase().replace(/^http/, 'ws')
}

function keyOf(symbol: string, period: string): string {
  return `${symbol}:${period}`
}

/** 前端 symbol 标准化：剥离 SH/SZ/BJ 前缀，返回裸代码。
 *  与后端 strip_prefix 保持一致，确保 activeKey 在不同输入格式下统一。 */
export function normalizeSymbol(symbol: string): string {
  const s = (symbol || '').trim().toUpperCase()
  for (const pfx of ['SH.', 'SZ.', 'BJ.', 'SS.']) {
    if (s.startsWith(pfx) && s.length > pfx.length && s[pfx.length] >= '0' && s[pfx.length] <= '9') {
      return s.slice(pfx.length)
    }
  }
  for (const pfx of ['SH', 'SZ', 'BJ']) {
    if (s.startsWith(pfx) && s.length > pfx.length && s[pfx.length] >= '0' && s[pfx.length] <= '9') {
      return s.slice(pfx.length)
    }
  }
  return s
}

let ws: WebSocket | null = null
let reconnectTimer: ReturnType<typeof setTimeout> | null = null

export const useMarketStore = create<MarketState>((set, get) => ({
  connected: false,
  symbols: [],
  activeKey: null,
  bars: {},
  indicators: {},
  interpret: {},
  levels: {},
  drawings: {},
  annotations: {},
  signals: {},
  loading: {},
  source: {},
  lastFetchAt: {},
  cacheHit: {},
  availableProviders: [],
  hiddenGroups: new Set(),
  strategies: [],
  activeStrategy: null,
  strategyResult: null,

  connect: () => {
    if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) return
    const url = `${wsBase()}/ws/market`
    try {
      ws = new WebSocket(url)
    } catch {
      scheduleReconnect()
      return
    }
    ws.onopen = () => set({ connected: true })
    ws.onmessage = (evt) => {
      try {
        const data = JSON.parse(evt.data)
        get().handleEvent(data)
      } catch { /* ignore */ }
    }
    ws.onclose = () => {
      set({ connected: false })
      ws = null
      scheduleReconnect()
    }
    ws.onerror = () => { /* onclose 会触发重连 */ }
  },

  disconnect: () => {
    if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null }
    if (ws) { try { ws.close() } catch { /* ignore */ } ws = null }
    set({ connected: false })
  },

  setActive: (key) => {
    set({ activeKey: key })
    // 同步到 agentStore，供 LLM 上下文注入使用
    useAgentStore.setState({ activeMarketKey: key })
    const [symbol, period] = key.split(':')
    if (symbol && period && !get().bars[key]?.length) {
      get().fetchKline(symbol, period).catch(() => { /* toast 已在调用侧处理 */ })
    }
  },

  closeTab: (key) => {
    set((s) => {
      const symbols = s.symbols.filter((x) => keyOf(x.symbol, x.period) !== key)
      // 切换 activeKey 到下一个可用标签
      let activeKey = s.activeKey
      if (activeKey === key) {
        activeKey = symbols.length > 0 ? keyOf(symbols[0].symbol, symbols[0].period) : null
      }
      // 清理数据字典
      const bars = { ...s.bars }; delete bars[key]
      const indicators = { ...s.indicators }; delete indicators[key]
      const interpret = { ...s.interpret }; delete interpret[key]
      const levels = { ...s.levels }; delete levels[key]
      const drawings = { ...s.drawings }; delete drawings[key]
      const annotations = { ...s.annotations }; delete annotations[key]
      const signals = { ...s.signals }; delete signals[key]
      const loading = { ...s.loading }; delete loading[key]
      const source = { ...s.source }; delete source[key]
      const lastFetchAt = { ...s.lastFetchAt }; delete lastFetchAt[key]
      const cacheHit = { ...s.cacheHit }; delete cacheHit[key]
      return { symbols, activeKey, bars, indicators, interpret, levels, drawings, annotations, signals, loading, source, lastFetchAt, cacheHit }
    })
    // 同步 agentStore
    const { activeKey: newKey } = useMarketStore.getState()
    useAgentStore.setState({ activeMarketKey: newKey })
  },

  clearDrawings: (key) =>
    set((s) => ({
      drawings: { ...s.drawings, [key]: [] },
      annotations: { ...s.annotations, [key]: [] },
    })),

  toggleGroupVisible: (groupId) => set((s) => {
    const next = new Set(s.hiddenGroups)
    if (next.has(groupId)) next.delete(groupId)
    else next.add(groupId)
    return { hiddenGroups: next }
  }),

  handleEvent: (ev) => {
    const type = ev.type as string
    if (type === 'market_symbols') {
      const symbols = (ev.symbols as SymbolSummary[]) || []
      set((s) => ({
        symbols,
        activeKey: s.activeKey || (symbols[0] ? keyOf(symbols[0].symbol, symbols[0].period) : null),
      }))
      return
    }
    if (type === 'market_snapshot') {
      // 后端已标准化 symbol 为裸代码；前端需联动 activeKey
      const symbol = ev.symbol as string
      const period = (ev.period as string) || '1d'
      const key = keyOf(symbol, period)
      const newBars = (ev.bars as Bar[]) || []
      const indicators = (ev.indicators as Indicators) || {}
      const interpret = (ev.interpret as Interpret) || {}
      const levels = (ev.levels as Levels) || {}
      const name = (ev.name as string) || ''
      set((s) => {
        let symbols = s.symbols
        const existingIdx = symbols.findIndex((x) => keyOf(x.symbol, x.period) === key)
        if (existingIdx < 0) {
          symbols = [...symbols, {
            symbol, market: (ev.market as string) || '', name, period,
            bars: newBars.length, updated_at: Date.now() / 1000,
          }]
        } else {
          // 已存在 tab：刷新 name/market/bars 计数/更新时间，保证 tab 标题与状态准确
          symbols = symbols.map((x, i) => i === existingIdx
            ? { ...x, name: name || x.name, market: (ev.market as string) || x.market, bars: newBars.length, updated_at: Date.now() / 1000 }
            : x)
        }
        // 联动：Agent 工具拉取行情后，自动切换到该标的 tab，
        // 实现「问什么显示什么」（与 analysis_result 行为一致）。
        // market_snapshot 仅由后端工具调用（get_kline/get_index_kline/
        // fetch_history/analyze_symbol）触发，不会打断用户手动浏览。
        return {
          bars: { ...s.bars, [key]: newBars },
          indicators: { ...s.indicators, [key]: indicators },
          interpret: { ...s.interpret, [key]: interpret },
          levels: { ...s.levels, [key]: levels },
          source: { ...s.source, [key]: (ev.source as string) || s.source[key] || '' },
          lastFetchAt: { ...s.lastFetchAt, [key]: Date.now() / 1000 },
          symbols,
          activeKey: key,
        }
      })
      // 同步 agentStore，供 LLM 上下文注入使用
      useAgentStore.setState({ activeMarketKey: key })
      return
    }
    if (type === 'analysis_clear') {
      const symbol = ev.symbol as string
      const period = (ev.period as string) || '1d'
      const key = keyOf(symbol, period)
      const groupId = ev.groupId as string | undefined
      set((s) => {
        const prevD = s.drawings[key] || []
        const prevA = s.annotations[key] || []
        const filteredD = groupId ? prevD.filter((d) => (d.groupId || 'agent-analysis') !== groupId) : []
        const filteredA = groupId ? prevA.filter((a) => (a.groupId || 'agent-analysis') !== groupId) : []
        return {
          drawings: { ...s.drawings, [key]: filteredD },
          annotations: { ...s.annotations, [key]: filteredA },
        }
      })
      return
    }
    if (type === 'analysis_result') {
      const symbol = ev.symbol as string
      const period = (ev.period as string) || '1d'
      const key = keyOf(symbol, period)
      const newDrawings = (ev.drawings as Drawing[]) || []
      const newAnnotations = (ev.annotations as Annotation[]) || []
      const signal = ev.signal as Signal | undefined
      set((s) => {
        // 确保 symbols 列表包含该标的（首次对话时 Agent 可能未走 fetch_history）
        let symbols = s.symbols
        if (!symbols.find((x) => keyOf(x.symbol, x.period) === key)) {
          symbols = [...symbols, { symbol, market: '', period, bars: 0, updated_at: Date.now() / 1000 }]
        }
        // Agent 产出分析结果时，自动切换到当前分析标的（统一为裸代码 key），
        // 确保用户能立即看到刚落图的划线/标记/信号
        const activeKey = key
        return {
          symbols,
          activeKey,
          drawings: newDrawings.length
            ? { ...s.drawings, [key]: [...(s.drawings[key] || []), ...newDrawings] }
            : s.drawings,
          annotations: newAnnotations.length
            ? { ...s.annotations, [key]: [...(s.annotations[key] || []), ...newAnnotations] }
            : s.annotations,
          signals: signal
            ? { ...s.signals, [key]: [signal, ...(s.signals[key] || [])].slice(0, 50) }
            : s.signals,
        }
      })
      // 兜底：若该标的无 bars 数据，主动拉取 K 线（防止首次对话 Agent 未走 fetch_history）
      const st = get()
      if (!st.bars[key]?.length) {
        get().fetchKline(symbol, period).catch(() => { /* 静默 */ })
      }
      // 同步 agentStore
      useAgentStore.setState({ activeMarketKey: get().activeKey })
      return
    }
    // 基本面 / 宏观 / 研报 / 情绪分析结果：转发到 analysisStore（Agent 分析即时上屏）
    if (type === 'fundamental_result' || type === 'macro_result' || type === 'research_result' || type === 'sentiment_result') {
      const group: AnalysisGroup = type === 'fundamental_result'
        ? 'fundamental'
        : type === 'macro_result' ? 'macro'
        : type === 'research_result' ? 'research' : 'sentiment'
      const section = (ev.section as string) || ''
      if (!section) return
      const symbol = (ev.symbol as string) || null
      useAnalysisStore.getState().ingestEvent(group, symbol, section, ev.data)
      return
    }
  },

  fetchKline: async (symbol, period, opts = {}) => {
    const inputKey = keyOf(symbol, period)
    set((s) => ({ loading: { ...s.loading, [inputKey]: true } }))
    try {
      const params = new URLSearchParams({ symbol, period })
      if (opts.start) params.set('start', opts.start)
      if (opts.end) params.set('end', opts.end)
      if (opts.adjust) params.set('adjust', opts.adjust)
      if (opts.provider) params.set('provider', opts.provider)
      if (opts.force) params.set('force', 'true')
      const resp = await fetch(`${apiBase()}/api/market/kline?${params.toString()}`)
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`)
      const cacheHit = (resp.headers.get('X-Cache') || '').toLowerCase() === 'hit'
      const data = await resp.json()
      // 后端已标准化 symbol 为裸代码，用响应的 symbol 作为 canonical key
      const canonSymbol = (data.symbol as string) || normalizeSymbol(symbol)
      const canonKey = keyOf(canonSymbol, period)
      const newBars = (data.bars as Bar[]) || []
      const indicators = (data.indicators as Indicators) || {}
      const interpret = (data.interpret as Interpret) || {}
      const levels = (data.levels as Levels) || {}
      const source = (data.source as string) || ''
      const market = (data.market as string) || ''
      const name = (data.name as string) || ''
      set((s) => {
        let symbols = s.symbols
        // 若输入 key 与 canonical key 不同，移除旧的非标准化条目
        if (inputKey !== canonKey) {
          symbols = symbols.filter((x) => keyOf(x.symbol, x.period) !== inputKey)
        }
        const existingIdx = symbols.findIndex((x) => keyOf(x.symbol, x.period) === canonKey)
        if (existingIdx < 0) {
          symbols = [...symbols, { symbol: canonSymbol, market, name, period, bars: newBars.length, updated_at: Date.now() / 1000 }]
        } else {
          symbols = symbols.map((x, i) => i === existingIdx ? { ...x, market: market || x.market, name: name || x.name, bars: newBars.length, updated_at: Date.now() / 1000 } : x)
        }
        // 联动 activeKey：若当前 activeKey 是输入 key 或为空，则更新为 canonical key
        let activeKey = s.activeKey
        if (!activeKey || activeKey === inputKey || activeKey === canonKey) {
          activeKey = canonKey
        } else {
          // 当前 activeKey 的 symbol 标准化后与响应一致也同步
          const [curSym] = activeKey.split(':')
          if (normalizeSymbol(curSym) === canonSymbol) {
            activeKey = canonKey
          }
        }
        // 迁移 loading 状态
        const loading = { ...s.loading }
        delete loading[inputKey]
        loading[canonKey] = false
        return {
          bars: { ...s.bars, [canonKey]: newBars },
          indicators: { ...s.indicators, [canonKey]: indicators },
          interpret: { ...s.interpret, [canonKey]: interpret },
          levels: { ...s.levels, [canonKey]: levels },
          source: { ...s.source, [canonKey]: source },
          lastFetchAt: { ...s.lastFetchAt, [canonKey]: Date.now() / 1000 },
          cacheHit: { ...s.cacheHit, [canonKey]: cacheHit },
          loading,
          symbols,
          activeKey,
        }
      })
    } finally {
      set((s) => {
        const loading = { ...s.loading }
        delete loading[inputKey]
        const canonKey = keyOf(normalizeSymbol(symbol), period)
        loading[canonKey] = false
        return { loading }
      })
    }
  },

  refresh: async (symbol, period, opts = {}) => {
    const key = keyOf(symbol, period)
    set((s) => ({ loading: { ...s.loading, [key]: true } }))
    try {
      const resp = await fetch(`${apiBase()}/api/market/refresh`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ symbol, period, ...opts }),
      })
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`)
      await get().fetchKline(symbol, period, { ...opts, force: false })
    } finally {
      set((s) => ({ loading: { ...s.loading, [key]: false } }))
    }
  },

  fetchProviders: async () => {
    try {
      const resp = await fetch(`${apiBase()}/api/market/providers`)
      if (!resp.ok) return
      const data = await resp.json()
      set({ availableProviders: (data.providers as string[]) || [] })
    } catch { /* ignore */ }
  },

  fetchStrategies: async () => {
    try {
      const resp = await fetch(`${apiBase()}/api/market/strategies`)
      if (!resp.ok) return
      const data = await resp.json()
      set({ strategies: (data.strategies as StrategyInfo[]) || [] })
    } catch { /* ignore */ }
  },

  setActiveStrategy: (name) => set({ activeStrategy: name }),

  runStrategy: async (symbol, period, strategyName, params) => {
    try {
      const resp = await fetch(`${apiBase()}/api/market/strategies/${encodeURIComponent(strategyName)}/run`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ symbol, period, params }),
      })
      const data = await resp.json() as StrategyRunResult
      set({ strategyResult: data })
      return data
    } catch (e) {
      const result: StrategyRunResult = { success: false, detail: String(e) }
      set({ strategyResult: result })
      return result
    }
  },

  applyPlaybook: async (symbol, period, playbook) => {
    try {
      const resp = await fetch(`${apiBase()}/api/market/refresh`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ symbol, period, playbook }),
      })
      if (!resp.ok) return { success: false }
      return await resp.json()
    } catch {
      return { success: false }
    }
  },
}))

function scheduleReconnect() {
  if (reconnectTimer) return
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null
    useMarketStore.getState().connect()
  }, 3000)
}

export async function searchSymbols(keyword: string, market = '', provider = ''): Promise<SymbolSummary[]> {
  const controller = new AbortController()
  const timeout = setTimeout(() => controller.abort(), 8000)
  try {
    const params = new URLSearchParams({ keyword })
    if (market) params.set('market', market)
    if (provider) params.set('provider', provider)
    const resp = await fetch(`${apiBase()}/api/market/symbols?${params.toString()}`, {
      signal: controller.signal,
    })
    if (!resp.ok) return []
    const data = await resp.json()
    return (data.symbols as SymbolSummary[]) || []
  } catch {
    return []
  } finally {
    clearTimeout(timeout)
  }
}
