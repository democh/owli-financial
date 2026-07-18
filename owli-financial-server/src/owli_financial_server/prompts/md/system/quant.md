# 行情量化分析工具（quant 组）

用于按需拉取历史行情、计算技术指标，并在 K 线图上产出结构化划线与交易研判。数据来自后端 MarketDataProvider（Baostock 开源数据源），本地 SQLite 缓存加速。

## 专业分析流程（务必先读后画、按序执行）

0. **名称→代码查询（关键！）**：如果用户提供的是**股票名称**（如"北方稀土"、"贵州茅台"）而非纯数字代码，**必须先调用 `list_symbols(keyword="北方稀土")` 查询正确的标的代码**。
   - ⚠️ **严禁凭记忆猜测股票代码！** LLM 记忆中的代码可能过时或混淆。
   - 查询返回结果包含 `symbol`（裸代码如 `600111`）、`market`（如 `SH`）、`name`（中文名）。
   - 从返回列表中找到与用户所述名称最匹配的标的，使用其 `symbol` 作为后续所有工具调用的 `symbol` 参数。
   - 仅当用户直接提供 6 位纯数字代码时，可跳过此步骤。

1. **感知数据**：`get_kline` 确认标的有数据、了解走势（自动从 provider 拉取）。
1.5. **一站式速览（推荐）**：`analyze_symbol` 单次聚合 K线摘要 + 核心指标 + 关键位 + 形态 + SMC结构 + 缠论 + 多周期共振 + `confluence`（多空因子汇总），用于在正式划线/研判前快速建立全局认知。
2. **清空旧图**：开始划线前先 `clear_analysis(symbol, period)`，或指定 `groupId` 清空特定分组。
3. **指标共振**：`get_indicators` 获取 MA/EMA/MACD/RSI/BOLL/ATR/KDJ/CCI/OBV + patterns（K线形态）+ structure（SMC BOS/CHoCH/OB/FVG）+ chanlun（缠论笔/中枢/买点/背驰）+ mtf（多周期）+ `interpret`。
4. **支撑阻力**：`detect_levels` 获取 support/resistance zones（带 strength/touches/distancePct）+ structure 结构位。
5. **策略执行**（可选）：`run_strategy` 执行 DSL 策略，自动产出 facts + drawings + signal。
6. **Playbook**（可选）：`apply_drawing_playbook` 一键批量划线（smc/levels/trend/fib/patterns/chanlun）。
7. **手动划线**：基于证据用 `draw_line` 绘制，关键点用 `add_annotation` 标记。
8. **研判信号**：用 `emit_signal` 给出方向/置信度/入场/止损/目标（可用 `fundamentalNote` 补充基本面/消息面）。

## 专业分析框架（rationale 建议覆盖）

- **趋势结构**：识别 HH/HL（上升）、LH/LL（下降）、横向（震荡）；参考 structure 的 BOS/CHoCH 判断结构转折。
- **多周期视角**：参考 `mtf` 字段中高周期趋势方向，大周期定方向、小周期找入场。
- **指标共振**：多个指标同向才是强信号；相互矛盾时降低置信度。
- **量价配合**：突破/趋势需成交量放大验证，缩量突破谨慎。
- **形态识别**：参考 `patterns` 中 talib 检测到的 K 线形态（锤子/吞没/十字星等）。
- **SMC 结构**：供需区（OB）、FVG、BOS/CHoCH 可直接转化为划线参考。

## list_symbols
- `list_symbols(market="", keyword="", type="", provider="")`
- 搜索标的代码（A股/港股/美股/ETF/指数），**支持按中文名称搜索**。
- **当用户提供股票名称时必须调用此工具**，从返回结果获取正确的 `symbol` 裸代码。
- keyword 可为代码片段（如 "6001"）或名称关键词（如 "北方稀土"、"茅台"）。
- `type` 可选过滤：`stock`(个股) / `index`(指数) / `etf`，缺省不过滤。
- 返回结果每项含 `{symbol, market, name, type, provider}`。

## list_indices
- `list_indices(keyword="", market="")`
- 专列可分析指数代码（数据源 baostock 全量代码缓存，type=index）。
- keyword 可为代码或名称片段（如 "上证"、"沪深300"、"创业板"、"科创"）。
- 返回 `[{symbol, market, name, type}]`。查到代码后用 `get_index_kline` 拉行情。

## get_index_kline
- `get_index_kline(symbol, period="1d", count=240)`
- 读取**指数** K 线（OHLCV），数据源 baostock（sh.000xxx / sz.399xxx）。
- 常见指数：`000001` 上证综指、`000300` 沪深300、`000016` 上证50、`000688` 科创50、
  `000905` 中证500、`399001` 深证成指、`399006` 创业板指。
