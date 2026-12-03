from __future__ import annotations

import json
import math
import sqlite3
import time
from pathlib import Path

from settings import APP_DIR


STEAM_DB_PATH = APP_DIR / "steam_history.db"


def is_historical_low(quote: dict) -> bool:
    current, lowest = quote.get("current"), quote.get("lowest")
    return current is not None and lowest is not None and current <= lowest


class SteamPriceStore:
    """Keep price snapshots and request timestamps separate from video history."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or STEAM_DB_PATH
        self._conn = sqlite3.connect(self.path, timeout=10)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS steam_state (key TEXT PRIMARY KEY, value REAL NOT NULL)"
        )
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS steam_quotes (
                game_ref TEXT PRIMARY KEY,
                quote TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                last_sent_fingerprint TEXT
            )"""
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def record_request(self, requested_at: float | None = None) -> None:
        # Called both before a request and in its finally block, including failures.
        with self._conn:
            self._conn.execute(
                """INSERT INTO steam_state(key, value) VALUES ('last_request_at', ?)
                   ON CONFLICT(key) DO UPDATE SET value = MAX(value, excluded.value)""",
                (time.time() if requested_at is None else requested_at,),
            )

    def get_quote(self, game_ref: str) -> dict | None:
        row = self._conn.execute(
            "SELECT quote FROM steam_quotes WHERE game_ref = ?", (game_ref,)
        ).fetchone()
        return json.loads(row[0]) if row else None

    def save_quote(self, game_ref: str, quote: dict) -> None:
        previous = self.get_quote(game_ref) or {}
        cycle = previous.get("_low_price_cycle", 0)
        # A confirmed rise ends the previous low-price offer. Notify if it later
        # reaches that price again, without marking an unsent higher quote sent.
        if is_historical_low(quote) and previous.get("lowest") is not None and previous.get("current") is not None and not is_historical_low(previous):
            cycle += 1
        quote = {**quote, "_low_price_cycle": cycle}
        fingerprint = json.dumps(
            [quote.get(key) for key in ("appid", "regular", "current", "currency", "lowest")] + ([cycle] if cycle else []),
            ensure_ascii=False,
        )
        with self._conn:
            self._conn.execute(
                """INSERT INTO steam_quotes(game_ref, quote, fingerprint)
                   VALUES (?, ?, ?) ON CONFLICT(game_ref) DO UPDATE SET
                   quote = excluded.quote, fingerprint = excluded.fingerprint""",
                (game_ref, json.dumps(quote, ensure_ascii=False), fingerprint),
            )

    def pending_quotes(self, game_refs: set[str]) -> list[tuple[str, dict]]:
        rows = self._conn.execute(
            """SELECT game_ref, quote FROM steam_quotes
               WHERE last_sent_fingerprint IS NULL OR fingerprint != last_sent_fingerprint"""
        ).fetchall()
        pending = [(ref, json.loads(raw)) for ref, raw in rows if ref in game_refs]
        return [(ref, quote) for ref, quote in pending if is_historical_low(quote)]

    def mark_sent(self, game_ref: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE steam_quotes SET last_sent_fingerprint = fingerprint WHERE game_ref = ?",
                (game_ref,),
            )

    @staticmethod
    def pending_count(game_refs: set[str], path: Path | None = None) -> int:
        path = path or STEAM_DB_PATH
        if not game_refs or not path.exists():
            return 0
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
        try:
            rows = conn.execute(
                """SELECT game_ref, quote FROM steam_quotes WHERE last_sent_fingerprint IS NULL
                   OR fingerprint != last_sent_fingerprint"""
            )
            return sum(ref in game_refs and is_historical_low(json.loads(raw)) for ref, raw in rows)
        finally:
            conn.close()

    @staticmethod
    def read_snapshot(path: Path | None = None) -> tuple[dict[str, dict], float]:
        """UI reads existing data without creating or migrating a database."""
        path = path or STEAM_DB_PATH
        if not path.exists():
            return {}, 0.0
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
        try:
            quotes = {
                ref: json.loads(raw)
                for ref, raw in conn.execute("SELECT game_ref, quote FROM steam_quotes")
            }
            row = conn.execute(
                "SELECT value FROM steam_state WHERE key = 'last_request_at'"
            ).fetchone()
            last_request = float(row[0]) if row else 0.0
            if not math.isfinite(last_request) or last_request < 0:
                raise ValueError("Steam 抓取时间记录异常。")
            return quotes, last_request
        finally:
            conn.close()
