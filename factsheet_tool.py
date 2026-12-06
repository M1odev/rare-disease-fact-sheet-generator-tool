"""Grounded rare-disease fact-sheet generation and review workflow.

The calling RAG system supplies retrieved source excerpts and, optionally,
draft section copy. Generated PDFs are cached by normalized disease name.
Every new version starts as pending human review.
"""
from __future__ import annotations

import json
import hashlib
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader, simpleSplit
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen.canvas import Canvas

ROOT = Path(__file__).resolve().parent
SHEET_DIR = Path(os.environ.get("FACTSHEET_DIR", ROOT / "fact_sheets")).resolve()
DB_PATH = Path(os.environ.get("FACTSHEET_DB", SHEET_DIR / "index.sqlite3")).resolve()
DISEASE_DB_PATH = Path(os.environ.get("FACTSHEET_DISEASE_DB", ROOT / "data" / "rare_disease_db.sqlite")).resolve()
DISEASE_DB_REPO_URL = "https://github.com/M1odev/share_v0"
COMPENDIUM_URL_BASE = os.environ.get("FACTSHEET_COMPENDIUM_URL_BASE", "https://rare-disease-compendiumdb-viewer.vercel.app/#/disease/")
IMAGE_DIR = ROOT / "images"
SECTIONS = ("At a glance", "Common features", "Diagnosis", "Care and support")
MAX_SOURCES = 12
MAX_SOURCE_CHARS = 4000
MAX_INSTRUCTIONS = 2000
MAX_SECTION_CHARS = 360
TEMPLATES = {
    "editorial": "Clinical snapshot",
    "systems-map": "Systems map",
    "patient-pathway": "Patient pathway",
}

NAVY = colors.HexColor("#142B45")
TEAL = colors.HexColor("#1D7A78")
MINT = colors.HexColor("#E7F3EF")
INK = colors.HexColor("#243746")
MUTED = colors.HexColor("#627482")
PAPER = colors.HexColor("#F6F8F7")
CORAL = colors.HexColor("#D97861")
WHITE = colors.white

PANEL_THEMES = {
    "ocean": {"color": "#285A72", "label": "Ocean"},
    "evergreen": {"color": "#2F6256", "label": "Evergreen"},
    "indigo": {"color": "#464D78", "label": "Indigo"},
    "plum": {"color": "#624D70", "label": "Plum"},
    "slate": {"color": "#3B556B", "label": "Slate"},
    "terracotta": {"color": "#7C5149", "label": "Terracotta"},
    "teal": {"color": "#286766", "label": "Teal"},
    "cobalt": {"color": "#315A7A", "label": "Cobalt"},
}

LEGACY_BACKGROUND_THEMES = {
    "classic": {"color": "#F6F8F7", "label": "Classic"},
    "sage": {"color": "#EEF5EF", "label": "Sage"},
    "sky": {"color": "#EEF4FA", "label": "Sky"},
    "lavender": {"color": "#F2EFF8", "label": "Lavender"},
    "rose": {"color": "#FAEFED", "label": "Rose"},
    "sand": {"color": "#F7F2E8", "label": "Sand"},
    "aqua": {"color": "#EAF4F3", "label": "Aqua"},
    "peach": {"color": "#FBF0E7", "label": "Peach"},
    "mint": {"color": "#EDF6F2", "label": "Mint"},
}

LEGACY_THEME_MAP = {
    "classic": "ocean", "sage": "evergreen", "sky": "cobalt",
    "lavender": "indigo", "rose": "terracotta", "sand": "slate",
    "aqua": "teal", "peach": "terracotta", "mint": "evergreen",
}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_api_base_url(value: str | None) -> str:
    base = (value or os.environ.get("AI_SERVER_URL", "https://api.openai.com/v1")).strip().rstrip("/")
    if len(base) > 300:
        raise ValueError("Provider endpoint must be 300 characters or fewer.")
    try:
        parsed = urlsplit(base)
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("Enter a valid provider endpoint URL.") from exc
    if (parsed.scheme.lower() != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment):
        raise ValueError("Provider endpoint must be an HTTPS base URL without credentials, query, or fragment.")
    return base


def normalize_model_name(value: str | None) -> str:
    model = (value or os.environ.get("AI_TEXT_MODEL", "gpt-4o-mini")).strip()
    if not model or len(model) > 120:
        raise ValueError("Model name must be between 1 and 120 characters.")
    return model


def normalize_theme(value: Any = None, disease: str = "") -> dict[str, str]:
    """Choose a contrast-safe tint for the major blue panels, never the page paper."""
    aliases = {"green": "evergreen", "blue": "ocean", "purple": "indigo",
               "pink": "terracotta", "warm": "terracotta"}
    name = ""
    if isinstance(value, dict):
        name = str(value.get("name") or value.get("theme") or value.get("panel_tint") or "").strip().casefold()
    elif isinstance(value, str):
        name = value.strip().casefold()
    name = aliases.get(name, name)
    name = LEGACY_THEME_MAP.get(name, name)
    if name not in PANEL_THEMES:
        options = sorted(PANEL_THEMES)
        name = options[int.from_bytes(hashlib.sha256(disease.casefold().encode()).digest()[:2], "big") % len(options)]
    return {"name": PANEL_THEMES[name]["label"], "color": PANEL_THEMES[name]["color"]}


def normalize_legacy_background(value: Any, disease: str = "") -> dict[str, str]:
    """Keep the original appearance label for PDFs created before panel tints."""
    name = str(value.get("name") or value.get("theme") or "").strip().casefold() if isinstance(value, dict) else ""
    color = str(value.get("color") or value.get("background_tint") or "").strip() if isinstance(value, dict) else ""
    if name in LEGACY_BACKGROUND_THEMES:
        return {"name": LEGACY_BACKGROUND_THEMES[name]["label"], "color": LEGACY_BACKGROUND_THEMES[name]["color"]}
    if re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        rgb = tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))
        if min(rgb) >= 225 and max(rgb) - min(rgb) <= 55:
            return {"name": name[:24].title() if name else "Custom Tint", "color": color.upper()}
    return {"name": "Classic", "color": LEGACY_BACKGROUND_THEMES["classic"]["color"]}


def slugify(value: str) -> str:
    value = re.sub(r"[^a-z0-9]+", "-", value.casefold()).strip("-")
    if not value:
        raise ValueError("Disease name must contain letters or numbers.")
    return value[:80]


