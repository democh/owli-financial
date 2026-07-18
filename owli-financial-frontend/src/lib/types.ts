/* ═══ WebSocket 事件类型（与后端 agent.py 完全对齐）═══ */

// 客户端 -> 服务端
export type ClientMessage =
  | { type: 'message'; content: string; files?: UploadedFileInfo[] }
  | { type: 'stop' }
  | { type: 'compress' }
  | { type: 'info' }
  | { type: 'skill_list' }
  | { type: 'skill_enable'; name: string }
  | { type: 'skill_disable'; name: string }
  | { type: 'memory_list' }
  | { type: 'conversation_recent'; days?: number }
  | { type: 'confirm'; request_id: string; decision: 'approve' | 'reject' }
  // Session 管理
  | { type: 'session_create' }
  | { type: 'session_switch'; session_id: string }
  | { type: 'session_list' }
  | { type: 'session_delete'; session_id: string }
  | { type: 'session_rename'; session_id: string; title: string }

// 上传文件信息（随消息发送）
export interface UploadedFileInfo {
  filename: string
  path: string
  size: number
  type: string
  markdown: string
}

// 服务端 -> 客户端
export type ServerEvent =
  | InfoEvent
  | ReasoningDeltaEvent
  | ContentDeltaEvent
  | StreamEndEvent
  | ReasoningEvent
  | UsageEvent
  | WarningEvent
  | TokenWarningEvent
  | ToolCallEvent
  | ToolResultEvent
  | SeparatorEvent
  | ContextCompressedEvent
  | CompressResultEvent
  | PlanCreatedEvent
  | PlanUpdateEvent
  | DoneEvent
  | ErrorEvent
  | FileReadyEvent
  | SkillListEvent
  | SkillUpdatedEvent
  | MemoryListResultEvent
  | ConversationHistoryEvent
  | ConfirmationRequestEvent
  | FileOpenedEvent
  | FileWrittenEvent
  | FileEditedEvent
  | FileChangeEvent
  | VerifyResultEvent
  // User Message 事件（后端回放用）
  | UserMessageEvent
  // Session 事件
  | SessionCreatedEvent
  | SessionSwitchedEvent
  | SessionListEvent
  // Turn 事件（权威 blocks 回传）
  | TurnCompleteEvent
  // 行情量化事件
  | MarketBarEvent
  | AnalysisResultEvent
  // 分析结果事件（基本面/宏观/研报/情绪分析）
  | FundamentalResultEvent
  | MacroResultEvent
  | ResearchResultEvent
  | SentimentResultEvent

// ── 行情量化事件 ──
export interface MarketBarEvent {
  type: 'market_bar'
  symbol: string
  market?: string
  period: string
  bar: {
    ts: number
    open: number
    high: number
    low: number
    close: number
    volume: number
    closed?: boolean
  }
  indicators?: Record<string, unknown>
  levels?: Record<string, unknown>
}

export interface AnalysisResultEvent {
  type: 'analysis_result'
  symbol: string
  period: string
  drawings?: Array<{ id: string; kind: string; points: Array<{ ts: number; price: number }>; style?: Record<string, unknown>; label?: string }>
  annotations?: Array<{ id: string; ts: number; price: number; text: string; marker?: string }>
  signal?: {
    symbol: string
    period: string
    ts: number
    direction: string
    confidence: number
    horizon: string
    rationale: string
    keyLevels: number[]
    entry?: number | null
    stopLoss?: number | null
    takeProfit?: number[]
    riskReward?: number | null
    fundamentalNote?: string | null
    mtfResonance?: Record<string, unknown> | null
    disclaimer: string
  }
}

// ── 分析结果事件（基本面/宏观/研报）──
// 由后端 fundamental/macro/research 工具组产出，data 为 JSON-safe 结构，
// 具体 shape 由 section 决定；前端个股/宏观/研报面板据此渲染。
export interface FundamentalResultEvent {
  type: 'fundamental_result'
  symbol: string
  section: string // financials | financial_indicators | valuation | earnings_forecast | shareholders | dividends | peers
  data?: unknown
}

export interface MacroResultEvent {
  type: 'macro_result'
  section: string // indicator | industry | sector_flow | overview | calendar | macro_news | industry_news
  data?: unknown
}

export interface ResearchResultEvent {
  type: 'research_result'
  symbol: string
  section: string // reports | consensus | announcements | news | dragon_tiger | stock_news
  data?: unknown
}

export interface SentimentResultEvent {
  type: 'sentiment_result'
  symbol: string
  section: string // stock_sentiment
  data?: unknown
}

