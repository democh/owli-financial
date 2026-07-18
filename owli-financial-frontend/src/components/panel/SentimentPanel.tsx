/**
 * 个股情绪分析面板（sentiment）
 *
 * 一站式跨维度情绪简报：顶部情绪评分+标签+一句话结论+四维度雷达图，
 * 下方依次展示「评分构成」（逐维度 0-100 方向分+得分理由）、「完整解读」
 *（分段解读含背离/共振信号），以及分块明细（资金面/量价/龙虎榜/新闻舆情，
 * 各卡片底部附中文解读）。
 *
 * 数据经 analysisStore('sentiment') 管理：
 * - REST 主动拉取：`/api/analysis/sentiment/analyze_sentiment?symbol=xxx`
 * - 事件被动联动：Agent 调用 analyze_sentiment 时后端 emit sentiment_result，
 *   经 marketStore.handleEvent 转发到本 store，实现「对话分析即时上屏」。
 *
 * 评分与标签为后端启发式聚合（0-100 方向分，>50 偏多/热，<50 偏空/冷），非投资建议。
 */
import { useEffect, useRef } from 'react'
import { RefreshCw, AlertCircle, Activity, DollarSign, Newspaper, AlertTriangle, Flame, BarChart3, FileText } from 'lucide-react'
import * as echarts from 'echarts/core'
import { RadarChart } from 'echarts/charts'
import { RadarComponent, TooltipComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import { useMarketStore } from '@/stores/marketStore'
import { useAnalysisStore, type SectionEntry } from '@/stores/analysisStore'
import { AnalysisDataView } from './AnalysisDataView'

echarts.use([RadarChart, RadarComponent, TooltipComponent, CanvasRenderer])

// ── 维度得分（0-100 方向分，50=中性，>50 偏多/热，<50 偏空/冷）──
interface DimensionScore {
  key: string
  label: string
  weight: number
  available: boolean
  score?: number | null
  reasons?: string[]
}

// ── 情绪简报数据形状（entry.data）──
interface SentimentData {
  name?: string
  generated_at?: string
  summary?: {
    score: number
    grade: string
    tags: string[]
    verdict: string
    coverage?: number
    dimensions?: DimensionScore[]
    report?: string[]
  }
  fund_flow?: {
    main_net?: number | null
    main_net_pct?: number | null
    huge_order_net?: number | null
    big_order_net?: number | null
    turnover_rate?: number | null
    avg_turnover_5d?: number | null
    consecutive_days?: number
    trend?: string
    total_5d_main_net?: number | null
    interpretation?: string
    recent?: unknown[]
  } | null
  volume_price?: {
    close?: number | null
    change_pct?: number | null
    change_5d_pct?: number | null
    volume_ratio?: number | null
    consecutive_up?: number
    consecutive_down?: number
    limit_up_count?: number
    limit_down_count?: number
    interpretation?: string
  } | null
  dragon_tiger?: {
    listed?: boolean
    recent_count?: number
    net_buy?: number | null
    buy_amount?: number | null
    sell_amount?: number | null
    latest_date?: string | null
    reason?: string | null
    interpretation?: string
    recent?: unknown[]
  } | null
  news_sentiment?: {
    total?: number
    positive?: number
    negative?: number
    neutral?: number
    score?: number
    hot_keywords?: { keyword: string; count: number; sentiment?: 'positive' | 'negative' }[]
    interpretation?: string
    recent?: unknown[]
  } | null
  risks?: string[]
}

// ── 友好错误归一 ──
function friendlyError(raw: string): { title: string; hint: string } {
  const msg = (raw || '').toLowerCase()
  if (/timeout|超时/.test(msg)) return { title: '数据源响应超时', hint: '行情数据接口暂时拥堵，请稍后点击「刷新」重试。' }
  if (/connection|aborted|remotedisconnect|连接|network|failed to fetch|http 5/.test(msg)) return { title: '数据源连接失败', hint: '数据接口暂时不可用（可能被限流或网络波动），请稍后重试。' }
  if (/未找到|no data|无数据|empty/.test(msg)) return { title: '暂无数据', hint: '该标的暂无可用情绪数据，可更换标的或稍后再试。' }
  return { title: '数据获取失败', hint: raw || '未知错误，请稍后重试。' }
}

function useActiveSymbol(): string | null {
  const activeKey = useMarketStore((s) => s.activeKey)
  if (!activeKey) return null
  return activeKey.split(':')[0] || null
}

// ── 情绪评分颜色（亢奋=警示/过热风险，冰点=机会/超卖反弹）──
function scoreColor(grade: string): string {
  if (grade === '情绪亢奋') return '#dc2626'   // 红：过热警示
  if (grade === '情绪偏热') return '#ea580c'   // 橙：偏热
  if (grade === '情绪中性') return '#64748b'   // 灰：中性
  if (grade === '情绪偏冷') return '#3b82f6'   // 蓝：偏冷
  return '#0891b2'                              // 青：冰点/潜在机会
}

// ── 维度得分颜色（与总评分同色阶：≥70 红 / ≥55 橙 / ≥40 灰 / ≥25 蓝 / 其余青）──
function dimScoreColor(score: number | null | undefined): string {
  if (score == null) return '#94a3b8'
  if (score >= 70) return '#dc2626'
  if (score >= 55) return '#ea580c'
  if (score >= 40) return '#64748b'
  if (score >= 25) return '#3b82f6'
  return '#0891b2'
}

// ── 四维度得分雷达图（缺失维度留缺口并标注「缺」）──
function DimensionRadar({ dims }: { dims: DimensionScore[] }) {
  const ref = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const el = ref.current
    if (!el) return
    const chart = echarts.init(el)
    chart.setOption({
      tooltip: { trigger: 'item' },
      radar: {
        indicator: dims.map((d) => ({ name: d.available ? d.label : `${d.label}(缺)`, max: 100 })),
        radius: '68%',
        splitNumber: 2,
        axisName: { color: '#64748b', fontSize: 10 },
        splitArea: { areaStyle: { color: ['#ffffff', '#f8fafc'] } },
        splitLine: { lineStyle: { color: '#e2e8f0' } },
        axisLine: { lineStyle: { color: '#e2e8f0' } },
      },
      series: [{
        type: 'radar',
        data: [{
          value: dims.map((d) => (d.available && d.score != null ? d.score : null)),
          name: '维度得分',
          symbolSize: 4,
          lineStyle: { color: '#f97316', width: 2 },
          itemStyle: { color: '#f97316' },
          areaStyle: { color: 'rgba(249,115,22,0.15)' },
        }],
      }],
    })
    const ro = new ResizeObserver(() => chart.resize())
    ro.observe(el)
    return () => { ro.disconnect(); chart.dispose() }
  }, [dims])
  return <div ref={ref} style={{ width: 190, height: 168, flexShrink: 0 }} />
}

