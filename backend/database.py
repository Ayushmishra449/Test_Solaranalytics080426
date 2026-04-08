"""
backend/database.py
====================
SQLAlchemy engine + session factory.
All routers import `get_db` to obtain a session.

PostgreSQL only: set DATABASE_URL in backend/.env (loaded from main.py before import).
Install: pip install psycopg2-binary
"""

import os
from sqlalchemy import create_engine, event
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
if not DATABASE_URL:
    raise RuntimeError(
        "DATABASE_URL is not set. Add to backend/.env, e.g.\n"
        "  DATABASE_URL=postgresql://solar:solar@localhost:5432/solar\n"
        "PostgreSQL is required; SQLite is no longer supported as the app database."
    )
if not (DATABASE_URL.startswith("postgresql") or DATABASE_URL.startswith("postgres://")):
    raise RuntimeError(
        f"DATABASE_URL must be a PostgreSQL URL (postgresql://...). Got: {DATABASE_URL[:40]}..."
    )

engine = create_engine(
    DATABASE_URL,
    echo=os.environ.get("SQL_ECHO", "").lower() in ("1", "true"),
    pool_pre_ping=True,
    pool_size=10,
    max_overflow=20,
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db():
    """FastAPI dependency — yields a DB session and closes it after the request."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
