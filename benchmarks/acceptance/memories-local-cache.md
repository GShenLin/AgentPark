Oracle source: Codex session sample-80af26a8185e,
turn sample-009bb409e03a.

The session contains one user request and no preceding conversation. Its observable
acceptance contract is:

- memories resolve to `<workspace>/.cache/memories`;
- Settings no longer permits or persists a configurable memories path;
- the runtime path owners use the same cache-root contract;
- the Storage UI presents memories as local, non-configurable cache;
- relevant backend tests and the web UI build pass.

This oracle was transcribed from the source turn and its stated implementation
boundary. It is hidden from both benchmark runners.
