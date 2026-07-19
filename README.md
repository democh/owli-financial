# Owli Financial — A 股智能分析 Agent

> 一个运行在本地的**专业级金融分析 Agent**，专注中国 A 股市场。通过 LLM 驱动的 Agentic 循环，自动调用行情、基本面、宏观、研报、新闻等多维数据源，像卖方/买方分析师一样工作：**先取证、再判断、清晰区分事实与观点、标注来源、充分披露风险**。

---

## 目录

- [项目概览](#项目概览)
- [系统架构](#系统架构)
- [核心功能](#核心功能)
- [技术栈](#技术栈)
- [快速开始](#快速开始)
- [配置说明](#配置说明)
- [项目结构](#项目结构)
- [Agent 能力详解](#agent-能力详解)
- [技术指标与战法系统](#技术指标与战法系统)
- [策略引擎](#策略引擎)
- [前端界面](#前端界面)
- [WebSocket 协议](#websocket-协议)
- [开发指南](#开发指南)

---

## 项目概览

Owli Financial 是一个**前后端分离**的本地金融分析平台，由两大模块组成：

| 模块 | 说明 |
|------|------|
| `owli-financial-server` | Python 后端：LLM Agent 核心 + FastAPI Web 服务 + 行情量化引擎 |
| `owli-financial-frontend` | React 前端：对话式交互界面 + 实时 K 线图表 + 行情面板 |

用户通过浏览器与 Agent 对话，Agent 自动调用工具链完成分析，结果以流式文本 + 交互式图表 + K 线划线/标注的形式实时呈现在前端。

---

## 系统架构

```
┌─────────────────────────────────────────────────────────────┐
│                    owli-financial-frontend                   │
│  React 19 + Vite 8 + TailwindCSS 4 + Zustand + ECharts     │
│  ┌──────────┐ ┌──────────┐ ┌──────────┐ ┌───────────────┐  │
│  │ ChatArea │ │ MarketVP │ │ Analysis │ │ SentimentPanel│  │
│  └────┬─────┘ └────┬─────┘ └────┬─────┘ └──────┬────────┘  │
│       │ WebSocket   │ WS /ws/market│ REST API    │           │
└───────┼─────────────┼────────────┼──────────────┼───────────┘
        │             │            │              │
┌───────┼─────────────┼────────────┼──────────────┼───────────┐
│       ▼             ▼            ▼              ▼           │
│                 owli-financial-server                        │
│  ┌──────────────────────────────────────────────────────┐   │
│  │              FastAPI + WebSocket Server               │   │
│  │  ws_router / market_router / analysis_router / ...   │   │
│  └─────────────────────┬────────────────────────────────┘   │
│                        │                                     │
│  ┌─────────────────────▼────────────────────────────────┐   │
│  │                 Agent 主循环 (agent.py)               │   │
│  │  意图路由 → 工具调用 → 结果理解 → 循环直至最终回复     │   │
│  │  · 上下文压缩  · 循环检测  · HITL 确认  · 推测性执行   │   │
│  │  · TurnBoard   · ToolCache  · ReWOO 并行              │   │
│  └─────────────────────┬────────────────────────────────┘   │
│                        │                                     │
│  ┌──────────┬──────────┼──────────┬──────────┬──────────┐   │
│  │  quant   │fundamental│  macro  │ research │   news   │   │
│  │ 行情量化 │  基本面    │  宏观   │  研报    │  新闻    │   │
│  └────┬─────┴──────────┴─────────┴──────────┴──────────┘   │
│       │                                                      │
│  ┌────▼─────────────────────────────────────────────────┐   │
│  │           数据源层 (Providers + akshare)               │   │
│  │  baostock (K线/指数)  ·  akshare (财报/宏观/研报/新闻) │   │
│  │  scrapling (SPA 新闻抓取)  ·  web_search / fetch_page  │   │
│  └──────────────────────────────────────────────────────┘   │
│                        │                                     │
│  ┌────────────────────▼──────────────────────────────────┐  │
│  │              SQLite 缓存层                              │  │
│  │  market.db  ·  fund_flow_cache.db  ·  web_cache.db    │  │
│  │  news_cache.db  ·  akshare_cache.db                    │  │
│  └───────────────────────────────────────────────────────┘  │
└──────────────────────────────────────────────────────────────┘
```

---

## 核心功能

### 四大分析维度

| 维度 | 工具组 | 能力 |
|------|--------|------|
| **技术分析 (quant)** | `get_kline` `get_index_kline` `get_indicators` `analyze_symbol` `detect_levels` `fetch_history` `list_symbols` `list_indices` `draw_line` `add_annotation` `emit_signal` `clear_analysis` `run_strategy` `apply_drawing_playbook` `annotate_patterns` | K 线数据、技术指标（MA/MACD/RSI/BOLL/KDJ/ATR）、形态识别、SMC 结构、缠论分析、趋势线绘制、交易信号、策略回放 |
| **基本面分析 (fundamental)** | 财报、估值、盈利预测、股东结构、分红、同业对比 | 通过 akshare 结构化数据源获取，SQLite 缓存 |
| **宏观分析 (macro)** | CPI/PPI/PMI/M2/GDP/LPR、行业板块、资金流向、市场总览、经济日历 | 宏观经济指标追踪 |
| **研报与资讯 (research)** | 机构研报、分析师一致预期、公司公告、个股新闻、龙虎榜 | 多源聚合，含 scrapling SPA 渲染抓取 |

### 个股情绪分析

跨维度情绪简报编排：资金面 + 量价 + 龙虎榜 + 新闻舆情，自动生成个股多维情绪画像。

### 智能 Agent 引擎

- **意图路由**：两阶段（关键词快速路径 + LLM 语义兜底），动态激活领域工具组
- **上下文管理**：token 追踪、分层压缩、循环检测（Level 0-3 渐进式）、guardrails 护栏注入
- **推测性预执行**：Streaming 模式下检测到工具调用意图时提前执行，减少等待
- **ReWOO 并行**：无依赖工具调用自动并行执行
- **ToolCache**：幂等工具结果缓存，避免重复查询
- **TurnBoard**：黑板模式，追踪工具成败，注入失败提醒
- **自适应 Schema 裁剪**：后期轮次自动移除未使用工具的 schema，节省 token
- **HITL 人机确认**：高风险操作（Shell/文件写入）需用户确认
- **自进化系统**：对话后反思、工具模式识别、经验记忆

---

## 技术栈

### 后端

| 组件 | 技术 |
|------|------|
| 语言 | Python 3.10+ |
| Web 框架 | FastAPI + Uvicorn |
| LLM 客户端 | OpenAI SDK（兼容 DeepSeek/Kimi 等） |
| 行情数据 | Baostock（开源 A 股数据） |
| 结构化数据 | akshare（财报/宏观/研报/新闻） |
| 技术指标 | TA-Lib（C 库）+ 自研指标（缠论/SMC/战法等） |
| 网页抓取 | scrapling（SPA 渲染）+ httpx |
| 缓存 | SQLite（多库分离：行情/资金流/新闻/Web/akshare） |
| 文档解析 | python-pptx / python-docx / openpyxl / pypdf |
| 包管理 | uv + hatchling |

### 前端

| 组件 | 技术 |
|------|------|
| 框架 | React 19 + TypeScript 6 |
| 构建 | Vite 8 |
| 样式 | TailwindCSS 4 |
| 状态管理 | Zustand 5 |
| K 线图表 | ECharts 6 + KLineCharts 9 |
| Markdown | react-markdown + remark-gfm + remark-math + rehype-katex |
| 图表 | Mermaid 11（流程图/架构图） |
| 布局 | react-resizable-panels |
| 图标 | Lucide React |
| 代码高亮 | highlight.js |
| 测试 | Vitest + Testing Library |
| Lint | oxlint |

---

## 快速开始

### 前置条件

- Python 3.10+
- Node.js 18+
- uv（Python 包管理）
- TA-Lib C 库（macOS: `brew install ta-lib`）

### 1. 克隆项目

```bash
git clone https://gitee.com/democh/owli-financial.git
cd owli-financial
```

### 2. 启动后端

```bash
cd owli-financial-server

# 复制环境配置
cp .env.example .env
# 编辑 .env，填写 LLM_API_KEY（必填）

# 安装依赖
uv sync

# 启动 Web 服务
uv run owli-financial --web --host 127.0.0.1 --port 8000
```

### 3. 启动前端

```bash
cd owli-financial-frontend

# 安装依赖
npm install

# 启动开发服务器
npm run dev
```

### 4. 访问

打开浏览器访问 `http://localhost:5173`，即可与 Agent 对话。

---

## 配置说明

所有配置通过环境变量（`.env` 文件）管理，详见 `owli-financial-server/.env.example`。

### 核心配置项

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `LLM_API_KEY` | — | LLM API Key（**必填**） |
| `LLM_BASE_URL` | `https://api.deepseek.com/v1` | API 基础地址 |
| `LLM_MODEL` | `deepseek-v4-flash` | 模型名称 |
| `MAX_ITERATIONS` | `20` | Agent 最大迭代步数 |
| `TEMPERATURE` | `0.2` | 生成温度 |
| `STREAM` | `true` | 流式输出 |
| `ENABLE_THINKING` | `false` | 思考模式（R1 等模型） |

### Agent 行为

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `CONTEXT_TOKEN_THRESHOLD` | `850000` | 上下文 Token 阈值，超过触发压缩 |
| `KEEP_RECENT` | `20` | 保留最近 N 条消息不压缩 |
| `LOOP_WINDOW` | `4` | 循环检测窗口大小 |
| `TOOL_RESULT_MAX_CHARS` | `6000` | 单条工具结果入栈上限 |
| `HITL_MODE` | `risky` | 人机确认模式：`all`/`risky`/`none` |

### 意图路由

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `INTENT_LLM_ENABLED` | `true` | 启用 LLM 意图兜底层 |
| `INTENT_LLM_TIMEOUT` | `4.0` | LLM 分类超时（秒），超时降级为关键词 |
| `INTENT_HIGH_CONF_THRESHOLD` | `2` | 关键词高置信阈值 |

### 行情与缓存

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `AKSHARE_ENABLED` | `true` | 启用 akshare 结构化数据源 |
| `FUNDAMENTAL_CACHE_TTL` | `600` | 基本面缓存 TTL（秒） |
| `MACRO_CACHE_TTL` | `600` | 宏观数据缓存 TTL（秒） |
| `RESEARCH_CACHE_TTL` | `600` | 研报缓存 TTL（秒） |

---

## 项目结构

```
owli-financial/
├── owli-financial-server/          # 后端服务
│   ├── src/owli_financial_server/
│   │   ├── agent/                  # Agent 主循环
│   │   │   ├── agent.py            # 核心：理解→工具→结果循环
│   │   │   ├── context.py          # 上下文管理器（压缩/分层/循环检测）
│   │   │   ├── cli_renderer.py     # CLI 终端渲染器
│   │   │   ├── speculative.py      # 推测性预执行器
│   │   │   └── turn_board.py       # TurnBoard 黑板（追踪工具成败）
│   │   ├── config/                 # 运行时配置
│   │   ├── core/                   # 核心基础设施
│   │   │   ├── llm.py              # LLM 客户端（OpenAI 兼容）
│   │   │   ├── event_hub.py        # 事件总线（session 级 WebSocket 路由）
│   │   │   └── session_context.py  # 会话上下文
│   │   ├── market/                 # 行情量化引擎
│   │   │   ├── tools.py            # 量化工具组（15 个工具）
│   │   │   ├── state.py            # 行情状态管理（SymbolContext）
│   │   │   ├── store.py            # MarketStore（SQLite 持久化）
│   │   │   ├── events.py           # 行情事件总线
│   │   │   ├── indicators/         # 技术指标库
│   │   │   │   ├── basic.py        # 基础指标（MA/EMA/MACD/RSI/BOLL/KDJ/ATR）
│   │   │   │   ├── chanlun.py      # 缠论（中枢/笔/段/买卖点/背驰）
│   │   │   │   ├── structure.py    # SMC 结构（BOS/CHoCH/OB/FVG）
│   │   │   │   ├── patterns.py     # K 线形态识别
│   │   │   │   ├── multi_tf.py     # 多周期共振
│   │   │   │   ├── trendlines.py   # 自动趋势线
│   │   │   │   ├── cuphandle.py    # 杯柄形态
│   │   │   │   ├── harmonic.py     # 谐波形态
│   │   │   │   ├── laoyatou.py     # 老鸭头战法
│   │   │   │   ├── liangzhu.py     # 量柱黄金柱
│   │   │   │   ├── longhuitou.py   # 龙回头战法
│   │   │   │   ├── meikaierdu.py   # 梅开二度
│   │   │   │   ├── qixing.py       # 旗形突破
│   │   │   │   ├── vcp.py          # VCP 波动收缩
│   │   │   │   └── wyckoff.py      # 威科夫吸筹
│   │   │   ├── providers/          # 数据源提供者
│   │   │   │   ├── baostock_provider.py  # Baostock 数据源（K线/指数）
│   │   │   │   ├── base.py         # Provider 基类 + 市场检测
│   │   │   │   ├── router.py       # 数据源路由
│   │   │   │   └── fund_flow.py    # 资金流向数据
│   │   │   └── strategies/         # 策略引擎
│   │   │       ├── engine.py       # 规则引擎
│   │   │       ├── dsl.py          # YAML 策略 DSL
│   │   │       └── playbooks.py    # 划线剧本系统
│   │   ├── fundamental/            # 基本面分析工具组
│   │   ├── macro/                  # 宏观分析工具组
│   │   ├── research/               # 研报分析工具组
│   │   ├── news/                   # 新闻资讯爬虫
│   │   │   ├── crawlers.py         # 多源爬虫（东财/新浪/scrapling SPA）
│   │   │   └── tools.py            # 新闻工具
│   │   ├── analysis/               # 分析编排
│   │   │   └── sentiment.py        # 个股情绪分析（跨维度简报）
│   │   ├── prompts/                # Prompt 工程
│   │   │   ├── builder.py          # System Prompt 构建器
│   │   │   ├── messages.py         # 消息模板
│   │   │   └── md/system/          # Markdown 系统提示词
│   │   ├── tool/                   # 通用工具层
│   │   │   ├── registry.py         # 工具注册表
│   │   │   ├── filesystem.py       # 文件读写工具
│   │   │   ├── shell.py            # Shell 命令执行
│   │   │   ├── web_search.py       # Web 搜索/抓取
│   │   │   ├── code_runner.py      # 代码执行沙箱
│   │   │   ├── document_parser.py  # 文档解析（PDF/DOCX/XLSX/PPTX）
│   │   │   ├── intent_router.py    # 意图路由器
│   │   │   ├── cache.py            # ToolCache 幂等缓存
│   │   │   └── plan.py             # 任务计划工具
│   │   ├── memory/                 # 经验记忆系统
│   │   ├── skill/                  # 技能管理器
│   │   ├── session/                # 会话持久化
│   │   ├── web/                    # Web 服务层
│   │   │   ├── app.py              # FastAPI 应用创建
│   │   │   ├── event_schema.py     # 事件 Schema 定义
│   │   │   └── routers/            # 路由模块
│   │   │       ├── ws_router.py    # WebSocket 通道
│   │   │       ├── market_router.py # 行情 REST API
│   │   │       └── analysis_router.py # 分析 API
│   │   └── cli.py                  # CLI 入口
│   ├── tests/                      # 测试用例
│   └── pyproject.toml              # 项目配置
│
├── owli-financial-frontend/        # 前端应用
│   ├── src/
│   │   ├── components/
│   │   │   ├── chat/               # 对话组件
│   │   │   │   ├── ChatArea.tsx    # 对话主区域
│   │   │   │   ├── InputArea.tsx   # 输入框
│   │   │   │   ├── EmptyState.tsx  # 空状态引导
│   │   │   │   ├── FileChangeCard.tsx # 文件变更卡片
│   │   │   │   └── renderers/      # 内容渲染器
│   │   │   │       ├── ChartBlock.tsx   # ECharts 图表渲染
│   │   │   │       └── MermaidBlock.tsx # Mermaid 图表渲染
│   │   │   ├── panel/              # 右侧面板
│   │   │   │   ├── RightPanel.tsx  # 面板容器
│   │   │   │   ├── MarketViewPanel.tsx # 行情视图（K线+划线）
│   │   │   │   ├── AnalysisPanel.tsx   # 分析结果面板
│   │   │   │   └── SentimentPanel.tsx  # 情绪分析面板
│   │   │   ├── sidebar/            # 侧边栏
│   │   │   ├── topbar/             # 顶部栏
│   │   │   ├── workspace/          # 工作区布局
│   │   │   └── search/             # 搜索组件
│   │   ├── stores/                 # Zustand 状态管理
│   │   │   ├── chatStore.ts        # 对话状态
│   │   │   ├── marketStore.ts      # 行情状态（WebSocket 订阅）
│   │   │   ├── analysisStore.ts    # 分析状态
│   │   │   ├── agentStore.ts       # Agent 状态
│   │   │   └── uiStore.ts          # UI 状态
│   │   ├── lib/                    # 工具库
│   │   │   ├── wsManager.ts        # WebSocket 管理器
│   │   │   ├── types.ts            # TypeScript 类型定义
│   │   │   └── utils.ts            # 通用工具函数
│   │   ├── hooks/                  # 自定义 Hooks
│   │   ├── styles/                 # 全局样式
│   │   ├── App.tsx                 # 应用入口
│   │   └── main.tsx                # 渲染入口
│   ├── package.json
│   ├── vite.config.ts
│   └── tsconfig.json
│
└── workspace/                      # 运行时工作空间
    ├── databases/                  # SQLite 数据库
    │   ├── market.db               # 行情数据（K线/指标/划线/信号）
    │   ├── fund_flow_cache.db      # 资金流向缓存
    │   ├── news_cache.db           # 新闻缓存
    │   ├── web_cache.db            # Web 抓取缓存
    │   └── akshare_cache.db        # akshare 数据缓存
    ├── sessions/                   # 会话持久化 JSON
    └── strategies/                 # 策略 YAML 文件
```

---

## Agent 能力详解

### 工具系统

Agent 通过**动态工具加载机制**管理可用工具：

**核心常驻工具**（始终可用）：
- `read_file` / `write_file` / `edit_file` — 文件操作
- `list_dir` / `glob` / `grep` — 目录与搜索
- `run_shell` — Shell 命令执行
- `run_code` — Python 代码沙箱执行
- `share_file` — 文件分享
- `update_plan` — 任务计划管理
- `web_search` / `fetch_page` — Web 搜索与页面抓取

**领域工具组**（按需激活）：
- **quant** — 行情量化分析（15 个工具）
- **fundamental** — 基本面分析（财报/估值/股东/分红）
- **macro** — 宏观经济指标
- **research** — 研报/公告/新闻/龙虎榜
- **news** — 新闻资讯聚合
- **sentiment** — 个股情绪分析编排
- **memory** — 经验记忆读写

### 意图路由

两阶段路由，兼顾速度与准确性：

1. **关键词快速路径**：用户输入命中高置信关键词组时，直接激活对应工具组，零延迟
2. **LLM 语义兜底**：关键词未达置信阈值时，调用轻量 LLM 进行语义分类（超时 4s 自动降级）

已激活的工具组在会话中保持可用，上下文压缩后重置。

### 上下文治理

- **分层优先级**：CRITICAL > HIGH > NORMAL > DISPOSABLE
- **渐进式压缩**：超过阈值时按优先级从低到高折叠历史消息
- **工具结果截断**：超长结果保留头尾摘要
- **历史折叠**：早期工具结果成对折叠为摘要
- **紧急压缩**：LLM 返回上下文超长错误时自动压缩重试

### 安全机制

- **Shell 黑名单**：禁止 `rm -rf /`、`mkfs`、`dd`、fork bomb 等
- **HITL 确认**：高风险操作需用户在 UI 上确认
- **Self-Verify**：文件写入后自动验证存在性与非空
- **循环检测**：Level 0-3 渐进式，最终强制终止并输出总结

---

## 技术指标与战法系统

### 基础技术指标

| 指标 | 说明 |
|------|------|
| MA/EMA | 移动平均线（多周期） |
| MACD | 异同移动平均 |
| RSI | 相对强弱指标 |
| BOLL | 布林带 |
| KDJ | 随机指标 |
| ATR | 平均真实波幅 |

### 高级分析

| 模块 | 说明 |
|------|------|
| **缠论** | 中枢、笔、段、一/二/三买卖点、顶底背驰 |
| **SMC** | BOS/CHoCH 结构转换、Order Block、FVG 公允价值缺口 |
| **多周期共振** | 跨时间框架趋势一致性分析 |
| **自动趋势线** | 基于摆动高低点的趋势线自动绘制 |
| **K 线形态** | 锤子线、吞没、早晨之星、十字星等形态识别与标注 |

### 特色战法检测器

| 战法 | 文件 | 说明 |
|------|------|------|
| 杯柄形态 | `cuphandle.py` | 杯身+柄部结构识别，突破检测 |
| 谐波形态 | `harmonic.py` | Gartley/Bat/Butterfly/CRAB，PRZ 区域计算 |
| 老鸭头 | `laoyatou.py` | 鸭头/鸭嘴形态，MA60 支撑判断 |
| 量柱黄金柱 | `liangzhu.py` | 黄金柱识别，量价配合分析 |
| 龙回头 | `longhuitou.py` | 主升浪后回踩企稳形态 |
| 梅开二度 | `meikaierdu.py` | 放量突破后缩量回踩再启动 |
| 旗形突破 | `qixing.py` | 旗面整理+放量突破 |
| VCP 波动收缩 | `vcp.py` | 波动率逐次收敛，pivot 突破 |
| 威科夫吸筹 | `wyckoff.py` | Spring/SOS/区间识别 |

所有战法检测器参数可通过 `workspace/pattern_params.yaml` 配置化覆盖。

---

## 策略引擎

### 声明式策略 DSL

策略以 YAML 文件声明，位于 `workspace/strategies/` 或内置 library：

```yaml
name: MACD金叉做多
indicators:
  - name: MACD
    params: { fast: 12, slow: 26, signal: 9 }
rules:
  - condition: macd_cross_up
    action: signal_long
    confidence: 0.7
```

### 划线剧本 (Playbooks)

一键批量生成技术分析划线：

| 剧本 | 说明 |
|------|------|
| `smc` | SMC 供需区/BOS/FVG |
| `levels` | 支撑压力位 |
| `trend` | 均线 + 趋势线 |
| `fib` | 斐波那契回撤 |
| `patterns` | K 线形态标注 |
| `chanlun` | 缠论中枢 + 买卖点 + 笔段 |

---

## 前端界面

### 布局结构

```
┌──────────────────────────────────────────────────────┐
│                     TopBar                            │
├──────┬─────────────────────────────┬─────────────────┤
│      │                             │                 │
│ Side │        ChatArea             │   RightPanel    │
│ bar  │   (对话 + Markdown 渲染)     │  ┌───────────┐  │
│      │   (ECharts 图表自动渲染)     │  │ MarketView│  │
│ 会话 │   (Mermaid 图表渲染)         │  │ (K线+划线) │  │
│ 列表 │                             │  ├───────────┤  │
│      │                             │  │ Analysis  │  │
│      │                             │  │ Sentiment │  │
│      ├─────────────────────────────┤  └───────────┘  │
│      │        InputArea            │                 │
└──────┴─────────────────────────────┴─────────────────┘
```

### 核心交互

- **对话式分析**：自然语言描述需求，Agent 自动调用工具链
- **实时流式输出**：LLM 推理过程 + 工具调用 + 结果实时呈现
- **交互式图表**：`chart` 代码块自动渲染为 ECharts 交互图表
- **K 线划线**：Agent 分析结果自动同步到右侧 MarketView 面板
- **行情面板联动**：切换股票自动同步 K 线、指标、分析结果
- **HITL 确认**：高风险操作在 UI 弹出确认对话框
- **设置面板**：运行时调整 LLM 模型、温度、Agent 参数等

### 界面截图

#### K 线行情分析

![K线行情分析](docs/images/kline.png)

#### 基本面分析

![基本面分析](docs/images/基本面.png)

#### 情绪分析

![情绪分析](docs/images/情绪.png)

---

## WebSocket 协议

### 客户端 → 服务端

```json
{"type": "message", "content": "用户输入"}
{"type": "stop"}
{"type": "compress"}
{"type": "confirm", "request_id": "...", "decision": "approve|reject"}
```

### 服务端 → 客户端

| 事件类型 | 说明 |
|----------|------|
| `reasoning_delta` / `content_delta` | 流式推理/内容片段 |
| `stream_end` | 流式输出结束 |
| `tool_call` / `tool_result` | 工具调用与结果 |
| `confirmation_request` | HITL 确认请求 |
| `usage` | Token 用量统计 |
| `warning` | 警告信息 |
| `context_compressed` | 上下文压缩通知 |
| `analysis_result` | 行情分析结果（划线/标注/信号） |
| `market_snapshot` | K 线数据快照 |
| `done` | 对话轮次完成 |
| `error` | 错误信息 |

---

## 开发指南

### 后端开发

```bash
cd owli-financial-server

# 安装依赖
uv sync

# 运行测试
uv run pytest tests/

# 启动服务（开发模式）
uv run owli-financial --web --host 127.0.0.1 --port 8000
```

### 前端开发

```bash
cd owli-financial-frontend

# 安装依赖
npm install

# 启动开发服务器（热重载）
npm run dev

# 构建生产版本
npm run build

# 运行测试
npm run test

# 代码检查
npm run lint
```

### 添加新工具

1. 继承 `Tool` 基类，实现 `name`、`description`、`parameters`、`run()` 方法
2. 在对应模块的 `register_xxx_tools()` 中注册到 `ToolRegistry`
3. 如需动态加载，在 `intent_router.py` 的 `TOOL_GROUPS` 中添加所属工具组

### 添加新战法检测器

1. 在 `market/indicators/` 下创建新模块
2. 实现检测逻辑，返回标准化结果（phase/stop/target/trigger）
3. 在 `indicators/snapshot.py` 中注册到指标快照
4. 在 `tools.py` 的 `analyze_symbol` 中添加多空因子汇总
5. 可选：在 `workspace/strategies/` 添加对应 YAML 策略文件

---

## 免责声明

本工具仅供学习与研究使用，所有分析结果与交易信号均基于历史数据与技术指标，**不构成任何投资建议**。金融市场有风险，投资需谨慎。任何基于本工具做出的投资决策，责任由用户自行承担。
