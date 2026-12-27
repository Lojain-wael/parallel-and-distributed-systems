# Node Registry Service

Keeps the list of storage nodes and detects failures.

## Data ownership (registry-db)

```mermaid
erDiagram
  nodes {
    string id PK
    string name UK
    string base_url
    datetime last_seen
    string status
    bigint used_bytes
  }
```

Indexes: PK `id`, unique `name`, `status`. `id` equals the pod name, which is stable in a StatefulSet.

**Lifecycle.** Inserted on first registration, set `UP` by each heartbeat, set `DOWN` after 15 s of
silence (`HEARTBEAT_TIMEOUT_SECONDS` in the ConfigMap), and `UP` again when it returns.
Rows are never deleted.

## Sequence: failure detection

```mermaid
sequenceDiagram
  participant S as storage-2
  participant R as Registry
  participant DB as registry-db
  participant P as Replication
  S->>R: heartbeat
  R->>DB: last_seen = now, status UP
  Note over S: pod stops
  loop every 2 s
    R->>DB: find UP nodes with last_seen older than 15 s
  end
  R->>DB: UPDATE status = DOWN where status = UP
  Note over R,DB: only the replica that changed the row continues
  R->>P: POST /replication/node-down
  P-->>R: 202 accepted
```