// ── 项目事件已移除 ──

export interface InfoEvent {
  type: 'info'
  model?: string
  workspace?: string
  stream?: boolean
  enable_thinking?: boolean
  tools?: string[]
  skills?: SkillSummary[]
  total_tokens?: number
}

export interface ReasoningDeltaEvent {
  type: 'reasoning_delta'
  content: string
}

export interface ContentDeltaEvent {
  type: 'content_delta'
  content: string
}

export interface StreamEndEvent {
  type: 'stream_end'
}

export interface ReasoningEvent {
  type: 'reasoning'
  content: string
}

export interface UsageEvent {
  type: 'usage'
  prompt_tokens: number
  completion_tokens: number
  total_tokens: number
}

export interface WarningEvent {
  type: 'warning'
  content: string
}

export interface ToolCallEvent {
  type: 'tool_call'
  name: string
  args: Record<string, unknown> | string
}

export interface ToolResultEvent {
  type: 'tool_result'
  name?: string
  result: string
  preview?: string
}

export interface SeparatorEvent {
  type: 'separator'
}

export interface ContextCompressedEvent {
  type: 'context_compressed'
  compressed: boolean
  before_messages?: number
  after_messages?: number
  before_tokens?: number
  after_tokens?: number
  saved_tokens?: number
  has_summary?: boolean
  kept?: number
}

export interface TokenWarningEvent {
  type: 'token_warning'
  total_tokens: number
  threshold: number
  usage_pct: number
  message: string
}

export interface CompressResultEvent {
  type: 'compress_result'
  compressed: boolean
  reason?: string
  before_messages?: number
  after_messages?: number
  before_tokens?: number
  after_tokens?: number
  saved_tokens?: number
  has_summary?: boolean
}

export interface PlanCreatedEvent {
  type: 'plan_created'
  plan_id: string
  steps: string[]
}

export interface PlanUpdateEvent {
  type: 'plan_update'
  steps: Array<{ step: string; status: 'pending' | 'in_progress' | 'completed' }>
}

export interface DoneEvent {
  type: 'done'
  content?: string
}

export interface ErrorEvent {
  type: 'error'
  content: string
}

export interface FileReadyEvent {
  type: 'file_ready'
  path: string
  filename: string
  size: number
  description?: string
}

export interface SkillListEvent {
  type: 'skill_list'
  skills: SkillSummary[]
}

export interface SkillUpdatedEvent {
  type: 'skill_updated'
  result: string
}

export interface MemoryListResultEvent {
  type: 'memory_list_result'
  result: string
}

export interface ConversationHistoryEvent {
  type: 'conversation_history'
  messages: ChatMessage[]
}

export interface ConfirmationRequestEvent {
  type: 'confirmation_request'
  tool_name: string
  args: Record<string, unknown>
  reason: string
  request_id: string
}

export interface FileOpenedEvent {
  type: 'file_opened'
  path: string
  editor_type: 'code' | 'md'
}

export interface FileWrittenEvent {
  type: 'file_written'
  path: string
  created?: boolean  // true=新建文件，false=覆盖已有
  added?: number   // diff 新增行数
  deleted?: number  // diff 删除行数
}

export interface FileEditedEvent {
  type: 'file_edited'
  path: string
  added?: number   // diff 新增行数
  deleted?: number  // diff 删除行数
}

export interface FileChangeEvent {
  type: 'file_change'
  path: string
  operation: 'create' | 'edit' | 'delete'
  diff: string       // unified diff 文本
  additions: number
  deletions: number
}

export interface VerifyResultEvent {
  type: 'verify_result'
  path: string
  passed: boolean
  tool: string
  errors?: string[]
  warnings?: string[]
  summary: string
}

// 通用类型
export interface SkillSummary {
  name: string
  description: string
  enabled: boolean
  triggers?: string[]
  scope?: 'common' | 'agent'  // 技能来源：通用 vs Agent 专属
}

// 会话摘要
export interface SessionSummary {
  session_id: string
  title: string
  updated_at: number
  message_count?: number
  source?: string        // 会话来源
}

// Session 事件
export interface SessionCreatedEvent {
  type: 'session_created'
  session_id: string
  title: string
}

// 用户消息事件（后端在用户发送消息时产生，保存到事件流用于回放）
export interface UserMessageEvent {
  type: 'user_message'
  content: string
  files?: UploadedFileInfo[]
  client_id?: string
  timestamp?: number
}

