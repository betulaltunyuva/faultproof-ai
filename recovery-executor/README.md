# recovery-executor

The only FaultProof AI component allowed to act on the infrastructure.

- Runs as a **separate process**; the agents never get a shell or the Docker socket. They send
  typed HTTP requests, nothing else.
- Uses the **Python Docker SDK**. There is no endpoint that runs commands.
- Accepts only `{"action": "restart" | "rollback_config" | "rollback_deployment" | "no_action", "target": "<container>", "incident_id": "INC-001"}`
  (no other fields; the container name is pattern-checked).
- **Re-checks every request itself**, even if the Safety Agent approved it:
  1. the target must be a service container in `systems/*.yaml` and the action must be in that service's `allowed_actions`;
  2. the container must exist and carry the label `faultproof.managed=true`.
- `restart` restarts the container; `rollback_config` resets the service's own `/chaos` settings
  (test / fault-injection configuration) and checks they are really cleared; `rollback_deployment` calls only the service's `release_url` + `/rollback` (configured in the YAML), then reads `GET /release` and reports `failed` unless the previous version is really active (a deploy is modelled as a version switch inside the image; the executor can NOT pull images, replace containers or run compose); `no_action` does nothing. `GET /containers/{name}` also returns `oom_killed` and `exit_code`.
- **Audit log**: every request, including malformed and rejected ones, is stored with its outcome
  (SQLite file `executor_audit.db`, or `EXECUTOR_AUDIT_DB`). Read it with `GET /requests?incident_id=INC-001`.

Other endpoints: `GET /containers/{name}` (read-only: exists / managed / in the allow-list, used by the Safety Agent),
`GET /health`.

## Run (Windows / PowerShell, Docker Desktop running)

```powershell
backend\.venv\Scripts\python.exe -m pip install -r recovery-executor\requirements.txt
cd recovery-executor
..\backend\.venv\Scripts\python.exe -m uvicorn executor.main:app --host 127.0.0.1 --port 8200
```

Then set `FAULTPROOF_EXECUTOR_URL=http://127.0.0.1:8200` in `.env` so the backend may recover incidents.
Without it the agents only analyse and never act. Keep the executor bound to `127.0.0.1`: it has no
authentication of its own.

Settings: `EXECUTOR_SYSTEMS_DIR` (default `systems/`), `EXECUTOR_AUDIT_DB`.
