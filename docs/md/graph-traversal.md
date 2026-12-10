# Graph traversal

A walker starts at a node or edge. A visit hook can inspect the current target, record a result, and choose which targets to visit next. Call `spawn` on a walker instance and await `get_report()` to retrieve its reported values.

## Visit selected relationships

With the `Catalog` and `Book` types from the [quick start](quick-start-guide.md), the following walker lists books directly connected to a catalog.

```python
from jvspatial.core import Walker, on_visit


class CatalogWalker(Walker):
    @on_visit(Catalog)
    async def visit_catalog(self, catalog):
        await self.visit(await catalog.outgoing(node=Book))

    @on_visit(Book)
    async def visit_book(self, book):
        await self.report(book.title)


async def list_titles(catalog):
    walker = CatalogWalker()
    await walker.spawn(catalog)
    return await walker.get_report()
```

The book hook ends that branch because it adds no targets to the queue. To follow a specific edge type, pass its class as `edge=` to `outgoing()`. Use `incoming()` for the reverse direction. To control visit order, use the [walker queue operations](walker-queue-operations.md).

## Framework prefetch

For larger traversals, a walker can dequeue a batch and prefetch neighbors. For example, instantiate `CatalogWalker(frontier_batch_size=32, prefetch_neighbors=True)`. The defaults process one target at a time with neighbor prefetch disabled. For a bounded topology query that needs no per-node hooks, see `Node.neighborhood()` in [node operations](node-operations.md).

## Traversal limits

Walkers default to 10,000 steps, 100 visits per node, 300 seconds of execution time and 1,000 queued targets. Choose limits appropriate to the request and keep protection enabled for user-driven walks. See [infinite walk protection](infinite-walk-protection.md) and [walker trail tracking](walker-trail-tracking.md).