def normalize_sources(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list) or not value:
        raise ValueError("Provide at least one retrieved source with a title, URL, and excerpt.")
    if len(value) > MAX_SOURCES:
        raise ValueError(f"Provide at most {MAX_SOURCES} sources.")
    result = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("Each source must be an object.")
        title = str(item.get("title", "")).strip()[:120]
        url = str(item.get("url", "")).strip()[:250]
        excerpt = str(item.get("excerpt", "")).strip()[:MAX_SOURCE_CHARS]
        if not title or not excerpt:
            raise ValueError("Each source needs a title and a non-empty excerpt.")
        if url and not url.startswith(("https://", "http://")):
            raise ValueError("Source URLs must start with http:// or https://.")
        result.append({"title": title, "url": url, "excerpt": excerpt})
    return result


def normalize_content(value: Any) -> dict[str, str] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("content must be an object keyed by section name.")
    content = {}
    for key in SECTIONS:
        body = str(value.get(key, "")).strip()
        if not body:
            raise ValueError(f"content is missing the '{key}' section.")
        if len(body) > MAX_SECTION_CHARS:
            raise ValueError(f"The '{key}' section is too long ({MAX_SECTION_CHARS} characters maximum).")
        content[key] = body
    return content


def db() -> sqlite3.Connection:
    SHEET_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""CREATE TABLE IF NOT EXISTS sheets(
        version_id TEXT PRIMARY KEY, disease_name TEXT NOT NULL, slug TEXT NOT NULL,
        version INTEGER NOT NULL, pdf_name TEXT NOT NULL, content_json TEXT NOT NULL,
        sources_json TEXT NOT NULL, instructions TEXT NOT NULL DEFAULT '',
        state TEXT NOT NULL DEFAULT 'ready', human_reviewed INTEGER NOT NULL DEFAULT 0,
        reviewer TEXT, created_at TEXT NOT NULL, reviewed_at TEXT,
        database_context_json TEXT NOT NULL DEFAULT '{}',
        theme_json TEXT NOT NULL DEFAULT '{"name":"Classic","color":"#F6F8F7"}',
        template_name TEXT NOT NULL DEFAULT 'editorial',
        design_json TEXT NOT NULL DEFAULT '{}'
    )""")
    columns = {row[1] for row in conn.execute("PRAGMA table_info(sheets)")}
    if "database_context_json" not in columns:
        conn.execute("ALTER TABLE sheets ADD COLUMN database_context_json TEXT NOT NULL DEFAULT '{}'")
    if "theme_json" not in columns:
        conn.execute("ALTER TABLE sheets ADD COLUMN theme_json TEXT NOT NULL DEFAULT '{\"name\":\"Classic\",\"color\":\"#F6F8F7\"}'")
    if "template_name" not in columns:
        conn.execute("ALTER TABLE sheets ADD COLUMN template_name TEXT NOT NULL DEFAULT 'editorial'")
    if "design_json" not in columns:
        conn.execute("ALTER TABLE sheets ADD COLUMN design_json TEXT NOT NULL DEFAULT '{}'")
    conn.execute("CREATE INDEX IF NOT EXISTS sheets_by_slug ON sheets(slug, version DESC)")
    conn.execute("""CREATE TABLE IF NOT EXISTS sheet_aliases(
        alias_slug TEXT PRIMARY KEY, slug TEXT NOT NULL
    )""")
    return conn


def list_versions(slug: str) -> list[dict[str, Any]]:
    conn = db()
    rows = conn.execute("SELECT * FROM sheets WHERE slug=? ORDER BY version DESC", (slug,)).fetchall()
    conn.close()
    return [public_row(row) for row in rows]


def public_row(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    item = dict(row)
    item["sources"] = json.loads(item.pop("sources_json"))
    item["content"] = json.loads(item.pop("content_json"))
    item["database_context"] = json.loads(item.pop("database_context_json", "{}"))
    raw_theme = json.loads(item.pop("theme_json", "{}"))
    item["design"] = json.loads(item.pop("design_json", "{}"))
    if not isinstance(item["design"], dict):
        item["design"] = {}
    if item["design"].get("panel_tint"):
        item["theme"] = normalize_theme(item["design"]["panel_tint"], item.get("disease_name", ""))
    elif item["design"]:
        item["theme"] = normalize_theme(raw_theme, item.get("disease_name", ""))
    else:
        item["theme"] = normalize_legacy_background(raw_theme, item.get("disease_name", ""))
    item["template_name"] = item.get("template_name", "editorial")
    if item["template_name"] not in TEMPLATES:
        item["template_name"] = "editorial"
    item["template_label"] = TEMPLATES[item["template_name"]]
    item["human_reviewed"] = bool(item["human_reviewed"])
    item["pdf_url"] = f"/api/sheets/{item['slug']}/pdf/{item['version_id']}"
    item["review_url"] = "/"
    item["compendium_url"] = item["database_context"].get("compendium_url", "")
    return item


def choose_illustration(disease: str, context: dict[str, Any] | None) -> tuple[str, str]:
    """Choose a broad, relevant illustration from the curated BioArt set."""
    record = (context or {}).get("record", {})
    genes = (context or {}).get("genes", [])
    haystack = " ".join([disease, *(str(v) for v in record.values()),
                         *(str(s) for s in (context or {}).get("synonyms", [])),
                         *(str(g.get("gene_name", "")) for g in genes),
                         *(str(g.get("gene_symbol", "")) for g in genes)]).casefold()
    def choose(options: list[tuple[str, str]]) -> tuple[str, str]:
        seed = int.from_bytes(hashlib.sha256(disease.casefold().encode()).digest()[:2], "big")
        return options[seed % len(options)]

    rules = [
        (("bone", "skelet", "oste", "ossif", "fibrodysplasia", "cartilage"), [
            ("bioart_png/bioart-000208-human-arm-bones.png", "SKELETAL SYSTEM"),
            ("bioart_png/bioart-000244-human-upper-leg-bones.png", "SKELETAL SYSTEM"),
            ("bioart_png/bioart-000056-bone-marrow.png", "BONE MARROW"),
            ("bioart_png/bioart-000519-human-anatomy.png", "SKELETAL SYSTEM"),
        ]),
        (("mitochond",), [("DamagedMitochondria0001.png", "MITOCHONDRIA")]),
        (("retina", "retinal", "cone cell", "vision", "ocular", "eye", "macular"), [
            ("bioart_png/bioart-000210-human-cone-cell.png", "EYE"),
            ("bioart_png/bioart-000211-human-cone-cells.png", "EYE"),
            ("bioart_png/bioart-000728-retina-organoid.png", "RETINA"),
        ]),
        (("brain", "neuro", "cerebral", "leuko", "ataxia", "seizure", "epilep"), [
            ("bioart_png/bioart-000060-brain-lateral.png", "NERVOUS SYSTEM"),
            ("bioart_png/bioart-000197-healthy-neuron.png", "NEURON"),
            ("bioart_png/bioart-000424-pyramidal-neuron.png", "NEURON"),
            ("bioart_png/bioart-000065-cajal-retzius-cell.png", "NEURON"),
        ]),
        (("heart", "cardio", "myocard", "aortic"), [
            ("bioart_png/bioart-000228-human-heart.png", "HEART"),
            ("bioart_png/bioart-000519-human-anatomy.png", "CARDIOVASCULAR SYSTEM"),
        ]),
        (("kidney", "renal", "nephro", "ureter"), [("bioart_png/bioart-000229-human-kidney.png", "KIDNEY")]),
        (("lung", "pulmonary", "respiratory", "bronch"), [("bioart_png/bioart-000231-human-lungs.png", "LUNGS")]),
        (("liver", "hepatic"), [("bioart_png/bioart-000519-human-anatomy.png", "LIVER")]),
        (("pancrea", "insulin", "islet"), [("bioart_png/bioart-000239-human-pancreas.png", "PANCREAS")]),
        (("skin", "dermat", "epiderm", "collagen", "connective tissue"), [("bioart_png/bioart-000942-skin-cross-section.png", "SKIN")]),
        (("platelet", "thrombocyt", "coagulat", "clotting", "hemophilia", "haemophilia"), [("bioart_png/bioart-000415-platelet.png", "PLATELETS")]),
        (("blood", "anemia", "anaemia", "hematolog", "haematolog", "sickle", "thalassemia", "hemol", "haemol"), [
            ("bioart_png/bioart-000444-red-blood-cell.png", "BLOOD"),
            ("bioart_png/bioart-000445-red-blood-cell-lysed.png", "BLOOD"),
            ("bioart_png/bioart-000676-blood-smear.png", "BLOOD"),
        ]),
        (("immune", "immunodefic", "antibody", "lymphocyte", "t-cell", "b-cell"), [
            ("bioart_png/bioart-000252-immune-cell.png", "IMMUNE SYSTEM"),
            ("bioart_png/bioart-000253-immune-cells.png", "IMMUNE SYSTEM"),
            ("bioart_png/bioart-000173-generic-immune-cell.png", "IMMUNE SYSTEM"),
            ("bioart_png/bioart-000508-t-cell.png", "T CELL"),
            ("bioart_png/bioart-000785-apc-t-cell.png", "T CELL"),
            ("bioart_png/bioart-000069-cd8-t-cell.png", "T CELL"),
            ("bioart_png/bioart-000018-antibody-beige.png", "ANTIBODY"),
            ("bioart_png/bioart-000017-antibody.png", "ANTIBODY"),
        ]),
        (("cell death", "apoptos"), [("bioart_png/bioart-000071-cell-death.png", "CELLULAR PROCESS")]),
        (("lysosom", "storage disease"), [("Lysosomes0001.png", "CELLULAR PROCESS")]),
        (("golgi",), [("bioart_png/bioart-000627-disrupted-golgi.png", "CELLULAR PROCESS")]),
        (("gene", "genetic", "chromosom", "dna", "rna", "mutation", "protein", "molecular"), [
            ("bioart_png/bioart-000124-dna-strand.png", "GENETICS"),
            ("bioart_png/bioart-000126-dna-circle.png", "GENETICS"),
            ("bioart_png/bioart-000170-gene-mutation.png", "GENETICS"),
            ("bioart_png/bioart-000714-genes.png", "GENETICS"),
            ("bioart_png/bioart-000756-rare-gene.png", "GENETICS"),
            ("bioart_png/bioart-000117-diploid-chromosome.png", "CHROMOSOMES"),
            ("bioart_png/bioart-000194-haploid-chromosome.png", "CHROMOSOMES"),
            ("bioart_png/bioart-000551-xy-chromosomes.png", "CHROMOSOMES"),
            ("bioart_png/bioart-000119-chromosome-genes-highlighted.png", "CHROMOSOMES"),
            ("bioart_png/bioart-000452-rna.png", "RNA"),
        ]),
        (("virus", "viral", "infection"), [("EnvelopedVirus0001.png", "VIRAL")]),
    ]
    for terms, illustration in rules:
        if any(term in haystack for term in terms):
            if isinstance(illustration, list):
                return choose(illustration)
            return illustration
    return choose([
        ("bioart_png/bioart-000124-dna-strand.png", "GENETICS"),
        ("bioart_png/bioart-000519-human-anatomy.png", "HUMAN ANATOMY"),
        ("bioart_png/bioart-000756-rare-gene.png", "GENETICS"),
        ("bioart_png/bioart-000173-generic-immune-cell.png", "CELL"),
    ])


def compendium_url(context: dict[str, Any] | None) -> str:
    record = (context or {}).get("record", {})
    code = record.get("orpha_code") or record.get("disease_id")
    if not code:
        return ""
    identifier = str(code).strip()
    if not identifier.upper().startswith("ORPHA"):
        identifier = f"ORPHA:{identifier}"
    return COMPENDIUM_URL_BASE + quote(identifier, safe="")


def lookup_disease(disease: str) -> tuple[dict[str, Any] | None, list[str]]:
    """Read one exact disease record and its useful linked facts from the source DB."""
    if not DISEASE_DB_PATH.is_file():
        return None, []
    conn = sqlite3.connect(f"file:{DISEASE_DB_PATH}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"disease", "disease_synonym"}.issubset(tables):
            return None, []
        term = disease.strip()
        rows = conn.execute("SELECT * FROM disease WHERE lower(name)=lower(?) OR lower(disease_id)=lower(?)", (term, term)).fetchall()
        if not rows:
            rows = conn.execute("SELECT d.* FROM disease_synonym s JOIN disease d USING(disease_id) WHERE lower(s.synonym)=lower(?)", (term,)).fetchall()
        unique = {r["disease_id"]: r for r in rows}
        if len(unique) > 1:
            raise ValueError("Disease name is ambiguous in the compendium: " + ", ".join(r["name"] for r in unique.values()))
        if not unique:
            return None, []
        record = next(iter(unique.values()))
        disease_id = record["disease_id"]
        synonyms = [r[0] for r in conn.execute("SELECT synonym FROM disease_synonym WHERE disease_id=? AND synonym IS NOT NULL ORDER BY synonym LIMIT 40", (disease_id,))]
        genes = [dict(r) for r in conn.execute("SELECT gene_symbol,gene_name,association,status,hgnc,omim_gene FROM disease_gene WHERE disease_id=? ORDER BY gene_symbol LIMIT 25", (disease_id,))] if "disease_gene" in tables else []
        organizations = [dict(r) for r in conn.execute("SELECT o.org_name,o.url,o.country,o.scope,o.note FROM advocacy_link l JOIN advocacy_org o USING(org_id) WHERE l.disease_id=? ORDER BY o.org_name LIMIT 12", (disease_id,))] if {"advocacy_link", "advocacy_org"}.issubset(tables) else []
        trials = [dict(r) for r in conn.execute("SELECT t.nct_id,t.brief_title,t.phases,t.overall_status,t.start_date,t.completion_date,t.is_ongoing FROM trial_disease td JOIN trial t USING(nct_id) WHERE td.disease_id=? ORDER BY CAST(COALESCE(t.is_ongoing,'0') AS INTEGER) DESC,t.start_date DESC LIMIT 12", (disease_id,))] if {"trial_disease", "trial"}.issubset(tables) else []
        urls = []
        for field in ("orphanet_url", "gard_url", "pubmed_url", "pubmed_search_url", "ctgov_search_url"):
            value = record[field] if field in record.keys() else None
            if value and str(value).startswith(("https://", "http://")):
                urls.append({"title": field.replace("_", " ").title(), "url": value})
        for org in organizations:
            if org.get("url") and str(org["url"]).startswith(("https://", "http://")):
                urls.append({"title": str(org.get("org_name") or "Advocacy organization"), "url": org["url"]})
        context = {
            "database": "Rare Disease Compendium (source project SQLite database)",
            "disease_id": disease_id,
            "canonical_name": record["name"],
            "record": {k: v for k, v in dict(record).items() if v not in (None, "")},
            "synonyms": synonyms,
            "genes": genes,
            "advocacy_organizations": organizations,
            "clinical_trials": trials,
        }
        sources = [{"title": "Rare Disease Compendium database record", "url": DISEASE_DB_REPO_URL,
                    "excerpt": f"Curated database record {disease_id} for {record['name']}. See linked source references for field-level background."}]
        seen_urls = {DISEASE_DB_REPO_URL}
        for item in urls:
            if item["url"] not in seen_urls:
                sources.append({**item, "excerpt": f"Reference URL recorded in the compendium for {record['name']}."})
                seen_urls.add(item["url"])
        return context, sources[:MAX_SOURCES]
    finally:
        conn.close()


def list_diseases(query: str = "", offset: int = 0, limit: int = 100) -> dict[str, Any]:
    """Page through the complete local disease catalog and mark cached sheets."""
    if not DISEASE_DB_PATH.is_file():
        raise RuntimeError("The disease database is unavailable. Install data/rare_disease_db.sqlite.gz or set FACTSHEET_DISEASE_DB.")
    limit = min(max(int(limit), 1), 100)
    offset = max(int(offset), 0)
    term = query.strip()
    conn = sqlite3.connect(f"file:{DISEASE_DB_PATH}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "disease" not in tables:
            raise RuntimeError("The disease database has no disease table.")
        columns = {r[1] for r in conn.execute("PRAGMA table_info(disease)")}
        name_col = "name" if "name" in columns else "disease_name"
        id_col = "disease_id" if "disease_id" in columns else "id"
        conditions, params = "", []
        if term:
            pattern = f"%{term}%"
            matches = [f"{name_col} LIKE ? COLLATE NOCASE", f"{id_col} LIKE ? COLLATE NOCASE"]
            params.extend([pattern, pattern])
            if "orpha_code" in columns:
                matches.append("orpha_code LIKE ? COLLATE NOCASE")
                params.append(pattern)
            if "disease_synonym" in tables:
                matches.append(f"{id_col} IN (SELECT disease_id FROM disease_synonym WHERE synonym LIKE ? COLLATE NOCASE)")
                params.append(pattern)
            conditions = " WHERE " + " OR ".join(matches)
        total = conn.execute(f"SELECT COUNT(*) FROM disease{conditions}", params).fetchone()[0]
        selected = [id_col, name_col] + (["orpha_code"] if "orpha_code" in columns else [])
        rows = conn.execute(
            f"SELECT {', '.join(selected)} FROM disease{conditions} "
            f"ORDER BY CASE WHEN substr({name_col}, 1, 1) GLOB '[A-Za-z]' THEN 0 ELSE 1 END, "
            f"{name_col} COLLATE NOCASE, {id_col} LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
    finally:
        conn.close()
    index = db()
    sheet_slugs = {r[0] for r in index.execute("SELECT DISTINCT slug FROM sheets")}
    alias_map = {r[0]: r[1] for r in index.execute("SELECT alias_slug,slug FROM sheet_aliases")}
    index.close()
    items = []
    for row in rows:
        disease_id = str(row[id_col])
        name = str(row[name_col] or disease_id)
        slug = slugify(name)
        items.append({
            "disease_id": disease_id,
            "name": name,
            "orpha_code": row["orpha_code"] if "orpha_code" in columns else "",
            "cached": alias_map.get(slug, slug) in sheet_slugs,
        })
    return {"diseases": items, "total": total, "offset": offset, "limit": limit, "has_more": offset + len(items) < total}


def latest(slug: str) -> dict[str, Any] | None:
    conn = db()
    row = conn.execute("SELECT * FROM sheets WHERE slug=? ORDER BY version DESC LIMIT 1", (slug,)).fetchone()
    conn.close()
    return public_row(row) if row else None


def call_json_model(prompt: dict[str, Any], system_prompt: str, api_key: str,
                    api_base_url: str | None, model_name: str | None,
                    temperature: float = 0.25) -> dict[str, Any]:
    api_key = (api_key or "").strip()
    if not api_key:
        raise RuntimeError("A provider API key is required for model generation.")
    base = normalize_api_base_url(api_base_url)
    endpoint = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
    model = normalize_model_name(model_name)
    body = json.dumps({
        "model": model,
        "temperature": temperature,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
        ],
    }).encode()
    request = urllib.request.Request(
        endpoint, data=body,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=int(os.environ.get("AI_TIMEOUT_SECONDS", "120"))) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        message = exc.read(800).decode("utf-8", "replace")
        raise RuntimeError(f"AI service returned HTTP {exc.code}: {message}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError(f"Could not reach the configured AI service: {exc}") from exc
    raw = payload.get("choices", [{}])[0].get("message", {}).get("content", "")
    try:
        result = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError("AI service returned invalid JSON content.") from exc
    if not isinstance(result, dict):
        raise RuntimeError("AI service returned JSON in an unsupported format.")
    return result


def call_model(disease: str, sources: list[dict[str, str]], instructions: str = "",
               database_context: dict[str, Any] | None = None, api_key: str | None = None,
               api_base_url: str | None = None, model_name: str | None = None,
               repair_error: str | None = None,
               draft_sections: dict[str, str] | None = None) -> dict[str, str]:
    prompt = {
        "disease": disease,
        "retrieved_sources": sources,
        "curated_disease_database_record": database_context or {},
        "revision_instructions": instructions,
        "sections": list(SECTIONS),
        "constraints": [
            "Use only the supplied source excerpts and curated disease database record. Do not use outside knowledge or infer missing details.",
            "If a section is not supported, say that the supplied sources do not describe it.",
            "Use plain language suitable for a general audience; this is educational material, not medical advice.",
            f"Use no more than {MAX_SECTION_CHARS} characters per section. Use plain, well-paced copy in up to 3 short sentences or 3 to 5 concise bullets when the source record supports that much detail.",
            "Return one JSON object with exactly one top-level key: sections.",
            "The sections value must be an object with exactly the requested section names.",
        ],
    }
    if repair_error:
        prompt["renderer_or_validation_error"] = repair_error
        prompt["draft_sections_to_correct"] = draft_sections or {}
        prompt["constraints"].extend([
            "Correct the supplied renderer or validation error in the draft sections.",
            "Preserve the draft's supported meaning and the source-grounding rules while making the smallest changes needed to fit.",
            "Pay particular attention to any section named in the error; do not exceed the character limit or repeat the same fit failure.",
        ])
    result = call_json_model(prompt, "Write careful, source-grounded educational copy. Return valid JSON only.",
                             str(api_key or ""), api_base_url, model_name, 0.25)
    section_values = result.get("sections") if isinstance(result.get("sections"), dict) else result
    return normalize_content(section_values) or {}


def design_fallback(disease: str) -> dict[str, Any]:
    """Stable visual choice used only when callers supply copy without a model key."""
    seed = int.from_bytes(hashlib.sha256(disease.casefold().encode()).digest()[:2], "big")
    layouts = list(TEMPLATES)
    shift = seed % len(layouts)
    ranking = layouts[shift:] + layouts[:shift]
    themes = sorted(PANEL_THEMES)
    return {"template_name": ranking[0], "template_preference": ranking[0], "template_ranking": ranking,
            "panel_tint": normalize_theme(themes[(seed // len(layouts)) % len(themes)], disease)}


def call_design_model(disease: str, content: dict[str, str], database_context: dict[str, Any] | None,
                      api_key: str, api_base_url: str | None = None,
                      model_name: str | None = None) -> dict[str, Any]:
    prompt = {
        "disease": disease,
        "curated_disease_database_record": database_context or {},
        "fact_sheet_sections": content,
        "layout_choices": TEMPLATES,
        "panel_tint_choices": {key: item["color"] for key, item in PANEL_THEMES.items()},
        "design_constraints": [
            "Choose a layout and panel tint that suit the disease and the content's emphasis.",
            "The layout changes composition only; the provided section content must remain intact.",
            "Choose a tint from the provided palette only. These colors are applied to large colored panels with white text, so do not invent a color.",
            "Use disease biology only as a visual association. Do not make or imply a medical claim through the design.",
            "Return exactly the keys template_ranking and panel_tint.",
            "template_ranking must list all three layout IDs exactly once, ordered from most to least suitable.",
        ],
    }
    result = call_json_model(prompt,
        "You are the visual design director for accessible rare-disease fact sheets. Make design choices only; do not rewrite the clinical copy. Return valid JSON only.",
        api_key, api_base_url, model_name, 0.45)
    def template_key(value: Any) -> str:
        candidate = str(value).strip()
        if candidate in TEMPLATES:
            return candidate
        return next((key for key, label in TEMPLATES.items()
                     if label.casefold() == candidate.casefold()), "")

    raw_ranking = result.get("template_ranking")
    if isinstance(raw_ranking, list):
        ranking = [template_key(value) for value in raw_ranking]
        if len(ranking) != len(TEMPLATES) or set(ranking) != set(TEMPLATES):
            raise RuntimeError("AI design step returned an invalid layout ranking.")
    else:
        preferred = template_key(result.get("template_name", ""))
        if not preferred:
            raise RuntimeError("AI design step returned an unsupported fact-sheet layout.")
        ranking = [preferred, *(key for key in TEMPLATES if key != preferred)]
    panel_tint = str(result.get("panel_tint", "")).strip().casefold()
    panel_tint = next((key for key, item in PANEL_THEMES.items()
                       if item["color"].casefold() == panel_tint), panel_tint)
    if panel_tint not in PANEL_THEMES:
        raise RuntimeError("AI design step returned an unsupported panel tint.")
    theme = normalize_theme(panel_tint, disease)
    return {**result, "template_name": ranking[0], "template_preference": ranking[0],
            "template_ranking": ranking, "panel_tint": theme}


def balance_template_choice(design: dict[str, Any], disease: str) -> dict[str, Any]:
    """Honor model ranking while choosing the least-used layout in recent model-designed sheets."""
    conn = db()
    rows = conn.execute(
        "SELECT template_name FROM sheets WHERE design_json <> '{}' ORDER BY rowid DESC LIMIT 30"
    ).fetchall()
    conn.close()
    counts = {name: 0 for name in TEMPLATES}
    for row in rows:
        if row["template_name"] in counts:
            counts[row["template_name"]] += 1
    minimum = min(counts.values())
    underused = {name for name, count in counts.items() if count == minimum}
    ranking = design.get("template_ranking")
    if not isinstance(ranking, list) or set(ranking) != set(TEMPLATES):
        preference = design.get("template_preference") or design.get("template_name")
        ranking = [preference, *(name for name in TEMPLATES if name != preference)]
    selected = next((name for name in ranking if name in underused), None)
    if selected is None:
        seed = int.from_bytes(hashlib.sha256(f"{disease.casefold()}:{len(rows)}".encode()).digest()[:2], "big")
        selected = sorted(underused)[seed % len(underused)]
    return {**design, "template_preference": ranking[0], "template_name": selected,
            "template_ranking": ranking}


def draw_paragraph(c: Canvas, text: str, x: float, y: float, width: float,
                   font: str = "Helvetica", size: float = 10.5,
                   leading: float = 14, color: colors.Color = INK,
                   max_lines: int = 8) -> float:
    c.setFillColor(color)
    c.setFont(font, size)
    lines = simpleSplit(text, font, size, width)
    if len(lines) > max_lines:
        raise ValueError("Copy does not fit the page. Shorten the section before rendering.")
    for line in lines:
        c.drawString(x, y, line)
        y -= leading
    return y


def render_pdf(disease: str, content: dict[str, str], sources: list[dict[str, str]], path: Path,
               context: dict[str, Any] | None = None, theme: dict[str, str] | str | None = None,
               template_name: str = "editorial") -> None:
    page_w, page_h = A4
    margin = 44
    template_name = template_name if template_name in TEMPLATES else "editorial"
    c = Canvas(str(path), pagesize=A4, pageCompression=1)
    c.setTitle(f"{disease} | Rare Disease Fact Sheet")
    c.setAuthor("Rare Disease Fact Sheet Generator")
    c.setSubject(f"Educational rare disease fact sheet - {TEMPLATES[template_name]}")
    selected_theme = normalize_theme(theme, disease)
    panel_fill = colors.HexColor(selected_theme["color"])
    c.setFillColor(PAPER)
    c.rect(0, 0, page_w, page_h, fill=1, stroke=0)

    filename, image_label = choose_illustration(disease, context)
    image_path = IMAGE_DIR / filename

    def image_in(box: tuple[float, float, float, float], label: bool = True) -> None:
        x, y, w, h = box
        c.setFillColor(panel_fill)
        c.roundRect(x - 8, y - 8, w + 16, h + (25 if label else 16), 10, fill=1, stroke=0)
        if image_path.is_file():
            c.drawImage(ImageReader(str(image_path)), x, y, w, h, preserveAspectRatio=True, anchor="c", mask="auto")
        if label:
            c.setFillColor(colors.HexColor("#DCE7EC"))
            c.setFont("Helvetica-Bold", 6.5)
            c.drawCentredString(x + w / 2, y - 1, image_label)

    def header(title_y: float, image_box: tuple[float, float, float, float] | None,
               tagline: str = "A concise, plain-language overview") -> None:
        title_width = page_w - margin * 2 - (image_box[2] + 28 if image_box else 0)
        title_size = 29
        while title_size > 15 and stringWidth(disease, "Helvetica-Bold", title_size) > title_width:
            title_size -= 1
        c.setFillColor(WHITE)
        c.setFont("Helvetica-Bold", title_size)
        c.drawString(margin, title_y, disease)
        c.setFillColor(colors.HexColor("#DCE7EC"))
        c.setFont("Helvetica", 11)
        c.drawString(margin, title_y - 27, tagline)

    def card(number: str, heading: str, body: str, x: float, top: float, w: float, h: float,
             accent: colors.Color = MINT, body_size: float = 11, max_lines: int = 5,
             body_offset: float = 60, body_leading: float | None = None) -> None:
        c.setFillColor(WHITE)
        c.setStrokeColor(colors.HexColor("#DEE7E5"))
        c.roundRect(x, top - h, w, h, 11, fill=1, stroke=1)
        c.setFillColor(accent)
        c.circle(x + 22, top - 23, 11, fill=1, stroke=0)
        c.setFillColor(TEAL)
        c.setFont("Helvetica-Bold", 7.5)
        c.drawCentredString(x + 22, top - 26, number)
        c.setFillColor(panel_fill)
        c.setFont("Helvetica-Bold", 11)
        c.drawString(x + 40, top - 27, heading)
        c.setStrokeColor(colors.HexColor("#E7ECEB"))
        c.line(x + 14, top - 44, x + w - 14, top - 44)
        try:
            draw_paragraph(c, body, x + 15, top - body_offset, w - 30, size=body_size,
                           leading=body_leading or body_size + 3, max_lines=max_lines)
        except ValueError as exc:
            raise ValueError(f"The '{heading}' section does not fit the {TEMPLATES[template_name]} layout: {exc}") from exc

    def footer() -> None:
        link = compendium_url(context)
        c.setFillColor(panel_fill)
        c.roundRect(margin, 30, page_w - margin * 2, 51, 9, fill=1, stroke=0)
        c.setFillColor(WHITE)
        c.setFont("Helvetica-Bold", 8.5)
        c.drawString(margin + 13, 64, "Use this sheet as a starting point")
        c.setFillColor(colors.HexColor("#DCE7EC"))
        c.setFont("Helvetica", 7.5)
        c.drawString(margin + 13, 50, "Educational information; review with a qualified health professional.")
        c.setFillColor(colors.HexColor("#A6D9CF"))
        c.setFont("Helvetica-Bold", 7)
        c.drawString(margin + 13, 38, "Illustration details: images/ATTRIBUTION.md")
        if link:
            c.drawRightString(page_w - margin - 13, 38, "OPEN COMPENDIUMDB RECORD")
            c.linkURL(link, (page_w - margin - 185, 32, page_w - margin - 10, 47), relative=0, thickness=0)

    if template_name == "editorial":
        c.setFillColor(panel_fill)
        c.roundRect(24, page_h - 218, page_w - 48, 194, 16, fill=1, stroke=0)
        c.setFillColor(TEAL)
        c.roundRect(margin, page_h - 68, 112, 22, 11, fill=1, stroke=0)
        c.setFillColor(WHITE)
        c.setFont("Helvetica-Bold", 8)
        c.drawCentredString(margin + 56, page_h - 60.5, "DISEASE BRIEF")
        c.setFillColor(colors.HexColor("#C7D9E5"))
        c.setFont("Helvetica", 9)
        c.drawRightString(page_w - margin, page_h - 60, "PLAIN-LANGUAGE GUIDE")
        image_box = (page_w - margin - 116, page_h - 206, 98, 128)
        if image_path.is_file():
            image_in(image_box)
        header(page_h - 112, image_box if image_path.is_file() else None)
        c.setFillColor(colors.HexColor("#476176"))
        c.setStrokeColor(colors.HexColor("#476176"))
        c.line(margin, page_h - 161, page_w - margin - (126 if image_path.is_file() else 0), page_h - 161)
        draw_paragraph(c, "Information sheet • Review with a qualified health professional", margin, page_h - 193,
                       page_w - margin * 2 - 70, size=9, leading=11, color=colors.HexColor("#DCE7EC"), max_lines=1)
        top, gutter = page_h - 247, 15
        col_w, box_h = (page_w - margin * 2 - gutter) / 2, 190
        placements = [("01", SECTIONS[0], 0, top), ("02", SECTIONS[1], 1, top),
                      ("03", SECTIONS[2], 0, top - box_h - gutter), ("04", SECTIONS[3], 1, top - box_h - gutter)]
        for number, heading_text, col, card_top in placements:
            card(number, heading_text, content[heading_text], margin + col * (col_w + gutter), card_top,
                 col_w, box_h, body_size=10.5, max_lines=9, body_offset=60, body_leading=13.5)
    elif template_name == "systems-map":
        c.setFillColor(panel_fill)
        c.roundRect(24, page_h - 160, page_w - 48, 136, 16, fill=1, stroke=0)
        c.setFillColor(TEAL)
        c.roundRect(margin, page_h - 57, 112, 20, 10, fill=1, stroke=0)
        c.setFillColor(WHITE)
        c.setFont("Helvetica-Bold", 8)
        c.drawCentredString(margin + 56, page_h - 50.5, "SYSTEMS MAP")
        header(page_h - 94, None, "How the condition connects across the body")
        left_x, body_top = margin, page_h - 183
        c.setFillColor(panel_fill)
        c.roundRect(left_x, body_top - 374, 150, 374, 13, fill=1, stroke=0)
        if image_path.is_file():
            c.drawImage(ImageReader(str(image_path)), left_x + 7, body_top - 330, 136, 300,
                        preserveAspectRatio=True, anchor="c", mask="auto")
        c.setFillColor(colors.HexColor("#DCE7EC"))
        c.setFont("Helvetica-Bold", 7)
        c.drawCentredString(left_x + 75, body_top - 345, image_label)
        c.setFillColor(colors.HexColor("#A6D9CF"))
        c.setFont("Helvetica", 7)
        c.drawCentredString(left_x + 75, body_top - 360, "ILLUSTRATIVE IMAGE")
        x, w, h, gap = 210, page_w - 254, 132, 9
        for index, heading_text in enumerate(SECTIONS):
            top = body_top - index * (h + gap)
            card(f"0{index + 1}", heading_text, content[heading_text], x, top, w, h,
                 accent=colors.HexColor("#DFEFEB") if index % 2 == 0 else colors.HexColor("#E8EDF6"),
                 body_size=10.5, max_lines=6, body_offset=56, body_leading=13.2)
    else:  # patient-pathway
        c.setFillColor(NAVY)
        c.roundRect(24, page_h - 169, page_w - 48, 145, 16, fill=1, stroke=0)
        if image_path.is_file():
            image_in((page_w - margin - 116, page_h - 160, 100, 100))
        header(page_h - 85, (0, 0, 128, 0) if image_path.is_file() else None,
               "A patient-friendly guide from first signs to support")
        card("01", "At a glance", content[SECTIONS[0]], margin, page_h - 192, page_w - 2 * margin, 120,
             accent=colors.HexColor("#F5E8CC"), body_size=11, max_lines=4)
        pathway = [("02", SECTIONS[1]), ("03", SECTIONS[2]), ("04", SECTIONS[3])]
        x, w, h, gap = margin, page_w - 2 * margin, 130, 10
        for index, (number, heading_text) in enumerate(pathway):
            top = page_h - 330 - index * (h + gap)
            card(number, heading_text, content[heading_text], x, top, w, h,
                 accent=(colors.HexColor("#DDF0E9"), colors.HexColor("#E5ECF7"), colors.HexColor("#F4E5E0"))[index],
                 body_size=11, max_lines=5)

    footer()
    c.showPage()
    c.save()


def generate(disease: str, sources: list[dict[str, str]], content: dict[str, str] | None = None,
             instructions: str = "", force: bool = False,
             aliases: list[str] | None = None, api_key: str | None = None,
             api_base_url: str | None = None, model_name: str | None = None,
             design: dict[str, Any] | None = None) -> dict[str, Any]:
    disease = disease.strip()[:160]
    if not disease:
        raise ValueError("disease is required.")
    if aliases is not None and (not isinstance(aliases, list) or len(aliases) > 20):
        raise ValueError("aliases must be a list of at most 20 names.")
    requested_disease = disease
    database_context, database_sources = lookup_disease(disease)
    if database_context:
        disease = database_context["canonical_name"]
        database_context["compendium_url"] = compendium_url(database_context)
        database_context["illustration_filename"], database_context["illustration_label"] = choose_illustration(disease, database_context)
        aliases = list(aliases or []) + database_context["synonyms"] + [requested_disease]
    requested_slug = slugify(disease)
    alias_slugs = {requested_slug}
    for alias in aliases or []:
        if not str(alias).strip():
            continue
        alias_slugs.add(slugify(str(alias)[:160]))
    if len(instructions) > MAX_INSTRUCTIONS:
        raise ValueError(f"Instructions must be {MAX_INSTRUCTIONS} characters or fewer.")
    conn = db()
    mapped = conn.execute("SELECT slug FROM sheet_aliases WHERE alias_slug=?", (requested_slug,)).fetchone()
    slug = mapped["slug"] if mapped else requested_slug
    if mapped and force:
        canonical = conn.execute("SELECT disease_name FROM sheets WHERE slug=? ORDER BY version DESC LIMIT 1", (slug,)).fetchone()
        if canonical:
            disease = canonical["disease_name"]
    if not force:
        row = conn.execute("SELECT * FROM sheets WHERE slug=? ORDER BY version DESC LIMIT 1", (slug,)).fetchone()
        cached = public_row(row) if row else None
        if cached:
            for alias_slug in alias_slugs:
                existing = conn.execute("SELECT slug FROM sheet_aliases WHERE alias_slug=?", (alias_slug,)).fetchone()
                if existing and existing["slug"] != slug:
                    conn.close()
                    raise ValueError(f"Alias '{alias_slug}' is already associated with another fact sheet.")
            for alias_slug in alias_slugs:
                conn.execute("INSERT OR IGNORE INTO sheet_aliases(alias_slug,slug) VALUES(?,?)", (alias_slug, slug))
            conn.commit()
            conn.close()
            cached["cache_hit"] = True
            return cached
    conn.close()
    if sources is None:
        sources = []
    if not isinstance(sources, list):
        raise ValueError("sources must be a list of retrieved source objects.")
    if database_context:
        combined, seen = [], set()
        for item in [*database_sources, *sources]:
            marker = item.get("url") or (item.get("title"), item.get("excerpt"))
            if marker in seen:
                continue
            seen.add(marker)
            combined.append(item)
        sources = normalize_sources(combined[:MAX_SOURCES])
    else:
        sources = normalize_sources(sources)
    if content is not None:
        try:
            content = normalize_content(content)
        except ValueError as validation_error:
            if not api_key:
                raise
            content = call_model(
                disease, sources, instructions, database_context, api_key, api_base_url, model_name,
                repair_error=str(validation_error), draft_sections=content,
            )
    else:
        try:
            content = call_model(
                disease, sources, instructions, database_context, api_key, api_base_url, model_name
            )
        except ValueError as validation_error:
            content = call_model(
                disease, sources, instructions, database_context, api_key, api_base_url, model_name,
                repair_error=str(validation_error),
            )
    if design is None:
        design = (call_design_model(disease, content, database_context, str(api_key or ""), api_base_url, model_name)
                  if api_key else design_fallback(disease))
    if not isinstance(design, dict):
        raise ValueError("Design must be an object returned by the design step.")
    design = balance_template_choice(design, disease)
    template_name = str(design.get("template_name", ""))
    if template_name not in TEMPLATES:
        raise ValueError(f"Design template must be one of: {', '.join(TEMPLATES)}.")
    sheet_theme = normalize_theme(design.get("panel_tint") or design.get("theme"), disease)
    saved_design = {**design, "template_name": template_name, "panel_tint": sheet_theme}
    conn = db()
    mapped = conn.execute("SELECT slug FROM sheet_aliases WHERE alias_slug=?", (requested_slug,)).fetchone()
    slug = mapped["slug"] if mapped else requested_slug
    version = conn.execute("SELECT COALESCE(MAX(version),0)+1 FROM sheets WHERE slug=?", (slug,)).fetchone()[0]
    version_id = uuid.uuid4().hex
    filename = f"{slug}-v{version}-{version_id[:8]}.pdf"
    path = SHEET_DIR / filename
    try:
        render_pdf(disease, content, sources, path, database_context, sheet_theme, template_name)
    except ValueError as first_render_error:
        path.unlink(missing_ok=True)
        if not api_key:
            conn.close()
            raise ValueError(f"{first_render_error} Automatic correction requires a provider API key.") from first_render_error
        try:
            content = call_model(
                disease, sources, instructions, database_context, api_key, api_base_url, model_name,
                repair_error=str(first_render_error), draft_sections=content,
            )
            render_pdf(disease, content, sources, path, database_context, sheet_theme, template_name)
        except Exception as retry_error:
            path.unlink(missing_ok=True)
            conn.close()
            raise RuntimeError(
                f"The draft did not fit, and one automatic correction attempt failed: {retry_error}"
            ) from retry_error
    conn.execute("INSERT INTO sheets(version_id,disease_name,slug,version,pdf_name,content_json,sources_json,instructions,state,human_reviewed,created_at,database_context_json,theme_json,template_name,design_json) VALUES(?,?,?,?,?,?,?,?, 'ready',0,?,?,?,?,?)",
                 (version_id, disease, slug, version, filename, json.dumps(content, ensure_ascii=False),
                  json.dumps(sources, ensure_ascii=False), instructions, now(), json.dumps(database_context or {}, ensure_ascii=False),
                  json.dumps(sheet_theme, ensure_ascii=False), template_name, json.dumps(saved_design, ensure_ascii=False)))
    for alias_slug in alias_slugs:
        existing = conn.execute("SELECT slug FROM sheet_aliases WHERE alias_slug=?", (alias_slug,)).fetchone()
        if existing and existing["slug"] != slug:
            path.unlink(missing_ok=True)
            conn.close()
            raise ValueError(f"Alias '{alias_slug}' is already associated with another fact sheet.")
        conn.execute("INSERT OR IGNORE INTO sheet_aliases(alias_slug,slug) VALUES(?,?)", (alias_slug, slug))
    conn.commit()
    row = conn.execute("SELECT * FROM sheets WHERE version_id=?", (version_id,)).fetchone()
    conn.close()
    result = public_row(row)
    result["cache_hit"] = False
    return result


def mark_reviewed(slug: str, version_id: str, reviewed: bool, reviewer: str = "") -> dict[str, Any]:
    conn = db()
    row = conn.execute("SELECT state FROM sheets WHERE slug=? AND version_id=?", (slug, version_id)).fetchone()
    if not row:
        conn.close()
        raise KeyError("Fact sheet version not found.")
    if row["state"] != "ready":
        conn.close()
        raise ValueError("Only a completed fact sheet can be marked reviewed.")
    reviewer = reviewer.strip()[:100]
    if reviewed and not reviewer:
        conn.close()
        raise ValueError("Enter the reviewer's name before recording approval.")
    conn.execute("UPDATE sheets SET human_reviewed=?, reviewer=?, reviewed_at=? WHERE version_id=?",
                 (int(reviewed), reviewer if reviewed else None, now() if reviewed else None, version_id))
    conn.commit()
    row = conn.execute("SELECT * FROM sheets WHERE version_id=?", (version_id,)).fetchone()
    conn.close()
    return public_row(row)
