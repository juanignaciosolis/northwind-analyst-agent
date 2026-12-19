FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app

WORKDIR /app

# curl para healthchecks de FastAPI y Streamlit
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

# Instalar dependencias desde el único requirements.txt
COPY requirements.txt ./
RUN python -m pip install --upgrade pip \
    && python -m pip install -r requirements.txt

# Copiar código fuente, configuración de Streamlit, skills (con logo) y evals
COPY src ./src
COPY evals ./evals
COPY db ./db
COPY .streamlit ./.streamlit
COPY pyproject.toml ./

# Directorios escribibles para artefactos y evaluaciones + usuario no-root
RUN mkdir -p /app/src/agent/artifacts /app/artifacts/evals \
    && useradd --create-home --shell /bin/bash appuser \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 8000 8501

CMD ["python", "-m", "uvicorn", "src.api.main:app", "--host", "0.0.0.0", "--port", "8000"]