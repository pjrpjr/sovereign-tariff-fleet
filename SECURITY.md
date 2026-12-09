# Security Policy

## Supported Versions

| Version | Supported |
| --- | --- |
| `3.0.x` | Yes |
| `2.x` | Security fixes backported to `3.0.x` |
| `< 2.0` | No |

## Reporting a Vulnerability

Please do **not** open public GitHub issues for suspected security vulnerabilities, credential leaks, or statutory-solver integrity bypasses.

Report privately via:
- **GitHub Private Vulnerability Reporting** (`Security` -> `Advisories` -> `Report a vulnerability` on `pjrpjr/sovereign-tariff-fleet`), or
- **Email**: `clearing-desk@agentmail.to` with subject `[SECURITY] sovereign-tariff-fleet: <summary>`.

We acknowledge reports within 48 hours and coordinate remediation and disclosure before publishing advisories.

## Security Design Guarantees

- **Zero hardcoded credentials**: All external API keys are resolved at runtime from environment variables or local `0600` credential stores and redacted from logs, HTTP responses, and error payloads.
- **No synthetic economic fabrication**: Missing importer/BOM/entry values return `null` (`None`) rather than fabricated estimates.
- **Statutory legal boundaries**: Formal CBP ACE filing (`19 CFR Part 111`), binding federal bid submission (`48 CFR 9.1`), and CIT litigation (`28 U.S.C. § 1581`) require licensed/registered counterparties and are never bypassed autonomously.
