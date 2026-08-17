#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Omnibook 自动化交易机器人 (om-bot)

60 秒 BTC 涨跌二元期权市场的自动 Bot。
默认策略: over60 —— 买 best bid > 60¢ 那一方 (跟随强势方)。
支持: fade / follow / over60 三种简单阈值策略, 可配置。

用法:
  # 先配好 .env (账号密钥等)
  python3 om_bot.py --dry-run      # 演练模式, 只打印不下单
  python3 om_bot.py                # 实盘运行

依赖: requests (自带 certifi, 规避 macOS Big Sur 的 SSL 坑)
参考文档: https://docs.omnibook.xyz/
"""
import base64
import hashlib
import hmac
import json
import math
import os
import sys
import time
from datetime import datetime, timezone

import requests
from requests.adapters import HTTPAdapter

BASE = os.environ.get("OM_BASE", "https://api.omnibook.xyz")


# HTTP 连接池单例: 复用 TCP 连接, 避免高频轮询盘口时反复 TLS 握手
_session = None


def _get_session():
    global _session
    if _session is None:
        _session = requests.Session()
        adapter = HTTPAdapter(pool_connections=4, pool_maxsize=8)
        _session.mount("https://", adapter)
        _session.mount("http://", adapter)
    return _session


class ApiError(RuntimeError):
    """HTTP/API 错误, .errno 为 HTTP 状态码."""

    def __init__(self, message, errno=None):
        super().__init__(message)
        self.errno = errno
ROUND_SECONDS = int(os.environ.get("ROUND_SECONDS", "60"))
FREEZE_BUFFER = float(os.environ.get("FREEZE_BUFFER", "2"))
SCAN_INTERVAL = float(os.environ.get("SCAN_INTERVAL", "5"))
CHASE_STEP = int(os.environ.get("CHASE_STEP", "5"))
CHASE_BUMPS = int(os.environ.get("CHASE_BUMPS", "6"))
# Omnibook API 价格格式: 0-10000 micro-cents (10000 = $1.00 = 100¢)
# worst_tick 必须是 100 的倍数 (整¢), 最大 9990
# tick_step 来自 orderbook 的 tick_size.wing_lo, 用于价格过滤
PRICE_SCALE = 10000
TICK_STEP = int(os.environ.get("TICK_STEP", "10"))

ENV_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")

# ---------------------------------------------------------------- 配置加载
def _load_env(path):
    """手工解析 .env: 自动剥离行内 # 注释, 规避 KEY=1 # 注释 导致 int() 崩溃的坑."""
    env = {}
    if not os.path.exists(path):
        return env
    for raw in open(path, encoding="utf-8"):
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.split("#")[0].strip().strip('"').strip("'")
        env[k.strip()] = v
    return env


_env = _load_env(ENV_FILE)
for _k, _v in _env.items():
    if _k not in os.environ:        # .env 优先于系统, 但显式覆盖允许
        os.environ[_k] = _v

API_KEY = os.environ.get("OM_API_KEY", "").strip()
API_SECRET = os.environ.get("OM_API_SECRET", "").strip()

STRATEGY = os.environ.get("STRATEGY", "over60").strip().lower()
FADE_THRESHOLD = int(os.environ.get("FADE_THRESHOLD", "45"))
FOLLOW_THRESHOLD = int(os.environ.get("FOLLOW_THRESHOLD", "55"))
OVER60_THRESHOLD = int(os.environ.get("OVER60_THRESHOLD", "60"))
BET_CENTS = int(os.environ.get("BET_CENTS", "1000"))
MAX_POSITION_CENTS = int(os.environ.get("MAX_POSITION_CENTS", "20000"))
MAX_COST_CENTS = int(os.environ.get("MAX_COST_CENTS", "20000"))
DRY_RUN = "--dry-run" in sys.argv

# ---------------------------------------------------------------- 日志 (taoli 风格)
_COLORS = {
    "FATAL": "\033[91m", "ERROR": "\033[91m", "WARN": "\033[93m",
    "OK": "\033[32m", "SKIP": "\033[35m", "SCAN": "\033[36m",
    "DONE": "\033[34m", "EXIT": "\033[34m", "WAIT": "\033[36m", "INFO": "\033[37m",
}
_RESET = "\033[0m"


