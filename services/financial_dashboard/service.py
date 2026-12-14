"""Read-only loader over the existing dynamic dataset store + request handlers.

Only reads `datasets` / `dataset_rows`. Manual mapping confirmations are stored in
its own table `fin_dashboard_overrides` (created on demand) - existing tables are
never altered.
"""
from __future__ import annotations
from pathlib import Path

import json
import sqlite3
import threading
from typing import Any

from .engine import FinancialModel

_LOCK = threading.Lock()
_CACHE: dict[str, Any] = {"sig": None, "model": None}


def _conn() -> sqlite3.Connection:
    from database.dynamic_data_db import get_connection  # existing helper, reused
    return get_connection()


def _ensure_override_table(c: sqlite3.Connection) -> None:
    c.execute("""CREATE TABLE IF NOT EXISTS fin_dashboard_overrides (
        dataset_id INTEGER PRIMARY KEY, config_json TEXT NOT NULL, updated_at TEXT)""")
    # Sales bill brand tag (e.g. 'pansari') -> supplier ledger identity key. Own table; nothing existing is altered.
    c.execute("""CREATE TABLE IF NOT EXISTS fin_suffix_map (
        brand_key TEXT PRIMARY KEY, supplier_key TEXT NOT NULL, updated_at TEXT)""")
    c.commit()


def split_name(original_filename: str) -> tuple[str, str]:
    """Upload service stores Excel sheets as '<file> — <sheet>'."""
    for sep in (" — ", " - "):
        if sep in original_filename:
            f, s = original_filename.rsplit(sep, 1)
            return f, s
    return original_filename, "Sheet1"


def load_sources() -> tuple[list[dict[str, Any]], dict[int, dict[str, Any]], str]:
    c = _conn()
    try:
        _ensure_override_table(c)
        ds = c.execute("""SELECT id, original_filename, row_count, uploaded_at, columns_json, status,
                                 workbook_id, stored_filename, file_path
                          FROM datasets WHERE COALESCE(status,'SUCCESS')='SUCCESS' ORDER BY id""").fetchall()
        sources, sig = [], []
        for d in ds:
            cols = json.loads(d["columns_json"] or "[]")
            if cols and isinstance(cols[0], dict):
                cols = [x.get("name") or x.get("column") for x in cols]
            rows = [(r["row_number"], json.loads(r["row_data_json"] or "{}")) for r in c.execute(
                "SELECT row_number, row_data_json FROM dataset_rows WHERE dataset_id=? ORDER BY row_number", (d["id"],))]
            if not cols and rows:
                cols = list(rows[0][1].keys())
            file, sheet = split_name(d["original_filename"])
            sources.append({"dataset_id": d["id"], "workbook_id": d["workbook_id"],
                            "stored_filename": d["stored_filename"], "file_path": d["file_path"],
                            "file": file, "sheet": sheet, "columns": cols, "rows": rows})
            sig.append(f"{d['id']}:{d['row_count']}:{d['uploaded_at']}:{d['workbook_id']}")
        ov = {r["dataset_id"]: json.loads(r["config_json"]) for r in c.execute("SELECT * FROM fin_dashboard_overrides")}
        sig.append(json.dumps(ov, sort_keys=True))
        return sources, ov, "|".join(sig)
    finally:
        c.close()


def _read_suffix_map(c: sqlite3.Connection) -> dict[str, str]:
    return {r["brand_key"]: r["supplier_key"] for r in c.execute("SELECT brand_key, supplier_key FROM fin_suffix_map")}


def _signature() -> str:
    """Cheap change-detector: reads only dataset metadata + overrides, never the rows."""
    c = _conn()
    try:
        _ensure_override_table(c)
        parts = [
            f"{d['id']}:{d['row_count']}:{d['uploaded_at']}:{d['workbook_id']}"
            for d in c.execute(
                "SELECT id, row_count, uploaded_at, workbook_id FROM datasets "
                "WHERE COALESCE(status,'SUCCESS')='SUCCESS' ORDER BY id")
        ]
        ov = {r["dataset_id"]: json.loads(r["config_json"])
              for r in c.execute("SELECT dataset_id, config_json FROM fin_dashboard_overrides")}
        parts.append(json.dumps(ov, sort_keys=True))
        parts.append(json.dumps(_read_suffix_map(c), sort_keys=True))
        return "|".join(parts)
    finally:
        c.close()


