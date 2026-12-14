# Public source update, 2026-12-14

This update continues the public main branch from 8c8cd2b5. It includes the Android client, device chat and offline history, desktop workspace, model and harness updates, and the WebUI startup fix for workspaces without a local configuration file.

## Local setup

- Follow [Getting started](GettingStart.md) and configure providers locally. Model bindings and account files are machine-specific.
- The coordinator uses the reserved documentation address 203.0.113.10. Replace the example address, instance ID and certificate pins with your deployment settings and provision the client trust certificate before building mobile clients.
- The API gateway is disabled by default. The public tree excludes account data, private project skills, conversation memory, runtime logs and local build artifacts.
- Benchmark examples use rewritten prompts, anonymous sample IDs and a public baseline. Results from private fixtures are not directly comparable.

## Verification

The WebUI production build and 22 focused frontend tests passed. A separate checkout of the staged source passed 83 backend tests covering startup, workspace defaults, transport boundaries, profiles, voice settings and peer networking. Full integration testing, signed client builds and deployment were outside this source update.
