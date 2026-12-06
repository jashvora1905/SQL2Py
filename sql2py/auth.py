"""Minimal, dependency-free user accounts and sessions for the web workbench.

Passwords are hashed with PBKDF2-HMAC-SHA256 (stdlib `hashlib`), a random salt
per user, 200k iterations. Nothing here talks to a database - two small JSON
files (users.json, sessions.json) next to the saved per-user data.
"""
import json
import os
import re
import secrets
import time
from hashlib import pbkdf2_hmac

PBKDF2_ITERATIONS = 200_000
SESSION_COOKIE = "sql2py_sid"
SESSION_MAX_AGE = 60 * 60 * 24 * 30  # 30 days
USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{2,31}$")


class AuthError(Exception):
    """User-facing auth problem (bad username, wrong password, ...)."""


def _hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), PBKDF2_ITERATIONS)
    return salt, digest.hex()


def _load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return default


def _save_json(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


class Users:
    """Accounts + sessions, backed by two JSON files under `root`."""

    def __init__(self, root):
        self.root = root
        self.users_path = os.path.join(root, "users.json")
        self.sessions_path = os.path.join(root, "sessions.json")
        self.users = _load_json(self.users_path, {})       # username(lower) -> {name, salt, hash, created}
        self.sessions = _load_json(self.sessions_path, {})  # token -> {user, created}

    # ------------------------------------------------------------ accounts
    def _save_users(self):
        _save_json(self.users_path, self.users)

    def _save_sessions(self):
        _save_json(self.sessions_path, self.sessions)

    def register(self, username, password):
        username = (username or "").strip()
        if not USERNAME_RE.match(username):
            raise AuthError("Username must be 3-32 characters, start with a letter, and use only letters, digits and underscore.")
        if not password or len(password) < 6:
            raise AuthError("Password must be at least 6 characters.")
        key = username.lower()
        if key in self.users:
            raise AuthError("That username is already taken.")
        salt, digest = _hash_password(password)
        self.users[key] = {"name": username, "salt": salt, "hash": digest, "created": time.time()}
        self._save_users()
        return username

    def verify(self, username, password):
        key = (username or "").strip().lower()
        row = self.users.get(key)
        if not row:
            raise AuthError("Unknown username or wrong password.")
        _, digest = _hash_password(password, row["salt"])
        if not secrets.compare_digest(digest, row["hash"]):
            raise AuthError("Unknown username or wrong password.")
        return row["name"]

    # ------------------------------------------------------------ sessions
    def create_session(self, username):
        token = secrets.token_urlsafe(32)
        self.sessions[token] = {"user": username, "created": time.time()}
        self._save_sessions()
        return token

    def user_for_session(self, token):
        row = self.sessions.get(token)
        if not row:
            return None
        if time.time() - row["created"] > SESSION_MAX_AGE:
            del self.sessions[token]
            self._save_sessions()
            return None
        return row["user"]

    def end_session(self, token):
        if token in self.sessions:
            del self.sessions[token]
            self._save_sessions()

    @staticmethod
    def safe_dirname(username):
        """Username -> filesystem-safe folder name for that user's saved databases."""
        return re.sub(r"[^A-Za-z0-9_]", "_", username.lower())
