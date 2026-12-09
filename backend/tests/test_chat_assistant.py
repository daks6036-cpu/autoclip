"""AI 助手对话：持久化、项目上下文、流式生成与错误路径。

这些用例不访问外网：上游 SSE 用假的 ``_iter_openai_stream`` / 假的 manager 代替，
断言的是真实代码路径（DB 写入、SSE 事件格式、上下文拼装）。
"""

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.core.database import get_db, init_database, reset_database
from backend.models.clip import Clip, ClipStatus
from backend.models.project import Project, ProjectStatus, ProjectType
from backend.services import chat_service
from backend.services.chat_service import ChatEndpoint, ChatError


@pytest.fixture()
def db():
    reset_database()
    init_database()
    generator = get_db()
    session = next(generator)
    try:
        yield session
    finally:
        session.close()
        reset_database()


@pytest.fixture()
def project(db):
    project = Project(name="播客第 12 期", status=ProjectStatus.COMPLETED,
                      project_type=ProjectType.KNOWLEDGE, video_duration=3600)
    db.add(project)
    db.commit()
    db.refresh(project)
    clip = Clip(
        project_id=project.id,
        title="为什么大部分人做内容都失败了",
        start_time=125,
        end_time=185,
        duration=60,
        score=0.93,
        status=ClipStatus.COMPLETED,
        recommendation_reason="开场三秒给出反常识结论，冲突感强",
        tags=["观点", "涨粉"],
    )
    db.add(clip)
    db.commit()
    return project


def _parse_sse(chunks):
    events = []
    for chunk in chunks:
        assert chunk.startswith("event: "), chunk
        head, _, body = chunk.partition("\n")
        payload = body[len("data: "):].strip()
        events.append((head[len("event: "):], json.loads(payload)))
    return events


def test_session_and_messages_persist(db):
    session = chat_service.create_session(db, project_id=None)
    chat_service.add_message(db, session, role="user", content="帮我起 5 个标题")
    chat_service.add_message(db, session, role="assistant", content="1. …", model="qwen-plus")

    reloaded = chat_service.get_session(db, session.id)
    assert [m.role for m in reloaded.messages] == ["user", "assistant"]
    assert reloaded.message_count == 2
    assert reloaded.title == "帮我起 5 个标题"
    assert reloaded.last_message_at is not None


def test_create_session_rejects_unknown_project(db):
    with pytest.raises(ChatError) as error:
        chat_service.create_session(db, project_id="does-not-exist")
    assert error.value.status_code == 404


def test_workspace_context_uses_real_clip_data(db, project):
    context = chat_service.build_workspace_context(db, project.id)
    assert "播客第 12 期" in context
    assert "为什么大部分人做内容都失败了" in context
    assert "02:05 → 03:05" in context
    assert "0.93" in context

    session = chat_service.create_session(db, project_id=project.id)
    chat_service.add_message(db, session, role="user", content="第一条切片为什么评分高？")
    messages = chat_service.build_chat_messages(db, session)
    assert messages[0]["role"] == "system"
    assert "为什么大部分人做内容都失败了" in messages[0]["content"]
    assert messages[-1] == {"role": "user", "content": "第一条切片为什么评分高？"}


def test_session_model_and_temperature_roundtrip(db):
    session = chat_service.create_session(db, model="qwen-plus", temperature=0.4)
    updated = chat_service.update_session(db, session.id, {"temperature": 0.9, "model": "qwen-max"})
    assert updated.temperature == pytest.approx(0.9)
    assert updated.model == "qwen-max"
    with pytest.raises(ChatError):
        chat_service.update_session(db, session.id, {"temperature": 3.5})


