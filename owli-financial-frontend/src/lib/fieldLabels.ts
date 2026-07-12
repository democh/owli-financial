/**
 * 字段中文标签字典
 *
 * 分析数据（基本面 / 宏观 / 研报）来自 akshare 多个数据源，列名中英混杂：
 * - 东财系接口多为中文列名（如 涨跌幅 / 最新价），无需翻译；
 * - 新浪 / 央行 / 部分接口返回英文或技术列名（如 TRADE_DATE / LPR1Y / pctChg）。
 *
 * 本字典把常见英文 / 技术列名归一化为中文展示标签，供 AnalysisDataView 统一渲染。
 * 命中规则：先精确匹配（区分大小写不敏感的规范化 key），未命中再走后缀 / 关键词兜底，
 * 最终回退到原始列名（东财中文列名直接原样展示）。
 */

// 规范化：去空白、转小写、去分隔符，便于宽松匹配（TRADE_DATE / tradeDate / trade date → tradedate）
function normKey(key: string): string {
  return key.trim().toLowerCase().replace(/[\s_\-./]+/g, '')
}

// 精确标签表（key 经 normKey 规范化）
const LABELS: Record<string, string> = {
  // ── 通用标识 ──
  date: '日期',
  tradedate: '交易日期',
  reportdate: '报告期',
  time: '时间',
  datetime: '时间',
  code: '代码',
  symbol: '代码',
  stockcode: '股票代码',
  name: '名称',
  stockname: '股票名称',
  shortname: '简称',
  item: '项目',
  value: '数值',
  unit: '单位',
  type: '类型',
  category: '类别',
  rank: '排名',
  index: '序号',
  industry: '所属行业',
  sector: '板块',
  concept: '概念',

  // ── 行情 / 价格 ──
  open: '开盘价',
  close: '收盘价',
  high: '最高价',
  low: '最低价',
  price: '最新价',
  latestprice: '最新价',
  preclose: '昨收价',
  volume: '成交量',
  vol: '成交量',
  amount: '成交额',
  turnover: '换手率',
  turnoverrate: '换手率',
  change: '涨跌额',
  changeamount: '涨跌额',
  changepct: '涨跌幅(%)',
  pctchg: '涨跌幅(%)',
  pctchange: '涨跌幅(%)',
  pchg: '涨跌幅(%)',
  chg: '涨跌额',
  amplitude: '振幅(%)',

  // ── 估值 / 财务指标 ──
  pe: '市盈率',
  pettm: '市盈率(TTM)',
  pet0: '静态市盈率',
  pedynamic: '动态市盈率',
  pb: '市净率',
  ps: '市销率',
  psttm: '市销率(TTM)',
  peg: 'PEG',
  roe: '净资产收益率(%)',
  roa: '总资产收益率(%)',
  eps: '每股收益',
  bps: '每股净资产',
  grossmargin: '毛利率(%)',
  netmargin: '净利率(%)',
  netprofit: '净利润',
  revenue: '营业收入',
  totalrevenue: '营业总收入',
  dividendyield: '股息率(%)',
  dividend: '分红',
  marketcap: '总市值',
  totalmv: '总市值',
  circmv: '流通市值',
  floatmarketcap: '流通市值',

  // ── 资金流 ──
  netinflow: '主力净流入',
  mainnetinflow: '主力净流入',
  netinflowrate: '主力净流入占比(%)',
  superinflow: '超大单净流入',
  biginflow: '大单净流入',
  midinflow: '中单净流入',
  smallinflow: '小单净流入',

  // ── 宏观指标 ──
  lpr1y: '1年期LPR(%)',
  lpr5y: '5年期LPR(%)',
  rate1: '短期贷款利率(%)',
  rate2: '中长期贷款利率(%)',
  latest: '今值',
  forecast: '预测值',
  previous: '前值',
  yoy: '同比(%)',
  mom: '环比(%)',
  cpi: 'CPI',
  ppi: 'PPI',
  pmi: 'PMI',
  gdp: 'GDP',
  m2: 'M2',
}

// 后缀 / 关键词兜底（按顺序命中；针对宽松场景，如 xxx_pct、xxx率）
const SUFFIX_RULES: Array<[RegExp, (m: RegExpMatchArray) => string]> = [
  [/^(.*)(pct|pchg|pctchg)$/i, () => '涨跌幅(%)'],
  [/^(.*)(rate|ratio)$/i, () => '比率(%)'],
]

const cache = new Map<string, string>()

/** 返回字段的中文展示标签；未命中则原样返回（东财中文列名保持不变）。 */
export function labelFor(key: string): string {
  if (!key) return key
  const cached = cache.get(key)
  if (cached !== undefined) return cached

  const nk = normKey(key)
  let label = LABELS[nk]

  if (label === undefined) {
    // 已经是中文（含 CJK 字符）→ 直接沿用原列名
    if (/[\u4e00-\u9fa5]/.test(key)) {
      label = key
    } else {
      for (const [re, fn] of SUFFIX_RULES) {
        const m = key.match(re)
        if (m) { label = fn(m); break }
      }
    }
  }

  const result = label ?? key
  cache.set(key, result)
  return result
}

/** 8 位日期串（YYYYMMDD）转可读格式 YYYY-MM-DD；非日期原样返回。 */
export function prettyDateHeader(key: string): string {
  const m = key.match(/^(\d{4})(\d{2})(\d{2})$/)
  if (m) return `${m[1]}-${m[2]}-${m[3]}`
  return key
}
