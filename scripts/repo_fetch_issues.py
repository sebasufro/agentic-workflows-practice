#!/usr/bin/env python3
"""
repo_fetch_issues.py — Descarga los issues en bruto, página por página.

Para cada repositorio se crea una carpeta dentro de `issues/` con la jerarquía
`{dueño}/{repo}`. El script guarda la respuesta cruda de cada página de la API y
un CSV índice con todos los issues descargados, dividido en archivos de hasta
10.000 filas de datos:

    issues/
    ├── issues_1.csv
    ├── issues_2.csv
    └── {dueño}/
        └── {repo}/
            └── raw/
                ├── page_0001.json
                └── page_0002.json

Los archivos crudos conservan issues y pull requests tal como los devuelve
GitHub. El CSV índice tiene las columnas `repo_owner`, `repo_name`, `id_issue` y
`link_issue`; se regenera a partir de todas las páginas crudas disponibles, no
incluye pull requests y se enumera como `issues_1.csv`, `issues_2.csv`, etc. El
parseo de cada página, la creación de los `issue_{número}.json` individuales en
`issues/{dueño}/{repo}/issues/` y el filtrado quedan a cargo de
`repo_filter_issues.py`.

Los repositorios que fallan al leer una página por `IncompleteRead` se anotan en
`repo_list/repo_errors.txt` con este formato:

    {dueño}/{repo} - error al leer luego de {N} paginas de issues - {mensaje}

El registro conserva los errores de repositorios que no se procesaron en la
ejecución actual y elimina los de aquellos que ahora se leyeron bien.

Las páginas se descargan siguiendo los headers `Link` de GitHub. En repositorios
con muchísimos issues GitHub usa paginación por cursor (`after`/`before`) y
rechaza `page` a partir de la página 100; el script detecta ese caso y continúa
solo con el cursor.

La carpeta `raw/` se actualiza de forma segura: si la descarga falla a mitad de
camino se conservan las páginas anteriores; si termina bien, se reemplazan por
las nuevas. Con `--resume` se puede continuar una ejecución cortada: los
repositorios ya descargados se omiten, los que quedaron con `.raw.tmp` se
retoman desde la última página guardada y los que tienen errores previos se
reintentan.

Ejemplos:

    # Un repositorio -> issues/{dueño}/{repo}/raw/
    python scripts/repo_fetch_issues.py --repo PowerShell/vscode-powershell

    # Todos los repositorios de repos.json
    python scripts/repo_fetch_issues.py --repos-file repos.json

    # Los primeros 10 de repos.json
    python scripts/repo_fetch_issues.py --repos-file repos.json --limit 10

    # Del repositorio 101 al 200 de la lista (posiciones 1-based, inclusive)
    python scripts/repo_fetch_issues.py --repos-file repos.json \\
        --start 101 --end 200

    # Reanudar una ejecución cortada: omite los repos completos y continúa
    # los que quedaron con .raw.tmp
    python scripts/repo_fetch_issues.py --repos-file repos.json --resume

    # Repositorios desde cualquier CSV (detecta repo_full_name, owner+repo, ...)
    python scripts/repo_fetch_issues.py --csv repo_list/repos_with_tool.csv

    # 10 al azar, de forma reproducible
    python scripts/repo_fetch_issues.py --repos-file repos.json \\
        --sample 10 --seed 42

    # Cambiar la carpeta base de salida
    python scripts/repo_fetch_issues.py \\
        --repo PowerShell/vscode-powershell --issues-dir /tmp/issues

    # Cambiar la ruta del CSV índice de issues
    python scripts/repo_fetch_issues.py \\
        --repo PowerShell/vscode-powershell --issues-csv /tmp/issues.csv

    # Cambiar el registro de errores de lectura
    python scripts/repo_fetch_issues.py \\
        --repos-file repos.json --errors-file /tmp/repo_errors.txt

    # Ver la selección y las rutas de salida sin llamar a la API
    python scripts/repo_fetch_issues.py --repos-file repos.json --org PowerShell \\
        --limit 5 --dry-run
"""

from __future__ import annotations

import argparse
import csv
import http.client
import json
import os
import random
import re
import shutil
import sys
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from repo_search_agentic import (
    AuthenticationError,
    GitHubAPI,
    build_api,
    load_and_report_token,
)
from csv_parts import MAX_CSV_DATA_ROWS, csv_part_paths, write_csv_parts

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ISSUES_DIR = PROJECT_ROOT / "issues"
RAW_DIR_NAME = "raw"
STAGING_DIR_NAME = ".raw.tmp"
OLD_DIR_NAME = ".raw.old"
STATE_FILE_NAME = ".fetch.json"
PROGRESS_FILE_NAME = "progress.json"
DEFAULT_ISSUES_CSV_NAME = "issues.csv"
DEFAULT_ERRORS_FILE = PROJECT_ROOT / "repo_list" / "repo_errors.txt"
ISSUES_CSV_FIELDS = ("repo_owner", "repo_name", "id_issue", "link_issue")


