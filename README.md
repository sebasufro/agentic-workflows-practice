# agentic-workflows-practice

Herramientas para estudiar el uso de GitHub Agentic Workflows (`gh-aw`):

- [`scripts/repo_search_agentic.py`](scripts/repo_search_agentic.py): descubre
  repositorios que usan `gh-aw` y genera `repos.json`. Con `--all-results`
  reparte la búsqueda por tamaño de archivo para superar el tope de 1.000
  resultados de Code Search; `--include-forks` suma forks y `--merge`
  acumula con un JSON anterior. Con `--issues-pages N` conserva solo los que
  tienen N o más páginas de issues.
- [`scripts/repo_scan_actions.py`](scripts/repo_scan_actions.py): empareja
  `.md` ↔ `.lock.yml` y genera reportes Markdown de ejecuciones.
  Ver [instrucciones](scripts/README.md).
- [`scripts/repo_fetch_issues.py`](scripts/repo_fetch_issues.py): descarga los
  issues de uno o varios repositorios (`repos.json`, `--repo`, `--csv`, filtros)
  en bruto, página por página, guarda las respuestas crudas en
  `issues/{dueño}/{repo}/raw/` y genera un CSV índice dividido en
  `issues/issues_1.csv`, `issues_2.csv`, etc. (`repo_owner`, `repo_name`,
  `id_issue`, `link_issue`; máximo 10.000 filas por archivo). Los repositorios
  que fallan al leer páginas por `IncompleteRead` se anotan en
  `repo_list/repo_errors.txt`. Con `--start` y `--end` se puede procesar solo un
  rango de la lista (posiciones 1-based, inclusive) y con `--resume` se reanuda
  una ejecución cortada: omite los repositorios ya descargados y continúa los
  que quedaron con `.raw.tmp`.
- [`scripts/repo_filter_issues.py`](scripts/repo_filter_issues.py): separa los
  issues de las páginas crudas en `issues/{dueño}/{repo}/issues/issue_{número}.json`,
  guarda copias de solo los issues de `gh-aw` en
  `filtered_issues/{dueño}/{repo}/issues/` y genera
  `filtered_issues/filtered_issues_1.csv`, `filtered_issues_2.csv`, etc. (máximo
  10.000 filas por archivo). El CSV usa el mismo formato compacto que
  `repo_fetch_issues.py` (`repo_owner`, `repo_name`, `id_issue`, `link_issue`) y
  agrega `salida` y `coincidencias`; con `--full-csv` conserva todas las columnas.
  Filtra solo título, descripción y etiquetas; las keywords se pueden reemplazar
  con `--keywords` (por ejemplo, `scripts/keywords.csv`). Sin consultar la API.
  Ver [instrucciones](scripts/README.md).
- [`scripts/repo_analyze_issues.py`](scripts/repo_analyze_issues.py): clasifica
  los issues filtrados por origen (automático de `gh-aw` o humano), tipo de
  problema, causa probable y resolución. Genera `analysis/issues_enriched.csv`
  y `analysis/summary.md`. Ver [instrucciones](scripts/README.md).
- [`scripts/repo_split_tool_usage.py`](scripts/repo_split_tool_usage.py): lee un
  CSV de repositorios y separa los que usan la herramienta de los que no según
  `tool_usage_detected`, generando `repo_list/repos_with_tool.csv`. Ver
  [instrucciones](scripts/README.md).

```bash
# Opción A: crear .env en la raíz con GITHUB_TOKEN=ghp_...
# Opción B: export GITHUB_TOKEN=ghp_...
python scripts/repo_search_agentic.py
# Superar el tope de 1.000 resultados y sumar forks
python scripts/repo_search_agentic.py --all-results --include-forks
# Alternativa: solo repositorios con 100+ páginas de issues
python scripts/repo_search_agentic.py --issues-pages 100
python scripts/repo_scan_actions.py repo PowerShell/vscode-powershell --runs 100

# Descargar todos los issues de repos.json, una carpeta por repositorio
python scripts/repo_fetch_issues.py --repos-file repos.json

# O solamente un repositorio / una cantidad limitada
python scripts/repo_fetch_issues.py --repo PowerShell/vscode-powershell
python scripts/repo_fetch_issues.py --repos-file repos.json --limit 10

# Repositorios desde un CSV cualquiera
python scripts/repo_fetch_issues.py --csv repo_list/repos_with_tool.csv

# Separar los issues de raw/ en JSON individuales y filtrarlos
python scripts/repo_filter_issues.py

# Usar una lista de keywords propia
python scripts/repo_filter_issues.py --keywords scripts/keywords.csv

# Analizar los issues filtrados y generar reportes en analysis/
python scripts/repo_analyze_issues.py

# Separar los repositorios que usan la herramienta de los que no
python scripts/repo_split_tool_usage.py

# Elegir un subconjunto antes de gastar llamadas (quitar --dry-run para ejecutar)
python scripts/repo_scan_actions.py batch --repos-file repos.json --org PowerShell --limit 5 --dry-run
```
