from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.core.config import PROJECT_ROOT, settings


def _build_engine():
    database_url = settings.database_url
    if database_url.startswith("sqlite"):
        (PROJECT_ROOT / "data").mkdir(parents=True, exist_ok=True)
        return create_engine(
            database_url,
            connect_args={"check_same_thread": False},
        )

    return create_engine(database_url)


engine = _build_engine()


class Base(DeclarativeBase):
    pass


SessionLocal = sessionmaker(bind=engine)