# --------------------------------------------------------------------------- #
# Selección de repositorios
# --------------------------------------------------------------------------- #


def normalize_repository(value: str) -> str:
    """Acepta owner/repo, una URL de GitHub o una ruta terminada en .git."""
    repo = value.strip()
    if "github.com/" in repo:
        repo = repo.split("github.com/", 1)[1]
    if repo.endswith(".git"):
        repo = repo[:-4]
    return repo.strip("/")


def load_repositories(path: Path) -> list[str]:
    """Lee repos.json, una lista JSON o texto con owner/repo por línea."""
    text = path.read_text(encoding="utf-8")

    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return [
            normalize_repository(line)
            for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]

    if isinstance(data, dict):
        repositories = data.get("repositories", data)
        if isinstance(repositories, dict):
            return sorted(normalize_repository(key) for key in repositories)
        if isinstance(repositories, list):
            return sorted(normalize_repository(str(item)) for item in repositories)

    if isinstance(data, list):
        return sorted(normalize_repository(str(item)) for item in data)

    raise ValueError(f"Formato de repositorios no reconocido: {path}")


def load_repositories_from_csv(path: Path, column: str | None = None) -> list[str]:
    """Lee repositorios desde cualquier CSV con nombres o URL de repositorios.

    Reconoce una columna con el nombre completo (`repo_full_name`, `full_name`,
    `repo`, `repository`, ...), dos columnas separadas (`repo_owner` +
    `repo_name`, `owner` + `repo`, ...), o una única columna con valores
    `owner/repo` aunque el encabezado tenga otro nombre. Con `column` se fuerza
    la columna a usar.
    """
    with path.open(encoding="utf-8-sig", newline="") as handle:
        sample = handle.read(4096)
        handle.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel

        reader = csv.reader(handle, dialect)
        try:
            header = [cell.strip().casefold() for cell in next(reader)]
        except StopIteration:
            return []

        sample_rows: list[list[str]] = []
        for _ in range(20):
            try:
                sample_rows.append(next(reader))
            except StopIteration:
                break

        specific_full_names = {
            "repo_full_name",
            "full_name",
            "fullname",
            "repo_fullname",
            "repository_full_name",
            "name_with_owner",
        }
        owners = {"repo_owner", "owner", "owner_name", "org", "organization"}
        names = {"repo_name", "repository_name", "name", "repo", "repository"}

        def index_of(candidates: set[str]) -> int | None:
            for index, value in enumerate(header):
                if value in candidates:
                    return index
            return None

        full_index = index_of(specific_full_names)
        owner_index = index_of(owners)
        name_index = index_of(names)
        header_is_data = False

        if column:
            wanted = column.strip().casefold()
            if wanted not in header:
                raise ValueError(
                    f"No existe la columna {column!r} en {path}. "
                    f"Columnas: {', '.join(header)}"
                )
            full_index = header.index(wanted)
            owner_index = None
            name_index = None
        elif full_index is None and not (owner_index is not None and name_index is not None):
            # CSV sin encabezado reconocible: buscar una columna con valores
            # que parezcan repositorios. Si el encabezado también lo parece,
            # es una fila de datos (CSV sin encabezado).
            for index in range(len(header)):
                values = [row[index] for row in sample_rows if index < len(row)]
                if any(
                    "/" in value or "github.com/" in value
                    for value in values
                    if value.strip()
                ):
                    full_index = index
                    header_is_data = "/" in header[index] or "github.com/" in header[index]
                    break

        if full_index is None and not (owner_index is not None and name_index is not None):
            raise ValueError(
                f"No se encontró una columna de repositorios en {path}. "
                f"Columnas: {', '.join(header)}. Usá --csv-column para indicarla."
            )

        repositories: list[str] = []

        def add_repo(row: list[str]) -> None:
            if full_index is not None:
                value = row[full_index] if full_index < len(row) else ""
            else:
                owner = row[owner_index] if owner_index < len(row) else ""
                name = row[name_index] if name_index < len(row) else ""
                value = f"{owner}/{name}" if owner.strip() and name.strip() else ""
            repo = normalize_repository(value)
            if repo:
                repositories.append(repo)

        if header_is_data:
            add_repo(header)
        for row in sample_rows:
            add_repo(row)
        for row in reader:
            add_repo(row)

    return sorted(set(repositories))


def select_repositories(
    repos: list[str],
    *,
    only: list[str] | None = None,
    exclude: list[str] | None = None,
    orgs: list[str] | None = None,
    start: int | None = None,
    end: int | None = None,
    limit: int | None = None,
    sample: int | None = None,
    seed: int | None = None,
) -> list[str]:
    """Filtra la lista de repositorios antes de gastar llamadas a la API."""
    only_set = {normalize_repository(item).lower() for item in (only or [])}
    exclude_set = {normalize_repository(item).lower() for item in (exclude or [])}
    org_set = {item.strip().lower().lstrip("@") for item in (orgs or []) if item.strip()}

    selected: list[str] = []
    for repo in repos:
        key = repo.lower()
        if only_set and key not in only_set:
            continue
        if key in exclude_set:
            continue
        owner = key.split("/", 1)[0]
        if org_set and owner not in org_set:
            continue
        selected.append(repo)

    if start is not None or end is not None:
        first = (start or 1) - 1
        last = end if end is not None else len(selected)
        selected = selected[first:last]

    if sample is not None and sample < len(selected):
        selected = sorted(random.Random(seed).sample(selected, sample))

    if limit is not None:
        selected = selected[:limit]

    return selected


