# Replication Service

Chooses where chunks go, keeps every chunk at the replication factor (2), checks integrity.

## Data ownership (replication-db)

```mermaid
erDiagram
  replication_policies {
    int id PK
    int default_factor
  }
  replication_tasks {
    int id PK
    int chunk_id
    string source_node
    string target_node
    string status
    int attempts
    datetime created_at
    datetime updated_at
    int active_chunk UK
  }
```

The tables are unrelated. Indexes: PKs, `chunk_id`, `status`, unique `active_chunk`.
`active_chunk` equals `chunk_id` while a task is open and is NULL afterwards, so one chunk can have
only one open repair.

**Lifecycle.** `PENDING` to `RUNNING` to `DONE`. A failed attempt returns to `PENDING`; after 5
attempts it is `FAILED`, and the next reconcile may create a new task. A `RUNNING` task untouched for
60 s (its pod died) goes back to `PENDING`. Finished tasks are kept as history.

## Sequence: re-replication

```mermaid
sequenceDiagram
  participant R as Registry
  participant P as Replication
  participant M as Metadata
  participant Src as surviving node
  participant Dst as new node
  R->>P: POST /replication/node-down
  P->>R: GET /nodes?status=UP
  P->>M: GET /chunks
  P->>P: create a task per chunk with fewer than 2 live replicas
  loop each task
    P->>M: GET /chunks/{id}/replicas
    P->>Src: GET /objects/{id}
    P->>P: verify hash
    P->>Dst: PUT /objects/{id}
    P->>M: PUT /chunks/{id}/replicas
    P->>P: mark DONE, or retry later
  end
```
