# 数据来源与下载日志 (data/sources.md)

> 纪律：
> 1. 所有时间戳统一 `UTC`。
> 2. 只用真实数据，记录来源名称、标的池、时间范围、下载时间、完整性检查结果（缺口/重复/零成交/错价）。
> 3. `yfinance` 仅用于初期研究，不可用于实盘决策。

| 下载时间 (UTC) | 市场 | 数据源 | 标的/频率 | 覆盖区间 (UTC) | 存储路径 | 完整性检查 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| 2026-11-21 15:49 | US | yfinance (研究专用) | 18 只 / `1d` | 2021-11-22 05:00 ~ 2026-11-20 05:00 | `data/clean/us/1d/` | OK=18/18, dup=0, bad_ohlc=0, zero_vol=0, jump>50%=0 |
| 2026-11-21 15:49 | US | yfinance (研究专用) | 18 只 / `1h` | 2023-12-26 14:30 ~ 2026-11-20 20:30 | `data/clean/us/1h/` | OK=18/18, dup=0, bad_ohlc=0, zero_vol=108, jump>50%=0 |
| 2026-11-21 15:49 | US | yfinance (研究专用) | 18 只 / `5m` | 2026-08-28 13:30 ~ 2026-11-20 20:55 | `data/clean/us/5m/` | OK=18/18, dup=0, bad_ohlc=0, zero_vol=33, jump>50%=0 |
| 2026-11-21 15:49 | MY | yfinance (研究专用) | 16 只 / `1d` | 2021-11-21 16:00 ~ 2026-11-19 16:00 | `data/clean/my/1d/` | OK=16/16, dup=0, bad_ohlc=0, zero_vol=23, jump>50%=2 |
| 2026-11-21 15:49 | MY | yfinance (研究专用) | 16 只 / `1h` | 2023-11-29 02:00 ~ 2026-11-20 08:00 | `data/clean/my/1h/` | OK=16/16, dup=0, bad_ohlc=0, zero_vol=11802, jump>50%=0 |
| 2026-11-21 15:49 | MY | yfinance (研究专用) | 16 只 / `5m` | 2026-08-26 01:05 ~ 2026-11-20 08:55 | `data/clean/my/5m/` | OK=16/16, dup=0, bad_ohlc=0, zero_vol=953, jump>50%=0 |
| 2026-11-21 17:16 | US_ALPACA | yfinance (研究专用) | 18 只 / `15m` | 2022-10-24 12:15 ~ 2026-11-20 21:45 | `data/clean/us_alpaca/15m/` | OK=18/18, dup=0, bad_ohlc=0, zero_vol=0, jump>50%=0 |
| 2026-11-21 17:22 | US | yfinance (研究专用) | 18 只 / `1d` | 2021-11-22 05:00 ~ 2026-11-20 05:00 | `data/clean/us/1d/` | OK=18/18, dup=0, bad_ohlc=0, zero_vol=0, jump>50%=0 |
| 2026-11-21 17:22 | US | yfinance (研究专用) | 18 只 / `1h` | 2023-12-26 14:30 ~ 2026-11-20 20:30 | `data/clean/us/1h/` | OK=18/18, dup=0, bad_ohlc=0, zero_vol=108, jump>50%=0 |
| 2026-11-21 17:22 | US | yfinance (研究专用) | 18 只 / `5m` | 2026-08-28 13:30 ~ 2026-11-20 20:55 | `data/clean/us/5m/` | OK=18/18, dup=0, bad_ohlc=0, zero_vol=33, jump>50%=0 |
| 2026-11-21 17:22 | MY | yfinance (研究专用) | 16 只 / `1d` | 2021-11-21 16:00 ~ 2026-11-19 16:00 | `data/clean/my/1d/` | OK=16/16, dup=0, bad_ohlc=0, zero_vol=23, jump>50%=2 |
| 2026-11-21 17:22 | MY | yfinance (研究专用) | 16 只 / `1h` | 2023-11-29 02:00 ~ 2026-11-20 08:00 | `data/clean/my/1h/` | OK=16/16, dup=0, bad_ohlc=0, zero_vol=11802, jump>50%=0 |
| 2026-11-21 17:22 | MY | yfinance (研究专用) | 16 只 / `5m` | 2026-08-26 01:05 ~ 2026-11-20 08:55 | `data/clean/my/5m/` | OK=16/16, dup=0, bad_ohlc=0, zero_vol=953, jump>50%=0 |
