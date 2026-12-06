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
MAX_SECTION_WORDS = 24
MAX_SECTION_CHARS = 180

NAVY = colors.HexColor("#142B45")
TEAL = colors.HexColor("#1D7A78")
MINT = colors.HexColor("#E7F3EF")
INK = colors.HexColor("#243746")
MUTED = colors.HexColor("#627482")
PAPER = colors.HexColor("#F6F8F7")
CORAL = colors.HexColor("#D97861")
WHITE = colors.white

THEME_COLORS = {
    "classic": "#F6F8F7",
    "sage": "#EEF5EF",
    "sky": "#EEF4FA",
    "lavender": "#F2EFF8",
    "rose": "#FAEFED",
    "sand": "#F7F2E8",
    "aqua": "#EAF4F3",
    "peach": "#FBF0E7",
    "mint": "#EDF6F2",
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
    """Accept a named pastel theme or a subtle hex tint; fall back consistently."""
    aliases = {"green": "sage", "blue": "sky", "purple": "lavender", "pink": "rose",
               "gold": "sand", "teal": "aqua", "warm": "peach"}
    name = ""
    color = ""
    if isinstance(value, dict):
        name = str(value.get("name") or value.get("theme") or "").strip().casefold()
        color = str(value.get("color") or value.get("background_tint") or value.get("background_color") or "").strip()
    elif isinstance(value, str):
        raw = value.strip()
        if raw.startswith("#"):
            color = raw
        else:
            name = raw.casefold()
    name = aliases.get(name, name)
    if name in THEME_COLORS:
        color = THEME_COLORS[name]
        return {"name": name.title(), "color": color}
    if re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        rgb = tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))
        if min(rgb) >= 225 and max(rgb) - min(rgb) <= 55:
            color = color.upper()
            preset = next((label for label, tint in THEME_COLORS.items() if tint == color), None)
            label = preset.title() if preset else (name[:24].title() if name else "Custom Tint")
            return {"name": label, "color": color}
    fallbacks = [key for key in sorted(THEME_COLORS) if key != "classic"]
    fallback = fallbacks[int.from_bytes(hashlib.sha256(disease.casefold().encode()).digest()[:2], "big") % len(fallbacks)]
    return {"name": fallback.title(), "color": THEME_COLORS[fallback]}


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
        if len(body.split()) > MAX_SECTION_WORDS:
            raise ValueError(f"The '{key}' section is too long ({MAX_SECTION_WORDS} words maximum).")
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
        theme_json TEXT NOT NULL DEFAULT '{"name":"Classic","color":"#F6F8F7"}'
    )""")
    columns = {row[1] for row in conn.execute("PRAGMA table_info(sheets)")}
    if "database_context_json" not in columns:
        conn.execute("ALTER TABLE sheets ADD COLUMN database_context_json TEXT NOT NULL DEFAULT '{}'")
    if "theme_json" not in columns:
        conn.execute("ALTER TABLE sheets ADD COLUMN theme_json TEXT NOT NULL DEFAULT '{\"name\":\"Classic\",\"color\":\"#F6F8F7\"}'")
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
    item["theme"] = normalize_theme(json.loads(item.pop("theme_json", "{}")), item.get("disease_name", ""))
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
        (("mitochond",), "DamagedMitochondria0001.png", "MITOCHONDRIA"),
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
        (("lysosom", "storage disease"), "Lysosomes0001.png", "CELLULAR PROCESS"),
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
        (("virus", "viral", "infection"), "EnvelopedVirus0001.png", "VIRAL"),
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


def call_model(disease: str, sources: list[dict[str, str]], instructions: str = "",
               database_context: dict[str, Any] | None = None, api_key: str | None = None,
               api_base_url: str | None = None, model_name: str | None = None) -> tuple[dict[str, str], dict[str, str]]:
    api_key = (api_key or "").strip()
    if not api_key:
        raise RuntimeError("No content was supplied and no provider API key was provided.")
    base = normalize_api_base_url(api_base_url)
    endpoint = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
    model = normalize_model_name(model_name)
    prompt = {
        "disease": disease,
        "retrieved_sources": sources,
        "curated_disease_database_record": database_context or {},
        "revision_instructions": instructions,
        "sections": list(SECTIONS),
        "theme_choices": {k: v for k, v in THEME_COLORS.items() if k != "classic"},
        "constraints": [
            "Use only the supplied source excerpts and curated disease database record. Do not use outside knowledge or infer missing details.",
            "If a section is not supported, say that the supplied sources do not describe it.",
            "Use plain language suitable for a general audience; this is educational material, not medical advice.",
            f"Be concise: use no more than {MAX_SECTION_WORDS} words or {MAX_SECTION_CHARS} characters per section; write 1 to 2 short sentences or 2 to 3 brief bullets.",
            "Return one JSON object with exactly two top-level keys: sections and theme.",
            "The sections value must be an object with exactly the requested section names.",
            "The theme value must be an object with a name and color, choosing one of the provided theme choices, or a single hex color from the same subtle pastel range.",
            "Choose the background tint based on the disease's broad topic or biology as a decorative design choice only. Do not tint or describe the illustration, and do not make medical claims based on color.",
        ],
    }
    body = json.dumps({
        "model": model,
        "temperature": 0.25,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": "Write careful, source-grounded educational copy. Return valid JSON only."},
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
    if isinstance(result.get("sections"), dict):
        section_values = result["sections"]
        theme_value = result.get("theme")
    else:
        section_values = {key: result.get(key) for key in SECTIONS}
        theme_value = result.get("theme") or result.get("background_color") or result.get("color")
    return normalize_content(section_values) or {}, normalize_theme(theme_value, disease)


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
               context: dict[str, Any] | None = None, theme: dict[str, str] | str | None = None) -> None:
    page_w, page_h = A4
    margin = 44
    c = Canvas(str(path), pagesize=A4, pageCompression=1)
    c.setTitle(f"{disease} | Rare Disease Fact Sheet")
    c.setAuthor("Rare Disease Fact Sheet Generator")
    c.setSubject("Educational rare disease fact sheet")

    # Tint only the page paper; white content cards and the illustration stay unchanged.
    selected_theme = normalize_theme(theme, disease)
    c.setFillColor(colors.HexColor(selected_theme["color"]))
    c.rect(0, 0, page_w, page_h, fill=1, stroke=0)
    c.setFillColor(NAVY)
    c.roundRect(24, page_h - 218, page_w - 48, 194, 16, fill=1, stroke=0)
    c.setFillColor(TEAL)
    c.roundRect(margin, page_h - 68, 112, 22, 11, fill=1, stroke=0)
    c.setFillColor(WHITE)
    c.setFont("Helvetica-Bold", 8)
    c.drawCentredString(margin + 56, page_h - 60.5, "DISEASE BRIEF")
    c.setFillColor(colors.HexColor("#C7D9E5"))
    c.setFont("Helvetica", 9)
    c.drawRightString(page_w - margin, page_h - 60, "PLAIN-LANGUAGE GUIDE")

    filename, image_label = choose_illustration(disease, context)
    image_path = IMAGE_DIR / filename
    image_box = (page_w - margin - 116, page_h - 194, 98, 116)
    if image_path.is_file():
        c.setFillColor(colors.HexColor("#213C55"))
        c.roundRect(image_box[0] - 8, image_box[1] - 8, image_box[2] + 16, image_box[3] + 25, 10, fill=1, stroke=0)
        c.drawImage(ImageReader(str(image_path)), image_box[0], image_box[1], image_box[2], image_box[3],
                    preserveAspectRatio=True, anchor="c", mask="auto")
        c.setFillColor(colors.HexColor("#DCE7EC"))
        c.setFont("Helvetica-Bold", 6.5)
        c.drawCentredString(image_box[0] + image_box[2] / 2, image_box[1] - 1, image_label)
    title_width = page_w - margin * 2 - (126 if image_path.is_file() else 0)
    title_size = 29
    while stringWidth(disease, "Helvetica-Bold", title_size) > title_width:
        title_size -= 1
    c.setFillColor(WHITE)
    c.setFont("Helvetica-Bold", title_size)
    c.drawString(margin, page_h - 112, disease)
    c.setFillColor(colors.HexColor("#DCE7EC"))
    c.setFont("Helvetica", 11)
    c.drawString(margin, page_h - 139, "A concise, plain-language overview")
    c.setStrokeColor(colors.HexColor("#476176"))
    c.line(margin, page_h - 161, page_w - margin - (126 if image_path.is_file() else 0), page_h - 161)
    draw_paragraph(c, "Information sheet • Review with a qualified health professional", margin, page_h - 193,
                   page_w - margin * 2 - 70, size=9, leading=11, color=colors.HexColor("#DCE7EC"), max_lines=1)

    top = page_h - 247
    gutter = 16
    col_w = (page_w - margin * 2 - gutter) / 2
    box_h = 170
    card_data = [
        ("01", "At a glance", content["At a glance"], 0, top),
        ("02", "Common features", content["Common features"], 1, top),
        ("03", "Diagnosis", content["Diagnosis"], 0, top - box_h - 15),
        ("04", "Care and support", content["Care and support"], 1, top - box_h - 15),
    ]
    for number, heading, body, col, card_top in card_data:
        x = margin + col * (col_w + gutter)
        y = card_top - box_h
        c.setFillColor(WHITE)
        c.setStrokeColor(colors.HexColor("#DEE7E5"))
        c.roundRect(x, y, col_w, box_h, 11, fill=1, stroke=1)
        c.setFillColor(MINT)
        c.circle(x + 23, card_top - 25, 12, fill=1, stroke=0)
        c.setFillColor(TEAL)
        c.setFont("Helvetica-Bold", 8)
        c.drawCentredString(x + 23, card_top - 28, number)
        c.setFillColor(NAVY)
        c.setFont("Helvetica-Bold", 12)
        c.drawString(x + 42, card_top - 29, heading)
        c.setStrokeColor(colors.HexColor("#E7ECEB"))
        c.line(x + 15, card_top - 48, x + col_w - 15, card_top - 48)
        draw_paragraph(c, body, x + 16, card_top - 69, col_w - 32, size=12, leading=16, max_lines=6)

    c.setFillColor(NAVY)
    c.roundRect(margin, 38, page_w - margin * 2, 58, 9, fill=1, stroke=0)
    c.setFillColor(WHITE)
    c.setFont("Helvetica-Bold", 9)
    c.drawString(margin + 14, 77, "Use this sheet as a starting point")
    c.setFont("Helvetica", 8)
    c.setFillColor(colors.HexColor("#DCE7EC"))
    c.drawString(margin + 14, 63, "Educational information; review with a qualified health professional.")
    c.setFillColor(colors.HexColor("#A6D9CF"))
    c.setFont("Helvetica-Bold", 8)
    link = compendium_url(context)
    if link:
        c.drawRightString(page_w - margin - 14, 48, "OPEN COMPENDIUMDB RECORD")
        c.linkURL(link, (page_w - margin - 205, 43, page_w - margin - 12, 58), relative=0, thickness=0)
    c.setFillColor(colors.HexColor("#DCE7EC"))
    c.setFont("Helvetica", 6.5)
    c.drawString(margin + 14, 47, "Illustration credit and license details: see images/ATTRIBUTION.md.")
    c.showPage()
    c.save()


def generate(disease: str, sources: list[dict[str, str]], content: dict[str, str] | None = None,
             instructions: str = "", force: bool = False,
             aliases: list[str] | None = None, api_key: str | None = None,
             api_base_url: str | None = None, model_name: str | None = None,
             theme: Any = None) -> dict[str, Any]:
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
        content = normalize_content(content)
        sheet_theme = normalize_theme(theme, disease)
    else:
        content, sheet_theme = call_model(
            disease, sources, instructions, database_context, api_key, api_base_url, model_name
        )
        if theme is not None:
            sheet_theme = normalize_theme(theme, disease)
    conn = db()
    mapped = conn.execute("SELECT slug FROM sheet_aliases WHERE alias_slug=?", (requested_slug,)).fetchone()
    slug = mapped["slug"] if mapped else requested_slug
    version = conn.execute("SELECT COALESCE(MAX(version),0)+1 FROM sheets WHERE slug=?", (slug,)).fetchone()[0]
    version_id = uuid.uuid4().hex
    filename = f"{slug}-v{version}-{version_id[:8]}.pdf"
    path = SHEET_DIR / filename
    render_pdf(disease, content, sources, path, database_context, sheet_theme)
    conn.execute("INSERT INTO sheets(version_id,disease_name,slug,version,pdf_name,content_json,sources_json,instructions,state,human_reviewed,created_at,database_context_json,theme_json) VALUES(?,?,?,?,?,?,?,?, 'ready',0,?,?,?)",
                 (version_id, disease, slug, version, filename, json.dumps(content, ensure_ascii=False),
                  json.dumps(sources, ensure_ascii=False), instructions, now(), json.dumps(database_context or {}, ensure_ascii=False),
                  json.dumps(sheet_theme, ensure_ascii=False)))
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
