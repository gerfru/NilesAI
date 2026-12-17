# ADR-0002: Dependency provision via `Depends()` + typed `StartupContext`

**Status:** Accepted (rollout complete) · **Date:** 2026-06-15
**Driver:** Arch review HIGH #1 (service-locator `app.state`) + MED #6 (`StartupContext` defined but unused)

## Context

Every collaborator (agent, stores, actions, managers) was attached to the mutable
`app.state` at startup, and each route handler pulled what it needed out of it by
attribute name (`request.app.state.x`, often via `getattr(..., None)`). This is the
Service Locator anti-pattern: a handler's signature reveals nothing about what it
touches, coupling is invisible, and every test must build or mock a large `app.state`.
A typed `StartupContext` dataclass existed but was never constructed (dead code);
the `setup_*` functions returned untyped `dict[str, Any]`.

## Decision

- Build a single **typed `StartupContext`** during startup and expose it as
  `app.state.ctx` — the source of truth for dependency injection.
- Provide dependencies to route handlers via FastAPI **`Depends()`** provider
  functions (`sources/web/_deps.py`) that read from `app.state.ctx`, so each
  handler **declares** its dependencies in its signature.
- UI, API and webhook handlers receive only the collaborators they use.
  `SessionAuth` pairs the cookie serializer with the user store. Middleware
  reads the trusted proxy from the context; the Signal listener uses the
  `SignalContext` protocol. The lifespan owns the scheduler and job shutdown.

## Consequences

- Handlers declare dependencies explicitly; tests inject fakes directly instead
  of mocking `app.state`.
- No individual service attributes are mirrored on `app.state`. The architecture
  tests reject direct access from handlers. Request metadata such as the CSP
  nonce belongs on `request.state` and is not a service dependency.
