/**
 * 分析面板（基本面 / 宏观 / 研报）
 *
 * 三个面板共用同一套「section 选项卡 + 自适应数据视图」骨架，仅 section 配置不同。
 * - 基本面 / 研报：以个股为主体，symbol 取自行情面板 activeKey（裸代码）。
 * - 宏观：无个股主体；宏观指标带 indicator 子选择器。
 *
 * 数据经 analysisStore 统一管理：点击选项卡即按需 REST 拉取；Agent 调用同类工具时
 * 经事件通道写入同一 store，实现「对话分析即时上屏」。
 */
import { useEffect, useState } from 'react'
import { RefreshCw, AlertCircle } from 'lucide-react'
import { useMarketStore } from '@/stores/marketStore'
import { useAnalysisStore, type AnalysisGroup, type SectionEntry } from '@/stores/analysisStore'
import { AnalysisDataView } from './AnalysisDataView'

interface SectionDef {
  tool: string
  label: string
  section: string          // 后端 emit 的 section 名（用作 store 读取键）
  needsIndicator?: boolean  // 宏观指标专用：需要 indicator 子选择器
}

const MACRO_INDICATORS = ['cpi', 'ppi', 'pmi', 'm2', 'gdp', 'lpr', 'shibor', 'margin']

const FUNDAMENTAL_SECTIONS: SectionDef[] = [
  { tool: 'get_financial_indicators', label: '财务指标', section: 'financial_indicators' },
  { tool: 'get_financials', label: '财务报表', section: 'financials' },
  { tool: 'get_valuation', label: '估值', section: 'valuation' },
  { tool: 'get_earnings_forecast', label: '盈利预测', section: 'earnings_forecast' },
  { tool: 'get_shareholders', label: '股东', section: 'shareholders' },
  { tool: 'get_dividends', label: '分红', section: 'dividends' },
  { tool: 'compare_peers', label: '同业对比', section: 'peers' },
]

const MACRO_SECTIONS: SectionDef[] = [
  { tool: 'get_market_overview', label: '市场概览', section: 'market_overview' },
  { tool: 'get_macro_indicator', label: '宏观指标', section: 'macro_indicator', needsIndicator: true },
  { tool: 'get_industry_data', label: '行业排行', section: 'industry_rank' },
  { tool: 'get_sector_flow', label: '板块资金', section: 'sector_flow' },
  { tool: 'get_economic_calendar', label: '财经日历', section: 'economic_calendar' },
  { tool: 'get_macro_news', label: '宏观新闻', section: 'macro_news' },
  { tool: 'get_industry_news', label: '行业新闻', section: 'industry_news' },
]

const RESEARCH_SECTIONS: SectionDef[] = [
  { tool: 'get_research_reports', label: '研报', section: 'research_reports' },
  { tool: 'get_analyst_consensus', label: '一致预期', section: 'analyst_consensus' },
  { tool: 'get_announcements', label: '公告', section: 'announcements' },
  { tool: 'get_company_news', label: '新闻', section: 'company_news' },
  { tool: 'get_stock_news', label: '个股新闻', section: 'stock_news' },
  { tool: 'get_dragon_tiger', label: '龙虎榜', section: 'dragon_tiger' },
]

// 把后端/网络原始错误归一化为友好中文提示
function friendlyError(raw: string): { title: string; hint: string } {
  const msg = (raw || '').toLowerCase()
  if (/timeout|超时/.test(msg)) {
    return { title: '数据源响应超时', hint: '行情数据接口暂时拥堵，请稍后点击「刷新」重试。' }
  }
  if (/connection|aborted|remotedisconnect|连接|network|failed to fetch|http 5/.test(msg)) {
    return { title: '数据源连接失败', hint: '东方财富等行情接口暂时不可用（可能被限流或网络波动），请稍后重试。' }
  }
  if (/未找到|no data|无数据|empty/.test(msg)) {
    return { title: '暂无数据', hint: '该标的/指标暂无可用数据，可更换标的或稍后再试。' }
  }
  if (/akshare/.test(msg)) {
    return { title: '数据源暂不可用', hint: '底层数据接口调用失败，请稍后重试或改用对话检索。' }
  }
  return { title: '数据获取失败', hint: raw || '未知错误，请稍后重试。' }
}

function useActiveSymbol(): string | null {
  const activeKey = useMarketStore((s) => s.activeKey)
  if (!activeKey) return null
  return activeKey.split(':')[0] || null
}

interface AnalysisPanelProps {
  group: AnalysisGroup
  sections: SectionDef[]
  needsSymbol: boolean
}

