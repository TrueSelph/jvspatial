# File storage usage

jvspatial provides local filesystem and S3 storage, streaming reads, and optional download links backed by expiring proxy codes. Applications can use the storage interface directly or enable the HTTP routes on a Server.

## Local storage

```python
from jvspatial.storage import create_storage

storage = create_storage("local", root_dir="./files", max_size_mb=10)
await storage.save_file("documents/note.txt", b"A short note.")
content = await storage.get_file("documents/note.txt")
rows = await storage.list_files(prefix="documents")
metadata = await storage.get_metadata("documents/note.txt")
```

Use relative paths under the configured root. For large reads, consume `storage.stream_file(path, chunk_size=65536)` as an async iterator. If a reader stops early, close the iterator in a `finally` block. `get_file` reads the entire object into memory.

## S3 storage

Install the AWS extra with `python -m pip install 'jvspatial[lambda]'`. Set credentials through the AWS credential chain or your workload role. To configure the provider directly:

```python
from jvspatial.storage import create_storage

storage = create_storage("s3", bucket_name=bucket_name, region_name=region)
await storage.save_file("documents/report.pdf", pdf_bytes)
url = await storage.get_file_url("documents/report.pdf", expires_in=300)
```

A presigned URL grants access until expiry, subject to the signing credentials and bucket policy. S3's version helpers store copies under generated keys. Use `await storage.get_latest_version_id(path)` on either provider to obtain a version ID, or `None` when there is no revision. Local storage follows the published pointer. S3 compares modification times across all listing pages and breaks timestamp ties by version ID. To retain a particular revision when creating it, store the local result’s `version_id` field or the string returned by S3. The legacy `get_latest_version` still returns a local metadata dictionary with content, or bytes on S3.

## HTTP endpoints

For local development, configure storage and its proxy manager on the server:

```python
from jvspatial.api import Server

server = Server(
    title="File API",
    database={"db_type": "json", "db_path": "./file-db"},
    file_storage={"file_storage_enabled": True, "file_storage_root": "./files"},
    proxy={"proxy_enabled": True},
)

if __name__ == "__main__":
    server.run()
```

With the default prefixes, the built-in service registers the following routes. An auth-enabled server requires credentials for upload, deletion, proxy administration and direct file reads by default. Setting `JVSPATIAL_FILES_PUBLIC_READ=true` permits public direct reads. The proxy-code download is public because possession of the code grants access.

| Method and path | Purpose |
| --- | --- |
| `POST /api/files/upload` | Upload a multipart field named `file`. Optional query parameters are `path` (directory), `create_proxy`, `proxy_expires_in` and `proxy_one_time`. |
| `GET /api/files/{file_path}` | Stream the stored file. |
| `DELETE /api/files/{file_path}` | Delete the file. |
| `POST /api/files/proxy` | With proxies enabled, create a link using the query parameter `file_path`. Optional parameters include `expires_in` and `one_time`. |
| `GET /api/files/proxy/{code}/stats` | Read proxy statistics. |
| `DELETE /api/files/proxy/{code}` | Revoke a proxy. |
| `GET /p/{code}` | Redeem a proxy and stream its file. |

For example, with `note.txt` in the current directory:

```shell
curl -F 'file=@note.txt' 'http://127.0.0.1:8000/api/files/upload?path=documents'
curl 'http://127.0.0.1:8000/api/files/documents/note.txt'
```

On an auth-enabled server, supply the authorization header on protected requests. Use the provider's `list_files` and `get_metadata` for listing and metadata. Configure application-level ownership checks if different authenticated users have different file grants.

Set `file_storage_max_size` in the server’s `file_storage` config in bytes (default 100 MiB). The handler reads the parsed multipart file in bounded chunks and returns HTTP 413 if the file exceeds that limit. Successful uploads pass bytes to the provider. The same limit configures local and S3 validators. For direct factory calls use `max_size_mb` in MiB. A reverse proxy request-body limit can also bound the entire multipart request before form parsing.

## URL proxies

```python
from jvspatial.storage import get_proxy_manager

manager = get_proxy_manager()
proxy = await manager.create_proxy("documents/note.txt", expires_in=300, one_time=True)
download_path = f"/p/{proxy.code}"
```

The manager stores the proxy in the graph context's database. Configure the context before obtaining the manager in a standalone program. See [authentication](authentication.md) and the [storage package reference](../../jvspatial/storage/README.md).