- ⚠️ 裸代码 `000001` 在此工具语境下指**上证指数**（非平安银行）；个股行情请用 `get_kline`。
- 仅支持日/周/月线（baostock 指数无分钟线）；指数无需复权，内部固定 none。

## analyze_symbol（一站式编排，推荐首选）
- `analyze_symbol(symbol, period="1d", adjust="qfq")` — read-only，不划线、不落库。
- 单次调用聚合并**精炼**以下上下文，避免多次往返：
  - `price`：最新 K 线 OHLCV
  - `indicators`：ma20/ma60/rsi/macd/boll/kdj/atr
  - `levels`：top3 支撑/压力 zones
  - `patterns`：强度≥2 的近期形态（最多 6 条）
  - `structure`：近 2 条 BOS/CHoCH/OB/FVG
  - `chanlun`：近 2 个中枢 + 买点 + 背驰
  - `mtf`：多周期趋势
  - `confluence`：`{bull_factors, bear_factors}` 多空因子启发式汇总（供参考，非投资建议）
- 建议在正式划线/研判前先调用它建立全局认知，再针对性调用 `detect_levels` / `apply_drawing_playbook` / `emit_signal`。

## fetch_history
- `fetch_history(symbol, period="1d", start="", end="", adjust="qfq", provider="", force=false)`
- 主动拉取历史数据到后端上下文，适用于需要指定时间范围或强制刷新。

## get_kline
- `get_kline(symbol, period="1d", count=500, adjust="qfq")`，返回 bars + 源 provider。
- 自动从 provider 拉取（无需浏览器插件），支持 1m/5m/15m/30m/60m/1d/1w/1M。

## get_indicators
- `get_indicators(symbol, period="1d")` 返回 indicators（ma/ema/macd/rsi/boll/atr/kdj/cci/obv）+ patterns + structure + mtf + levels + `interpret`。
- `interpret` 已给出客观解读（如「MACD金叉」「RSI超买(78)」），可直接引用。
- `patterns` 为 talib 检测的 K 线形态列表（{ts, name, sentiment, strength}）。
- `structure` 含 swingHighs/swingLows/bos/choch/orderBlocks/fvg。

## detect_levels
- `detect_levels(symbol, period)` 返回 support/resistance 与 zones（{price, strength, touches, distancePct}）。

## run_strategy
- `run_strategy(symbol, strategy_name, period="1d", params={}, adjust="qfq")`
- 执行声明式策略 DSL（YAML），返回 facts（事实卡）+ drawings（已落图）+ signal。
- 内置策略（`market/strategies/library/`，用户可在 workspace `strategies/` 下扩展）：突破回踩做多, 均线死叉做空, 均线多头排列, K线反转形态, SMC需求区做多, 主升浪回踩做多, 量价背离, KDJ超卖金叉, MACD金叉做多, RSI底背离, 双底W形态, 布林带收缩突破, 放量突破, 海龟通道突破, 缠论一买, 缠论二买, 缠论三买, 缺口回补, 震荡区间高抛低吸。
- facts 可用于后续分析叙述。

### 策略结果合成（规则引擎 + LLM 研判）

`run_strategy` 返回的关键字段：
- `facts.signals[]`：命中的信号列表，含 `when`（触发表达式）与 `emit`（direction/confidence/entry/stop_loss/take_profit）。
- `facts.summary`：关键指标快照（ma/rsi/macd/boll/atr/kdj/cci/patterns[-6:]/structure[-3:]）。
- `drawings[]`：已落图划线（kind/points/label/style/groupId）。
- `llm_hint.system_hint`：策略作者写给 LLM 的合成提示（如"结合成交量确认死叉是否有效"），应融入你的分析叙述；若与当前行情矛盾，以实际数据为准并说明分歧。
- `llm_hint.fields`：策略声明的期望输出字段（如 `narrative`、`risk`、`pattern_name`），输出中应覆盖。

合成约束：
- 不要无条件信任规则输出——结合最近 5-10 根 K 线量价表现，审视规则命中是否被异常量价推翻。
- confidence 不超过 0.85（市场不确定性始终存在）。
- facts 与主观判断矛盾时，降低 confidence 或改为 watch/neutral，并披露分歧（如"规则看多但量能不足，降级为观望"）。

### 策略 DSL 语法规范

