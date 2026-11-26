from pathlib import Path

import pytest

from app.adapters.system_registry import SystemConfigError, SystemRegistry, load_system_file
from app.config.settings import REPO_ROOT

SYSTEMS_DIR = REPO_ROOT / "systems"

VALID = """
system_id: tiny
name: Tiny
services:
  - id: api
    health_url: http://127.0.0.1:1/health
    dependencies: [db]
    allowed_actions: [restart]
  - id: db
    kind: datastore
verification:
  endpoint: http://127.0.0.1:1/check
"""


def write(tmp_path: Path, text: str, name: str = "sys.yaml") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_commerce_system_loads() -> None:
    system = load_system_file(SYSTEMS_DIR / "commerce.yaml")
    assert system.system_id == "commerce-demo"
    assert [s.id for s in system.services] == ["gateway", "order", "inventory", "redis"]
    assert system.service("inventory").dependencies == ["redis"]
    assert system.verification.expected_status == 200


def test_registry_reads_every_system() -> None:
    registry = SystemRegistry.from_directory(SYSTEMS_DIR)
    assert registry.get("commerce-demo") is not None
    assert registry.get("missing") is None


def test_valid_minimal_system(tmp_path: Path) -> None:
    system = load_system_file(write(tmp_path, VALID))
    assert system.service("db").kind == "datastore"


def test_unknown_dependency_rejected(tmp_path: Path) -> None:
    with pytest.raises(SystemConfigError, match="unknown services"):
        load_system_file(write(tmp_path, VALID.replace("dependencies: [db]", "dependencies: [cache]")))


def test_dependency_cycle_rejected(tmp_path: Path) -> None:
    text = VALID.replace("kind: datastore", "kind: datastore\n    dependencies: [api]")
    with pytest.raises(SystemConfigError, match="cycle"):
        load_system_file(write(tmp_path, text))


def test_unknown_action_rejected(tmp_path: Path) -> None:
    with pytest.raises(SystemConfigError):
        load_system_file(write(tmp_path, VALID.replace("[restart]", "[rm_rf]")))


def test_duplicate_system_ids_rejected(tmp_path: Path) -> None:
    write(tmp_path, VALID, "a.yaml")
    write(tmp_path, VALID, "b.yaml")
    with pytest.raises(SystemConfigError, match="duplicate system_id"):
        SystemRegistry.from_directory(tmp_path)
