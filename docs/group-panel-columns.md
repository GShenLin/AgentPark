# Group tasks and activity columns

> 历史记录：保留当时的实现、环境与验证结论；当前使用与合同请读[协作组指南](agent-groups-guide.md)。其他记录见[历史索引](history/README.md)。

Desktop Group panels show tasks on the left and activity on the right, with
independent scrolling. Plans and member details remain available in a folded
section below tasks. At widths up to 720 px, the same panel uses Tasks / Activity
tabs, initially showing Activity; mobile still omits member/plan management.

Each task owns its inline editor and draft. A group refresh does not overwrite
an open draft; saves retain the existing revision conflict checks and queue
feedback. Saving, cancelling, errors and dependency options stay with that task.

Completed tasks are collected in a collapsed Archive section, sorted by latest
update. This is a view of existing persisted `done` tasks, not a second lifecycle
state. Evidence, dependencies, IDs and history are retained. Reopening through
the ordinary status editor returns the task to the active list, subject to the
existing dependency rules. Opening or folding the archive creates no event or
agent notification.

Activity is rendered in descending sequence order. Initial opening and sending
show the newest events at the top. Older pages append below. During incremental
updates, the visible event and its offset anchor the reading position; a Back to
Latest button explicitly returns to the top. The former bottom-following resize
observer is removed because it could override manual scrolling during layout.
