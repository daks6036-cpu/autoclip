"""来源守卫：通配来源（预览域名/自定义域名）与既有严格行为。

自托管时反代会改写 Host，AUTOCLIP_ALLOWED_ORIGINS 里的通配条目是唯一可控的放行方式；
不能因为加了通配就把无关来源一起放进来。
"""
from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from backend.core.local_origin_guard import LocalOriginGuard, _origin_allowed


async def _ok(_request):
    return PlainTextResponse("ok")


def _client(origins, *, enforce_local_host=False):
    app = Starlette(routes=[Route("/write", _ok, methods=["POST"])])
    app.add_middleware(LocalOriginGuard, origins=origins, enforce_local_host=enforce_local_host)
    return TestClient(app)


@pytest.mark.parametrize("origin, expected", [
    ("https://8000-abc.e2b.app", True),
    ("https://1234-def-preview.e2b.app", True),
    ("http://8000-abc.e2b.app", False),          # scheme 必须一致
    ("https://evil.example.com", False),
    ("https://e2b.app.attacker.com", False),      # 不能跨后缀
])
def test_wildcard_origin_matching(origin, expected):
    assert _origin_allowed(origin, {"https://*.e2b.app"}) is expected


def test_wildcard_allows_cross_site_write_and_rejects_others():
    client = _client(["https://*.e2b.app"])
    allowed = client.post("/write", headers={"Origin": "https://8000-abc.e2b.app"})
    assert allowed.status_code == 200

    blocked = client.post("/write", headers={"Origin": "https://evil.example.com"})
    assert blocked.status_code == 403
    assert blocked.json()["error_code"] == "origin_not_allowed"


def test_same_origin_still_works_without_allow_list():
    client = _client([])
    response = client.post("/write", headers={"Origin": "http://testserver"})
    assert response.status_code == 200
