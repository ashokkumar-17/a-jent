"""WSGI entry point for production servers such as Gunicorn."""

from dashboard.app import app

__all__ = ["app"]
