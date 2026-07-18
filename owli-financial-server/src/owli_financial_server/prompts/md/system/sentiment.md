# 个股情绪分析（sentiment）

## 定位

`analyze_sentiment` 是**情绪面一站式编排工具**，单次调用聚合资金面情绪 + 量价情绪 + 龙虎榜情绪 + 新闻舆情情绪，产出结构化情绪简报（评分/标签/一句话结论 + 分块明细）。

适合用户问「分析一下情绪/资金面/市场热度/舆情」时首调，快速建立情绪面全局认知。

## 输出结构

```
summary: { score(0-100), grade, tags[], verdict }
fund_flow: { main_net, main_net_pct, huge_order_net, big_order_net, consecutive_days, trend, total_5d_main_net }
volume_price: { close, change_pct, change_5d_pct, volume_ratio, consecutive_up, consecutive_down, limit_up_count, limit_down_count }
dragon_tiger: { listed, recent_count, net_buy, recent[] } | null
news_sentiment: { total, positive, negative, neutral, score(-1~1), hot_keywords[], recent[] }
risks[]
```

## 评分逻辑

- 资金面 35 分：主力净流入/流出 + 连续性 + 超大单大单
- 量价 25 分：涨跌幅 + 量比 + 连涨连跌 + 涨跌停
- 龙虎榜 20 分：上榜次数 + 净买入
- 新闻舆情 20 分：正面占比 + 情绪分

等级：情绪亢奋(≥70) / 情绪偏热(55-69) / 情绪中性(40-54) / 情绪偏冷(25-39) / 情绪冰点(<25)

## 与其他工具的区别

- `analyze_symbol`（quant 组）：纯技术面（K线/指标/形态/缠论），不含情绪面
- `analyze_sentiment`（sentiment 组）：情绪面一站式（资金/量价/龙虎榜/舆情），不含技术指标

## 免责声明

评分与标签为启发式聚合，仅供参考，不构成任何投资建议，市场有风险。