// ── 标签颜色 ──
function tagColor(tag: string): string {
  if (/主力净流入|放量|涨停|连涨|龙虎榜净买入|舆情偏多|巨量|大单超大单齐流入|高换手/.test(tag)) return '#dc2626'
  if (/主力净流出|缩量|跌停|连跌|龙虎榜净卖出|舆情偏空|成交低迷/.test(tag)) return '#16a34a'
  if (/连续.*净流入|近期.*涨停|情绪亢奋|情绪偏热|换手活跃/.test(tag)) return '#ea580c'
  return '#2563eb'
}

const hintStyle: React.CSSProperties = {
  display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center',
  gap: 8, height: '100%', minHeight: 120, color: '#94a3b8', fontSize: 13,
}

const cardStyle: React.CSSProperties = {
  background: '#ffffff', border: '1px solid #e2e8f0', borderRadius: 10,
  padding: 12, marginBottom: 10,
}
const cardTitleStyle: React.CSSProperties = {
  display: 'flex', alignItems: 'center', gap: 6, fontSize: 13, fontWeight: 700,
  color: '#334155', marginBottom: 8, paddingBottom: 6, borderBottom: '1px solid #f1f5f9',
}
const kvStyle: React.CSSProperties = {
  display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(120px, 1fr))', gap: 6,
}
const kvCell: React.CSSProperties = {
  background: '#f8fafc', border: '1px solid #e2e8f0', borderRadius: 6, padding: '5px 8px',
}
// ── 维度解读段落样式（卡片底部虚线分隔的灰色小字）──
const interpStyle: React.CSSProperties = {
  marginTop: 8, fontSize: 11, color: '#64748b', lineHeight: 1.6,
  borderTop: '1px dashed #e2e8f0', paddingTop: 6,
}

function numText(v: unknown): string {
  if (v == null || v === '') return '—'
  if (typeof v === 'number') {
    const abs = Math.abs(v)
    if (abs >= 1e8) return `${(v / 1e8).toFixed(2)}亿`
    if (abs >= 1e4) return `${(v / 1e4).toFixed(2)}万`
    return Number.isInteger(v) ? v.toLocaleString('en-US') : v.toFixed(2)
  }
  return String(v)
}

function pctText(v: number | null | undefined): string {
  if (v == null) return '—'
  return `${v >= 0 ? '+' : ''}${v.toFixed(2)}%`
}

