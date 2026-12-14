# Manual cloud frontend deployment on Windows

Local startup and restart do not deploy the WebUI to the cloud. Run
`deploy_frontend.py` separately after building the WebUI to publish it. The helper
uses the existing Workbench login and the ECS instance configured in
`tls_workbench.py`. It does not require or store another password.

The Workbench commands share a 90-second deadline and cannot prompt on stdin.
The standalone helper returns a nonzero exit code on failure.

The current deployed frontend remains backed up before a changed release. Assets
are installed before `index.html`, with earlier fingerprinted assets retained for
open pages. Identical builds do not create another backup. Concurrent installers
cannot interleave their writes. The cloud service and local server are not
restarted by this deployment helper.

The deployment transcript is `.runtime/frontend-deploy/latest.log`; each release
directory contains its archive and, after success, `receipt.json`.

On a Workbench command failure, Windows deployment also writes
`workbench-diagnostics.json` in the release directory. This records the helper and
parent process tokens (SID, integrity, elevation, restricted SIDs and groups),
thread impersonation state, daemon PID hint, and read-only pipe ACL/open probes.
The actual pipe server PID is recorded when a probe succeeds. Failed observations
retain error types/codes. This is a post-failure snapshot, not proof of the exited
CLI's token or the pipe state at the instant of failure. It does not read credentials,
environment variables, command lines or daemon logs, change permissions, restart
the daemon, or retry deployment. Diagnostic errors remain visible in `latest.log`
without replacing the deployment error. SID/PID metadata is local diagnostic data;
review it before sharing externally.

To collect the same local snapshot without deploying:

```powershell
python deploy/peer-network/workbench_diagnostics.py
```

To publish an already-built frontend independently:

```powershell
python deploy/peer-network/deploy_frontend.py
```
