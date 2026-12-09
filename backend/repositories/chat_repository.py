"""
对话数据访问层
与项目里其它 Repository 一致：只做数据库操作，业务逻辑放在 services/chat_service.py
"""

from typing import List, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from .base import BaseRepository
from ..models.chat import ChatMessage, ChatSession


class ChatSessionRepository(BaseRepository[ChatSession]):
    """会话 Repository"""

    def __init__(self, db: Session):
        super().__init__(ChatSession, db)

    def list_recent(self, limit: int = 50) -> List[ChatSession]:
        return (
            self.db.query(ChatSession)
            .order_by(ChatSession.updated_at.desc())
            .limit(max(1, min(limit, 200)))
            .all()
        )

    def touch(self, session: ChatSession) -> ChatSession:
        """标记会话有新消息（updated_at 由 TimestampMixin 自动刷新）"""
        session.updated_at = func.now()
        self.db.add(session)
        return session


class ChatMessageRepository(BaseRepository[ChatMessage]):
    """消息 Repository"""

    def __init__(self, db: Session):
        super().__init__(ChatMessage, db)

    def list_for_session(self, session_id: str, limit: Optional[int] = None) -> List[ChatMessage]:
        query = (
            self.db.query(ChatMessage)
            .filter(ChatMessage.session_id == session_id)
            .order_by(ChatMessage.seq.asc(), ChatMessage.created_at.asc())
        )
        rows = query.all()
        if limit is not None and len(rows) > limit:
            return rows[-limit:]
        return rows

    def next_seq(self, session_id: str) -> int:
        current = (
            self.db.query(func.max(ChatMessage.seq))
            .filter(ChatMessage.session_id == session_id)
            .scalar()
        )
        return 0 if current is None else int(current) + 1

    def delete_after(self, session_id: str, seq: int) -> int:
        """删除 seq >= 指定值的消息（用于重新生成）"""
        rows = (
            self.db.query(ChatMessage)
            .filter(ChatMessage.session_id == session_id, ChatMessage.seq >= seq)
            .all()
        )
        for row in rows:
            self.db.delete(row)
        return len(rows)

    def last_of_role(self, session_id: str, role: str) -> Optional[ChatMessage]:
        return (
            self.db.query(ChatMessage)
            .filter(ChatMessage.session_id == session_id, ChatMessage.role == role)
            .order_by(ChatMessage.seq.desc())
            .first()
        )


__all__ = ["ChatSessionRepository", "ChatMessageRepository"]
