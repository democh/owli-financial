/**
 * 行情量化视图面板（klinecharts v9.8.x）
 *
 * 专业深色主题 K 线图：
 * - 主图 candlestick + MA 叠加 + Agent 划线 overlay（自定义 rectZone/positionTool/…）
 * - 副图 VOL 成交量 + MACD
 * - 实时 bar 更新（图表实例持久，不再随行情重建）
 * - Agent annotations 标记 + 研判信号自动落图为交易计划
 * - 顶部：标的信息 + 实时价格 + 指标概览（含 interpret 状态色）
 * - 底部：研判信号卡片（Markdown）+ 划线说明清单 + 支撑压力面板
 */
import { useEffect, useMemo, useRef, useState } from 'react'
import { init, dispose, type Chart, type KLineData } from 'klinecharts'
import { TrendingUp, ChevronDown, Eye, EyeOff, Trash2, RefreshCw, Database, Search, Play, Layers, X, Plus } from 'lucide-react'
import { useMarketStore, searchSymbols, normalizeSymbol, type Bar, type Drawing, type SymbolSummary } from '@/stores/marketStore'
import { MarkdownContent } from '@/components/chat/MarkdownContent'
import { registerMarketOverlays } from './marketOverlays'
import { StrategyEditor } from './market/StrategyEditor'
import { ScrollableTabs } from '../ui/ScrollableTabs'

// 应用启动即注册项目自有专业 overlay（模块级，仅执行一次）
registerMarketOverlays()

// Agent 划线统一分组，便于一键清空 / 替换最新一版
const GROUP = 'agent-analysis'

// 常见周期
const PERIODS = ['1m', '5m', '15m', '30m', '60m', '1d', '1w', '1M']
const ADJUSTS: Array<{ v: string; label: string }> = [
  { v: 'qfq', label: '前复权' },
  { v: 'hfq', label: '后复权' },
  { v: '', label: '不复权' },
]

function toKLineData(b: Bar): KLineData {
  return { timestamp: b.ts, open: b.open, high: b.high, low: b.low, close: b.close, volume: b.volume }
}

// ── 浅色主题（与底部白底风格统一）──────────────────────
const CHART_STYLES = {
  grid: {
    horizontal: { color: '#d1d5db' },
    vertical: { color: '#e5e7eb' },
  },
  candle: {
    type: 'candle_solid',
    bar: {
      upColor: '#dc2626',
      downColor: '#16a34a',
      noChangeColor: '#94a3b8',
      upBorderColor: '#dc2626',
      downBorderColor: '#16a34a',
      upWickColor: '#dc2626',
      downWickColor: '#16a34a',
    },
    tooltip: { showRule: 'follow_cross', showType: 'standard' },
    priceMark: {
      show: true,
      high: { show: true, color: '#dc2626' },
      low: { show: true, color: '#16a34a' },
      last: { show: true, upColor: '#dc2626', downColor: '#16a34a', noChangeColor: '#94a3b8' },
    },
  },
  indicator: {
    lines: [
      { color: '#ca8a04' },
      { color: '#2563eb' },
      { color: '#9333ea' },
      { color: '#ea580c' },
      { color: '#0891b2' },
    ],
    bars: [
      { style: 'fill', color: 'rgba(220,38,38,0.5)' },
      { style: 'fill', color: 'rgba(22,163,74,0.5)' },
    ],
  },
  xAxis: {
    axisLine: { color: '#cbd5e1' },
    tickText: { color: '#475569', size: 11 },
    tickLine: { color: '#cbd5e1' },
  },
  yAxis: {
    axisLine: { color: '#cbd5e1' },
    tickText: { color: '#475569', size: 11 },
    tickLine: { color: '#cbd5e1' },
  },
  crosshair: {
    show: true,
    horizontal: {
      line: { color: 'rgba(71,85,105,0.5)', style: 'dashed' },
      text: { backgroundColor: '#1e293b', color: '#f8fafc', size: 12, borderRadius: 3, paddingLeft: 5, paddingRight: 5 },
    },
    vertical: {
      line: { color: 'rgba(71,85,105,0.5)', style: 'dashed' },
      text: { backgroundColor: '#1e293b', color: '#f8fafc', size: 12, borderRadius: 3, paddingLeft: 5, paddingRight: 5 },
    },
  },
  separator: { color: '#cbd5e1' },
} as Record<string, unknown>

// ── 辅助函数 ──────────────────────────────────────────────────
function fmtPrice(v: number | null | undefined, digits = 2): string {
  if (v == null || isNaN(v)) return '--'
  return v.toLocaleString('en-US', { minimumFractionDigits: digits, maximumFractionDigits: digits })
}

function fmtPct(v: number | null | undefined): string {
  if (v == null || isNaN(v)) return ''
  const s = v >= 0 ? '+' : ''
  return `${s}${v.toFixed(2)}%`
}

const DIR_MAP: Record<string, { label: string; color: string; bg: string }> = {
  long: { label: '看多', color: '#dc2626', bg: '#fef2f2' },
  short: { label: '看空', color: '#16a34a', bg: '#f0fdf4' },
  neutral: { label: '中性', color: '#2563eb', bg: '#eff6ff' },
  watch: { label: '观望', color: '#d97706', bg: '#fffbeb' },
}

const HORIZON_MAP: Record<string, string> = {
  intraday: '日内', short: '短线', medium: '中线', mid: '中线', long: '长线',
}

// 划线中文名兜底（用于清单展示，杜绝无解释的线）
const KIND_LABELS: Record<string, string> = {
  hline: '水平线', vline: '时间线', trendline: '趋势线', segment: '线段', ray: '射线',
  channel: '通道', parallel: '平行线', fibonacci: '斐波那契回撤', fibext: '斐波那契扩展',
  straightLine: '直线', rect: '矩形区', zone: '区域', supply: '供给区', demand: '需求区',
  orderblock: '订单块', fvg: '公允价值缺口', measure: '度量框', position: '交易计划',
  trade: '交易计划', circle: '圆形',
}

// 区域类线型
const RECT_KINDS = new Set(['zone', 'rect', 'supply', 'demand', 'orderblock', 'fvg'])

// 区域类默认色板（统一使用高饱和度深色，保证白字高对比度）
const KIND_COLORS: Record<string, string> = {
  supply: '#b91c1c',      // 供给区→深红（看空/压力）
  demand: '#15803d',      // 需求区→深绿（看多/支撑）
  orderblock: '#1d4ed8',  // 订单块→深蓝
  fvg: '#7e22ce',         // FVG→深紫
  zone: '#b45309',        // 中性区域→深琥珀
  rect: '#b45309',
}

// 把任意颜色变得“够深”（始终与黑色 mix）以保证白字对比度（WCAG AA）
// 旧逻辑 lum<=0.5 不加深 → 中等亮度色（蓝/绿）做白字背景对比度不足
// 新逻辑：始终向黑色 mix，目标 luminance ≤ 0.2，确保所有色系都够深
function darken(color: string, ratio = 0.35): string {
  const hex = color.replace('#', '')
  if (hex.length !== 6) return color
  const r = parseInt(hex.substring(0, 2), 16)
  const g = parseInt(hex.substring(2, 4), 16)
  const b = parseInt(hex.substring(4, 6), 16)
  const lum = (0.299 * r + 0.587 * g + 0.114 * b) / 255
  // 自适应混合比例：亮度越高 mix 越多，最低 15%，最高 50%
  const k = Math.min(0.5, Math.max(0.15, ratio * (lum + 0.15)))
  const nr = Math.round(r * (1 - k))
  const ng = Math.round(g * (1 - k))
  const nb = Math.round(b * (1 - k))
  return `#${nr.toString(16).padStart(2, '0')}${ng.toString(16).padStart(2, '0')}${nb.toString(16).padStart(2, '0')}`
}

