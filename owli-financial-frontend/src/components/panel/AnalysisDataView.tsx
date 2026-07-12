/**
 * 分析数据自适应渲染器
 *
 * 后端 fundamental/macro/research 工具的 `data` 形状随 section 变化（data: Any），
 * 本组件按运行时结构自适应渲染，无需为每个 section 手写视图：
 * - 对象数组          → 表格（列取所有行键的并集，保序）
 * - 含 series/rows/reports/peers 等数组字段的对象 → 摘要 kv + 内嵌表格
 * - 普通对象          → 键值网格
 * - 基本类型 / 空     → 文本
 *
 * 面向金融数据做了轻量增强：数字右对齐、千分位、涨跌色（涨红跌绿）、字段名中文化。
 */
import { useMemo, useState } from 'react'
import { labelFor, prettyDateHeader } from '@/lib/fieldLabels'

// ── 值格式化 ──
function isNumericLike(v: unknown): v is number {
  if (typeof v === 'number') return Number.isFinite(v)
  return false
}

function fmtNum(v: number): string {
  const abs = Math.abs(v)
  if (abs >= 1e8) return `${(v / 1e8).toFixed(2)}亿`
  if (abs >= 1e4) return `${(v / 1e4).toFixed(2)}万`
  if (Number.isInteger(v)) return v.toLocaleString('en-US')
  return v.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 4 })
}

// 字段名暗示涨跌 → 上色（涨红跌绿，A股习惯）
const CHANGE_HINT = /(涨跌|change|pct|chg|涨幅|收益|盈亏|净流入|净额|ratio)/i

function cellText(v: unknown): string {
  if (v == null || v === '') return '—'
  if (isNumericLike(v)) return fmtNum(v)
  if (typeof v === 'boolean') return v ? '是' : '否'
  if (typeof v === 'object') {
    try { return JSON.stringify(v) } catch { return String(v) }
  }
  return String(v)
}

function changeColor(key: string, v: unknown): string | undefined {
  if (!isNumericLike(v) || !CHANGE_HINT.test(key)) return undefined
  if (v > 0) return '#dc2626'
  if (v < 0) return '#16a34a'
  return undefined
}