def test_stream_reply_emits_deltas_and_persists(db, project, monkeypatch):
    session = chat_service.create_session(db, project_id=project.id)

    class FakeManager:
        current_provider = None

        def openai_compatible_endpoint(self):
            return {"base_url": "https://example.invalid/v1", "api_key": "sk-test",
                    "model": "qwen-plus", "provider": "dashscope"}

        def get_current_provider_info(self):
            return {"provider": "dashscope", "model": "qwen-plus", "available": True}

        def call(self, prompt):  # pragma: no cover - streaming path must not use it
            raise AssertionError("streaming path should not fall back to manager.call")

    monkeypatch.setattr("backend.core.llm_manager.get_llm_manager", lambda: FakeManager())

    seen_prompts = []

    def fake_stream(endpoint, messages, *, temperature, max_tokens):
        assert isinstance(endpoint, ChatEndpoint)
        assert endpoint.model == "qwen-plus"
        seen_prompts.extend(messages)
        yield {"type": "delta", "text": "这条切片"}
        yield {"type": "delta", "text": "评分高是因为开场冲突感强。"}
        yield {"type": "usage", "usage": {"total_tokens": 128}}
        yield {"type": "finish", "finish_reason": "stop"}

    monkeypatch.setattr(chat_service, "_iter_openai_stream", fake_stream)

    events = _parse_sse(list(chat_service.stream_reply(session.id, user_content="为什么高分？")))
    names = [name for name, _ in events]
    assert names == ["meta", "delta", "delta", "done"]
    assert events[0][1]["model"] == "qwen-plus"
    assert events[0][1]["streaming"] is True
    assert "".join(data["text"] for name, data in events if name == "delta") == \
        "这条切片评分高是因为开场冲突感强。"
    assert events[-1][1]["usage"]["total_tokens"] == 128

    # 系统提示词里带上了项目里的真实切片
    assert any("为什么大部分人做内容都失败了" in m.get("content", "") for m in seen_prompts)

    db.expire_all()
    stored = chat_service.get_session(db, session.id)
    assistant = [m for m in stored.messages if m.role == "assistant"][-1]
    assert assistant.content == "这条切片评分高是因为开场冲突感强。"
    assert assistant.error is None
    assert assistant.usage["chars"] == len(assistant.content)


def test_stream_reply_reports_upstream_error(db, monkeypatch):
    session = chat_service.create_session(db)

    class BrokenManager:
        current_provider = None

        def openai_compatible_endpoint(self):
            return None

        def get_current_provider_info(self):
            return {"provider": "dashscope", "model": "qwen-plus", "available": False}

        def call(self, prompt):
            raise ValueError("未配置LLM提供商，请自备 API Key 并到「设置 → 服务商与模型」填写")

    monkeypatch.setattr("backend.core.llm_manager.get_llm_manager", lambda: BrokenManager())

    events = _parse_sse(list(chat_service.stream_reply(session.id, user_content="你好")))
    assert events[0][0] == "meta"
    assert events[-1][0] == "error"
    assert "API Key" in events[-1][1]["message"]

    db.expire_all()
    stored = chat_service.get_session(db, session.id)
    assert stored.messages[-1].role == "assistant"
    assert stored.messages[-1].error and "API Key" in stored.messages[-1].error


def test_generate_blocking_streams_through_endpoint(db, monkeypatch):
    session = chat_service.create_session(db)

    class FakeManager:
        current_provider = None

        def openai_compatible_endpoint(self):
            return {"base_url": "https://example.invalid/v1", "api_key": "sk-test",
                    "model": "qwen-plus", "provider": "dashscope"}

        def get_current_provider_info(self):
            return {"provider": "dashscope", "model": "qwen-plus", "available": True}

    monkeypatch.setattr("backend.core.llm_manager.get_llm_manager", lambda: FakeManager())
    monkeypatch.setattr(chat_service, "_iter_openai_stream",
                        lambda endpoint, messages, *, temperature, max_tokens: iter(
                            [{"type": "delta", "text": "第一段。"}, {"type": "delta", "text": "第二段。"}]))

    message = chat_service.generate_blocking(db, session, user_content="写两句")
    assert message["content"] == "第一段。第二段。"
    assert message["role"] == "assistant"


@pytest.fixture()
def client(db, monkeypatch):
    from backend.api.v1.chat import router

    app = FastAPI()
    app.include_router(router, prefix="/api/v1")

    class FakeManager:
        current_provider = None

        def openai_compatible_endpoint(self):
            return {"base_url": "https://example.invalid/v1", "api_key": "sk-test",
                    "model": "qwen-plus", "provider": "dashscope"}

        def get_current_provider_info(self):
            return {"provider": "dashscope", "display_name": "通义千问", "model": "qwen-plus", "available": True}

    monkeypatch.setattr("backend.core.llm_manager.get_llm_manager", lambda: FakeManager())
    monkeypatch.setattr(chat_service, "_iter_openai_stream",
                        lambda endpoint, messages, *, temperature, max_tokens: iter(
                            [{"type": "delta", "text": "好的，"} , {"type": "delta", "text": "这是回答。"}]))
    with TestClient(app) as test_client:
        yield test_client


