from __future__ import annotations

import logging
from pathlib import Path

from rich.logging import RichHandler


def setup_logger(
    log_file: str = "logs/app.log",
    console_level: int = logging.INFO,
) -> logging.Logger:
    """Configura un logger unificado con salida Rich en consola y detalle DEBUG en archivo."""
    log_path = Path(log_file)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.DEBUG)

    if root_logger.hasHandlers():
        root_logger.handlers.clear()

    file_formatter = logging.Formatter(
        fmt="%(asctime)s - %(name)s - %(levelname)s - [%(filename)s:%(lineno)d] - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    rich_formatter = logging.Formatter(fmt="%(message)s\n")

    console_handler = RichHandler(rich_tracebacks=True, markup=True)
    console_handler.setLevel(console_level)
    console_handler.setFormatter(rich_formatter)

    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(file_formatter)

    root_logger.addHandler(console_handler)
    root_logger.addHandler(file_handler)
    return root_logger