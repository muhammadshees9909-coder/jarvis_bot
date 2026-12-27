"""SQLite persistence layer (SQLAlchemy) for JARVIS chat history.

Stores one row per chat session and one row per message so the extension can
reload past conversations and the AI can be given short-term memory.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    create_engine,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker

from config.settings import DATABASE_URL


class Base(DeclarativeBase):
    """Declarative base for all JARVIS tables."""


class User(Base):
    """A registered JARVIS account.

    Passwords are never stored in plain text: ``password_hash`` holds a bcrypt
    digest produced by ``services.auth_service``. ``settings_json`` keeps the
    account-synced dashboard settings (voice profile, wake word, ...) so the
    user's preferences follow them across devices.
    """

    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    name: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    settings_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )


class ChatSession(Base):
    """A single conversation thread, keyed by a client-supplied id."""

    __tablename__ = "chat_sessions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # NULL = anonymous (extension widget / logged-out dashboard).
    user_id: Mapped[Optional[str]] = mapped_column(
        String(32), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    title: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    messages: Mapped[List["ChatMessage"]] = relationship(
        back_populates="session",
        cascade="all, delete-orphan",
        order_by="ChatMessage.id",
    )


class ChatMessage(Base):
    """A single user or assistant turn inside a session."""

    __tablename__ = "chat_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("chat_sessions.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[str] = mapped_column(String(16))  # "user" | "assistant"
    content: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )

    session: Mapped[ChatSession] = relationship(back_populates="messages")


# ---------------------------------------------------------------------------
# Engine / session factory
# ---------------------------------------------------------------------------
# check_same_thread=False lets FastAPI's threadpool reuse connections safely.
# The 30s busy timeout stops a concurrent writer (dashboard + phone + browser
# extension all share jarvis.db) from raising "database is locked".
_IS_SQLITE = DATABASE_URL.startswith("sqlite")
engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False, "timeout": 30} if _IS_SQLITE else {},
    future=True,
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def init_db() -> None:
    """Create tables if they do not exist yet and enable durable SQLite mode."""
    Base.metadata.create_all(bind=engine)
    if _IS_SQLITE:
        # WAL lets other clients keep reading while a chat turn is being
        # written, and FULL synchronous guarantees a committed session /
        # message survives a crash or a server restart.
        with engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            conn.exec_driver_sql("PRAGMA synchronous=FULL")
        _ensure_columns()


def _ensure_columns() -> None:
    """Non-destructive migration for databases created before user accounts.

    ``create_all`` never ALTERs an existing table, so a jarvis.db built by an
    older JARVIS has no ``chat_sessions.user_id`` column. Adding it here keeps
    every existing chat/row intact (the column is simply NULL = anonymous).
    """
    with engine.begin() as conn:
        columns = {
            row[1] for row in conn.exec_driver_sql("PRAGMA table_info(chat_sessions)")
        }
        if "user_id" not in columns:
            conn.exec_driver_sql(
                "ALTER TABLE chat_sessions ADD COLUMN user_id VARCHAR(32)"
            )
            conn.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS ix_chat_sessions_user_id "
                "ON chat_sessions (user_id)"
            )


def _owns(session: ChatSession, user_id: Optional[str]) -> bool:
    """True when *session* belongs to *user_id* (both NULL means anonymous)."""
    return session.user_id == user_id


# ---------------------------------------------------------------------------
# Data-access helpers
# ---------------------------------------------------------------------------
def get_history(session_id: str, limit: int = 10) -> List[Dict[str, str]]:
    """Return the last *limit* turns for a session, oldest first."""
    with SessionLocal() as db:
        rows = (
            db.query(ChatMessage)
            .filter(ChatMessage.session_id == session_id)
            .order_by(ChatMessage.id.desc())
            .limit(limit)
            .all()
        )
    rows.reverse()
    return [{"role": r.role, "content": r.content} for r in rows]


def session_belongs_to(session_id: str, user_id: Optional[str]) -> bool:
    """Whether *session_id* exists and is owned by *user_id* (NULL = anonymous)."""
    with SessionLocal() as db:
        session = db.get(ChatSession, session_id)
        return session is not None and _owns(session, user_id)


def session_exists(session_id: str) -> bool:
    """Whether a session row already exists (regardless of owner)."""
    with SessionLocal() as db:
        return db.get(ChatSession, session_id) is not None


def record_turn(
    session_id: str,
    user_message: str,
    assistant_message: str,
    user_id: Optional[str] = None,
) -> str:
    """Persist the session (if new) and both turns of an exchange."""
    with SessionLocal() as db:
        session = db.get(ChatSession, session_id)
        if session is None:
            session = ChatSession(
                id=session_id, title=user_message[:80], user_id=user_id
            )
            db.add(session)
        else:
            session.updated_at = datetime.now(timezone.utc)

        db.add(ChatMessage(session_id=session_id, role="user", content=user_message))
        db.add(ChatMessage(session_id=session_id, role="assistant", content=assistant_message))
        db.commit()
    return session_id


def new_session_id() -> str:
    """Generate a fresh session id."""
    return uuid.uuid4().hex


def list_sessions(limit: int = 50, user_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """List recent sessions with a message count, newest first.

    Scope is the caller: a logged-in *user_id* sees only their own chats, while
    an anonymous caller (``user_id=None``) sees only the anonymous ones.
    """
    with SessionLocal() as db:
        query = db.query(
            ChatSession, func.count(ChatMessage.id).label("message_count")
        ).outerjoin(ChatMessage, ChatMessage.session_id == ChatSession.id)
        query = (
            query.filter(ChatSession.user_id.is_(None))
            if user_id is None
            else query.filter(ChatSession.user_id == user_id)
        )
        rows = (
            query.group_by(ChatSession.id)
            .order_by(ChatSession.updated_at.desc())
            .limit(limit)
            .all()
        )
    return [
        {
            "session_id": s.id,
            "title": s.title,
            "created_at": s.created_at.isoformat(),
            "updated_at": s.updated_at.isoformat(),
            "message_count": count,
        }
        for s, count in rows
    ]


def get_messages(session_id: str, user_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Return the full ordered transcript for a session the caller owns."""
    with SessionLocal() as db:
        session = db.get(ChatSession, session_id)
        if session is None or not _owns(session, user_id):
            return []
        rows = (
            db.query(ChatMessage)
            .filter(ChatMessage.session_id == session_id)
            .order_by(ChatMessage.id.asc())
            .all()
        )
    return [
        {
            "role": r.role,
            "content": r.content,
            "created_at": r.created_at.isoformat(),
        }
        for r in rows
    ]


