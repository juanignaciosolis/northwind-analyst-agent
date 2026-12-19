from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

import pandas as pd
from psycopg_pool import ConnectionPool

from src.agent.tools.artifact_handlers import DEFAULT_ARTIFACTS_DIR
from src.settings import Settings

_SAFE_SCHEMA_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")

ARTIFACT_TOOL_MAP: dict[str, tuple[str, str]] = {
    "create_plotly_chart_tool": ("plotly_chart", "chart_id"),
    "export_excel_tool": ("excel", "excel_id"),
    "generate_html_report_tool": ("html_report", "report_id"),
}

MEDIA_TYPE_BY_KIND: dict[str, str] = {
    "plotly_chart": "text/html; charset=utf-8",
    "html_report": "text/html; charset=utf-8",
    "excel": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


class ArtifactService:
    """Gestiona persistencia, control de acceso y lectura segura de artefactos."""

    def __init__(
        self,
        pool: ConnectionPool,
        cfg: Settings,
        *,
        schema: str = "agent_app",
    ) -> None:
        if not _SAFE_SCHEMA_RE.fullmatch(schema):
            raise ValueError(f"Nombre de esquema inválido: {schema!r}")
        self.pool = pool
        self.cfg = cfg
        self.schema = schema

    def _allowed_roots(self) -> list[Path]:
        """Devuelve los directorios permitidos para evitar path traversal."""
        roots: list[Path] = [DEFAULT_ARTIFACTS_DIR.resolve()]
        if self.cfg.artifacts_dir is not None:
            roots.append(Path(self.cfg.artifacts_dir).resolve())
        if self.cfg.charts_dir is not None:
            roots.append(Path(self.cfg.charts_dir).resolve())
        return roots

    def _resolve_safe_path(self, raw_path: str) -> Path:
        """Valida que el archivo exista y resida dentro de los directorios autorizados."""
        candidate = Path(raw_path).resolve()
        if not any(candidate.is_relative_to(root) for root in self._allowed_roots()):
            raise PermissionError("Ruta de artefacto fuera de los directorios permitidos.")
        if not candidate.exists() or not candidate.is_file():
            raise FileNotFoundError(f"Archivo de artefacto no encontrado: {candidate.name}")
        return candidate

    def register_from_observations(
            self,
            *,
            session_id: str,
            user_id: str,
            run_id: str,
            trace_id: str | None,
            observations: list[Any],
            assistant_message_id: int | None = None,
        ) -> list[dict[str, Any]]:
            """Persiste en `agent_app.message_artifacts` los entregables exitosos anclados al mensaje."""
            created: list[dict[str, Any]] = []
            for obs in observations:
                ok = getattr(obs, "ok", None)
                metadata = getattr(obs, "metadata", None)
                if ok is None and isinstance(obs, dict):
                    ok = obs.get("ok")
                    metadata = obs.get("metadata")
                if not ok or not isinstance(metadata, dict):
                    continue

                tool_name = str(metadata.get("name") or metadata.get("tool") or "")
                spec = ARTIFACT_TOOL_MAP.get(tool_name)
                if spec is None:
                    continue

                kind, id_key = spec
                artifact_id = str(metadata.get(id_key) or "").strip()
                file_path = str(metadata.get("file_path") or "").strip()
                if not artifact_id or not file_path:
                    continue

                title = str(metadata.get("title") or Path(file_path).stem)
                extra_meta: dict[str, Any] = {
                    k: metadata[k]
                    for k in ("dataset_id", "has_filter", "rows_exported", "blocks_count")
                    if k in metadata
                }
                if assistant_message_id is not None:
                    extra_meta["assistant_message_id"] = int(assistant_message_id)

                created.append(
                    self.register(
                        artifact_id=artifact_id,
                        session_id=session_id,
                        user_id=user_id,
                        run_id=run_id,
                        trace_id=trace_id,
                        kind=kind,
                        title=title,
                        file_path=file_path,
                        metadata=extra_meta,
                    )
                )
            return created

    def register(
        self,
        *,
        artifact_id: str,
        session_id: str,
        user_id: str,
        run_id: str,
        trace_id: str | None,
        kind: str,
        title: str,
        file_path: str,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Inserta de forma idempotente un artefacto en `agent_app.message_artifacts`."""
        meta_json = json.dumps(metadata or {}, ensure_ascii=False, default=str)
        with self.pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        INSERT INTO {self.schema}.message_artifacts (
                            artifact_id,
                            session_id,
                            user_id,
                            run_id,
                            trace_id,
                            kind,
                            title,
                            file_path,
                            metadata_json
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                        ON CONFLICT (artifact_id) DO NOTHING;
                        """,
                        (
                            artifact_id,
                            session_id,
                            user_id,
                            run_id,
                            trace_id,
                            kind,
                            title,
                            file_path,
                            meta_json,
                        ),
                    )
                    cur.execute(
                        f"""
                        SELECT
                            artifact_id,
                            session_id,
                            run_id,
                            trace_id,
                            kind,
                            title,
                            file_path,
                            metadata_json,
                            created_at
                        FROM {self.schema}.message_artifacts
                        WHERE artifact_id = %s;
                        """,
                        (artifact_id,),
                    )
                    row = cur.fetchone()
        return self._row_to_summary(row)

    def _row_to_summary(self, row: tuple[Any, ...]) -> dict[str, Any]:
        raw_meta = row[7]
        meta = json.loads(raw_meta) if isinstance(raw_meta, str) else dict(raw_meta or {})
        file_path = str(row[6])
        return {
            "artifact_id": str(row[0]),
            "session_id": str(row[1]),
            "run_id": str(row[2]),
            "trace_id": str(row[3]) if row[3] is not None else None,
            "kind": str(row[4]),
            "title": str(row[5]),
            "file_name": Path(file_path).name,
            "metadata": meta,
            "created_at": row[8],
        }

    def list_by_session(
        self,
        session_id: str,
        *,
        user_id: str,
        is_admin: bool = False,
    ) -> list[dict[str, Any]]:
        """Lista los artefactos asociados a un hilo respetando aislamiento por usuario."""
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                if is_admin:
                    cur.execute(
                        f"""
                        SELECT
                            artifact_id, session_id, run_id, trace_id, kind,
                            title, file_path, metadata_json, created_at
                        FROM {self.schema}.message_artifacts
                        WHERE session_id = %s
                        ORDER BY created_at ASC;
                        """,
                        (session_id,),
                    )
                else:
                    cur.execute(
                        f"""
                        SELECT
                            artifact_id, session_id, run_id, trace_id, kind,
                            title, file_path, metadata_json, created_at
                        FROM {self.schema}.message_artifacts
                        WHERE session_id = %s
                          AND user_id = %s
                        ORDER BY created_at ASC;
                        """,
                        (session_id, user_id),
                    )
                rows = cur.fetchall()
        return [self._row_to_summary(row) for row in rows]

    def get_authorized_record(
        self,
        artifact_id: str,
        *,
        user_id: str,
        is_admin: bool = False,
    ) -> tuple[dict[str, Any], Path]:
        """Recupera la metadata y la ruta validada en disco verificando propiedad."""
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT
                        artifact_id, session_id, run_id, trace_id, kind,
                        title, file_path, metadata_json, created_at, user_id
                    FROM {self.schema}.message_artifacts
                    WHERE artifact_id = %s
                    LIMIT 1;
                    """,
                    (artifact_id,),
                )
                row = cur.fetchone()
        if row is None:
            raise LookupError(f"Artefacto inexistente: {artifact_id}")

        owner_id = str(row[9])
        if not is_admin and owner_id != user_id:
            raise PermissionError("No tenés permiso para acceder a este artefacto.")

        summary = self._row_to_summary(row[:9])
        safe_path = self._resolve_safe_path(str(row[6]))
        return summary, safe_path

    def load_content(
        self,
        artifact_id: str,
        *,
        user_id: str,
        is_admin: bool = False,
        preview_rows: int = 50,
    ) -> dict[str, Any]:
        """Devuelve el contenido listo para renderizar embebido en Streamlit."""
        summary, safe_path = self.get_authorized_record(
            artifact_id,
            user_id=user_id,
            is_admin=is_admin,
        )
        kind = summary["kind"]

        if kind in {"plotly_chart", "html_report"}:
            return {
                "artifact": summary,
                "html_content": safe_path.read_text(encoding="utf-8"),
                "excel_preview": None,
            }

        excel_file = pd.ExcelFile(safe_path, engine="openpyxl")
        sheet_names = list(excel_file.sheet_names)
        selected_sheet = sheet_names[0] if sheet_names else ""
        df = excel_file.parse(sheet_name=selected_sheet) if selected_sheet else pd.DataFrame()
        total_rows = len(df)
        sliced = df.head(max(1, int(preview_rows)))
        clean_df = sliced.astype(object).where(pd.notnull(sliced), None)

        return {
            "artifact": summary,
            "html_content": None,
            "excel_preview": {
                "sheet_names": sheet_names,
                "selected_sheet": selected_sheet,
                "columns": [str(c) for c in clean_df.columns],
                "rows": clean_df.to_dict(orient="records"),
                "total_rows": total_rows,
                "truncated": total_rows > len(sliced),
            },
        }

    def get_download_info(
        self,
        artifact_id: str,
        *,
        user_id: str,
        is_admin: bool = False,
    ) -> tuple[Path, str, str]:
        """Devuelve `(ruta_segura, media_type, nombre_descarga)` para descarga binaria."""
        summary, safe_path = self.get_authorized_record(
            artifact_id,
            user_id=user_id,
            is_admin=is_admin,
        )
        media_type = MEDIA_TYPE_BY_KIND.get(summary["kind"], "application/octet-stream")
        return safe_path, media_type, safe_path.name