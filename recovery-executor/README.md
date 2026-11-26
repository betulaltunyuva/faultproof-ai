# recovery-executor

The only FaultProof AI component allowed to act on the infrastructure (phase 3).

- Runs as a separate process; the agents never get a shell or the Docker socket.
- Accepts only typed requests such as `{"action": "restart", "service": "redis", "system": "commerce-demo"}`.
- Re-checks each request against `systems/*.yaml` (`allowed_actions`) and the
  `faultproof.managed=true` container label before doing anything.
- Logs every request and its outcome for the audit trail.
