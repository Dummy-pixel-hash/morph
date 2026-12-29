# Security policy

MORPH is an experimental engineering project, **not a security-certified sandbox**. There is no supported production release or security-update schedule. Use only trusted guests and independently verified components. See [hardware access and security limits](docs/security.md) for the threat boundaries and remaining work.

## Reporting a possible vulnerability

**Do not disclose details in a public issue, discussion or pull request.** Check the repository’s [Security tab](https://github.com/Dummy-pixel-hash/morph/security). If GitHub offers **Report a vulnerability**, use that private form. If it is absent, this project has no confirmed private reporting route listed here. Withhold details until a private channel is confirmed. If necessary, ask only for a private contact route, without identifying the issue or affected component publicly.

In a confirmed private channel, include the affected revision, component, expected boundary, observed impact and a minimal sanitized description. Do not send personal logs, VM images, capture directories, clipboard contents, firmware state, TPM state, credentials or keys. No response time, bounty or fix is guaranteed. For an upstream issue, follow that project's own disclosure process.

## Before experimenting

- Keep host security settings and artifact checks intact. Integrity checks alone do not prove a publisher's identity. `qemu-check` executes the supplied binary; `doctor` creates a hardware partition.
- Leave networking and text sharing off unless needed. NAT can reach services accessible to the host, including LAN and VPN destinations. Shared text can be read or replaced by guest software. Never use secrets for a test.
- Keep guest storage, evidence and backups private and outside the checkout. Process limits and disk headroom checks do not protect against every failure or hostile guest.
