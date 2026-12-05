#!/usr/bin/env python3
"""Utilidades para escribir listas de issues en CSV divididos por tamaño.

Cada archivo de salida contiene como máximo `MAX_CSV_DATA_ROWS` filas de datos
(sin contar el encabezado). Los nombres se enumeran como
`{base}_1.csv`, `{base}_2.csv`, etc.
"""

from __future__ import annotations

import csv
import os
import re
from pathlib import Path
from typing import Any, Sequence

MAX_CSV_DATA_ROWS = 10_000


def csv_base(path: Path) -> tuple[Path, str, str]:
    """Devuelve (carpeta, nombre base, extensión) de una ruta de salida."""
    suffix = path.suffix or ".csv"
    stem = path.stem if path.suffix else path.name
    return path.parent, stem, suffix


def csv_part_paths(
    base_path: Path,
    total_rows: int,
    *,
    max_rows: int = MAX_CSV_DATA_ROWS,
) -> list[Path]:
    """Calcula las rutas `{base}_1.csv`, `{base}_2.csv`, ... necesarias."""
    if max_rows < 1:
        raise ValueError("max_rows debe ser >= 1")

    parent, stem, suffix = csv_base(base_path)
    count = max(1, (total_rows + max_rows - 1) // max_rows)
    return [parent / f"{stem}_{index}{suffix}" for index in range(1, count + 1)]


def existing_csv_parts(base_path: Path) -> list[Path]:
    """Devuelve las partes `{base}_N.csv` existentes, ordenadas por número."""
    parent, stem, suffix = csv_base(base_path)
    if not parent.is_dir():
        return []

    pattern = re.compile(rf"^{re.escape(stem)}_(\d+){re.escape(suffix)}$")
    found: list[tuple[int, Path]] = []
    for candidate in parent.iterdir():
        match = pattern.match(candidate.name)
        if match and candidate.is_file():
            found.append((int(match.group(1)), candidate))
    found.sort(key=lambda item: item[0])
    return [path for _, path in found]


def write_csv_parts(
    base_path: Path,
    fieldnames: Sequence[str],
    rows: Sequence[dict[str, Any]],
    *,
    max_rows: int = MAX_CSV_DATA_ROWS,
) -> list[Path]:
    """Escribe `rows` en partes enumeradas y elimina las partes obsoletas.

    Devuelve las rutas escritas. Siempre escribe al menos un archivo, aunque
    `rows` esté vacío, para dejar el encabezado.
    """
    paths = csv_part_paths(base_path, len(rows), max_rows=max_rows)
    paths[0].parent.mkdir(parents=True, exist_ok=True)

    for index, path in enumerate(paths):
        chunk = rows[index * max_rows : (index + 1) * max_rows]
        temp_path = path.with_name(path.name + ".tmp")
        with temp_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(
                handle,
                fieldnames=list(fieldnames),
                extrasaction="ignore",
            )
            writer.writeheader()
            writer.writerows(chunk)
        os.replace(temp_path, path)

    # Limpiar partes de ejecuciones anteriores que ya no se necesitan.
    parent, stem, suffix = csv_base(base_path)
    keep = {path.resolve() for path in paths}
    part_re = re.compile(rf"^{re.escape(stem)}_(\d+){re.escape(suffix)}$")
    for existing in parent.glob(f"{stem}_*{suffix}"):
        if part_re.match(existing.name) and existing.resolve() not in keep:
            existing.unlink()

    # Eliminar el archivo sin numerar de versiones anteriores.
    legacy = parent / f"{stem}{suffix}"
    if legacy.is_file() and legacy.resolve() not in keep:
        legacy.unlink()

    return paths


def is_csv_part_of(path: Path, base_path: Path) -> bool:
    """Indica si `path` es una parte (o el archivo base) de `base_path`."""
    parent, stem, suffix = csv_base(base_path)
    try:
        same_parent = path.parent.resolve() == parent.resolve()
    except OSError:
        same_parent = path.parent == parent
    if not same_parent:
        return False
    if path.name == f"{stem}{suffix}":
        return True
    return bool(
        re.fullmatch(rf"{re.escape(stem)}_(\d+){re.escape(suffix)}", path.name)
    )