export interface SessionSwitchedEvent {
  type: 'session_switched'
  session_id: string
  turns: ChatTurn[]           // 权威渲染 turns（前端直接载入，不再事件回放）
  metadata: {
    total_tokens: number
    model: string
  }
}

export interface SessionListEvent {
  type: 'session_list'
  sessions: SessionSummary[]
}

// ── Block 渲染块（与后端 turn_assembler 一一对齐，schema_version=2）──
// 一次完整 agent 回复 = 一个 assistant turn，由有序 block 数组构成。

export interface MarkdownBlock { type: 'markdown'; text: string }
export interface ReasoningBlockData { type: 'reasoning'; text: string }
export interface ToolBlockData {
  type: 'tool'
  id: string
  name: string
  args: Record<string, unknown> | string
  result?: string | null
  status: 'running' | 'success' | 'error'
}
export interface SearchBlockData { type: 'search'; resultText: string }
export interface PlanBlockData { type: 'plan'; steps: string[]; statuses: string[] }
export interface FileBlockData { type: 'file'; filename?: string; path?: string; size?: number; description?: string }
export interface ConfirmationBlockData { type: 'confirmation'; tool_name?: string; args?: Record<string, unknown>; reason?: string; request_id?: string }
export interface WarningBlockData { type: 'warning'; content: string }
export interface ErrorBlockData { type: 'error'; content: string }
export interface UsageBlockData { type: 'usage'; prompt_tokens?: number; completion_tokens?: number; total_tokens?: number }
export interface ContextCompressedBlockData {
  type: 'context_compressed'
  before_messages?: number
  after_messages?: number
  before_tokens?: number
  after_tokens?: number
  saved_tokens?: number
  has_summary?: boolean
  kept?: number
}
export interface VerifyResultBlockData {
  type: 'verify_result'
  path?: string
  passed?: boolean
  tool?: string
  errors?: string[]
  warnings?: string[]
  summary?: string
}
export type Block =
  | MarkdownBlock
  | ReasoningBlockData
  | ToolBlockData
  | SearchBlockData
  | PlanBlockData
  | FileBlockData
  | ConfirmationBlockData
  | WarningBlockData
  | ErrorBlockData
  | UsageBlockData
  | ContextCompressedBlockData
  | VerifyResultBlockData

// 一个渲染轮次：user turn(content/files) 或 assistant turn(blocks/agent)
export interface ChatTurn {
  id: string
  role: 'user' | 'assistant'
  created_at: number          // 毫秒时间戳（前端载入时归一化）
  // user turn
  content?: string
  files?: UploadedFileInfo[]
  // assistant turn
  blocks?: Block[]
  // 前端渲染状态
  streaming?: boolean
}

// 一次交互结束：回传权威 turns，前端替换该次交互对应的 assistant turns
export interface TurnCompleteEvent {
  type: 'turn_complete'
  session_id: string
  turns: ChatTurn[]
}

// 前端消息模型
export interface ChatMessage {
  id: string
  role: 'user' | 'assistant'
  content: string
  reasoning?: string
  events: ServerEvent[]
  timestamp: number
  streaming?: boolean
  files?: UploadedFileInfo[]
}

// 连接状态
export type ConnectionStatus = 'connecting' | 'connected' | 'reconnecting' | 'disconnected' | 'error'

// ── Settings 配置类型 ──
export interface SettingsData {
  llm: {
    api_key_masked: string
    base_url: string
    model: string
    max_iterations: number
    temperature: number
    top_p: number | null
    max_tokens: number | null
    stream: boolean
    enable_thinking: boolean
  }
  agent: {
    context_token_threshold: number
    keep_recent: number
    loop_window: number
    guardrails_interval: number
    tool_result_max_chars: number
    tool_fold_window: number
    llm_timeout: number
  }
  intent: {
    intent_llm_enabled: boolean
    intent_llm_timeout: number
    intent_high_conf_threshold: number
  }
  context: {
    schema_pruning_enabled: boolean
    schema_pruning_after_iteration: number
    speculative_enabled: boolean
    max_critical_messages: number
  }
  security: {
    allow_shell: boolean
    shell_blacklist: string
  }
  hitl: {
    hitl_mode: string
    hitl_tools: string
  }
  evolution: {
    enable_evolution: boolean
    evolution_reflect_min_tools: number
    evolution_analysis_interval: number
  }
  database: {
    sqlite_db_dir: string
    db_allow_writes: boolean
  }
  service: {
    host: string
    port: number
    shell_timeout: number
    kroki_url: string
  }
}