def log(msg, level="INFO"):
    ts = datetime.now(timezone.utc).strftime("%H:%M:%S.%f")[:12]
    color = _COLORS.get(level, "")
    print(f"[{ts}] {level:5s} {color}{msg}{_RESET}", flush=True)


# ---------------------------------------------------------------- 认证
def _canonical(ts, method, target, body):
    return (f"{ts}\n{method}\n{target}\n").encode() + body


def request(method, target, body=b"", timeout=15, retries=3):
    """签名请求, 带指数退避重试."""
    if not (API_KEY and API_SECRET):
        raise RuntimeError("未配置 OM_API_KEY / OM_API_SECRET (见 .env)")
    secret = bytes.fromhex(API_SECRET)

    def _do():
        if _CLOCK_OFFSET is None:     # 首次调用前未同步, 主动同步一次
            try:
                sync_clock()
            except Exception:
                pass
        ts = str(int((time.time() + (_CLOCK_OFFSET or 0.0)) * 1000))
        sig = base64.b64encode(
            hmac.new(secret, _canonical(ts, method, target, body), hashlib.sha256).digest()
        ).decode()
        headers = {
            "DX-ACCESS-KEY": API_KEY,
            "DX-ACCESS-TIMESTAMP": ts,
            "DX-ACCESS-SIGNATURE": sig,
            "Content-Type": "application/json",
        }
        return _get_session().request(method, BASE + target, data=body,
                                      headers=headers, timeout=timeout)

    for attempt in range(retries):
        try:
            r = _do()
        except requests.RequestException as exc:
            if attempt == retries - 1:
                raise
            time.sleep(0.5 * (2 ** attempt))
            continue
        if r.status_code in (502, 503, 504) and attempt < retries - 1:
            time.sleep(0.5 * (2 ** attempt))
            continue
        # 404 market_not_found / 409 duplicate 等: 不重试, 直接抛出带错误码的异常
        if r.status_code >= 400:
            raise ApiError(f"HTTP {r.status_code}: {r.text[:300]}", r.status_code)
        return r.json()
    raise RuntimeError("请求重试失败")


# ---------------------------------------------------------------- 时钟偏差补偿
# 本机时钟慢于真实时间 ~4.4s → 签名时间戳超出网关 ±5s 容忍带 → 401。
# 启动时用 SNTP/HTTP Date 估出(服务器-本地)偏移, 签名时间戳统一加上该值, 无需 root。
_CLOCK_OFFSET = None  # 秒; 正=服务器比本地晚


def _sntp_offset(host, port=123, timeout=4):
    """SNTP 客户端: 返回服务器相对本地的秒差(亚秒精度). 失败返回 None."""
    import socket
    import struct
    try:
        msg = b"\x1b" + 47 * b"\0"
        sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sk.settimeout(timeout)
        t1 = time.time()
        sk.sendto(msg, (host, port))
        data, _ = sk.recvfrom(1024)
        t4 = time.time()
        sk.close()
        if len(data) < 48:
            return None
        unp = struct.unpack("!12I", data)
        t2 = unp[8] + (unp[9] / 4294967296.0) - 2208988800.0
        t3 = unp[10] + (unp[11] / 4294967296.0) - 2208988800.0
        return ((t2 - t1) + (t3 - t4)) / 2.0
    except Exception:
        return None


def _sntp_offset_fallback():
    """Date 头粗测(1s 粒度) + 预留 1s 安全差."""
    try:
        from email.utils import parsedate_to_datetime
        r = requests.get(BASE + "/v1/exchange/status", timeout=8)
        srv = parsedate_to_datetime(r.headers.get("Date", ""))
        return (srv - datetime.now(timezone.utc)).total_seconds() - 1.0
    except Exception:
        return None


