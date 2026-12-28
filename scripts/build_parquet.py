"""Convertir filtered_issues/ a archivos Parquet listos para Hugging Face.

Salida (en filtered_issues_parquet/):
  <owner>/<repo>/issues.parquet   <- un archivo por carpeta .../issues con JSONs
  filtered_issues.parquet         <- los 9 CSVs de salida unificados

Los campos anidados (user, labels, etc.) se guardan como strings JSON para
mantener un esquema stable entre repositorios.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "filtered_issues"
OUT = ROOT / "filtered_issues_parquet"


def _is_complex(value: object) -> bool:
    return isinstance(value, (dict, list))


def _normalize(record: dict, source_file: str) -> dict:
    row = {"source_file": source_file}
    for key, value in record.items():
        row[key] = json.dumps(value, ensure_ascii=False) if _is_complex(value) else value
    return row


def _collect_columns(files: list[Path]) -> list[str]:
    keys: set[str] = set()
    for path in files:
        with path.open(encoding="utf-8") as fh:
            record = json.load(fh)
        if isinstance(record, dict):
            keys.update(record.keys())
    return ["source_file", *sorted(keys)]


def _build_json_parquets() -> None:
    issues_dirs = sorted(path for path in SRC.glob("**/issues") if path.is_dir())
    total_files = 0
    total_rows = 0

    for issues_dir in issues_dirs:
        files = sorted(issues_dir.glob("*.json"))
        if not files:
            continue

        columns = _collect_columns(files)
        rows = []
        for path in files:
            with path.open(encoding="utf-8") as fh:
                record = json.load(fh)
            if isinstance(record, dict):
                rows.append(_normalize(record, str(path.relative_to(SRC))))

        frame = pd.DataFrame(rows, columns=columns)
        destination = OUT / issues_dir.relative_to(SRC).parent / "issues.parquet"
        destination.parent.mkdir(parents=True, exist_ok=True)
        frame.to_parquet(destination, index=False, engine="pyarrow", compression="zstd")

        total_files += len(files)
        total_rows += len(frame)
        print(f"{destination.relative_to(OUT)}: {len(frame)} filas, {len(columns)} columnas")

    print(f"JSONs: {total_files} archivos -> {total_rows} filas en {len(issues_dirs)} parquets")


def _build_csv_parquet() -> None:
    csv_files = sorted(SRC.glob("filtered_issues_*.csv"))
    if not csv_files:
        return

    frames = []
    for path in csv_files:
        frame = pd.read_csv(path, dtype=str, keep_default_na=False)
        frame["source_file"] = path.name
        frames.append(frame)

    combined = pd.concat(frames, ignore_index=True)
    destination = OUT / "filtered_issues.parquet"
    combined.to_parquet(destination, index=False, engine="pyarrow", compression="zstd")
    print(f"{destination.relative_to(OUT)}: {len(combined)} filas desde {len(csv_files)} CSVs")


def main() -> None:
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True, exist_ok=True)

    _build_json_parquets()
    _build_csv_parquet()
    print(f"Listo: {OUT}")


if __name__ == "__main__":
    main()
