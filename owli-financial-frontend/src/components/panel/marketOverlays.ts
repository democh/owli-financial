/**
 * 自定义 klinecharts overlay 注册（v9.8.x）
 *
 * klinecharts v9 内置 overlay 不含 rect / circle 区域类，也没有交易计划、
 * 斐波那契扩展、度量框等专业工具。这里用 registerOverlay 注册项目自有专业
 * overlay，供 MarketViewPanel 通过 createOverlay({ name }) 使用：
 *
 * - rectZone      : 矩形区域/价格区间（支撑压力区、供需区、订单块、FVG、箱体）
 * - positionTool  : 多空持仓/交易计划（entry→target 绿色盈利区、entry→stop 红色风险区 + R:R）
 * - fibExtension  : 斐波那契扩展（1.272/1.618/2.618 目标位测算）
 * - measureBox    : 度量框（幅度% · K 线数 · 高低价差）
 *
 * 约定：业务参数（label / 颜色 / 价位 / 文案）通过 createOverlay 的 extendData
 * 传入，overlay 图形回调只负责把它们画出来，保持渲染逻辑简单稳定。
 */
import { registerOverlay } from 'klinecharts'

let _registered = false

// 颜色兑底（与 CHART_STYLES 配色统一）
const C_UP = '#16a34a'
const C_DOWN = '#dc2626'
const C_NEUTRAL = '#d97706'

interface Coord { x: number; y: number }

function rectCoords(a: Coord, b: Coord): Coord[] {
  const x0 = Math.min(a.x, b.x)
  const x1 = Math.max(a.x, b.x)
  const y0 = Math.min(a.y, b.y)
  const y1 = Math.max(a.y, b.y)
  return [
    { x: x0, y: y0 },
    { x: x1, y: y0 },
    { x: x1, y: y1 },
    { x: x0, y: y1 },
  ]
}

function textFigure(x: number, y: number, text: string, color: string, opts?: { align?: string; baseline?: string; bg?: string; size?: number; padding?: number }) {
  // 统一白字 + 高不透明度深色底（bg 未指定时以 color 为底）
  // 始终向黑色 mix 确保与白字对比度足够（WCAG AA）
  // 自适应混合比例：亮度越高 mix 越多，最低 15%，最高 50%
  const src = opts?.bg || color
  const hex = src.startsWith('rgba') || src.startsWith('rgb')
    ? null
    : src.replace('#', '')
  let bgColor = src
  if (hex && hex.length === 6) {
    let r = parseInt(hex.substring(0, 2), 16)
    let g = parseInt(hex.substring(2, 4), 16)
    let b = parseInt(hex.substring(4, 6), 16)
    const lum = (0.299 * r + 0.587 * g + 0.114 * b) / 255
    const k = Math.min(0.5, Math.max(0.15, 0.35 * (lum + 0.15)))
    r = Math.round(r * (1 - k))
    g = Math.round(g * (1 - k))
    b = Math.round(b * (1 - k))
    bgColor = `rgba(${r},${g},${b},0.95)`
  }
  const size = opts?.size ?? 11
  const pad = opts?.padding ?? 3
  return {
    type: 'text',
    ignoreEvent: true,
    attrs: {
      x,
      y,
      text,
      align: opts?.align || 'left',
      baseline: opts?.baseline || 'top',
    },
    styles: {
      color: '#ffffff',
      size,
      weight: 'bold',
      family: 'system-ui, -apple-system, Helvetica Neue, Arial, sans-serif',
      backgroundColor: bgColor,
      borderColor: color,
      borderSize: 1,
      borderRadius: 3,
      paddingLeft: pad + 1,
      paddingRight: pad + 1,
      paddingTop: pad - 1,
      paddingBottom: pad - 1,
    },
  }
}

