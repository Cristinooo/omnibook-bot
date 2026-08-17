#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Omnibook 认证诊断脚本: 隔离 401 (时钟漂移 / 密钥错误 / hex 解密)."""
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from om_bot import API_KEY, API_SECRET, log, request  # noqa: E402

KEY = API_KEY
SECRET = API_SECRET

log("=== Omnibook 认证诊断 ===", "DONE")

if not (KEY and SECRET):
    log("未配置 OM_API_KEY / OM_API_SECRET", "FATAL")
    sys.exit(1)

log(f"API_KEY={KEY[:6]}...{KEY[-4:] if len(KEY)>10 else ''}", "INFO")
log(f"SECRET 长度={len(SECRET)} 字符", "INFO")

try:
    raw = bytes.fromhex(SECRET)
    log(f"SECRET hex 解码成功: {len(raw)} 原始字节", "OK")
except ValueError:
    log("SECRET 不是合法 64 位 hex! 必须是从设置页复制的那串 hex", "FATAL")
    sys.exit(1)

# 时钟漂移检查
import socket
try:
    import ssl
    import struct
    SNTP = ("time.apple.com", 123)
    # 用 HTTP Date 头粗查服务器时间偏差
    import requests as _rq
    h = _rq.get("https://api.omnibook.xyz/v1/exchange/status", timeout=10).headers
    srv = h.get("Date", "")
    if srv:
        from email.utils import parsedate_to_datetime
        drift = abs((parsedate_to_datetime(srv) - datetime.now(timezone.utc)).total_seconds())
        log(f"服务器时钟偏差 ≈ {drift:.1f}s (需 <5s)", "OK" if drift < 5 else "WARN")
except Exception as exc:
    log(f"时钟检查跳过: {exc}", "WARN")

try:
    st = request("GET", "/v1/exchange/status")
    log(f"签名请求成功! status={st}", "OK")
except Exception as exc:
    msg = str(exc)
    if "401" in msg:
        log("401 收到: 密钥/secret 不匹配, 或漏配, 或被吊销", "FATAL")
    else:
        log(f"请求失败: {msg}", "ERROR")