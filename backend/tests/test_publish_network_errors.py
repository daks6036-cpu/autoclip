"""发布连接器的网络失败：503 + 人话，而不是 500 + 底层报文。

自托管环境里经常连不上发布服务（没有出网、代理拦截、TLS 被断）。
以前这类异常会以 500 冒到界面，还把 urllib3 的原始报文（含主机名）直接显示出来。
"""
from __future__ import annotations

import ssl

import requests

from backend.api.v1.publish import NETWORK_ERROR_DETAIL, _http_error, _zernio_error


def test_connection_error_becomes_503_without_the_raw_message():
    raw = requests.exceptions.ConnectionError(
        "HTTPSConnectionPool(host='zernio.com', port=443): Max retries exceeded"
    )

    error = _zernio_error(raw)

    assert error.status_code == 503
    assert error.detail.startswith(NETWORK_ERROR_DETAIL)
    assert "HTTPSConnectionPool" not in error.detail
    assert "zernio.com" not in error.detail


def test_tls_eof_and_timeouts_are_network_errors():
    tls = ssl.SSLError(6, "TLS/SSL connection has been closed (EOF)")

    assert _zernio_error(tls).status_code == 503
    assert _http_error(requests.exceptions.Timeout("read timed out")).status_code == 503


def test_other_errors_keep_their_mapping():
    from fastapi import HTTPException

    assert _http_error(ValueError("bad key")).status_code == 400
    assert _http_error(RuntimeError("boom")).status_code == 500
    assert isinstance(_http_error(ValueError("x")), HTTPException)