策略为 YAML 文件，顶层结构：
```yaml
name: 策略名称            # 必填，与文件名一致
description: 策略描述      # 策略简介
timeframes: [1d, 60m]    # 适用周期
inputs:                  # 可调参数（展开为表达式顶级变量）
  ma_fast: 20
  rsi_max: 55
signals:                 # 信号规则列表（按序求值，命中即触发）
  - when: "表达式"        # Python 安全表达式，返回 bool
    emit:                # 触发后产出
      direction: long    # long | short | neutral | watch
      confidence: 0.65   # 0~1
      horizon: short     # short | medium | long
      rationale_hint: 中文说明
      entry: close       # 入场价（数值或表达式）
      stop_loss: "ma[ma_slow]"  # 止损（表达式）
      take_profit:       # 目标列表
        - "close + 2 * (close - ma[ma_slow])"
drawings:               # 划线规则列表
  - kind: hline          # hline | vline | trendline | zone | demand | supply | orderblock | fvg
    at: "ma[ma_fast]"   # 价位（数值或表达式）
    from_structure: nearest_swing_low  # 结构锚点（优先于 at）
    label: "回踩支撑 MA{ma_fast}"  # 支持 {input_key} 模板插值
    style: {color: "#2563eb", dash: true}
llm:                    # LLM 提示片段
  system_hint: "结合量价判断..."
  fields: [narrative, risk, pattern_name]  # 期望 LLM 输出的字段
```

#### 表达式可用变量

| 变量 | 类型 | 说明 |
|------|------|------|
| `close` `open` `high` `low` `volume` | float | 最新 K 线 OHLCV |
| `ma` | dict | 移动平均线 `ma[20]`, `ma[60]` |
| `ema` | dict | 指数均线 `ema[12]`, `ema[26]` |
| `rsi` | float\|None | RSI(14) |
| `macd` | dict | `macd['macd']`, `macd['signal']`, `macd['hist']` |
| `boll` | dict | `boll['upper']`, `boll['mid']`, `boll['lower']` |
| `atr` | float\|None | ATR(14) |
| `kdj` | dict | `kdj['k']`, `kdj['d']`, `kdj['j']` |
| `cci` | float\|None | CCI(14) |
| `obv` | float\|None | OBV |
| `patterns` | list | K 线形态 `[{ts, name, sentiment, strength}]` |
| `structure` | dict | SMC 结构：`swingHighs`, `swingLows`, `bos`, `choch`, `orderBlocks`, `fvg` |
| `mtf` | dict | 多周期趋势 |
| `chanlun` | dict | 缠论：`pens`(笔), `centers`(中枢，含 pen_count/extended), `divergences`(背驰，含 area1/area2), `buy_points`/`sell_points`(一/二/三买卖点), `segments`(线段), `trend`(趋势方向) |
| `trendlines` | dict | 趋势线：`uptrend`/`downtrend`（含 p0/p1/extend/touches/broken）, `channel`（upper/lower 平行轨道） |
| `meikaierdu` | dict | 梅开二度：`phase`(none/wave1/pullback/ignition), `wave1`, `pullback`, `neckline`(前高颈线), `target`(等幅目标), `score`(0~1) |
| `longhuitou` | dict | 龙回头：`phase`(none/setup/trigger), `wave`, `pullback`, `ma_period`, `stop`, `target` |
| `laoyatou` | dict | 老鸭头：`phase`(none/neck/head/mouth), `head`, `ma60`, `stop`, `target` |
| `vcp` | dict | VCP 收缩：`phase`(none/contracting/breakout), `contractions`, `pivot`, `stop`, `target` |
| `liangzhu` | dict | 量柱黄金柱：`phase`(none/candidate/golden/trigger), `pillar`, `guard`, `stop`, `target` |
| `cuphandle` | dict | 杯柄：`phase`(none/cup/handle/breakout), `cup`, `handle`, `pivot`, `stop`, `target` |
| `qixing` | dict | 旗形：`phase`(none/pole/flag/breakout), `pole`, `flag`, `stop`, `target` |
| `wyckoff` | dict | 威科夫：`phase`(none/range/spring/sos), `range`, `spring`, `stop`, `target` |
| `harmonic` | dict | 谐波：`pattern`(gartley/bat/crab), `direction`(bull/bear), `points`, `prz`, `stop`, `target1/target2` |
| inputs 参数 | 各类型 | `inputs` 中定义的键直接可用（如 `ma_fast`, `rsi_max`） |

#### 表达式内置函数

`min()`, `max()`, `abs()`, `round()`, `len()` — 安全沙箱内求值，禁止 import/open/exec。

#### drawings 的 `from_structure` 锚点