def resolve_repositories(args: argparse.Namespace) -> list[str]:
    """Combina --repo, --repos-file y --csv; si no hay ninguno, usa repos.json."""
    repos: list[str] = [normalize_repository(repo) for repo in (args.repo or [])]

    if args.repos_file:
        repos.extend(load_repositories(Path(args.repos_file)))
    if args.csv:
        repos.extend(
            load_repositories_from_csv(Path(args.csv), column=args.csv_column)
        )
    if not repos and not args.repos_file and not args.csv:
        repos.extend(load_repositories(Path("repos.json")))

    # Deduplica sin perder el orden de entrada.
    return list(dict.fromkeys(repo for repo in repos if repo))


# --------------------------------------------------------------------------- #
# Paginación
# --------------------------------------------------------------------------- #


def next_page_url(headers: Any) -> str | None:
    """Extrae la URL con rel=\"next\" del header Link de GitHub."""
    link_header = headers.get("Link") if headers else None
    if not link_header:
        return None

    for part in link_header.split(","):
        match = re.search(r'<([^>]+)>\s*;\s*rel="([^"]+)"', part.strip())
        if match and match.group(2) == "next":
            return match.group(1)
    return None


def cursor_url(url: str) -> str:
    """Quita `page` cuando la URL usa paginación por cursor (after/before).

    GitHub incluye `page` y `after` juntos en el Link de repositorios con
    muchísimos issues. Si se sigue esa URL tal cual, la API responde 422 a
    partir de la página 100. Para esos casos hay que usar solo el cursor.
    """
    parts = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    if any(key in {"after", "before"} for key, _ in query):
        query = [(key, value) for key, value in query if key != "page"]
    return urllib.parse.urlunsplit(
        (
            parts.scheme,
            parts.netloc,
            parts.path,
            urllib.parse.urlencode(query),
            parts.fragment,
        )
    )


# --------------------------------------------------------------------------- #
# Rutas y escritura de archivos
# --------------------------------------------------------------------------- #


def split_repository(repo: str) -> tuple[str, str]:
    owner, separator, name = repo.partition("/")
    if not separator or not owner or not name:
        raise ValueError(f"Nombre de repositorio inválido: {repo}")
    return owner, name


def repository_directory(issues_dir: Path, repo: str) -> Path:
    owner, name = split_repository(repo)
    return issues_dir / owner / name


def display_output_path(path: Path) -> str:
    try:
        return str(path.relative_to(PROJECT_ROOT))
    except ValueError:
        return str(path)


def write_json_file(path: Path, data: Any) -> None:
    """Escribe JSON de forma atómica para no dejar archivos a medio escribir."""
    temp_path = path.with_name(path.name + ".tmp")
    with temp_path.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.replace(temp_path, path)


# --------------------------------------------------------------------------- #
# Reanudación de descargas
# --------------------------------------------------------------------------- #


