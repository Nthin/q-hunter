from app.db.base import Base, engine
from app.db.models import EventInstance


def init_db() -> None:
    _ = EventInstance
    Base.metadata.create_all(bind=engine)


if __name__ == "__main__":
    init_db()
