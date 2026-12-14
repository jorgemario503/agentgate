# M02 operational assessment

## First live capture sample

One Slack session used DeepInfra and AgentDB 0.11.0 on December 9–10, 2026,
between 23:14 and 00:04 local time (UTC−06:00). A read-only SQLite snapshot
was compared with the saved transcript and its independent evidence archives.

| Measurement | Observed |
|---|---:|
| Transcript turns | 11 |
| Turns with tool activity | 9 |
| Live experience records | 9 |
| Duplicate live records or conflict links | 0 |
| Archived tool calls and results | 75 |
| Failed tool calls preserved in the archives | 5 |
| Inline evidence references that resolved | 10 of 10 |
| Total evidence archive size | 173,597 bytes |

Every tool turn had one live experience record. Neither of the two turns
without tools produced a record. The archives matched the complete sequence of
tool calls and results for each captured turn.

## File-heavy summary budget

The two largest stored summaries exceeded the 1 KiB target after dropping every
inline evidence reference. File paths accounted for most of the excess.
Rebuilding the summaries in memory from the saved evidence with the revised
writer kept exact call, status, and confirmed-file operation counts.

| Tool calls | Stored summary | Rebuilt summary | Inline references after rebuild |
|---:|---:|---:|---:|
| 35 | 1,805 B | 940 B | 2 |
| 24 | 1,383 B | 918 B | 2 |

Every retained reference resolved against the original archive. The rebuild
made no changes to the deployed database or archive files.

## Controlled DeepInfra replay

The end-to-end regression uses scripted provider responses, real file reads,
and an isolated AgentDB store. It reopens AgentDB, creates a fresh runner, and
redelivers the same transport message ID. The turn key still has one live
version, the previous version is archived, and both versions' evidence files
resolve after reopening the database again. The test reproduced a 2,522-byte
summary before the fix.

Keep capture enabled for further observation. One session covers basic
DeepInfra capture and evidence integrity. It provides no estimate of
long-term growth or latency and no live coverage for Fireworks or Local.