def load_fetch_state(repo_dir: Path) -> dict[str, Any] | None:
    """Carga el estado de la última descarga de un repositorio, si existe."""
    try:
        data = json.loads(
            (repo_dir / STATE_FILE_NAME).read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def write_fetch_state(
    repo_dir: Path,
    status: str,
    **details: Any,
) -> None:
    """Guarda de forma atómica el estado de la última descarga."""
    payload: dict[str, Any] = {
        "status": status,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    payload.update(details)
    try:
        write_json_file(repo_dir / STATE_FILE_NAME, payload)
    except OSError as exc:
        print(
            f"  aviso: no se pudo guardar el estado de descarga en "
            f"{display_output_path(repo_dir / STATE_FILE_NAME)}: {exc}",
            file=sys.stderr,
        )


def raw_has_pages(repo_dir: Path) -> bool:
    """Indica si la carpeta raw/ ya tiene al menos una página descargada."""
    raw_dir = repo_dir / RAW_DIR_NAME
    return raw_dir.is_dir() and any(raw_dir.glob("page_*.json"))


def resume_decision(
    repo_dir: Path,
    repo: str,
    error_entries: dict[str, tuple[str, int, str]],
) -> tuple[bool, str]:
    """Decide si hay que descargar (True) u omitir (False) con --resume.

    Se reintentan las descargas interrumpidas (`.raw.tmp`), los repositorios
    con errores de lectura previos y los estados incompletos. Los repositorios
    ya descargados por completo se dejan como están.
    """
    if (repo_dir / STAGING_DIR_NAME).exists():
        return True, "descarga interrumpida (.raw.tmp)"

    if repo.casefold() in error_entries:
        return True, "error de lectura previo"

    state = load_fetch_state(repo_dir)
    if state is not None:
        status = str(state.get("status") or "")
        if status == "complete":
            return False, "ya descargado"
        return True, f"estado {status or 'desconocido'}"

    # Compatibilidad con descargas anteriores a --resume: si ya hay páginas
    # crudas y no quedó una descarga temporal, se asume que están completas.
    if raw_has_pages(repo_dir):
        return False, "ya descargado"

    return True, "sin descarga previa"


def staging_pages(staging_dir: Path) -> list[Path]:
    """Lista las páginas ya guardadas en una descarga temporal."""
    return sorted(staging_dir.glob("page_*.json"))


def load_progress(staging_dir: Path) -> dict[str, Any] | None:
    """Carga el cursor guardado para continuar una descarga interrumpida."""
    try:
        data = json.loads(
            (staging_dir / PROGRESS_FILE_NAME).read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None

    page = data.get("page")
    next_url = data.get("next_url")
    if not isinstance(page, int) or page < 1:
        return None
    if not isinstance(next_url, str) or not next_url:
        return None
    if len(staging_pages(staging_dir)) < page:
        return None
    return data


def write_progress(
    staging_dir: Path,
    page: int,
    next_url: str,
    raw_items: int,
    pull_requests: int,
) -> None:
    """Guarda el cursor de la próxima página para poder reanudar."""
    write_json_file(
        staging_dir / PROGRESS_FILE_NAME,
        {
            "page": page,
            "next_url": next_url,
            "raw_items": raw_items,
            "pull_requests": pull_requests,
        },
    )


def clear_progress(staging_dir: Path) -> None:
    """Elimina el cursor cuando la descarga ya no tiene una página siguiente."""
    try:
        (staging_dir / PROGRESS_FILE_NAME).unlink()
    except OSError:
        pass


def parse_error_line(line: str) -> tuple[str, int, str] | None:
    """Lee una línea del registro de errores (formato nuevo o anterior)."""
    repo, separator, rest = line.partition(" - error al leer luego de ")
    if not separator:
        return None

    pages_text, separator, message = rest.partition(" paginas de issues ")
    if not separator:
        return None

    try:
        pages = int(pages_text.strip())
    except ValueError:
        return None

    message = message.strip()
    if message.startswith("- "):
        message = message[2:].strip()
    elif message.startswith("(error: ") and message.endswith(")"):
        message = message[len("(error: ") : -1].strip()

    repo = repo.strip()
    if not repo:
        return None
    return repo, pages, message


def load_error_entries(path: Path) -> dict[str, tuple[str, int, str]]:
    """Carga el registro anterior para conservar errores de otras ejecuciones."""
    entries: dict[str, tuple[str, int, str]] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return entries

    for line in text.splitlines():
        parsed = parse_error_line(line)
        if parsed is None:
            continue
        repo, pages, message = parsed
        entries[repo.casefold()] = (repo, pages, message)
    return entries


def write_error_log(
    path: Path,
    entries: dict[str, tuple[str, int, str]],
) -> None:
    """Escribe el registro de repositorios con errores de lectura."""
    lines = []
    for repo, pages, message in sorted(
        entries.values(), key=lambda item: item[0].casefold()
    ):
        clean_message = " ".join(message.splitlines()).strip()
        lines.append(
            f"{repo} - error al leer luego de {pages} paginas de issues "
            f"- {clean_message}"
        )

    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(path.name + ".tmp")
    with temp_path.open("w", encoding="utf-8") as handle:
        for line in lines:
            handle.write(line + "\n")
    os.replace(temp_path, path)


def is_incomplete_read(exc: BaseException) -> bool:
    """Detecta el error de lectura incompleta de `http.client`."""
    return isinstance(exc, http.client.IncompleteRead) or "IncompleteRead" in str(exc)


class PageReadError(RuntimeError):
    """Fallo al leer una página; conserva cuántas páginas se completaron."""

    def __init__(self, pages: int, original: BaseException) -> None:
        self.pages = pages
        self.original = original
        super().__init__(str(original))


def issue_repository_parts(
    item: dict[str, Any],
    page_file: Path,
) -> tuple[str, str]:
    """Obtiene dueño y repositorio de un issue crudo."""
    link = str(item.get("html_url") or "")
    match = re.search(r"github\.com/([^/]+)/([^/]+)/", link)
    if match:
        return match.group(1), match.group(2)

    repository_url = str(item.get("repository_url") or "")
    match = re.search(r"/repos/([^/]+)/([^/]+)$", repository_url)
    if match:
        return match.group(1), match.group(2)

    # Respaldo: deducirlo de la carpeta {dueño}/{repo}/raw/.
    repo_dir = page_file.parent.parent
    if "__" in repo_dir.name:
        owner, _, name = repo_dir.name.partition("__")
        if owner and name:
            return owner, name
    if repo_dir.parent != repo_dir:
        return repo_dir.parent.name, repo_dir.name
    return "", ""


def collect_issue_rows(issues_dir: Path) -> list[dict[str, str]]:
    """Recorre las páginas crudas y devuelve una fila por issue (sin PRs)."""
    entries: dict[str, tuple[tuple[Any, ...], dict[str, str]]] = {}

    for page_file in sorted(issues_dir.rglob(f"{RAW_DIR_NAME}/page_*.json")):
        try:
            data = json.loads(page_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(
                f"  aviso: no se pudo leer {display_output_path(page_file)}: {exc}",
                file=sys.stderr,
            )
            continue
        if not isinstance(data, list):
            continue

        for item in data:
            if not isinstance(item, dict) or "pull_request" in item:
                continue

            number = item.get("number")
            if number is None:
                continue
            owner, name = issue_repository_parts(item, page_file)
            if not owner or not name:
                continue

            link = str(item.get("html_url") or "")
            try:
                numeric_number = int(number)
            except (TypeError, ValueError):
                numeric_number = 0

            key = link or f"{owner}/{name}#{number}"
            entries[key] = (
                (owner.casefold(), name.casefold(), numeric_number),
                {
                    "repo_owner": owner,
                    "repo_name": name,
                    "id_issue": str(number),
                    "link_issue": link,
                },
            )

    return [row for _, row in sorted(entries.values(), key=lambda entry: entry[0])]


def write_issues_csv(
    issues_dir: Path,
    output_path: Path,
) -> tuple[int, list[Path]]:
    """Genera el CSV índice dividido y devuelve (filas, archivos escritos)."""
    rows = collect_issue_rows(issues_dir)
    paths = write_csv_parts(output_path, ISSUES_CSV_FIELDS, rows)
    return len(rows), paths


# --------------------------------------------------------------------------- #
# Descarga
# --------------------------------------------------------------------------- #


def fetch_raw_pages(
    api: GitHubAPI,
    repo: str,
    staging_dir: Path,
    max_pages: int,
    verbose: bool,
    *,
    resume: bool = False,
) -> tuple[int, int, int, bool]:
    """Descarga las páginas crudas en staging_dir.

    Con `resume=True` continúa desde el cursor guardado en `progress.json` si
    la descarga anterior quedó interrumpida. Devuelve (páginas guardadas,
    elementos crudos, pull requests, completo).
    """
    url = f"/repos/{repo}/issues?state=all&per_page=100"
    page = len(staging_pages(staging_dir))
    raw_items = 0
    pull_requests = 0
    complete = True

    if resume:
        progress = load_progress(staging_dir)
        if progress is not None:
            page = int(progress["page"])
            url = cursor_url(str(progress["next_url"]))
            raw_items = int(progress.get("raw_items") or 0)
            pull_requests = int(progress.get("pull_requests") or 0)
            if verbose:
                print(f"    reanudando desde la página {page + 1}...")

    pages_saved = page

    while True:
        page += 1
        try:
            data, headers = api.get_json(url)
        except AuthenticationError:
            raise
        except Exception as exc:
            raise PageReadError(pages_saved, exc) from exc
        if data is None:
            clear_progress(staging_dir)
            if verbose:
                print("    sin issues o issues deshabilitados")
            break

        batch = data if isinstance(data, list) else []
        if not batch:
            clear_progress(staging_dir)
            break

        write_json_file(staging_dir / f"page_{page:04d}.json", batch)
        pages_saved += 1
        raw_items += len(batch)
        page_prs = sum(
            1
            for item in batch
            if isinstance(item, dict) and "pull_request" in item
        )
        pull_requests += page_prs

        if verbose:
            print(
                f"    página {page}: {len(batch)} elementos, "
                f"{len(batch) - page_prs} issues"
            )

        next_url = next_page_url(headers)
        if max_pages and page >= max_pages:
            complete = not bool(next_url)
            clear_progress(staging_dir)
            break
        if not next_url:
            clear_progress(staging_dir)
            break
        url = cursor_url(next_url)
        write_progress(staging_dir, page, url, raw_items, pull_requests)

    return pages_saved, raw_items, pull_requests, complete


def fetch_repository(
    api: GitHubAPI,
    repo: str,
    issues_dir: Path,
    *,
    max_pages: int,
    verbose: bool,
    resume: bool = False,
) -> tuple[int, int, int, bool]:
    """Descarga un repositorio y actualiza únicamente su carpeta raw/."""
    repo_dir = repository_directory(issues_dir, repo)
    repo_dir.mkdir(parents=True, exist_ok=True)

    raw_dir = repo_dir / RAW_DIR_NAME
    old_dir = repo_dir / OLD_DIR_NAME

    # Si una ejecución anterior quedó a mitad del reemplazo, recuperar la
    # carpeta vieja antes de decidir si hay algo que continuar.
    if resume and not raw_dir.exists() and old_dir.exists():
        old_dir.rename(raw_dir)

    staging_dir = repo_dir / STAGING_DIR_NAME
    resumed = False
    resume_page = 0
    if resume and staging_dir.is_dir():
        progress = load_progress(staging_dir)
        if progress is not None:
            resumed = True
            resume_page = int(progress["page"])
            if verbose:
                print("    continuando la descarga interrumpida...")

    if not resumed:
        if staging_dir.exists():
            shutil.rmtree(staging_dir)
        staging_dir.mkdir(parents=True)

    def run_fetch(resume_staging: bool) -> tuple[int, int, int, bool]:
        return fetch_raw_pages(
            api,
            repo,
            staging_dir,
            max_pages,
            verbose,
            resume=resume_staging,
        )

    try:
        result = run_fetch(resumed)
    except AuthenticationError:
        raise
    except BaseException as exc:
        # Si el cursor guardado ya no sirve y no se pudo leer ninguna página
        # nueva, se descarta el avance parcial y se intenta desde el principio.
        if resume and resumed and getattr(exc, "pages", None) == resume_page:
            shutil.rmtree(staging_dir, ignore_errors=True)
            staging_dir.mkdir(parents=True)
            try:
                result = run_fetch(False)
            except AuthenticationError:
                raise
            except BaseException:
                if not resume:
                    shutil.rmtree(staging_dir, ignore_errors=True)
                raise
        else:
            # Sin --resume se mantiene el comportamiento anterior: descartar
            # la descarga parcial. Con --resume se conserva para continuarla.
            if not resume:
                shutil.rmtree(staging_dir, ignore_errors=True)
            raise

    pages, raw_items, pull_requests, complete = result

    clear_progress(staging_dir)

    if old_dir.exists():
        shutil.rmtree(old_dir, ignore_errors=True)

    try:
        if raw_dir.exists():
            raw_dir.rename(old_dir)
        staging_dir.rename(raw_dir)
    except BaseException:
        if old_dir.exists() and not raw_dir.exists():
            old_dir.rename(raw_dir)
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise
    finally:
        if old_dir.exists():
            shutil.rmtree(old_dir, ignore_errors=True)

    write_fetch_state(
        repo_dir,
        "complete" if complete else "partial",
        pages=pages,
        raw_items=raw_items,
        pull_requests=pull_requests,
        max_pages=max_pages,
    )

    if verbose:
        print(
            f"    {pages} páginas, {raw_items} elementos crudos, "
            f"{pull_requests} PRs"
        )
        print(f"    Crudo: {display_output_path(raw_dir)}/")
        if not complete:
            print("    aviso: descarga parcial por --max-pages")

    return pages, raw_items, pull_requests, complete


# --------------------------------------------------------------------------- #
# Comando principal
# --------------------------------------------------------------------------- #


def command_fetch_issues(args: argparse.Namespace) -> int:
    if args.max_pages < 0:
        print("Error: --max-pages debe ser >= 0.", file=sys.stderr)
        return 2
    if args.limit is not None and args.limit < 0:
        print("Error: --limit debe ser >= 0.", file=sys.stderr)
        return 2
    if args.sample is not None and args.sample < 0:
        print("Error: --sample debe ser >= 0.", file=sys.stderr)
        return 2
    if args.start is not None and args.start < 1:
        print("Error: --start debe ser >= 1.", file=sys.stderr)
        return 2
    if args.end is not None and args.end < 1:
        print("Error: --end debe ser >= 1.", file=sys.stderr)
        return 2
    if (
        args.start is not None
        and args.end is not None
        and args.end < args.start
    ):
        print("Error: --end debe ser >= --start.", file=sys.stderr)
        return 2

    issues_dir = Path(args.issues_dir)

    try:
        repositories = resolve_repositories(args)
    except FileNotFoundError as exc:
        source = exc.filename or ", ".join(
            value for value in (args.repos_file, args.csv) if value
        ) or "repos.json"
        print(f"Error: no existe el archivo {source}", file=sys.stderr)
        return 2
    except (json.JSONDecodeError, ValueError, csv.Error) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if not repositories:
        print("La lista de repositorios está vacía.", file=sys.stderr)
        return 2

    available = {repo.lower() for repo in repositories}
    missing = [
        repo
        for repo in (args.only or [])
        if normalize_repository(repo).lower() not in available
    ]

    selected = select_repositories(
        repositories,
        only=args.only,
        exclude=args.exclude,
        orgs=args.org,
        start=args.start,
        end=args.end,
        limit=args.limit,
        sample=args.sample,
        seed=args.seed,
    )

    if missing:
        print(
            "Aviso: estos repositorios de --only no están en la lista: "
            + ", ".join(missing),
            file=sys.stderr,
        )

    verbose = not args.quiet
    if verbose:
        print(
            f"Repositorios: {len(repositories)} disponibles; "
            f"{len(selected)} seleccionados."
        )

    if not selected:
        print(
            "No quedó ningún repositorio después de aplicar los filtros.",
            file=sys.stderr,
        )
        return 2

    try:
        repository_dirs = {
            repo: repository_directory(issues_dir, repo) for repo in selected
        }
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    issues_csv_path = (
        Path(args.issues_csv)
        if args.issues_csv
        else issues_dir / DEFAULT_ISSUES_CSV_NAME
    )
    errors_file_path = (
        Path(args.errors_file)
        if args.errors_file
        else DEFAULT_ERRORS_FILE
    )

    try:
        error_entries = load_error_entries(errors_file_path)
    except OSError as exc:
        print(
            f"  aviso: no se pudo leer "
            f"{display_output_path(errors_file_path)}: {exc}",
            file=sys.stderr,
        )
        error_entries: dict[str, tuple[str, int, str]] = {}

    if args.dry_run:
        for repo in selected:
            repo_dir = repository_dirs[repo]
            detail = ""
            if args.resume:
                download, reason = resume_decision(
                    repo_dir, repo, error_entries
                )
                action = "descargar" if download else "omitir"
                detail = f" [{action}: {reason}]"
            print(
                f"{repo} -> {display_output_path(repo_dir / RAW_DIR_NAME)}/"
                f"{detail}"
            )
        first_csv = csv_part_paths(issues_csv_path, 1)[0]
        print(
            f"CSV de issues -> {display_output_path(first_csv)} "
            f"(partes de hasta {MAX_CSV_DATA_ROWS} filas)"
        )
        print(
            f"Registro de errores de lectura -> "
            f"{display_output_path(errors_file_path)}"
        )
        return 0

    api = build_api(args)
    if not api.authenticated:
        print(
            "Aviso: sin GITHUB_TOKEN el límite es 60 peticiones/hora; "
            "puede no alcanzar para todos los repositorios.",
            file=sys.stderr,
        )

    total_pages = 0
    total_items = 0
    total_prs = 0
    processed = 0
    skipped = 0
    errors: list[tuple[str, str]] = []
    read_errors: list[tuple[str, int, str]] = []
    csv_issues = 0
    csv_files: list[Path] = []

    try:
        for position, repo in enumerate(selected, 1):
            if verbose:
                print(f"[{position}/{len(selected)}] {repo}")

            if args.resume:
                download, reason = resume_decision(
                    repository_dirs[repo], repo, error_entries
                )
                if not download:
                    skipped += 1
                    if verbose:
                        print(f"    omitido: {reason}")
                    continue
                if verbose and reason != "sin descarga previa":
                    print(f"    {reason}")

            try:
                pages, raw_items, pull_requests, _ = fetch_repository(
                    api,
                    repo,
                    issues_dir,
                    max_pages=args.max_pages,
                    verbose=verbose,
                    resume=args.resume,
                )
            except AuthenticationError:
                raise
            except Exception as exc:  # seguimos con el resto de repositorios
                original = getattr(exc, "original", exc)
                pages_read = int(getattr(exc, "pages", 0))
                print(f"  error: {original}", file=sys.stderr)
                errors.append((repo, str(original)))
                write_fetch_state(
                    repository_dirs[repo],
                    "error",
                    pages=pages_read,
                    message=str(original),
                )
                if is_incomplete_read(original):
                    message = str(original)
                    read_errors.append((repo, pages_read, message))
                    error_entries[repo.casefold()] = (
                        repo,
                        pages_read,
                        message,
                    )
                else:
                    error_entries.pop(repo.casefold(), None)
                continue

            # Si el repositorio se leyó bien, su error anterior ya no aplica.
            error_entries.pop(repo.casefold(), None)
            total_pages += pages
            total_items += raw_items
            total_prs += pull_requests
            processed += 1
    finally:
        try:
            write_error_log(errors_file_path, error_entries)
        except OSError as exc:
            print(
                f"  aviso: no se pudo escribir "
                f"{display_output_path(errors_file_path)}: {exc}",
                file=sys.stderr,
            )

        try:
            csv_issues, csv_files = write_issues_csv(issues_dir, issues_csv_path)
        except OSError as exc:
            print(
                f"  aviso: no se pudo escribir "
                f"{display_output_path(issues_csv_path)}: {exc}",
                file=sys.stderr,
            )

    if verbose:
        print()
        print(f"Repositorios procesados: {processed}")
        if skipped:
            print(f"Repositorios omitidos (ya descargados): {skipped}")
        print(f"Páginas crudas: {total_pages}")
        print(f"Elementos descargados: {total_items} ({total_prs} PRs)")
        print(f"Salida: {display_output_path(issues_dir)}/{{dueño}}/{{repo}}/raw/")
        if csv_files:
            first_csv = display_output_path(csv_files[0])
            if len(csv_files) == 1:
                print(f"CSV de issues: {first_csv} ({csv_issues} issues)")
            else:
                last_csv = display_output_path(csv_files[-1])
                print(
                    f"CSV de issues: {first_csv} ... {last_csv} "
                    f"({csv_issues} issues en {len(csv_files)} archivos)"
                )
        if read_errors:
            print(
                f"Errores de lectura (IncompleteRead): {len(read_errors)} "
                f"-> {display_output_path(errors_file_path)}"
            )

    if errors:
        print(f"Repositorios con error: {len(errors)}", file=sys.stderr)
        for repo, message in errors:
            print(f"  - {repo}: {message}", file=sys.stderr)
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Descarga los issues de uno o varios repositorios en bruto, por "
            "páginas, los guarda en issues/{dueño}/{repo}/raw/ y genera un "
            "CSV índice dividido en issues_1.csv, issues_2.csv, etc. (máximo "
            "10.000 filas de datos por archivo). El parseo y el filtrado los "
            "hace repo_filter_issues.py."
        )
    )
    parser.add_argument(
        "--repos-file",
        help=(
            "JSON generado por repo_search_agentic.py o texto con owner/repo "
            "por línea. Si se omiten --repos-file, --csv y --repo, se lee repos.json."
        ),
    )
    parser.add_argument(
        "--csv",
        metavar="ARCHIVO.csv",
        help=(
            "Leer los repositorios desde un CSV (por ejemplo, "
            "repo_list/repos_with_tool.csv). Reconoce repo_full_name, "
            "owner+repo, URL o cualquier columna indicada con --csv-column."
        ),
    )
    parser.add_argument(
        "--csv-column",
        metavar="COLUMNA",
        help="Columna del CSV a usar como repositorio (por defecto: detección automática)",
    )
    parser.add_argument(
        "--repo",
        action="append",
        default=[],
        metavar="OWNER/REPO",
        help=(
            "Consultar este repositorio (repetible). Si se indica, no se carga "
            "repos.json salvo que también pases --repos-file o --csv."
        ),
    )
    parser.add_argument(
        "--only",
        action="append",
        default=[],
        metavar="OWNER/REPO",
        help="Incluir solo este repositorio de la lista (repetible)",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="OWNER/REPO",
        help="Excluir este repositorio (repetible)",
    )
    parser.add_argument(
        "--org",
        action="append",
        default=[],
        metavar="OWNER",
        help="Incluir solo repositorios de esta organización/usuario (repetible)",
    )
    parser.add_argument(
        "--start",
        type=int,
        metavar="N",
        help=(
            "Primer repositorio de la lista filtrada, contando desde 1 "
            "(inclusive)"
        ),
    )
    parser.add_argument(
        "--end",
        type=int,
        metavar="N",
        help=(
            "Último repositorio de la lista filtrada, contando desde 1 "
            "(inclusive)"
        ),
    )
    parser.add_argument(
        "--limit",
        type=int,
        help="Procesar como máximo N repositorios después de filtrar",
    )
    parser.add_argument(
        "--sample",
        type=int,
        help="Elegir al azar N repositorios después de filtrar",
    )
    parser.add_argument(
        "--seed",
        type=int,
        help="Semilla para que --sample sea reproducible",
    )
    parser.add_argument(
        "--issues-dir",
        default=str(ISSUES_DIR),
        metavar="DIR",
        help="Carpeta base de salida (por defecto: issues/)",
    )
    parser.add_argument(
        "--issues-csv",
        metavar="ARCHIVO.csv",
        help=(
            "Ruta base del CSV índice de issues con repo_owner, repo_name, "
            "id_issue y link_issue. Se escribe en partes de hasta 10.000 filas "
            "como issues_1.csv, issues_2.csv, etc. "
            "(por defecto: <issues-dir>/issues.csv)"
        ),
    )
    parser.add_argument(
        "--errors-file",
        default=str(DEFAULT_ERRORS_FILE),
        metavar="ARCHIVO.txt",
        help=(
            "Registro de repositorios que fallan al leer páginas por "
            "IncompleteRead, con el número de páginas leídas y el mensaje. "
            f"(por defecto: {display_output_path(DEFAULT_ERRORS_FILE)})"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Mostrar la selección y las rutas de salida sin llamar a la API",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=0,
        help="Máximo de páginas de 100 issues por repo; 0 = sin límite",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help=(
            "Reanudar una ejecución cortada: omite los repositorios ya "
            "descargados por completo, reintenta los que tienen .raw.tmp o "
            "errores previos y continúa las páginas parciales"
        ),
    )
    parser.add_argument(
        "--token",
        help="Token de GitHub. Si se omite, se usa GITHUB_TOKEN/GH_TOKEN "
        "del entorno o del archivo .env",
    )
    parser.add_argument(
        "--env-file",
        help="Archivo .env desde el que leer GITHUB_TOKEN (por defecto: ./.env)",
    )
    parser.add_argument("--quiet", action="store_true", help="Oculta mensajes de progreso")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    if not args.dry_run:
        try:
            load_and_report_token(args)
        except FileNotFoundError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

    try:
        return int(command_fetch_issues(args))
    except AuthenticationError as exc:
        print(f"Error de autenticación: {exc}", file=sys.stderr)
        print(
            "Revisá el token en .env o en las variables GITHUB_TOKEN/GH_TOKEN.",
            file=sys.stderr,
        )
        return 2
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInterrumpido.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
