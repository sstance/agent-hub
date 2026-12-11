"""Automatic Feishu Document / Wiki / Sheet / Base content fetcher via `lark-cli`.

When a user or colleague sends a Feishu doc link in DM or group chat, this module
extracts the URL(s) and prefetches clean Markdown/CSV/table previews using the
configured `lark-cli` identity (`user` by default), so Codex / Claude can immediately
understand the requirement without asking the user to copy-paste.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import urllib.parse
from typing import List, Optional

_FEISHU_URL_RE = re.compile(
    r"https?://[A-Za-z0-9.-]*(?:feishu\.cn|larkoffice\.com|larksuite\.com)/"
    r"(?:docx|docs|wiki|sheets|base)/[A-Za-z0-9_-]+(?:\?[^\s<>\"'\]\)]*)?",
    re.IGNORECASE,
)


def extract_feishu_doc_urls(text: str) -> List[str]:
    """Extract unique Feishu doc/wiki/sheet/base URLs from text or JSON message content."""
    urls: List[str] = []
    for match in _FEISHU_URL_RE.findall(str(text or "")):
        cleaned = match.rstrip(".,;:!?，。；：！？)）】》")
        if cleaned and cleaned not in urls:
            urls.append(cleaned)
    return urls


def _run_lark_json(args: List[str], timeout_sec: int = 20) -> Optional[dict]:
    lark_bin = shutil.which("lark-cli") or "lark-cli"
    proc = subprocess.run(
        [lark_bin, *args],
        capture_output=True,
        text=True,
        timeout=timeout_sec,
        check=False,
    )
    if proc.returncode != 0:
        return None
    try:
        payload = json.loads(proc.stdout or "{}")
        if isinstance(payload, dict) and payload.get("ok") is not False:
            return payload
    except json.JSONDecodeError:
        pass
    return None


def _fetch_docx_markdown(url: str, identity: str) -> Optional[str]:
    payload = _run_lark_json(
        ["docs", "+fetch", "--as", identity, "--doc", url, "--doc-format", "markdown"]
    )
    if not payload:
        return None
    data = payload.get("data") or payload
    doc = data.get("document") if isinstance(data, dict) else None
    if isinstance(doc, dict) and doc.get("content"):
        return str(doc["content"]).strip()
    if isinstance(data, dict) and data.get("content"):
        return str(data["content"]).strip()
    return None


def _fetch_sheet_preview(url: str, identity: str, max_chars: int) -> Optional[str]:
    parsed = urllib.parse.urlparse(url)
    qs = urllib.parse.parse_qs(parsed.query)
    sheet_id = (qs.get("sheet") or [""])[0].strip()

    if sheet_id:
        payload = _run_lark_json(
            [
                "sheets",
                "+csv-get",
                "--as",
                identity,
                "--url",
                url,
                "--sheet-id",
                sheet_id,
                "--range",
                "A1:Z50",
                "--max-chars",
                str(max_chars),
                "--format",
                "json",
            ]
        )
        if payload:
            data = payload.get("data") or payload
            csv_text = data.get("csv") or data.get("content") or json.dumps(data, ensure_ascii=False)
            return f"[飞书表格 sheet={sheet_id} 前50行预览]\n{str(csv_text).strip()}"

    # Fallback: fetch spreadsheet metadata via OpenAPI to list sheet tabs
    token_m = re.search(r"/sheets/([A-Za-z0-9_-]+)", parsed.path)
    if token_m:
        token = token_m.group(1)
        meta = _run_lark_json(
            [
                "api",
                "GET",
                f"/open-apis/sheets/v3/spreadsheets/{token}/sheets/query",
                "--as",
                identity,
                "--format",
                "json",
            ]
        )
        if meta:
            sheets = (meta.get("data") or {}).get("sheets") or []
            if sheets:
                lines = [f"- `{s.get('sheet_id')}`: {s.get('title')}" for s in sheets[:15]]
                first_id = str(sheets[0].get("sheet_id", "")).strip()
                preview = ""
                if first_id:
                    p2 = _run_lark_json(
                        [
                            "sheets",
                            "+csv-get",
                            "--as",
                            identity,
                            "--spreadsheet-token",
                            token,
                            "--sheet-id",
                            first_id,
                            "--range",
                            "A1:Z40",
                            "--max-chars",
                            str(max_chars),
                            "--format",
                            "json",
                        ]
                    )
                    if p2:
                        d2 = p2.get("data") or p2
                        preview = "\n\n" + str(d2.get("csv") or d2.get("content") or "").strip()
                return "[飞书表格页签列表]\n" + "\n".join(lines) + preview
    return None


def _fetch_base_preview(url: str, identity: str) -> Optional[str]:
    resolved = _run_lark_json(["base", "+url-resolve", "--as", identity, "--url", url, "--format", "json"])
    if not resolved:
        return None
    data = resolved.get("data") or resolved
    base_token = str(data.get("base_token") or data.get("app_token") or "").strip()
    if not base_token:
        return json.dumps(data, ensure_ascii=False)[:1500]
    tables = _run_lark_json(
        ["base", "+table-list", "--as", identity, "--base-token", base_token, "--format", "json"]
    )
    if tables:
        items = (tables.get("data") or {}).get("items") or (tables.get("data") or {}).get("tables") or []
        if items:
            lines = [f"- `{t.get('table_id')}`: {t.get('name')}" for t in items[:15]]
            return f"[飞书多维表格 base_token={base_token}]\n" + "\n".join(lines)
    return json.dumps(data, ensure_ascii=False)[:1500]


def fetch_feishu_doc_summary(
    url: str,
    identity: str = "user",
    max_chars: int = 6000,
    dry_run: bool = False,
) -> Optional[str]:
    """Fetch a Feishu docx/wiki/sheet/base URL and return a clean text preview capped at `max_chars`."""
    if dry_run:
        return f"[dry-run 飞书文档正文预览: {url}]"

    low = url.lower()
    content: Optional[str] = None
    if "/sheets/" in low:
        content = _fetch_sheet_preview(url, identity=identity, max_chars=max_chars)
    elif "/base/" in low:
        content = _fetch_base_preview(url, identity=identity)
    else:
        # /docx/, /docs/, /wiki/
        content = _fetch_docx_markdown(url, identity=identity)
        if content is None and "/wiki/" in low:
            content = _fetch_base_preview(url, identity=identity)

    if not content:
        return None
    if len(content) > max_chars:
        content = content[:max_chars].rstrip() + "\n...(文档较长已截断，如需查看完整内容可用 lark-cli docs +fetch 进一步读取)"
    return content


def fetch_feishu_docs_context(
    urls: List[str],
    identity: str = "user",
    max_docs: int = 3,
    max_chars_per_doc: int = 6000,
    dry_run: bool = False,
) -> str:
    """Fetch up to `max_docs` Feishu URLs and format them into a single prompt context block."""
    blocks: List[str] = []
    for url in urls[:max_docs]:
        try:
            body = fetch_feishu_doc_summary(url, identity=identity, max_chars=max_chars_per_doc, dry_run=dry_run)
        except Exception:
            body = None
        if body:
            blocks.append(f"### 飞书文档：{url}\n{body}")
    if not blocks:
        return ""
    return "[已自动拉取消息中的飞书文档内容]\n" + "\n\n".join(blocks)