function defaultColor(d: Drawing): string {
  const style = (d.style || {}) as { color?: string }
  return style.color || KIND_COLORS[d.kind] || '#d97706'
}

function kindLabel(d: Drawing): string {
  if (d.label) return d.label
  const base = KIND_LABELS[d.kind] || d.kind
  const pts = d.points || []
  if (RECT_KINDS.has(d.kind) && pts.length >= 2) {
    const top = Math.max(pts[0].price, pts[1].price)
    const bottom = Math.min(pts[0].price, pts[1].price)
    const pct = bottom ? ((top - bottom) / bottom) * 100 : 0
    return `${base} ${bottom.toFixed(2)}-${top.toFixed(2)} (幅度${pct.toFixed(1)}%)`
  }
  if (pts[0]) return `${base} ${pts[0].price.toFixed(2)}`
  return base
}

// interpret 状态 → 展示色（超买/金叉/多头 = 红；超卖/死叉/空头 = 绿）
function interpretColor(kind: 'bull' | 'bear' | 'neutral'): string {
  return kind === 'bull' ? '#ef4444' : kind === 'bear' ? '#22c55e' : '#94a3b8'
}

export function MarketViewPanel() {
  const chartRef = useRef<HTMLDivElement>(null)
  const chartInst = useRef<Chart | null>(null)
  const lastAppliedKey = useRef<string | null>(null)
  const [showDetail, setShowDetail] = useState(true)
  const [showDrawings, setShowDrawings] = useState(true)
  const [showChartLabels, setShowChartLabels] = useState(true)
  const [hidden, setHidden] = useState<Set<string>>(new Set())
  const [showStrategyEditor, setShowStrategyEditor] = useState(false)

  const symbols = useMarketStore((s) => s.symbols)
  const activeKey = useMarketStore((s) => s.activeKey)
  const bars = useMarketStore((s) => (activeKey ? s.bars[activeKey] : undefined))
  const indicators = useMarketStore((s) => (activeKey ? s.indicators[activeKey] : undefined))
  const interp = useMarketStore((s) => (activeKey ? s.interpret[activeKey] : undefined))
  const levels = useMarketStore((s) => (activeKey ? s.levels[activeKey] : undefined))
  const drawings = useMarketStore((s) => (activeKey ? s.drawings[activeKey] : undefined))
  const annotations = useMarketStore((s) => (activeKey ? s.annotations[activeKey] : undefined))
  const signals = useMarketStore((s) => (activeKey ? s.signals[activeKey] : undefined))
  const connected = useMarketStore((s) => s.connected)
  const source = useMarketStore((s) => (activeKey ? s.source[activeKey] : undefined))
  const lastFetchAt = useMarketStore((s) => (activeKey ? s.lastFetchAt[activeKey] : undefined))
  const cacheHit = useMarketStore((s) => (activeKey ? s.cacheHit[activeKey] : false))
  const loading = useMarketStore((s) => (activeKey ? s.loading[activeKey] : false))
  const availableProviders = useMarketStore((s) => s.availableProviders)
  const setActive = useMarketStore((s) => s.setActive)
  const closeTab = useMarketStore((s) => s.closeTab)
  const clearDrawings = useMarketStore((s) => s.clearDrawings)
  const connect = useMarketStore((s) => s.connect)
  const fetchKline = useMarketStore((s) => s.fetchKline)
  const refresh = useMarketStore((s) => s.refresh)
  const fetchProviders = useMarketStore((s) => s.fetchProviders)

  // 顶部控件的本地状态
  const [symbolInput, setSymbolInput] = useState<string>('')
  const [period, setPeriod] = useState<string>('1d')
  const [adjust, setAdjust] = useState<string>('qfq')
  const [provider, setProvider] = useState<string>('')
  const [searchResults, setSearchResults] = useState<SymbolSummary[]>([])
  const [showSearch, setShowSearch] = useState(false)
  const [searchHighlight, setSearchHighlight] = useState(false)
  const [searching, setSearching] = useState(false)
  const searchRef = useRef<HTMLInputElement>(null)

  useEffect(() => { connect() }, [connect])
  useEffect(() => { fetchProviders() }, [fetchProviders])

  // activeKey 变化时同步 period / symbolInput（显示 market+symbol 完整代码）
  useEffect(() => {
    if (!activeKey) return
    const [sym, p] = activeKey.split(':')
    if (sym) {
      // 查找 market 前缀，显示完整代码如 SH600111
      const symInfo = symbols.find(s => s.symbol === sym && s.period === p)
      setSymbolInput(symInfo && symInfo.market ? `${symInfo.market}${sym}` : sym)
    }
    if (p) setPeriod(p)
  }, [activeKey, symbols])

  // 搜索关键词变化 → 后端联合搜索
  useEffect(() => {
    const kw = symbolInput.trim()
    if (!kw || kw.length < 2) { setSearchResults([]); setSearching(false); return }
    let cancelled = false
    setSearching(true)
    const timer = setTimeout(async () => {
      try {
        const items = await searchSymbols(kw, '', provider)
        if (!cancelled) { setSearchResults(items.slice(0, 50)); setSearching(false) }
      } catch {
        if (!cancelled) { setSearchResults([]); setSearching(false) }
      }
    }, 300)
    return () => { cancelled = true; clearTimeout(timer) }
  }, [symbolInput, provider])

  const applySymbol = (sym: string, mkt = '', stockName = '') => {
    const bareSym = normalizeSymbol(sym)
    const key = `${bareSym}:${period}`
    setActive(key)
    // 显示完整代码（market + symbol），如 SH600111
    const market = mkt || symbols.find(s => s.symbol === bareSym)?.market || ''
    setSymbolInput(market ? `${market}${bareSym}` : bareSym)
    setShowSearch(false)
    setSearchHighlight(false)
    // 立即将 name 写入 symbols（不等 kline 响应）
    if (stockName) {
      useMarketStore.setState((s) => {
        const existingIdx = s.symbols.findIndex((x) => `${x.symbol}:${x.period}` === key)
        if (existingIdx < 0) {
          return { symbols: [...s.symbols, { symbol: bareSym, market, name: stockName, period, bars: 0, updated_at: Date.now() / 1000 }] }
        }
        return { symbols: s.symbols.map((x, i) => i === existingIdx ? { ...x, name: stockName || x.name } : x) }
      })
    }
    fetchKline(bareSym, period, { adjust, provider: provider || undefined }).catch((e) => console.warn('fetchKline', e))
  }

  const applyPeriod = (p: string) => {
    setPeriod(p)
    // 从 activeKey 获取裸代码，避免用 display 格式（SH600111）作 key
    const sym = activeKey ? activeKey.split(':')[0] : normalizeSymbol(symbolInput)
    if (!sym) return
    const key = `${sym}:${p}`
    setActive(key)
    fetchKline(sym, p, { adjust, provider: provider || undefined }).catch((e) => console.warn('fetchKline', e))
  }

  const applyAdjust = (a: string) => {
    setAdjust(a)
    const sym = activeKey ? activeKey.split(':')[0] : normalizeSymbol(symbolInput)
    if (!sym) return
    fetchKline(sym, period, { adjust: a, provider: provider || undefined, force: true }).catch((e) => console.warn('fetchKline', e))
  }

  const applyProvider = (pv: string) => {
    setProvider(pv)
    const sym = activeKey ? activeKey.split(':')[0] : normalizeSymbol(symbolInput)
    if (!sym) return
    fetchKline(sym, period, { adjust, provider: pv || undefined, force: true }).catch((e) => console.warn('fetchKline', e))
  }

  const doRefresh = () => {
    const sym = activeKey ? activeKey.split(':')[0] : normalizeSymbol(symbolInput)
    if (!sym) return
    refresh(sym, period, { adjust, provider: provider || undefined }).catch((e) => console.warn('refresh', e))
  }

  // 计算最新价格和涨跌幅
  const lastBar = bars && bars.length > 0 ? bars[bars.length - 1] : null
  const prevClose = bars && bars.length > 1 ? bars[bars.length - 2].close : lastBar?.open
  const lastPrice = lastBar?.close ?? null
  const priceChange = lastPrice != null && prevClose != null ? lastPrice - prevClose : null
  const priceChangePct = priceChange != null && prevClose != null && prevClose !== 0 ? (priceChange / prevClose) * 100 : null
  const isUp = priceChange != null ? priceChange >= 0 : true

  // 当前激活标的中文名（从 symbols 列表取；kline 响应会回写 name）
  const activeSymbolName = useMemo(() => {
    if (!activeKey) return ''
    const [sym, p] = activeKey.split(':')
    const info = symbols.find(s => s.symbol === sym && s.period === p)
    return info?.name || ''
  }, [activeKey, symbols])

  const latestSignal = signals && signals.length ? signals[0] : null
  const dirInfo = latestSignal ? DIR_MAP[latestSignal.direction] || DIR_MAP.neutral : null

  // ── ① 图表创建 + 数据灌入（单 effect，避免 StrictMode 竞态）──────
  // 关键：cleanup 只清理 resize 监听，绝不 dispose chart！
  // 如果在 cleanup 中 dispose，StrictMode 模拟卸载会销毁 chart，
  // 重挂载时 init() 在已 dispose 的 DOM 上返回 null → 白屏。
  // chart 实例持久存活，只在真正切换标的时按需重建。
  useEffect(() => {
    if (!chartRef.current) return

    // chart 不存在则创建（首次 / StrictMode 重挂载后 chartInst 仍存活无需重建）
    if (!chartInst.current) {
      // 清理可能残留的旧 chart（DOM 被复用场景）
      try { dispose(chartRef.current) } catch { /* ignore */ }
      const chart = init(chartRef.current, { styles: CHART_STYLES as never })
      if (!chart) return
      chartInst.current = chart
      chart.setPriceVolumePrecision(2, 0)
      chart.createIndicator('MA', true, { id: 'candle_pane' })
      chart.createIndicator('VOL')
      chart.createIndicator('MACD')
      lastAppliedKey.current = null
    }

    // 灌入数据（有数据时灌入，无数据时清空图表）
    const chart = chartInst.current
    if (bars && bars.length > 0) {
      const keyChanged = activeKey !== lastAppliedKey.current
      const klineData = bars.map(toKLineData)
      const existing = chart.getDataList()

      if (existing.length === 0 || keyChanged) {
        chart.applyNewData(klineData)
        lastAppliedKey.current = activeKey
      } else {
        const lastTs = existing[existing.length - 1].timestamp
        for (const kd of klineData) {
          if (kd.timestamp >= lastTs) chart.updateData(kd)
        }
      }
    } else {
      // 无数据（标签页关闭 / 切换到未加载标签）→ 清空图表残留
      chart.applyNewData([])
      chart.removeOverlay({ groupId: GROUP })
      lastAppliedKey.current = activeKey
    }

    // resize 监听
    const onResize = () => chartInst.current?.resize()
    window.addEventListener('resize', onResize)
    const timer = setTimeout(() => chartInst.current?.resize(), 200)
    chart.resize()

    // cleanup：只清理 resize 监听，绝不 dispose chart
    return () => {
      clearTimeout(timer)
      window.removeEventListener('resize', onResize)
    }
  }, [bars, activeKey])

  // klinecharts 不持有全局注册表，DOM 移除后 chart 会被 GC，无需显式 dispose。

  // ── ② Agent 划线/标记/信号 → overlay（按 groupId 整体替换）────
  useEffect(() => {
    const chart = chartInst.current
    if (!chart) return
    // 清空本组旧 overlay，实现"替换最新一版"
    chart.removeOverlay({ groupId: GROUP })
    if (!bars || bars.length === 0) return

    const firstTs = bars[0].ts
    const lastTs = bars[bars.length - 1].ts
    const planStartTs = bars[Math.max(0, bars.length - 40)].ts

    // 找到与目标 ts 最接近的 bar index，用于分桶防重叠
    const nearestIdx = (ts: number): number => {
      let lo = 0, hi = bars.length - 1
      while (lo < hi) {
        const mid = (lo + hi) >> 1
        if (bars[mid].ts < ts) lo = mid + 1
        else hi = mid
      }
      return lo
    }
    // 同 ts 分桶计数：key=bar index → 该桶已用的标签数（用于价格微调 & 内容合并）
    const labelBucket = new Map<number, number>()
    // 价格幅度：用于把标签沿 y 方向错开一格（约 1% 的价格）
    let priceRange = 1
    {
      let hi = -Infinity, lo = Infinity
      for (const b of bars) { if (b.high > hi) hi = b.high; if (b.low < lo) lo = b.low }
      if (isFinite(hi) && isFinite(lo) && hi > lo) priceRange = hi - lo
    }
    const STEP_RATIO = 0.02 // 每层错开 2% 价格幅度

    const addLabel = (ts: number, price: number, text: string, color: string) => {
      if (!showChartLabels) return
      // 先将需要时把色彩加深，保证与白字对比度足够
      const deep = darken(color, 0.25)
      const hex = deep.replace('#', '')
      const r = parseInt(hex.substring(0, 2), 16) || 0
      const g = parseInt(hex.substring(2, 4), 16) || 0
      const b = parseInt(hex.substring(4, 6), 16) || 0
      // 白字 + 高不透明度深色底 + 彩色描边
      const bg = `rgba(${r},${g},${b},0.95)`

      // 分桶：把 ts 落到最近 bar；同桶内层数依次上移，避开完全重叠
      const idx = nearestIdx(ts)
      const layer = labelBucket.get(idx) || 0
      labelBucket.set(idx, layer + 1)
      const stackedPrice = price + layer * priceRange * STEP_RATIO

      chart.createOverlay({
        name: 'simpleAnnotation',
        groupId: GROUP,
        lock: true,
        points: [{ timestamp: ts, value: stackedPrice }],
        styles: {
          point: { color: deep, radius: 0 },
          text: {
            color: '#ffffff',
            content: text,
            size: 11,
            weight: 'bold',
            family: 'system-ui, -apple-system, sans-serif',
            backgroundColor: bg,
            borderColor: deep,
            borderSize: 1,
            borderRadius: 3,
            paddingLeft: 4,
            paddingRight: 4,
            paddingTop: 2,
            paddingBottom: 2,
          },
        } as never,
      } as never)
    }

    const createLine = (name: string, pts: Array<{ ts: number; price: number }>, styles: Record<string, unknown>) => {
      const points = pts.map((p) => ({ timestamp: p.ts, value: p.price }))
      chart.createOverlay({ name, groupId: GROUP, lock: true, mode: 'weak_magnet', points, styles: styles as never } as never)
    }

    // 交易计划工具（positionTool）
    const drawPosition = (entry: number, stop: number | null, target: number | null, direction: string, rr: number | null) => {
      const tPct = target != null && entry ? ((target - entry) / entry) * 100 : null
      const sPct = stop != null && entry ? ((stop - entry) / entry) * 100 : null
      chart.createOverlay({
        name: 'positionTool',
        groupId: GROUP,
        lock: true,
        points: [{ timestamp: planStartTs, value: entry }, { timestamp: lastTs, value: entry }],
        extendData: {
          entry, stop, target, rr, direction,
          entryText: `入场 ${entry.toFixed(2)}`,
          stopText: stop != null ? `止损 ${stop.toFixed(2)} (${fmtPct(sPct)})` : undefined,
          targetText: target != null ? `目标 ${target.toFixed(2)} (${fmtPct(tPct)})` : undefined,
        },
      } as never)
    }

    for (const d of drawings || []) {
      if (hidden.has(d.id)) continue
      const style = (d.style || {}) as { color?: string; width?: number; dash?: boolean; fill?: string; stop?: number; target?: number }
      const color = defaultColor(d)
      // 统一标签样式：白字 + 深色底 + 彩色描边（与 addLabel/textFigure 一致）
      const deep = darken(color, 0.35)
      const dhex = deep.replace('#', '')
      const dr = parseInt(dhex.substring(0, 2), 16) || 0
      const dg = parseInt(dhex.substring(2, 4), 16) || 0
      const db = parseInt(dhex.substring(4, 6), 16) || 0
      const dbg = `rgba(${dr},${dg},${db},0.95)`
      const lineStyle: Record<string, unknown> = {
        line: { color, style: style.dash ? 'dashed' : 'solid', size: style.width || 1.5 },
        text: {
          color: '#ffffff',
          size: 11,
          weight: 'bold',
          family: 'system-ui, -apple-system, sans-serif',
          backgroundColor: dbg,
          borderColor: deep,
          borderSize: 1,
          borderRadius: 3,
          paddingLeft: 4,
          paddingRight: 4,
          paddingTop: 2,
          paddingBottom: 2,
        },
      }
      const pts = d.points || []
      const label = d.label || ''

      // 区域类 → rectZone
      if (RECT_KINDS.has(d.kind)) {
        if (pts.length >= 2) {
          const top = Math.max(pts[0].price, pts[1].price)
          const bottom = Math.min(pts[0].price, pts[1].price)
          const lTs = Math.min(pts[0].ts, pts[1].ts)
          const rTs = Math.max(pts[0].ts, pts[1].ts)
          chart.createOverlay({
            name: 'rectZone', groupId: GROUP, lock: true,
            points: [{ timestamp: lTs, value: top }, { timestamp: rTs, value: bottom }],
            extendData: { label: label || kindLabel(d), color, fill: style.fill || color + '40', dash: style.dash },
          } as never)
        }
        continue
      }

      switch (d.kind) {
        case 'hline':
          if (pts[0]) { createLine('priceLine', [pts[0]], lineStyle); if (label) addLabel(pts[0].ts || lastTs, pts[0].price, `${label}`, color) }
          break
        case 'vline':
          if (pts[0]) { createLine('verticalStraightLine', [pts[0]], lineStyle); if (label) { const hi = Math.max(...bars.map((b) => b.high)); addLabel(pts[0].ts, hi, label, color) } }
          break
        case 'trendline':
        case 'segment':
          if (pts.length >= 2) { createLine('segment', [pts[0], pts[1]], lineStyle); if (label) addLabel(pts[1].ts, pts[1].price, label, color) }
          break
        case 'ray':
          if (pts.length >= 2) { createLine('rayLine', [pts[0], pts[1]], lineStyle); if (label) addLabel(pts[0].ts, pts[0].price, label, color) }
          break
        case 'channel':
          if (pts.length >= 2) { createLine('priceChannelLine', [pts[0], pts[1]], lineStyle); if (label) { const m = Math.round((pts[0].ts + pts[1].ts) / 2); addLabel(m, (pts[0].price + pts[1].price) / 2, label, color) } }
          break
        case 'parallel':
          if (pts.length >= 2) { createLine('parallelStraightLine', [pts[0], pts[1]], lineStyle); if (label) addLabel(pts[1].ts, pts[1].price, label, color) }
          break
        case 'fibonacci':
          if (pts.length >= 2) { createLine('fibonacciLine', [pts[0], pts[1]], lineStyle); if (label) addLabel(pts[1].ts, Math.max(pts[0].price, pts[1].price), label, color) }
          break
        case 'fibext':
          if (pts.length >= 2) {
            chart.createOverlay({
              name: 'fibExtension', groupId: GROUP, lock: true,
              points: [{ timestamp: pts[0].ts, value: pts[0].price }, { timestamp: pts[1].ts, value: pts[1].price }],
              extendData: { color, p0: pts[0].price, p1: pts[1].price },
            } as never)
          }
          break
        case 'measure':
          if (pts.length >= 2) {
            const top = Math.max(pts[0].price, pts[1].price)
            const bottom = Math.min(pts[0].price, pts[1].price)
            const lTs = Math.min(pts[0].ts, pts[1].ts)
            const rTs = Math.max(pts[0].ts, pts[1].ts)
            const pct = bottom ? ((top - bottom) / bottom) * 100 : 0
            const n = bars.filter((b) => b.ts >= lTs && b.ts <= rTs).length
            const up = pts[1].price >= pts[0].price
            chart.createOverlay({
              name: 'measureBox', groupId: GROUP, lock: true,
              points: [{ timestamp: lTs, value: top }, { timestamp: rTs, value: bottom }],
              extendData: { up, text: `幅度 ${pct.toFixed(1)}% · ${n}根 · 差${(top - bottom).toFixed(2)}` },
            } as never)
          }
          break
        case 'position':
        case 'trade':
          if (pts[0]) {
            const entry = pts[0].price
            const target = style.target ?? (pts[1] ? pts[1].price : null)
            const stop = style.stop ?? null
            drawPosition(entry, stop, target, 'long', null)
          }
          break
        case 'straightLine':
          if (pts.length >= 2) { createLine('straightLine', [pts[0], pts[1]], lineStyle); if (label) addLabel(pts[1].ts, pts[1].price, label, color) }
          break
        default:
          if (pts.length >= 2) { createLine('segment', [pts[0], pts[1]], lineStyle); if (label) addLabel(pts[1].ts, pts[1].price, label, color) }
          break
      }
    }

    // annotations
    for (const a of annotations || []) {
      const rawColor = a.marker === 'buy' ? '#b91c1c' : a.marker === 'sell' ? '#15803d' : '#1d4ed8'
      const deep = darken(rawColor, 0.35)
      const hex = deep.replace('#', '')
      const r = parseInt(hex.substring(0, 2), 16) || 0
      const g = parseInt(hex.substring(2, 4), 16) || 0
      const b = parseInt(hex.substring(4, 6), 16) || 0
      chart.createOverlay({
        name: 'simpleAnnotation', groupId: GROUP, lock: true,
        points: [{ timestamp: a.ts, value: a.price }],
        styles: {
          point: { color: deep, radius: 3 },
          text: {
            color: '#ffffff',
            content: a.text,
            size: 11,
            weight: 'bold',
            family: 'system-ui, -apple-system, sans-serif',
            backgroundColor: `rgba(${r},${g},${b},0.95)`,
            borderColor: deep,
            borderSize: 1,
            borderRadius: 3,
            paddingLeft: 4,
            paddingRight: 4,
            paddingTop: 2,
            paddingBottom: 2,
          },
        } as never,
      } as never)
    }

    // 研判信号自动落图为交易计划（含 entry + stop/target 时）
    if (latestSignal && latestSignal.entry != null && !hidden.has('__signal_position__')) {
      const entry = latestSignal.entry
      const stop = latestSignal.stopLoss ?? null
      const target = latestSignal.takeProfit && latestSignal.takeProfit.length ? latestSignal.takeProfit[0] : null
      if (stop != null || target != null) {
        drawPosition(entry, stop, target, latestSignal.direction, latestSignal.riskReward ?? null)
      }
    }

    void firstTs
  }, [drawings, annotations, bars, latestSignal, hidden, showChartLabels])

  const toggleHidden = (id: string) => {
    setHidden((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  const handleClear = () => {
    if (activeKey) clearDrawings(activeKey)
    setHidden(new Set())
    const chart = chartInst.current
    if (chart) chart.removeOverlay({ groupId: GROUP })
  }

  // interpret 状态标签
  const interpTags = useMemo(() => {
    const tags: Array<{ text: string; color: string }> = []
    if (!interp) return tags
    if (interp.macd?.text) tags.push({ text: interp.macd.text, color: interpretColor(interp.macd.cross === 'golden' ? 'bull' : interp.macd.cross === 'dead' ? 'bear' : 'neutral') })
    if (interp.rsi?.text) tags.push({ text: interp.rsi.text, color: interpretColor(interp.rsi.state === 'overbought' ? 'bull' : interp.rsi.state === 'oversold' ? 'bear' : 'neutral') })
    if (interp.kdj?.text) tags.push({ text: interp.kdj.text, color: interpretColor(interp.kdj.cross === 'golden' ? 'bull' : interp.kdj.cross === 'dead' ? 'bear' : 'neutral') })
    if (interp.ma?.text) tags.push({ text: interp.ma.text, color: interpretColor(interp.ma.alignment === 'bull' ? 'bull' : interp.ma.alignment === 'bear' ? 'bear' : 'neutral') })
    if (interp.boll?.text) tags.push({ text: interp.boll.text, color: '#94a3b8' })
    return tags
  }, [interp])

  const supZones = levels?.supportZones || []
  const resZones = levels?.resistanceZones || []
  const hasLevels = supZones.length > 0 || resZones.length > 0
  const drawingList = drawings || []

  return (
    <div className="market-view-panel" style={{ display: 'flex', flexDirection: 'column', height: '100%', background: '#ffffff', color: '#1e293b', overflow: 'hidden' }}>
      {/* ══ 标签页栏（复用数据库面板的 editor-tabs-bar 体系） ══ */}
      <div className="editor-tabs-bar">
        <ScrollableTabs>
          {symbols.map((s) => {
            const k = `${s.symbol}:${s.period}`
            const isActive = k === activeKey
            const tabTitle = s.name
              ? `${s.market}${s.symbol} ${s.name} · ${s.period}`
              : `${s.market}${s.symbol} · ${s.period}`
            return (
              <div
                key={k}
                className={`editor-tab ${isActive ? 'active' : ''}`}
                onClick={() => setActive(k)}
                title={tabTitle}
              >
                <span className="editor-tab-label" style={{ fontFamily: 'monospace' }}>
                  {s.market}{s.symbol}
                  {s.name && <span style={{ fontFamily: 'inherit', marginLeft: 4, opacity: 0.75, fontSize: 11 }}>{s.name}</span>}
                  <span style={{ opacity: 0.6, marginLeft: 2 }}>· {s.period}</span>
                </span>
                <button
                  className="editor-tab-close"
                  onClick={(e) => { e.stopPropagation(); closeTab(k) }}
                  title="关闭"
                >
                  <X size={10} />
                </button>
              </div>
            )
          })}
        </ScrollableTabs>
        <button
          className="editor-tab-new"
          onClick={() => {
            setSymbolInput('')
            setShowSearch(true)
            setSearchHighlight(true)
            setTimeout(() => {
              searchRef.current?.focus()
              searchRef.current?.select()
            }, 0)
          }}
          title="添加标的"
        >
          <Plus size={14} />
        </button>
      </div>

      {/* ══ 工具栏（搜索 + 周期 + 复权 + 数据源 + 价格 + 刷新） ══ */}
      <div className="editor-toolbar" style={{ background: '#f8fafc', borderBottom: '1px solid #e2e8f0', height: 'auto', minHeight: 36, flexWrap: 'wrap' }}>
        {/* symbol 搜索框 */}
        <div style={{ position: 'relative', flexShrink: 0, minWidth: 180 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 4, background: '#ffffff', border: `1px solid ${searchHighlight ? '#3b82f6' : '#cbd5e1'}`, borderRadius: 6, padding: '4px 8px', boxShadow: searchHighlight ? '0 0 0 2px rgba(59,130,246,0.2)' : 'none', transition: 'border-color 0.2s, box-shadow 0.2s' }}>
            <Search size={13} color={searchHighlight ? '#3b82f6' : '#94a3b8'} />
            <input
              ref={searchRef}
              value={symbolInput}
              onChange={(e) => { setSymbolInput(e.target.value); setShowSearch(true); setSearchHighlight(true) }}
              onFocus={() => { setShowSearch(true); setSearchHighlight(true) }}
              onBlur={() => setTimeout(() => { setShowSearch(false); setSearchHighlight(false) }, 200)}
              onKeyDown={(e) => { if (e.key === 'Enter' && symbolInput.trim()) applySymbol(symbolInput.trim()) }}
              placeholder="代码 / 名称"
              style={{ appearance: 'none', border: 'none', outline: 'none', background: 'transparent', color: '#1e293b', fontSize: 13, fontWeight: 600, width: 140 }}
            />
          </div>
          {showSearch && (
            <div style={{ position: 'absolute', top: '110%', left: 0, right: 0, zIndex: 20, background: '#ffffff', border: '1px solid #cbd5e1', borderRadius: 6, maxHeight: 260, overflowY: 'auto', boxShadow: '0 4px 12px rgba(0,0,0,0.08)' }}>
              {searching ? (
                <div style={{ padding: '12px 10px', fontSize: 12, color: '#94a3b8', textAlign: 'center' }}>搜索中...</div>
              ) : searchResults.length > 0 ? (
                searchResults.map((r) => (
                  <div key={`${r.market}:${r.symbol}`}
                    onMouseDown={(e) => e.preventDefault()}
                    onClick={() => applySymbol(r.symbol, r.market, r.name)}
                    style={{ padding: '6px 10px', fontSize: 12, color: '#334155', cursor: 'pointer', borderBottom: '1px solid #f1f5f9', display: 'flex', alignItems: 'center', gap: 6 }}
                    onMouseEnter={(e) => (e.currentTarget.style.background = '#f1f5f9')}
                    onMouseLeave={(e) => (e.currentTarget.style.background = '#ffffff')}
                  >
                    <span style={{ fontFamily: 'monospace', fontWeight: 700 }}>{r.symbol}</span>
                    {r.market && <span style={{ color: '#94a3b8' }}>{r.market}</span>}
                    {r.name && <span style={{ color: '#64748b', marginLeft: 'auto', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{r.name}</span>}
                  </div>
                ))
              ) : symbolInput.trim().length >= 2 ? (
                <div style={{ padding: '12px 10px', fontSize: 12, color: '#94a3b8', textAlign: 'center' }}>无匹配结果</div>
              ) : (
                <div style={{ padding: '12px 10px', fontSize: 12, color: '#94a3b8', textAlign: 'center' }}>输入代码或名称搜索</div>
              )}
            </div>
          )}
        </div>

        {/* 当前股票名称 */}
        {activeSymbolName && (
          <span
            style={{
              fontSize: 13,
              fontWeight: 600,
              color: '#1e293b',
              padding: '4px 8px',
              background: '#f1f5f9',
              borderRadius: 6,
              whiteSpace: 'nowrap',
              flexShrink: 0,
              letterSpacing: '0.02em',
            }}
            title={activeSymbolName}
          >
            {activeSymbolName}
          </span>
        )}

        {/* period 切换 */}
        <div style={{ display: 'flex', gap: 2, background: '#e2e8f0', borderRadius: 6, padding: 2 }}>
          {PERIODS.map((p) => (
            <button
              key={p}
              onClick={() => applyPeriod(p)}
              style={{ padding: '3px 8px', fontSize: 11, fontWeight: 600, borderRadius: 4, border: 'none', cursor: 'pointer',
                background: period === p ? '#ffffff' : 'transparent',
                color: period === p ? '#1e293b' : '#64748b',
                boxShadow: period === p ? '0 1px 2px rgba(0,0,0,0.08)' : 'none' }}
            >{p}</button>
          ))}
        </div>

        {/* 复权 */}
        <select
          value={adjust}
          onChange={(e) => applyAdjust(e.target.value)}
          style={{ appearance: 'none', background: '#ffffff', color: '#1e293b', border: '1px solid #cbd5e1', borderRadius: 6, padding: '4px 20px 4px 8px', fontSize: 11, cursor: 'pointer', outline: 'none' }}
        >
          {ADJUSTS.map((a) => <option key={a.v} value={a.v}>{a.label}</option>)}
        </select>

        {/* provider（多数据源时才展示下拉，单源隐藏） */}
        {availableProviders.length > 1 && (
          <select
            value={provider}
            onChange={(e) => applyProvider(e.target.value)}
            style={{ appearance: 'none', background: '#ffffff', color: '#1e293b', border: '1px solid #cbd5e1', borderRadius: 6, padding: '4px 20px 4px 8px', fontSize: 11, cursor: 'pointer', outline: 'none' }}
            title="数据源"
          >
            {availableProviders.map((p) => <option key={p} value={p}>{p}</option>)}
          </select>
        )}

        {/* 价格 */}
        {lastPrice != null && (
          <div style={{ display: 'flex', alignItems: 'baseline', gap: 6 }}>
            <span style={{ fontSize: 20, fontWeight: 700, fontFamily: 'monospace', color: isUp ? '#dc2626' : '#16a34a' }}>
              {fmtPrice(lastPrice)}
            </span>
            {priceChangePct != null && (
              <span style={{ fontSize: 11, fontWeight: 600, padding: '2px 6px', borderRadius: 4, background: isUp ? '#fef2f2' : '#f0fdf4', color: isUp ? '#dc2626' : '#16a34a' }}>
                {fmtPct(priceChangePct)}
              </span>
            )}
          </div>
        )}

        <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginLeft: 'auto', flexShrink: 0 }}>
          {/* 数据源 + 最后更新 */}
          <div style={{ display: 'flex', alignItems: 'center', gap: 4, fontSize: 11, color: '#64748b' }}>
            <Database size={12} color={source ? '#2563eb' : '#94a3b8'} />
            <span title="命中的 provider">{source || (connected ? '待拉取' : '未连接')}</span>
            {cacheHit && <span style={{ padding: '1px 5px', borderRadius: 3, background: '#eff6ff', color: '#2563eb', fontSize: 10, fontWeight: 600 }}>cache</span>}
            {lastFetchAt && <span style={{ marginLeft: 4 }}>· {new Date(lastFetchAt * 1000).toLocaleTimeString('zh-CN', { hour12: false })}</span>}
          </div>
          <button
            onClick={doRefresh}
            disabled={!symbolInput || loading}
            style={{ display: 'flex', alignItems: 'center', gap: 3, padding: '4px 8px', fontSize: 11, fontWeight: 600, background: '#ffffff', border: '1px solid #cbd5e1', borderRadius: 6, color: '#334155', cursor: symbolInput && !loading ? 'pointer' : 'not-allowed', opacity: symbolInput && !loading ? 1 : 0.5 }}
          >
            <RefreshCw size={12} style={{ animation: loading ? 'spin 1s linear infinite' : 'none' }} />
            刷新
          </button>
        </div>
      </div>

      {/* ══ 指标条 ══ */}
      {(indicators || lastBar) && (
        <div style={{ display: 'flex', alignItems: 'center', gap: 0, padding: '6px 16px', background: '#ffffff', borderBottom: '1px solid #e2e8f0', flexShrink: 0, overflowX: 'auto' }}>
          {indicators?.ma && Object.entries(indicators.ma).filter(([, v]) => v != null).slice(0, 4).map(([k, v], i) => {
            const colors = ['#ca8a04', '#2563eb', '#9333ea', '#ea580c']
            return (
              <span key={k} style={{ fontSize: 12, fontFamily: 'monospace', marginRight: 14, whiteSpace: 'nowrap' }}>
                <span style={{ color: colors[i], fontWeight: 600 }}>{k.toUpperCase()}</span>
                <span style={{ color: '#475569', marginLeft: 3 }}>{fmtPrice(v as number)}</span>
              </span>
            )
          })}
          {indicators?.rsi != null && (
            <span style={{ fontSize: 12, fontFamily: 'monospace', marginRight: 14, whiteSpace: 'nowrap' }}>
              <span style={{ color: '#0891b2', fontWeight: 600 }}>RSI</span>
              <span style={{ color: '#475569', marginLeft: 3 }}>{indicators.rsi.toFixed(1)}</span>
            </span>
          )}
          {indicators?.macd && (
            <span style={{ fontSize: 12, fontFamily: 'monospace', marginRight: 14, whiteSpace: 'nowrap' }}>
              <span style={{ color: '#0891b2', fontWeight: 600 }}>MACD</span>
              <span style={{ color: '#475569', marginLeft: 3 }}>{indicators.macd.macd.toFixed(2)}</span>
            </span>
          )}
          {indicators?.boll && (
            <span style={{ fontSize: 12, fontFamily: 'monospace', marginRight: 14, whiteSpace: 'nowrap' }}>
              <span style={{ color: '#0891b2', fontWeight: 600 }}>BOLL</span>
              <span style={{ color: '#475569', marginLeft: 3 }}>{fmtPrice(indicators.boll.upper, 0)}/{fmtPrice(indicators.boll.mid, 0)}/{fmtPrice(indicators.boll.lower, 0)}</span>
            </span>
          )}
          {lastBar && (
            <span style={{ fontSize: 12, fontFamily: 'monospace', marginLeft: 'auto', whiteSpace: 'nowrap' }}>
              <span style={{ color: '#64748b', fontWeight: 600 }}>VOL</span>
              <span style={{ color: '#475569', marginLeft: 3 }}>{(lastBar.volume / 1000).toFixed(1)}K</span>
            </span>
          )}
        </div>
      )}

      {/* ══ interpret 状态标签条 ══ */}
      {interpTags.length > 0 && (
        <div style={{ display: 'flex', alignItems: 'center', gap: 6, padding: '5px 16px', background: '#ffffff', borderBottom: '1px solid #e2e8f0', flexShrink: 0, overflowX: 'auto' }}>
          {interpTags.map((t, i) => (
            <span key={i} style={{ fontSize: 11, fontWeight: 600, padding: '3px 8px', borderRadius: 3, whiteSpace: 'nowrap', color: t.color, background: t.color + '22' }}>
              {t.text}
            </span>
          ))}
        </div>
      )}

      {/* ══ 图表区（固定高度） ══ */}
      <div style={{ height: 400, minHeight: 200, flexShrink: 0, position: 'relative', overflow: 'hidden', background: '#ffffff' }}>
        {(!bars || bars.length === 0) && (
          <div style={{ position: 'absolute', inset: 0, display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', gap: 8, zIndex: 2, pointerEvents: 'none' }}>
            <TrendingUp size={32} color="#cbd5e1" />
            <span style={{ fontSize: 13, color: '#94a3b8' }}>{connected ? '等待行情数据推送…' : '正在连接行情服务…'}</span>
          </div>
        )}
        <div ref={chartRef} style={{ width: '100%', height: '100%' }} />
      </div>

      {/* ══ 底部分析区（可滚动，白底主题） ══ */}
      <div style={{ flex: 1, minHeight: 0, overflowY: 'auto', background: '#f1f5f9' }}>
      {/* ══ 支撑/压力位面板 ══ */}
      {hasLevels && (
        <div style={{ display: 'flex', gap: 12, padding: '8px 12px', background: '#ffffff', borderTop: '1px solid #e2e8f0', borderBottom: '1px solid #e2e8f0' }}>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 4, minWidth: 0, flex: 1 }}>
            <span style={{ fontSize: 12, color: '#475569', fontWeight: 700 }}>压力位</span>
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 4 }}>
              {resZones.length === 0 && <span style={{ fontSize: 11, color: '#94a3b8' }}>—</span>}
              {resZones.map((z, i) => (
                <span key={i} style={{ fontSize: 11, fontFamily: 'monospace', padding: '3px 8px', borderRadius: 4, background: '#fef2f2', color: '#dc2626', whiteSpace: 'nowrap', fontWeight: 600 }}>
                  {fmtPrice(z.price)} {'★'.repeat(z.strength || 1)} {fmtPct(z.distancePct)}
                </span>
              ))}
            </div>
          </div>
          <div style={{ width: 1, minWidth: 1, background: '#e2e8f0', flexShrink: 0, alignSelf: 'stretch', margin: '2px 0' }} />
          <div style={{ display: 'flex', flexDirection: 'column', gap: 4, minWidth: 0, flex: 1 }}>
            <span style={{ fontSize: 12, color: '#475569', fontWeight: 700 }}>支撑位</span>
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 4 }}>
              {supZones.length === 0 && <span style={{ fontSize: 11, color: '#94a3b8' }}>—</span>}
              {supZones.map((z, i) => (
                <span key={i} style={{ fontSize: 11, fontFamily: 'monospace', padding: '3px 8px', borderRadius: 4, background: '#f0fdf4', color: '#16a34a', whiteSpace: 'nowrap', fontWeight: 600 }}>
                  {fmtPrice(z.price)} {'★'.repeat(z.strength || 1)} {fmtPct(z.distancePct)}
                </span>
              ))}
            </div>
          </div>
        </div>
      )}

      {/* ══ 策略面板 ══ */}
      <div style={{ display: 'flex', alignItems: 'center', gap: 6, padding: '6px 12px', background: '#ffffff', borderTop: '1px solid #e2e8f0', borderBottom: '1px solid #e2e8f0' }}>
        <span style={{ fontSize: 12, fontWeight: 700, color: '#334155' }}>策略</span>
        <StrategySelect symbol={activeKey ? activeKey.split(':')[0] : normalizeSymbol(symbolInput)} period={period} />
        <PlaybookButtons symbol={activeKey ? activeKey.split(':')[0] : normalizeSymbol(symbolInput)} period={period} />
        <button
          onClick={() => setShowStrategyEditor(!showStrategyEditor)}
          style={{ marginLeft: 'auto', display: 'flex', alignItems: 'center', gap: 3, padding: '3px 8px', fontSize: 11, fontWeight: 600, background: '#f1f5f9', border: '1px solid #cbd5e1', borderRadius: 4, color: '#334155', cursor: 'pointer' }}
        >
          <Layers size={12} />
          DSL 编辑器
        </button>
      </div>

      {/* 策略编辑器面板 */}
      {showStrategyEditor && (
        <div style={{ height: 360, borderBottom: '2px solid #e2e8f0' }}>
          <StrategyEditor symbol={activeKey ? activeKey.split(':')[0] : normalizeSymbol(symbolInput)} period={period} onClose={() => setShowStrategyEditor(false)} />
        </div>
      )}

      {/* ══ 划线说明清单 ══ */}
      {drawingList.length > 0 && (
        <div style={{ background: '#ffffff', borderTop: '2px solid #e2e8f0', borderBottom: '2px solid #e2e8f0', maxHeight: 160, display: 'flex', flexDirection: 'column' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '6px 12px', cursor: 'pointer', userSelect: 'none' }} onClick={() => setShowDrawings(!showDrawings)}>
            <span style={{ fontSize: 12, fontWeight: 700, color: '#334155' }}>划线说明 ({drawingList.length})</span>
            <button
              onClick={(e) => { e.stopPropagation(); setShowChartLabels((v) => !v) }}
              title={showChartLabels ? '隐藏图表内标签（保留划线）' : '显示图表内标签'}
              style={{ display: 'flex', alignItems: 'center', gap: 3, marginLeft: 'auto', background: showChartLabels ? '#eff6ff' : 'transparent', border: `1px solid ${showChartLabels ? '#bfdbfe' : '#cbd5e1'}`, borderRadius: 4, color: showChartLabels ? '#2563eb' : '#64748b', fontSize: 11, padding: '3px 8px', cursor: 'pointer' }}
            >
              {showChartLabels ? <Eye size={11} /> : <EyeOff size={11} />} 图表标签
            </button>
            <button
              onClick={(e) => { e.stopPropagation(); handleClear() }}
              style={{ display: 'flex', alignItems: 'center', gap: 3, background: 'transparent', border: '1px solid #cbd5e1', borderRadius: 4, color: '#475569', fontSize: 11, padding: '3px 8px', cursor: 'pointer' }}
            >
              <Trash2 size={11} /> 清空划线
            </button>
            <ChevronDown size={14} style={{ color: '#94a3b8', transition: 'transform 0.2s', transform: showDrawings ? 'rotate(180deg)' : 'none' }} />
          </div>
          {showDrawings && (
            <div style={{ overflowY: 'auto', padding: '0 12px 8px' }}>
              {drawingList.map((d) => {
                const isHidden = hidden.has(d.id)
                return (
                  <div key={d.id} style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '3px 0', opacity: isHidden ? 0.4 : 1 }}>
                    <span style={{ width: 12, height: 12, borderRadius: 2, background: defaultColor(d), flexShrink: 0 }} />
                    <span style={{ fontSize: 11, color: '#475569', flexShrink: 0, fontWeight: 600, whiteSpace: 'nowrap' }}>{KIND_LABELS[d.kind] || d.kind}</span>
                    <span style={{ fontSize: 12, color: '#1e293b', flex: 1, minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{kindLabel(d)}</span>
                    <button onClick={() => toggleHidden(d.id)} style={{ background: 'transparent', border: 'none', color: '#94a3b8', cursor: 'pointer', display: 'flex', flexShrink: 0 }}>
                      {isHidden ? <EyeOff size={13} /> : <Eye size={13} />}
                    </button>
                  </div>
                )
              })}
            </div>
          )}
        </div>
      )}

      {/* ══ Agent 研判信号卡片 ══ */}
      {latestSignal && dirInfo && (
        <div style={{ margin: '8px 12px 12px', borderRadius: 8, overflow: 'hidden', background: '#ffffff', border: '1px solid #e2e8f0', boxShadow: '0 1px 3px rgba(0,0,0,0.08)' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '8px 12px', cursor: 'pointer', userSelect: 'none' }} onClick={() => setShowDetail(!showDetail)}>
            <span style={{ fontSize: 13, fontWeight: 700, padding: '3px 12px', borderRadius: 4, color: dirInfo.color, background: dirInfo.bg, whiteSpace: 'nowrap' }}>{dirInfo.label}</span>
            <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
              <span style={{ fontSize: 12, color: '#475569' }}>置信度</span>
              <div style={{ width: 60, height: 5, borderRadius: 2, background: '#e2e8f0', overflow: 'hidden' }}>
                <div style={{ width: `${latestSignal.confidence * 100}%`, height: '100%', borderRadius: 2, background: dirInfo.color }} />
              </div>
              <span style={{ fontSize: 12, fontFamily: 'monospace', color: '#334155', fontWeight: 600 }}>{(latestSignal.confidence * 100).toFixed(0)}%</span>
            </div>
            <span style={{ fontSize: 12, color: '#475569' }}>{HORIZON_MAP[latestSignal.horizon] || latestSignal.horizon}</span>
            {latestSignal.riskReward != null && (
              <span style={{ fontSize: 12, fontFamily: 'monospace', padding: '2px 8px', borderRadius: 3, background: '#eff6ff', color: '#2563eb', fontWeight: 600 }}>R:R {latestSignal.riskReward}</span>
            )}
            <ChevronDown size={14} style={{ marginLeft: 'auto', color: '#94a3b8', transition: 'transform 0.2s', transform: showDetail ? 'rotate(180deg)' : 'none' }} />
          </div>

          {showDetail && (
            <div style={{ padding: '0 12px 10px', borderTop: '1px solid #e2e8f0' }}>
              {/* 交易要素网格 */}
              {(latestSignal.entry != null || latestSignal.stopLoss != null || (latestSignal.takeProfit && latestSignal.takeProfit.length > 0)) && (
                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(4, 1fr)', gap: 6, margin: '8px 0' }}>
                  <TradeCell label="入场" value={fmtPrice(latestSignal.entry)} color="#1e293b" />
                  <TradeCell label="止损" value={fmtPrice(latestSignal.stopLoss)} color="#16a34a" />
                  <TradeCell label="目标" value={latestSignal.takeProfit && latestSignal.takeProfit.length ? latestSignal.takeProfit.map((t) => fmtPrice(t)).join(' / ') : '--'} color="#dc2626" />
                  <TradeCell label="盈亏比" value={latestSignal.riskReward != null ? String(latestSignal.riskReward) : '--'} color="#2563eb" />
                </div>
              )}
              {/* 关键位 chips */}
              {latestSignal.keyLevels?.length > 0 && (
                <div style={{ display: 'flex', flexWrap: 'wrap', gap: 4, margin: '6px 0' }}>
                  {latestSignal.keyLevels.map((lv, i) => (
                    <span key={i} style={{ fontSize: 11, fontFamily: 'monospace', padding: '2px 8px', borderRadius: 3, background: '#f1f5f9', color: '#475569', whiteSpace: 'nowrap', fontWeight: 600 }}>{fmtPrice(lv)}</span>
                  ))}
                </div>
              )}
              {/* rationale Markdown */}
              <div style={{ fontSize: 13, lineHeight: 1.7, color: '#334155' }}>
                <MarkdownContent text={latestSignal.rationale || ''} />
              </div>
              {latestSignal.disclaimer && (
                <p style={{ fontSize: 11, color: '#94a3b8', margin: '4px 0 0' }}>⚠ {latestSignal.disclaimer}</p>
              )}
            </div>
          )}
        </div>
      )}
      </div>
    </div>
  )
}