function AnalysisPanel({ group, sections, needsSymbol }: AnalysisPanelProps) {
  const symbol = useActiveSymbol()
  const [active, setActive] = useState(sections[0].tool)
  const [indicator, setIndicator] = useState('cpi')

  const fetchSection = useAnalysisStore((s) => s.fetchSection)
  const def = sections.find((x) => x.tool === active) || sections[0]

  // 宏观指标按 indicator 分槽：切换 CPI ↔ PPI 各自独立缓存、独立 loading/error
  const loadKey = group === 'macro' && def.needsIndicator
    ? `${group}:${active}:${indicator}`
    : `${group}:${active}`
  const loading = useAnalysisStore((s) => s.loading[loadKey])
  const error = useAnalysisStore((s) => s.error[loadKey])

  // 读取当前 section 数据
  const entry = useAnalysisStore((s): SectionEntry | undefined => {
    if (group === 'macro') {
      const sectionKey = def.needsIndicator ? `${def.section}:${indicator}` : def.section
      return s.macro[sectionKey]
    }
    const bucket = group === 'fundamental' ? s.fundamental : s.research
    const key = (symbol || '').toUpperCase()
    return key ? bucket[key]?.[def.section] : undefined
  })

  const doFetch = (force = false) => {
    if (needsSymbol && !symbol) return
    if (!force && entry) return
    const args: Record<string, string> = {}
    if (needsSymbol && symbol) args.symbol = symbol
    if (def.needsIndicator) args.indicator = indicator
    fetchSection(group, def.tool, args)
  }

  // 切换 section / 标的 / 指标 时按需拉取
  useEffect(() => {
    doFetch(false)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active, symbol, indicator])

  if (needsSymbol && !symbol) {
    return (
      <div style={hintStyle}>
        <AlertCircle size={28} color="#cbd5e1" />
        <span>请先在「行情」面板选择标的</span>
      </div>
    )
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', height: '100%', background: '#ffffff', color: '#1e293b', overflow: 'hidden' }}>
      {/* section 选项卡 */}
      <div style={{ display: 'flex', gap: 3, padding: '8px 12px', flexWrap: 'wrap', borderBottom: '1px solid #e2e8f0', background: '#f8fafc', flexShrink: 0 }}>
        {sections.map((s) => (
          <button
            key={s.tool}
            onClick={() => setActive(s.tool)}
            style={{
              padding: '4px 10px', fontSize: 12, fontWeight: 600, borderRadius: 5, cursor: 'pointer',
              border: `1px solid ${active === s.tool ? '#2563eb' : '#e2e8f0'}`,
              background: active === s.tool ? '#eff6ff' : '#ffffff',
              color: active === s.tool ? '#2563eb' : '#64748b',
            }}
          >{s.label}</button>
        ))}
      </div>

      {/* 工具栏：标的/指标 + 刷新 */}
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '6px 12px', borderBottom: '1px solid #e2e8f0', flexShrink: 0 }}>
        {needsSymbol && symbol && (
          <span style={{ fontSize: 13, fontWeight: 700, fontFamily: 'monospace', color: '#1e293b' }}>{symbol}</span>
        )}
        {def.needsIndicator && (
          <select
            value={indicator}
            onChange={(e) => setIndicator(e.target.value)}
            style={{ appearance: 'none', background: '#ffffff', color: '#1e293b', border: '1px solid #cbd5e1', borderRadius: 5, padding: '3px 20px 3px 8px', fontSize: 12, cursor: 'pointer', outline: 'none', textTransform: 'uppercase' }}
          >
            {MACRO_INDICATORS.map((k) => <option key={k} value={k}>{k.toUpperCase()}</option>)}
          </select>
        )}
        <span style={{ fontSize: 12, color: '#94a3b8', marginLeft: needsSymbol || def.needsIndicator ? 0 : 'auto' }}>{def.label}</span>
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
      <div style={{ flex: 1, minHeight: 0, overflowY: 'auto', padding: '12px', background: '#ffffff' }}>
        {loading && !entry ? (
          <div style={hintStyle}><RefreshCw size={22} color="#cbd5e1" style={{ animation: 'spin 1s linear infinite' }} /><span>加载中…</span></div>
        ) : error ? (
          <div style={{ ...hintStyle, gap: 10 }}>
            <AlertCircle size={30} color="#fca5a5" />
            <span style={{ fontSize: 14, fontWeight: 700, color: '#dc2626' }}>{friendlyError(error).title}</span>
            <span style={{ fontSize: 12, color: '#94a3b8', maxWidth: 320, textAlign: 'center', lineHeight: 1.6 }}>{friendlyError(error).hint}</span>
            <button
              onClick={() => doFetch(true)}
              style={{ marginTop: 4, display: 'flex', alignItems: 'center', gap: 5, padding: '5px 14px', fontSize: 12, fontWeight: 600, background: '#eff6ff', border: '1px solid #dbeafe', borderRadius: 6, color: '#2563eb', cursor: 'pointer' }}
            >
              <RefreshCw size={13} /> 重新加载
            </button>
          </div>
        ) : entry ? (
          <>
            <AnalysisDataView data={entry.data} />
            <div style={{ marginTop: 10, fontSize: 11, color: '#94a3b8' }}>
              更新于 {new Date(entry.updatedAt).toLocaleTimeString('zh-CN', { hour12: false })}
            </div>
          </>
        ) : (
          <div style={hintStyle}><span>点击「刷新」加载数据</span></div>
        )}
      </div>
    </div>
  )
}

const hintStyle: React.CSSProperties = {
  display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center',
  gap: 8, height: '100%', minHeight: 120, color: '#94a3b8', fontSize: 13,
}

export function FundamentalPanel() {
  return <AnalysisPanel group="fundamental" sections={FUNDAMENTAL_SECTIONS} needsSymbol />
}

export function MacroPanel() {
  return <AnalysisPanel group="macro" sections={MACRO_SECTIONS} needsSymbol={false} />
}

export function ResearchPanel() {
  return <AnalysisPanel group="research" sections={RESEARCH_SECTIONS} needsSymbol />
}
