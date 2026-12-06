import pytest


@pytest.fixture
def anyio_backend() -> str:
    # Async tests run via anyio's pytest plugin (already installed with httpx/starlette).
    return "asyncio"


@pytest.fixture(autouse=True)
def _fresh_reliability_state():  # type: ignore[no-untyped-def]
    """Circuit breakers and progress clocks are process-wide: every test starts from a clean slate."""
    from app.reliability.runtime import DEPS, PROGRESS

    DEPS.reset()
    PROGRESS.reset()
    yield
    DEPS.reset()
    PROGRESS.reset()
