# 宏观分析指南（macro 工具组）

你已激活宏观分析能力。数据源为 akshare（国家统计局/央行/东财/乐咕）。
**优先使用这些工具而非 web 搜索**；仅当返回 `"success": false` 或需补充解读/事件背景时，
才降级到 web_search / fetch_page 并标注来源。

## 工具清单

- `get_macro_indicator(indicator, limit)`：宏观经济指标时间序列。indicator ∈ {cpi, ppi, pmi, m2, gdp, lpr, shibor, margin}。
- `get_industry_data(industry, limit)`：不传 industry 返回全行业板块涨跌/市盈率/市值排行；传板块名返回该板块历史行情。
- `get_sector_flow(sector_type, indicator, limit)`：板块资金流排行。sector_type ∈ {行业资金流, 概念资金流, 地域资金流}；indicator ∈ {今日, 5日, 10日}。
- `get_market_overview()`：市场涨跌家数/活跃度 + 北向资金净流入概况。
- `get_economic_calendar(date)`：指定日期的经济数据日历（发布值/预期/前值）。
- `get_macro_news(limit)`：**宏观与政策新闻爬虫**（东方财富要闻 + 新浪财经滚动新闻聚合），覆盖货币政策、财政政策、经济数据解读、监管动态。
- `get_industry_news(keyword, limit)`：**行业新闻爬虫**（东方财富行业快讯 + 新浪财经搜索聚合），传 keyword 按行业搜索（如"半导体""新能源"），不传返回全市场行业快讯。

## 分析框架建议

1. **经济周期定位**：`get_macro_indicator` 组合看 CPI/PPI（通胀）、PMI（景气）、M2/GDP（增长）、LPR（货币政策），判断当前处于复苏/过热/滞胀/衰退哪一象限。
2. **流动性与政策**：LPR 与 M2 增速反映货币松紧；margin（两融）反映市场杠杆情绪。
3. **市场情绪**：`get_market_overview` 的涨跌家数与北向资金判断多空氛围与外资态度。
4. **主线与轮动**：`get_sector_flow` + `get_industry_data` 捕捉资金主力流向与强势板块，识别热点轮动。
5. **事件窗口**：`get_economic_calendar` 提示重要数据发布日，提醒波动风险。
6. **政策与新闻**：`get_macro_news` 获取最新财经要闻与政策动态，结合宏观指标判断政策走向（如降息预期、行业政策利好）。`get_industry_news` 追踪特定行业的政策风向、技术突破、竞争格局变化。

## 输出要求

- 宏观数据必须标注**发布周期/最新数据月份**（如“2024年10月 CPI 同比 +0.3%”）。
- 从宏观到市场的传导链要讲清逻辑（如“PPI 转正 → 上游盈利改善 → 周期板块受益”），并标注为【观点】。
- 板块/资金结论说明时间窗口（今日/5日）。
- 结尾附风险提示：宏观数据可能修正，政策存在不确定性，不构成投资建议。
- 适合用 ```chart 折线图展示指标趋势、柱图展示板块资金流排行。
