from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.core.config import settings


def _build_engine():
    database_url = settings.resolved_database_url
    engine_kwargs = {
        "echo": settings.database_echo,
        "pool_pre_ping": True,
        "pool_size": settings.database_pool_size,
        "max_overflow": settings.database_max_overflow,
        "pool_timeout": settings.database_pool_timeout,
        "pool_recycle": settings.database_pool_recycle,
        "connect_args": {
            "connect_timeout": settings.database_connect_timeout,
        },
    }
    return create_engine(database_url, **engine_kwargs)


engine = _build_engine()


class Base(DeclarativeBase):
    pass


SessionLocal = sessionmaker(bind=engine)


def get_db_session() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    """建表（仅新系统表，不干扰旧表）。"""
    # 导入模型以触发 mapper 注册
    import app.db.models  # noqa: F401
    Base.metadata.create_all(bind=engine)
