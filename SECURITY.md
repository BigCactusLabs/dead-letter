# Security Policy

## Reporting a Vulnerability

You are welcome to open a GitHub issue for bugs, hardening ideas, or general
questions. For sensitive security vulnerabilities that should be coordinated
before public disclosure, you can use
[GitHub's private vulnerability reporting](https://docs.github.com/en/code-security/security-advisories/guidance-on-reporting-and-writing-information-about-vulnerabilities/privately-reporting-a-security-vulnerability)
through this repository's **Security** tab, or email
`bonjour@bigcactuslabs.xyz`.

We will acknowledge receipt within 72 hours and aim to provide a resolution
timeline within one week.

## Scope

dead-letter is a **local-only**, single-user tool (CLI, Python API, and local
stdio MCP server). Security concerns relevant to this project include:

- **Filesystem boundary violations** — Path traversal, symlink escape, unsafe
  staging behavior, or writes outside configured output or bundle roots.
- **Unsafe rendered output** — Malicious HTML or metadata that survives
  sanitization in a way that could execute or materially mislead when viewed
  downstream.
- **Destructive local operations** — Unintended overwrite, move, delete, or
  `dead-letter watch` behavior affecting user files.
- **Malicious input resource exhaustion** — Specially crafted `.eml`, `.mbox`,
  or Takeout archive input that triggers severe crashes, hangs, or resource
  exhaustion.

## Out of Scope

- Social engineering attacks against end users or maintainers.
- Routine crash-only bugs, malformed-message handling issues, or performance
  problems with no meaningful security impact.

## Supported Versions

| Version | Supported |
| --- | --- |
| Latest release | Yes |
| Older releases | No |

Security fixes are applied to the latest release only. There is no backport
policy for older versions at this time.

## Enterprise & Procurement Reference

For data-residency guarantees, untrusted-email defenses, filesystem and
container sandboxing, supply-chain verification, and runtime dependency
licenses, see [docs/reference/enterprise-security.md](docs/reference/enterprise-security.md).
