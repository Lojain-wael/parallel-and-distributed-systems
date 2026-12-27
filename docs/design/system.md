# System design

## 1. Architecture diagram (event driven)

All communication is REST, as the specification requires, so there is no message broker.
The system is event driven in the sense that state changes (missed heartbeat, node down,
missing replica) trigger the next action. Dashed arrows are events; solid arrows are requests.

```mermaid
flowchart LR
  C([Client])
  subgraph identity[Identity]
    A[Auth x2] --- ADB[(auth-db)]
  end
  subgraph files[File and metadata]
    M[Metadata x2] --- MDB[(metadata-db)]
  end
  subgraph storage[Storage and replication]
    R[Node Registry x2] --- RDB[(registry-db)]
    P[Replication x2] --- PDB[(replication-db)]
    S0[storage-0] --- V0[(PVC)]
    S1[storage-1] --- V1[(PVC)]
    S2[storage-2] --- V2[(PVC)]
  end
  C -->|register, login| A
  C -->|upload, download| M
  M -->|verify token| A
  M -->|plan placement| P
  M -->|list UP nodes| R
  M -->|write and read chunks| S0 & S1 & S2
  S0 & S1 & S2 -.->|event: register, heartbeat every 5 s| R
  R -.->|event: node down| P
  P -->|list nodes| R
  P -->|list chunks, update replicas| M
  P -->|copy chunks| S0 & S1 & S2
  Prom[Prometheus] -.->|scrape /metrics| A & M & R & P & S0 & S1 & S2
  G[Grafana] --> Prom
```

### Events

| Event | Producer | Consumer | Reaction | If the message is lost |
|---|---|---|---|---|
| Node registered | Storage node | Registry | Node is UP | Retried on the next heartbeat tick |
| Heartbeat | Storage node | Registry | `last_seen` refreshed | 15 s of silence marks the node DOWN |
| Node down | Registry | Replication | Re-replicate its chunks | Reconcile loop finds the gap within 10 s |
| Replica restored | Replication | Metadata | Locations updated | Task stays PENDING and is retried |

### Real-world systems using similar patterns

* **HDFS / Google File System.** A central metadata server (HDFS NameNode, GFS master) holds the
  file-to-chunk map while separate servers (DataNodes, chunkservers) hold the bytes. Liveness comes
  from heartbeats, and under-replicated blocks are copied again. Here Metadata, Node Registry and
  Replication split the NameNode's duties.
  [GFS paper](https://research.google/pubs/the-google-file-system/),
  [HDFS architecture](https://hadoop.apache.org/docs/stable/hadoop-project-dist/hadoop-hdfs/HdfsDesign.html)
* **Ceph.** Storage daemons send heartbeats, monitors mark failed daemons down, and the cluster
  restores the replica count by itself. Ceph computes placement with CRUSH; this project asks the
  Replication service instead. [Ceph architecture](https://docs.ceph.com/en/latest/architecture/)
* **Amazon S3.** The same object-style interface (put, get, delete, list) with redundancy hidden from
  the client. [S3 data protection](https://docs.aws.amazon.com/AmazonS3/latest/userguide/DataDurability.html)

## 2. Collaboration diagram: file upload with replication

Numbers give the message order. Steps 4 to 9 repeat for every 1 MB chunk.

```mermaid
flowchart TB
  C([Client])
  M[":Metadata Service"]
  A[":Auth Service"]
  P[":Replication Service"]
  R[":Node Registry"]
  S1[":Storage Node (target 1)"]
  S2[":Storage Node (target 2)"]
  C -->|"1: POST /files"| M
  M -->|"2: GET /auth/verify"| A
  M -->|"3: create file, status UPLOADING"| M
  M -->|"4: POST /replication/plan"| P
  P -->|"5: GET /nodes?status=UP"| R
  M -->|"6: GET /nodes?status=UP (URLs)"| R
  M -->|"7: PUT /objects/{chunk_id}"| S1
  M -->|"8: PUT /objects/{chunk_id}"| S2
  M -->|"9: record chunk_locations"| M
  M -->|"10: status AVAILABLE, 201"| C
```

## 3. Deployment diagram

```mermaid
flowchart TB
  subgraph cluster[Minikube cluster, namespace dfs]
    subgraph apps[Deployments, replicas 2, each with a ClusterIP Service, ConfigMap, Secret]
      A[auth pods x2]
      M[metadata pods x2]
      R[registry pods x2]
      P[replication pods x2]
    end
    subgraph dbs[One PostgreSQL per service, replicas 1]
      ADB[auth-db] --- AV[(PVC)]
      MDB[metadata-db] --- MV[(PVC)]
      RDB[registry-db] --- RV[(PVC)]
      PDB[replication-db] --- PV[(PVC)]
    end
    subgraph sts[StatefulSet storage, headless Service]
      S0[storage-0] --- V0[(PVC 1Gi)]
      S1[storage-1] --- V1[(PVC 1Gi)]
      S2[storage-2] --- V2[(PVC 1Gi)]
    end
    subgraph mon[Monitoring]
      PR[Prometheus] --> GR[Grafana]
    end
    A --> ADB
    M --> MDB
    R --> RDB
    P --> PDB
    apps -.scraped by.-> PR
    sts -.scraped by.-> PR
  end
```

## 4. Design decisions

* **PostgreSQL per service.** With `replicas: 2`, a SQLite file inside each pod would give the two
  pods different data. Each service therefore has its own database server and credentials.
  Storage nodes keep local SQLite, because each pod owns different chunks.
* **Two replicas of the background loops.** Node-down detection uses a conditional `UPDATE`, so only
  one registry pod notifies. A unique `active_chunk` column stops duplicate repair tasks.
* **Shared code, not shared data.** `common/` holds the response envelope, logging and metrics. It is
  copied into each image; no service imports another service.
* **Internal token.** Service-only endpoints require `X-Internal-Token`, delivered by a Secret.

## 5. Known limitations

* A node that returns after its chunks were repaired keeps stale files that nothing references.
* Deleting a file while a node is down leaves that node's copy behind.
* The databases and Prometheus run as single instances.
* Traffic inside the cluster is plain HTTP, and the committed Secrets hold demo values.
