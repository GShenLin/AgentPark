# Task save and group reply feedback

## Changes

- Task rows and save results derive feedback from actual task dependencies,
  delivery records and member state: unassigned, waiting for dependencies,
  queued, paused, processing, completed, or failed.
- Save feedback uses the returned revision until refreshed group data catches up.
- User task creation/update deliveries publish the final answer into the group
  exactly once, carrying request sequences and task IDs. Replies do not notify peers.
- A title change is actionable like a description change. An unchanged save
  produces no event or repeated execution.
- Ordinary peer progress and failed executions are not published as successful
  user task answers.
