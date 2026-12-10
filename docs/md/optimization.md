# Performance Optimization Guide

## Overview

This guide covers performance optimization techniques for jvspatial applications, including database strategies, caching, and walker optimizations.

## Database Performance

### Implementation Comparison

| Feature              | JSONDB Implementation      | MongoDB Implementation     |
|---------------------|----------------------------|----------------------------|
| Version Storage     | `_version` field in docs   | Atomic `findOneAndUpdate` |
| Conflict Detection  | Pre-update version check   | Built-in atomic operations|
| Performance (10k ops)| 2.1s ±0.3s               | 1.4s ±0.2s                |
| Best For           | Single-node deployments    | Distributed systems       |
| Migration Strategy | Batch version field adds   | Schema versioning         |

### Query Optimization

#### Use `count()` Instead of `len(find())`

For counting records, always use the `count()` method which performs database-level counting without loading records into memory:

```python
# Bad: Loads all records into memory just to count them
active_users = await User.find({"context.active": True})
count = len(active_users)  # Inefficient - loads all data

# Good: Database-level counting
count = await User.count({"context.active": True})  # Efficient - no data loading
```

#### Use `find_one()` Instead of `find(...)[0]`

When you only need a single record, use `find_one()` which is optimized for single-record retrieval:

```python
# Bad: Fetches all matching records, then takes first
users = await User.find({"context.email": "alice@example.com"})
user = users[0] if users else None  # Inefficient

# Good: Database-optimized single record retrieval
user = await User.find_one({"context.email": "alice@example.com"})  # Efficient
```

#### Use `node()` Instead of `nodes()[0]`

For graph traversal when you expect a single connected node, use `node()` which directly returns a single node:

```python
# Bad: Fetches all connected nodes, then takes first
connected_nodes = await current_node.nodes(node=User, direction="out")
user = connected_nodes[0] if connected_nodes else None  # Inefficient

# Good: Direct single-node retrieval
user = await current_node.node(node=User, direction="out")  # Efficient
```

#### Count and page neighbours in the database

On Postgres, MongoDB and SQLite every `nodes()` filter shape — classes,
names, lists, `{Name: criteria}` dicts, property kwargs — plus `limit` runs as
one query, so `nodes(edge=[Contains], node=["Leaf"], limit=20)` costs the same
on a node with 20 neighbours as on one with 100 000. Don't count or page by
listing:

```python
# Bad: hydrates every neighbour just to count or slice them
total = len(await hub.nodes(edge=[Contains]))
recent = (await hub.nodes(edge=[Contains]))[:20]

# Good: one COUNT, and keyset pages that stay O(page)
total = await hub.count_nodes(edge=[Contains])
page, cursor = await hub.nodes_page(
    edge=[Contains], sort=[("context.created_at", -1)], limit=20
)
more, cursor = await hub.nodes_page(
    edge=[Contains], sort=[("context.created_at", -1)], limit=20, cursor=cursor
)
```

A sorted page still has to order every matching neighbour; an unsorted
`nodes(limit=N)` with a single edge type stops after N rows.

#### Bulk Query Optimization

```python
# Bad: Multiple separate queries
for user_id in user_ids:
    user = await User.get(user_id)  # N queries

# Good: Single bulk query
users = await ctx.get_batch(User, user_ids)  # Uses the configured backend in batches
```

#### Multi-hop neighbors (`neighborhood`)

For subgraph loads within *k* hops, prefer `neighborhood()` over repeated
walker-driven `nodes()` calls:

```python
# Postgres: one CTE when Database.traverse is available
within_3_hops = await start.neighborhood(depth=3, direction="out")

# Other backends: correct Python BFS fallback (per-hop nodes())
```

See [graph-traversal.md](graph-traversal.md) and [node-operations.md](node-operations.md).

#### Walker frontier prefetch (opt-in)

```python
class FastWalker(Walker):
    def __init__(self):
        super().__init__(
            frontier_batch_size=32,
            prefetch_neighbors=True,   # nodes_bulk per dequeue batch
            prefetch_depth=1,          # >1 uses traverse when available
            speculative_prefetch=True, # warm get_batch while hooks run
        )
```

Defaults preserve legacy one-node-per-step behavior. See
[graph-traversal.md](graph-traversal.md) § Framework prefetch.

### Batch processing

Use `await ctx.save_batch(entities)` for a collection of entities bound to the same graph context. For raw records on one backend, `bulk_save_detailed(collection, records)` returns a structured result. Inspect failures before treating the batch as persisted.

