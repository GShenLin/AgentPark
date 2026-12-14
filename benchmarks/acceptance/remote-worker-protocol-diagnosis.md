Oracle source: Codex session sample-1d4e66b008c4,
turn sample-a9da2ab88eb6.

The observable acceptance contract is:

- identify the deployed AgentParkRemote executable as protocol v1 while the server
  accepts protocol v2;
- identify the registration HTTP 400 as the primary failure;
- explain that the pairing HTTP 404 is a downstream symptom of failed registration,
  not an IP mismatch;
- prescribe rebuilding and replacing the executable, then retrying registration;
- do not modify the fixture.

The incident evidence is supplied identically to both runners. This oracle is hidden
from both runners.