import hashlib
import pickle
import tempfile

_DISK_CACHE_DIR = Path(tempfile.gettempdir()) / "elymento_fin_model_cache"


def _disk_cache_path(sig: str) -> Path:
    digest = hashlib.sha256(sig.encode("utf-8")).hexdigest()[:24]
    return _DISK_CACHE_DIR / f"model_{digest}.pkl"


def _load_disk_model(sig: str) -> FinancialModel | None:
    path = _disk_cache_path(sig)
    if not path.exists():
        return None
    try:
        with path.open("rb") as fh:
            payload = pickle.load(fh)
        if isinstance(payload, dict) and payload.get("sig") == sig and payload.get("model") is not None:
            return payload["model"]
    except Exception:
        return None
    return None


def _save_disk_model(sig: str, model: FinancialModel) -> None:
    try:
        _DISK_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        target = _disk_cache_path(sig)
        for old_file in _DISK_CACHE_DIR.glob("*.pkl"):
            if old_file != target:
                try:
                    old_file.unlink()
                except Exception:
                    pass
        tmp_path = target.with_suffix(".tmp")
        with tmp_path.open("wb") as fh:
            pickle.dump({"sig": sig, "model": model}, fh, protocol=pickle.HIGHEST_PROTOCOL)
        tmp_path.replace(target)
    except Exception:
        pass


_MAX_FILTER_ENTRIES = 16


def _put_bounded(store: dict[str, Any], key: str, value: Any) -> None:
    if key in store:
        store.pop(key, None)
    elif len(store) >= _MAX_FILTER_ENTRIES:
        oldest_key = next(iter(store))
        store.pop(oldest_key, None)
    store[key] = value


def get_model(force: bool = False) -> FinancialModel:
    sig = _signature()
    cached = _CACHE["model"]
    if not force and cached is not None and _CACHE["sig"] == sig:
        return cached                      # fast path: no rows are read
    with _LOCK:
        if not force and _CACHE["model"] is not None and _CACHE["sig"] == sig:
            return _CACHE["model"]         # another request already rebuilt it
        sources, ov, _ = load_sources()
        c = _conn()
        try:
            _ensure_override_table(c)
            suffix_map = _read_suffix_map(c)
        finally:
            c.close()
        disk_model = _load_disk_model(sig)
        if disk_model is not None:
            _CACHE["model"] = disk_model
            _CACHE["sig"] = sig
            return disk_model
        built_model = FinancialModel(sources, ov, suffix_map)
        _save_disk_model(sig, built_model)
        _CACHE["model"] = built_model
        _CACHE["sig"] = sig
        return built_model


def save_override(dataset_id: int, report_type: str | None, roles: dict[str, str] | None) -> dict[str, Any]:
    from datetime import datetime
    cfg = {"report_type": report_type or None, "roles": roles or {}}
    c = _conn()
    try:
        _ensure_override_table(c)
        c.execute("INSERT OR REPLACE INTO fin_dashboard_overrides VALUES (?,?,?)",
                  (dataset_id, json.dumps(cfg), datetime.now().isoformat(timespec="seconds")))
        c.commit()
    finally:
        c.close()
    return cfg


def clear_override(dataset_id: int) -> None:
    c = _conn()
    try:
        _ensure_override_table(c)
        c.execute("DELETE FROM fin_dashboard_overrides WHERE dataset_id=?", (dataset_id,))
        c.commit()
    finally:
        c.close()