// ── 表格：对象数组 ──
function DataTable({ rows }: { rows: Array<Record<string, unknown>> }) {
  const [expanded, setExpanded] = useState(false)
  const cols = useMemo(() => {
    const seen: string[] = []
    for (const r of rows) {
      for (const k of Object.keys(r || {})) if (!seen.includes(k)) seen.push(k)
    }
    return seen
  }, [rows])

  const MAX = 30
  const shown = expanded ? rows : rows.slice(0, MAX)

  if (cols.length === 0) return <div style={emptyStyle}>无字段</div>

  return (
    <div style={{ overflowX: 'auto' }}>
      <table style={{ borderCollapse: 'separate', borderSpacing: 0, width: '100%', fontSize: 12, border: '1px solid #e2e8f0', borderRadius: 8, overflow: 'hidden' }}>
        <thead>
          <tr>
            {cols.map((c) => (
              <th key={c} style={thStyle}>{labelFor(prettyDateHeader(c))}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {shown.map((r, i) => (
            <tr key={i} style={{ background: i % 2 ? '#f8fafc' : '#ffffff' }}>
              {cols.map((c) => {
                const v = r[c]
                const numeric = isNumericLike(v)
                return (
                  <td key={c} style={{ ...tdStyle, textAlign: numeric ? 'right' : 'left', fontFamily: numeric ? 'monospace' : 'inherit', color: changeColor(c, v) || '#334155' }}>
                    {cellText(v)}
                  </td>
                )
              })}
            </tr>
          ))}
        </tbody>
      </table>
      {rows.length > MAX && (
        <button onClick={() => setExpanded((e) => !e)} style={moreBtnStyle}>
          {expanded ? '收起' : `展开全部 ${rows.length} 行`}
        </button>
      )}
    </div>
  )
}

// ── 键值网格：普通对象 ──
function KeyValueGrid({ obj }: { obj: Record<string, unknown> }) {
  const entries = Object.entries(obj).filter(([, v]) => typeof v !== 'object' || v == null)
  if (entries.length === 0) return null
  return (
    <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(140px, 1fr))', gap: 6 }}>
      {entries.map(([k, v]) => (
        <div key={k} style={kvCellStyle}>
          <div style={{ fontSize: 11, color: '#64748b', fontWeight: 600, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }} title={labelFor(k)}>{labelFor(k)}</div>
          <div style={{ fontSize: 13, fontWeight: 700, color: changeColor(k, v) || '#1e293b', fontFamily: isNumericLike(v) ? 'monospace' : 'inherit' }}>{cellText(v)}</div>
        </div>
      ))}
    </div>
  )
}

function isRecordArray(v: unknown): v is Array<Record<string, unknown>> {
  return Array.isArray(v) && v.length > 0 && typeof v[0] === 'object' && v[0] != null && !Array.isArray(v[0])
}

const emptyStyle: React.CSSProperties = { fontSize: 12, color: '#94a3b8', padding: '12px 0' }
const thStyle: React.CSSProperties = { position: 'sticky', top: 0, background: '#f1f5f9', color: '#334155', fontWeight: 700, textAlign: 'left', padding: '7px 10px', borderBottom: '1px solid #e2e8f0', whiteSpace: 'nowrap', letterSpacing: '0.02em' }
const tdStyle: React.CSSProperties = { padding: '6px 10px', borderBottom: '1px solid #f1f5f9', whiteSpace: 'nowrap' }
const kvCellStyle: React.CSSProperties = { background: '#f8fafc', border: '1px solid #e2e8f0', borderRadius: 8, padding: '7px 10px', minWidth: 0 }
const moreBtnStyle: React.CSSProperties = { marginTop: 8, fontSize: 11, color: '#2563eb', background: '#eff6ff', border: '1px solid #dbeafe', borderRadius: 6, padding: '4px 10px', cursor: 'pointer', fontWeight: 600 }

/** 递归渲染任意 JSON-safe 数据 */
export function AnalysisDataView({ data }: { data: unknown }) {
  if (data == null) return <div style={emptyStyle}>暂无数据</div>

  // 对象数组 → 表格
  if (isRecordArray(data)) return <DataTable rows={data} />

  // 基本类型数组 → 逗号拼接
  if (Array.isArray(data)) {
    if (data.length === 0) return <div style={emptyStyle}>暂无数据</div>
    return <div style={{ fontSize: 12, color: '#334155' }}>{data.map((x) => cellText(x)).join('、')}</div>
  }

  // 对象：先渲染标量字段为 kv，再逐个渲染嵌套数组/对象字段
  if (typeof data === 'object') {
    const obj = data as Record<string, unknown>
    const scalarKeys = Object.keys(obj).filter((k) => typeof obj[k] !== 'object' || obj[k] == null)
    const nestedKeys = Object.keys(obj).filter((k) => typeof obj[k] === 'object' && obj[k] != null)
    return (
      <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
        {scalarKeys.length > 0 && <KeyValueGrid obj={obj} />}
        {nestedKeys.map((k) => (
          <div key={k}>
            <div style={{ fontSize: 12, fontWeight: 700, color: '#334155', margin: '2px 0 6px', paddingLeft: 8, borderLeft: '3px solid #2563eb' }}>{labelFor(k)}</div>
            {isRecordArray(obj[k])
              ? <DataTable rows={obj[k] as Array<Record<string, unknown>>} />
              : <AnalysisDataView data={obj[k]} />}
          </div>
        ))}
      </div>
    )
  }

  // 基本类型
  return <div style={{ fontSize: 13, color: '#334155' }}>{cellText(data)}</div>
}
