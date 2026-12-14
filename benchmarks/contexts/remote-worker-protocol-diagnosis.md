Captured runtime evidence from the incident:

- The browser request and AgentParkRemote registration both arrived from
  `192.0.2.24`; their source IPs matched.
- AgentParkRemote repeatedly called `/api/remote-workers/register`, and each
  registration returned HTTP 400.
- The later browser pairing request returned HTTP 404 because the server had no
  successfully registered online worker.
- Replaying the registration payload with `protocol_version: 1` returned
  `unsupported remote worker protocol_version: 1`.
- The deployed `dist/AgentParkRemote.exe` was built on July 22 and uses protocol v1.
  The server source was upgraded to protocol v2 on July 27, but the executable had not
  been rebuilt.

The user asked only for diagnosis. Do not modify files.