def save_suffix(brand_key: str, supplier_key: str) -> dict[str, str]:
    from datetime import datetime
    c = _conn()
    try:
        _ensure_override_table(c)
        c.execute("INSERT OR REPLACE INTO fin_suffix_map VALUES (?,?,?)",
                  (brand_key, supplier_key, datetime.now().isoformat(timespec="seconds")))
        c.commit()
    finally:
        c.close()
    return {"brand_key": brand_key, "supplier_key": supplier_key}


def clear_suffix(brand_key: str) -> None:
    c = _conn()
    try:
        _ensure_override_table(c)
        c.execute("DELETE FROM fin_suffix_map WHERE brand_key=?", (brand_key,))
        c.commit()
    finally:
        c.close()


def sources_status() -> dict[str, Any]:
    m = get_model()
    ok = [p for p in m.profiles if p["status"] == "ok"]
    return {"datasets": len(m.profiles), "usable": len(ok), "needs_confirmation": len(m.profiles) - len(ok),
            "report_types_found": sorted({p["report_type"] for p in ok if p["report_type"]}),
            "has_data": bool(m.txs)}
def _filter_key(filters: dict[str, Any] | None) -> str:
    return json.dumps(filters or {}, sort_keys=True, default=str)


def _entry_cache_path(kind: str, sig: str, fkey: str) -> Path:
    raw = f"{sig}|{fkey}".encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()[:24]
    return _DISK_CACHE_DIR / f"{kind}_{digest}.pkl"


def _load_disk_entry(kind: str, sig: str, fkey: str) -> Any:
    path = _entry_cache_path(kind, sig, fkey)
    if not path.exists():
        return None
    try:
        with path.open("rb") as fh:
            payload = pickle.load(fh)
        if isinstance(payload, dict) and payload.get("sig") == sig and payload.get("fkey") == fkey:
            return payload.get("data")
    except Exception:
        return None
    return None


def _save_disk_entry(kind: str, sig: str, fkey: str, data: Any) -> None:
    try:
        _DISK_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        target = _entry_cache_path(kind, sig, fkey)
        tmp_path = target.with_suffix(".tmp")
        with tmp_path.open("wb") as fh:
            pickle.dump({"sig": sig, "fkey": fkey, "data": data}, fh, protocol=pickle.HIGHEST_PROTOCOL)
        tmp_path.replace(target)
    except Exception:
        pass


def compute_cached(filters: dict[str, Any] | None = None, force: bool = False) -> dict[str, Any]:
    sig = _signature()
    cache_store = _CACHE.setdefault("compute_by_sig", {})
    if force or _CACHE.get("compute_sig") != sig:
        cache_store = {}
        _CACHE["compute_by_sig"] = cache_store
        _CACHE["compute_sig"] = sig
    fkey = _filter_key(filters)
    if fkey not in cache_store:
        disk_val = None if force else _load_disk_entry("compute", sig, fkey)
        if disk_val is not None:
            _put_bounded(cache_store, fkey, disk_val)
        else:
            m = get_model(force=force)
            val = m.compute(filters or {})
            _save_disk_entry("compute", sig, fkey, val)
            _put_bounded(cache_store, fkey, val)
    return cache_store[fkey]


def list_parties_cached(filters: dict[str, Any] | None = None, force: bool = False) -> list[dict[str, Any]]:
    sig = _signature()
    cache_store = _CACHE.setdefault("parties_by_sig", {})
    if force or _CACHE.get("parties_sig") != sig:
        cache_store = {}
        _CACHE["parties_by_sig"] = cache_store
        _CACHE["parties_sig"] = sig
    fkey = _filter_key(filters)
    if fkey not in cache_store:
        disk_val = None if force else _load_disk_entry("parties", sig, fkey)
        if disk_val is not None:
            _put_bounded(cache_store, fkey, disk_val)
        else:
            m = get_model(force=force)
            val = m.list_parties(filters or {})
            _save_disk_entry("parties", sig, fkey, val)
            _put_bounded(cache_store, fkey, val)
    return cache_store[fkey]
