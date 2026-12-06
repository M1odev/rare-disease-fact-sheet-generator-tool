# Rare Disease Fact Sheet Tool

A standalone, source-grounded fact-sheet generator for a website RAG agent. It creates PDF briefs, caches versioned sheets, and returns a review link. Every new version is marked **needs human review**.

## Agent tool contract

Call POST /tool/fact-sheet from the RAG backend. Keep the tool token on your website's server; do not put it in browser code.

The repository includes agent_tool_schema.json in OpenAI function-tool format. Register that tool in the website RAG model, then have its server-side tool handler POST the function arguments to /tool/fact-sheet with Authorization: Bearer <FACTSHEET_TOOL_TOKEN>. Return the JSON response to the model/UI; the review_url points to the reviewer workflow.

Example JSON request:

    {
      "disease": "Example disease",
      "sources": [
        {
          "title": "Clinical overview",
          "url": "https://example.org/clinical-overview",
          "excerpt": "A retrieved passage that supports the fact sheet..."
        }
      ],
      "content": {
        "At a glance": "A short, source-supported overview.",
        "Common features": "A concise description of features in the supplied sources.",
        "Diagnosis": "A concise description of diagnosis in the supplied sources.",
        "Care and support": "A concise description of care and support in the supplied sources."
      }
    }

The content field is optional. If omitted, the tool asks the configured OpenAI-compatible model to draft the four sections from the supplied excerpts and the local disease database record only. If the disease is already cached, the latest sheet is returned with cache_hit=true. The database's canonical name and synonyms (including abbreviations) are matched automatically and resolve to the same cached sheet. Set force_regenerate=true to create a new version. A new version is not human-approved.

The JSON response includes pdf_url, review_url, version_id, sources, database_context (when matched), compendium_url, cache_hit, and review_status. The RAG response can show the PDF and link to /review/<slug>.

## Run locally

    python3 -m venv .venv
    . .venv/bin/activate
    pip install -r requirements.txt
    python app.py

Open http://127.0.0.1:8010/review. The service stores version metadata in fact_sheets/index.sqlite3 and PDFs in fact_sheets/.

For AI drafting, set API_KEY, AI_SERVER_URL (defaults to https://api.openai.com/v1), and optionally AI_TEXT_MODEL before starting the server. Without an API key, provide all four content sections in the tool request.

## Disease database

The generator reads the original `share_v0` SQLite database in read-only mode from `data/rare_disease_db.sqlite`. The downloaded source database is kept locally and ignored by Git because it is about 230 MB. Set `FACTSHEET_DISEASE_DB` to another path if needed. The database lookup uses exact canonical names, database IDs, and exact synonyms; it supplies the full disease row plus linked genes, synonyms, advocacy organizations, and clinical-trial records to the drafting model. Matching records receive a direct CompendiumDB disease link in the PDF and review screen. Set `FACTSHEET_COMPENDIUM_URL_BASE` if the viewer domain changes. If the database is missing or has no exact match, the caller's retrieved RAG excerpts are used as the source of truth. If neither a database match nor source excerpts exist, generation stops with a clear error.

For any matching disease, `sources` may be omitted. RAG excerpts remain useful for extra, current detail but must be passed as `{title, url, excerpt}` objects. A matching local database record is saved with each generated version so reviewers can see what the model used.

For a website deployment, set FACTSHEET_TOOL_TOKEN and FACTSHEET_REVIEW_TOKEN (at least 24 characters), serve behind HTTPS, and bind only inside a trusted network. The tool token authenticates RAG calls. The separate reviewer token protects regeneration and review-status changes. New sheets are never automatically approved.

## API

- GET /health — service health
- POST /tool/fact-sheet — cached lookup or creation for the RAG tool
- GET /api/sheets/{slug} — latest version and review status
- GET /api/sheets/{slug}/history — version list
- GET /api/sheets/{slug}/pdf/{version_id} — inline PDF
- POST /api/sheets/{slug}/regenerate — creates a new, unreviewed version
- POST /api/sheets/{slug}/review — records a human review decision

The review/regeneration page is a first-class part of the tool. It shows cited sources next to the PDF, lets a reviewer inspect prior versions, regenerate from stored sources, and record approval.

Reviewers can edit the four section fields before regenerating. If the copy is unchanged, regeneration uses the configured AI model and the reviewer's instructions; when copy has been edited, the tool renders that edit as a new version.

## Output design

The PDF is a single-page overview with four scannable cards, a relevant medical illustration, and a clickable link to the disease record in CompendiumDB. Retrieved source excerpts remain visible in the reviewer interface, rather than being printed as a works-cited page. The original project's 14-image library is in `images/`; `choose_illustration` selects a broad topic-matched image from the disease name and linked database fields. Attribution and license notes are in `images/ATTRIBUTION.md`.

## Cached sheets

Generated PDFs and their SQLite records are stored in fact_sheets/. The newest version is used on cache hits. The folder is the persistent cache location. The PDF files and SQLite index are runtime data and are ignored by Git.

## Source extraction

The generator was extracted from M1odev/rare_disease_compendiumDB, branch user-auditing-with-fact-sheet-generator. It uses the source project's `share_v0` SQLite database as its primary structured disease context and accepts source excerpts from the caller's RAG retrieval as supporting context. It does not scrape arbitrary webpages or invent a source record.

Run the offline checks with python -m unittest -v.

