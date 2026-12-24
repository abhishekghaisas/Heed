from fastapi import FastAPI
from starlette.middleware.sessions import SessionMiddleware

from .api import api
from .channels import Channel, build_channels
from .logging_setup import quiet_url_loggers
from .config import Settings, get_settings
from .db import Base, make_engine, make_session_factory
from .ring_client import RingClient
from .routes import router
from .security import TokenCipher


def create_app(settings: Settings | None = None, ring: RingClient | None = None,
               channels: dict[str, Channel] | None = None) -> FastAPI:
    settings = settings or get_settings()
    engine = make_engine(settings.database_url)
    Base.metadata.create_all(engine)  # swap for Alembic before production

    quiet_url_loggers()
    app = FastAPI(title="Heed", docs_url=None, redoc_url=None)
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.session_secret,
        https_only=settings.cookie_secure,
        same_site="lax",
    )
    app.state.settings = settings
    app.state.engine = engine
    app.state.SessionLocal = make_session_factory(engine)
    app.state.cipher = TokenCipher(settings.token_enc_key)
    app.state.ring = ring or RingClient(settings)
    app.state.channels = channels if channels is not None else build_channels(settings)
    app.include_router(router)
    app.include_router(api)
    return app


def app_factory() -> FastAPI:  # uvicorn heed.main:app_factory --factory
    return create_app()