def sync_clock():
    """估算并缓存服务器时钟偏移; 失败则退化为 0."""
    global _CLOCK_OFFSET
    for host in ("time.apple.com", "pool.ntp.org", "time.windows.com"):
        off = _sntp_offset(host)
        if off is not None:
            _CLOCK_OFFSET = off
            return
    _CLOCK_OFFSET = _sntp_offset_fallback() or 0.0


# ---------------------------------------------------------------- API 封装
def get_status():
    return request("GET", "/v1/exchange/status")


def get_rounds(limit=1):
    return request("GET", f"/v1/rounds?limit={limit}")


def get_orderbook(market_id):
    return request("GET", f"/v1/markets/{market_id}/orderbook")


def get_balance():
    return request("GET", "/v1/portfolio/balance")


def get_positions():
    return request("GET", "/v1/portfolio/positions")


def get_fills(limit=100):
    return request("GET", f"/v1/portfolio/fills?limit={limit}")


def place_order(body):
    # body 是 dict, 必须先序列化成 JSON 字节; 且签名与发送必须是同一份字节
    return request("POST", "/v1/portfolio/orders", json.dumps(body).encode("utf-8"))


def cancel_all():
    return request("DELETE", "/v1/portfolio/orders")


# ---------------------------------------------------------------- 辅助
def _vwap(levels):
    tot = sum(q for _, q in levels)
    if tot <= 0:
        return 0.0
    return sum(t * q for t, q in levels) / tot


def _remaining_ns(round_info):
    """当前轮剩余秒数 (来自 open_ts 推导, 因为活跃轮的 freeze_ts 是 '0')."""
    freeze_ns = int(round_info.get("freeze_ts") or 0)
    open_ts = int(round_info.get("open_ts") or 0)
    if freeze_ns <= 0 and open_ts > 0:
        freeze_ns = open_ts + ROUND_SECONDS * 1_000_000_000
    if freeze_ns <= 0:
        return float(ROUND_SECONDS)
    return max(0.0, (freeze_ns - time.time_ns()) / 1e9)


def _best_bid(ob, outcome):
    lv = ob.get(outcome) or []
    return lv[0][0] if lv else 0


# ---------------------------------------------------------------- 策略
def _round_tick(price):
    """向上取整到最近的 tick_step 倍数."""
    return math.ceil(price / TICK_STEP) * TICK_STEP

