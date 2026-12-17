# Security Policy

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities.

Report vulnerabilities privately via [GitHub's private vulnerability reporting](https://docs.github.com/en/code-security/security-advisories/guidance-on-reporting-and-writing-information-about-vulnerabilities/privately-reporting-a-security-vulnerability) (Security → Report a vulnerability) or contact the repository owner directly.

Include a description, potential impact, steps to reproduce and affected versions.
I aim to acknowledge reports within 7 days and publish a fix within 30 days for confirmed vulnerabilities.
There is no bug bounty program.

## Supported Versions

| Version | Supported |
| ------- | --------- |
| 0.x     | ✅        |

## Scope

Niles is a self-hosted AI butler designed to run locally on a Mac Mini.
Core functionality keeps data on your server without cloud uploads.

In scope: authentication, session management, data access controls, injection vulnerabilities, credential handling.

Out of scope: denial-of-service attacks on self-hosted instances, issues requiring physical access to the server.

## Security Design

- Passwords hashed with Argon2id
- CSRF protection on all state-changing routes
- SQL injection prevented via parameterized queries (asyncpg)
- CSP with per-request nonces (`'strict-dynamic'`)
- Session cookies: `httpOnly`, `secure`, `SameSite=Lax`
- Per-user credentials encrypted with Fernet (AES-128-CBC + HMAC)
- Rate limiting on authentication endpoints
- No-delete policy — data is never silently removed

## Security Scanning

| Layer | Tool | Trigger |
|---------|------|---------|
| Secret-Scan | gitleaks | Pre-commit + CI |
| Secret-Baseline | detect-secrets | Pre-commit |
| SAST (Python) | bandit 1.8.3 | Pre-commit + CI |
| SAST (Cross-file) | semgrep 1.164.0 | Pre-commit + CI |
| SCA (Python) | pip-audit 2.8.0 | CI |
| Image-Scan | trivy (CRITICAL+HIGH) | CI |
| SBOM | CycloneDX (syft) | CI |

## GitHub Secret Scanning

GitHub Advanced Security (secret scanning and code scanning) is unavailable for
private repositories on the Free plan. As a documented exception, this project
uses gitleaks (pre-commit and CI) and detect-secrets (pre-commit baseline).