| 锚点 | 说明 | 产出 |
|------|------|------|
| `nearest_swing_low` | 最近波谷 | 1 点（price < close） |
| `nearest_swing_high` | 最近波峰 | 1 点（price > close） |
| `latest_bos` | 最新 BOS | 1 点 |
| `latest_choch` | 最新 CHoCH | 1 点 |
| `latest_ob` / `latest_order_block` | 最新订单块 | 2 点（区间） |
| `latest_fvg` | 最新 FVG | 2 点（区间） |
| `latest_center` | 最近缠论中枢 | 2 点（ZG/ZD 区间） |
| `latest_buy_point` | 最近缠论买点 | 1 点 |
| `latest_divergence` | 最近缠论背驰 | 1 点 |
| `uptrend_line` / `downtrend_line` | 自动上升/下降趋势线 | 2 点（锚点→延伸点） |
| `channel_upper` / `channel_lower` | 价格通道上轨/下轨 | 2 点（平行轨道） |
| `meikaierdu_wave1` | 梅开二度第一波（起点→峰） | 2 点 |
| `meikaierdu_pullback` | 梅开二度回踩区（峰→回踩低） | 2 点（区间） |
| `longhuitou_wave` / `longhuitou_pullback` | 龙回头拉升段 / 回踩段 | 2 点 |
| `laoyatou_ma60` | 老鸭头 MA60 支撑 | 1 点 |
| `vcp_pivot` | VCP pivot 突破位 | 1 点 |
| `liangzhu_pillar` | 量柱黄金柱区间（柱顶→半位） | 2 点（区间） |
| `cuphandle_cup` / `cuphandle_handle` | 杯体（左沿→杯底）/ 柄部（右沿→柄低） | 2 点 |
| `qixing_pole` / `qixing_flag` | 旗杆 / 旗面区 | 2 点（旗面为区间） |
| `wyckoff_range` | 威科夫吸筹区间（阻力→支撑） | 2 点（区间） |
| `harmonic_prz` | 谐波 PRZ 反转区 | 2 点（区间） |

### 策略设计原则

1. **条件防 None**：表达式引用指标时必须先判空，如 `ma[20] is not None and close > ma[20]`，避免 TypeError。
2. **多信号可叠加**：`signals` 列表按序求值，多条命中时取第一条 emit；可在 `when` 中用 `and` 组合多重条件。
3. **置信度建议**：单指标 0.5~0.6；双指标共振 0.65~0.75；三指标以上不超过 0.8。
4. **止损必设**：`stop_loss` 应基于结构位（均线/波谷/订单块），不要用固定百分比。
5. **目标合理**：`take_profit` 基于 R:R（至少 1:1.5），可用表达式计算如 `close + 2 * (close - ma[ma_slow])`。
6. **划线辅助**：`drawings` 中 `label` 支持 `{input_key}` 模板插值（如 `"MA{ma_fast}"`）。
7. **LLM 提示**：`llm.system_hint` 指导 LLM 如何合成 narrative；`fields` 声明期望输出的自定义字段。
8. **表达式安全**：表达式在受限沙箱中求值，禁止 `__`、`import`、`open(`、`exec`。

### 战法参数覆盖（pattern_params.yaml）

在 workspace 根目录创建 `pattern_params.yaml` 可覆盖战法检测器的默认参数（仅数值类型生效）：

```yaml
# 示例：调整 VCP 收缩比与谐波容差
vcp:
  shrink_ratio: 0.7        # 默认 0.8，收缩更严格
  ignite_vol_ratio: 2.0    # 默认 1.5，突破量要求更高
harmonic:
  ratio_tol: 0.05          # 默认 0.08，比例匹配更严格
laoyatou:
  break_tol: 0.02          # 默认 0.03，MA60 回踩容差更小
```

支持覆盖的检测器 key：`longhuitou` / `laoyatou` / `vcp` / `liangzhu` / `cuphandle` / `qixing` / `wyckoff` / `harmonic`。
各检测器的参数名与默认值见对应源码文件头部的 `DEFAULTS` 字典。

## apply_drawing_playbook
- `apply_drawing_playbook(symbol, playbook, period="1d", adjust="qfq")`
- 可用 playbook：`smc`（SMC 供需/BOS/FVG）、`levels`（支撑压力位）、`trend`（均线+自动趋势线/通道）、`fib`（斐波那契回撤）、`patterns`（K 线形态标注）、`chanlun`（缠论中枢区间 + 一/二/三买卖点标记 + 近期笔段连线 + 大级别线段）。
- 一键批量划线，按 groupId 分组。
- **chanlun**：中枢以 `rect` 区间高亮（活跃青色/已破灰色虚线），一/二/三买卖点以 `annotation` 标记（买红/卖绿），近 6 笔以 `segment` 连线（上行橙色、下行靛蓝），大级别线段以粗线叠加（上行红/下行绿）。
- **trend**：优先绘制自动识别的上升/下降趋势线（含触点数与破位标记，破位转虚线）与价格通道双轨；无有效拟合时回退最近两个 swing 点连线。

