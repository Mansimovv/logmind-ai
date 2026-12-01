"""ASGI entry point for platforms that import an `app` object (Vercel)."""

from app.main import create_app

app = create_app()
