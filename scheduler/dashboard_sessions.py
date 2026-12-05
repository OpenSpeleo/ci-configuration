"""Revocable browser sessions stored on the scheduler state volume."""

import hmac
import secrets
import sqlite3
import time

SESSION_SECONDS = 30 * 24 * 60 * 60


class DashboardSessions:
    def __init__(self, path, credentials):
        self.key = credentials
        self.db = sqlite3.connect(path)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS sessions (id BLOB PRIMARY KEY, expires INTEGER NOT NULL)"
        )

    def identifier(self, token):
        return hmac.digest(self.key, token.encode(), "sha256")

    def valid(self, token):
        if not token:
            return False
        return (
            self.db.execute(
                "SELECT 1 FROM sessions WHERE id=? AND expires>?",
                (self.identifier(token), int(time.time())),
            ).fetchone()
            is not None
        )

    def issue(self, previous):
        now = int(time.time())
        token = secrets.token_urlsafe(32)
        with self.db:
            self.db.execute("DELETE FROM sessions WHERE expires<=?", (now,))
            if previous:
                self.db.execute(
                    "DELETE FROM sessions WHERE id=?", (self.identifier(previous),)
                )
            self.db.execute(
                "INSERT INTO sessions VALUES (?, ?)",
                (self.identifier(token), now + SESSION_SECONDS),
            )
            self.db.execute(
                "DELETE FROM sessions WHERE rowid IN (SELECT rowid FROM sessions ORDER BY expires DESC, rowid DESC LIMIT -1 OFFSET 256)"
            )
        return token

    def revoke(self, token):
        if token:
            with self.db:
                self.db.execute(
                    "DELETE FROM sessions WHERE id=?", (self.identifier(token),)
                )
