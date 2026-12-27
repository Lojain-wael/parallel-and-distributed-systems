# CSE474: Distributed file storage platform

Five FastAPI microservices that store files as replicated 1 MB chunks across three storage nodes,
detect node failures and repair the lost copies.

| Service | Folder | Database | Instances |
|---|---|---|---|
| Auth | `services/auth` | auth-db | 2 |
| Metadata | `services/metadata` | metadata-db | 2 |
| Storage Node | `services/storage` | SQLite per pod | 3 |
| Node Registry | `services/registry` | registry-db | 2 |
| Replication | `services/replication` | replication-db | 2 |

## Run it

**Without Docker** (Python 3.12+):

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
python scripts/run_local.py            # all services, SQLite; Ctrl+C to stop
python scripts/run_local.py --test     # end-to-end test including a node failure
pytest                                 # unit tests
```

**Docker Compose:** `docker compose up --build`
(services on 8001 to 8004, storage on 8010 to 8012, Prometheus 9090, Grafana 3000)

**Minikube** (bash; Docker, minikube and kubectl installed):

```bash
scripts/deploy_minikube.sh
scripts/port_forward.sh
python scripts/smoke_test.py
scripts/demo.sh                        # guided final demonstration
```

## CI/CD

`.github/workflows/ci-cd.yml`: lint, unit tests (matrix over 5 services), integration test,
build and push to GHCR, deploy to Minikube, smoke test, tag release. On a failed rollout or smoke
test it runs `kubectl rollout undo`. Every run also performs a rollback drill with a broken image.

Manual rollback: `kubectl -n dfs rollout undo deploy/metadata`

## Documents

* [System design: architecture, collaboration and deployment diagrams](docs/design/system.md)
* Per service (data model and sequence diagram): [Auth](docs/design/auth.md),
  [Metadata](docs/design/metadata.md), [Storage](docs/design/storage.md),
  [Registry](docs/design/registry.md), [Replication](docs/design/replication.md)
* [API documentation](docs/API.md)
* [Demonstration guide](docs/DEMO.md)

## Configuration

Settings live in `k8s/<service>/configmap.yaml` and `secret.yaml`. The committed secrets are
demo values for a classroom cluster; change them anywhere else.
