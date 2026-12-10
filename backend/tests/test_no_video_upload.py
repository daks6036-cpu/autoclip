"""切片服务只从链接取素材：Web 端不再接收本地视频上传。

产品决定：这个部署是「粘贴链接 → 出切片」的服务，服务器不存用户上传的视频。
桌面应用（本地回放 / 录制素材）仍走 `mode="desktop"`，行为不变。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from backend.app_factory import create_app


@pytest.fixture(autouse=True)
def _file_import_off(monkeypatch):
    """默认部署（这个服务）就是关的；conftest 为其它用例打开它是为了跑本地素材流水线。"""
    monkeypatch.setenv("AUTOCLIP_ALLOW_FILE_IMPORT", "0")


@pytest.fixture(scope="module")
def web_client(tmp_path_factory):
    app = create_app("web")
    with TestClient(app) as client:
        yield client


def test_legacy_project_upload_route_is_gone(web_client):
    response = web_client.post(
        "/api/v1/projects/upload",
        files={"video_file": ("clip.mp4", b"x", "video/mp4")},
        data={"project_name": "x"},
    )
    assert response.status_code == 405


def test_studio_import_refuses_a_video_file_in_web_mode(web_client):
    response = web_client.post(
        "/api/v1/studio/import",
        files={"video": ("clip.mp4", b"x", "video/mp4")},
    )
    assert response.status_code == 422
    assert response.json()["detail"] == "file_import_disabled"


def test_studio_import_still_accepts_a_link(web_client, monkeypatch):
    """链接导入没有被误伤：请求会走到真正的导入逻辑（这里只验证没被拒绝在前面）。"""
    from backend.services.studio import readiness as studio_readiness

    from fastapi import HTTPException

    def _blocked(*_args, **_kwargs):
        raise HTTPException(status_code=409, detail="stop-before-work")

    monkeypatch.setattr(studio_readiness, "ensure_analysis_usable", _blocked)
    response = web_client.post(
        "/api/v1/studio/import",
        data={"url": "https://www.youtube.com/watch?v=abcdefghijk"},
    )
    assert response.status_code == 409
    assert response.json()["detail"] == "stop-before-work"


def test_switch_semantics(monkeypatch):
    from backend.core.config import file_import_allowed

    monkeypatch.setenv("AUTOCLIP_ALLOW_FILE_IMPORT", "0")
    monkeypatch.delenv("AUTOCLIP_MODE", raising=False)
    assert file_import_allowed("web") is False

    # 桌面应用始终可以导入本地素材
    assert file_import_allowed("desktop") is True

    # 自托管想恢复文件导入时显式打开
    monkeypatch.setenv("AUTOCLIP_ALLOW_FILE_IMPORT", "true")
    assert file_import_allowed("web") is True
