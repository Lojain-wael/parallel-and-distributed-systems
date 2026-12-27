# Storage Node Service

Stores chunk bytes on its own volume. Three instances: `storage-0`, `storage-1`, `storage-2`.

## Data ownership (SQLite on each pod's volume)

```mermaid
erDiagram
  objects {
    int chunk_id PK
    string path
    int size
    string hash
  }
  chaos_rules {
    int id PK
    string type UK
    float value
    bool enabled
  }
```

The two tables are unrelated. Indexes: the primary keys and unique `chaos_rules.type`.

**Lifecycle.** A chunk is written to a temporary file, renamed atomically, then recorded. It is
removed on file delete, excess-replica trim, or when the integrity check finds it corrupt.
Chaos rules stay until `DELETE /chaos`.

## Sequence: start-up, heartbeat and chunk write

```mermaid
sequenceDiagram
  participant S as storage-N
  participant R as Registry
  participant M as Metadata
  S->>R: POST /nodes/register
  loop every 5 s
    S->>R: POST /nodes/{id}/heartbeat (used_bytes)
    opt 404, registry does not know the node
      S->>R: register again
    end
  end
  M->>S: PUT /objects/{chunk_id} with X-Chunk-Hash
  S->>S: apply chaos rules (latency, errors)
  S->>S: verify SHA-256, write file, record object
  S-->>M: 201 chunk stored
```
