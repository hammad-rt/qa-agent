"""Cache-proof check: after a cache-reset step, record asset version markers from
page <script src> / <link href> tags. If the markers did not change, a case that
checks JS, CSS or template behaviour is NOT VERIFIED (cache) instead of FAIL.

Detection is generic. Which steps count as cache resets can come from the pack
(`cache_probe.reset_steps` in pack.yaml or packs/<slug>/cache_probe.yaml).
Core treats Quick Repair and Rebuild Extensions as resets.

Browser-only resets (hard-reload, "bypass the cache", a hard cache reset in the
browser) are deliberately NOT reset steps here: the markers are read from the
server's HTML, which a browser reset cannot change, so they would always look
"unchanged" and turn every JS/CSS/template result into NOT VERIFIED (cache).
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Callable, Iterable
from urllib.parse import urljoin, urlparse

import yaml

# Default server-side reset step patterns (app-agnostic). Pack config may add more,
# but only steps that make the server re-render asset version markers belong here.
DEFAULT_RESET_PATTERNS = (
    r"quick\s*repair",
    r"rebuild extensions",
)

# A case is cache-sensitive when its brief mentions these (JS / CSS / template behaviour).
_SENSITIVE = re.compile(r"\b(?:javascript|js|css|stylesheet|templates?|layouts?)\b", re.I)
# Content templates are records, not cached UI code: "email template" alone must not
# make a case cache-sensitive.
_CONTENT_TEMPLATE = re.compile(r"\b(?:e-?mail|pdf|sms|message|document|quote|invoice|notification)\s+templates?\b", re.I)

_SCRIPT_LINK = re.compile(
    r"<(?:script|link)\b[^>]*?\b(?:src|href)\s*=\s*['\"]([^'\"]+)['\"]",
    re.I,
)
_V_PARAM = re.compile(r"[?&]v=([^&#\s]+)", re.I)
# Vite/webpack-style hashed filenames: main.8a1b2c3d.js, index-AbCdEf12.css
_CHUNK = re.compile(
    r"""(?x)
    ([^/?#]+[._-][A-Za-z0-9]{8,16}\.(?:js|css|mjs))
    """,
    re.I,
)



def _auto_fetch_ok() -> bool:
    """Probe pages over the network unless QA_CACHE_PROBE=0 or a test runner is the entry point.

    The runner check looks at the __main__ module (`python -m unittest ...` / pytest), not at
    argv words or whether `unittest` happens to be imported, so a real run is never silently
    skipped and a test run never reaches the network. QA_CACHE_PROBE=1 forces a fetch.
    """
    flag = os.environ.get("QA_CACHE_PROBE")
    if flag == "0":
        return False
    if flag == "1":
        return True
    return not _under_test_runner()


def _under_test_runner() -> bool:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    main = sys.modules.get("__main__")
    spec_name = getattr(getattr(main, "__spec__", None), "name", None) or ""
    return spec_name.split(".")[0] in ("unittest", "pytest")


def extract_asset_markers(html: str) -> set[str]:
    """Return version tokens from <script src> and <link href> tags.

    A marker is either a `?v=` / `&v=` query token or a hashed filename (chunk hash).
    """
    if not html:
        return set()
    markers: set[str] = set()
    for url in _SCRIPT_LINK.findall(html):
        markers.update(_markers_from_url(url))
    return markers


def _markers_from_url(url: str) -> set[str]:
    out: set[str] = set()
    for m in _V_PARAM.finditer(url):
        out.add(f"v={m.group(1)}")
    name = urlparse(url).path.rsplit("/", 1)[-1]
    for m in _CHUNK.finditer(name) if name else []:
        out.add(f"chunk:{m.group(1)}")
    # also accept a chunk hash in a path that didn't match as a lone filename
    if not out:
        for m in _CHUNK.finditer(url):
            out.add(f"chunk:{m.group(1)}")
    return out


def _pack_config(pack) -> dict:
    cfg = {}
    root = getattr(pack, "root", None)
    if root:
        side = Path(root) / "cache_probe.yaml"
        if side.is_file():
            loaded = yaml.safe_load(side.read_text()) or {}
            if isinstance(loaded, dict):
                cfg.update(loaded)
    pack_cfg = getattr(pack, "config", None) or {}
    if isinstance(pack_cfg, dict) and isinstance(pack_cfg.get("cache_probe"), dict):
        cfg.update(pack_cfg["cache_probe"])
    return cfg


def reset_patterns(pack=None) -> list[re.Pattern]:
    raw = list(DEFAULT_RESET_PATTERNS)
    extra = _pack_config(pack).get("reset_steps") or []
    for p in extra:
        if p and str(p) not in raw:
            raw.append(str(p))
    return [re.compile(p, re.I) if isinstance(p, str) else p for p in raw]


def is_cache_reset_text(text: str, pack=None) -> bool:
    t = text or ""
    return any(p.search(t) for p in reset_patterns(pack))


def is_cache_reset_case(brief: dict, pack=None) -> bool:
    return is_cache_reset_text(_brief_text(brief), pack)


def is_cache_sensitive_case(brief: dict) -> bool:
    """True when the case is about JS, CSS or template/layout behaviour."""
    return bool(_SENSITIVE.search(_CONTENT_TEMPLATE.sub(" ", _brief_text(brief))))


def _brief_text(brief: dict) -> str:
    parts = [str(brief.get("title") or ""), str(brief.get("expected") or ""),
             str(brief.get("area") or "")]
    for step in brief.get("steps") or []:
        if isinstance(step, dict):
            parts.append(str(step.get("text") or ""))
        else:
            parts.append(str(getattr(step, "text", step) or ""))
    return " ".join(parts)


def record_markers(state, *, before: Iterable[str] | None = None,
                   after: Iterable[str] | None = None) -> dict:
    data = state.data.setdefault("cache_proof", {})
    if before is not None:
        data["before"] = sorted(set(before))
    if after is not None:
        data["after"] = sorted(set(after))
    if hasattr(state, "save"):
        state.save()
    return data


def is_enabled(pack=None) -> bool:
    """Verdict changes are off unless the pack sets cache_probe.enabled: true."""
    return _pack_config(pack).get("enabled") is True


def markers_unchanged(state) -> bool | None:
    """True if before and after were recorded and are equal; None if a side is missing."""
    data = (getattr(state, "data", None) or {}).get("cache_proof") or {}
    if "before" not in data or "after" not in data:
        return None
    return list(data.get("before") or []) == list(data.get("after") or [])


def apply_verdict(result, brief: dict, state, pack=None) -> object:
    """If a JS/CSS/template case FAILED (or was PARTIAL) with an unchanged asset token,
    replace the verdict with NOT VERIFIED (cache) and keep the judge's call in the note.

    Off unless the pack sets cache_probe.enabled: true (default false). PASS is never
    overridden: the new behaviour was seen working, so stale assets cannot explain it.
    It only gets a note.
    """
    if not is_enabled(pack):
        return result
    if not is_cache_sensitive_case(brief):
        return result
    if markers_unchanged(state) is not True:
        return result
    if result.verdict not in ("FAIL", "PARTIAL", "PASS"):
        return result
    if result.verdict == "PASS":
        result.note = ((result.note or "") + " Asset version marker did not change after the cache "
                       "reset; the pass was seen on the assets the browser had.").strip()
        return result
    judged = result.verdict
    actual = (result.actual or "").strip()
    why = (f"Judge verdict was {judged}" + (f" ({actual[:200]})" if actual else "") +
           ", but the asset version marker did not change after the cache reset, so the browser "
           "may have run old JS/CSS/templates. Clear the cache or confirm the deploy, then rerun.")
    result.verdict = "NOT VERIFIED (cache)"
    result.note = ((result.note or "") + " " + why).strip()
    return result


def capture(state, brief: dict, pack=None, *, phase: str, html: str | Iterable[str] | None = None,
            fetch: Callable[[str], str] | None = None, base_urls: dict | None = None) -> set[str]:
    """Record markers for `phase` ('before' or 'after') from provided HTML or pack probe pages.

    No-ops (and returns empty) when the brief is not a cache-reset case, or when nothing
    can be read. Network errors from `fetch` are swallowed.
    """
    if phase not in ("before", "after"):
        raise ValueError("phase must be 'before' or 'after'")
    if not is_cache_reset_case(brief, pack):
        return set()
    htmls: list[str] = []
    if isinstance(html, str):
        htmls.append(html)
    elif html:
        htmls.extend(str(x) for x in html if x)
    if not htmls and (fetch is not None or _auto_fetch_ok()):
        htmls.extend(_fetch_probe_pages(pack, fetch=fetch, base_urls=base_urls or _run_urls(state)))
    markers: set[str] = set()
    for h in htmls:
        markers |= extract_asset_markers(h)
    if not markers:
        return markers
    if phase == "before":
        record_markers(state, before=markers)
    else:
        record_markers(state, after=markers)
    return markers


def _run_urls(state) -> dict:
    data = getattr(state, "data", None) or {}
    urls = data.get("urls") or data.get("app_urls") or {}
    return urls if isinstance(urls, dict) else {}


def _fetch_probe_pages(pack, *, fetch: Callable[[str], str] | None, base_urls: dict) -> list[str]:
    pages = _pack_config(pack).get("pages") or []
    if not pages:
        return []
    get = fetch or _default_fetch
    out: list[str] = []
    for page in pages:
        if isinstance(page, dict):
            # Paths only: the host always comes from the run's app URL, so the sidecar
            # carries no environment identity (no hosts, no absolute URLs).
            app = page.get("app") or ""
            path = str(page.get("path") or "")
            base = str(base_urls.get(app) or "")
            if not base.startswith(("http://", "https://")) or "://" in path:
                continue
            url = urljoin(base.rstrip("/") + "/", path.lstrip("/"))
        else:
            continue
        if not url:
            continue
        try:
            body = get(url)
        except Exception:  # noqa: BLE001  a failed probe must not fail the case
            continue
        if body:
            out.append(body)
    return out


def _default_fetch(url: str) -> str:
    import requests
    r = requests.get(url, timeout=(5, 8))  # (connect, read) seconds; sync, runs outside the event loop
    r.raise_for_status()
    return r.text
