# ADR-0003: Data access via Stores, never raw SQL in the action layer

**Status:** Accepted · **Date:** 2026-06-16
**Driver:** Arch review HIGH #2 (data-access bypass — raw `asyncpg` queries scattered through the action/service layer)

## Context

Database access used to be spread across the action layer: actions ran `asyncpg`
queries (`fetch`/`fetchrow`/`fetchval`/`execute`) directly. That made the data-access
boundary invisible, duplicated query logic, and — most importantly — pushed per-user
scoping into ad-hoc call sites, where a missing `WHERE user_id = …` is a cross-tenant
leak (the same root cause as the W2 fail-closed isolation fix).

## Decision

- All persistence lives in dedicated **Store classes** (`*_store.py`): `ContactStore`,
  `EventStore`, plus the existing `WhatsAppSessionStore`, `VikunjaCredentialStore`,
  `SignalMessageStore`, `MemoryStore`, `UserStore`, `SettingsStore`.
- The **action/service layer never imports `asyncpg`** and never runs SQL directly —
  it goes through a Store.
- **Per-user scoping is enforced inside the Stores** and fails closed: a query without
  a resolved `user_id` returns nothing rather than spanning all tenants.
- `tests/test_architecture.py` checks Python ASTs recursively for query calls,
  runtime driver imports, reverse dependencies and cycles. Type-only imports are
  excluded. The tool registry deliberately imports its own handlers.

## Consequences

- Clear, testable data-access boundary; query logic and scoping live in one place.
- Tests inject fake Stores instead of mocking a database.
- CardDAV uses `ContactStore` for both contacts and sources. User requests require
  an owner for source lookup and removal; global scheduling uses separate methods.
  `WhatsAppSessionStore` resolves the scheduled briefing recipient and owner together.
- `EventStore` owns calendar sources and event writes. Only the scheduler loads
  enabled sources across users. ICS and CalDAV expand recurrences before the
  store replaces each series in one transaction, including empty windows.
- New offenders are caught automatically by the fitness test.
- The test records remaining query counts and driver imports by module. Shrink
  these exceptions when moving queries into Stores. `memory/history.py` is a
  persistence adapter; migrations, startup probes and CLI setup are infrastructure.
