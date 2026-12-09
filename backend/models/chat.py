"""
AI 助手对话模型
会话与消息都落在同一个 SQLite 库里，和项目/切片共享生命周期，不依赖 Redis 或外部服务。
"""

from sqlalchemy import Column, String, Text, Integer, Float, ForeignKey, JSON, DateTime, Index
from sqlalchemy.orm import relationship

from .base import BaseModel


class ChatSession(BaseModel):
    """一次对话（可关联一个项目，作为上下文）"""

    __tablename__ = "chat_sessions"

    title = Column(
        String(200),
        nullable=False,
        default="新对话",
        comment="会话标题（首条用户消息自动生成）",
    )
    project_id = Column(
        String(36),
        nullable=True,
        index=True,
        comment="关联项目 ID（可空；用于把项目与切片作为上下文）",
    )
    system_prompt = Column(
        Text,
        nullable=True,
        comment="自定义系统提示词；为空时使用内置模板 + 工作区上下文",
    )
    model = Column(
        String(200),
        nullable=True,
        comment="本次会话使用的模型（为空时跟随设置页当前模型）",
    )
    temperature = Column(
        Float,
        nullable=True,
        comment="采样温度（为空时跟随服务商默认值）",
    )
    message_count = Column(
        Integer,
        nullable=False,
        default=0,
        comment="消息条数（含用户与助手）",
    )
    last_message_at = Column(
        DateTime(timezone=True),
        nullable=True,
        comment="最后一条消息时间",
    )

    messages = relationship(
        "ChatMessage",
        back_populates="session",
        cascade="all, delete-orphan",
        order_by="ChatMessage.seq",
    )

    def __repr__(self) -> str:
        return f"<ChatSession(id={self.id}, title='{self.title}')>"


class ChatMessage(BaseModel):
    """会话中的一条消息"""

    __tablename__ = "chat_messages"
    __table_args__ = (
        Index("ix_chat_messages_session_seq", "session_id", "seq"),
    )

    session_id = Column(
        # 删除会话时由 ORM cascade 处理；SQLite 默认未开启外键约束，这里只声明关系。
        String(36),
        ForeignKey("chat_sessions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="所属会话 ID",
    )
    seq = Column(
        Integer,
        nullable=False,
        default=0,
        comment="会话内的顺序号（从 0 开始）",
    )
    role = Column(
        String(16),
        nullable=False,
        comment="角色：user / assistant / system",
    )
    content = Column(
        Text,
        nullable=False,
        default="",
        comment="消息正文（Markdown）",
    )
    model = Column(
        String(200),
        nullable=True,
        comment="生成这条消息的模型",
    )
    usage = Column(
        JSON,
        nullable=True,
        comment="用量与耗时等元数据",
    )
    error = Column(
        Text,
        nullable=True,
        comment="生成失败时的错误摘要",
    )

    session = relationship("ChatSession", back_populates="messages")

    def __repr__(self) -> str:
        return f"<ChatMessage(id={self.id}, role='{self.role}', seq={self.seq})>"
