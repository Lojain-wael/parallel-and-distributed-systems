#!/usr/bin/env python3
"""Regenerate docs/api/*.openapi.json and docs/API.md from the code."""
import importlib
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVICES = ["auth", "metadata", "storage", "registry", "replication"]
sys.path[:0] = [str(ROOT / "common"), *(str(ROOT / "services" / s) for s in SERVICES)]

HEADER = """# API documentation

Every running service also serves interactive docs at `/docs`. Full schemas: `docs/api/`.

Success: `{"success": true, "data": {}, "meta": {"service": "...", "request_id": "uuid"}}`
Error: `{"success": false, "error": {"code": "", "message": "", "details": {}}, "meta": {...}}`

Exceptions to the envelope: file and chunk downloads return raw bytes, `/metrics` returns Prometheus text.

Auth column: **user** = `Authorization: Bearer <token>`, **internal** = `X-Internal-Token`.
Every service also has `GET /health`, `GET /ready` and `GET /metrics`.
"""


def auth_kind(service: str, method: str, path: str) -> str:
    if service == "auth":
        return "user" if path == "/auth/verify" else "none"
    if service == "metadata":
        return "user" if path.startswith("/files") else "internal"
    if service == "registry" and method == "GET":
        return "none"
    return "internal"


def main() -> None:
    out = [HEADER]
    with tempfile.TemporaryDirectory() as tmp:
        for name in SERVICES:
            module = importlib.import_module(f"{name}_service.main")
            if name == "auth":
                app = module.create_app("sqlite://", "x" * 32)
            elif name == "storage":
                app = module.create_app(tmp, "x", run_background=False)
            elif name == "metadata":
                app = module.create_app("sqlite://", "x")
            else:
                app = module.create_app("sqlite://", "x", run_background=False)
            spec = app.openapi()
            path = ROOT / "docs" / "api" / f"{name}.openapi.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(spec, indent=2) + "\n")
            out.append(f"\n## {spec['info']['title']}\n\n| Method | Path | Auth |\n|---|---|---|\n")
            for route, methods in spec["paths"].items():
                if route in ("/health", "/ready", "/metrics"):
                    continue
                for method in methods:
                    out.append(f"| {method.upper()} | `{route}` | "
                               f"{auth_kind(name, method.upper(), route)} |\n")
    out.append("""
## Examples (docker compose ports)

```bash
curl -X POST localhost:8001/auth/register -H 'Content-Type: application/json' \\
  -d '{"name":"Ali","email":"a@mail.com","password":"Strong123"}'
curl -X POST localhost:8002/files -H "Authorization: Bearer $TOKEN" -F file=@photo.jpg
curl localhost:8002/files/1/download -H "Authorization: Bearer $TOKEN" -o copy.jpg
curl -X POST localhost:8010/chaos/latency -H "X-Internal-Token: $INTERNAL" \\
  -H 'Content-Type: application/json' -d '{"latency_ms":2000}'
curl -X POST localhost:8010/chaos/error-rate -H "X-Internal-Token: $INTERNAL" \\
  -H 'Content-Type: application/json' -d '{"error_rate":0.5}'
```
""")
    (ROOT / "docs" / "API.md").write_text("".join(out))


if __name__ == "__main__":
    main()
