import { useEffect } from 'react'
import { Workspace } from '@/components/workspace/Workspace'
import { useMarketStore } from '@/stores/marketStore'

function App() {
  // 应用启动即建立 /ws/market 订阅，确保 Agent 划线/信号事件
  // 在右侧面板未打开时也能落入 marketStore（面板打开后直接渲染）
  useEffect(() => {
    useMarketStore.getState().connect()
  }, [])

  return <Workspace />
}

export default App
