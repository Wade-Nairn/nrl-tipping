import os

# `app/__init__.py` fails loud without SECRET_KEY (by design, for production).
# Provide one before any test imports the app package.
os.environ.setdefault("SECRET_KEY", "test-only-secret")
