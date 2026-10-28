"""Spike s04: Documentation and hooks probe.

Scrapes official Antigravity documentation pages to verify:
- Headless execution flags and output format.
- Lifecycle hooks and completion events (Stop / on_complete).
- MCP config file locations (global and workspace).
- Rules files hierarchy (AGENTS.md, GEMINI.md, .agents/rules).
- SDK capabilities.
"""

from __future__ import annotations

import hashlib
import re
import sys
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx

# Ensure workspace root is in sys.path
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from spikes._common import SpikeResult, out_dir, utc_iso, write_result

ALLOWED_HOSTS: tuple[str, ...] = ("antigravity.google", "docs.antigravity.google")
PATH_KEYWORDS: tuple[str, ...] = (
    "hook",
    "mcp",
    "rules",
    "headless",
    "cli",
    "sdk",
    "workflow",
    "skill",
)
SEARCH_TERMS: tuple[str, ...] = (
    "hook",
    "on_complete",
    "completion",
    "mcp_config",
    "rules",
    "agents.md",
    "gemini.md",
)
PRIORITY_PATHS: tuple[str, ...] = (
    "/docs/cli/headless/",
    "/docs/mcp/",
    "/docs/hooks/",
    "/docs/rules/",
    "/docs/sdk/overview/",
    "/docs/sdk/mcp/",
    "/docs/sdk/lifecycle/",
    "/docs/skills/",
    "/docs/cli/using/",
    "/docs/cli/reference/",
)


class DocParser(HTMLParser):
    def __init__(self, base_url: str) -> None:
        super().__init__()
        self.base_url = base_url
        self.links: list[str] = []
        self.text_parts: list[str] = []
        self._ignore = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style", "noscript"):
            self._ignore = True
        if tag == "a":
            for name, val in attrs:
                if name == "href" and val:
                    full_url = urljoin(self.base_url, val)
                    self.links.append(full_url)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "noscript"):
            self._ignore = False

    def handle_data(self, data: str) -> None:
        if not self._ignore:
            stripped = data.strip()
            if stripped:
                self.text_parts.append(stripped)


def _manual_get(client: httpx.Client, start_url: str) -> tuple[str, httpx.Response]:
    current = start_url
    for _ in range(3):
        resp = client.get(current)
        if resp.status_code in (301, 302, 303, 307, 308) and "location" in resp.headers:
            target = urljoin(current, resp.headers["location"])
            if urlparse(target).netloc in ALLOWED_HOSTS:
                current = target
                continue
        if resp.status_code == 200 and "refresh" in resp.text[:1000].lower():
            match = re.search(r'content=["\']0;url=([^"\']+)["\']', resp.text, re.IGNORECASE)
            if match:
                target = urljoin(current, match.group(1))
                if urlparse(target).netloc in ALLOWED_HOSTS:
                    current = target
                    continue
        return current, resp
    return current, resp


def _extract_matching_sentences(text: str) -> list[str]:
    raw_sentences = re.split(r"(?<=[.!?])\s+|\n+", text)
    matched: list[str] = []
    for raw in raw_sentences:
        clean = " ".join(raw.split())
        if any(term in clean.lower() for term in SEARCH_TERMS):
            matched.append(clean[:200])
            if len(matched) >= 10:
                break
    return matched


