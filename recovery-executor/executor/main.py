"""Entry point: ``uvicorn executor.main:app --host 127.0.0.1 --port 8200`` (run from recovery-executor/)."""

from executor.app import create_app

app = create_app()
