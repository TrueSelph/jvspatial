# Quick start

This example creates a JSON-backed book catalog and exposes a read-only HTTP endpoint. The graph has three levels. The library root owns the application root, `Catalog`, and the catalog owns its `Book` nodes.

Install the package in a virtual environment.

```shell
python -m pip install jvspatial
```

Save the following as `app.py`.

```python
import asyncio
import sys

from jvspatial import Node, Root, Server, create_database, endpoint
from jvspatial.core import GraphContext, scoped_default_context


class Catalog(Node):
    pass


class Book(Node):
    title: str


async def seed():
    db = create_database("json", base_path="./catalog-data")
    with scoped_default_context(GraphContext(database=db)):
        root = await Root.get()
        catalogs = await root.outgoing(node=Catalog)
        if catalogs:
            catalog = catalogs[0]
        else:
            catalog = await Catalog.create()
            await root.connect(catalog)

        if not await catalog.outgoing(node=Book):
            book = await Book.create(title="A Field Guide")
            await catalog.connect(book)


server = Server(
    title="Book catalog",
    database={"db_type": "json", "db_path": "./catalog-data"},
    auth={"auth_enabled": False},
)


@endpoint("/books", methods=["GET"])
async def books():
    root = await Root.get()
    catalogs = await root.outgoing(node=Catalog)
    if not catalogs:
        return []
    return [book.title for book in await catalogs[0].outgoing(node=Book)]


if __name__ == "__main__":
    if sys.argv[1:] == ["seed"]:
        asyncio.run(seed())
    else:
        server.run()
```

From the same directory, seed once and start the server. The seed command reuses an existing catalog on subsequent sequential runs.

```shell
python app.py seed
python app.py
```

In another terminal, run `curl http://127.0.0.1:8000/api/books`. The seeded catalog returns `["A Field Guide"]`. Interactive API documentation is available at `/docs`.

The seed binds its database for the duration of the standalone operation. The server configures the context for endpoint handlers. For a private API, see the [auth quickstart](auth-quickstart.md). To visit the catalog with a walker, see [graph traversal](graph-traversal.md).