## Caching strategies

Use `create_cache("memory")` for local computed values or configure a Redis backend for JSON-serializable results. Scope cache keys to the data and permissions that produced them, and set a TTL appropriate to the caller. See [caching](caching.md).

## Walker optimization

Bound the frontier, limit the relationships each hook follows and measure database reads per traversal. The walker exposes batch and prefetch controls; see [graph traversal](graph-traversal.md#framework-prefetch).

## Deferred Saves

### Overview

The `DeferredSaveMixin` provides a pattern for batching multiple database writes into a single operation. This is particularly useful for entities that experience rapid, sequential updates during a single operation (e.g., metadata updates during request processing).

### When to Use

Use deferred saves when:
- An entity receives multiple updates in quick succession
- Updates happen during a single logical operation
- You want to minimize database I/O for better performance

### Basic Usage

```python
from jvspatial.core import Node
from jvspatial.core.mixins import DeferredSaveMixin

class MyEntity(DeferredSaveMixin, Node):
    counter: int = 0
    status: str = "pending"
    metadata: dict = {}
```

**Important**: Place `DeferredSaveMixin` before `Node` in the inheritance list to ensure proper method resolution order (MRO).

### API Reference

```python
# New entities start with deferred batching on when globally allowed.
# Optional: entity.enable_deferred_saves()  # after flush(), or if auto-init off

# Multiple updates - no database writes yet
entity.counter += 1
await entity.save()  # Only marks dirty, no DB write
entity.status = "processing"
await entity.save()  # Still just marks dirty
entity.metadata["key"] = "value"
await entity.save()  # Still just marks dirty

# Single database write when you're done
await entity.flush()  # Performs actual DB write

# Disable deferred saves (returns to normal save behavior)
entity.disable_deferred_saves()
```

### Properties

```python
# Check if entity has pending changes
if entity.is_dirty:
    await entity.flush()

# Check if deferred mode is enabled
if entity.deferred_saves_enabled:
    print("Deferred saves are active")
```

### Environment Variable

Control deferred saves globally via environment variable:

```bash
# Enable deferred saves (default)
JVSPATIAL_ENABLE_DEFERRED_SAVES=true

# Disable deferred saves (all save() calls write immediately)
JVSPATIAL_ENABLE_DEFERRED_SAVES=false
```

When disabled globally, `save()` always writes immediately (construction does not enable batching).

**Serverless mode:** When `is_serverless_mode()` is true (e.g. AWS Lambda or `SERVERLESS_MODE=true`), deferred saves are **always off**, even if `JVSPATIAL_ENABLE_DEFERRED_SAVES=true`. Use `deferred_saves_globally_allowed()` for the effective runtime check.

### Complete Example

```python
from jvspatial.core import Node
from jvspatial.core.mixins import DeferredSaveMixin

class Conversation(DeferredSaveMixin, Node):
    interaction_count: int = 0
    last_interaction_at: datetime = None
    metadata: dict = {}

async def process_interaction(conversation: Conversation, data: dict):
    # Batching is on at construct when allowed; call enable_deferred_saves() only after flush()
    # if you need another batch in the same session.

    try:
        # Multiple updates during processing
        conversation.interaction_count += 1
        await conversation.save()  # Deferred

        conversation.last_interaction_at = datetime.now()
        await conversation.save()  # Deferred

        conversation.metadata["last_input"] = data.get("input")
        await conversation.save()  # Deferred

        # ... more processing ...

    finally:
        # Single database write at the end; flush() ends deferred batching
        await conversation.flush()  # One DB write for all changes
```

### Performance Impact

Without deferred saves:
- 3 updates = 3 database writes
- Higher I/O overhead
- More latency per operation

With deferred saves:
- 3 updates = 1 database write
- Reduced I/O overhead
- Lower latency for multi-update operations

### Best Practices

1. **Always call `flush()` in a finally block** to ensure changes are persisted
2. **Use with entities that have predictable update patterns** where you know multiple saves will occur
3. **Check `is_dirty` before flushing** if you want to avoid unnecessary writes
4. **Disable deferred saves before flushing** to ensure the flush actually writes

## Advanced Optimizations

### Declarative Database Indexing

jvspatial supports declarative indexing using field annotations. Indexes are automatically created on first use:

#### Single-Field Indexes

```python
from jvspatial.core.annotations import attribute
from jvspatial.core.entities import Object

class User(Object):
    # Indexed field - automatically creates database index
    user_id: str = attribute(indexed=True, description="User identifier")

    # Unique indexed field
    email: str = attribute(indexed=True, index_unique=True, description="Email address")

    # Indexed nested field (stored in context)
    status: str = attribute(indexed=True, default="active")
```

#### Compound Indexes

```python
from jvspatial.core.annotations import attribute, compound_index

@compound_index([("user_id", 1), ("status", 1)])
class User(Object):
    user_id: str = attribute(indexed=True)
    status: str = attribute(indexed=True)
    email: str = ""
```

#### How It Works

1. **When indexes are created (jvspatial)**: `GraphContext.ensure_indexes()` is invoked when a class is first used for `save` / `find` (unless `JVSPATIAL_AUTO_CREATE_INDEXES` is false, or in serverless mode where the default is off to reduce cold start). A host application can also call `ensure_indexes` for specific entity classes during its own startup if it needs indexes before the first ORM use.
2. **Database-Specific**: Each database backend implements indexing via the optional `Database.create_index()` API (and optional `Database.drop_deprecated_indexes()` for named-index cleanup). Defaults no-op with a log line when not implemented.
   - **MongoDB** (`jvspatial.db.mongodb.MongoDB`): Native `create_index()`. If an index with the same name has different options (Mongo error 85) or a different name shares the same key pattern (error 86), the adapter drops the conflicting index and recreates. Passes `partialFilterExpression` and `sparse` from entity metadata.
   - **SQLite**: Creates JSON path indexes using `json_extract()`
   - **DynamoDB**: Creates Global Secondary Indexes (GSI) transparently
   - **JSON**: No-op (indexing not applicable for file-based storage)
3. **Query Optimization**: Queries on indexed fields use indexes for better performance when the backend supports it.
4. **Custom adapters**: Implement `create_index` for performance; implement `drop_deprecated_indexes` if your backend has named indexes and you want to honor a map of collection → former index names passed in at application startup. See the [Custom Database guide](custom-database-guide.md#database-interface).
5. **Partial and compound indexes**: Use `index_partial_filter_expression` on `attribute()` and `partial_filter_expression` (and optional `sparse`) on `@compound_index` for MongoDB. Field names in `@compound_index` are model field names, not `context.*` (the framework maps them to `context.<field>` in storage).

#### Index Usage Examples

```python
# These queries will use indexes automatically
active_users = await User.find({"context.user_id": "123"})  # Uses user_id index
user = await User.find_one({"context.email": "alice@example.com"})  # Uses email index
filtered = await User.find({"context.user_id": "123", "context.status": "active"})  # Uses compound index
```

### Transparent DynamoDB Indexing

The adapter's `create_index()` declares string keys and writes matching
nonempty string values into top-level index attributes. Other value types
remain in the JSON document. Single-field equality queries can use a GSI when
the key type matches. Numeric, boolean and compound-only filters use document
matching so sparse index membership cannot exclude qualifying records.
Server-side `COUNT` requires complete predicate coverage. Other counts evaluate
the remaining conditions before reporting a total.

### Selective field loading

Use the database's `find_projected` API for selected record fields. Check `supports_native_projected_reads` when transfer size matters. The portable implementation can load records before projecting them.

### Connection pooling

PostgreSQL accepts `min_size` and `max_size` when constructing the adapter.

```python
from jvspatial.db import create_database

db = create_database("postgres", dsn=database_url, min_size=2, max_size=10)
```

## Best Practices

1. **Use `count()` instead of `len(find())`** - Database-level counting is much more efficient
2. **Use `find_one()` instead of `find(...)[0]`** - Optimized for single-record retrieval
3. **Use `node()` instead of `nodes()[0]`** - Direct single-node graph traversal
4. Use appropriate batch sizes for your data
5. Implement caching for frequently accessed data
6. Choose the right database implementation
7. **Index frequently queried fields** - Use `indexed=True` on fields used in queries
8. Monitor and optimize database queries
9. Use parallel processing when appropriate
10. Manage memory usage in large operations
11. Use connection pooling
12. Profile your application regularly
13. Implement monitoring and alerting
14. **Use `DeferredSaveMixin`** for entities with multiple rapid updates to batch writes

## See Also

- [Database Configuration](server-api.md)
- [Caching System](caching.md)
- [Graph Traversal](graph-traversal.md)
- [Observability](observability.md)