# Local disease database

Place the original `share_v0` database at `data/rare_disease_db.sqlite` before running the tool. The generator opens this file read-only and does not modify it.

The source database is distributed through Git LFS in the original project. It is deliberately excluded from this repository because it is about 229 MiB; keep a local copy or provision it separately in the website deployment and set `FACTSHEET_DISEASE_DB` to its path.

Expected SHA-256 for the database used during development:

`bcef1abda759e62bdff879c1219ad9dc4980e33c57f17fc9f66dcc72b4755097`

If the file is missing, the tool falls back to exact source excerpts supplied by the RAG caller. See the root README for lookup behavior and setup.