from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timezone
import threading
import time
from typing import Any
import uuid

import pandas as pd


class InMemoryDataStore:
    """Working Memory thread-safe con límites LRU/TTL por sesión (`session_id -> dataset_id`).

    Evita condiciones de carrera cuando múltiples hilos de usuario ejecutan
    herramientas en paralelo y acota el consumo de RAM en servidores de larga vida.
    """

    def __init__(
        self,
        *,
        max_datasets_per_session: int = 20,
        max_sessions: int = 100,
        ttl_seconds: float | None = 3600.0,
    ) -> None:
        """Inicializa el almacén con cotas de retención LRU y TTL opcional."""
        self._lock = threading.RLock()
        self._max_datasets_per_session = max(1, int(max_datasets_per_session))
        self._max_sessions = max(1, int(max_sessions))
        self._ttl_seconds = float(ttl_seconds) if ttl_seconds is not None else None
        self._storage: OrderedDict[str, OrderedDict[str, dict[str, Any]]] = OrderedDict()

    def _evict_expired_locked(self, now_mono: float) -> None:
        """Elimina entradas expiradas por TTL (debe llamarse bajo `self._lock`)."""
        if self._ttl_seconds is None:
            return
        empty_sessions: list[str] = []
        for sid, datasets in self._storage.items():
            expired_ids = [
                ds_id
                for ds_id, entry in datasets.items()
                if (now_mono - float(entry["last_accessed_mono"])) > self._ttl_seconds
            ]
            for ds_id in expired_ids:
                datasets.pop(ds_id, None)
            if not datasets:
                empty_sessions.append(sid)
        for sid in empty_sessions:
            self._storage.pop(sid, None)

    def add(self, df: pd.DataFrame, session_id: str, query: str = "") -> str:
        """Registra un DataFrame dentro de la sesión y devuelve su `dataset_id` único."""
        now_mono = time.monotonic()
        with self._lock:
            self._evict_expired_locked(now_mono)

            if session_id not in self._storage:
                while len(self._storage) >= self._max_sessions:
                    self._storage.popitem(last=False)
                self._storage[session_id] = OrderedDict()
            else:
                self._storage.move_to_end(session_id)

            session_datasets = self._storage[session_id]
            while len(session_datasets) >= self._max_datasets_per_session:
                session_datasets.popitem(last=False)

            dataset_id = f"ds_{uuid.uuid4().hex[:8]}"
            session_datasets[dataset_id] = {
                "df": df,
                "query": query,
                "rows": len(df),
                "columns": list(df.columns),
                "created_at": datetime.now(timezone.utc).isoformat(),
                "last_accessed_mono": now_mono,
            }
            return dataset_id

    def get(
        self,
        session_id: str,
        dataset_id: str | None = None,
    ) -> pd.DataFrame | None:
        """Recupera un DataFrame por `dataset_id`, o el más reciente de la sesión."""
        now_mono = time.monotonic()
        with self._lock:
            self._evict_expired_locked(now_mono)
            session_data = self._storage.get(session_id)
            if not session_data:
                return None

            self._storage.move_to_end(session_id)
            if dataset_id is None:
                target_id = next(reversed(session_data))
                entry = session_data[target_id]
            else:
                entry = session_data.get(dataset_id)
                if entry is None:
                    return None
                session_data.move_to_end(dataset_id)

            entry["last_accessed_mono"] = now_mono
            return entry["df"]

    def get_metadata(
        self,
        session_id: str,
        dataset_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Devuelve metadatos del dataset sin incluir el DataFrame completo."""
        now_mono = time.monotonic()
        with self._lock:
            self._evict_expired_locked(now_mono)
            session_data = self._storage.get(session_id)
            if not session_data:
                return None

            target_id = next(reversed(session_data)) if dataset_id is None else dataset_id
            entry = session_data.get(target_id)
            if entry is None:
                return None

            return {
                "dataset_id": target_id,
                "query": entry["query"],
                "rows": entry["rows"],
                "columns": list(entry["columns"]),
                "created_at": entry["created_at"],
            }

    def list_ids(self, session_id: str | None = None) -> list[str]:
        """Lista los `dataset_id` vigentes en una sesión o en todo el store."""
        now_mono = time.monotonic()
        with self._lock:
            self._evict_expired_locked(now_mono)
            if session_id is not None:
                return list(self._storage.get(session_id, {}).keys())
            return [
                ds_id
                for datasets in self._storage.values()
                for ds_id in datasets.keys()
            ]

    def clear_session(self, session_id: str) -> int:
        """Elimina todos los datasets asociados a una sesión y devuelve la cantidad borrada."""
        with self._lock:
            removed = self._storage.pop(session_id, None)
            return len(removed) if removed else 0