function StrategySelect({ symbol, period }: { symbol: string; period: string }) {
  const { strategies, fetchStrategies, runStrategy, activeStrategy, setActiveStrategy } = useMarketStore()
  const [running, setRunning] = useState(false)
  // 运行反馈：触发/未触发/失败。信号本身经 /ws/market 推送更新研判卡片，
  // 这里只做即时状态提示，避免"点了没反应"的错觉。
  const [feedback, setFeedback] = useState<{ type: 'ok' | 'none' | 'error'; msg: string } | null>(null)

  useEffect(() => { fetchStrategies() }, [fetchStrategies])

  const handleRun = async () => {
    if (!activeStrategy || !symbol) return
    setRunning(true)
    setFeedback(null)
    try {
      const r = await runStrategy(symbol, period, activeStrategy)
      if (!r.success) {
        setFeedback({ type: 'error', msg: r.detail || '策略执行失败' })
      } else if (r.triggered) {
        setFeedback({ type: 'ok', msg: '已触发信号，研判已更新' })
      } else {
        setFeedback({ type: 'none', msg: '策略未触发：当前无买卖信号' })
      }
    } catch {
      setFeedback({ type: 'error', msg: '策略执行失败' })
    } finally {
      setRunning(false)
    }
  }

  useEffect(() => {
    if (!feedback) return
    const t = setTimeout(() => setFeedback(null), 4000)
    return () => clearTimeout(t)
  }, [feedback])

  const fbColor = feedback?.type === 'ok' ? '#16a34a' : feedback?.type === 'error' ? '#dc2626' : '#d97706'

  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: 4 }}>
      <select
        value={activeStrategy || ''}
        onChange={(e) => setActiveStrategy(e.target.value || null)}
        style={{ appearance: 'none', background: '#ffffff', color: '#1e293b', border: '1px solid #cbd5e1', borderRadius: 4, padding: '3px 20px 3px 6px', fontSize: 11, cursor: 'pointer', outline: 'none', maxWidth: 120 }}
      >
        <option value="">选择策略...</option>
        {strategies.map((s) => <option key={s.name} value={s.name}>{s.name}</option>)}
      </select>
      <button
        onClick={handleRun}
        disabled={!activeStrategy || !symbol || running}
        style={{ display: 'flex', alignItems: 'center', gap: 2, padding: '3px 8px', fontSize: 11, fontWeight: 600, background: '#16a34a', color: '#fff', border: 'none', borderRadius: 4, cursor: activeStrategy && symbol && !running ? 'pointer' : 'not-allowed', opacity: activeStrategy && symbol && !running ? 1 : 0.5 }}
      >
        <Play size={10} />
        {running ? '运行中...' : '运行'}
      </button>
      {feedback && (
        <span style={{ fontSize: 11, color: fbColor, whiteSpace: 'nowrap' }}>{feedback.msg}</span>
      )}
    </div>
  )
}

