from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.db_config import get_effective_database_url

database_url = get_effective_database_url()
connect_args = {}
engine_options = {"pool_pre_ping": True}
if database_url.startswith("sqlite"):
    connect_args["check_same_thread"] = False
else:
    # PostgreSQL / MySQL 都会回收空闲连接：MySQL 8 默认 wait_timeout 为 8 小时，
    # 回收前主动重建连接池中的连接，配合 pool_pre_ping 避免空闲断连报错。
    engine_options["pool_recycle"] = 1800

engine = create_engine(
    database_url,
    connect_args=connect_args,
    future=True,
    **engine_options,
)
SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
