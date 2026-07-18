/**
 * 通用右侧面板容器
 *
 * 从 uiStore / agentStore 读取状态，内部管理视图注册表。
 * 仅保留行情分析面板。
 */
import { useRef, useEffect, useCallback, useState, lazy, Suspense, type ReactNode } from 'react'
import { X, GripVertical, Maximize2, Minimize2, TrendingUp, FileBarChart, Globe, FileText, Sparkles } from 'lucide-react'
import { useUIStore } from '@/stores/uiStore'
import { useAgentStore } from '@/stores/agentStore'

const MarketViewPanel = lazy(() => import('@/components/panel/MarketViewPanel').then(m => ({ default: m.MarketViewPanel })))
const FundamentalPanel = lazy(() => import('@/components/panel/AnalysisPanel').then(m => ({ default: m.FundamentalPanel })))
const MacroPanel = lazy(() => import('@/components/panel/AnalysisPanel').then(m => ({ default: m.MacroPanel })))
const ResearchPanel = lazy(() => import('@/components/panel/AnalysisPanel').then(m => ({ default: m.ResearchPanel })))
const SentimentPanel = lazy(() => import('@/components/panel/SentimentPanel').then(m => ({ default: m.SentimentPanel })))

function lazyView(node: ReactNode): ReactNode {
  return <Suspense fallback={<div className="panel-loading">加载中...</div>}>{node}</Suspense>
}

export interface RightPanelViewDef {
  id: string
  label: string
  icon?: ReactNode
  render: () => ReactNode
}

const PANEL_VIEWS: RightPanelViewDef[] = [
  {
    id: 'market',
    label: '行情',
    icon: <TrendingUp size={14} />,
    render: () => lazyView(<MarketViewPanel />),
  },
  {
    id: 'sentiment',
    label: '情绪分析',
    icon: <Sparkles size={14} />,
    render: () => lazyView(<SentimentPanel />),
  },
  {
    id: 'fundamental',
    label: '基本面',
    icon: <FileBarChart size={14} />,
    render: () => lazyView(<FundamentalPanel />),
  },
  {
    id: 'macro',
    label: '宏观',
    icon: <Globe size={14} />,
    render: () => lazyView(<MacroPanel />),
  },
  {
    id: 'research',
    label: '研报',
    icon: <FileText size={14} />,
    render: () => lazyView(<ResearchPanel />),
  },
]

export function RightPanel() {
  const open = useUIStore((s) => s.rightPanelOpen)
  const activeView = useUIStore((s) => s.rightPanelView)
  const toggleRightPanel = useUIStore((s) => s.toggleRightPanel)
  const setRightPanelView = useUIStore((s) => s.setRightPanel)
  const openRightPanel = useUIStore((s) => s.openRightPanel)
  const chatAreaHidden = useUIStore((s) => s.chatAreaHidden)
  const toggleChatArea = useUIStore((s) => s.toggleChatArea)
  const marketActive = useAgentStore((s) => s.marketActive)
  const fundamentalActive = useAgentStore((s) => s.fundamentalActive)
  const macroActive = useAgentStore((s) => s.macroActive)
  const researchActive = useAgentStore((s) => s.researchActive)
  const sentimentActive = useAgentStore((s) => s.sentimentActive)

  const activeSessionId = useAgentStore((s) => s.activeSessionId)

  const [panelWidth, setPanelWidth] = useState(() => Math.round(window.innerWidth * 0.7))
  const dragRef = useRef<{ startX: number; startWidth: number } | null>(null)
  const prevMarketActive = useRef(false)
  const prevFundamentalActive = useRef(false)
  const prevMacroActive = useRef(false)
  const prevResearchActive = useRef(false)
  const prevSentimentActive = useRef(false)

  // 会话切换时重置视图类型
  useEffect(() => {
    if (activeSessionId) {
      useUIStore.setState({ rightPanelView: 'market' })
    }
  }, [activeSessionId])

  // 行情激活时自动打开面板
  useEffect(() => {
    if (marketActive && !prevMarketActive.current) openRightPanel('market')
    prevMarketActive.current = marketActive
  }, [marketActive, openRightPanel])

  // 分析面板激活时自动打开对应视图
  useEffect(() => {
    if (fundamentalActive && !prevFundamentalActive.current) openRightPanel('fundamental')
    prevFundamentalActive.current = fundamentalActive
  }, [fundamentalActive, openRightPanel])
  useEffect(() => {
    if (macroActive && !prevMacroActive.current) openRightPanel('macro')
    prevMacroActive.current = macroActive
  }, [macroActive, openRightPanel])
  useEffect(() => {
    if (researchActive && !prevResearchActive.current) openRightPanel('research')
    prevResearchActive.current = researchActive
  }, [researchActive, openRightPanel])
  useEffect(() => {
    if (sentimentActive && !prevSentimentActive.current) openRightPanel('sentiment')
    prevSentimentActive.current = sentimentActive
  }, [sentimentActive, openRightPanel])

  const handleDragStart = useCallback((e: React.MouseEvent) => {
    e.preventDefault()
    dragRef.current = { startX: e.clientX, startWidth: panelWidth }

    const handleMove = (ev: MouseEvent) => {
      if (!dragRef.current) return
      const delta = dragRef.current.startX - ev.clientX
      const maxW = Math.round(window.innerWidth * 0.7)
      const newWidth = Math.max(320, Math.min(maxW, dragRef.current.startWidth + delta))
      setPanelWidth(newWidth)
    }

    const handleUp = () => {
      dragRef.current = null
      document.removeEventListener('mousemove', handleMove)
      document.removeEventListener('mouseup', handleUp)
    }

    document.addEventListener('mousemove', handleMove)
    document.addEventListener('mouseup', handleUp)
  }, [panelWidth])

  const toggleIcon = <TrendingUp size={18} />
  const toggleTitle = '打开行情面板'

  const visibleViews = PANEL_VIEWS
  const currentView = visibleViews.find(v => v.id === activeView) || visibleViews[0]

  if (!open) {
    return (
      <button
        onClick={toggleRightPanel}
        className="right-panel-toggle-btn"
        title={toggleTitle}
      >
        {toggleIcon}
      </button>
    )
  }

  return (
    <div className="right-panel" style={{ width: panelWidth }}>
      {!chatAreaHidden && (
        <div className="right-panel-drag" onMouseDown={handleDragStart}>
          <GripVertical size={14} />
        </div>
      )}

      <div className="right-panel-header">
        <div className="right-panel-tabs">
          {visibleViews.map((view) => (
            <button
              key={view.id}
              className={`right-panel-tab ${currentView?.id === view.id ? 'active' : ''}`}
              onClick={() => {
                if (currentView?.id === view.id) {
                  toggleRightPanel()
                } else {
                  setRightPanelView(true, view.id)
                }
              }}
            >
              {view.icon}
              <span>{view.label}</span>
            </button>
          ))}
        </div>
        <div className="right-panel-actions">
          <button
            className="right-panel-maximize"
            onClick={toggleChatArea}
            title={chatAreaHidden ? '显示对话区域' : '隐藏对话区域'}
          >
            {chatAreaHidden ? <Minimize2 size={14} /> : <Maximize2 size={14} />}
          </button>
          <button
            className="right-panel-close"
            onClick={toggleRightPanel}
            title="关闭面板"
          >
            <X size={14} />
          </button>
        </div>
      </div>

      <div className="right-panel-content">
        {currentView?.render()}
      </div>
    </div>
  )
}
