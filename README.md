# Omnibook 自动交易机器人

60 秒 BTC 涨跌二元期权 (YES/NO) 自动 Bot。默认 **over60** 策略:
盘口某方 best bid > 60¢ 时买入该方 (跟随强势方)。

## 安装

```bash
cd "/Users/xiongzhu/Downloads/项目/om-bot"
pip install -r requirements.txt

# 配置账号
cp .env.example .env
vim .env          # 填 OM_API_KEY / OM_API_SECRET
```

密钥: `omnibook.xyz` → 设置 → API keys 创建 (bot 权限)。`OM_API_SECRET`
是 64 位 hex, 程序会自动 hex 解码成 32 字节再签名。

## 运行

```bash
python3 test_auth.py      # 先验证认证 (隔离 401)
python3 om_bot.py --dry-run   # 演练, 只打印不下单
python3 om_bot.py              # 实盘
```

## 配置 (.env)

| 变量 | 默认 | 说明 |
|------|------|------|
| `OM_API_KEY` / `OM_API_SECRET` | - | 必填, API 密钥 |
| `STRATEGY` | `over60` | over60 / fade / follow |
| `OVER60_THRESHOLD` | 60 | over60: 大于该值即买 |
| `FADE_THRESHOLD` | 45 | fade: 买 < 该值的一方 |
| `FOLLOW_THRESHOLD` | 55 | follow: 买 >= 该值的一方 |
| `BET_CENTS` | 1000 | 单笔投入美分 ($10) |
| `MAX_COST_CENTS` / `MAX_POSITION_CENTS` | 20000 | 单单上限 |
| `FREEZE_BUFFER` | 2 | 冻结前缓冲秒 |
| `SCAN_INTERVAL` | 5 | 盘口扫描间隔 |

## 策略说明

- **over60** (默认): 买 best bid > 60¢ 那方; 都超取更高; 都不超跳过。
  信号用 best bid, 成交价用保守的 VWAP 推导 ask, 内置 6 档追价循环
  (+5¢/档, 封顶 9900) 提高成交。worst_tick 必须是 100 的倍数 (整¢)。
- **fade**: 买被低估一方 (逆向)。
- **follow**: 买被看好一方 (顺势)。

## 注意事项

- `client_order_id` 必须纯数字, 每档追价生成新 id, 否则网关返回 409。
- 市场单 `max_cost` 必须是字符串, `worst_tick` 必须是 100 的倍数 (整¢), 最大 9900。
  API 拒绝非整¢值 (bad_price_tick), 如 7810/7960/8150/8390/9370 等都会失败。
- P&L 用余额差值法, 非 fills×rounds (那会随时间归零)。

## 文件

- `om_bot.py` — 主程序
- `test_auth.py` — 认证诊断
- `.env.example` — 配置模板