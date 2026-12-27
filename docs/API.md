# API documentation

Every running service also serves interactive docs at `/docs`. Full schemas: `docs/api/`.

Success: `{"success": true, "data": {}, "meta": {"service": "...", "request_id": "uuid"}}`
Error: `{"success": false, "error": {"code": "", "message": "", "details": {}}, "meta": {...}}`

Exceptions to the envelope: file and chunk downloads return raw bytes, `/metrics` returns Prometheus text.

Auth column: **user** = `Authorization: Bearer <token>`, **internal** = `X-Internal-Token`.
Every service also has `GET /health`, `GET /ready` and `GET /metrics`.

## auth-service

| Method | Path | Auth |
|---|---|---|
| POST | `/auth/register` | none |
| POST | `/auth/login` | none |
| POST | `/auth/refresh` | none |
| GET | `/auth/verify` | user |

## metadata-service

| Method | Path | Auth |
|---|---|---|
| POST | `/files` | user |
| GET | `/files` | user |
| GET | `/files/{file_id}` | user |
| DELETE | `/files/{file_id}` | user |
| GET | `/files/{file_id}/download` | user |
| GET | `/chunks` | internal |
| GET | `/chunks/{chunk_id}/replicas` | internal |
| PUT | `/chunks/{chunk_id}/replicas` | internal |

## storage-node

| Method | Path | Auth |
|---|---|---|
| PUT | `/objects/{chunk_id}` | internal |
| GET | `/objects/{chunk_id}` | internal |
| DELETE | `/objects/{chunk_id}` | internal |
| POST | `/chaos/latency` | internal |
| POST | `/chaos/error-rate` | internal |
| DELETE | `/chaos` | internal |

## node-registry

| Method | Path | Auth |
|---|---|---|
| POST | `/nodes/register` | internal |
| POST | `/nodes/{node_id}/heartbeat` | internal |
| GET | `/nodes` | none |

## replication-service

| Method | Path | Auth |
|---|---|---|
| POST | `/replication/plan` | internal |
| POST | `/replication/node-down` | internal |
| GET | `/replication/tasks` | internal |
| POST | `/integrity/check` | internal |

## Examples (docker compose ports)

```bash
curl -X POST localhost:8001/auth/register -H 'Content-Type: application/json' \
  -d '{"name":"Ali","email":"a@mail.com","password":"Strong123"}'
curl -X POST localhost:8002/files -H "Authorization: Bearer $TOKEN" -F file=@photo.jpg
curl localhost:8002/files/1/download -H "Authorization: Bearer $TOKEN" -o copy.jpg
curl -X POST localhost:8010/chaos/latency -H "X-Internal-Token: $INTERNAL" \
  -H 'Content-Type: application/json' -d '{"latency_ms":2000}'
curl -X POST localhost:8010/chaos/error-rate -H "X-Internal-Token: $INTERNAL" \
  -H 'Content-Type: application/json' -d '{"error_rate":0.5}'
```
