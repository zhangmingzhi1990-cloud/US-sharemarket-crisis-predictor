# 美股回调指数 — Auto

手机优先的 GitHub Pages 实验性风险仪表盘，把两个时间尺度放在一起：**长期指数**（大趋势，0–10 分）和**两周回调概率**（短期，分大盘、科技股、AI 芯片）。指数尚未通过预测能力验证，不应单独用于交易决策。

## 自动更新

`.github/workflows/update-data.yml` 每小时运行一次：

1. 抓取股票 / ETF 行情
2. 抓取宏观数据（官方公开来源，不需要 key）
3. 计算各信号 0–10 分
4. 写入 `data/latest.json`
5. 追加 `data/history.json`
6. 自动 commit 回仓库

网页每 5 分钟重新读取 `latest.json`。

## 历史回测

`.github/workflows/update-backtest.yml` 每天重算 `data/backtest.json`。脚本从 Nasdaq 获取 SPY、QQQ、HOOD、ARKK、SMH、XBI、IWM、RSP 的历史日收盘价，从下文的官方来源获取全部宏观因子的历史观测值，沿用 `scripts/update_data.py` 的 11 因子评分规则逐日重建指数（不使用当前手动覆盖）。网页将指数与首日归一化为 100 的 SPY 并列显示。

为避免明显的未来数据泄漏，日度宏观因子假设滞后 1 天、油价滞后 3 天、核心 CPI 滞后 45 天后才可使用。核心 CPI 同比按去年同月计算；BLS 未公布 2025 年 10 月数据，因此 2026 年 10 月没有同比，沿用 9 月读数。真实历史发布时间并未逐项重建，宏观历史值也可能已经修订，所以这仍是回溯近似，不是严格的 point-in-time 回测。

预测检验分别查看指数与未来 5、10、20 个交易日收益率及最大收盘跌幅的相关性，以及识别未来 ≥5% 跌幅的 AUC、≥7 分后的事件比例。未来窗口重叠，样本并非独立；模型权重和阈值是在样本期后制定，也不能把回测当作样本外验证。详情和每日因子分数见 `data/backtest.json`。

## 两周回调预测

`scripts/short_term.py` 预测未来 10 个交易日内，收盘价比当天低一定幅度以上的概率。三个板块各有一个模型：

- 大盘 SPY：跌 3% 以上
- 科技股 QQQ：跌 5% 以上
- AI 芯片 SMH：跌 5% 以上

三个模型用同样的六个指标，波幅、RSI 和均线取各自的走势：

- 技术面（权重约三分之二到五分之四）：波动率指数（大盘用 VIX，科技股和 AI 芯片用 VXN）、14 日平均波幅、RSI(14)、相对 50 日均线
- 大趋势（其余权重）：2 年期美债减联邦基金实际利率、油价 20 个交易日变化

方法是带惩罚项的逻辑回归，每年 1 月只用之前的数据重新训练，因此历史概率都是当时能算出来的。科技股和 AI 芯片从 2001 年开始训练、从 2006 年开始检验；大盘从 2009 年开始训练、从 2014 年开始检验。油价按 EIA 每周三发布的节奏纳入，利率滞后 1 天。

**守住价位**：未来 10 个交易日的最低收盘价，约 80% 和 90% 的情况下不低于这个价位。先用近期每日波幅（1、5、22、66 日）和波动率指数估计未来波动，再乘以历史分位数。科技股和 AI 芯片在 2006 年以来的检验里实际守住约 80% 和 88%；但在最差的年份（2018、2022）第一档只守住约六成到六成半，不是支撑位。

**波动指数（0–100）**：把未来 10 个交易日的预测波动，和过去三年的实际两周波动排序比较，50 是平时。2006 年以来，判断“比平时动荡还是平静”的命中率约 78%–80%，远好于预测涨跌。

