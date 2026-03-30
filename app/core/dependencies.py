from collections.abc import Generator

from sqlalchemy.orm import Session

from app.db.engine import SessionLocal


def get_db() -> Generator[Session, None, None]:
    """FastAPI 依赖：提供数据库 Session，请求结束后自动关闭。"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
