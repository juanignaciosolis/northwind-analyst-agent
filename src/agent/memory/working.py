from __future__ import annotations

from datetime import datetime
from typing import Any
import uuid

import pandas as pd


class InMemoryDataStore:
    """Working Memory efímera que almacena DataFrames por sesión (`session_id -> dataset_id`) (C10)."""

    def __init__(self) -> None:
        self._storage: dict[str, dict[str, dict[str, Any]]] = {}

    def add(self, df: pd.DataFrame, session_id: str, query: str = "") -> str:
        """Registra un DataFrame dentro de la sesión y devuelve su `dataset_id` único."""
        if session_id not in self._storage:
            self._storage[session_id] = {}

        dataset_id = f"ds_{uuid.uuid4().hex[:8]}"
        self._storage[session_id][dataset_id] = {
            "df": df,
            "query": query,
            "rows": len(df),
            "columns": list(df.columns),
            "created_at": datetime.now().isoformat(),
        }
        return dataset_id

    def get(
        self,
        session_id: str,
        dataset_id: str | None = None,
    ) -> pd.DataFrame | None:
        """Recupera un DataFrame por `dataset_id`, o el último generado en esa sesión."""
        session_data = self._storage.get(session_id)
        if not session_data:
            return None

        if dataset_id is None:
            # Devuelve el dataset más reciente de la sesión actual
            return next(reversed(session_data.values()))["df"]

        entry = session_data.get(dataset_id)
        return entry["df"] if entry else None

    def list_ids(self, session_id: str | None = None) -> list[str]:
        """Lista los `dataset_id` disponibles en una sesión o en todo el store."""
        if session_id is not None:
            return list(self._storage.get(session_id, {}).keys())
        return [
            ds_id
            for datasets in self._storage.values()
            for ds_id in datasets.keys()
        ]