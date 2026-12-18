"""Synchronous SQLAlchemy 2 + psycopg 3 database helpers."""

from __future__ import annotations

from collections.abc import Iterator

from fastapi import Request
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings, normalize_sqlalchemy_url


class Base(DeclarativeBase):
    """Base declarative class for all ORM models."""


def create_db_engine(database_url: str) -> Engine:
    """Create a synchronous SQLAlchemy 2 engine backed by psycopg 3."""
    return create_engine(
        normalize_sqlalchemy_url(database_url),
        pool_pre_ping=True,
    )


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Create a session factory bound to the given engine."""
    return sessionmaker(
        bind=engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )


def get_engine(request: Request) -> Engine:
    """FastAPI dependency returning the application's SQLAlchemy engine."""
    return request.app.state.engine


def get_db(request: Request) -> Iterator[Session]:
    """FastAPI dependency yielding a database session per request."""
    session_factory: sessionmaker[Session] = request.app.state.session_factory
    session = session_factory()
    try:
        yield session
    finally:
        session.close()


def check_db_health(engine: Engine) -> bool:
    """Verify PostgreSQL connectivity via SELECT 1."""
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except (SQLAlchemyError, OSError):
        return False


def create_default_engine() -> Engine:
    """Convenience helper for CLI tools/scripts using configured DATABASE_URL."""
    return create_db_engine(get_settings().sqlalchemy_database_url)
