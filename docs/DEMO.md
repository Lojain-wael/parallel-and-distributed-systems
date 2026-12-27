# Final demonstration

Before the session: `scripts/deploy_minikube.sh`, open Grafana at <http://localhost:3000>
(dashboard "Distributed File Storage"), then run `scripts/demo.sh`.

| Required item | What the script does | What to point at |
|---|---|---|
| File upload | 5 MB upload | `status: AVAILABLE`, 5 chunks |
| Chunk distribution | `GET /files/{id}` | each chunk lists 2 of 3 nodes |
| Node failure | scales storage to 2 pods | storage-2 `DOWN` after about 15 s |
| Auto re-replication | task list and file detail | every chunk back on 2 nodes, download matches |
| Metrics spike | 100 downloads | request rate panel |
| Chaos latency | 2 s on storage-0 | storage p95 latency panel |
| Chaos error rate | 50% on storage-0 | error rate and injected faults panels |
| Auto restart | kills the process in an auth pod | RESTARTS column goes up |
| Readiness blocks traffic | stops auth-db | auth pods 0/1, endpoints empty |
| Horizontal scaling | metadata 2 to 4 | new pods Ready |
| CI pipeline run | (GitHub, Actions tab) | all stages green, rollback drill log |

## Likely questions

**Why not just delete the storage pod?** The StatefulSet recreates it within seconds, often before the
15 s timeout, so it is never marked DOWN. Scaling to 2 keeps it away.

**What if the node-down message is lost?** The replication reconcile loop compares every chunk with the
replication factor every 10 s.

**Two replicas of the replication service: duplicate copies?** No. `active_chunk` is unique, and a task is
claimed with a conditional update.

**How do you know a chunk is not corrupt?** Its SHA-256 is checked on write, on read, before copying,
and by `POST /integrity/check`.

**Why is there a PostgreSQL per service?** Two pods of one service must see the same data, and services
must not share a database.
