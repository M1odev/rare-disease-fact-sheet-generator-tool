"""Build the small fact-sheet database bundle from the original source SQLite."""
from __future__ import annotations

import gzip
import os
import shutil
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = Path(os.environ.get("FACTSHEET_SOURCE_DB", ROOT / "data" / "source_rare_disease_db.sqlite"))
DEST = Path(os.environ.get("FACTSHEET_COMPACT_DB_OUT", ROOT / "data" / "rare_disease_compact.sqlite"))
TEMP = DEST.with_suffix(".building.sqlite")
BUNDLE = Path(os.environ.get("FACTSHEET_BUNDLE_OUT", ROOT / "data" / "rare_disease_db.sqlite.gz"))


def main() -> None:
    if not SOURCE.is_file():
        raise SystemExit(f"Source SQLite database not found: {SOURCE}")
    TEMP.unlink(missing_ok=True)
    conn = sqlite3.connect(TEMP)
    uri = f"file:{SOURCE.resolve()}?mode=ro"
    conn.execute("ATTACH DATABASE ? AS src", (uri,))
    statements = [
        "CREATE TABLE disease AS SELECT * FROM src.disease",
        "CREATE TABLE disease_synonym AS SELECT disease_id,synonym,source FROM src.disease_synonym",
        "CREATE TABLE disease_gene AS SELECT disease_id,gene_symbol,gene_name,association,status,hgnc,omim_gene FROM src.disease_gene",
        "CREATE TABLE advocacy_link AS SELECT disease_id,org_id FROM src.advocacy_link",
        "CREATE TABLE advocacy_org AS SELECT org_id,org_name,url,country,scope,note FROM src.advocacy_org",
    ]
    for statement in statements:
        conn.execute(statement)
    for statement in (
        "CREATE INDEX disease_name_idx ON disease(name COLLATE NOCASE)",
        "CREATE INDEX disease_orpha_idx ON disease(orpha_code)",
        "CREATE INDEX disease_synonym_text_idx ON disease_synonym(synonym COLLATE NOCASE)",
        "CREATE INDEX disease_synonym_id_idx ON disease_synonym(disease_id)",
        "CREATE INDEX disease_gene_id_idx ON disease_gene(disease_id)",
        "CREATE INDEX advocacy_link_id_idx ON advocacy_link(disease_id)",
    ):
        conn.execute(statement)
    conn.execute("DETACH DATABASE src")
    conn.commit()
    conn.execute("VACUUM")
    conn.close()
    TEMP.replace(DEST)
    with DEST.open("rb") as source, BUNDLE.open("wb") as output:
        with gzip.GzipFile(filename="", mode="wb", fileobj=output, compresslevel=9, mtime=0) as compressed:
            shutil.copyfileobj(source, compressed, length=1024 * 1024)
    print(f"Bundled {DEST.stat().st_size:,} byte SQLite file as {BUNDLE.stat().st_size:,} bytes.")


if __name__ == "__main__":
    main()
