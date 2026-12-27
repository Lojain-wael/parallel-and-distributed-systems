# Metadata Service

Entry point for files: chunking (1 MB), SHA-256 hashing, placement, reassembly.

## Data ownership (metadata-db)

```mermaid
erDiagram
  files ||--o{ chunks : "split into"
  chunks ||--o{ chunk_locations : "stored at"
  files {
    int id PK
    int owner_id
    string filename
    bigint size
    string status
    datetime created_at
  }
  chunks {
    int id PK
    int file_id FK
    int chunk_no
    string hash
    int size
  }
  chunk_locations {
    int id PK
    int chunk_id FK
    string node_id
  }
```

| Table | Indexes | Constraints |
|---|---|---|
| files | PK, `owner_id`, `status` | NOT NULL |
| chunks | PK, `file_id` | UNIQUE(`file_id`, `chunk_no`), FK cascade |
| chunk_locations | PK, `chunk_id`, `node_id` | UNIQUE(`chunk_id`, `node_id`), FK cascade |

`owner_id` and `node_id` point into other services' data, so they are plain values, not foreign keys.

**Lifecycle.** A file starts `UPLOADING`, becomes `AVAILABLE` (or `DEGRADED` if a chunk got only one
copy), and is removed with its chunks and locations on delete. A failed upload is cleaned up.
The Replication service changes locations only through `PUT /chunks/{id}/replicas`.

## Sequence: download

```mermaid
sequenceDiagram
  actor C as Client
  participant M as Metadata
  participant A as Auth
  participant R as Registry
  participant S as Storage nodes
  C->>M: GET /files/{id}/download
  M->>A: GET /auth/verify
  A-->>M: user
  M->>M: check ownership, load chunks and locations
  M->>R: GET /nodes?status=UP
  R-->>M: healthy nodes
  loop every chunk, in order
    M->>S: GET /objects/{chunk_id}
    alt error or hash mismatch
      M->>S: try the next replica
    end
  end
  M-->>C: reassembled file (or 503 CHUNK_UNAVAILABLE)
```