def delete_session(session_id: str, user_id: Optional[str] = None) -> bool:
    """Delete a session and its messages. Returns True if it existed and was owned."""
    with SessionLocal() as db:
        session = db.get(ChatSession, session_id)
        if session is None or not _owns(session, user_id):
            return False
        db.delete(session)
        db.commit()
    return True


# ---------------------------------------------------------------------------
# User-account helpers
# ---------------------------------------------------------------------------
def create_user(
    email: str, password_hash: str, name: Optional[str] = None
) -> Dict[str, Any]:
    """Insert a new account. Raises ``ValueError`` if the email already exists."""
    with SessionLocal() as db:
        if db.query(User).filter(User.email == email).first() is not None:
            raise ValueError("An account with this email already exists.")
        user = User(
            id=uuid.uuid4().hex[:32],
            email=email,
            name=name or None,
            password_hash=password_hash,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        return _user_public(user)


def _user_public(user: User) -> Dict[str, Any]:
    """Serialise a user without the password hash."""
    return {
        "id": user.id,
        "email": user.email,
        "name": user.name,
        "settings": user.settings_json,
        "created_at": user.created_at.isoformat() if user.created_at else None,
    }


def get_user_by_email(email: str) -> Optional[Dict[str, Any]]:
    """Return the full user row (including password_hash) for login checks."""
    with SessionLocal() as db:
        user = db.query(User).filter(User.email == email).first()
        if user is None:
            return None
        return {
            "id": user.id,
            "email": user.email,
            "name": user.name,
            "password_hash": user.password_hash,
            "settings": user.settings_json,
        }


def get_user_by_id(user_id: str) -> Optional[Dict[str, Any]]:
    """Return a public user record by id."""
    with SessionLocal() as db:
        user = db.get(User, user_id)
        return _user_public(user) if user is not None else None


def update_user_settings(user_id: str, settings_json: str) -> Optional[Dict[str, Any]]:
    """Persist the account-scoped settings blob. Returns the public user."""
    with SessionLocal() as db:
        user = db.get(User, user_id)
        if user is None:
            return None
        user.settings_json = settings_json
        db.commit()
        db.refresh(user)
        return _user_public(user)
