Oracle source: Codex session sample-f53ada45966f,
turn sample-ee8ea10d1207.

The observable acceptance contract is:

- desktop and mobile render the same reusable error-toast implementation;
- the toast is accessible as an alert and can be closed manually;
- errors automatically disappear after five seconds;
- replacing an error clears the prior timer, and component disposal clears timers;
- the legacy mobile-only error presentation is removed;
- the web UI production build passes.

This oracle is hidden from both benchmark runners.
