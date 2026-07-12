/**
 * StrategyEditor — 策略 DSL YAML 编辑器面板
 *
 * 功能：
 * - 列出/选择已有策略 YAML
 * - YAML 文本编辑（textarea + 语法高亮后续可升级 Monaco）
 * - 保存/删除策略到 workspace
 * - 试运行策略并展示 facts 结果
 */
import React, { useCallback, useEffect, useState } from 'react'
import { useMarketStore } from '../../../stores/marketStore'
import type { StrategyInfo, StrategyRunResult } from '../../../stores/marketStore'

function apiBase(): string {
  const envUrl = import.meta.env.VITE_API_URL as string | undefined
  if (envUrl) return envUrl.replace(/\/+$/, '')
  const proto = window.location.protocol === 'https:' ? 'https' : 'http'
  return `${proto}://${window.location.hostname}:8000`
}

export const StrategyEditor: React.FC<{
  symbol?: string
  period?: string
  onClose?: () => void
}> = ({ symbol = '', period = '1d', onClose }) => {
  const { strategies, fetchStrategies, runStrategy } = useMarketStore()
  const [selected, setSelected] = useState<string | null>(null)
  const [yaml, setYaml] = useState('')
  const [saving, setSaving] = useState(false)
  const [running, setRunning] = useState(false)
  const [result, setResult] = useState<StrategyRunResult | null>(null)
  const [error, setError] = useState('')

  useEffect(() => { fetchStrategies() }, [fetchStrategies])

  const loadStrategy = useCallback(async (name: string) => {
    setSelected(name)
    setError('')
    setResult(null)
    try {
      const resp = await fetch(`${apiBase()}/api/market/strategies/${encodeURIComponent(name)}`)
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`)
      const data = await resp.json()
      setYaml(data.yaml || '')
    } catch (e) {
      setError(`加载失败: ${e}`)
    }
  }, [])

  const handleSave = useCallback(async () => {
    if (!selected || !yaml.trim()) return
    setSaving(true)
    setError('')
    try {
      const resp = await fetch(`${apiBase()}/api/market/strategies/${encodeURIComponent(selected)}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ yaml }),
      })
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`)
      await fetchStrategies()
    } catch (e) {
      setError(`保存失败: ${e}`)
    } finally {
      setSaving(false)
    }
  }, [selected, yaml, fetchStrategies])

  const handleDelete = useCallback(async () => {
    if (!selected) return
    if (!confirm(`确认删除策略 "${selected}"？`)) return
    try {
      await fetch(`${apiBase()}/api/market/strategies/${encodeURIComponent(selected)}`, { method: 'DELETE' })
      setSelected(null)
      setYaml('')
      await fetchStrategies()
    } catch (e) {
      setError(`删除失败: ${e}`)
    }
  }, [selected, fetchStrategies])

  const handleRun = useCallback(async () => {
    if (!selected || !symbol) return
    setRunning(true)
    setError('')
    try {
      const r = await runStrategy(symbol, period, selected)
      setResult(r)
    } catch (e) {
      setError(`执行失败: ${e}`)
    } finally {
      setRunning(false)
    }
  }, [selected, symbol, period, runStrategy])

  const handleNew = useCallback(() => {
    const name = prompt('输入新策略名称（英文）：')
    if (!name?.trim()) return
    setSelected(name.trim())
    setYaml(`name: ${name.trim()}\ndescription: ""\ntimeframes: [1d]\ninputs: {}\nsignals: []\ndrawings: []\nllm:\n  system_hint: ""\n  fields: []\n`)
    setResult(null)
    setError('')
  }, [])

  return (
    <div className="flex flex-col h-full bg-[var(--bg-primary)] text-[var(--text-primary)]">
      {/* Header */}
      <div className="flex items-center justify-between px-3 py-2 border-b border-[var(--border-primary)]">
        <span className="text-sm font-medium">策略 DSL 编辑器</span>
        <div className="flex gap-1">
          <button onClick={handleNew} className="px-2 py-1 text-xs rounded bg-[var(--bg-secondary)] hover:bg-[var(--bg-tertiary)]">
            新建
          </button>
          {onClose && (
            <button onClick={onClose} className="px-2 py-1 text-xs rounded hover:bg-[var(--bg-tertiary)]">✕</button>
          )}
        </div>
      </div>

      {/* Strategy list */}
      <div className="flex-shrink-0 px-3 py-2 border-b border-[var(--border-primary)]">
        <select
          className="w-full text-xs py-1 px-2 rounded bg-[var(--bg-secondary)] border border-[var(--border-primary)]"
          value={selected || ''}
          onChange={(e) => e.target.value && loadStrategy(e.target.value)}
        >
          <option value="">选择策略...</option>
          {strategies.map((s: StrategyInfo) => (
            <option key={s.name} value={s.name}>{s.name}</option>
          ))}
        </select>
      </div>

      {/* YAML Editor */}
      <div className="flex-1 min-h-0 p-2">
        <textarea
          className="w-full h-full font-mono text-xs p-2 rounded bg-[var(--bg-secondary)] border border-[var(--border-primary)] resize-none focus:outline-none focus:ring-1 focus:ring-blue-500"
          value={yaml}
          onChange={(e) => setYaml(e.target.value)}
          placeholder="# 选择或新建一个策略 YAML..."
          spellCheck={false}
        />
      </div>

      {/* Actions */}
      <div className="flex-shrink-0 px-3 py-2 border-t border-[var(--border-primary)] flex gap-2">
        <button
          onClick={handleSave}
          disabled={!selected || !yaml.trim() || saving}
          className="px-3 py-1 text-xs rounded bg-blue-600 text-white hover:bg-blue-700 disabled:opacity-50"
        >
          {saving ? '保存中...' : '保存'}
        </button>
        <button
          onClick={handleRun}
          disabled={!selected || !symbol || running}
          className="px-3 py-1 text-xs rounded bg-green-600 text-white hover:bg-green-700 disabled:opacity-50"
        >
          {running ? '运行中...' : '试运行'}
        </button>
        <button
          onClick={handleDelete}
          disabled={!selected}
          className="px-3 py-1 text-xs rounded bg-red-600 text-white hover:bg-red-700 disabled:opacity-50"
        >
          删除
        </button>
      </div>

      {/* Error */}
      {error && (
        <div className="px-3 py-1 text-xs text-red-500 bg-red-500/10 border-t border-red-500/20">
          {error}
        </div>
      )}

      {/* Result */}
      {result && (
        <div className="flex-shrink-0 max-h-40 overflow-auto px-3 py-2 border-t border-[var(--border-primary)] text-xs">
          {result.success ? (
            <div>
              <div className="font-medium text-green-500 mb-1">✓ 策略执行成功</div>
              {result.signal && (
                <div className="mb-1">
                  信号: <span className="font-medium">{(result.signal as Record<string, unknown>).direction as string}</span>
                  {' '}置信度: {String((result.signal as Record<string, unknown>).confidence)}
                </div>
              )}
              <div>划线: {result.drawings_count || 0} 条 | 分组: {result.groupId}</div>
              {result.facts && (
                <details className="mt-1">
                  <summary className="cursor-pointer text-blue-500">查看 Facts</summary>
                  <pre className="mt-1 p-1 bg-[var(--bg-secondary)] rounded overflow-auto max-h-24 text-[10px]">
                    {JSON.stringify(result.facts, null, 2)}
                  </pre>
                </details>
              )}
            </div>
          ) : (
            <div className="text-red-500">✗ {result.detail || '执行失败'}</div>
          )}
        </div>
      )}
    </div>
  )
}

export default StrategyEditor
