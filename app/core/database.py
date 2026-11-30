from collections.abc import AsyncGenerator

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.core.config import settings


class Base(DeclarativeBase):
    pass


CONNECT_TIMEOUT_SECONDS = 5


class DatabaseUnavailable(RuntimeError):
    """The driver could not open a connection to PostgreSQL."""


engine = create_async_engine(
    settings.database_url, pool_pre_ping=True,
    connect_args={"timeout": CONNECT_TIMEOUT_SECONDS}, pool_timeout=CONNECT_TIMEOUT_SECONDS,
)


@event.listens_for(engine.sync_engine, "do_connect", retval=True)
def connect(dialect, _record, args, kwargs):
    try:
        return dialect.connect(*args, **kwargs)
    except OSError as error:
        raise DatabaseUnavailable(type(error).__name__) from error


session_factory = async_sessionmaker(engine, expire_on_commit=False)


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    async with session_factory() as session:
        yield session
