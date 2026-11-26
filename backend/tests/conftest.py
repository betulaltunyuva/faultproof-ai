import pytest


@pytest.fixture
def anyio_backend() -> str:
    # Async tests run via anyio's pytest plugin (already installed with httpx/starlette).
    return "asyncio"