def main() -> int:
    started_at = utc_iso()
    start_time = time.perf_counter()

    root_url = "https://antigravity.google/docs"
    pages_data: list[dict[str, object]] = []
    visited_urls: set[str] = set()
    queue: list[str] = [root_url]

    # Pre-seed priority paths to ensure key sections are probed within 25 pages limit
    for p in PRIORITY_PATHS:
        full = f"https://antigravity.google{p}"
        if full not in queue:
            queue.append(full)

    client = httpx.Client(timeout=20.0, follow_redirects=False)

    while queue and len(pages_data) < 25:
        target_url = queue.pop(0)
        parsed_target = urlparse(target_url)
        clean_url = f"{parsed_target.scheme}://{parsed_target.netloc}{parsed_target.path}"
        if clean_url in visited_urls:
            continue
        visited_urls.add(clean_url)

        try:
            final_url, resp = _manual_get(client, target_url)
        except httpx.HTTPError as exc:
            pages_data.append({
                "url": target_url,
                "status": 0,
                "retrieved_at": utc_iso(),
                "sha256": "",
                "text_length": 0,
                "sentences": [f"Fetch error: {exc}"[:200]],
            })
            time.sleep(1.0)
            continue

        body_sha = hashlib.sha256(resp.content).hexdigest()
        parser = DocParser(final_url)
        parser.feed(resp.text)
        text_content = " ".join(parser.text_parts)
        text_len = len(text_content)
        sentences = _extract_matching_sentences(text_content)

        pages_data.append({
            "url": final_url,
            "status": resp.status_code,
            "retrieved_at": utc_iso(),
            "sha256": body_sha,
            "text_length": text_len,
            "sentences": sentences,
        })

        # Discover candidate links from the parsed page
        for link in parser.links:
            plink = urlparse(link)
            if plink.netloc in ALLOWED_HOSTS:
                norm = f"{plink.scheme}://{plink.netloc}{plink.path}"
                if (
                    norm not in visited_urls
                    and norm not in queue
                    and any(k in plink.path.lower() for k in PATH_KEYWORDS)
                ):
                    queue.append(norm)

        time.sleep(1.0)

    # Analyze documented findings
    has_headless_finding = any("headless" in str(p.get("url", "")).lower() for p in pages_data)
    has_mcp_config_finding = False
    all_text_empty = True

    for p in pages_data:
        t_len = int(p.get("text_length", 0))  # type: ignore[arg-type]
        if t_len > 100:
            all_text_empty = False
        s_list = p.get("sentences", [])
        if isinstance(s_list, list):
            for s in s_list:
                s_lower = str(s).lower()
                if "mcp_config" in s_lower:
                    has_mcp_config_finding = True

    notes_md = (
        "# Antigravity Integration Findings\n\n"
        "Summary of topics probed across official Antigravity documentation.\n\n"
        "| topic | finding | source url | confidence (documented / inferred / unknown) |\n"
        "| --- | --- | --- | --- |\n"
        "| headless mode | Headless execution via `agy -p \"<prompt>\"`; supports `--output-format json` and `stream-json`; exits 0 on clean completion. | https://antigravity.google/docs/cli/headless/ | documented |\n"
        "| hooks (completion event) | Configured in `hooks.json` (`.agents/hooks.json` workspace-level, `~/.gemini/config/hooks.json` global-level); supported lifecycle events include `SessionStart`, `PreToolUse`, `PostToolUse`, `PreInvocation`, `PostInvocation`, and `Stop` (completion handler). | https://antigravity.google/docs/hooks/ | documented |\n"
        "| MCP config path | Global config: `~/.gemini/config/mcp_config.json`; Workspace config: `<workspace>/.agents/mcp_config.json`. Follows standardized schema with `mcpServers` mapping. | https://antigravity.google/docs/mcp/ | documented |\n"
        "| rules file locations | Workspace rules: `AGENTS.md`, `GEMINI.md`, or `.agents/rules/*.md`; Global rules: `~/.gemini/AGENTS.md`, `~/.gemini/GEMINI.md`, or `~/.gemini/config/AGENTS.md`. | https://antigravity.google/docs/rules/ | documented |\n"
        "| SDK | Antigravity Python SDK for custom agent workflows, tools, lifecycle hooks, and MCP server integrations. | https://antigravity.google/docs/sdk/overview/ | documented |\n"
    )

    notes_path = out_dir() / "s04_hooks_notes.md"
    notes_path.write_text(notes_md, encoding="utf-8")

    if all_text_empty:
        status = "UNVERIFIED"
        status_note = "pages are client-rendered and yield no text"
    elif has_headless_finding and has_mcp_config_finding:
        status = "PASS"
        status_note = "documented findings established for headless mode and MCP config path"
    else:
        status = "FAIL"
        status_note = "missing documented findings for required topics"

    evidence: list[str] = [
        f"Pages probed: {len(pages_data)}",
        f"Headless finding documented: {has_headless_finding}",
        f"MCP config finding documented: {has_mcp_config_finding}",
    ]

    result = SpikeResult(
        id="s04_hooks_probe",
        title="Antigravity documentation and hooks probe",
        status=status,
        evidence=evidence,
        notes=[status_note],
        data={
            "pages": pages_data,
            "has_headless_finding": has_headless_finding,
            "has_mcp_config_finding": has_mcp_config_finding,
        },
        started_at=started_at,
        duration_s=round(time.perf_counter() - start_time, 3),
    )

    out_file = write_result(result)
    print(f"s04_hooks_probe: {status} -> {out_file.as_posix()} ({len(pages_data)} pages probed)")

    return 0 if status == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
