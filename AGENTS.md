<!-- polylane:start -->
## Investigate production (runbook first)

**Default:** [`docs/prod-incident-runbook.md`](docs/prod-incident-runbook.md) — PingZen + PostHog + VPS/Cursor. Do not block on Polylane.

[Polylane](https://polylane.com/?ref=github.onboarding-pr) is optional (Issues → investigate → PR). Free-tier AI credits often run out mid-month; MCP reads stay available when the server is up.

1. Runbook first for errors, spikes, deploys, missing signals, infra.
2. Polylane MCP only if ready and useful (existing Issue / PR impact). Skip when credits/MCP are dead.
3. Polylane PR merge/close → also close the source Issue — see `.cursor/rules/polylane-pr-merge.mdc`.
<!-- polylane:end -->
