"""AI 助手对话 API

* ``GET  /api/v1/chat/status``                   当前服务商是否可用、是否支持流式
* ``GET  /api/v1/chat/sessions``                 会话列表
* ``POST /api/v1/chat/sessions``                 新建会话（可关联项目）
* ``GET  /api/v1/chat/sessions/{id}``            会话详情（含全部消息）
* ``PATCH/DELETE /api/v1/chat/sessions/{id}``    修改 / 删除会话
* ``POST /api/v1/chat/sessions/{id}/messages``   发消息（``stream=true`` 走 SSE）
* ``POST /api/v1/chat/sessions/{id}/regenerate`` 重新生成最后一条回答
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, Body, Depends, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from backend.core.database import get_db
from backend.services import chat_service
from backend.services.chat_service import ChatError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/chat", tags=["chat"])

SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",  # nginx 之类反代不要缓冲，否则流式被攒成一整块
}


def _handle(error: ChatError):
    from fastapi import HTTPException

    raise HTTPException(status_code=error.status_code, detail=str(error))


class SessionCreate(BaseModel):
    title: Optional[str] = Field(default=None, max_length=200)
    project_id: Optional[str] = None
    system_prompt: Optional[str] = None
    model: Optional[str] = Field(default=None, max_length=200)
    temperature: Optional[float] = Field(default=None, ge=0, le=2)


class SessionUpdate(BaseModel):
    title: Optional[str] = Field(default=None, max_length=200)
    project_id: Optional[str] = None
    system_prompt: Optional[str] = None
    model: Optional[str] = Field(default=None, max_length=200)
    temperature: Optional[float] = Field(default=None, ge=0, le=2)


class MessageCreate(BaseModel):
    content: str = Field(default="", max_length=20000)
    stream: bool = True


@router.get("/status")
async def get_status() -> Dict[str, Any]:
    """AI 服务商状态：前端据此决定是否提示去设置页配置。"""
    from backend.core.llm_manager import get_llm_manager

    try:
        return chat_service.chat_status(get_llm_manager())
    except Exception as error:  # noqa: BLE001 - 状态查询不应 500
        logger.exception("读取 AI 服务商状态失败")
        return {
            "configured": False,
            "streaming": False,
            "provider": "",
            "model": "",
            "hint": f"读取 AI 配置失败：{error}",
        }


@router.get("/sessions")
async def list_sessions(limit: int = Query(default=50, ge=1, le=200),
                        db: Session = Depends(get_db)) -> Dict[str, Any]:
    sessions = chat_service.list_sessions(db, limit=limit)
    return {"sessions": [chat_service.serialize_session(s) for s in sessions]}


@router.post("/sessions", status_code=201)
async def create_session(body: SessionCreate = Body(default=SessionCreate()),
                         db: Session = Depends(get_db)) -> Dict[str, Any]:
    try:
        session = chat_service.create_session(
            db,
            title=body.title,
            project_id=body.project_id,
            system_prompt=body.system_prompt,
            model=body.model,
            temperature=body.temperature,
        )
    except ChatError as error:
        _handle(error)
    return chat_service.serialize_session(session, with_messages=True)


@router.get("/sessions/{session_id}")
async def get_session(session_id: str, db: Session = Depends(get_db)) -> Dict[str, Any]:
    try:
        session = chat_service.get_session(db, session_id)
    except ChatError as error:
        _handle(error)
    return chat_service.serialize_session(session, with_messages=True)


@router.patch("/sessions/{session_id}")
async def update_session(session_id: str, body: SessionUpdate,
                         db: Session = Depends(get_db)) -> Dict[str, Any]:
    changes = body.model_dump(exclude_unset=True)
    try:
        session = chat_service.update_session(db, session_id, changes)
    except ChatError as error:
        _handle(error)
    return chat_service.serialize_session(session, with_messages=True)


@router.delete("/sessions/{session_id}", status_code=204)
async def delete_session(session_id: str, db: Session = Depends(get_db)) -> None:
    try:
        chat_service.delete_session(db, session_id)
    except ChatError as error:
        _handle(error)


@router.post("/sessions/{session_id}/messages")
async def send_message(session_id: str, body: MessageCreate,
                       db: Session = Depends(get_db)):
    """发一条消息。``stream=true`` 返回 SSE（event: meta / delta / done / error）。"""
    # 先确认会话存在，避免流式响应开始后才报 404
    try:
        chat_service.get_session(db, session_id)
    except ChatError as error:
        _handle(error)

    if not body.stream:
        try:
            message = await _run_blocking(session_id, body.content, regenerate=False)
        except ChatError as error:
            _handle(error)
        return {"message": message}

    generator = chat_service.stream_reply(session_id, user_content=body.content)
    return StreamingResponse(generator, media_type="text/event-stream", headers=SSE_HEADERS)


@router.post("/sessions/{session_id}/regenerate")
async def regenerate(session_id: str, stream: bool = Query(default=True),
                     db: Session = Depends(get_db)):
    try:
        chat_service.get_session(db, session_id)
    except ChatError as error:
        _handle(error)

    if not stream:
        try:
            message = await _run_blocking(session_id, "", regenerate=True)
        except ChatError as error:
            _handle(error)
        return {"message": message}

    generator = chat_service.stream_reply(session_id, regenerate=True)
    return StreamingResponse(generator, media_type="text/event-stream", headers=SSE_HEADERS)


async def _run_blocking(session_id: str, content: str, *, regenerate: bool):
    """在事件循环外执行阻塞调用，避免一次长回答卡住整个 worker。"""
    import anyio

    from backend.core.database import SessionLocal

    def _work():
        own_db = SessionLocal()
        try:
            session = chat_service.get_session(own_db, session_id)
            return chat_service.generate_blocking(
                own_db, session, user_content=content, regenerate=regenerate
            )
        finally:
            own_db.close()

    return await anyio.to_thread.run_sync(_work)
