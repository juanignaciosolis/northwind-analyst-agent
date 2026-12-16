from __future__ import annotations

from dataclasses import dataclass, field
import time
from typing import Any, Literal

from google import genai
from google.genai import types
from psycopg_pool import ConnectionPool

from src.settings import settings

Role = Literal["user", "assistant"]

DEFAULT_SUMMARY_MODEL = "gemini-3.1-flash-lite"
DEFAULT_SUMMARY_SYSTEM = (
    "Eres un asistente de compactación de historial de conversación. "
    "Tu objetivo es crear un resumen breve, preciso y factual con los datos proporcionados. "
    "Conserva tablas, métricas, filtros, decisiones y hallazgos clave; "
    "omite saludos y relleno. "
    "Responde solo con el resumen."
)


@dataclass
class Message:
    """Turno individual del historial conversacional (C3/C10)."""

    role: Role
    content: str

    def to_dict(self) -> dict[str, str]:
        """Serializa el mensaje a diccionario `{role, content}`."""
        return {"role": self.role, "content": self.content}


@dataclass
class Conversation:
    """Conversational Memory respaldada por PostgreSQL con compactación acumulativa (C10)."""

    session_id: str
    pool: ConnectionPool
    schema: str = "agent_memory"
    user_id: str = ""
    summary_model: str = DEFAULT_SUMMARY_MODEL
    messages: list[Message] = field(default_factory=list)
    summary: str = ""
    auto_save: bool = True
    _genai_client: genai.Client | None = field(default=None, init=False, repr=False)
    _explicit_summary_model: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.summary_model != DEFAULT_SUMMARY_MODEL:
            self._explicit_summary_model = True
        loaded = self.load()
        if not loaded and self.auto_save:
            self.save()

    def save(self) -> None:
        """Crea o actualiza la cabecera de la conversación en `agent_memory.conversations`."""
        with self.pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        INSERT INTO {self.schema}.conversations (
                            session_id,
                            user_id,
                            summary_model,
                            summary,
                            updated_at
                        )
                        VALUES (%s, %s, %s, %s, NOW())
                        ON CONFLICT (session_id) DO UPDATE
                        SET summary = EXCLUDED.summary,
                            summary_model = EXCLUDED.summary_model,
                            user_id = CASE
                                WHEN EXCLUDED.user_id <> '' THEN EXCLUDED.user_id
                                ELSE {self.schema}.conversations.user_id
                            END,
                            updated_at = NOW();
                        """,
                        (
                            self.session_id,
                            self.user_id,
                            self.summary_model,
                            self.summary,
                        ),
                    )

    def load(self) -> bool:
        """Carga el resumen y los mensajes activos (`is_compacted = FALSE`) desde PostgreSQL."""
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT summary, summary_model
                    FROM {self.schema}.conversations
                    WHERE session_id = %s;
                    """,
                    (self.session_id,),
                )
                row = cur.fetchone()
                if row is None:
                    return False

                if isinstance(row[0], str):
                    self.summary = row[0]

                if (
                    not self._explicit_summary_model
                    and isinstance(row[1], str)
                    and row[1].strip()
                ):
                    self.summary_model = row[1].strip()

                cur.execute(
                    f"""
                    SELECT role, content
                    FROM {self.schema}.conversation_messages
                    WHERE session_id = %s
                      AND is_compacted = FALSE
                    ORDER BY message_id ASC;
                    """,
                    (self.session_id,),
                )
                loaded_messages: list[Message] = []
                for msg_role, msg_content in cur.fetchall():
                    if msg_role in ("user", "assistant"):
                        loaded_messages.append(
                            Message(role=msg_role, content=str(msg_content or ""))
                        )
                self.messages = loaded_messages

        return True

    def _get_client(self) -> genai.Client:
        """Instancia bajo demanda el cliente de Gemini usado para compactar historial."""
        if self._genai_client is None:
            self._genai_client = genai.Client(api_key=settings.gemini_api_key_value())
        return self._genai_client

    def _generate_summary_text(
        self,
        prompt: str,
        *,
        model: str,
        temperature: float,
        max_output_tokens: int,
        retries: int = 2,
    ) -> str:
        """Genera el resumen acumulativo de mensajes antiguos con backoff simple."""
        client = self._get_client()
        config = types.GenerateContentConfig(
            system_instruction=DEFAULT_SUMMARY_SYSTEM,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
        )

        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            try:
                response = client.models.generate_content(
                    model=model,
                    contents=prompt,
                    config=config,
                )
                return (response.text or "").strip()
            except Exception as exc:
                last_exc = exc
                if attempt < retries:
                    time.sleep(0.4 * (2**attempt))

        raise RuntimeError(f"Error al generar resumen con Gemini ({model})") from last_exc

    def add(self, role: Role, content: str) -> None:
        """Agrega un turno a la ventana activa y lo persiste en `conversation_messages`."""
        self.messages.append(Message(role=role, content=content))
        if self.auto_save:
            with self.pool.connection() as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(
                            f"""
                            INSERT INTO {self.schema}.conversations (
                                session_id, user_id, summary_model, summary, updated_at
                            )
                            VALUES (%s, %s, %s, %s, NOW())
                            ON CONFLICT (session_id) DO UPDATE
                            SET updated_at = NOW();
                            """,
                            (
                                self.session_id,
                                self.user_id,
                                self.summary_model,
                                self.summary,
                            ),
                        )
                        cur.execute(
                            f"""
                            INSERT INTO {self.schema}.conversation_messages (
                                session_id, role, content, is_compacted
                            )
                            VALUES (%s, %s, %s, FALSE);
                            """,
                            (self.session_id, role, content),
                        )

    def recent(self, max_messages: int = 10) -> list[Message]:
        """Devuelve los últimos `max_messages` turnos de la ventana activa."""
        if max_messages <= 0:
            return []
        return self.messages[-max_messages:]

    def as_dicts(self, max_messages: int = 10) -> list[dict[str, str]]:
        """Devuelve el resumen previo (si existe) seguido de los últimos `max_messages` turnos."""
        items: list[dict[str, str]] = []

        clean_summary = self.summary.strip()
        if clean_summary:
            items.append(
                {
                    "role": "assistant",
                    "content": f"Resumen de conversaciones anteriores:\n{clean_summary}",
                }
            )

        items.extend(message.to_dict() for message in self.recent(max_messages))
        return items

    def compact(
        self,
        *,
        model: str | None = None,
        keep_last: int = 10,
        summary_item_chars: int = 400,
        max_output_tokens: int = 384,
        temperature: float = 0.0,
    ) -> dict[str, Any]:
        """Compacta mensajes antiguos en `self.summary` y marca `is_compacted = TRUE` en PostgreSQL."""
        if keep_last < 0 or summary_item_chars <= 0:
            raise ValueError("keep_last debe ser >= 0 y summary_item_chars > 0")

        if len(self.messages) <= keep_last:
            if self.auto_save:
                self.save()
            return {
                "summary": self.summary,
                "history": self.as_dicts(keep_last if keep_last > 0 else 10),
                "compacted_count": 0,
            }

        old_messages = self.messages[:-keep_last] if keep_last > 0 else list(self.messages)
        recent_messages = self.messages[-keep_last:] if keep_last > 0 else []

        formatted_turns = "\n".join(
            f"{msg.role}: {' '.join(msg.content.split())[:summary_item_chars]}"
            for msg in old_messages
        )

        prompt_parts: list[str] = []
        if self.summary.strip():
            prompt_parts.append(f"Resumen previo:\n{self.summary.strip()}")
        prompt_parts.append(f"Mensajes anteriores a incorporar:\n{formatted_turns}")
        prompt_resumen = "\n\n".join(prompt_parts)

        target_model = model or self.summary_model
        new_summary = self._generate_summary_text(
            prompt_resumen,
            model=target_model,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
        )

        if new_summary:
            self.summary = new_summary
        else:
            fallback = [self.summary.strip()] if self.summary.strip() else []
            fallback.append(formatted_turns)
            self.summary = "\n".join(fallback)

        self.messages = recent_messages

        if self.auto_save:
            with self.pool.connection() as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(
                            f"""
                            UPDATE {self.schema}.conversations
                            SET summary = %s,
                                summary_model = %s,
                                updated_at = NOW()
                            WHERE session_id = %s;
                            """,
                            (self.summary, self.summary_model, self.session_id),
                        )
                        if keep_last == 0:
                            cur.execute(
                                f"""
                                UPDATE {self.schema}.conversation_messages
                                SET is_compacted = TRUE
                                WHERE session_id = %s
                                  AND is_compacted = FALSE;
                                """,
                                (self.session_id,),
                            )
                        else:
                            cur.execute(
                                f"""
                                WITH to_compact AS (
                                    SELECT message_id
                                    FROM {self.schema}.conversation_messages
                                    WHERE session_id = %s
                                      AND is_compacted = FALSE
                                    ORDER BY message_id DESC
                                    OFFSET %s
                                )
                                UPDATE {self.schema}.conversation_messages cm
                                SET is_compacted = TRUE
                                FROM to_compact
                                WHERE cm.message_id = to_compact.message_id;
                                """,
                                (self.session_id, keep_last),
                            )

        return {
            "summary": self.summary,
            "history": self.as_dicts(keep_last if keep_last > 0 else 10),
            "compacted_count": len(old_messages),
        }

    def clear(self) -> None:
        """Elimina la conversación y sus mensajes de PostgreSQL."""
        self.messages = []
        self.summary = ""
        with self.pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        f"DELETE FROM {self.schema}.conversations WHERE session_id = %s;",
                        (self.session_id,),
                    )