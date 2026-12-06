# Security Policy

## Supported Versions

Security fixes go into the `main` branch and ship with the next release. Releases are named by date (`vYYYY-MM-DD.N`).

| Version | Supported          |
| ------- | ------------------ |
| Latest release (`stable` image tag) | :white_check_mark: |
| `main` (`latest` image tag) | :white_check_mark: |
| Older releases | :x: |

**Recommendation:** Use the `stable` image tag, which always points to the newest release, and update when a new release is published.

## Reporting a Vulnerability

**Please do not report security vulnerabilities through public GitHub issues.**

If you discover a security vulnerability in DOCSight, please report it privately:

### Preferred Method: GitHub Security Advisories

1. Go to https://github.com/itsDNNS/docsight/security/advisories
2. Click "Report a vulnerability"
3. Provide details about the vulnerability

### Alternative: Email

Send an email to the maintainer with:
- Description of the vulnerability
- Steps to reproduce
- Potential impact
- Suggested fix (if you have one)

You can find the maintainer's contact information in the GitHub profile.

## What to Expect

- **Initial Response:** Within 48 hours
- **Status Update:** Within 7 days
- **Fix Timeline:** Depends on severity
  - Critical: Emergency patch within 24-48 hours
  - High: Patch within 1-2 weeks
  - Medium/Low: Next planned release

## Security Considerations

DOCSight is designed to run **100% locally** on your network:

- No external API calls (except optional integrations you configure)
- No telemetry or analytics
- No cloud dependencies

The [data contract](DATA_CONTRACT.md) defines which files are local user data, which files are system-owned, which generated artifacts can contain private information, and which fields require redaction before sharing exports or diagnostics.

### Maintainer notices and release checks

DOCSight can show maintainer notices for important project, upgrade, or safety information. These notices are designed for self-hosted environments and follow the same local-first privacy model as the rest of DOCSight.

Current notice behavior:

- Notices are bundled with the installed DOCSight release.
- Notice eligibility is evaluated locally against allowlisted fields such as notice ID, severity, location, audience, date window, and version constraints.
- Dismissals are stored locally in the DOCSight configuration by stable notice ID.
- Showing or dismissing a notice does not send telemetry, analytics, modem data, logs, credentials, tokens, configuration, usage information, or an installation ID anywhere.
- DOCSight does not fetch a remote notice feed or render remote HTML for maintainer notices.

Release update checks are also local-first and operator-controlled:

- `update_check_enabled` / `UPDATE_CHECK_ENABLED` controls whether DOCSight checks the public GitHub Releases API for newer DOCSight versions.
- Release update checks are disabled by default.
- When enabled, the check fetches public release metadata only; it does not upload telemetry, analytics, modem data, logs, credentials, configuration, usage information, or an installation ID.
- If GitHub is offline or unreachable, the check fails silently and the local instance remains usable.

If a remote notice feed is added in a future release, it must preserve the self-hosted trust model:

- It must be explicitly opt-in and disabled by default.
- Settings must show the feed URL and explain what is fetched.
- The feed may only provide a public JSON document with allowlisted fields.
- DOCSight must not upload private payloads, identifiers, analytics, or modem data while checking notices.
- Remote HTML, untrusted Markdown, scripts, and tracking pixels are not allowed.
- Offline or unavailable feeds should fail silently and keep the local instance usable.

Modal or blocking notices are not allowed for normal release notes, feature announcements, fundraising, or general project updates. Use non-blocking dashboard or Settings/About notices for those cases. A modal notice is only appropriate for rare admin safety cases where acknowledgement protects the local installation, such as a required local migration, backup verification before a risky upgrade, or a strongly recommended security or data-integrity action.

## Security Features

### Authentication

DOCSight includes built-in authentication protecting all routes:

