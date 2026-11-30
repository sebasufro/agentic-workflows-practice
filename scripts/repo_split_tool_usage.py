#!/usr/bin/env python3
"""
repo_split_tool_usage.py — Separa repositorios según `tool_usage_detected`.

Lee un CSV de repositorios y escribe un CSV nuevo solo con las filas cuya
columna `tool_usage_detected` indica que usan la herramienta:

    repo_list/data_filtered_2026.csv
    repo_list/repos_with_tool.csv       <- solo tool_usage_detected = true

Opcionalmente se puede escribir también el CSV complementario con los
repositorios que no usan la herramienta (`--out-without`).

Los valores se comparan sin distinguir mayúsculas y se aceptan las formas
habituales de booleano: true/1/yes/sí/si y false/0/no. Los valores no
reconocidos se omiten y se informan al final. Todo se hace con archivos
locales: no se consulta la API.

Ejemplos:

    python scripts/repo_split_tool_usage.py
    python scripts/repo_split_tool_usage.py --out-without repo_list/repos_without_tool.csv
    python scripts/repo_split_tool_usage.py --input otros.csv --column usa_herramienta
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_INPUT = PROJECT_ROOT / "repo_list" / "data_filtered_2026.csv"
DEFAULT_OUTPUT = PROJECT_ROOT / "repo_list" / "repos_with_tool.csv"
DEFAULT_COLUMN = "tool_usage_detected"

TRUE_VALUES = {"true", "1", "yes", "y", "sí", "si", "t"}
FALSE_VALUES = {"false", "0", "no", "n", "f", ""}


def display_path(path: Path) -> str:
    try:
        return str(path.relative_to(PROJECT_ROOT))
    except ValueError:
        return str(path)


def parse_bool_value(value: str | None) -> bool | None:
    """Devuelve True/False para valores booleanos conocidos; si no, None."""
    normalized = (value or "").strip().casefold()
    if normalized in TRUE_VALUES:
        return True
    if normalized in FALSE_VALUES:
        return False
    return None


def write_rows(path: Path, fieldnames: list[str], rows: list[dict[str, str]]) -> None:
    """Escribe el CSV de forma atómica, conservando el orden de columnas."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(path.name + ".tmp")
    with temp_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    os.replace(temp_path, path)


def split_by_tool_usage(args: argparse.Namespace) -> int:
    input_path = Path(args.input)
    output_path = Path(args.out)
    without_path = Path(args.out_without) if args.out_without else None

    try:
        with input_path.open(encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            fieldnames = reader.fieldnames
            if not fieldnames:
                print(f"Error: {display_path(input_path)} no tiene encabezado.", file=sys.stderr)
                return 2
            if args.column not in fieldnames:
                print(
                    f"Error: no existe la columna {args.column!r} en "
                    f"{display_path(input_path)}. Columnas: {', '.join(fieldnames)}",
                    file=sys.stderr,
                )
                return 2

            with_rows: list[dict[str, str]] = []
            without_rows: list[dict[str, str]] = []
            unknown: dict[str, int] = {}
            total = 0

            for row in reader:
                total += 1
                uses_tool = parse_bool_value(row.get(args.column))
                if uses_tool is True:
                    with_rows.append(row)
                elif uses_tool is False:
                    without_rows.append(row)
                else:
                    raw = (row.get(args.column) or "").strip()
                    unknown[raw] = unknown.get(raw, 0) + 1
    except OSError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except csv.Error as exc:
        print(f"Error al leer {display_path(input_path)}: {exc}", file=sys.stderr)
        return 2

    try:
        write_rows(output_path, fieldnames, with_rows)
        if without_path is not None:
            write_rows(without_path, fieldnames, without_rows)
    except OSError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if not args.quiet:
        print(f"Repositorios leídos: {total}")
        print(f"Usan la herramienta: {len(with_rows)}")
        print(f"No usan la herramienta: {len(without_rows)}")
        if unknown:
            print(f"Valores no reconocidos en {args.column}: {sum(unknown.values())}")
            shown = ", ".join(f"{value!r} ({count})" for value, count in unknown.items())
            print(f"  {shown}", file=sys.stderr)
        print(f"CSV con herramienta: {display_path(output_path)}")
        if without_path is not None:
            print(f"CSV sin herramienta: {display_path(without_path)}")

    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Separa un CSV de repositorios según tool_usage_detected y guarda "
            "un CSV nuevo solo con los que usan la herramienta."
        )
    )
    parser.add_argument(
        "--input",
        default=str(DEFAULT_INPUT),
        help=f"CSV de entrada (por defecto: {display_path(DEFAULT_INPUT)})",
    )
    parser.add_argument(
        "--out",
        default=str(DEFAULT_OUTPUT),
        help=f"CSV de salida con los repositorios que usan la herramienta (por defecto: {display_path(DEFAULT_OUTPUT)})",
    )
    parser.add_argument(
        "--out-without",
        metavar="CSV",
        help="CSV opcional con los repositorios que no usan la herramienta",
    )
    parser.add_argument(
        "--column",
        default=DEFAULT_COLUMN,
        help=f"Columna booleana a evaluar (por defecto: {DEFAULT_COLUMN})",
    )
    parser.add_argument("--quiet", action="store_true", help="Oculta el resumen")
    return parser


def main() -> int:
    return split_by_tool_usage(build_parser().parse_args())


if __name__ == "__main__":
    sys.exit(main())
