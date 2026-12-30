from __future__ import annotations

import json
import logging
import sqlite3
import threading
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from src.config_loader import PROJECT_ROOT
from src.points_tracker import CardPointsSnapshot, _extract_points_from_pdf

logger = logging.getLogger("cardlens_cache")

_WARM_LOCK = threading.Lock()
_WARM_RUNNING_DBS: set[str] = set()


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def ensure_cache_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS pdf_points_cache (
            pdf_path TEXT PRIMARY KEY,
            folder_name TEXT NOT NULL,
            file_mtime REAL NOT NULL,
            card_name TEXT NOT NULL,
            statement_month TEXT NOT NULL,
            reward_type TEXT NOT NULL,
            opening REAL DEFAULT 0,
            earned REAL DEFAULT 0,
            redeemed REAL DEFAULT 0,
            closing REAL DEFAULT 0,
            value_per_pt REAL DEFAULT 0,
            expiry TEXT DEFAULT '',
            best_action TEXT DEFAULT '',
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS analytics_cache (
            cache_key TEXT PRIMARY KEY,
            data_version TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            computed_at TEXT NOT NULL
        )
        """
    )
    conn.commit()


def compute_data_version(db_path: Path) -> str:
    """Fast fingerprint of DB transactions + card_statement PDFs for automatic cache invalidation."""
    tx_sig = "0:0"
    if db_path.exists():
        conn = _connect(db_path)
        try:
            row = conn.execute(
                "SELECT COUNT(*), COALESCE(MAX(id), 0) FROM transactions WHERE status='ACTIVE'"
            ).fetchone()
            if row:
                tx_sig = f"{row[0]}:{row[1]}"
        except sqlite3.OperationalError:
            pass
        finally:
            conn.close()

    stmt_root = PROJECT_ROOT / "card_statement"
    pdf_cnt = 0
    max_mt = 0.0
    if stmt_root.exists():
        for p in stmt_root.glob("*/*.pdf"):
            pdf_cnt += 1
            mt = p.stat().st_mtime
            if mt > max_mt:
                max_mt = mt
    pol_path = PROJECT_ROOT / "config" / "card_policies.yaml"
    pol_mt = int(pol_path.stat().st_mtime) if pol_path.exists() else 0
    return f"tx={tx_sig}|pdf={pdf_cnt}:{int(max_mt)}|pol={pol_mt}"


def get_or_extract_pdf_points(
    db_path: Path, folder_name: str, pdf_path: Path, force_refresh: bool = False
) -> CardPointsSnapshot:
    """Return cached CardPointsSnapshot from SQLite if file mtime matches; otherwise parse PDF & persist."""
    path_str = str(pdf_path.resolve())
    mtime = pdf_path.stat().st_mtime

    conn = _connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        ensure_cache_schema(conn)
        if not force_refresh:
            row = conn.execute(
                "SELECT * FROM pdf_points_cache WHERE pdf_path = ? AND ABS(file_mtime - ?) < 0.01",
                (path_str, mtime),
            ).fetchone()
            if row:
                return CardPointsSnapshot(
                    card_name=row["card_name"],
                    statement_month=row["statement_month"],
                    reward_type=row["reward_type"],
                    opening=float(row["opening"]),
                    earned=float(row["earned"]),
                    redeemed=float(row["redeemed"]),
                    closing=float(row["closing"]),
                    value_per_pt=float(row["value_per_pt"]),
                    expiry=row["expiry"],
                    best_action=row["best_action"],
                )

        # Cache miss -> parse PDF once and persist to SQLite
        snap = _extract_points_from_pdf(folder_name, pdf_path)
        conn.execute(
            """
            INSERT OR REPLACE INTO pdf_points_cache (
                pdf_path, folder_name, file_mtime, card_name, statement_month, reward_type,
                opening, earned, redeemed, closing, value_per_pt, expiry, best_action, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                path_str,
                folder_name,
                mtime,
                snap.card_name,
                snap.statement_month,
                snap.reward_type,
                snap.opening,
                snap.earned,
                snap.redeemed,
                snap.closing,
                snap.value_per_pt,
                snap.expiry,
                snap.best_action,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        conn.commit()
        return snap
    finally:
        conn.close()


def get_cached_json(db_path: Path, cache_key: str, data_version: str) -> Optional[dict[str, Any]]:
    if not db_path.exists():
        return None
    conn = _connect(db_path)
    try:
        try:
            row = conn.execute(
                "SELECT payload_json FROM analytics_cache WHERE cache_key = ? AND data_version = ?",
                (cache_key, data_version),
            ).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return None
            logger.warning("Cache read skipped due to SQLite error (%s): %s", cache_key, exc)
            return None
        if row:
            return json.loads(row[0])
        return None
    finally:
        conn.close()


def set_cached_json(db_path: Path, cache_key: str, data_version: str, payload: dict[str, Any]) -> None:
    conn = _connect(db_path)
    try:
        try:
            ensure_cache_schema(conn)
            conn.execute(
                """
                INSERT OR REPLACE INTO analytics_cache (cache_key, data_version, payload_json, computed_at)
                VALUES (?, ?, ?, ?)
                """,
                (cache_key, data_version, json.dumps(payload), datetime.now(timezone.utc).isoformat()),
            )
            conn.commit()
        except sqlite3.OperationalError as exc:
            logger.warning("Cache write skipped due to SQLite lock (%s): %s", cache_key, exc)
    finally:
        conn.close()


def get_or_compute_cached(
    db_path: Path,
    cache_key: str,
    compute_fn: Callable[[], dict[str, Any]],
    force_refresh: bool = False,
) -> dict[str, Any]:
    ver = compute_data_version(db_path)
    if not force_refresh:
        hit = get_cached_json(db_path, cache_key, ver)
        if hit is not None:
            return hit
    result = compute_fn()
    set_cached_json(db_path, cache_key, ver, result)
    return result


def warm_caches_in_background(tasks: list[tuple[str, Callable[[], dict[str, Any]]]], db_path: Path) -> bool:
    """Spawn a background thread per DB path to pre-compute and persist heavy dashboard caches."""
    db_key = str(db_path.resolve())
    with _WARM_LOCK:
        if db_key in _WARM_RUNNING_DBS:
            return False
        _WARM_RUNNING_DBS.add(db_key)

    def _runner() -> None:
        try:
            ver = compute_data_version(db_path)
            for key, fn in tasks:
                try:
                    if get_cached_json(db_path, key, ver) is None:
                        data = fn()
                        set_cached_json(db_path, key, ver, data)
                        logger.info("Warmed SQLite cache: %s", key)
                except Exception as exc:
                    logger.warning("Cache warm failed for %s: %s", key, exc)
        finally:
            with _WARM_LOCK:
                _WARM_RUNNING_DBS.discard(db_key)

    threading.Thread(target=_runner, daemon=True).start()
    return True
