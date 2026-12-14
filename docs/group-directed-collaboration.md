# Directed collaboration and dependency scheduling

## Behavior

- A shared update is an `update` event with no outbox recipients. It appears in the
  conversation but never starts a model turn.
- Agent `group_send_message` requires one recipient. `group_post_update` records
  information; `group_broadcast_message` explicitly requests action from everyone
  and requires a reason. User input retains an explicit whole-group option and
  now also supports a selected recipient and silent updates on PC and mobile.
- Task creation notifies only an assigned owner whose dependencies are complete.
  Unassigned backlog items, routine progress/evidence, and plan edits are silent.
- Completion notifies the owners of downstream tasks only when all their
  dependencies are complete. Independent branches can run simultaneously. Multiple
  tasks for the same node use its existing serialized queue and durable batching.
- A ready successor owned by the completing agent can wake that same agent. At
  execution time, a queued task notification rechecks current ownership, completion
  and dependencies; an obsolete notification is cancelled before model invocation.
- This is task dependency scheduling, not a global editor lock. Shared Unreal
  editor operations still require coordination; independent offline work does not
  acquire a team-wide execution window.

The notification policy lives in `src/agent_groups/task_notifications.py`.
Task event payloads persist recipient-to-task identities in `action_tasks`.
Store version 4 migrates pending old task broadcasts once, preserving relevant
owner work and user/peer messages while cancelling unrelated old recipients.
No natural-language classifier or silent message-dropping heuristic is involved.

## Focused validation

- 72 domain/API/delivery tests passed. Cases include fork/join, all-dependency
  readiness, same-owner successors, busy-member batching, reassignment/completion
  before execution, strict message contracts, idempotency, visibility, migration,
  and existing group lifecycle behavior.
- Production frontend type check and build passed.
- Actual Chrome UI with paused fixture nodes: a direct action reached only its
  selected member; a shared update produced zero deliveries; explicit broadcast
  reached both members. The mobile composer was exercised at 393 px. Fixture was
  deleted through the application API. No page errors.
- Public cloud mobile route to the real SampleGame team: recipient selection and silent
  update controls verified, without sending work. Frontend artifact hashes were
  verified during cloud deployment; backup is
  `/opt/agentpark-coordinator/backups/webui-20260928T085054Z`.