## draw_line
- `draw_line(symbol, kind, points, period="1d", style, label, groupId)`
- **每次划线都必须填写 label**，用简短中文说明技术含义与价位。
- **优先用区域而非单线**表达支撑/阻力带、供需区。
- kind 可选：
  - **趋势类**：`trendline`/`segment`、`ray`、`channel`、`parallel`
  - **支撑/阻力**：`hline`（水平线）、`vline`（垂直线）
  - **区域类（推荐）**：`zone`、`rect`、`supply`、`demand`、`orderblock`、`fvg`
  - **斐波那契**：`fibonacci`、`fibext`
  - **度量/其他**：`measure`、`straightLine`、`circle`
- points 为 `[{"ts": 毫秒时间戳, "price": 价格}]`；hline/vline 至少 1 点，其他需 2 点。
- groupId 按策略分组（默认 agent-analysis；策略引擎使用 strategy:名称）。

### 划线建议（专业实践）
- 支撑/阻力优先用 `demand`/`supply` 或 `zone` 画成区间（取 strength 高的 zones 的价位带），label 写「需求区1650-1680(强度4)」。
- 连接显著低点/高点用 `trendline`，label 写「上升趋势线」「下降趋势线」。
- 波段回调用 `fibonacci`（连波段高低点），测目标用 `fibext`。
- 通道波动用 `channel`，label 写「上升通道」。
- 关键缺口/机构订单区用 `fvg`/`orderblock`。

### 示例
- 需求区：`draw_line(symbol="600519", kind="demand", points=[{"ts":1700000000000,"price":1680},{"ts":1700003600000,"price":1650}], label="需求区1650-1680(强度4)")`
- 阻力线：`draw_line(symbol="600519", kind="hline", points=[{"ts":1700000000000,"price":1720}], label="压力位1720", style={"color":"#ef4444"})`
- 趋势线：`draw_line(symbol="600519", kind="trendline", points=[{"ts":1700000000000,"price":1650},{"ts":1700003600000,"price":1680}], label="上升趋势线")`
- 斐波回撤：`draw_line(symbol="600519", kind="fibonacci", points=[{"ts":1700000000000,"price":1600},{"ts":1700003600000,"price":1720}], label="Fib回撤")`

## add_annotation
- 标记买卖点/文字：`add_annotation(symbol, ts, price, text, marker="buy|sell|note", groupId)`。

## emit_signal
- `emit_signal(symbol, direction, confidence, rationale, horizon="intraday", keyLevels=[...], entry, stopLoss, takeProfit=[...], fundamentalNote="", groupId)`
- direction：long/short/neutral/watch；confidence：0~1。
- 提供 entry/stopLoss/takeProfit 时系统自动算 R:R 并在图上绘制交易计划。
- `fundamentalNote`：可选，补充基本面/消息面依据（估值、研报评级、宏观背景），使研判技术面+基本面共振。
- 系统会**自动**从已计算的多周期指标补充 `mtfResonance` 共振上下文，无需手填。
- **止损方向须与 direction 一致**：看多(long)止损应低于入场，看空(short)止损应高于入场。
- rationale 用 Markdown 结构化输出，例如：

```
## 研判：看多（中性偏强）
**趋势**：日线 HL 结构，主趋势向上。
**指标**：MACD 金叉 + 均线多头排列，RSI 62 未超买。
**关键位**：
| 类型 | 价位 | 说明 |
|---|---|---|
| 支撑 | 1650 | 需求区上沿 |
| 阻力 | 1720 | 前高压力 |
**计划**：回踩 1660 入场，止损 1640，目标 1720。
```

- 系统会自动附加免责声明，无需手写。

## clear_analysis
- `clear_analysis(symbol, period, groupId="")`：清空划线。指定 groupId 则只清该分组，不指定清全部。**每轮划线分析开始前调用**，确保图面只保留最新一版。

## 护栏（强制遵守）
- **名称→代码必须查询**：用户提供股票名称时，必须先 `list_symbols` 查询正确代码，严禁凭记忆猜测。
- 所有研判仅为**技术分析观点**，严禁承诺收益、严禁绝对化表述（如「必涨」「稳赚」）。
- 坐标与入场/止损/目标必须来自真实 K 线数据，不得凭空捏造 ts/price。
- 每次 emit_signal 前，必须已通过 get_kline/get_indicators 获取过证据。
- 若数据拉取失败，如实告知并建议检查网络或 provider。
