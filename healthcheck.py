#!/usr/bin/env python3
"""Healthcheck для docparse-контейнера (Docker HEALTHCHECK -> python healthcheck.py).

Логика:
  * Если в контейнере есть серверный сертификат (SSL_CERTFILE) — проверяем /health
    по HTTPS на 127.0.0.1. check_hostname=False, т.к. проверяем локально по IP,
    а SAN сертификата — hostname (rumosar112.nestlesoft.net); цепочка всё равно
    проверяется через CA (/certs/root-ca.cer).
  * Иначе — обычный HTTP (совместимо с деплоями без TLS).

Exit code: 0 — /health вернул 200, 1 — любая ошибка.
"""
import os
import ssl
import sys
import urllib.request

port = os.environ.get("PORT", "8100")
cert = os.environ.get("SSL_CERTFILE") or os.environ.get("SSL_CERT_FILE") or ""
ctx = None
scheme = "http"
if cert and os.path.isfile(cert):
    ctx = ssl.create_default_context(cafile=cert)
    ctx.check_hostname = False
    scheme = "https"

try:
    r = urllib.request.urlopen(scheme + "://127.0.0.1:" + port + "/health", timeout=4, context=ctx)
    sys.exit(0 if r.status == 200 else 1)
except Exception:
    sys.exit(1)