export function registerMarketOverlays(): void {
  if (_registered) return
  _registered = true

  // ── rectZone：矩形区域 ──────────────────────────────────────
  registerOverlay({
    name: 'rectZone',
    totalStep: 3,
    needDefaultPointFigure: true,
    needDefaultXAxisFigure: true,
    needDefaultYAxisFigure: true,
    createPointFigures: ({ coordinates, overlay }) => {
      if (coordinates.length < 2) return []
      const ext = (overlay.extendData || {}) as { label?: string; color?: string; fill?: string; dash?: boolean }
      const color = ext.color || C_NEUTRAL
      const fill = ext.fill || color + '40'
      const poly = rectCoords(coordinates[0], coordinates[1])
      const figures: unknown[] = [
        {
          type: 'polygon',
          attrs: { coordinates: poly },
          styles: {
            style: 'stroke_fill',
            color: fill,
            borderColor: color,
            borderSize: 2,
            borderStyle: ext.dash ? 'dashed' : 'solid',
          },
        },
      ]
      if (ext.label) {
        const top = Math.min(coordinates[0].y, coordinates[1].y)
        const left = Math.min(coordinates[0].x, coordinates[1].x)
        figures.push(textFigure(left + 3, top + 3, ext.label, color, { size: 11, padding: 3 }))
      }
      return figures as never
    },
  })

  // ── positionTool：多空持仓/交易计划 ─────────────────────────
  // points: [ {入场左}, {入场右} ]，价位与文案经 extendData 传入
  registerOverlay({
    name: 'positionTool',
    totalStep: 3,
    needDefaultPointFigure: false,
    needDefaultXAxisFigure: false,
    needDefaultYAxisFigure: true,
    createPointFigures: ({ coordinates, overlay, yAxis }) => {
      if (coordinates.length < 2 || !yAxis) return []
      const ext = (overlay.extendData || {}) as {
        entry?: number; stop?: number; target?: number
        rr?: number | null; direction?: string
        entryText?: string; stopText?: string; targetText?: string
      }
      if (ext.entry == null) return []
      const xL = Math.min(coordinates[0].x, coordinates[1].x)
      const xR = Math.max(coordinates[0].x, coordinates[1].x)
      const yEntry = yAxis.convertToPixel(ext.entry)
      const figures: unknown[] = []

      // 盈利区（entry → target）绿色
      if (ext.target != null) {
        const yTarget = yAxis.convertToPixel(ext.target)
        figures.push({
          type: 'polygon',
          ignoreEvent: true,
          attrs: {
            coordinates: [
              { x: xL, y: yEntry }, { x: xR, y: yEntry },
              { x: xR, y: yTarget }, { x: xL, y: yTarget },
            ],
          },
          styles: { style: 'fill', color: 'rgba(22,163,74,0.25)' },
        })
        figures.push({
          type: 'line', ignoreEvent: true,
          attrs: { coordinates: [{ x: xL, y: yTarget }, { x: xR, y: yTarget }] },
          styles: { color: C_UP, size: 1.5, style: 'dashed' },
        })
        if (ext.targetText) figures.push(textFigure(xR, yTarget, ext.targetText, C_UP, { align: 'right', baseline: 'bottom' }))
      }

      // 风险区（entry → stop）红色
      if (ext.stop != null) {
        const yStop = yAxis.convertToPixel(ext.stop)
        figures.push({
          type: 'polygon',
          ignoreEvent: true,
          attrs: {
            coordinates: [
              { x: xL, y: yEntry }, { x: xR, y: yEntry },
              { x: xR, y: yStop }, { x: xL, y: yStop },
            ],
          },
          styles: { style: 'fill', color: 'rgba(220,38,38,0.25)' },
        })
        figures.push({
          type: 'line', ignoreEvent: true,
          attrs: { coordinates: [{ x: xL, y: yStop }, { x: xR, y: yStop }] },
          styles: { color: C_DOWN, size: 1.5, style: 'dashed' },
        })
        if (ext.stopText) figures.push(textFigure(xR, yStop, ext.stopText, C_DOWN, { align: 'right', baseline: 'top' }))
      }

      // 入场线 + R:R 标签
      figures.push({
        type: 'line', ignoreEvent: true,
        attrs: { coordinates: [{ x: xL, y: yEntry }, { x: xR, y: yEntry }] },
        styles: { color: '#475569', size: 1.5, style: 'solid' },
      })
      const entryLabel = ext.entryText || `入场 ${ext.entry}`
      figures.push(textFigure(xL, yEntry, entryLabel, '#334155', { align: 'left', baseline: 'middle' }))
      if (ext.rr != null) {
        figures.push(textFigure(xL + 2, yEntry - 2, `R:R ${ext.rr}`, '#0ea5e9', { align: 'left', baseline: 'bottom' }))
      }
      return figures as never
    },
  })

  // ── fibExtension：斐波那契扩展 ──────────────────────────────
  // points: [ {起点/0}, {终点/1} ]；扩展档位在 1 之外投射目标位
  registerOverlay({
    name: 'fibExtension',
    totalStep: 3,
    needDefaultPointFigure: true,
    needDefaultXAxisFigure: false,
    needDefaultYAxisFigure: true,
    createPointFigures: ({ coordinates, overlay, yAxis }) => {
      if (coordinates.length < 2 || !yAxis) return []
      const ext = (overlay.extendData || {}) as { color?: string; p0?: number; p1?: number }
      const color = ext.color || '#9333ea'
      const p0 = ext.p0
      const p1 = ext.p1
      if (p0 == null || p1 == null) return []
      const diff = p1 - p0
      const xL = Math.min(coordinates[0].x, coordinates[1].x)
      const xR = Math.max(coordinates[0].x, coordinates[1].x)
      const ratios = [0, 0.382, 0.618, 1, 1.272, 1.618, 2.618]
      const figures: unknown[] = []
      for (const r of ratios) {
        const price = p0 + diff * r
        const y = yAxis.convertToPixel(price)
        figures.push({
          type: 'line', ignoreEvent: true,
          attrs: { coordinates: [{ x: xL, y }, { x: xR, y }] },
          styles: { color, size: 1.5, style: r === 1 || r === 0 ? 'solid' : 'dashed' },
        })
        figures.push(textFigure(xR, y, `${r} · ${price.toFixed(2)}`, color, { align: 'right', baseline: 'middle' }))
      }
      return figures as never
    },
  })

  // ── measureBox：度量框 ──────────────────────────────────────
  registerOverlay({
    name: 'measureBox',
    totalStep: 3,
    needDefaultPointFigure: true,
    needDefaultXAxisFigure: true,
    needDefaultYAxisFigure: true,
    createPointFigures: ({ coordinates, overlay }) => {
      if (coordinates.length < 2) return []
      const ext = (overlay.extendData || {}) as { text?: string; up?: boolean }
      const color = ext.up ? C_UP : C_DOWN
      const poly = rectCoords(coordinates[0], coordinates[1])
      const figures: unknown[] = [
        {
          type: 'polygon',
          attrs: { coordinates: poly },
          styles: {
            style: 'stroke_fill',
            color: (ext.up ? 'rgba(22,163,74,0.18)' : 'rgba(220,38,38,0.18)'),
            borderColor: color,
            borderSize: 1,
            borderStyle: 'dashed',
          },
        },
      ]
      if (ext.text) {
        const cx = (coordinates[0].x + coordinates[1].x) / 2
        const cy = (coordinates[0].y + coordinates[1].y) / 2
        figures.push(textFigure(cx, cy, ext.text, color, { align: 'center', baseline: 'middle' }))
      }
      return figures as never
    },
  })
}