def decide(ob):
    """根据 STRATEGY 返回 (outcome, signal, worst_tick, qty) 或 None.
    价格使用 0-10000 micro-cents 格式 (10000 = $1.00).
    """
    y_bid = _best_bid(ob, "yes")
    n_bid = _best_bid(ob, "no")
    # ask 由对方 bid 推导: 有人出 5900 买 YES, 则卖 YES 意味着买 NO 出 4100
    y_ask = PRICE_SCALE - (_vwap(ob.get("no")) or n_bid)
    n_ask = PRICE_SCALE - (_vwap(ob.get("yes")) or y_bid)

    # 阈值从旧 0-100 格式转换到 0-10000
    thresh = OVER60_THRESHOLD * 100
    fade = FADE_THRESHOLD * 100
    follow = FOLLOW_THRESHOLD * 100

    if STRATEGY == "fade":
        if y_bid <= fade:
            outcome, signal, ask = "yes", y_bid, y_ask
        elif n_bid <= fade:
            outcome, signal, ask = "no", n_bid, n_ask
        else:
            return None
    elif STRATEGY == "follow":
        if y_bid >= follow and y_bid >= n_bid:
            outcome, signal, ask = "yes", y_bid, y_ask
        elif n_bid >= follow:
            outcome, signal, ask = "no", n_bid, n_ask
        else:
            return None
    else:  # over60
        if y_bid > thresh or n_bid > thresh:
            if y_bid >= n_bid:
                outcome, signal, ask = "yes", y_bid, y_ask
            else:
                outcome, signal, ask = "no", n_bid, n_ask
        else:
            return None

    # 保守吃单: ask 上取整到 100 (整¢), 封顶 9900
    # worst_tick 必须是 100 的倍数, API 拒绝非整¢值 (bad_price_tick)
    worst_tick = min(max(TICK_STEP, (_round_tick(ask + 1) + 99) // 100 * 100), 9900)
    # BET_CENTS 是美分 (1¢ = 100 micro-cents), 换算后算份数
    budget = BET_CENTS * 100
    qty = max(1, budget // worst_tick)
    cap = min(MAX_POSITION_CENTS, MAX_COST_CENTS) * 100 // worst_tick
    qty = min(qty, cap)
    if qty <= 0:
        return None
    return outcome, signal, worst_tick, qty


# ---------------------------------------------------------------- 下单 (追价循环)
def _place_market(client_order_id, market_id, outcome, qty, worst_tick):
    body = {
        "client_order_id": client_order_id,
        "market_id": market_id,
        "side": "buy",
        "outcome": outcome,
        "type": "market",
        "qty": qty,
        "max_cost": str(qty * worst_tick),   # 必须是字符串
        "worst_tick": worst_tick,
    }
    if DRY_RUN:
        log(f"DRY-RUN 下单: buy {outcome} qty={qty} worst_tick={worst_tick} "
            f"max_cost={qty*worst_tick} (micro-cents)", "SCAN")
        return {"status": "executed", "filled_qty": qty, "dry_run": True}
    return place_order(body)


def _buy_with_chase(market_id, outcome, qty, first_tick):
    """6 档追价: 每档新 client_order_id (纯数字, 否则 409), worst_tick 封顶 9900."""
    log(f"下单 buy {outcome} qty={qty} 起步价 {first_tick}, 追价循环中...", "SCAN")
    for bump in range(CHASE_BUMPS):
        chase_tick = min(first_tick + bump * CHASE_STEP, 9900)
        chase_tick = (chase_tick + 99) // 100 * 100  # 对齐到整¢
        if chase_tick < first_tick:
            chase_tick = first_tick
        oid = str(int(time.time() * 1_000_000))          # 每档新 id, 纯数字
        try:
            res = _place_market(oid, market_id, outcome, qty, chase_tick)
        except Exception as exc:
            if getattr(exc, "errno", None) in (404,) or "market_not_found" in str(exc):
                log("market 已失效(market_not_found), 放弃本单", "ERROR")
                return 0
            log(f"下单异常: {exc}", "WARN")
            return 0
        filled = int(res.get("filled_qty") or 0)
        status = res.get("status")
        if filled > 0:
            log(f"成交 {filled} 份 @≥{chase_tick} (status={status})", "OK")
            return filled
        if chase_tick >= 9900:
            break
        time.sleep(0.3)
    log("追价未成交 (fok_infeasible 或价格太贵)", "WARN")
    return 0


# ---------------------------------------------------------------- 主循环
def main():
    log("Omnibook 自动化交易机器人启动", "DONE")
    sync_clock()
    log(f"服务器时钟偏移 ≈ {_CLOCK_OFFSET:+.2f}s (已补偿)", "INFO")
    log(f"策略={STRATEGY} | 单笔={BET_CENTS}¢ (${BET_CENTS/100:.2f}) | "
        f"干跑={'是' if DRY_RUN else '否'}", "INFO")
    if DRY_RUN:
        log("DRY-RUN 模式: 只打印决策, 不下单", "WARN")
    if not (API_KEY and API_SECRET):
        log("缺少 OM_API_KEY / OM_API_SECRET, 请编辑 .env", "FATAL")
        return 1

    try:
        st = get_status()
    except Exception as exc:
        log(f"交易所状态检查失败: {exc}", "FATAL")
        return 1
    if not st.get("exchange_active", True):
        log("交易所当前不活跃, 退出", "FATAL")
        return 1
    log(f"交易所状态: OK (active={st.get('exchange_active')})", "OK")

    # 起始余额 (balance-difference P&L)
    try:
        bal = get_balance()
        start_balance = int(float(bal.get("available", "0"))) // 100
    except Exception as exc:
        log(f"获取起始余额失败: {exc}", "WARN")
        start_balance = 0
    log(f"起始可用余额: {start_balance}¢ (${start_balance/100:.2f})", "INFO")

    last_round = None
    round_count = 0

    while True:
        try:
            rounds = get_rounds(1).get("rounds", [])
            if not rounds:
                time.sleep(SCAN_INTERVAL)
                continue
            r = rounds[0]
            rn = r.get("round_number")
            md = r.get("market_id")
            status = r.get("status")

            # 新轮开始
            if rn != last_round:
                round_count += 1
                last_round = rn
                remaining = _remaining_ns(r)
                log(f"=== 第 {rn} 轮 | market_id={md} | 类别={r.get('category')} | "
                    f"剩余 {remaining:.0f}s ===", "DONE")
                # 每轮打印余额
                try:
                    bal = get_balance()
                    avail = int(float(bal.get("available", "0"))) // 100
                    lock = int(float(bal.get("reserved", "0"))) // 100
                    bonus = int(float(bal.get("bonus_locked", "0"))) // 100
                    log(f"余额 {avail}¢ (${avail/100:.2f}) | 锁定 {lock}¢ | "
                        f"bonus={bonus}¢ | "
                        f"P&L {avail-start_balance:+d}¢", "INFO")
                except Exception as exc:
                    log(f"取余额失败: {exc}", "WARN")

            if status != "trading":
                time.sleep(SCAN_INTERVAL)
                continue

            ob = get_orderbook(md)
            if ob.get("market_id") != md or not ob.get("yes"):
                time.sleep(SCAN_INTERVAL)
                continue

            y_bid = _best_bid(ob, "yes")
            n_bid = _best_bid(ob, "no")
            log(f"盘口 yes_bid={y_bid} no_bid={n_bid} "
                f"(no_ask={PRICE_SCALE - y_bid}, yes_ask={PRICE_SCALE - n_bid})", "SCAN")

            d = decide(ob)
            if d is None:
                thresh = OVER60_THRESHOLD * 100
                log(f"无信号 (yes>{thresh} 或 no>{thresh} 才买, 当前 y={y_bid} n={n_bid})", "SKIP")
                remaining = _remaining_ns(r)
                if remaining - FREEZE_BUFFER <= 0:
                    time.sleep(1)
                    continue
                # 5 秒扫描循环: 整轮持续盯
                deadline = time.time() + max(0.0, remaining - FREEZE_BUFFER)
                while time.time() < deadline:
                    time.sleep(SCAN_INTERVAL)
                    ob = get_orderbook(md)
                    d = decide(ob)
                    if d:
                        break
                if d is None:
                    log("本轮未触发信号, 跳过", "SKIP")
                    time.sleep(1)
                    continue

            outcome, signal, worst_tick, qty = d
            filled = _buy_with_chase(md, outcome, qty, worst_tick)
            if filled > 0:
                log(f"本轮已买入 {outcome} {filled} 份", "OK")
            # 已下单后, 等到本轮结束再进下一轮, 避免重复下单
            remaining = _remaining_ns(r)
            if remaining - FREEZE_BUFFER > 0:
                time.sleep(min(remaining - FREEZE_BUFFER + 0.3, 5))

        except KeyboardInterrupt:
            log("收到中断, 正在退出...", "WAIT")
            break
        except ApiError as exc:
            # 区分错误码, 401 密钥失效 / 429 限流 / 其他业务错误
            if exc.errno == 429:
                log(f"限流(429), 退避 2s: {exc}", "WARN")
                time.sleep(2)
            elif exc.errno == 401:
                log("401 认证失败: 密钥/secret 无效或时钟漂移, 请检查 .env", "ERROR")
                time.sleep(10)
            elif exc.errno == 404:
                log(f"资源不存在(404), 可能轮次已过期: {exc}", "WARN")
                time.sleep(1)
            else:
                log(f"API 错误 {exc.errno}: {exc}", "WARN")
                time.sleep(1)
        except requests.RequestException as exc:
            log(f"网络异常: {exc}", "WARN")
            time.sleep(2)
        except Exception as exc:
            log(f"未预期异常: {exc}", "WARN")
            time.sleep(1)

    log("机器人已退出", "EXIT")
    return 0


if __name__ == "__main__":
    sys.exit(main())