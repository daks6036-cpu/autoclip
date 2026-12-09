"""AI 助手对话服务。

设计目标（与仓库其它服务保持一致的取舍）：

* **真实调用**：走设置页里已保存的服务商（``LLMManager``），没有 key 就明确报错，
  不做任何本地假回复。
* **真流式**：服务商是 OpenAI 兼容接口时直接消费上游 ``stream: true`` 的 SSE，
  token 到达即推送；只有无法解析出兼容端点时才退回整包生成，并按句切分推送。
* **可复盘**：用户消息、助手消息、用量、错误都写进 SQLite（``chat_sessions`` /
  ``chat_messages``），刷新页面或重启进程后对话仍在。
* **有上下文**：会话可关联一个项目，助手能看到项目状态、切片标题/评分/时间码、
  合集结构，回答“这条切片为什么高分”“帮我写发布文案”这类问题不必再复制粘贴。
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional

from sqlalchemy.orm import Session

from backend.core.database import SessionLocal
from backend.core.llm_providers import http_chat_body, guarded_chat_kwargs, token_param_kwargs
from backend.core.log_redaction import redact_text
from backend.models.chat import ChatMessage, ChatSession
from backend.models.clip import Clip
from backend.models.collection import Collection
from backend.models.project import Project
from backend.repositories.chat_repository import ChatMessageRepository, ChatSessionRepository

logger = logging.getLogger(__name__)

# 会话 → 模型的最大历史条数 / 单条最大字符数，避免一次请求把上下文撑爆。
MAX_HISTORY_MESSAGES = 40
MAX_MESSAGE_CHARS = 6000
MAX_WORKSPACE_CONTEXT_CHARS = 9000
MAX_CLIPS_IN_CONTEXT = 60
DEFAULT_MAX_TOKENS = 2048
STREAM_READ_TIMEOUT = 300

DEFAULT_SYSTEM_PROMPT = (
    "你是 AutoClip 内置的 AI 助手，服务于一位用 AutoClip 把长视频剪成竖屏短视频的创作者。\n"
    "你能看到当前关联项目的名称、状态、时长、切片列表（时间码、时长、评分、标题、推荐理由）"
    "以及合集结构；回答时请优先引用这些真实数据，不要编造项目里不存在的切片。\n"
    "回答要求：\n"
    "1. 直接给结论和可执行步骤，必要时用简短的 Markdown 列表或表格；\n"
    "2. 涉及切片时写出时间码与标题，方便用户在 AutoClip 里定位；\n"
    "3. 不知道就说明缺少哪些信息（例如尚未生成切片、模型未配置等），不要假装知道；\n"
    "4. 使用用户提问的语言回答。"
)


class ChatError(RuntimeError):
    """对话相关的可展示错误（不会带出 API Key 等敏感信息）。"""

    def __init__(self, message: str, *, code: str = "chat_error", status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


@dataclass
class ChatEndpoint:
    """一个可直接发起 OpenAI 兼容 Chat Completions 请求的端点。"""

    base_url: str
    api_key: str
    model: str
    provider: str = ""
    headers: Dict[str, str] = field(default_factory=dict)

    @property
    def chat_url(self) -> str:
        return f"{self.base_url.rstrip('/')}/chat/completions"


# ---------------------------------------------------------------------------
# 序列化
# ---------------------------------------------------------------------------

def serialize_message(message: ChatMessage) -> Dict[str, Any]:
    return {
        "id": message.id,
        "session_id": message.session_id,
        "seq": message.seq,
        "role": message.role,
        "content": message.content or "",
        "model": message.model,
        "usage": message.usage or {},
        "error": message.error,
        "created_at": message.created_at.isoformat() if message.created_at else None,
    }


def serialize_session(session: ChatSession, *, with_messages: bool = False) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "id": session.id,
        "title": session.title,
        "project_id": session.project_id,
        "system_prompt": session.system_prompt or "",
        "model": session.model,
        "temperature": session.temperature,
        "message_count": int(session.message_count or 0),
        "last_message_at": session.last_message_at.isoformat() if session.last_message_at else None,
        "created_at": session.created_at.isoformat() if session.created_at else None,
        "updated_at": session.updated_at.isoformat() if session.updated_at else None,
    }
    if with_messages:
        payload["messages"] = [serialize_message(message) for message in session.messages]
    return payload


# ---------------------------------------------------------------------------
# 会话 CRUD
# ---------------------------------------------------------------------------

def _derive_title(content: str, limit: int = 40) -> str:
    text = " ".join((content or "").split())
    if not text:
        return "新对话"
    return text[:limit] + ("…" if len(text) > limit else "")


def create_session(
    db: Session,
    *,
    title: Optional[str] = None,
    project_id: Optional[str] = None,
    system_prompt: Optional[str] = None,
    model: Optional[str] = None,
    temperature: Optional[float] = None,
) -> ChatSession:
    if project_id:
        project = db.get(Project, project_id)
        if project is None:
            raise ChatError("关联的项目不存在或已被删除", code="project_not_found", status_code=404)
    session = ChatSession(
        title=(title or "新对话").strip() or "新对话",
        project_id=project_id or None,
        system_prompt=system_prompt or None,
        model=(model or "").strip() or None,
        temperature=temperature,
    )
    db.add(session)
    db.commit()
    db.refresh(session)
    return session


def get_session(db: Session, session_id: str) -> ChatSession:
    session = db.get(ChatSession, session_id)
    if session is None:
        raise ChatError("对话不存在或已被删除", code="session_not_found", status_code=404)
    return session


def list_sessions(db: Session, limit: int = 50) -> List[ChatSession]:
    return ChatSessionRepository(db).list_recent(limit)


def update_session(db: Session, session_id: str, changes: Dict[str, Any]) -> ChatSession:
    session = get_session(db, session_id)
    if "title" in changes and changes["title"] is not None:
        title = str(changes["title"]).strip()
        if not title:
            raise ChatError("标题不能为空", code="invalid_title", status_code=422)
        session.title = title[:200]
    if "system_prompt" in changes:
        value = changes["system_prompt"]
        session.system_prompt = (str(value).strip() or None) if value is not None else None
    if "model" in changes:
        value = changes["model"]
        session.model = (str(value).strip() or None) if value is not None else None
    if "temperature" in changes:
        value = changes["temperature"]
        if value is None:
            session.temperature = None
        else:
            temperature = float(value)
            if temperature < 0 or temperature > 2:
                raise ChatError("温度需要在 0 到 2 之间", code="invalid_temperature", status_code=422)
            session.temperature = temperature
    if "project_id" in changes:
        project_id = changes["project_id"] or None
        if project_id and db.get(Project, project_id) is None:
            raise ChatError("关联的项目不存在或已被删除", code="project_not_found", status_code=404)
        session.project_id = project_id
    db.add(session)
    db.commit()
    db.refresh(session)
    return session


def delete_session(db: Session, session_id: str) -> None:
    session = get_session(db, session_id)
    db.delete(session)
    db.commit()


def add_message(
    db: Session,
    session: ChatSession,
    *,
    role: str,
    content: str,
    model: Optional[str] = None,
    usage: Optional[Dict[str, Any]] = None,
    error: Optional[str] = None,
) -> ChatMessage:
    repo = ChatMessageRepository(db)
    message = ChatMessage(
        session_id=session.id,
        seq=repo.next_seq(session.id),
        role=role,
        content=content,
        model=model,
        usage=usage,
        error=error,
    )
    db.add(message)
    session.message_count = int(session.message_count or 0) + 1
    if role == "user" and (not session.title or session.title == "新对话"):
        session.title = _derive_title(content)
    db.commit()
    db.refresh(message)
    session.last_message_at = message.created_at
    db.commit()
    db.refresh(session)
    return message


# ---------------------------------------------------------------------------
# 工作区上下文
# ---------------------------------------------------------------------------

def _fmt_seconds(value: Any) -> str:
    try:
        total = int(float(value))
    except (TypeError, ValueError):
        return "--:--"
    hours, rest = divmod(max(total, 0), 3600)
    minutes, seconds = divmod(rest, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def build_workspace_context(db: Session, project_id: Optional[str]) -> str:
    """把关联项目的真实数据整理成一段可读上下文；项目不存在时返回空串。"""
    if not project_id:
        return ""
    project = db.get(Project, project_id)
    if project is None:
        return ""

    status = getattr(project.status, "value", project.status)
    project_type = getattr(project.project_type, "value", project.project_type)
    lines: List[str] = [
        "## 当前关联项目（来自 AutoClip 数据库的真实数据）",
        f"- 项目 ID：{project.id}",
        f"- 名称：{project.name or '(未命名)'}",
        f"- 状态：{status}",
        f"- 类型：{project_type}",
        f"- 源视频时长：{int(project.video_duration or 0)} 秒（{_fmt_seconds(project.video_duration)}）",
    ]
    if project.description:
        lines.append(f"- 描述：{str(project.description)[:400]}")

    clips = (
        db.query(Clip)
        .filter(Clip.project_id == project.id)
        .order_by(Clip.start_time.asc())
        .limit(MAX_CLIPS_IN_CONTEXT)
        .all()
    )
    total_clips = db.query(Clip).filter(Clip.project_id == project.id).count()
    lines.append("")
    lines.append(f"## 切片（共 {total_clips} 条，最多展示 {MAX_CLIPS_IN_CONTEXT} 条）")
    if not clips:
        lines.append("- 该项目还没有切片。如果用户要求分析切片，请提示先完成处理。")
    for clip in clips:
        score = f"{clip.score:.2f}" if isinstance(clip.score, (int, float)) else "未评分"
        clip_status = getattr(clip.status, "value", clip.status)
        reason = (clip.recommendation_reason or "").replace("\n", " ").strip()
        tag = (clip.tags or []) if isinstance(clip.tags, list) else []
        tags = "、".join(str(t) for t in tag[:4])
        lines.append(
            f"- [{_fmt_seconds(clip.start_time)} → {_fmt_seconds(clip.end_time)}] "
            f"{clip.duration or 0} 秒 · 评分 {score} · 状态 {clip_status} · 标题：{clip.title or '(无标题)'}"
            + (f" · 标签：{tags}" if tags else "")
            + (f" · 推荐理由：{reason[:220]}" if reason else "")
        )

    collections = (
        db.query(Collection)
        .filter(Collection.project_id == project.id)
        .limit(20)
        .all()
    )
    if collections:
        lines.append("")
        lines.append("## 合集")
        for collection in collections:
            count = len(collection.clips or [])
            lines.append(f"- {collection.name or '(未命名合集)'}：{count} 条切片")

    context = "\n".join(lines)
    if len(context) > MAX_WORKSPACE_CONTEXT_CHARS:
        context = context[:MAX_WORKSPACE_CONTEXT_CHARS] + "\n…（上下文过长已截断）"
    return context


def build_chat_messages(
    db: Session,
    session: ChatSession,
    *,
    model: Optional[str] = None,
) -> List[Dict[str, str]]:
    workspace = build_workspace_context(db, session.project_id)
    system_prompt = (session.system_prompt or "").strip() or DEFAULT_SYSTEM_PROMPT
    if workspace:
        system_prompt = f"{system_prompt}\n\n{workspace}"

    built: List[Dict[str, str]] = []
    if system_prompt:
        built.append({"role": "system", "content": system_prompt})

    history = ChatMessageRepository(db).list_for_session(session.id, limit=MAX_HISTORY_MESSAGES)
    for message in history:
        if message.role not in ("user", "assistant"):
            continue
        content = (message.content or "").strip()
        if not content:
            continue
        built.append({"role": message.role, "content": content[:MAX_MESSAGE_CHARS]})
    if model:
        logger.debug("chat request model=%s messages=%d", model, len(built))
    return built


# ---------------------------------------------------------------------------
# 服务商解析
# ---------------------------------------------------------------------------

def resolve_chat_endpoint(manager: Any, model_override: Optional[str] = None) -> Optional[ChatEndpoint]:
    """解析当前设置里的 OpenAI 兼容端点；解析不出来返回 None（由调用方走整包回退）。"""
    endpoint_info: Optional[Dict[str, str]] = None
    try:
        endpoint_info = manager.openai_compatible_endpoint()
    except Exception:  # noqa: BLE001 - 配置损坏时不应让对话 500
        logger.exception("解析对话端点失败，尝试使用当前提供商")
    info = {}
    try:
        info = manager.get_current_provider_info() or {}
    except Exception:  # noqa: BLE001
        info = {}

    headers: Dict[str, str] = {}
    provider = getattr(manager, "current_provider", None)
    provider_kwargs = getattr(provider, "kwargs", None) or {}
    extra_headers = provider_kwargs.get("http_headers") if isinstance(provider_kwargs, dict) else None
    if isinstance(extra_headers, dict):
        headers.update({str(k): str(v) for k, v in extra_headers.items()})

    if endpoint_info and endpoint_info.get("base_url"):
        base_url = str(endpoint_info["base_url"])
        api_key = str(endpoint_info.get("api_key") or "")
        model = (model_override or str(endpoint_info.get("model") or "")).strip()
        provider_name = str(endpoint_info.get("provider") or info.get("provider") or "")
        if not model:
            return None
        return ChatEndpoint(base_url=base_url, api_key=api_key, model=model,
                            provider=provider_name, headers=headers)

    # 兜底：部分预设（Ollama / LM Studio / 中转站）只有 provider 实例上的 base_url
    base_url = str(getattr(provider, "base_url", "") or info.get("base_url") or "").strip()
    model = (model_override or getattr(provider, "model_name", "") or info.get("model") or "").strip()
    if not base_url or not model:
        return None
    return ChatEndpoint(base_url=base_url, api_key=str(getattr(provider, "api_key", "") or ""),
                        model=model, provider=str(info.get("provider") or ""), headers=headers)


def chat_status(manager: Any) -> Dict[str, Any]:
    try:
        info = manager.get_current_provider_info() or {}
    except Exception:  # noqa: BLE001
        info = {}
    endpoint = resolve_chat_endpoint(manager)
    available = _endpoint_ready(endpoint) and info.get("available", True)
    return {
        "configured": bool(available),
        "streaming": bool(available and endpoint is not None),
        "provider": info.get("display_name") or info.get("provider") or "",
        "provider_id": info.get("provider") or "",
        "model": endpoint.model if endpoint else (info.get("model") or ""),
        "base_url": endpoint.base_url if endpoint else (info.get("base_url") or ""),
        "init_error_type": info.get("init_error_type"),
        "hint": "" if available else "尚未配置可用的 AI 服务商，请到「设置 → 服务商与模型」填写 API Key 后重试。",
    }


# ---------------------------------------------------------------------------
# SSE 工具
# ---------------------------------------------------------------------------

def sse(event: str, data: Dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _endpoint_ready(endpoint: Optional[ChatEndpoint]) -> bool:
    """端点可用 = 解析到了地址，且要么有 Key，要么是本机服务（Ollama / LM Studio）。"""
    if endpoint is None:
        return False
    if endpoint.api_key:
        return True
    from backend.core.llm_providers import is_local_url
    return bool(is_local_url(endpoint.base_url))


def ensure_endpoint_ready(endpoint: Optional[ChatEndpoint]) -> None:
    """没有 Key 就别发请求：直接给出可操作的提示，而不是把 401/SSL 原文丢给用户。"""
    if endpoint is not None and not _endpoint_ready(endpoint):
        raise ChatError(
            "尚未配置可用的 AI 服务商：请到「设置 → 服务商与模型」填写 API Key 后重试"
            "（本地 Ollama / LM Studio 可以留空）。",
            code="provider_not_configured",
            status_code=409,
        )


def _friendly_network_error(error: BaseException) -> Optional[str]:
    """把 requests/urllib3 的底层报错翻成用户能行动的提示。"""
    text = str(error)
    lowered = text.lower()
    host = ""
    try:
        from urllib.parse import urlsplit
        import re as _re
        match = _re.search(r"host='([^']+)'", text)
        if match:
            host = match.group(1)
        else:
            url = _re.search(r"https?://[^\s'\")]+", text)
            if url:
                host = urlsplit(url.group(0)).hostname or ""
    except Exception:  # noqa: BLE001
        host = ""
    suffix = f"（{host}）" if host else ""
    if "ssl" in lowered or "certificate" in lowered:
        return f"连接服务商失败{suffix}：TLS/证书校验没有通过。请检查网络/代理，或改用可用的 Base URL。"
    if "timed out" in lowered or "timeout" in lowered:
        return f"服务商响应超时{suffix}。请稍后重试，或换一个更快的模型/线路。"
    if "connection" in lowered or "max retries" in lowered or "name resolution" in lowered:
        return f"连不上服务商{suffix}。请检查网络、代理设置和 Base URL 是否正确。"
    return None


def _safe_error_text(error: BaseException) -> str:
    """给用户看的错误文案。

    ``llm_telemetry.sanitize_exception_text`` 是给遥测用的（只留错误类型和 host），
    会把「未配置 API Key」这类可操作提示抹成 ``unknown``；对话界面需要原文，
    所以这里保留异常消息，只做凭据脱敏（``redact_text`` 覆盖 sk-/Bearer/Authorization 等）。
    """
    friendly = None if isinstance(error, ChatError) else _friendly_network_error(error)
    text = friendly or str(error).strip() or error.__class__.__name__
    try:
        text = str(redact_text(text))
    except Exception:  # noqa: BLE001 - 脱敏失败时也不能把原文带出去
        text = error.__class__.__name__
    return text[:600]


# ---------------------------------------------------------------------------
# 生成
# ---------------------------------------------------------------------------

def _iter_openai_stream(
    endpoint: ChatEndpoint,
    messages: List[Dict[str, str]],
    *,
    temperature: Optional[float],
    max_tokens: int,
) -> Iterator[Dict[str, Any]]:
    """逐块产出 {'type': 'delta'|'usage', ...}；上游非 200 时抛出 ChatError。"""
    import requests

    payload: Dict[str, Any] = {
        "model": endpoint.model,
        "messages": messages,
        "stream": True,
        "max_tokens": max_tokens,
    }
    if temperature is not None:
        payload["temperature"] = float(temperature)
    base = endpoint.base_url
    payload = token_param_kwargs(endpoint.model, base, guarded_chat_kwargs(base, payload))
    body = http_chat_body(payload)

    headers = {"Content-Type": "application/json", **endpoint.headers}
    api_key = endpoint.api_key
    if not api_key:
        # 本地 Ollama / LM Studio 不校验 Key；部分中转站要求非空，用官方占位符。
        from backend.core.llm_providers import OPENAI_COMPATIBLE_PLACEHOLDER_KEY, is_local_url
        if not is_local_url(endpoint.base_url):
            api_key = OPENAI_COMPATIBLE_PLACEHOLDER_KEY
    if api_key:
        headers.setdefault("Authorization", f"Bearer {api_key}")

    response = requests.post(
        endpoint.chat_url,
        headers=headers,
        json=body,
        stream=True,
        timeout=(15, STREAM_READ_TIMEOUT),
    )
    try:
        if response.status_code >= 400:
            detail = ""
            try:
                detail = response.text[:400]
            except Exception:  # noqa: BLE001
                detail = ""
            detail = redact_text(detail) if detail else ""
            raise ChatError(
                f"服务商返回 {response.status_code}"
                + (f"：{detail}" if detail else ""),
                code=f"upstream_{response.status_code}",
                status_code=502,
            )

        for raw in response.iter_lines(decode_unicode=False):
            if not raw:
                continue
            line = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
            line = line.strip()
            if line.startswith("event:") or line.startswith(":"):
                continue
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data:
                continue
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue
            usage = chunk.get("usage")
            if isinstance(usage, dict):
                yield {"type": "usage", "usage": usage}
            choices = chunk.get("choices") or []
            for choice in choices:
                delta = choice.get("delta") or {}
                piece = delta.get("content")
                if isinstance(piece, str) and piece:
                    yield {"type": "delta", "text": piece}
                finish = choice.get("finish_reason")
                if finish:
                    yield {"type": "finish", "finish_reason": finish}
    finally:
        try:
            response.close()
        except Exception:  # noqa: BLE001
            pass


def _chunk_text(text: str, size: int = 24) -> Iterator[str]:
    """整包回退时的分段推送：优先按句号/换行切，保证前端观感接近流式。"""
    buffer = ""
    for char in text:
        buffer += char
        if len(buffer) >= size and char in "。！？；\n.!?;":
            yield buffer
            buffer = ""
        elif len(buffer) >= size * 3:
            yield buffer
            buffer = ""
    if buffer:
        yield buffer


def stream_reply(session_id: str, *, user_content: Optional[str] = None,
                 regenerate: bool = False) -> Iterator[str]:
    """SSE 生成器：持久化消息并逐 token 推送。

    自己开数据库会话，因为 StreamingResponse 的迭代发生在请求依赖清理之后。
    """
    from backend.core.llm_manager import get_llm_manager

    db = SessionLocal()
    assistant: Optional[ChatMessage] = None
    started = time.monotonic()
    try:
        session = get_session(db, session_id)

        if regenerate:
            # 删掉最后一条助手消息，用同样的上下文重跑
            last_assistant = ChatMessageRepository(db).last_of_role(session.id, "assistant")
            if last_assistant is not None:
                ChatMessageRepository(db).delete_after(session.id, last_assistant.seq)
                session.message_count = max(0, int(session.message_count or 0) - 1)
                db.commit()
            last_user = ChatMessageRepository(db).last_of_role(session.id, "user")
            if last_user is None:
                raise ChatError("没有可以重新生成的问题", code="nothing_to_regenerate", status_code=409)
        else:
            content = (user_content or "").strip()
            if not content:
                raise ChatError("消息内容不能为空", code="empty_message", status_code=422)
            last_user = add_message(db, session, role="user", content=content)

        manager = get_llm_manager()
        endpoint = resolve_chat_endpoint(manager, session.model)
        ensure_endpoint_ready(endpoint)
        model_name = endpoint.model if endpoint else (session.model or "")

        messages = build_chat_messages(db, session, model=model_name)
        if not messages or messages[-1]["role"] != "user":
            raise ChatError("会话里还没有用户消息", code="empty_conversation", status_code=409)

        # 先落一条空的助手消息：即使流中断，用户刷新也能看到本条与半截内容。
        assistant = add_message(
            db, session, role="assistant", content="",
            model=model_name or None, usage={"streaming": True},
        )
        yield sse("meta", {
            "session_id": session.id,
            "user_message_id": last_user.id,
            "assistant_message_id": assistant.id,
            "model": model_name,
            "provider": endpoint.provider if endpoint else "",
            "streaming": endpoint is not None,
        })

        collected: List[str] = []
        usage: Dict[str, Any] = {}
        finish_reason: Optional[str] = None

        if endpoint is None:
            # 没有可解析的兼容端点：走 LLMManager 的整包调用（Gemini 原生 / 自定义 SDK）。
            def _blocking() -> str:
                prompt = "\n\n".join(
                    f"{'用户' if m['role'] == 'user' else '助手' if m['role'] == 'assistant' else '系统'}：{m['content']}"
                    for m in messages
                )
                return manager.call(prompt)

            result = _blocking()
            for piece in _chunk_text(result):
                collected.append(piece)
                yield sse("delta", {"text": piece})
        else:
            for event in _iter_openai_stream(
                endpoint,
                messages,
                temperature=session.temperature,
                max_tokens=DEFAULT_MAX_TOKENS,
            ):
                if event["type"] == "delta":
                    text = event["text"]
                    collected.append(text)
                    yield sse("delta", {"text": text})
                elif event["type"] == "usage":
                    usage = {**usage, **event["usage"]}
                elif event["type"] == "finish":
                    finish_reason = event.get("finish_reason")

        content = "".join(collected)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        usage_payload = {
            **usage,
            "elapsed_ms": elapsed_ms,
            "chars": len(content),
            "streaming": endpoint is not None,
        }
        if finish_reason:
            usage_payload["finish_reason"] = finish_reason

        assistant.content = content
        assistant.usage = usage_payload
        assistant.error = None
        db.add(assistant)
        db.commit()

        yield sse("done", {
            "message_id": assistant.id,
            "content": content,
            "model": model_name,
            "usage": usage_payload,
            "finish_reason": finish_reason,
        })
    except GeneratorExit:  # 客户端断开：保留已生成内容
        if assistant is not None:
            try:
                assistant.content = assistant.content or ""
                assistant.usage = {**(assistant.usage or {}), "interrupted": True}
                db.add(assistant)
                db.commit()
            except Exception:  # noqa: BLE001
                db.rollback()
        raise
    except ChatError as error:
        db.rollback()
        _persist_error(db, session_id, assistant, error)
        yield sse("error", {"code": error.code, "message": _safe_error_text(error)})
    except Exception as error:  # noqa: BLE001 - 上游/网络错误统一转成可展示消息
        db.rollback()
        logger.exception("AI 助手生成失败")
        message = _safe_error_text(error)
        _persist_error(db, session_id, assistant, error)
        yield sse("error", {"code": "generation_failed", "message": message})
    finally:
        db.close()


def _persist_error(db: Session, session_id: str, assistant: Optional[ChatMessage],
                   error: BaseException) -> None:
    """把失败写回消息行，刷新后仍能看到错误原因。"""
    try:
        text = _safe_error_text(error)
        if assistant is not None:
            row = db.get(ChatMessage, assistant.id)
            if row is not None:
                row.error = text
                row.usage = {**(row.usage or {}), "streaming": False}
                db.add(row)
                db.commit()
                return
        session = db.get(ChatSession, session_id)
        if session is not None:
            add_message(db, session, role="assistant", content="", error=text)
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("写入对话错误信息失败")


def generate_blocking(db: Session, session: ChatSession, *, user_content: Optional[str] = None,
                      regenerate: bool = False) -> Dict[str, Any]:
    """非流式接口：内部复用同一套逻辑，收集完整回答后一次返回。"""
    if regenerate:
        last_assistant = ChatMessageRepository(db).last_of_role(session.id, "assistant")
        if last_assistant is not None:
            ChatMessageRepository(db).delete_after(session.id, last_assistant.seq)
            session.message_count = max(0, int(session.message_count or 0) - 1)
            db.commit()
        if ChatMessageRepository(db).last_of_role(session.id, "user") is None:
            raise ChatError("没有可以重新生成的问题", code="nothing_to_regenerate", status_code=409)
    else:
        content = (user_content or "").strip()
        if not content:
            raise ChatError("消息内容不能为空", code="empty_message", status_code=422)
        add_message(db, session, role="user", content=content)

    from backend.core.llm_manager import get_llm_manager

    manager = get_llm_manager()
    endpoint = resolve_chat_endpoint(manager, session.model)
    ensure_endpoint_ready(endpoint)
    model_name = endpoint.model if endpoint else (session.model or "")
    messages = build_chat_messages(db, session, model=model_name)
    started = time.monotonic()

    if endpoint is None:
        prompt = "\n\n".join(
            f"{'用户' if m['role'] == 'user' else '助手' if m['role'] == 'assistant' else '系统'}：{m['content']}"
            for m in messages
        )
        try:
            text = manager.call(prompt)
        except Exception as error:  # noqa: BLE001
            raise ChatError(_safe_error_text(error), code="generation_failed", status_code=502) from None
        usage = {"elapsed_ms": int((time.monotonic() - started) * 1000), "chars": len(text), "streaming": False}
    else:
        parts: List[str] = []
        usage = {}
        try:
            for event in _iter_openai_stream(endpoint, messages, temperature=session.temperature,
                                             max_tokens=DEFAULT_MAX_TOKENS):
                if event["type"] == "delta":
                    parts.append(event["text"])
                elif event["type"] == "usage":
                    usage = {**usage, **event["usage"]}
        except ChatError:
            raise
        except Exception as error:  # noqa: BLE001
            raise ChatError(_safe_error_text(error), code="generation_failed", status_code=502) from None
        text = "".join(parts)
        usage = {**usage, "elapsed_ms": int((time.monotonic() - started) * 1000),
                 "chars": len(text), "streaming": True}

    message = add_message(db, session, role="assistant", content=text, model=model_name or None, usage=usage)
    return serialize_message(message)


__all__ = [
    "ChatError",
    "ChatEndpoint",
    "DEFAULT_SYSTEM_PROMPT",
    "add_message",
    "build_chat_messages",
    "build_workspace_context",
    "chat_status",
    "ensure_endpoint_ready",
    "create_session",
    "delete_session",
    "generate_blocking",
    "get_session",
    "list_sessions",
    "resolve_chat_endpoint",
    "serialize_message",
    "serialize_session",
    "sse",
    "stream_reply",
    "update_session",
]
