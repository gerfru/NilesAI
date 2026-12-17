# SPDX-License-Identifier: AGPL-3.0-only
"""Small, display-only projection of retrieved sources."""

import re
from urllib.parse import parse_qsl, urlsplit

from .types import AnswerSource

_PRIVATE_PARAM = re.compile(r"token|secret|signature|password|credential|api[-_]?key|^(key|auth|sig|code)$", re.I)


def safe_sources(values: object) -> list[AnswerSource]:
    """Validate both retrieval results and stored JSON before exposing links."""
    sources: list[AnswerSource] = []
    seen: set[str] = set()
    if not isinstance(values, list):
        return []
    for item in values:
        if not isinstance(item, dict) or item.get("kind") not in ("web", "notion"):
            continue
        url = item.get("url")
        if not isinstance(url, str) or len(url) > 2048 or url in seen or re.search(r'[\s\\<>"\x00-\x1f]', url):
            continue
        try:
            parts = urlsplit(url)
            host = parts.hostname
            if parts.scheme not in ("http", "https") or not host or parts.username is not None:
                continue
            if parts.port == 0 or any(_PRIVATE_PARAM.search(k) for k, _ in parse_qsl(parts.query)):
                continue
        except ValueError:
            continue
        if parts.fragment and "=" in parts.fragment:
            continue
        title = item.get("title")
        label = " ".join(title.replace("\x00", "").split()) if isinstance(title, str) else ""
        sources.append({"kind": item["kind"], "title": label[:180] or host, "url": url})
        seen.add(url)
        if len(sources) == 10:
            break
    return sources