def test_router_crud_and_streaming(client):
    status = client.get("/api/v1/chat/status").json()
    assert status["configured"] is True
    assert status["streaming"] is True
    assert status["model"] == "qwen-plus"

    created = client.post("/api/v1/chat/sessions", json={"title": "标题助手"})
    assert created.status_code == 201
    session_id = created.json()["id"]

    listed = client.get("/api/v1/chat/sessions").json()["sessions"]
    assert [s["id"] for s in listed] == [session_id]

    with client.stream("POST", f"/api/v1/chat/sessions/{session_id}/messages",
                       json={"content": "写一句开场白", "stream": True}) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        body = "".join(response.iter_text())
    assert "event: delta" in body and "event: done" in body

    detail = client.get(f"/api/v1/chat/sessions/{session_id}").json()
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant"]
    assert detail["messages"][-1]["content"] == "好的，这是回答。"

    patched = client.patch(f"/api/v1/chat/sessions/{session_id}", json={"title": "改名了"})
    assert patched.json()["title"] == "改名了"

    assert client.delete(f"/api/v1/chat/sessions/{session_id}").status_code == 204
    assert client.get(f"/api/v1/chat/sessions/{session_id}").status_code == 404


def test_router_rejects_blank_message(client):
    session_id = client.post("/api/v1/chat/sessions", json={}).json()["id"]
    response = client.post(f"/api/v1/chat/sessions/{session_id}/messages",
                           json={"content": "   ", "stream": False})
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# 真实 HTTP 路径：本地起一个 OpenAI 兼容的 SSE 服务，验证请求体与流解析
# ---------------------------------------------------------------------------

def _serve_once(handler_logic):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    captured = {}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):  # noqa: N802 - http.server 接口
            length = int(self.headers.get("Content-Length") or 0)
            captured["path"] = self.path
            captured["auth"] = self.headers.get("Authorization")
            captured["body"] = json.loads(self.rfile.read(length) or b"{}")
            handler_logic(self, captured)

        def log_message(self, *args):  # 安静
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, captured


def test_iter_openai_stream_sends_history_and_parses_sse():
    def logic(handler, captured):
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Connection", "close")
        handler.close_connection = True
        handler.end_headers()
        for piece in ["你好", "，世界"]:
            chunk = {"choices": [{"delta": {"content": piece}, "finish_reason": None}]}
            handler.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
            handler.wfile.flush()
        usage = {"choices": [], "usage": {"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14}}
        handler.wfile.write(f"data: {json.dumps(usage)}\n\n".encode())
        handler.wfile.write(b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n')
        handler.wfile.write(b"data: [DONE]\n\n")
        handler.wfile.flush()

    server, captured = _serve_once(logic)
    try:
        endpoint = ChatEndpoint(base_url=f"http://127.0.0.1:{server.server_port}/v1",
                                api_key="sk-secret-value", model="mock-model")
        events = list(chat_service._iter_openai_stream(
            endpoint,
            [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
            temperature=0.3, max_tokens=256,
        ))
    finally:
        server.shutdown()
        server.server_close()

    assert captured["path"].endswith("/v1/chat/completions")
    assert captured["auth"] == "Bearer sk-secret-value"
    assert captured["body"]["model"] == "mock-model"
    assert captured["body"]["stream"] is True
    assert captured["body"]["messages"][1] == {"role": "user", "content": "hi"}
    assert [e.get("text") for e in events if e["type"] == "delta"] == ["你好", "，世界"]
    assert any(e["type"] == "usage" and e["usage"]["total_tokens"] == 14 for e in events)
    assert any(e["type"] == "finish" and e["finish_reason"] == "stop" for e in events)


def test_iter_openai_stream_raises_chat_error_on_upstream_failure():
    def logic(handler, captured):
        body = json.dumps({"error": {"message": "invalid api key"}}).encode()
        handler.send_response(401)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    server, _captured = _serve_once(logic)
    try:
        endpoint = ChatEndpoint(base_url=f"http://127.0.0.1:{server.server_port}/v1",
                                api_key="sk-bad", model="mock-model")
        with pytest.raises(ChatError) as error:
            list(chat_service._iter_openai_stream(
                endpoint, [{"role": "user", "content": "hi"}], temperature=None, max_tokens=64))
    finally:
        server.shutdown()
        server.server_close()

    assert error.value.code == "upstream_401"
    assert error.value.status_code == 502
    assert "invalid api key" in str(error.value)
