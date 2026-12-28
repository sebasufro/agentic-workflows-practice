#!/usr/bin/env python3
"""
repo_filter_issues.py — Separa los issues y filtra los de GitHub Agentic Workflows.

Lee las páginas crudas `raw/page_*.json` que genera `repo_fetch_issues.py`,
extrae cada issue (descartando pull requests) y guarda un JSON individual
`issue_{número}.json` en la subcarpeta `issues/` de su repositorio:

    issues/{dueño}/{repo}/
    ├── raw/
    │   ├── page_0001.json
    │   └── page_0002.json
    └── issues/
        ├── issue_123.json
        └── issue_124.json

Además de los JSON completos en `issues/`, guarda una copia de **solo los
issues que coinciden** con el filtro en la carpeta de su repositorio dentro de
`filtered_issues/`:

    filtered_issues/
    ├── filtered_issues_1.csv
    ├── filtered_issues_2.csv
    └── {dueño}/{repo}/
        └── issues/
            └── issue_123.json   (solo issues de agentic workflows)

Así los issues relacionados con `gh-aw` quedan separados del resto sin salir
de `filtered_issues/`.

Además, busca señales de `gh-aw` en **el título, la descripción y las etiquetas**
de cada issue (no en comentarios ni en otros campos):

- Palabras clave como `gh-aw`, `agentic workflow`, `[aw]`, `.lock.yml` o
  `safe outputs`, que se buscan como subcadena (sin distinguir mayúsculas) en
  título, descripción y nombres de etiquetas.
- Etiquetas como `gh-aw`, `agentic` o `agentic-workflows`, que se revisan por
  separado para indicar `label:{etiqueta}` en `coincidencias`.
- Opcionalmente, términos de CI/CD como `.github/workflows`, `workflow_dispatch`
  o `pipeline`.

Las palabras clave se pueden reemplazar por un archivo externo con `--keywords`
(CSV, TXT o JSON), por ejemplo `scripts/keywords.csv`.

El resultado es un CSV combinado en `filtered_issues/filtered_issues.csv`,
dividido en partes de hasta 10.000 filas de datos (`filtered_issues_1.csv`,
`filtered_issues_2.csv`, etc.). Por defecto usa el mismo formato compacto que el
índice de `repo_fetch_issues.py` (`repo_owner`, `repo_name`, `id_issue`,
`link_issue`) y agrega `salida` y `coincidencias` (por qué coincidió). Con
`--full-csv` también incluye las columnas antiguas (`titulo`, `descripcion`,
`etiquetas`, etc.). Todo se hace con datos locales: no se consulta la API.

También puede leer los `issue_*.json` ya existentes (`--source json`) o los CSV
históricos (`--source csv`). En modo `auto` usa primero las páginas crudas,
después los JSON y por último los CSV, conservando una sola fila por issue. El
CSV índice `issues/issues.csv` que genera `repo_fetch_issues.py` se ignora
automáticamente, porque no contiene descripción ni etiquetas.

Ejemplos:

    python scripts/repo_filter_issues.py
    python scripts/repo_filter_issues.py --include-pipeline
    python scripts/repo_filter_issues.py --keywords scripts/keywords.csv
    python scripts/repo_filter_issues.py --keyword "gh-aw" --keyword "agentic"
    python scripts/repo_filter_issues.py --source raw
    python scripts/repo_filter_issues.py --source json
    python scripts/repo_filter_issues.py --source csv
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any, Iterator

from csv_parts import (
    MAX_CSV_DATA_ROWS,
    csv_part_paths,
    is_csv_part_of,
    write_csv_parts,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_INPUT_DIR = PROJECT_ROOT / "issues"
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "filtered_issues"
DEFAULT_OUTPUT = DEFAULT_OUTPUT_DIR / "filtered_issues.csv"
RAW_DIR_NAME = "raw"
ISSUES_DIR_NAME = "issues"

DEFAULT_KEYWORDS = (
    "gh-aw",
    "gh aw",
    "github agentic workflow",
    "agentic workflow",
    "agentic-workflow",
    "[aw]",
    ".lock.yml",
    "safe output",
    "safe-output",
)
DEFAULT_LABEL_KEYWORDS = (
    "gh-aw",
    "agentic",
    "agentic-workflow",
    "agentic-workflows",
)
PIPELINE_KEYWORDS = (
    ".github/workflows",
    "github actions",
    "workflow_dispatch",
    "workflow run",
    "ci/cd",
    "pipeline",
)

CANONICAL_FIELDS = (
    "nombre_repositorio",
    "dueño_repositorio",
    "titulo",
    "descripcion",
    "etiquetas",
    "salida",
    "link_issue",
)

# Formato compacto: el mismo estilo del CSV índice (dueño/repositorio/id/link),
# más la columna de salida y coincidencias que justifica el filtro.
COMPACT_FIELDS = [
    "repo_owner",
    "repo_name",
    "id_issue",
    "link_issue",
    "salida",
    "coincidencias",
]

ISSUE_INDEX_FIELDS = ("repo_owner", "repo_name", "id_issue", "link_issue")


def display_path(path: Path) -> str:
    try:
        return str(path.relative_to(PROJECT_ROOT))
    except ValueError:
        return str(path)


def is_issue_index_csv(path: Path) -> bool:
    """Detecta el CSV índice que genera repo_fetch_issues.py."""
    try:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            header = next(csv.reader(handle), [])
    except (OSError, csv.Error):
        return False
    return tuple(field.strip() for field in header) == ISSUE_INDEX_FIELDS


def input_files(
    path: Path,
    output: Path,
    source: str,
) -> tuple[list[Path], list[Path], list[Path]]:
    """Devuelve (páginas crudas, JSON individuales, CSV) según la fuente."""
    if not path.exists():
        raise FileNotFoundError(f"No existe la ruta de entrada: {path}")

    output_resolved = output.resolve()

    if path.is_file():
        suffix = path.suffix.lower()
        if suffix == ".csv":
            if source not in {"auto", "csv"}:
                raise ValueError(
                    f"El archivo {path} no coincide con --source {source}."
                )
            return [], [], [path]
        if suffix == ".json":
            if source == "raw":
                return [path], [], []
            if source == "json":
                return [], [path], []
            if source == "auto":
                if path.name.startswith("page_"):
                    return [path], [], []
                return [], [path], []
            raise ValueError(f"El archivo {path} no coincide con --source {source}.")
        raise ValueError(
            f"Extensión no soportada en {path}: se esperaba .json o .csv."
        )

    raw_files: list[Path] = []
    json_files: list[Path] = []
    csv_files: list[Path] = []

    if source in {"auto", "raw"}:
        raw_files = [
            file
            for file in sorted(path.rglob("page_*.json"))
            if file.parent.name == RAW_DIR_NAME and file.resolve() != output_resolved
        ]
    if source in {"auto", "json"}:
        json_files = [
            file
            for file in sorted(path.rglob("issue_*.json"))
            if file.resolve() != output_resolved
        ]
    if source in {"auto", "csv"}:
        csv_files = [
            file
            for file in sorted(path.rglob("*.csv"))
            if not is_csv_part_of(file, output)
            and not is_issue_index_csv(file)
        ]

    return raw_files, json_files, csv_files


def split_terms(values: list[str] | None) -> list[str]:
    terms: list[str] = []
    for value in values or []:
        for term in value.split(","):
            term = term.strip()
            if term:
                terms.append(term)
    return terms


def dedupe_terms(terms: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for term in terms:
        key = term.lower()
        if key not in seen:
            seen.add(key)
            result.append(term)
    return result


def split_keyword_cell(value: str) -> list[str]:
    """Separa una celda con una o varias palabras clave."""
    terms: list[str] = []
    for part in re.split(r"[,;|]", value or ""):
        term = part.strip()
        if term:
            terms.append(term)
    return terms


def csv_keyword_columns(fieldnames: list[str]) -> tuple[list[str], list[str], str | None]:
    """Devuelve (columnas de keywords, columnas de etiquetas, columna de tipo)."""
    keyword_names = {
        "keyword",
        "keywords",
        "palabra_clave",
        "palabras_clave",
        "termino",
        "término",
        "terminos",
        "términos",
        "texto",
    }
    label_names = {"label", "labels", "etiqueta", "etiquetas"}
    type_names = {"tipo", "type", "categoria", "categoría", "category"}

    keywords: list[str] = []
    labels: list[str] = []
    type_column: str | None = None

    for field in fieldnames:
        key = (field or "").strip().casefold()
        if key in keyword_names:
            keywords.append(field)
        elif key in label_names:
            labels.append(field)
        elif key in type_names:
            type_column = field

    if not keywords and not labels:
        first = fieldnames[0] if fieldnames else None
        if first:
            keywords.append(first)
    return keywords, labels, type_column


def load_keywords_file(path: Path) -> tuple[list[str], list[str]]:
    """Lee palabras clave desde CSV, TXT o JSON.

    Devuelve (keywords generales, keywords de etiquetas). En CSV se reconocen
    columnas como `keywords`/`keyword` y `labels`/`etiquetas`, o una columna
    `tipo` con valores `label`/`etiqueta`. Si no hay columna de etiquetas, las
    palabras clave generales se usan también para revisar etiquetas.
    """
    text = path.read_text(encoding="utf-8-sig")

    if path.suffix.lower() == ".json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"JSON de keywords inválido en {path}: {exc}") from exc

        keywords: list[str] = []
        labels: list[str] = []

        def add_json_values(target: list[str], value: Any) -> None:
            values = value if isinstance(value, list) else [value]
            for item in values:
                if item:
                    target.extend(split_keyword_cell(str(item)))

        if isinstance(data, dict):
            for key in ("keywords", "keyword", "palabras_clave", "terminos"):
                add_json_values(keywords, data.get(key))
            for key in ("labels", "label", "etiquetas", "etiqueta"):
                add_json_values(labels, data.get(key))
        elif isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    raw = item.get("keyword") or item.get("keywords") or item.get("termino") or ""
                    target = labels if str(item.get("tipo") or "").casefold() in {
                        "label", "labels", "etiqueta", "etiquetas"
                    } else keywords
                    target.extend(split_keyword_cell(str(raw)))
                else:
                    keywords.extend(split_keyword_cell(str(item)))
        else:
            raise ValueError(f"Formato de keywords no reconocido en {path}")
        return dedupe_terms(keywords), dedupe_terms(labels)

    if path.suffix.lower() not in {".csv", ".tsv", ".txt", ""}:
        raise ValueError(
            f"Extensión no soportada en {path}: se esperaba .csv, .txt o .json."
        )

    lines = [line.strip() for line in text.splitlines()]
    if path.suffix.lower() in {".txt", ""}:
        return (
            dedupe_terms(
                [
                    term
                    for line in lines
                    if line and not line.startswith("#")
                    for term in split_keyword_cell(line)
                ]
            ),
            [],
        )

    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel

    reader = csv.DictReader(text.splitlines(), dialect=dialect)
    fieldnames = reader.fieldnames or []
    keyword_columns, label_columns, type_column = csv_keyword_columns(fieldnames)
    keywords = []
    labels = []

    label_types = {"label", "labels", "etiqueta", "etiquetas"}
    for row in reader:
        kind = (row.get(type_column) or "").strip().casefold() if type_column else ""
        for column in keyword_columns:
            value = row.get(column) or ""
            if kind in label_types:
                labels.extend(split_keyword_cell(value))
            else:
                keywords.extend(split_keyword_cell(value))
        for column in label_columns:
            labels.extend(split_keyword_cell(row.get(column) or ""))

    return dedupe_terms(keywords), dedupe_terms(labels)


def issue_labels(issue: dict[str, Any]) -> str:
    names: list[str] = []
    for label in issue.get("labels") or []:
        name = label.get("name") if isinstance(label, dict) else str(label)
        if name:
            names.append(str(name))
    return ";".join(names)


def match_issue(
    row: dict[str, str],
    keywords: list[str],
    label_keywords: list[str],
) -> list[str]:
    """Filtro principal: decide si un issue coincide con las keywords.

    Busca cada keyword en título, descripción y etiquetas, sin distinguir
    mayúsculas/minúsculas. Además revisa las etiquetas por separado para
    agregar `label:{etiqueta}` a las coincidencias. Devuelve la lista de
    coincidencias; si está vacía, el issue no se incluye.
    """
    title = row.get("titulo") or ""
    description = row.get("descripcion") or ""
    labels_text = row.get("etiquetas") or ""
    haystack = "\n".join([title, description, labels_text])
    haystack_lower = haystack.lower()

    matches: list[str] = []
    for keyword in keywords:
        if keyword.lower() in haystack_lower:
            matches.append(keyword)

    labels = [
        label.strip()
        for label in re.split(r"[;|]", labels_text)
        if label.strip()
    ]
    for label in labels:
        label_lower = label.lower()
        for keyword in label_keywords:
            if keyword.lower() in label_lower:
                matches.append(f"label:{label}")
                break

    return list(dict.fromkeys(matches))


def iter_csv_rows(
    files: list[Path],
) -> Iterator[tuple[Path, list[str], list[dict[str, str]]]]:
    for file in files:
        with file.open(encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            fields = list(reader.fieldnames or [])
            rows = list(reader)
        yield file, fields, rows


def load_json_issues(path: Path) -> list[dict[str, Any]]:
    """Carga un issue individual o una página cruda y descarta pull requests."""
    data = json.loads(path.read_text(encoding="utf-8"))

    if isinstance(data, dict):
        items: list[Any] = [data]
    elif isinstance(data, list):
        items = data
    else:
        return []

    return [
        item
        for item in items
        if isinstance(item, dict) and "pull_request" not in item
    ]


def issues_from_raw_pages(files: list[Path]) -> tuple[list[dict[str, Any]], int]:
    """Extrae y deduplica los issues de varias páginas crudas.

    Devuelve (issues, cantidad de archivos con error de lectura).
    """
    by_number: dict[Any, dict[str, Any]] = {}
    order: list[Any] = []
    errors = 0

    for file in sorted(files):
        try:
            issues = load_json_issues(file)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"  aviso: no se pudo leer {display_path(file)}: {exc}", file=sys.stderr)
            errors += 1
            continue

        for issue in issues:
            number = issue.get("number")
            key: Any = number if number is not None else f"sin-numero-{len(order)}"
            if key not in by_number:
                order.append(key)
            by_number[key] = issue

    return [by_number[key] for key in order], errors


def repository_directory(path: Path) -> Path:
    """Encuentra la carpeta del repositorio desde un issue o una página cruda."""
    for directory in path.parents:
        if (directory / "metadata.json").is_file():
            return directory
        # Nueva jerarquía: {dueño}/{repo}/raw/ o {dueño}/{repo}/issues/.
        if directory.name in {RAW_DIR_NAME, ISSUES_DIR_NAME}:
            return directory.parent
        # Estructura plana anterior: {dueño}__{repo}/.
        if "__" in directory.name:
            return directory
    return path.parent


def repository_identity(
    path: Path,
    link: str = "",
    metadata_cache: dict[Path, dict[str, str]] | None = None,
) -> tuple[str, str]:
    """Intenta inferir (dueño, repositorio) desde el link, metadata o la ruta."""
    cache = {} if metadata_cache is None else metadata_cache
    link_match = re.search(r"github\.com/([^/]+)/([^/]+)/", link)
    if link_match:
        return link_match.group(1), link_match.group(2)

    directory = repository_directory(path)
    metadata = load_metadata(directory, cache)
    owner = (metadata.get("owner") or "").strip()
    name = (metadata.get("name") or "").strip()
    if owner and name:
        return owner, name

    repo_dir = directory
    if repo_dir.name in {RAW_DIR_NAME, ISSUES_DIR_NAME}:
        repo_dir = repo_dir.parent

    if "__" in repo_dir.name:
        owner, _, name = repo_dir.name.partition("__")
        return owner, name

    # issues/{dueño}/{repo}/... o filtered_issues/{dueño}/{repo}/...
    if repo_dir.parent != repo_dir and repo_dir.parent.parent != repo_dir.parent:
        return repo_dir.parent.name, repo_dir.name

    return "", ""


def write_json_file(path: Path, data: Any) -> None:
    """Escribe JSON de forma atómica para no dejar archivos a medio escribir."""
    temp_path = path.with_name(path.name + ".tmp")
    with temp_path.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.replace(temp_path, path)


def write_individual_issues(
    repo_dir: Path,
    issues: list[dict[str, Any]],
    *,
    cleanup: bool,
    verbose: bool,
) -> int:
    """Escribe issue_{número}.json en repo_dir/issues/ y limpia los obsoletos."""
    target_dir = repo_dir / ISSUES_DIR_NAME
    target_dir.mkdir(parents=True, exist_ok=True)

    staging_dir = repo_dir / ".issues.tmp"
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True)

    new_numbers: set[Any] = set()
    written = 0
    skipped = 0
    try:
        for issue in issues:
            number = issue.get("number")
            if number is None:
                skipped += 1
                continue
            new_numbers.add(number)
            write_json_file(staging_dir / f"issue_{number}.json", issue)
            written += 1

        # Primero se escriben los nuevos y recién después se borran los
        # obsoletos, para no perder datos si algo falla a mitad de camino.
        for path in staging_dir.iterdir():
            os.replace(path, target_dir / path.name)

        if cleanup:
            for path in target_dir.glob("issue_*.json"):
                stem = path.stem[len("issue_") :]
                key: Any = int(stem) if stem.isdigit() else stem
                if key not in new_numbers:
                    path.unlink()
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)

    if skipped and verbose:
        print(f"    aviso: {skipped} issues sin número no se guardaron como JSON")

    return written


def filtered_issue_directory(
    filtered_root: Path,
    owner: str,
    name: str,
    fallback_name: str,
) -> Path:
    """Carpeta {dueño}/{repo}/issues dentro de filtered_issues/."""
    if owner and name:
        return filtered_root / owner / name / ISSUES_DIR_NAME
    return filtered_root / (fallback_name or "repo") / ISSUES_DIR_NAME


def write_filtered_issue(path: Path, issue: dict[str, Any], matches: list[str]) -> bool:
    """Guarda la copia filtrada de un issue, con sus coincidencias."""
    number = issue.get("number")
    if number is None:
        return False

    payload = dict(issue)
    payload["coincidencias"] = list(matches)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_file(path, payload)
    return True


def cleanup_filtered_issues(directory: Path, valid_numbers: set[Any]) -> None:
    """Elimina copias filtradas que ya no corresponden a coincidencias."""
    if not directory.is_dir():
        return
    for path in directory.glob("issue_*.json"):
        stem = path.stem[len("issue_") :]
        key: Any = int(stem) if stem.isdigit() else stem
        if key not in valid_numbers:
            path.unlink()


def issue_from_row(row: dict[str, str]) -> dict[str, Any]:
    """Reconstruye un issue mínimo desde una fila del CSV histórico."""
    link = row.get("link_issue") or ""
    match = re.search(r"/issues/(\d+)/?$", link)
    number = int(match.group(1)) if match else None

    labels = [
        {"name": label.strip()}
        for label in re.split(r"[;|]", row.get("etiquetas") or "")
        if label.strip()
    ]
    return {
        "number": number,
        "title": row.get("titulo") or "",
        "body": row.get("descripcion") or "",
        "labels": labels,
        "state": row.get("salida") or "",
        "html_url": link,
    }


def full_raw_page_set(directory: Path, files: list[Path]) -> bool:
    """Indica si `files` cubre todas las páginas crudas del repositorio."""
    raw_dir = directory / RAW_DIR_NAME
    if not raw_dir.is_dir():
        return False

    processed = {file.resolve() for file in files}
    return all(file.resolve() in processed for file in raw_dir.glob("page_*.json"))


def load_metadata(directory: Path) -> dict[str, Any]:
    path = directory / "metadata.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def repository_identity(
    directory: Path,
    link: str,
    cache: dict[Path, dict[str, Any]],
) -> tuple[str, str]:
    """Obtiene dueño y repositorio desde metadata, el link o el nombre de carpeta."""
    key = directory.resolve()
    if key not in cache:
        cache[key] = load_metadata(directory)
    metadata = cache[key]

    repository = metadata.get("repository")
    if isinstance(repository, str) and "/" in repository:
        owner, name = repository.split("/", 1)
        if owner and name:
            return owner, name

    match = re.search(r"github\.com/([^/]+)/([^/]+)/", link)
    if match:
        return match.group(1), match.group(2)

    if "__" in directory.name:
        owner, name = directory.name.split("__", 1)
        if owner and name:
            return owner, name

    # Nueva jerarquía: la carpeta del repositorio es {dueño}/{repo}.
    parent = directory.parent
    if parent != directory and parent.name:
        return parent.name, directory.name

    return "", ""


def json_issue_row(
    issue: dict[str, Any],
    directory: Path,
    cache: dict[Path, dict[str, Any]],
) -> dict[str, str]:
    """Convierte un issue JSON en una fila con las columnas del filtro."""
    number = issue.get("number")
    link = issue.get("html_url") or ""

    owner, name = repository_identity(directory, link, cache)
    if not link and number is not None and owner and name:
        link = f"https://github.com/{owner}/{name}/issues/{number}"

    return {
        "repo_owner": owner,
        "repo_name": name,
        "nombre_repositorio": name,
        "dueño_repositorio": owner,
        "id_issue": "" if number is None else str(number),
        "link_issue": link,
        "titulo": issue.get("title") or "",
        "descripcion": issue.get("body") or "",
        "etiquetas": issue_labels(issue),
        "salida": issue.get("state") or "",
    }


def row_richness(row: dict[str, str]) -> int:
    """Cuenta cuántos datos útiles trae una fila duplicada."""
    return sum(
        1
        for field in ("descripcion", "etiquetas")
        if (row.get(field) or "").strip()
    )


def add_field(fields: list[str], field: str) -> None:
    if field not in fields:
        fields.append(field)


def output_fields(fields: list[str], *, compact: bool = True) -> list[str]:
    """Ordena las columnas de salida."""
    if compact:
        return list(COMPACT_FIELDS)

    ordered = [field for field in CANONICAL_FIELDS if field in fields]
    ordered.extend(
        field
        for field in fields
        if field not in ordered and field not in {"coincidencias", "repo_owner", "repo_name"}
    )
    for field in ("repo_owner", "repo_name", "coincidencias"):
        ordered.append(field)
    return ordered


def add_match(
    row: dict[str, str],
    matches: list[str],
    matches_rows: list[dict[str, str]],
    seen_links: dict[str, int],
    *,
    owner: str = "",
    name: str = "",
) -> bool:
    """Agrega una coincidencia o mejora la fila duplicada ya guardada."""
    filtered = dict(row)
    filtered["coincidencias"] = "; ".join(matches)

    owner = owner or str(
        filtered.get("repo_owner") or filtered.get("dueño_repositorio") or ""
    ).strip()
    name = name or str(
        filtered.get("repo_name") or filtered.get("nombre_repositorio") or ""
    ).strip()
    link = str(row.get("link_issue") or "").strip()
    if (not owner or not name) and link:
        match = re.search(r"github\.com/([^/]+)/([^/]+)/", link)
        if match:
            owner = owner or match.group(1)
            name = name or match.group(2)
    if owner:
        filtered["repo_owner"] = owner
    if name:
        filtered["repo_name"] = name

    link_key = link.lower()
    if link_key and link_key in seen_links:
        index = seen_links[link_key]
        if row_richness(filtered) > row_richness(matches_rows[index]):
            matches_rows[index] = filtered
        return False
    if link_key:
        seen_links[link_key] = len(matches_rows)

    matches_rows.append(filtered)
    return True


def command_filter(args: argparse.Namespace) -> int:
    input_path = Path(args.input)
    output_path = Path(args.out)

    try:
        raw_files, json_files, csv_files = input_files(
            input_path, output_path, args.source
        )
    except (FileNotFoundError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if not raw_files and not json_files and not csv_files:
        print(
            f"No hay archivos para leer en {display_path(input_path)} "
            f"(--source {args.source}).",
            file=sys.stderr,
        )
        return 2

    if args.keywords:
        try:
            file_keywords, file_labels = load_keywords_file(Path(args.keywords))
        except (OSError, ValueError, csv.Error) as exc:
            print(f"Error al leer {args.keywords}: {exc}", file=sys.stderr)
            return 2
        if not file_keywords:
            print(
                f"Error: no hay palabras clave en {args.keywords}.",
                file=sys.stderr,
            )
            return 2
        keywords = list(file_keywords)
        # Si el archivo no distingue etiquetas, se revisan con los mismos
        # términos que el resto del texto del issue.
        label_keywords = list(file_labels) if file_labels else list(file_keywords)
    else:
        keywords = list(DEFAULT_KEYWORDS)
        label_keywords = list(DEFAULT_LABEL_KEYWORDS)

    keywords = dedupe_terms(keywords + split_terms(args.keyword))
    if args.include_pipeline:
        keywords = dedupe_terms(keywords + list(PIPELINE_KEYWORDS))
    label_keywords = dedupe_terms(label_keywords + split_terms(args.label))

    verbose = not args.quiet
    if verbose and args.keywords:
        print(
            f"Keywords desde {display_path(Path(args.keywords))}: "
            f"{len(keywords)} términos, {len(label_keywords)} para etiquetas."
        )
    fields_order: list[str] = []
    matches_rows: list[dict[str, str]] = []
    seen_links: dict[str, int] = {}
    metadata_cache: dict[Path, dict[str, Any]] = {}
    scanned = 0
    read_errors = 0
    json_written = 0
    filtered_written = 0
    write_filtered = not args.no_filtered_json
    filtered_root = (
        Path(args.filtered_json_dir)
        if args.filtered_json_dir
        else output_path.parent
    )
    warned_missing = False
    regenerated: set[Path] = set()

    # Las páginas crudas son la fuente principal: primero se separan los
    # issues en JSON individuales y después se filtran.
    if raw_files:
        groups: dict[Path, list[Path]] = {}
        for file in raw_files:
            groups.setdefault(repository_directory(file), []).append(file)

        for directory, files in sorted(
            groups.items(), key=lambda item: display_path(item[0])
        ):
            issues, errors = issues_from_raw_pages(files)
            read_errors += errors

            cleanup = full_raw_page_set(directory, files) and errors == 0
            written = 0
            try:
                written = write_individual_issues(
                    directory,
                    issues,
                    cleanup=cleanup,
                    verbose=verbose,
                )
                json_written += written
                if cleanup:
                    regenerated.add(directory.resolve())
            except OSError as exc:
                print(
                    f"  aviso: no se pudieron escribir los JSON de "
                    f"{display_path(directory)}: {exc}",
                    file=sys.stderr,
                )
                read_errors += 1

            directory_scanned = 0
            directory_matched = 0
            group_filtered: dict[Path, set[Any]] = {}
            if write_filtered and cleanup:
                owner, name = repository_identity(directory, "", metadata_cache)
                target_dir = filtered_issue_directory(
                    filtered_root, owner, name, directory.name
                )
                group_filtered.setdefault(target_dir, set())

            for issue in issues:
                row = json_issue_row(issue, directory, metadata_cache)
                number = issue.get("number")
                for field in CANONICAL_FIELDS:
                    add_field(fields_order, field)

                directory_scanned += 1
                scanned += 1

                matches = match_issue(row, keywords, label_keywords)
                if matches:
                    directory_matched += 1
                    owner, name = repository_identity(
                        directory, row.get("link_issue") or "", metadata_cache
                    )
                    add_match(
                        row,
                        matches,
                        matches_rows,
                        seen_links,
                        owner=owner,
                        name=name,
                    )
                    if write_filtered and number is not None:
                        owner, name = repository_identity(
                            directory, row.get("link_issue") or "", metadata_cache
                        )
                        target = (
                            filtered_issue_directory(
                                filtered_root, owner, name, directory.name
                            )
                            / f"issue_{number}.json"
                        )
                        try:
                            if write_filtered_issue(target, issue, matches):
                                filtered_written += 1
                                group_filtered.setdefault(
                                    target.parent, set()
                                ).add(number)
                        except OSError as exc:
                            print(
                                f"  aviso: no se pudo guardar {display_path(target)}: {exc}",
                                file=sys.stderr,
                            )
                            read_errors += 1

            if cleanup:
                for target_dir, numbers in group_filtered.items():
                    cleanup_filtered_issues(target_dir, numbers)

            if verbose:
                print(
                    f"{display_path(directory)}: {directory_scanned} issues, "
                    f"{directory_matched} coincidencias, "
                    f"{written} JSON individuales, "
                    f"{sum(len(n) for n in group_filtered.values())} JSON filtrados"
                )

    # JSON individuales ya existentes (o generados en una ejecución anterior).
    # Se omiten los que se acaban de regenerar desde `raw/` y los que hayan
    # quedado obsoletos, para no releer datos duplicados ni inexistentes.
    json_files = [
        file
        for file in json_files
        if file.is_file()
        and repository_directory(file).resolve() not in regenerated
    ]
    if json_files:
        groups = {}
        for file in json_files:
            groups.setdefault(repository_directory(file), []).append(file)

        for directory, files in sorted(
            groups.items(), key=lambda item: display_path(item[0])
        ):
            directory_scanned = 0
            directory_matched = 0
            group_filtered: dict[Path, set[Any]] = {}

            for file in files:
                try:
                    issues = load_json_issues(file)
                except (OSError, json.JSONDecodeError) as exc:
                    print(
                        f"  aviso: no se pudo leer {display_path(file)}: {exc}",
                        file=sys.stderr,
                    )
                    read_errors += 1
                    continue

                for issue in issues:
                    row = json_issue_row(issue, directory, metadata_cache)
                    number = issue.get("number")
                    for field in CANONICAL_FIELDS:
                        add_field(fields_order, field)

                    directory_scanned += 1
                    scanned += 1

                    matches = match_issue(row, keywords, label_keywords)
                    if matches:
                        directory_matched += 1
                        owner, name = repository_identity(
                            directory, row.get("link_issue") or "", metadata_cache
                        )
                        add_match(
                            row,
                            matches,
                            matches_rows,
                            seen_links,
                            owner=owner,
                            name=name,
                        )
                        if write_filtered and number is not None:
                            owner, name = repository_identity(
                                directory, row.get("link_issue") or "", metadata_cache
                            )
                            target = (
                                filtered_issue_directory(
                                    filtered_root, owner, name, directory.name
                                )
                                / f"issue_{number}.json"
                            )
                            try:
                                if write_filtered_issue(target, issue, matches):
                                    filtered_written += 1
                                    group_filtered.setdefault(
                                        target.parent, set()
                                    ).add(number)
                            except OSError as exc:
                                print(
                                    f"  aviso: no se pudo guardar {display_path(target)}: {exc}",
                                    file=sys.stderr,
                                )
                                read_errors += 1

            if verbose:
                print(
                    f"{display_path(directory)}: {directory_scanned} issues, "
                    f"{directory_matched} coincidencias, "
                    f"{sum(len(n) for n in group_filtered.values())} JSON filtrados"
                )

    if csv_files:
        for file, file_fields, file_rows in iter_csv_rows(csv_files):
            file_scanned = 0
            file_matched = 0
            group_filtered: dict[Path, set[Any]] = {}

            for field in file_fields:
                add_field(fields_order, field)

            for row in file_rows:
                file_scanned += 1
                scanned += 1

                if (
                    ("descripcion" not in file_fields or "etiquetas" not in file_fields)
                    and not warned_missing
                ):
                    print(
                        "Aviso: hay CSV sin columnas descripcion/etiquetas; "
                        "se buscará solo en el título.",
                        file=sys.stderr,
                    )
                    warned_missing = True

                matches = match_issue(row, keywords, label_keywords)
                if matches:
                    file_matched += 1
                    add_match(
                        row,
                        matches,
                        matches_rows,
                        seen_links,
                        owner=(row.get("dueño_repositorio") or row.get("repo_owner") or ""),
                        name=(row.get("nombre_repositorio") or row.get("repo_name") or ""),
                    )
                    if write_filtered:
                        issue = issue_from_row(row)
                        if issue.get("number") is not None:
                            owner = (row.get("dueño_repositorio") or "").strip()
                            name = (row.get("nombre_repositorio") or "").strip()
                            if not owner or not name:
                                link_match = re.search(
                                    r"github\.com/([^/]+)/([^/]+)/",
                                    row.get("link_issue") or "",
                                )
                                if link_match:
                                    owner, name = (
                                        link_match.group(1),
                                        link_match.group(2),
                                    )
                            fallback_name = file.stem or file.parent.name
                            target = (
                                filtered_issue_directory(
                                    filtered_root, owner, name, fallback_name
                                )
                                / f"issue_{issue['number']}.json"
                            )
                            try:
                                if write_filtered_issue(target, issue, matches):
                                    filtered_written += 1
                                    group_filtered.setdefault(
                                        target.parent, set()
                                    ).add(issue["number"])
                            except OSError as exc:
                                print(
                                    f"  aviso: no se pudo guardar {display_path(target)}: {exc}",
                                    file=sys.stderr,
                                )
                                read_errors += 1

            if verbose:
                print(
                    f"{display_path(file)}: {file_scanned} issues, "
                    f"{file_matched} coincidencias, "
                    f"{sum(len(n) for n in group_filtered.values())} JSON filtrados"
                )

    csv_paths = write_csv_parts(
        output_path,
        output_fields(fields_order, compact=not args.full_csv),
        matches_rows,
    )

    if verbose:
        print()
        print(f"Páginas crudas leídas: {len(raw_files)}")
        print(f"JSON individuales escritos: {json_written}")
        print(f"JSON filtrados escritos: {filtered_written}")
        print(f"Archivos JSON leídos: {len(json_files)}")
        print(f"Archivos CSV leídos: {len(csv_files)}")
        print(f"Issues revisados: {scanned}")
        print(f"Coincidencias: {len(matches_rows)}")
        if len(csv_paths) == 1:
            print(f"CSV filtrado: {display_path(csv_paths[0])}")
        else:
            print(
                f"CSV filtrado: {display_path(csv_paths[0])} ... "
                f"{display_path(csv_paths[-1])} "
                f"({len(csv_paths)} archivos de hasta {MAX_CSV_DATA_ROWS} filas)"
            )

    if read_errors:
        print(f"Archivos con error de lectura: {read_errors}", file=sys.stderr)
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Separa los issues de las páginas crudas en JSON individuales y "
            "filtra los relacionados con GitHub Agentic Workflows, sin "
            "consultar la API."
        )
    )
    parser.add_argument(
        "--input",
        default=str(DEFAULT_INPUT_DIR),
        help=(
            "Directorio (se recorre recursivamente) o archivo .json/.csv de "
            "entrada (por defecto: issues/)"
        ),
    )
    parser.add_argument(
        "--out",
        default=str(DEFAULT_OUTPUT),
        help=(
            "Ruta base del CSV filtrado de salida; se escribe en partes de "
            "hasta 10.000 filas como filtered_issues_1.csv, "
            "filtered_issues_2.csv, etc. "
            "(por defecto: filtered_issues/filtered_issues.csv)"
        ),
    )
    parser.add_argument(
        "--full-csv",
        action="store_true",
        help=(
            "Incluir también las columnas antiguas (título, descripción, "
            "etiquetas, etc.) además de repo_owner, repo_name, id_issue, "
            "link_issue y coincidencias"
        ),
    )
    parser.add_argument(
        "--filtered-json-dir",
        metavar="DIR",
        help=(
            "Directorio base para las copias de issues filtrados "
            "(por defecto: el directorio de --out)"
        ),
    )
    parser.add_argument(
        "--no-filtered-json",
        action="store_true",
        help="No guardar copias de los issues filtrados, solo el CSV",
    )
    parser.add_argument(
        "--source",
        choices=("auto", "raw", "json", "csv"),
        default="auto",
        help=(
            "Fuente de datos: auto (raw + JSON + CSV, en ese orden), raw "
            "(solo page_*.json), json (solo issue_*.json) o csv (solo CSV)"
        ),
    )
    parser.add_argument(
        "--keywords",
        metavar="ARCHIVO",
        help=(
            "Archivo .csv, .txt o .json con la lista de palabras clave. "
            "Reemplaza los términos por defecto; se puede ampliar con "
            "--keyword, --label y --include-pipeline."
        ),
    )
    parser.add_argument(
        "--keyword",
        action="append",
        default=[],
        metavar="TEXTO",
        help="Palabra clave adicional, repetible o separada por comas",
    )
    parser.add_argument(
        "--label",
        action="append",
        default=[],
        metavar="TEXTO",
        help="Etiqueta adicional a buscar, repetible o separada por comas",
    )
    parser.add_argument(
        "--include-pipeline",
        action="store_true",
        help="Incluir términos generales de CI/CD (workflow, pipeline, actions)",
    )
    parser.add_argument("--quiet", action="store_true", help="Oculta mensajes de progreso")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    try:
        return int(command_filter(args))
    except OSError as exc:
        print(f"Error de archivos: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInterrumpido.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
