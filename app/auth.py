"""HTTP Basic Auth for admin routes.

Single shared password from ADMIN_PASSWORD. Any username is accepted. No CSRF —
personal tool, no cross-origin posts expected. Browsers cache the credentials
for the session so the prompt only appears once per browser run.
"""
from __future__ import annotations

import hmac
import os
from functools import wraps

from flask import Response, request


def _password_ok(supplied: str | None) -> bool:
    expected = os.environ.get("ADMIN_PASSWORD")
    if not expected or not supplied:
        return False
    return hmac.compare_digest(supplied, expected)


def require_admin(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        auth = request.authorization
        if not auth or not _password_ok(auth.password):
            return Response(
                "Auth required.", 401,
                {"WWW-Authenticate": 'Basic realm="nrl-tipping admin"'},
            )
        return view(*args, **kwargs)
    return wrapped