**大趋势**：股价相对 200 日均线的位置，加上均线自身的方向（向上、转弱、正在恢复、向下）。页面同时显示历史上类似的“趋势 + 波动”组合三个月后的结果；样本少于 60 天的组合不显示。大趋势向上不保证回本：2000 年高点买入 QQQ，约 16 年后股价才回到成本（不含分红）。

检验结果、分档命中率和模型系数保存在 `data/short_term.json`，每天由回测任务重算；`latest.json` 里的读数只用已收盘的交易日，所以每天变一次。

局限：AUC 约 0.65 到 0.71，有用但不强；它擅长识别市场已经不稳，不擅长预测顶部；不知道政策、财报这类未来事件；相邻日期的窗口高度重叠；指标和训练起点是 2026 年 12 月看过这段历史之后选的，之后的读数才是真正的样本外检验（逐次记录在 `data/history.json` 的 `short_probability` 和 `volatility_index`）。试过但没有稳定改善的做法：梯度提升树、多只 ETF 合并训练、按季度重训、偏重近期数据、相对强弱、离高点距离、MOVE 指数。长期指数的宏观分加进来也没有额外帮助。

## 数据源


### 股票 / ETF
优先使用 Alpaca Market Data。

在 GitHub 仓库中添加两个 Actions secrets：

- `ALPACA_API_KEY`
- `ALPACA_API_SECRET`

如果没有配置，会尝试 Yahoo chart 后备源；Yahoo 偶尔漏掉某个交易日，脚本会用 Nasdaq（VIX 用 CBOE）补上。这个后备源不保证稳定，建议正式使用时配置 Alpaca。

自动监控：
- SPY
- QQQ
- HOOD
- ARKK
- SMH
- XBI
- IWM
- RSP

### 宏观
直接读取各官方机构的公开数据，不需要任何 key（序列名沿用 FRED 的代号）：

- DGS10 / DGS2 — US 10Y / 2Y：美国财政部每日收益率曲线
- VIXCLS — VIX close：CBOE
- DCOILBRENTEU / DCOILWTICO — Brent / WTI spot：EIA（每周三左右更新一次）
- DFEDTARU — Fed target upper bound：纽约联储
- CPILFESL — Core CPI：BLS。最近一次成功下载保存在 `data/core_cpi.json`，BLS 限流时使用

可选：在 Actions secrets 中添加 `FRED_API_KEY`（https://fredaccount.stlouisfed.org/apikeys 免费申请）后会优先使用 FRED API，失败时自动回到上面的来源。FRED 的免 key CSV 下载从 2026 年 12 月起会拒绝脚本请求，已不再使用。

注意：GitHub Action 是每小时重算，但收益率、油价、VIX、CPI 本身可能是日频/月频，并不代表每小时都会改变。

## 模型

当前权重：
- HOOD reversal 14%
- HOOD/QQQ divergence 14%
- ARKK / high-beta 10%
- breadth proxy 10%
- VIX complacency 8%
- Oil 9%
- US 10Y 11%
- US 2Y 6%
- Fed path pressure 8%
- Inflation pressure 5%
- Broad risk-off 5%

`Breadth` 自动版使用：
- RSP vs SPY
- IWM vs QQQ

`Fed` 自动版使用 US 2Y yield - Fed target upper bound；`CPI` 自动版使用 Core CPI YoY。它们属于代理指标，不假装成实时 FedWatch 或 CPI surprise。

## 手动覆盖

编辑 `data/manual_overrides.json`：

```json
{
  "signals": {
    "fed": 9.5,
    "cpi": 8.8
  }
}
```

## GitHub Pages

Settings → Pages → Source 选择 **GitHub Actions**，然后 `deploy-pages.yml` 会部署站点。

## 红色预警

指数 `>= 9.3` 时页面自动显示 **极高风险 · 红色预警**。

这不是“必跌”判断。历史样本中红色阈值尚未触发，不能据此声称它能预测回调。
