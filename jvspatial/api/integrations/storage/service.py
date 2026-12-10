"""File storage service for managing file uploads, downloads, and proxies.

This module provides a dedicated service class for handling file storage
operations, separating concerns from the main Server class.
"""

import io
import logging
import mimetypes
from typing import Any, Dict, Optional

import anyio
from fastapi import APIRouter, FastAPI, HTTPException, UploadFile
from fastapi.responses import Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from jvspatial.api.constants import APIRoutes, ErrorMessages
from jvspatial.env import env, parse_bool_basic
from jvspatial.storage.exceptions import (
    AccessDeniedError,
)
from jvspatial.storage.exceptions import FileNotFoundError as MissingStorageFile
from jvspatial.storage.exceptions import (
    FileSizeLimitError,
    InvalidPathError,
    PathTraversalError,
    StorageError,
    ValidationError,
)
from jvspatial.storage.security.validator import FileValidator

_FILES_OPENAPI_TAGS = ["Files"]
logger = logging.getLogger(__name__)


def _media_type_for_path(file_path: str) -> str:
    """MIME type from path extension; downstream fetches rely on correct Content-Type."""
    guessed, _enc = mimetypes.guess_type(file_path)
    return guessed or "application/octet-stream"


class _OpenedFileResponse(StreamingResponse):
    """Own the opened provider iterator until ASGI finishes or disconnects."""

    def __init__(self, stream: Any, first: bytes, media_type: str) -> None:
        self._stream = stream

        async def body():
            yield first
            async for chunk in stream:
                yield chunk

        super().__init__(body(), media_type=media_type)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            close = getattr(self._stream, "aclose", None)
            if close is not None:
                with anyio.CancelScope(shield=True):
                    await close()


def _mark_storage_endpoint(
    fn: Any,
    *,
    auth_required: bool,
) -> None:
    """Tag handler for AuthenticationMiddleware + OpenAPI behavior."""
    fn._jvspatial_endpoint_config = {"auth_required": auth_required}


