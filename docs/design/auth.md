# Auth Service

Registration, login, token issue and verification. Roles: `user`, `admin`.

## Data ownership (auth-db)

```mermaid
erDiagram
  users ||--o{ refresh_tokens : has
  users {
    int id PK
    string name
    string email UK
    string password_hash
    string role
    datetime created_at
  }
  refresh_tokens {
    int id PK
    int user_id FK
    string token_hash UK
    datetime expires_at
  }
```

| Table | Indexes | Constraints |
|---|---|---|
| users | PK `id`, unique `email` | all columns NOT NULL |
| refresh_tokens | PK `id`, unique `token_hash`, `user_id` | FK to users, ON DELETE CASCADE |

**Lifecycle.** A user row is created at registration; passwords are stored only as salted scrypt
hashes. A refresh token is stored as a SHA-256 hash, expires after 7 days, and is deleted when used
(rotation). Access tokens (JWT, 1 hour) are not stored.

## Sequence: register, then verify

```mermaid
sequenceDiagram
  actor C as Client
  participant A as Auth
  participant DB as auth-db
  participant M as Metadata
  C->>A: POST /auth/register
  A->>DB: insert user (scrypt hash)
  alt email already used
    DB-->>A: unique violation
    A-->>C: 409 EMAIL_TAKEN
  else created
    A->>DB: insert refresh token hash
    A-->>C: 201 user_id, token, refresh_token
  end
  C->>M: POST /files with Bearer token
  M->>A: GET /auth/verify
  A->>A: check JWT signature and expiry
  A->>DB: load user
  A-->>M: 200 user_id, role
```
