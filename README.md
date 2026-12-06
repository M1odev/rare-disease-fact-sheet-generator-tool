# Rare Disease Fact Sheets

Rare Disease Fact Sheets is a small Python web app and PDF generator for creating, reviewing, and sharing illustrated fact sheets about rare diseases. It includes a searchable disease catalog backed by a bundled SQLite database, a browser based review interface, and a command friendly agent endpoint on the `agent-tool` branch.

Newly generated sheets are drafts and require human review. The project is intended as an informational resource and does not provide medical advice.

## Features

- Search and browse the bundled rare disease catalog by disease name, synonym, or ORPHA identifier.
- Reuse a cached sheet when one already exists, or generate a new version.
- Produce one page PDFs with four sections: At a glance, Common features, Diagnosis, and Care and support.
- Create source grounded copy from the local disease database and optional retrieved excerpts.
- Make a separate model call for the visual design. It selects among three programmatically drawn layouts and chooses an accessible tint for the large colored panels. Recent use is balanced across layouts.
- Select a relevant medical illustration from 40 curated NIH BioArt entries. Original SVG vectors, PNG renders, and license notes are in `images/`.
- Review and edit generated copy, regenerate with instructions, browse prior versions, and mark versions as human reviewed.
- Use light or dark mode in the review site.
- Automatically retry once when section validation or PDF layout reports that copy does not fit, sending the specific error back to the copy model.
- Reuse generated PDFs and review history stored in the local `fact_sheets/` directory.

## Repository branches

- `main` contains the standalone catalog and fact sheet review website.
- `agent-tool` contains the same website plus an authenticated `POST /tool/fact-sheet` endpoint and the JSON function schema in `agent_tool_schema.json` for an external tool caller.

The branch-specific agent endpoint is optional. Both branches can run as the standalone review website.

## Requirements

- Python 3.10 or later
- A compatible OpenAI API key configured as a server-side secret for generation. The standalone demo also uses an access code to protect generation and review changes.
- Internet access from the app server to the selected model API when generating a new sheet

## Quick start

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python app.py
```

Open <http://127.0.0.1:8010>. On first launch, the compressed database bundle at `data/rare_disease_db.sqlite.gz` is expanded to `data/rare_disease_db.sqlite`.

The standalone review page does not collect an API key. It sends generation requests to the server, which uses its configured provider credentials. Use HTTPS and a private access code when sharing the demo.

## Configuration

Configuration is read from process environment variables. Copy `.env.example` to `.env` if you use a local environment loader, or export variables directly in your shell or hosting platform. Never commit real keys or tokens.

| Variable | Purpose | Default |
| --- | --- | --- |
| `FACTSHEET_HOST` | Server bind address | `0.0.0.0` |
| `FACTSHEET_PORT` | Server port | `8010` |
| `FACTSHEET_DIR` | Generated PDFs and review-history database | `fact_sheets/` |
| `FACTSHEET_DISEASE_DB` | Disease catalog SQLite file | `data/rare_disease_db.sqlite` |
| `FACTSHEET_COMPENDIUM_URL_BASE` | Base URL used for disease links on PDFs | CompendiumDB viewer URL |
| `AI_SERVER_URL` | OpenAI compatible API base URL | `https://api.openai.com/v1` |
| `AI_TEXT_MODEL` | Default model for copy and design calls | `gpt-4o-mini` |
| `AI_TIMEOUT_SECONDS` | Model request timeout | `120` |
| `API_KEY` | Server-side provider key used for copy and design calls | Not set |
| `DEMO_ACCESS_TOKEN` | Bearer code required for generation, regeneration, and review updates on the standalone app | Not set |

Set `API_KEY` and `DEMO_ACCESS_TOKEN` as private environment secrets on the standalone service. Share the demo access code with invited reviewers; the provider key stays on the server. The `agent-tool` branch instead uses `API_KEY` and `FACTSHEET_TOOL_TOKEN` for its authenticated agent endpoint.

## HTTP API

Both branches provide these routes:

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/` | Review website |
| `GET` | `/api/diseases?q=&offset=&limit=` | Search the disease catalog; maximum 100 results per page |
| `POST` | `/api/diseases/{disease_id}/sheet` | Return a cached sheet or generate one; requires the demo access code |
| `GET` | `/api/sheets/{slug}/history` | List saved versions |
| `GET` | `/api/sheets/{slug}/version/{version_id}` | Read a version |
| `GET` | `/api/sheets/{slug}/pdf/{version_id}` | View or download its PDF |
| `POST` | `/api/sheets/{slug}/regenerate` | Create a new version; requires the demo access code |
| `POST` | `/api/sheets/{slug}/review` | Save human review status; requires the demo access code |

The `agent-tool` branch additionally provides:

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/tool/fact-sheet` | Authenticated function endpoint to look up or generate a sheet |

Its request schema is in `agent_tool_schema.json`. The endpoint returns sheet details and links for review. Existing cached sheets can be served without another model call; each new version remains marked as needing human review.

## Data and generated files

`data/rare_disease_db.sqlite.gz` is a compact database bundle derived from the Rare Disease Compendium database. It includes the disease records and linked synonyms, genes, advocacy organization records, and disease level trial summaries used by this generator. It omits full trial records and unrelated tables to keep the bundle small. The app expands it on startup when the uncompressed database is missing.

To build a new compact bundle from a separate source database:

```sh
FACTSHEET_SOURCE_DB=/path/to/source.sqlite python scripts/build_compact_db.py
```

The script writes `data/rare_disease_compact.sqlite` and `data/rare_disease_db.sqlite.gz`; it does not overwrite the input database.

Generated PDFs, version history, and review state live in `fact_sheets/`. This directory is ignored by Git apart from its `.gitkeep` placeholder. For a hosted deployment, mount persistent storage at this path if sheets must survive restarts or be shared across app instances. The disease database and generated sheet store are separate: the bundled SQLite catalog is read by the generator, while the `fact_sheets/index.sqlite3` database tracks generated versions and reviews.

## Project layout

```text
app.py                       HTTP server and JSON API
factsheet_tool.py            Database lookup, model calls, PDF rendering, and cache
review.html                  Search, preview, edit, and review interface
agent_tool_schema.json       Agent function schema (agent-tool branch)
data/rare_disease_db.sqlite.gz  Compact disease catalog bundle
images/                      Medical illustrations and attribution notes
scripts/build_compact_db.py  Compact database builder
fact_sheets/                 Local generated PDFs and review database (Git ignored)
```

## Testing and checks

The `agent-tool` branch includes generator tests in `test_factsheet_tool.py`. Run them with:

```sh
python -m unittest test_factsheet_tool.py
```

The app can also be checked without generating a sheet by opening the review page and searching the catalog. Model generation requires a valid provider key.

## Image credits

The selected NIH BioArt assets and their source/license details are documented in [`images/ATTRIBUTION.md`](images/ATTRIBUTION.md). Review those terms before redistributing or adapting the artwork.
