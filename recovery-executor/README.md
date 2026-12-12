# recovery-executor

The only FaultProof AI component allowed to act on the infrastructure.

- Runs as a **separate process**; the agents never get a shell or the Docker socket. They send
  typed HTTP requests, nothing else.
- Uses the **Python Docker SDK**. There is no endpoint that runs commands.
- Accepts only `{"action": "restart" | "rollback_config" | "rollback_deployment" | "no_action", "target": "<container>", "incident_id": "INC-001"}`
  (no other fields; the container name is pattern-checked).
- **Acts only on a signed grant from the backend.** After the backend's action gate let an action through (Safety approval,
  and a matching human approval when the risk needs one), it signs a grant (HMAC-SHA256, header `X-FaultProof-Grant`) that names
  the incident, the action id, the action and the target and expires after 60 s. The executor checks the signature, the expiry
  and every field against the request; a request without a valid grant is refused with HTTP 403 and audited. A direct call to
  `POST /actions` therefore cannot skip Safety and approval.
- **One action id, at most one execution**, also when two requests (or two executor processes) arrive at the same moment: the
  id is reserved with an `INSERT OR IGNORE` on a primary key inside one write transaction, before anything is done. A repeated
  id, and so a replayed grant, ends as `noop`. A refused request does not reserve the id.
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
Without it the agents only analyse and never act. Keep the executor bound to `127.0.0.1`: actions need a signed grant,
but the read-only endpoints (`/containers`, `/actions/{id}`, `/requests`) are open to the local machine.

**The shared key.** Backend and executor use `FAULTPROOF_EXECUTOR_KEY` (at least 32 characters) if it is set in the environment
of **both** processes; otherwise both read `.executor_key` in the repository root (or the file named by
`FAULTPROOF_EXECUTOR_KEY_FILE`), which whichever starts first creates with a random key (git-ignored; delete it to rotate the key,
then restart both).

Settings: `EXECUTOR_SYSTEMS_DIR` (default `systems/`), `EXECUTOR_AUDIT_DB`, `FAULTPROOF_EXECUTOR_KEY`, `FAULTPROOF_EXECUTOR_KEY_FILE`.
