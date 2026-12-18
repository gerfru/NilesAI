# SPDX-License-Identifier: AGPL-3.0-only
"""Display-only fields shared by calendar and contact fragments."""

from collections import Counter
from urllib.parse import urlsplit


def source_host(url: str) -> str:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or not host or any(c in host for c in "\\% "):
        return ""
    return host


def source_name(name: str, fallback: str) -> str:
    # Older default names could include userinfo or query parameters.
    if not name.strip() or any(part in name for part in ("//", "@", "?", "#")):
        return fallback
    return name.strip()


def display_sources(rows: list[dict]) -> list[dict]:
    sources = []
    for row in rows:
        host = source_host(row.get("url", ""))
        kind = row.get("source_type", "carddav")
        name = source_name(row["name"], host or ("Kontakte" if kind == "carddav" else "Kalender"))
        sources.append(
            {
                "id": row["id"],
                "name": name,
                "host": host if host != name.casefold() else "",
                "source_type": kind,
                "writable": row.get("writable", False),
                "last_synced": row.get("last_synced"),
                "last_error": "Abgleich fehlgeschlagen. Bitte Verbindung prüfen." if row.get("last_error") else None,
            }
        )
    counts = Counter(src["name"].casefold() for src in sources)
    for src in sources:
        if counts[src["name"].casefold()] > 1:
            src["name"] = f"{src['name']} · #{src['id']}"
    return sources


def source_error(exc: ValueError) -> str:
    message = str(exc)
    if message in {
        "Nur HTTPS-URLs sind erlaubt",
        "Interne Adressen sind nicht erlaubt",
        "URL ist zu lang (max 2048 Zeichen)",
        "Name ist zu lang (max 200 Zeichen)",
        "Diese Quelle existiert bereits.",
    }:
        return message
    return "Quelle konnte nicht hinzugefügt werden. Bitte Adresse und Einstellungen prüfen."
