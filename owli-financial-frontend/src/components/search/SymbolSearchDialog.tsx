/**
 * 符号搜索对话框
 *
 * Cmd+P / Cmd+Shift+O 风格的快速符号跳转。
 * 通过 /api/intelligence/symbols 搜索符号定义。
 */
import { useEffect, useState, useCallback, useRef } from 'react'
import { Search, FileCode, FunctionSquare, Box, Variable, ArrowRight } from 'lucide-react'

const API_BASE = import.meta.env.VITE_API_URL || `http://${window.location.hostname}:8000`

interface SymbolResult {
  name: string
  type: string
  file_path: string
  start_line: number
  end_line: number
  signature: string
  docstring: string
  parent: string
}

interface SymbolSearchProps {
  open: boolean
  onClose: () => void
  onSelect: (symbol: SymbolResult) => void
}

const TYPE_ICONS: Record<string, typeof FileCode> = {
  function: FunctionSquare,
  method: FunctionSquare,
  class: Box,
  interface: Box,
  type: Box,
  variable: Variable,
  constant: Variable,
  import: ArrowRight,
  module: FileCode,
  unknown: FileCode,
}

const TYPE_COLORS: Record<string, string> = {
  function: '#e2a03f',
  method: '#e2a03f',
  class: '#7367f0',
  interface: '#00cfe8',
  type: '#00cfe8',
  variable: '#28c76f',
  constant: '#28c76f',
  import: '#8c8c8c',
  module: '#8c8c8c',
  unknown: '#8c8c8c',
}

export function SymbolSearchDialog({ open, onClose, onSelect }: SymbolSearchProps) {
  const [query, setQuery] = useState('')
  const [results, setResults] = useState<SymbolResult[]>([])
  const [selectedIndex, setSelectedIndex] = useState(0)
  const [loading, setLoading] = useState(false)
  const inputRef = useRef<HTMLInputElement>(null)
  const debounceRef = useRef<ReturnType<typeof setTimeout> | null>(null)

  // 搜索符号
  const search = useCallback(async (q: string) => {
    if (!q.trim()) {
      setResults([])
      return
    }
    setLoading(true)
    try {
      const res = await fetch(`${API_BASE}/api/intelligence/symbols?q=${encodeURIComponent(q)}&limit=30`)
      if (res.ok) {
        const data = await res.json()
        setResults(data.results || [])
        setSelectedIndex(0)
      }
    } catch { /* ignore */ }
    setLoading(false)
  }, [])

  // 防抖搜索
  useEffect(() => {
    if (!open) return
    if (debounceRef.current) clearTimeout(debounceRef.current)
    debounceRef.current = setTimeout(() => search(query), 200)
    return () => { if (debounceRef.current) clearTimeout(debounceRef.current) }
  }, [query, open, search])

  // 打开时聚焦
  useEffect(() => {
    if (open) {
      setQuery('')
      setResults([])
      setTimeout(() => inputRef.current?.focus(), 50)
    }
  }, [open])

  // 键盘导航
  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'ArrowDown') {
      e.preventDefault()
      setSelectedIndex(i => Math.min(i + 1, results.length - 1))
    } else if (e.key === 'ArrowUp') {
      e.preventDefault()
      setSelectedIndex(i => Math.max(i - 1, 0))
    } else if (e.key === 'Enter') {
      e.preventDefault()
      if (results[selectedIndex]) {
        onSelect(results[selectedIndex])
        onClose()
      }
    } else if (e.key === 'Escape') {
      e.preventDefault()
      onClose()
    }
  }

  if (!open) return null

  return (
    <div className="symbol-search-overlay" onClick={onClose}>
      <div className="symbol-search-dialog" onClick={(e) => e.stopPropagation()}>
        <div className="symbol-search-input-wrapper">
          <Search size={16} className="symbol-search-icon" />
          <input
            ref={inputRef}
            type="text"
            className="symbol-search-input"
            placeholder="搜索符号... (函数/类/方法/变量)"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={handleKeyDown}
          />
          {loading && <Loader2 />}
        </div>
        <div className="symbol-search-results">
          {results.length === 0 && query && !loading && (
            <div className="symbol-search-empty">未找到匹配符号</div>
          )}
          {results.map((sym, i) => {
            const Icon = TYPE_ICONS[sym.type] || FileCode
            const color = TYPE_COLORS[sym.type] || '#8c8c8c'
            return (
              <div
                key={i}
                className={`symbol-search-item ${i === selectedIndex ? 'selected' : ''}`}
                onMouseEnter={() => setSelectedIndex(i)}
                onClick={() => { onSelect(sym); onClose() }}
              >
                <Icon size={14} color={color} />
                <span className="symbol-name">{sym.name}</span>
                {sym.parent && <span className="symbol-parent">{sym.parent}</span>}
                <span className="symbol-file">{sym.file_path}:{sym.start_line}</span>
                <span className="symbol-type-badge" style={{ color }}>{sym.type}</span>
              </div>
            )
          })}
        </div>
      </div>
    </div>
  )
}

function Loader2() {
  return <div className="symbol-search-spinner" />
}
