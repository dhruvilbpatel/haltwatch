# Security policy

## Reporting a vulnerability

Please report security problems privately, not in a public issue: use **Report a
vulnerability** on this repository's
[Security tab](https://github.com/dhruvilbpatel/haltwatch/security/advisories/new).

Include what you found, how to reproduce it, and what an attacker could do with it. I'll reply as soon
as I can. Once a fix is released, the advisory is published with credit to you,
unless you'd rather stay anonymous.

## Supported versions

Haltwatch is pre-1.0: fixes go into the latest release only. Upgrade by setting
`HALTWATCH_VERSION` to the new release and running `docker compose pull && docker compose up -d --wait`.

## Scope

In scope: the server (API, worker, dashboard), the Python SDK, and the Docker images and
Compose files in this repository. The demo stack (`deploy/demo`) is for local trials only and
uses fixed, public test settings; don't expose it to a network.