class FileStorageService:
    """Service for managing file storage operations and endpoints.

    This service handles file uploads, downloads, deletions, and optional
    proxy URL management for temporary file access.

    Attributes:
        file_interface: File storage interface (local or S3)
        proxy_manager: Optional proxy manager for temporary URLs
        config: Server configuration with storage settings
    """

    def __init__(
        self,
        file_interface: Any,
        proxy_manager: Optional[Any] = None,
        config: Optional[Any] = None,
    ) -> None:
        """Initialize the file storage service.

        Args:
            file_interface: FileInterface implementation (local/S3)
            proxy_manager: Optional ProxyManager for temporary URLs
            config: Server configuration object
        """
        self.file_interface = file_interface
        self.proxy_manager = proxy_manager
        self.config = config

    def _proxy_public_url(self, code: str) -> str:
        base_url = (
            getattr(
                getattr(self.config, "file_storage", None),
                "file_storage_base_url",
                None,
            )
            or getattr(self.file_interface, "base_url", "")
            or ""
        )
        return f"{base_url.rstrip('/')}{APIRoutes.PROXY_PREFIX}/{code}"

    async def handle_upload(
        self,
        file: UploadFile,
        path: str = "",
        create_proxy: bool = False,
        proxy_expires_in: int = 3600,
        proxy_one_time: bool = False,
    ) -> Dict[str, Any]:
        """Handle file upload with optional proxy creation.

        Args:
            file: Uploaded file
            path: Directory path for file (default: root)
            create_proxy: Whether to create a proxy URL
            proxy_expires_in: Proxy expiration time in seconds
            proxy_one_time: Whether proxy is single-use

        Returns:
            Upload result with file path, URL, and optional proxy

        Raises:
            HTTPException: On validation or storage errors
        """
        try:
            limit = getattr(
                getattr(self.config, "file_storage", None),
                "file_storage_max_size",
                FileValidator.DEFAULT_MAX_SIZE_BYTES,
            )
            buffer = io.BytesIO()
            while True:
                chunk = await file.read(min(64 * 1024, limit - buffer.tell() + 1))
                if not chunk:
                    break
                if buffer.tell() + len(chunk) > limit:
                    raise HTTPException(
                        status_code=413, detail="File exceeds configured size limit"
                    )
                buffer.write(chunk)
            content = buffer.getvalue()

            # Determine file path
            file_path = f"{path}/{file.filename}" if path else file.filename

            # Save file
            await self.file_interface.save_file(file_path, content)

            result = {
                "success": True,
                "file_path": file_path,
                "file_size": len(content),
                "file_url": await self.file_interface.get_file_url(file_path),
            }

            # Create proxy if requested
            if create_proxy and self.proxy_manager:
                proxy = await self.proxy_manager.create_proxy(
                    file_path=file_path,
                    expires_in=proxy_expires_in,
                    one_time=proxy_one_time,
                )
                result["proxy_url"] = self._proxy_public_url(proxy.code)
                result["proxy_code"] = proxy.code

            return result

        except FileSizeLimitError as e:
            raise HTTPException(status_code=413, detail=str(e)) from e
        except (PathTraversalError, InvalidPathError, ValidationError) as e:
            raise HTTPException(status_code=400, detail=str(e))
        except StorageError:
            logger.exception("File upload failed")
            raise HTTPException(status_code=500, detail="Internal server error")

    async def _open_file_response(self, file_path: str) -> Response:
        media_type = _media_type_for_path(file_path)
        iterator = self.file_interface.serve_file(file_path).__aiter__()
        try:
            first = await iterator.__anext__()
        except StopAsyncIteration:
            return Response(content=b"", media_type=media_type)
        return _OpenedFileResponse(iterator, first, media_type)

    async def handle_serve(self, file_path: str) -> Response:
        """Handle file serving/download.

        Args:
            file_path: Path to file to serve

        Returns:
            FastAPI Response with file content

        Raises:
            HTTPException: If file not found or storage error
        """
        try:
            return await self._open_file_response(file_path)
        except (FileNotFoundError, MissingStorageFile):
            raise HTTPException(status_code=404, detail=ErrorMessages.FILE_NOT_FOUND)
        except StorageError:
            logger.exception("File serving failed")
            raise HTTPException(status_code=500, detail="Internal server error")

    async def handle_delete(self, file_path: str) -> Dict[str, Any]:
        """Handle file deletion.

        Args:
            file_path: Path to file to delete

        Returns:
            Deletion result with success status

        Raises:
            HTTPException: On storage error
        """
        try:
            # ``delete_file`` is async on every backend; missing ``await``
            # silently skipped the delete and assigned the coroutine to
            # ``success`` (audit §3.3).
            success = await self.file_interface.delete_file(file_path)
            return {"success": success, "file_path": file_path}
        except StorageError:
            logger.exception("File deletion failed")
            raise HTTPException(status_code=500, detail="Internal server error")

    async def handle_create_proxy(
        self,
        file_path: str,
        expires_in: Optional[int] = None,
        one_time: bool = False,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Handle proxy URL creation for existing file.

        Args:
            file_path: Path to file for proxy
            expires_in: Expiration time in seconds
            one_time: Whether proxy is single-use
            metadata: Optional metadata to store

        Returns:
            Proxy creation result with URL and code

        Raises:
            HTTPException: If file not found or storage error
        """
        try:
            # Verify file exists
            if not await self.file_interface.file_exists(file_path):
                raise HTTPException(404, ErrorMessages.FILE_NOT_FOUND)

            # Get default expiration from config
            default_expiration = (
                self.config.proxy_default_expiration if self.config else 3600
            )

            if self.proxy_manager is None:
                raise HTTPException(500, "Proxy manager not initialized")

            proxy = await self.proxy_manager.create_proxy(
                file_path=file_path,
                expires_in=expires_in or default_expiration,
                one_time=one_time,
                metadata=metadata or {},
            )

            return {
                "proxy_url": self._proxy_public_url(proxy.code),
                "code": proxy.code,
                "file_path": file_path,
                "expires_in": expires_in or default_expiration,
            }
        except StorageError:
            logger.exception("Proxy creation failed")
            raise HTTPException(500, "Internal server error")

    async def handle_serve_proxied(self, code: str) -> Response:
        """Handle file serving via proxy URL.

        Args:
            code: Proxy code from URL

        Returns:
            FastAPI Response with file content

        Raises:
            HTTPException: If proxy not found or storage error
        """
        try:
            if self.proxy_manager is None:
                raise HTTPException(500, "Proxy manager not initialized")

            # Resolve proxy to file path
            file_path, _metadata = await self.proxy_manager.resolve_proxy(code)

            return await self._open_file_response(file_path)

        except (AccessDeniedError, FileNotFoundError, MissingStorageFile):
            raise HTTPException(404, "Proxy not found or expired")
        except StorageError:
            logger.exception("Proxy resolution failed")
            raise HTTPException(500, "Internal server error")

    async def handle_revoke_proxy(self, code: str) -> Dict[str, Any]:
        """Handle proxy URL revocation.

        Args:
            code: Proxy code to revoke

        Returns:
            Revocation result with success status

        Raises:
            HTTPException: On storage error
        """
        try:
            if self.proxy_manager is None:
                raise HTTPException(500, "Proxy manager not initialized")

            success = await self.proxy_manager.revoke_proxy(code)
            return {"success": success, "code": code}
        except StorageError:
            logger.exception("Proxy revocation failed")
            raise HTTPException(500, "Internal server error")

    async def handle_proxy_stats(self, code: str) -> Dict[str, Any]:
        """Handle proxy statistics retrieval.

        Args:
            code: Proxy code to get stats for

        Returns:
            Proxy statistics dictionary

        Raises:
            HTTPException: If proxy not found or storage error
        """
        try:
            if self.proxy_manager is None:
                raise HTTPException(500, "Proxy manager not initialized")

            stats = await self.proxy_manager.get_stats(code)
            if not stats:
                raise HTTPException(404, "Proxy not found")
            return dict(stats) if stats else {}
        except StorageError:
            logger.exception("Proxy stats failed")
            raise HTTPException(500, "Internal server error")

    @classmethod
    def register_endpoints(
        cls,
        app: FastAPI,
        service: "FileStorageService",
    ) -> None:
        """Register all file storage endpoints with the FastAPI app.

        Synchronous: only registers route handlers (no I/O). Called from
        middleware setup where the event loop is not guaranteed.

        Routes use OpenAPI tag ``Files`` under ``{api_prefix}/files`` (from
        ``JVSPATIAL_API_PREFIX``). ``GET {FILES_ROOT}/{path}`` is public by default
        (``JVSPATIAL_FILES_PUBLIC_READ`` true); reads require auth by default.
        ``POST`` upload, ``DELETE``, and proxy admin routes require auth when middleware is on.
        ``GET {PROXY_PREFIX}/{code}`` stays unauthenticated (proxy code is the
        credential).

        Args:
            app: FastAPI application instance
            service: FileStorageService instance with handlers
        """
        auth_enabled = bool(
            getattr(getattr(service.config, "auth", None), "enabled", False)
        )
        serve_requires_auth = not env(
            "JVSPATIAL_FILES_PUBLIC_READ",
            default=not auth_enabled,
            parse=parse_bool_basic,
        )
        router = APIRouter(tags=list(_FILES_OPENAPI_TAGS))

        @router.post(APIRoutes.FILES_UPLOAD)
        async def upload_file(
            file: UploadFile,
            path: str = "",
            create_proxy: bool = False,
            proxy_expires_in: int = 3600,
            proxy_one_time: bool = False,
        ):
            """Upload a file with optional proxy URL creation."""
            return await service.handle_upload(
                file=file,
                path=path,
                create_proxy=create_proxy,
                proxy_expires_in=proxy_expires_in,
                proxy_one_time=proxy_one_time,
            )

        _mark_storage_endpoint(upload_file, auth_required=True)

        if service.proxy_manager:

            @router.post(APIRoutes.FILES_PROXY)
            async def create_proxy(
                file_path: str,
                expires_in: Optional[int] = None,
                one_time: bool = False,
                metadata: Optional[Dict[str, Any]] = None,
            ):
                """Create a proxy URL for a file."""
                return await service.handle_create_proxy(
                    file_path=file_path,
                    expires_in=expires_in,
                    one_time=one_time,
                    metadata=metadata,
                )

            _mark_storage_endpoint(create_proxy, auth_required=True)

            @router.delete(f"{APIRoutes.FILES_PROXY}/{{code}}")
            async def revoke_proxy(code: str):
                """Revoke a proxy URL."""
                return await service.handle_revoke_proxy(code)

            _mark_storage_endpoint(revoke_proxy, auth_required=True)

            @router.get(f"{APIRoutes.FILES_PROXY}/{{code}}/stats")
            async def get_proxy_stats(code: str):
                """Get statistics for a proxy URL."""
                return await service.handle_proxy_stats(code)

            _mark_storage_endpoint(get_proxy_stats, auth_required=True)

            proxy_router = APIRouter(tags=list(_FILES_OPENAPI_TAGS))

            @proxy_router.get(f"{APIRoutes.PROXY_PREFIX}/{{code}}")
            async def serve_proxied_file(code: str):
                """Serve file via proxy URL."""
                return await service.handle_serve_proxied(code)

            _mark_storage_endpoint(serve_proxied_file, auth_required=False)

            app.include_router(proxy_router)

        @router.get(f"{APIRoutes.FILES_ROOT}/{{file_path:path}}")
        async def serve_file(file_path: str):
            """Serve a file directly."""
            return await service.handle_serve(file_path)

        _mark_storage_endpoint(serve_file, auth_required=serve_requires_auth)

        @router.delete(f"{APIRoutes.FILES_ROOT}/{{file_path:path}}")
        async def delete_file(file_path: str):
            """Delete a file."""
            return await service.handle_delete(file_path)

        _mark_storage_endpoint(delete_file, auth_required=True)

        app.include_router(router)