const PLAYBOOKS = ['smc', 'levels', 'trend', 'fib', 'patterns', 'chanlun'] as const
const PLAYBOOK_LABELS: Record<string, string> = { smc: 'SMC', levels: '关键位', trend: '趋势', fib: '斐波', patterns: '形态', chanlun: '缠论' }

function PlaybookButtons({ symbol, period }: { symbol: string; period: string }) {
  const { applyPlaybook } = useMarketStore()
  const [running, setRunning] = useState<string | null>(null)

  const handleClick = async (pb: string) => {
    if (!symbol) return
    setRunning(pb)
    try {
      await applyPlaybook(symbol, period, pb)
    } finally {
      setRunning(null)
    }
  }

  return (
    <div style={{ display: 'flex', gap: 3 }}>
      {PLAYBOOKS.map((pb) => (
        <button
          key={pb}
          onClick={() => handleClick(pb)}
          disabled={!symbol || running === pb}
          style={{ padding: '3px 6px', fontSize: 10, fontWeight: 600, background: '#eff6ff', color: '#2563eb', border: '1px solid #bfdbfe', borderRadius: 3, cursor: symbol ? 'pointer' : 'not-allowed', opacity: symbol ? 1 : 0.5 }}
        >
          {running === pb ? '...' : PLAYBOOK_LABELS[pb]}
        </button>
      ))}
    </div>
  )
}

function TradeCell({ label, value, color }: { label: string; value: string; color: string }) {
  return (
    <div style={{ background: '#f8fafc', border: '1px solid #e2e8f0', borderRadius: 6, padding: '6px 8px', minWidth: 0 }}>
      <div style={{ fontSize: 11, color: '#475569', fontWeight: 600 }}>{label}</div>
      <div style={{ fontSize: 13, fontFamily: 'monospace', fontWeight: 700, color, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{value}</div>
    </div>
  )
}