export function SentimentPanel() {
  const symbol = useActiveSymbol()
  const fetchSection = useAnalysisStore((s) => s.fetchSection)
  const loadKey = 'sentiment:analyze_sentiment'
  const loading = useAnalysisStore((s) => s.loading[loadKey])
  const error = useAnalysisStore((s) => s.error[loadKey])

  const entry = useAnalysisStore((s): SectionEntry | undefined => {
    const key = (symbol || '').toUpperCase()
    return key ? s.sentiment[key]?.['stock_sentiment'] : undefined
  })

  const doFetch = (force = false) => {
    if (!symbol) return
    if (!force && entry) return
    fetchSection('sentiment', 'analyze_sentiment', { symbol })
  }

  useEffect(() => { doFetch(false) /* eslint-disable-next-line react-hooks/exhaustive-deps */ }, [symbol])

  if (!symbol) {
    return (
      <div style={hintStyle}>
        <AlertCircle size={28} color="#cbd5e1" />
        <span>请先在「行情」面板选择标的</span>
      </div>
    )
  }

  const data = entry?.data as SentimentData | undefined
  const summary = data?.summary

  return (
    <div style={{ display: 'flex', flexDirection: 'column', height: '100%', background: '#ffffff', color: '#1e293b', overflow: 'hidden' }}>
      {/* 工具栏 */}
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '8px 12px', borderBottom: '1px solid #e2e8f0', flexShrink: 0 }}>
        <span style={{ fontSize: 13, fontWeight: 700, fontFamily: 'monospace', color: '#1e293b' }}>{symbol}</span>
        {data?.name && <span style={{ fontSize: 12, color: '#64748b' }}>{data.name}</span>}
        <span style={{ fontSize: 12, color: '#94a3b8' }}>情绪分析</span>
        <button
          onClick={() => doFetch(true)}
          disabled={loading}
          style={{ marginLeft: 'auto', display: 'flex', alignItems: 'center', gap: 3, padding: '4px 8px', fontSize: 11, fontWeight: 600, background: '#ffffff', border: '1px solid #cbd5e1', borderRadius: 5, color: '#334155', cursor: loading ? 'not-allowed' : 'pointer', opacity: loading ? 0.5 : 1 }}
        >
          <RefreshCw size={12} style={{ animation: loading ? 'spin 1s linear infinite' : 'none' }} />
          刷新
        </button>
      </div>

      {/* 数据区 */}
      <div style={{ flex: 1, minHeight: 0, overflowY: 'auto', padding: 12, background: '#ffffff' }}>
        {loading && !entry ? (
          <div style={hintStyle}><RefreshCw size={22} color="#cbd5e1" style={{ animation: 'spin 1s linear infinite' }} /><span>正在聚合资金面/量价/龙虎榜/新闻舆情…</span></div>
        ) : error ? (
          <div style={{ ...hintStyle, gap: 10 }}>
            <AlertCircle size={30} color="#fca5a5" />
            <span style={{ fontSize: 14, fontWeight: 700, color: '#dc2626' }}>{friendlyError(error).title}</span>
            <span style={{ fontSize: 12, color: '#94a3b8', maxWidth: 320, textAlign: 'center', lineHeight: 1.6 }}>{friendlyError(error).hint}</span>
            <button onClick={() => doFetch(true)} style={{ marginTop: 4, display: 'flex', alignItems: 'center', gap: 5, padding: '5px 14px', fontSize: 12, fontWeight: 600, background: '#eff6ff', border: '1px solid #dbeafe', borderRadius: 6, color: '#2563eb', cursor: 'pointer' }}>
              <RefreshCw size={13} /> 重新加载
            </button>
          </div>
        ) : data && summary ? (
          <>
            {/* ══ 顶部摘要卡 ══ */}
            <div style={{ ...cardStyle, background: 'linear-gradient(135deg, #fff7ed 0%, #ffffff 100%)', borderColor: '#fed7aa' }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 14, flexWrap: 'wrap' }}>
                {/* 评分 */}
                <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', minWidth: 72 }}>
                  <span style={{ fontSize: 32, fontWeight: 800, color: scoreColor(summary.grade), fontFamily: 'monospace', lineHeight: 1 }}>
                    {Math.round(summary.score)}
                  </span>
                  <span style={{ fontSize: 12, fontWeight: 700, color: scoreColor(summary.grade), marginTop: 2 }}>{summary.grade}</span>
                </div>
                {/* 标签 + 结论 */}
                <div style={{ flex: 1, minWidth: 200 }}>
                  {summary.tags.length > 0 && (
                    <div style={{ display: 'flex', gap: 5, flexWrap: 'wrap', marginBottom: 6 }}>
                      {summary.tags.map((t) => (
                        <span key={t} style={{ fontSize: 11, fontWeight: 600, padding: '2px 8px', borderRadius: 10, background: `${tagColor(t)}14`, color: tagColor(t), border: `1px solid ${tagColor(t)}40` }}>{t}</span>
                      ))}
                    </div>
                  )}
                  <div style={{ fontSize: 12, color: '#475569', lineHeight: 1.6 }}>{summary.verdict}</div>
                  {summary.coverage != null && (
                    <div style={{ fontSize: 10, color: '#94a3b8', marginTop: 4 }}>
                      评分&gt;50 偏多/热，&lt;50 偏空/冷 · 数据覆盖率 {Math.round(summary.coverage * 100)}%
                    </div>
                  )}
                </div>
                {/* 四维度雷达图 */}
                {summary.dimensions && summary.dimensions.length > 0 && (
                  <DimensionRadar dims={summary.dimensions} />
                )}
              </div>
            </div>

            {/* ══ 评分构成（逐维度得分 + 理由）══ */}
            {summary.dimensions && summary.dimensions.length > 0 && (
              <div style={cardStyle}>
                <div style={cardTitleStyle}><BarChart3 size={13} color="#7c3aed" /> 评分构成（0-100 方向分，50 为中性）</div>
                {summary.dimensions.map((d) => (
                  <div key={d.key} style={{ marginBottom: 10 }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 12 }}>
                      <span style={{ fontWeight: 600, color: '#334155' }}>{d.label}</span>
                      <span style={{ fontSize: 10, color: '#94a3b8' }}>权重 {d.weight}%</span>
                      <span style={{ marginLeft: 'auto', fontFamily: 'monospace', fontWeight: 700, color: d.available ? dimScoreColor(d.score) : '#94a3b8' }}>
                        {d.available && d.score != null ? Math.round(d.score) : '不参与'}
                      </span>
                    </div>
                    <div style={{ position: 'relative', height: 6, background: '#f1f5f9', borderRadius: 3, marginTop: 4 }}>
                      {/* 50 中性线 */}
                      <div style={{ position: 'absolute', left: '50%', top: -1, bottom: -1, width: 1, background: '#cbd5e1' }} />
                      {d.available && d.score != null && (
                        <div style={{ width: `${Math.max(0, Math.min(100, d.score))}%`, height: '100%', borderRadius: 3, background: dimScoreColor(d.score), opacity: 0.85 }} />
                      )}
                    </div>
                    {d.reasons && d.reasons.length > 0 ? (
                      <details style={{ marginTop: 3 }}>
                        <summary style={{ fontSize: 10, color: '#94a3b8', cursor: 'pointer' }}>得分理由 ({d.reasons.length})</summary>
                        <div style={{ marginTop: 2 }}>
                          {d.reasons.map((r, i) => <div key={i} style={{ fontSize: 11, color: '#64748b', lineHeight: 1.6 }}>• {r}</div>)}
                        </div>
                      </details>
                    ) : (
                      <div style={{ fontSize: 10, color: '#94a3b8', marginTop: 2 }}>数据缺失或常态不适用，权重已让渡给其他维度</div>
                    )}
                  </div>
                ))}
              </div>
            )}

            {/* ══ 完整解读 ══ */}
            {summary.report && summary.report.length > 0 && (
              <div style={cardStyle}>
                <div style={cardTitleStyle}><FileText size={13} color="#7c3aed" /> 完整解读</div>
                {summary.report.map((p, i) => {
                  const warn = /背离|谨防|警惕|风险|过热/.test(p)
                  return (
                    <div key={i} style={{ fontSize: 12, lineHeight: 1.7, marginBottom: 4, color: warn ? '#c2410c' : '#475569' }}>{p}</div>
                  )
                })}
              </div>
            )}

            {/* ══ 资金面情绪 ══ */}
            {data.fund_flow && (
              <div style={cardStyle}>
                <div style={cardTitleStyle}><DollarSign size={13} color="#dc2626" /> 资金面情绪</div>
                <div style={kvStyle}>
                  <div style={kvCell}>
                    <div style={{ fontSize: 10, color: '#64748b' }}>主力净流入</div>
                    <div style={{ fontSize: 12, fontWeight: 700, fontFamily: 'monospace', color: (data.fund_flow.main_net ?? 0) >= 0 ? '#dc2626' : '#16a34a' }}>
                      {numText(data.fund_flow.main_net)}
                    </div>
                  </div>
                  {data.fund_flow.main_net_pct != null && (
                    <div style={kvCell}><div style={{ fontSize: 10, color: '#64748b' }}>净占比</div><div style={{ fontSize: 12, fontWeight: 700, fontFamily: 'monospace' }}>{pctText(data.fund_flow.main_net_pct)}</div></div>
                  )}
                  {data.fund_flow.huge_order_net != null && (
                    <div style={kvCell}><div style={{ fontSize: 10, color: '#64748b' }}>超大单</div><div style={{ fontSize: 12, fontWeight: 700, fontFamily: 'monospace', color: data.fund_flow.huge_order_net >= 0 ? '#dc2626' : '#16a34a' }}>{numText(data.fund_flow.huge_order_net)}</div></div>
                  )}
                  {data.fund_flow.big_order_net != null && (
                    <div style={kvCell}><div style={{ fontSize: 10, color: '#64748b' }}>大单</div><div style={{ fontSize: 12, fontWeight: 700, fontFamily: 'monospace', color: data.fund_flow.big_order_net >= 0 ? '#dc2626' : '#16a34a' }}>{numText(data.fund_flow.big_order_net)}</div></div>
                  )}
                  {data.fund_flow.consecutive_days != null && data.fund_flow.consecutive_days > 0 && (
                    <div style={kvCell}>
                      <div style={{ fontSize: 10, color: '#64748b' }}>连续{data.fund_flow.trend === 'inflow' ? '流入' : '流出'}</div>
                      <div style={{ fontSize: 12, fontWeight: 700, fontFamily: 'monospace', color: data.fund_flow.trend === 'inflow' ? '#dc2626' : '#16a34a' }}>{data.fund_flow.consecutive_days}日</div>
                    </div>
                  )}
                  {data.fund_flow.turnover_rate != null && (
                    <div style={kvCell}>
                      <div style={{ fontSize: 10, color: '#64748b' }}>换手率</div>
                      <div style={{ fontSize: 12, fontWeight: 700, fontFamily: 'monospace', color: data.fund_flow.turnover_rate >= 8 ? '#dc2626' : data.fund_flow.turnover_rate >= 3 ? '#ea580c' : '#1e293b' }}>{data.fund_flow.turnover_rate.toFixed(2)}%</div>
                    </div>
                  )}
                  {data.fund_flow.avg_turnover_5d != null && (
                    <div style={kvCell}>
                      <div style={{ fontSize: 10, color: '#64748b' }}>5日均换手</div>
                      <div style={{ fontSize: 12, fontWeight: 700, fontFamily: 'monospace', color: data.fund_flow.avg_turnover_5d >= 8 ? '#dc2626' : data.fund_flow.avg_turnover_5d >= 3 ? '#ea580c' : '#1e293b' }}>{data.fund_flow.avg_turnover_5d.toFixed(2)}%</div>
                    </div>
                  )}
                  {data.fund_flow.total_5d_main_net != null && (
                    <div style={kvCell}><div style={{ fontSize: 10, color: '#64748b' }}>5日合计</div><div style={{ fontSize: 12, fontWeight: 700, fontFamily: 'monospace', color: data.fund_flow.total_5d_main_net >= 0 ? '#dc2626' : '#16a34a' }}>{numText(data.fund_flow.total_5d_main_net)}</div></div>
                  )}
                </div>
                {data.fund_flow.interpretation && (
                  <div style={interpStyle}>{data.fund_flow.interpretation}</div>
                )}
              </div>
            )}

            {/* ══ 量价情绪 ══ */}
            {data.volume_price && (
              <div style={cardStyle}>
                <div style={cardTitleStyle}><Activity size={13} color="#2563eb" /> 量价情绪</div>
                <div style={kvStyle}>
                  {data.volume_price.close != null && (
                    <div style={kvCell}><div style={{ fontSize: 10, color: '#64748b' }}>最新价</div><div style={{ fontSize: 12, fontWeight: 700, fontFamily: 'monospace' }}>{numText(data.volume_price.close)}</div></div>
                  )}
                  {data.volume_price.change_pct != null && (
                    <div style={kvCell}>
                      <div style={{ fontSize: 10, color: '#64748b' }}>涨跌幅</div>
                      <div style={{ fontSize: 12, fontWeight: 700, fontFamily: 'monospace', color: data.volume_price.change_pct >= 0 ? '#dc2626' : '#16a34a' }}>{pctText(data.volume_price.change_pct)}</div>
                    </div>
                  )}
                  {data.volume_price.volume_ratio != null && (
                    <div style={kvCell}>
                      <div style={{ fontSize: 10, color: '#64748b' }}>量比</div>
                      <div style={{ fontSize: 12, fontWeight: 700, fontFamily: 'monospace', color: data.volume_price.volume_ratio >= 1.5 ? '#dc2626' : data.volume_price.volume_ratio < 0.7 ? '#64748b' : '#1e293b' }}>{data.volume_price.volume_ratio.toFixed(2)}</div>
                    </div>
                  )}
                  {data.volume_price.change_5d_pct != null && (
                    <div style={kvCell}><div style={{ fontSize: 10, color: '#64748b' }}>5日涨幅</div><div style={{ fontSize: 12, fontWeight: 700, fontFamily: 'monospace', color: data.volume_price.change_5d_pct >= 0 ? '#dc2626' : '#16a34a' }}>{pctText(data.volume_price.change_5d_pct)}</div></div>
                  )}
                  {data.volume_price.consecutive_up != null && data.volume_price.consecutive_up > 0 && (
                    <div style={kvCell}><div style={{ fontSize: 10, color: '#64748b' }}>连涨</div><div style={{ fontSize: 12, fontWeight: 700, fontFamily: 'monospace', color: '#dc2626' }}>{data.volume_price.consecutive_up}日</div></div>
                  )}
                  {data.volume_price.consecutive_down != null && data.volume_price.consecutive_down > 0 && (
                    <div style={kvCell}><div style={{ fontSize: 10, color: '#64748b' }}>连跌</div><div style={{ fontSize: 12, fontWeight: 700, fontFamily: 'monospace', color: '#16a34a' }}>{data.volume_price.consecutive_down}日</div></div>
                  )}
                  {data.volume_price.limit_up_count != null && data.volume_price.limit_up_count > 0 && (
                    <div style={kvCell}><div style={{ fontSize: 10, color: '#64748b' }}>近期涨停</div><div style={{ fontSize: 12, fontWeight: 700, fontFamily: 'monospace', color: '#dc2626' }}>{data.volume_price.limit_up_count}次</div></div>
                  )}
                  {data.volume_price.limit_down_count != null && data.volume_price.limit_down_count > 0 && (
                    <div style={kvCell}><div style={{ fontSize: 10, color: '#64748b' }}>近期跌停</div><div style={{ fontSize: 12, fontWeight: 700, fontFamily: 'monospace', color: '#16a34a' }}>{data.volume_price.limit_down_count}次</div></div>
                  )}
                </div>
                {data.volume_price.interpretation && (
                  <div style={interpStyle}>{data.volume_price.interpretation}</div>
                )}
              </div>
            )}

            {/* ══ 龙虎榜情绪 ══ */}
            {data.dragon_tiger && (
              <div style={cardStyle}>
                <div style={cardTitleStyle}><Flame size={13} color="#ea580c" /> 龙虎榜情绪</div>
                {data.dragon_tiger.listed ? (
                  <>
                    <div style={kvStyle}>
                      <div style={kvCell}><div style={{ fontSize: 10, color: '#64748b' }}>上榜次数</div><div style={{ fontSize: 12, fontWeight: 700, fontFamily: 'monospace' }}>{data.dragon_tiger.recent_count ?? 0}</div></div>
                      {data.dragon_tiger.net_buy != null && (
                        <div style={kvCell}>
                          <div style={{ fontSize: 10, color: '#64748b' }}>净买入</div>
                          <div style={{ fontSize: 12, fontWeight: 700, fontFamily: 'monospace', color: data.dragon_tiger.net_buy >= 0 ? '#dc2626' : '#16a34a' }}>{numText(data.dragon_tiger.net_buy)}</div>
                        </div>
                      )}
                      {data.dragon_tiger.buy_amount != null && (
                        <div style={kvCell}>
                          <div style={{ fontSize: 10, color: '#64748b' }}>买入额</div>
                          <div style={{ fontSize: 12, fontWeight: 700, fontFamily: 'monospace', color: '#dc2626' }}>{numText(data.dragon_tiger.buy_amount)}</div>
                        </div>
                      )}
                      {data.dragon_tiger.sell_amount != null && (
                        <div style={kvCell}>
                          <div style={{ fontSize: 10, color: '#64748b' }}>卖出额</div>
                          <div style={{ fontSize: 12, fontWeight: 700, fontFamily: 'monospace', color: '#16a34a' }}>{numText(data.dragon_tiger.sell_amount)}</div>
                        </div>
                      )}
                      {data.dragon_tiger.latest_date && (
                        <div style={kvCell}>
                          <div style={{ fontSize: 10, color: '#64748b' }}>最近上榜</div>
                          <div style={{ fontSize: 12, fontWeight: 700, fontFamily: 'monospace' }}>{data.dragon_tiger.latest_date}</div>
                        </div>
                      )}
                    </div>
                    {data.dragon_tiger.reason && (
                      <div style={{ fontSize: 11, color: '#64748b', marginTop: 4 }}>上榜原因：{data.dragon_tiger.reason}</div>
                    )}
                    {data.dragon_tiger.recent && data.dragon_tiger.recent.length > 0 && (
                      <details style={{ marginTop: 6 }}>
                        <summary style={{ fontSize: 11, color: '#2563eb', cursor: 'pointer', fontWeight: 600 }}>上榜明细 ({data.dragon_tiger.recent.length})</summary>
                        <div style={{ marginTop: 4 }}>
                          <AnalysisDataView data={data.dragon_tiger.recent} />
                        </div>
                      </details>
                    )}
                  </>
                ) : (
                  <div style={{ fontSize: 12, color: '#94a3b8' }}>近30日未上榜</div>
                )}
                {data.dragon_tiger.interpretation && (
                  <div style={interpStyle}>{data.dragon_tiger.interpretation}</div>
                )}
              </div>
            )}

            {/* ══ 新闻舆情情绪 ══ */}
            {data.news_sentiment && data.news_sentiment.total != null && data.news_sentiment.total > 0 && (
              <div style={cardStyle}>
                <div style={cardTitleStyle}><Newspaper size={13} color="#2563eb" /> 新闻舆情情绪</div>
                <div style={kvStyle}>
                  <div style={kvCell}><div style={{ fontSize: 10, color: '#64748b' }}>新闻总数</div><div style={{ fontSize: 12, fontWeight: 700, fontFamily: 'monospace' }}>{data.news_sentiment.total}</div></div>
                  <div style={kvCell}><div style={{ fontSize: 10, color: '#16a34a' }}>正面</div><div style={{ fontSize: 12, fontWeight: 700, fontFamily: 'monospace', color: '#16a34a' }}>{data.news_sentiment.positive ?? 0}</div></div>
                  <div style={kvCell}><div style={{ fontSize: 10, color: '#dc2626' }}>负面</div><div style={{ fontSize: 12, fontWeight: 700, fontFamily: 'monospace', color: '#dc2626' }}>{data.news_sentiment.negative ?? 0}</div></div>
                  <div style={kvCell}><div style={{ fontSize: 10, color: '#64748b' }}>中性</div><div style={{ fontSize: 12, fontWeight: 700, fontFamily: 'monospace' }}>{data.news_sentiment.neutral ?? 0}</div></div>
                  {data.news_sentiment.score != null && (
                    <div style={kvCell}>
                      <div style={{ fontSize: 10, color: '#64748b' }}>情绪分</div>
                      <div style={{ fontSize: 12, fontWeight: 700, fontFamily: 'monospace', color: data.news_sentiment.score > 0 ? '#16a34a' : data.news_sentiment.score < 0 ? '#dc2626' : '#64748b' }}>
                        {data.news_sentiment.score > 0 ? '+' : ''}{data.news_sentiment.score.toFixed(2)}
                      </div>
                    </div>
                  )}
                </div>
                {/* 舆情分布：带图例与数值的堆叠比例条（正面=绿/中性=灰/负面=红） */}
                {(() => {
                  const total = data.news_sentiment.total || 1
                  const pos = data.news_sentiment.positive ?? 0
                  const neg = data.news_sentiment.negative ?? 0
                  const neu = data.news_sentiment.neutral ?? 0
                  const posPct = (pos / total) * 100
                  const negPct = (neg / total) * 100
                  const neuPct = (neu / total) * 100
                  const legendItem = (color: string, label: string, count: number, pct: number) => (
                    <div style={{ display: 'flex', alignItems: 'center', gap: 4 }}>
                      <span style={{ width: 8, height: 8, borderRadius: 2, background: color, flexShrink: 0 }} />
                      <span style={{ fontSize: 11, color: '#475569' }}>{label}</span>
                      <span style={{ fontSize: 11, fontWeight: 700, fontFamily: 'monospace', color: '#1e293b' }}>{count}</span>
                      <span style={{ fontSize: 10, color: '#94a3b8' }}>{pct.toFixed(0)}%</span>
                    </div>
                  )
                  return (
                    <div style={{ marginTop: 8 }}>
                      <div style={{ fontSize: 11, fontWeight: 600, color: '#64748b', marginBottom: 4 }}>舆情分布</div>
                      {/* 堆叠比例条：底色 #f1f5f9 避免 0% 时出现空白；仅渲染 >0% 的段 */}
                      <div style={{ display: 'flex', height: 8, borderRadius: 4, overflow: 'hidden', background: '#f1f5f9' }}>
                        {posPct > 0 && <div style={{ width: `${posPct}%`, background: '#16a34a' }} title={`正面 ${pos} (${posPct.toFixed(0)}%)`} />}
                        {neuPct > 0 && <div style={{ width: `${neuPct}%`, background: '#cbd5e1' }} title={`中性 ${neu} (${neuPct.toFixed(0)}%)`} />}
                        {negPct > 0 && <div style={{ width: `${negPct}%`, background: '#dc2626' }} title={`负面 ${neg} (${negPct.toFixed(0)}%)`} />}
                      </div>
                      {/* 图例 + 数值 + 占比 */}
                      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 12, marginTop: 5 }}>
                        {legendItem('#16a34a', '正面', pos, posPct)}
                        {legendItem('#cbd5e1', '中性', neu, neuPct)}
                        {legendItem('#dc2626', '负面', neg, negPct)}
                      </div>
                    </div>
                  )
                })()}
                {/* 热词：按情绪倾向分组（正面/负面），颜色与比例条语义一致 */}
                {data.news_sentiment.hot_keywords && data.news_sentiment.hot_keywords.length > 0 && (
                  (() => {
                    const kws = data.news_sentiment.hot_keywords!
                    const posKws = kws.filter((k) => k.sentiment === 'positive')
                    const negKws = kws.filter((k) => k.sentiment === 'negative')
                    const renderKwGroup = (title: string, color: string, items: typeof kws) => (
                      <div style={{ flex: 1, minWidth: 120 }}>
                        <div style={{ fontSize: 10, fontWeight: 600, color: '#64748b', marginBottom: 4, display: 'flex', alignItems: 'center', gap: 3 }}>
                          <span style={{ width: 6, height: 6, borderRadius: 2, background: color }} />
                          {title} ({items.length})
                        </div>
                        <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap' }}>
                          {items.length === 0 ? (
                            <span style={{ fontSize: 10, color: '#cbd5e1', fontStyle: 'italic' }}>暂无</span>
                          ) : items.map((kw) => (
                            <span key={kw.keyword} style={{ fontSize: 11, padding: '2px 7px', borderRadius: 4, background: `${color}14`, color: color, fontWeight: 600, border: `1px solid ${color}30` }}>
                              {kw.keyword} {kw.count}次
                            </span>
                          ))}
                        </div>
                      </div>
                    )
                    return (
                      <div style={{ marginTop: 8 }}>
                        <div style={{ fontSize: 11, fontWeight: 600, color: '#64748b', marginBottom: 4 }}>热词分布</div>
                        <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap' }}>
                          {renderKwGroup('正面热词', '#16a34a', posKws)}
                          {renderKwGroup('负面热词', '#dc2626', negKws)}
                        </div>
                      </div>
                    )
                  })()
                )}
                {/* 近期新闻 */}
                {data.news_sentiment.recent && data.news_sentiment.recent.length > 0 && (
                  <details style={{ marginTop: 6 }}>
                    <summary style={{ fontSize: 11, color: '#2563eb', cursor: 'pointer', fontWeight: 600 }}>近期新闻 ({data.news_sentiment.recent.length})</summary>
                    <div style={{ marginTop: 4 }}>
                      <AnalysisDataView data={data.news_sentiment.recent} />
                    </div>
                  </details>
                )}
                {data.news_sentiment.interpretation && (
                  <div style={interpStyle}>{data.news_sentiment.interpretation}</div>
                )}
              </div>
            )}

            {/* ══ 风险提示 ══ */}
            {data.risks && data.risks.length > 0 && (
              <div style={{ ...cardStyle, borderColor: '#fed7aa', background: '#fff7ed' }}>
                <div style={{ ...cardTitleStyle, color: '#c2410c', borderBottomColor: '#fed7aa' }}><AlertTriangle size={13} color="#ea580c" /> 风险与数据缺失</div>
                {data.risks.map((r, i) => <div key={i} style={{ fontSize: 11, color: '#9a3412', padding: '1px 0' }}>• {r}</div>)}
              </div>
            )}

            {/* 更新时间 + 免责 */}
            <div style={{ marginTop: 8, fontSize: 10, color: '#94a3b8', lineHeight: 1.5 }}>
              {data.generated_at && <div>生成于 {data.generated_at}</div>}
              <div>本情绪简报由多源数据启发式聚合生成，评分与标签仅供参考，不构成投资建议，市场有风险。</div>
            </div>
          </>
        ) : (
          <div style={hintStyle}><span>点击「刷新」加载情绪分析简报</span></div>
        )}
      </div>
    </div>
  )
}
