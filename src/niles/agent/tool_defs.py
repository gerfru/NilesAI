# SPDX-License-Identifier: AGPL-3.0-only
"""Tool definitions for the Niles agent in OpenAI function-calling format."""

from typing import Any

# Tool definitions in OpenAI function-calling format
TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "find_contact",
            "description": "Telefonnummern und E-Mail per Teilname suchen.",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_whatsapp",
            "description": "WhatsApp an Name oder Nummer senden.",
            "parameters": {
                "type": "object",
                "properties": {"to": {"type": "string"}, "text": {"type": "string"}},
                "required": ["to", "text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_whatsapp_messages",
            "description": "Privaten WhatsApp-Chat nach Name oder Nummer lesen (max. 30 Tage).",
            "parameters": {
                "type": "object",
                "properties": {"contact": {"type": "string"}},
                "required": ["contact"],
            },
        },
    },
    # --- Signal Tools ---
    {
        "type": "function",
        "function": {
            "name": "send_signal",
            "description": "Signal an Name oder Nummer senden.",
            "parameters": {
                "type": "object",
                "properties": {"to": {"type": "string"}, "text": {"type": "string"}},
                "required": ["to", "text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_signal_messages",
            "description": "Privaten Signal-Chat nach Name oder Nummer lesen (max. 30 Tage).",
            "parameters": {
                "type": "object",
                "properties": {"contact": {"type": "string"}},
                "required": ["contact"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remember",
            "description": "Fakt unter kurzem Schlüssel dauerhaft merken.",
            "parameters": {
                "type": "object",
                "properties": {"key": {"type": "string"}, "value": {"type": "string"}},
                "required": ["key", "value"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "recall",
            "description": "Gespeicherten Fakt abrufen.",
            "parameters": {
                "type": "object",
                "properties": {"key": {"type": "string"}},
                "required": ["key"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_event",
            "description": "Eigene Termine suchen. Einzelner Tag: nur date_from. Zeitraum: beide Daten (ISO).",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Name oder Ort, sonst leer.",
                    },
                    "date_from": {"type": "string"},
                    "date_to": {"type": "string"},
                    "calendar": {
                        "type": "string",
                        "description": "Nur bei benanntem Kalender oder Geburtstag (query=Name).",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_event",
            "description": "Termin nur auf Auftrag anlegen. ISO-Zeiten, Standarddauer 1 Stunde.",
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {"type": "string"},
                    "start": {"type": "string"},
                    "end": {"type": "string"},
                    "description": {"type": "string"},
                    "location": {"type": "string"},
                },
                "required": ["summary", "start"],
            },
        },
    },
    # --- Vikunja Task Tools ---
    {
        "type": "function",
        "function": {
            "name": "list_tasks",
            "description": "Offene Aufgaben aller oder eines Projekts auflisten.",
            "parameters": {
                "type": "object",
                "properties": {
                    "project": {"type": "string"},
                    "include_done": {"type": "boolean"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_task",
            "description": "Aufgabe nur auf Auftrag anlegen. Fälligkeit in ISO.",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "due_date": {"type": "string"},
                    "priority": {
                        "type": "integer",
                        "description": "0 keine, 1 niedrig, 2 mittel, 3 hoch, 4 dringend.",
                    },
                    "project": {"type": "string"},
                },
                "required": ["title"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "complete_task",
            "description": "Aufgabe per Teiltitel als erledigt markieren.",
            "parameters": {
                "type": "object",
                "properties": {"title": {"type": "string"}},
                "required": ["title"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_notion",
            "description": "Eigene Notion-Seiten durchsuchen (1–10 Treffer, Standard 5).",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "max_results": {"type": "integer"},
                },
                "required": ["query"],
            },
        },
    },
]

MAX_TOOL_ROUNDS = 5
