"""FileStorageService response lifecycle tests."""

from unittest.mock import AsyncMock, Mock

import pytest

from jvspatial.api.services.file_storage import FileStorageService


async def test_disconnect_closes_preopened_provider_stream():
    closed = []

    async def serve(path):
        try:
            yield b"first"
            yield b"second"
        finally:
            closed.append(path)

    interface = Mock(serve_file=serve)
    response = await FileStorageService(interface).handle_serve("notes.txt")

    async def disconnect(message):
        raise OSError("client disconnected")

    from starlette.requests import ClientDisconnect

    with pytest.raises((OSError, ClientDisconnect)):
        await response(
            {"type": "http", "asgi": {"spec_version": "2.4"}}, AsyncMock(), disconnect
        )
    assert closed == ["notes.txt"]
