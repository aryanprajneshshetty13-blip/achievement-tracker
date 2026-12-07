# Security Policy

## Supported Versions

| Version | Supported |
| ------- | --------- |
| `0.1.x` | Yes       |

## Security Design

Offline PC Achievement Tracker is designed to stay local and minimize attack surface:

- **Loopback-only binding**: Dashboard routes reject non-loopback bind addresses such as `0.0.0.0`.
- **SQLite integrity**: Uses parameterized SQLite queries in WAL mode; local user credentials use salted `scrypt` password hashes with HMAC-signed `HttpOnly` session cookies.
- **Sanitized customization & exports**: User-supplied HTML/CSS customization is sanitized and standalone `.html` showcase exports enforce Content Security Policy (`script-src 'none'`).
- **Zero hidden uploads**: Player Vault IDs, saves, and metadata stay strictly on the user's local machine.

## Reporting a Vulnerability

Please **do not open a public GitHub issue** with exploit details for security vulnerabilities.

Instead:
1. Open a private vulnerability report via GitHub **Security Advisories** on https://github.com/aryanprajneshshetty13-blip/achievement-tracker/security/advisories, or
2. Contact the maintainer through GitHub (`@aryanprajneshshetty13-blip`) with minimal reproduction details so a fix and new release can be shipped promptly.