- **Admin password** — hashed with Werkzeug (`scrypt` or `pbkdf2`). Plaintext passwords from older versions are auto-upgraded to hashes on first login.
- **Session-based login** — browser sessions use Flask's signed cookies and are valid for a rolling 30 days by default. Operators can set `SESSION_LIFETIME_DAYS`; values are bounded to 1–365 days, and malformed values safely use the 30-day default.
- **API tokens** — Bearer token authentication for programmatic access (see [API Token Security](#api-token-security) below).

DOCSight is never open by accident. Until an admin password exists, every page and API answers only with the "Set an admin password" step, and the first password can only be set within 15 minutes after DOCSight starts. After that, the page asks for a restart, so an instance that was left unclaimed cannot be taken over later by someone else on the network; the owner usually triggers the restart, for example by updating. The first submission wins and signs that browser in. Running without a password is a deliberate choice: set `AUTH_DISABLED=true`, and DOCSight shows a warning in the log, in Settings and in Doctor. Demo mode and the Windows desktop app, which only listens on the local computer, need no password.

All routes are protected by the `require_auth` decorator. Community module routes that do not use it still require a sign-in, with the same token rules. API tokens work only on `/api/` routes. They can read data, but they can only change data on routes that are explicitly open to integrations (see [API Token Security](#api-token-security)). Pages such as the dashboard and Settings, and everything else that changes state, such as settings, token management, backup and restore, modules and themes, and connection tests, require a session login. A token gets `403` there.

Changes from other websites: browsers say where a request comes from in `Sec-Fetch-Site`, and DOCSight refuses writes that another site makes a browser send. Over plain HTTP in the LAN browsers send no such header; a browser write that carries an `Origin` must then match DOCSight's own scheme and host, so a reverse proxy has to pass the original `Host` header. Without either header, an instance without a password (`AUTH_DISABLED=true`, demo mode, the desktop app) then accepts a write only with the header `X-DOCSight-Request: 1`, which no other website can make a browser send, or with a Bearer API token. DOCSight's own pages send the header on every change; scripts that write to a password-free instance without a token must add it. The sign-in, password setup and sign-out forms keep working as plain forms.

Session cookies remain `HttpOnly` and use `SameSite=Lax`, allowing navigation from external top-level links without allowing normal cross-site subrequests to carry the cookie. Browser sessions are bound to the currently effective admin-password representation with a keyed, non-reversible marker. Changing or removing the password in Settings rotates the persistent signing key and logs out all browsers; environment-backed password changes also invalidate prior sessions when they are next used. Unchanged saved-secret masks, omitted password fields, unrelated settings saves, and safely detected re-entry of the same password do not invalidate sessions.

The session key is stored in `DATA_DIR/.session_key`, so normal restarts with the same data directory preserve valid logins. Backups leave out `.session_key` and `.auth_state`, and a restore ignores them in older backups. `DATA_DIR/.auth_state` stores only a keyed fingerprint of the effective authentication state so that observed password removal and later same-value re-enablement cannot revive an old cookie. Both files are atomically written with mode `0600`. Cookies created before password binding was introduced do not contain the required marker and require a one-time login after upgrade. DOCSight does not store the admin password, its hash, or a reusable unkeyed password-derived value in either the cookie or auth-state file.

For HTTPS deployments, enable trusted reverse-proxy mode with `REVERSE_PROXY`; DOCSight then keeps the session cookie `Secure`, so it is sent only over HTTPS. Do not expose an authenticated instance over unencrypted remote HTTP.

### Reverse-Proxy Path Prefixes

DOCSight Core has two generic ways to learn an external URL mount after a reverse
proxy strips that mount from the upstream request path:

- **Explicit mode:** set `BASE_PATH` to the exact external mount. This is the
  preferred mode when deployment configuration already knows the mount.
- **Trusted-prefix mode:** set `REVERSE_PROXY_PREFIX` to the exact number of
  trusted `X-Forwarded-Prefix` hops. Hop selection is right-to-left and fails
  closed when the chain is missing, too short, malformed, or ambiguous.

If explicit `BASE_PATH`, a selected trusted header value, and an existing WSGI
`SCRIPT_NAME` are present together, all selected sources must agree after strict
normalization. Explicit root (`BASE_PATH=/`) participates in that agreement.
Malformed values and disagreements receive a generic, unreflected bad request;
mount values are not written to that response or application logs.

The edge proxy must accept DOCSight only on the configured same-origin mount,
strip that prefix before forwarding, and strip any client-supplied
`X-Forwarded-Prefix`. In trusted-prefix mode it must replace the header with its
own canonical value or chain. Never append to an untrusted incoming value.
`REVERSE_PROXY` separately controls trust for client/protocol forwarding and
secure cookies; it does not enable URL-prefix trust.

A Home Assistant-shaped mount does not give DOCSight Core a Home Assistant
identity or session. Home Assistant may authenticate access to its Ingress
gateway, but DOCSight keeps its own authentication boundary. See the
[path-prefix reverse-proxy guide](https://github.com/itsDNNS/docsight/wiki/Reverse-Proxy#path-prefixes) for configuration and
healthcheck examples.

### Login Rate Limiting

Failed login attempts are rate-limited per IP address:

- **5 attempts** within a **15-minute** window before lockout
- **Exponential backoff** starting at 30 seconds, doubling with each additional failed attempt (30s, 60s, 120s, ... up to 7680s)
- Rate-limited login attempts are rejected with a lockout message showing the remaining wait time

Rate limit counters are stored in memory and reset on application restart.

### API Token Security

API tokens follow security best practices:

- **Cryptographically random** — generated with `secrets.token_urlsafe(48)`
- **Prefixed** — all tokens start with `dsk_` for easy identification in logs and secret scanners
- **Hash-only storage** — only a Werkzeug hash is persisted; the plaintext token is shown once at creation and never stored
- **Prefix display** — the first 8 characters (`dsk_XXXX`) are stored separately for identification in the UI
- **Last-used tracking** — each successful token use updates a `last_used_at` timestamp
- **Revocation** — tokens can be revoked instantly; revoked tokens are rejected on all subsequent requests
- **Limited rights** — a token can read data from `/api/` routes. It can change data only where integrations need it: triggering a poll or a speedtest run, acknowledging events, creating and updating journal entries and incidents, pinning connection-monitor days, and fetching the BQM graph. Tokens cannot delete or bulk-import anything, upload attachments, or reach settings, token management, backup and restore, server directory browsing, modules and themes, connection and notification tests, connection-monitor targets and traceroutes, compensation claims and letters, or demo migration. Refused token requests are written to the audit log
- **Restore keeps current tokens** — restoring a backup keeps the API tokens of the running instance, so a token revoked after the backup was made stays revoked

### Security Headers

DOCSight sets the following headers on every response:

| Header | Value |
| --- | --- |
| `Strict-Transport-Security` | `max-age=31536000; includeSubDomains` |
| `Content-Security-Policy` | `default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com; img-src 'self' data: blob: https:; connect-src 'self'; object-src 'none'; base-uri 'none'; require-trusted-types-for 'script'; trusted-types docsight` |
| `X-Frame-Options` | `DENY` |
| `X-Content-Type-Options` | `nosniff` |
| `X-XSS-Protection` | `1; mode=block` |
| `Referrer-Policy` | `strict-origin-when-cross-origin` |

Two rules relax only while an enabled community module still needs them, and Doctor names that module: a module with inline JavaScript keeps `'unsafe-inline'` in `script-src`, and a module that runs JavaScript without `"trustedTypes": true` in its manifest moves the Trusted Types rules into `Content-Security-Policy-Report-Only`.

If you run DOCSight behind a reverse proxy, the proxy does **not** need to duplicate these headers.

### Encryption at Rest

Modem credentials and other secrets are encrypted at rest using **Fernet** (AES-128-CBC + HMAC-SHA256):

- Encrypted fields: `modem_password`, `mqtt_password`, `speedtest_tracker_token`, `notify_webhook_token`, `notify_apprise_key`, `notify_apprise_token`, `notify_pwa_push_vapid_private_key`
- Encryption key stored in `data/.config_key` (auto-generated on first run, file permissions set to `600`)
- The admin password is **hashed** (not encrypted) via Werkzeug and stored separately

### Audit Logging

Security-relevant events are logged to the `docsis.audit` logger:

- Login attempts (successful and failed)
- Rate-limit triggers
- Password hash auto-upgrades
- Configuration changes (with changed keys listed)
- API token creation and revocation

**Structured JSON output** can be enabled by setting `DOCSIGHT_AUDIT_JSON=1`. This produces log lines like:

```json
{"ts": "2025-01-15T10:30:00", "level": "INFO", "event": "Login successful: ip=192.168.1.10"}
```

## Running Securely

**Docker (Recommended):**
- Container runs as non-root user
- No host network mode (bridge networking)
- Data volume isolates database

**Network Exposure:**
- By default, DOCSight listens on `0.0.0.0:8765`
- For single-user setups, bind to localhost only: `-p 127.0.0.1:8765:8765`
- For LAN or remote access, use a [reverse proxy](https://github.com/itsDNNS/docsight/wiki/Reverse-Proxy) with HTTPS

**Modem Credentials:**
- Stored encrypted in `data/config.json` (Fernet symmetric encryption)
- Key stored in `data/.config_key` (generated on first run)
- Keep `data/` directory permissions restricted

## Known Limitations

- **In-memory rate limits** — login attempt counters are lost on restart
- **Modem credentials in memory** — required during polling cycles
- **MQTT credentials** — stored encrypted, but sent over the network to the MQTT broker (use TLS on the broker side)

## Security Best Practices

1. **Keep DOCSight updated:** Run `docker pull` regularly
2. **Restrict network access:** Use a reverse proxy with HTTPS for remote access
3. **Use strong modem passwords:** DOCSight inherits your modem's security
4. **Review audit logs:** Check `docker logs docsight` or enable JSON audit logging for structured analysis
5. **Backup your data:** `data/` directory contains all configuration and history
6. **Protect backup archives:** Backups contain the encryption key for stored credentials; store and transfer them like credentials

## Defensive Review Checklist

Maintainers use this checklist when reviewing changes that touch integration or export boundaries. Changes should include or update focused regression coverage for the affected boundary before merging.

- **Modem/router response parsing** — driver code parses untrusted modem firmware output and must tolerate missing, malformed, or unexpected fields without crashing the poller.
- **Import/export paths** — backup, history import, AI/LLM export, journal import, BQM image import, and report output handle user-supplied files or produce shareable evidence.
- **Local authentication/session handling** — login, session cookies, the `require_auth` decorator, and Bearer token verification.
- **Token, credential, and private config metadata storage** — Fernet-at-rest storage for modem, webhook, Apprise sidecar, and PWA Web Push VAPID private-key secrets plus report customer defaults, hash-only persistence for the admin password and API tokens, and config redaction.
- **MQTT/Home Assistant integration payloads** — outbound notifier payload shaping, severity mapping, length limits, and log redaction for webhook URLs.
- **Module/plugin manifest loading** — manifest validation and the install/list API surface.
  Theme installs return HTTP 409 for existing destination files, directories, or
  symlinks before downloading. Installation paths must resolve strictly below
  `MODULES_DIR`, rejecting aliases to the root or outside it. Installers must pass
  new targets to the downloader because failed downloads can remove that tree.
- **Docker/self-hosted runtime defaults** — bundled image defaults, secret bootstrap, and end-to-end auth on a fresh deployment.
- **Rate limiting or abuse resistance** — login backoff and capture guardrails.
- **Test fixtures and documentation examples** — fixtures and public docs should avoid reusable-looking secrets so that example values cannot be mistaken for credentials.

## Third-Party Dependencies

DOCSight uses Python libraries from PyPI. We monitor dependencies for known vulnerabilities:

- `dependabot` is enabled for automated security updates
- Review `requirements.txt` for the full list

If you discover a vulnerability in a dependency, please report it to the upstream project and open an issue here referencing it.

## Disclosure Policy

- We follow **coordinated disclosure**
- Security fixes are released as soon as possible
- Credit is given to reporters (unless they request anonymity)
- After a fix is released, details may be published in GitHub Security Advisories

Thank you for helping keep DOCSight and its users safe!
