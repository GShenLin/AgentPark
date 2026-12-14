# Config Contract

[Platform concepts](platform-concepts.md) · [Runtime state](runtime-state-machine.md) · [Development](development.md)

Configuration is the platform's declarative surface: it selects behavior, capabilities and execution environment. Persistent configuration, live runtime state and conversation records have separate owners.

With the default memories root, node instance configuration normally lives at:

```text
memories/<graph_id>/<node_id>/config.json
```

The file must be a JSON object. Missing files, invalid JSON, and non-object JSON are distinct errors on strict paths.

The memories root is configurable, and stored node locations are resolved by the backend. Use **CopyNodePath** or the node path API to locate an instance rather than deriving a path from its display name.

`node_id` is the stable storage and reference identity. `DisplayName` is the independent, non-empty display label. Renaming a node posts `{"DisplayName":"New label"}` to its `/rename` endpoint and only changes that label. Duplicate labels and characters unsuitable for folder names are allowed. Directories, memory ownership, sessions, group membership, schedules, notes and routes retain their original identity. Existing node configs migrate their former `name` field to `DisplayName` at the config boundary; subsequent writes store the new field.

## Persistent Configuration And Runtime Projection

`NodeConfigService.read_persistent_strict()` reads disk configuration. `read_strict()` merges it with the process-local `RuntimeStateMemoryStore`; an API config response may therefore include runtime fields that are not stored in the file.

Writes split persistent and runtime fields. Persistent changes use the file transaction path; live state, queues, current work and projections go to the memory store. `patch_persistent_fields()` rejects runtime fields. Runtime-only updates are not a durable task queue or a crash-recovery checkpoint. Managed restart snapshots have a separate contract in [Runtime state](runtime-state-machine.md).

Current node config schema:

```json
{
  "schemaVersion": 2
}
```

Configs without `schemaVersion` are treated as schema version 1. Reads migrate version 1 to version 2 in memory; the next service-owned write persists version 2. Non-integer, less-than-1, or future schema versions are explicit format errors. Schema migration and validation belong in `node_config_schema`, used by `NodeConfigService` and the sync import boundary.

## Strict Paths

These operations use strict reads and must surface the original failure:

- WebUI node config Apply: `POST /api/nodes/instances/{node_id}/config`
- node config listing: `GET /api/nodes/instances/configs`
- `manage_agent_capabilities`
- `python -m src.cli config validate`
- `python -m src.cli capabilities list|enable|disable`

Strict paths must not convert read failures to `{}` or overwrite a damaged file with defaults.

## Optional Paths

Runtime recovery paths may use optional reads when missing config is an expected condition. The function name must make that behavior explicit, for example `read_node_config_optional`.

Optional reads only tolerate a missing path or missing file. Invalid JSON, non-object JSON, and unsupported `schemaVersion` values still raise explicit errors. Optional reads are not valid for user-visible Apply/list/capability mutations.

## Writes

Node config writes go through `NodeConfigService` and `src.file_transaction.atomic_write_text`.

The write path:

- normalizes the config schema version,
- serializes writes per config path,
- writes a temporary file first,
- uses `os.replace` through the shared retry helper,
- preserves the real exception message when replacement continues to fail.

## Mutation Result

Config mutation APIs return:

- `before`
- `after`
- `changed_fields`
- `effective`
- `warnings`

Capability and WebUI mutations currently use `effective: "next_agent_run"`. This describes configuration selection, not the lifetime of a Skill explicitly activated during a run; see [Capability System](capability-system.md#effective-time).

Ordinary nodes created from a Profile own their copied configuration. Companion and background inference tasks resolve referenced profiles when used. The [preset guide](settings/presets-companion.md#修改预设会影响谁) documents those distinct lifecycles.

## Graph Configs

Graph topology configuration lives at:

```text
memories/<graph_id>/config.json
```

Graph config files must also be JSON objects. Graph load, graph list, graph runner topology reads, event dispatch, and `doctor` must surface invalid JSON or non-object JSON instead of treating the graph as empty.
