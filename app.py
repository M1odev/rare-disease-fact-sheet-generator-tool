"""HTTP adapter for a RAG agent tool and the human review/regeneration screen."""
from __future__ import annotations

import hmac
import json
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from factsheet_tool import ROOT, SHEET_DIR, db, generate, latest, list_versions, mark_reviewed

MAX_BODY = 80_000
REVIEW_HTML = (ROOT / "review.html").read_text(encoding="utf-8")


def authorized(header: str, secret: str) -> bool:
    if not secret:
        return True
    supplied = header.removeprefix("Bearer ").strip()
    return hmac.compare_digest(supplied, secret)


class Handler(BaseHTTPRequestHandler):
    server_version = "FactSheetTool/1.0"

    def log_message(self, format: str, *args: object) -> None:
        if os.environ.get("FACTSHEET_ACCESS_LOG", "0") == "1":
            super().log_message(format, *args)

    def send_json(self, value: object, status: int = 200) -> None:
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length < 1 or length > MAX_BODY:
            raise ValueError("Request body is empty or exceeds 80 KB.")
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Request body must be a JSON object.")
        return payload

    def do_GET(self) -> None:
        path = unquote(urlparse(self.path).path)
        if path == "/":
            self.send_response(302)
            self.send_header("Location", "/review")
            self.end_headers()
            return
        if path == "/review" or path.startswith("/review/"):
            body = REVIEW_HTML.replace("__TOOL_TOKEN_REQUIRED__", "true" if os.environ.get("FACTSHEET_REVIEW_TOKEN") else "false").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; frame-src 'self' blob:; object-src 'self'; base-uri 'none'")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/health":
            self.send_json({"status": "ok", "service": "rare-disease-fact-sheet-tool"})
            return
        parts = [p for p in path.split("/") if p]
        if len(parts) == 3 and parts[:2] == ["api", "sheets"]:
            sheet = latest(parts[2])
            self.send_json(sheet if sheet else {"error": "Fact sheet not found."}, 200 if sheet else 404)
            return
        if len(parts) == 4 and parts[:2] == ["api", "sheets"] and parts[3] == "history":
            self.send_json({"versions": list_versions(parts[2])})
            return
        if len(parts) == 5 and parts[:2] == ["api", "sheets"] and parts[3] == "version":
            conn = db()
            row = conn.execute("SELECT * FROM sheets WHERE slug=? AND version_id=?", (parts[2], parts[4])).fetchone()
            conn.close()
            self.send_json(public_row(row) if row else {"error": "Version not found."}, 200 if row else 404)
            return
        if len(parts) == 5 and parts[:2] == ["api", "sheets"] and parts[3] == "pdf":
            conn = db()
            row = conn.execute("SELECT pdf_name FROM sheets WHERE slug=? AND version_id=?", (parts[2], parts[4])).fetchone()
            conn.close()
            if not row:
                self.send_json({"error": "PDF not found."}, 404)
                return
            pdf = (SHEET_DIR / row["pdf_name"]).resolve()
            if not pdf.is_relative_to(SHEET_DIR) or not pdf.is_file():
                self.send_json({"error": "PDF file is missing."}, 404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Disposition", f'inline; filename="{pdf.name}"')
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(pdf.stat().st_size))
            self.end_headers()
            self.wfile.write(pdf.read_bytes())
            return
        self.send_json({"error": "Not found."}, 404)

    def do_POST(self) -> None:
        path = unquote(urlparse(self.path).path)
        tool_secret = os.environ.get("FACTSHEET_TOOL_TOKEN", "")
        review_secret = os.environ.get("FACTSHEET_REVIEW_TOKEN", "")
        if path == "/tool/fact-sheet":
            if not authorized(self.headers.get("Authorization", ""), tool_secret):
                self.send_json({"error": "Unauthorized tool request."}, 401)
                return
            try:
                payload = self.read_json()
                name = str(payload.get("disease", "")).strip()
                if not name:
                    raise ValueError("disease is required.")
                result = generate(
                    disease=name, sources=payload.get("sources"), content=payload.get("content"),
                    instructions=str(payload.get("instructions", "")),
                    force=bool(payload.get("force_regenerate", False)), aliases=payload.get("aliases"),
                )
                result["review_status"] = "approved" if result["human_reviewed"] else "needs_human_review"
                self.send_json(result, 201 if not result["cache_hit"] else 200)
            except (ValueError, json.JSONDecodeError) as exc:
                self.send_json({"error": str(exc)}, 400)
            except RuntimeError as exc:
                self.send_json({"error": str(exc)}, 503)
            except Exception as exc:
                self.send_json({"error": f"Generation failed: {exc}"}, 500)
            return
        match = re.fullmatch(r"/api/sheets/([a-z0-9-]+)/regenerate", path)
        if match:
            if not authorized(self.headers.get("Authorization", ""), review_secret):
                self.send_json({"error": "Reviewer sign-in is required to regenerate a sheet."}, 401)
                return
            try:
                payload = self.read_json()
                current = latest(match.group(1))
                if not current:
                    self.send_json({"error": "Fact sheet not found."}, 404)
                    return
                result = generate(
                    disease=current["disease_name"], sources=current["sources"],
                    content=payload.get("content"), instructions=str(payload.get("instructions", "")), force=True,
                )
                self.send_json(result, 201)
            except (ValueError, json.JSONDecodeError) as exc:
                self.send_json({"error": str(exc)}, 400)
            except RuntimeError as exc:
                self.send_json({"error": str(exc)}, 503)
            except Exception as exc:
                self.send_json({"error": f"Regeneration failed: {exc}"}, 500)
            return
        match = re.fullmatch(r"/api/sheets/([a-z0-9-]+)/review", path)
        if match:
            if not authorized(self.headers.get("Authorization", ""), review_secret):
                self.send_json({"error": "Reviewer sign-in is required to record a review."}, 401)
                return
            try:
                payload = self.read_json()
                result = mark_reviewed(
                    match.group(1), str(payload.get("version_id", "")),
                    bool(payload.get("human_reviewed")), str(payload.get("reviewer", "")),
                )
                self.send_json(result)
            except KeyError as exc:
                self.send_json({"error": str(exc.args[0])}, 404)
            except (ValueError, json.JSONDecodeError) as exc:
                self.send_json({"error": str(exc)}, 400)
            return
        self.send_json({"error": "Not found."}, 404)


def main() -> None:
    host = os.environ.get("FACTSHEET_HOST", "127.0.0.1")
    port = int(os.environ.get("FACTSHEET_PORT", "8010"))
    if host not in {"127.0.0.1", "::1", "localhost"}:
        if not os.environ.get("FACTSHEET_TOOL_TOKEN") or len(os.environ.get("FACTSHEET_REVIEW_TOKEN", "")) < 24:
            raise SystemExit("Non-local binding requires FACTSHEET_TOOL_TOKEN and a FACTSHEET_REVIEW_TOKEN of at least 24 characters.")
    db().close()
    ThreadingHTTPServer((host, port), Handler).serve_forever()


if __name__ == "__main__":
    main()

