# Entity Reference

## Library Reference

### Core Classes

#### `Object`
Base class for all persistent objects.

**Important**: Object is a fundamental entity type that is NOT connected by edges on the graph.
Object.delete() simply removes the entity from the database. The cascade parameter is ignored
for Object entities as they have no graph connections.

```python
class Object(BaseModel):
    id: str = Field(default="")

    async def save() -> "Object"
    @classmethod
    async def get(cls, id: str) -> Optional["Object"]
    @classmethod
    async def create(cls, **kwargs) -> "Object"
    @classmethod
    async def create_if_absent(cls, **kwargs) -> tuple["Object", bool]
    @classmethod
    async def find(cls, query: Optional[dict] = None, **filters) -> List["Object"]
    @classmethod
    async def find_one(cls, query: Optional[dict] = None, **filters) -> Optional["Object"]
    @classmethod
    async def count(cls, query: Optional[dict] = None, **filters) -> int
    async def delete(cascade: bool = False) -> None  # cascade is ignored for Object entities
    async def export() -> dict
```

**`create_if_absent`** — persist only when no row exists for the given `id`.
Returns `(entity, created)`. On conflict, rehydrates the **stored** winner
(never merges proposed fields). Does not call through upsert `save()`.
Requires a deterministic `id` for idempotency; auto-generated ids always
create. See `Database.insert_if_absent` / `InsertIfAbsentResult`.

**Convenience Methods**

- `await Object.count()` → count all objects of that type
- `await Object.count({"context.active": True})` → count filtered objects using query dict
- `await Object.count(active=True)` → count filtered objects using keyword arguments
- `await Object.find_one({"context.email": "alice@example.com"})` → find single object matching query (returns None if not found)
- `await Object.find_one(email="alice@example.com")` → find single object using keyword arguments

**Attribute assignment:** `Object` rejects names absent from its class hierarchy, including new underscore-prefixed names. Persisted fields should be declared with `@attribute(...)`; runtime-only state should use Pydantic `PrivateAttr`. A private method or descriptor already declared on the class may be replaced on an instance (for example, by a test double), but assigning an undeclared `_helper` still raises `AttributeError`. See [SPEC §2.1](../../SPEC.md#21-object--base-persistable-entity).

#### `Node(Object)`
Represents graph nodes with connection capabilities.

**Important**: Node is the only entity type that can be connected by edges on the graph.
Node.delete() performs cascade deletion by default, removing all connected edges and
dependent nodes (nodes that are solely connected to the node being deleted).

```python
class Node(Object):
    async def connect(other: "Node", edge: Type["Edge"] = Edge,
                     direction: str = "out", **kwargs) -> "Edge"
    async def edges(direction: str = "", limit: Optional[int] = None) -> List["Edge"]
    async def connection_count() -> int  # degree; one COUNT over the edge collection
    async def nodes(direction: str = "both", node: Optional[...] = None,
                   edge: Optional[...] = None, **kwargs) -> List["Node"]
    async def node(direction: str = "out", node: Optional[...] = None,
                  edge: Optional[...] = None, **kwargs) -> Optional["Node"]
    async def delete(cascade: bool = True) -> None  # Cascades by default
    @classmethod
    async def all() -> List["Node"]
    @classmethod
    async def count(cls, query: Optional[dict] = None, **kwargs) -> int  # Inherited from Object
```

**Adjacency:** the edge collection is the only source of truth — node rows
carry no `edges` array. Use `edges()`, `connection_count()` and `nodes()`
rather than inspecting node documents for links. See [graph-context.md](graph-context.md).

**Key Methods:**

- **`nodes()`**: Returns a list of connected nodes with filtering options — one database round trip on Postgres, MongoDB and SQLite for every filter shape, `limit` included
- **`node()`**: Returns a single connected node (first match) or None - convenience method when you expect only one result
- **`count_nodes()`**: Counts connected nodes with the same filters as `nodes()` (one `COUNT`; prefer it to `len(await n.nodes())`)
- **`nodes_page(sort=, cursor=, limit=)`**: Keyset-paginated neighbours, returns `(nodes, next_cursor)`
- **`neighborhood(depth)`**: Multi-hop neighbor fetch (Postgres `traverse` fast path or BFS fallback)
- **`nodes_bulk(node_ids)`**: Batch neighbor fetch for many source IDs in two queries
- **`delete(cascade=True)`**: Deletes the node and cascades deletion of all connected edges and dependent nodes
- **`delete(cascade=False)`**: Deletes only this node and its incident edges.
  It does not traverse or delete neighbouring nodes, including shared or cyclic
  subgraphs. Its graph reads depend on the node's degree, not the reachable graph.

#### Class-Aware Retrieval and Ghost Node Fallback

`Node.get(id)` and `Object.get(id)` are class-aware: they only return instances of the requested class or its subclasses. For example, `Agent.get(action_id)` returns `None` when the record is an Action (cross-hierarchy call).

When the stored entity's concrete class module is not imported (e.g. an action removed from an agent's configuration), the record is a "ghost node." In this case, `Node.get(ghost_id)` falls back to returning a base `Node` instance rather than `None`, so callers can still call `node.delete(cascade=True)` through the standard interface. This ensures proper edge cleanup and cascade deletion without raw database manipulation. Subclass-specific getters (e.g. `Action.get(ghost_id)`) continue to return `None` when the concrete class is unknown.

#### `Edge(Object)`
Represents connections between nodes.

**Important**: Edge entities are not connected by edges themselves. Edge.delete() simply
removes the edge from the database. Edge entities connect Node entities but are not
part of the graph structure themselves.

```python
class Edge(Object):
    source: str  # Source node ID
    target: str  # Target node ID
    direction: str = "both"  # "in", "out", or "both"

    async def delete() -> None  # Simple deletion, no cascading
    @classmethod
    async def count(cls, query: Optional[dict] = None, **kwargs) -> int  # Inherited from Object
```

#### Convention: `Node` vs `Object`

The library lets you persist either as a `Node` (graph member) or an `Object` (flat record). Pick correctly — orphaned nodes and graph-traversed objects are both anti-patterns. Conventions for applications built on jvspatial:

- **A `Node` MUST be connected to the graph.** Every node must be reachable from `Root`, directly or through intermediate nodes. If a record is never traversed to or from, it should not be a `Node`.
- **Declare an application-root node.** Create a single top-level class — `App`, `MyApp`, or similar — extending `Node`. Instantiate once and connect to `Root`. Treat this app-root as the entry point for all application state.
- **All application nodes hang off the app-root.** Connect them directly to the app-root, or beneath a branch/category node under it (e.g. `App -> Users -> User`, `App -> Catalog -> Product`). Do not connect application nodes directly to `Root`.
- **Use `Object` for record-style data with no graph relationships.** Audit logs, change events, denormalized snapshots, ledger entries, and raw inbound payloads belong in `Object`, not `Node`. **`ChangeEvent` is an `Object`.** Rule of thumb: if nothing will ever traverse to or from the record, it is not a node.

#### `Walker`
Graph traversal agent with hook-based logic.

```python
class Walker(BaseModel):
    response: dict = Field(default_factory=dict)
    current_node: Optional[Node] = None
    paused: bool = False

    async def spawn(start: Optional[Node] = None) -> "Walker"
    async def visit(nodes: Union[Node, List[Node]]) -> list
    async def resume() -> "Walker"
    async def disengage() -> "Walker"
        """Halt the walk and remove walker from graph"""
    def skip() -> None
        """Skip processing of current node and proceed to next"""

    # Queue Management Operations
    def dequeue(nodes: Union[Node, List[Node]]) -> List[Node]
    def prepend(nodes: Union[Node, List[Node]]) -> List[Node]
    def append(nodes: Union[Node, List[Node]]) -> List[Node]
    def add_next(nodes: Union[Node, List[Node]]) -> List[Node]
    def get_queue() -> List[Node]
    def clear_queue() -> None
    def insert_after(target_node: Node, nodes: Union[Node, List[Node]]) -> List[Node]
    def insert_before(target_node: Node, nodes: Union[Node, List[Node]]) -> List[Node]
    def is_queued(node: Node) -> bool

    # Properties
    @property
    def here() -> Optional[Node]  # Current node being visited
    @property
    def visitor() -> Optional["Walker"]  # Walker instance itself
```

#### `Walker.disengage()`
The `disengage` method permanently halts a walker's traversal and removes it from the graph. This is a terminal operation that cannot be undone.

**Behavior**:
- Removes the walker from its current node (if present)
- Clears the current node reference
- Sets the `paused` flag to `True`
- Walker cannot be resumed after disengagement

**Returns**:
The walker instance in its disengaged state for inspection

**Example Usage**:
```python
# Start traversal
walker = CustomWalker()
await walker.spawn(root_node)

# ... during walk when permanent stop needed ...

# Disengage the walker (permanent halt)
await walker.disengage()

# Walker is now off the graph
print(f"Walker current node: {walker.here}")  # None
print(f"Walker paused state: {walker.paused}")  # True

# Attempting to resume will not work
# await walker.resume()  # Would have no effect
```



#### `NodeQuery`
Query builder for filtering connected nodes.

```python
class NodeQuery:
    async def filter(*, node: Optional[Union[str, List[str]]] = None,
                    edge: Optional[Union[str, Type["Edge"], List[...]]] = None,
                    direction: str = "both", **kwargs) -> List["Node"]
```

#### `ObjectPager`
Database-level pagination for efficient handling of large object collections.

```python
class ObjectPager:
    def __init__(self, object_type: Type[Object], page_size: int = 20,
                 filters: Optional[dict] = None, order_by: Optional[str] = None,
                 order_direction: str = "asc")

    async def get_page(self, page: int = 1) -> List[Object]
    async def next_page() -> List[Object]
    async def previous_page() -> List[Object]

    # Properties
    @property
    def current_page() -> int
    @property
    def has_next_page() -> bool
    @property
    def has_previous_page() -> bool
    @property
    def is_cached() -> bool
```

**Usage Examples:**

```python
from jvspatial.core import ObjectPager, paginate_objects, paginate_by_field
from myapp.models import City  # Application-defined entity

# Simple pagination helper
cities = await paginate_objects(City, page=1, page_size=50)

# Field-based pagination helper
top_cities = await paginate_by_field(
    City, field="population", order="desc", page_size=25
)

# Full-featured pager with filtering
pager = ObjectPager(
    City,
    page_size=100,
    filters={"population": {"$gt": 1000000}},
    order_by="name",
    order_direction="asc"
)

# Navigate through pages
first_page = await pager.get_page(1)
second_page = await pager.next_page()
back_to_first = await pager.previous_page()

# Process all pages efficiently
while True:
    nodes = await pager.next_page()
    if not nodes:
        break
    await process_nodes(nodes)
```

### Pagination Helpers

#### `paginate_objects(object_type, page=1, page_size=20, filters=None)`
Simple helper for paginating objects with optional filtering.

```python
async def paginate_objects(
    object_type: Type[Object],
    page: int = 1,
    page_size: int = 20,
    filters: Optional[dict] = None
) -> List[Object]
```

#### `paginate_by_field(object_type, field, page=1, page_size=20, order="asc", filters=None)`
Field-based pagination with ordering.

```python
async def paginate_by_field(
    object_type: Type[Object],
    field: str,
    page: int = 1,
    page_size: int = 20,
    order: str = "asc",
    filters: Optional[dict] = None
) -> List[Object]
```

### Mixins

#### `DeferredSaveMixin`

A mixin that adds deferred save capability to entities, allowing multiple `save()` calls to be batched into a single database write.

```python
from jvspatial.core import Node
from jvspatial.core.mixins import DeferredSaveMixin

class MyEntity(DeferredSaveMixin, Node):
    counter: int = 0
    status: str = "pending"
```

**Important**: Place `DeferredSaveMixin` before `Node` in the inheritance list.

**Construction:** When `deferred_saves_globally_allowed()` is true, new instances start with deferred batching **on** (no need to call `enable_deferred_saves()` first). Set class attribute `deferred_saves_auto_on_init = False` on a subclass to disable that default.

**Methods:**

```python
def enable_deferred_saves() -> None
    """Enable deferred mode - save() marks dirty instead of writing"""

def disable_deferred_saves() -> None
    """Disable deferred mode - save() writes immediately"""

async def save(*args, **kwargs) -> Any
    """Save entity (deferred if enabled, immediate if disabled)"""

async def flush() -> None
    """Force write if dirty, then clear dirty flag"""
```

**Properties:**

```python
@property
def is_dirty() -> bool
    """True if entity has pending changes"""

@property
def deferred_saves_enabled() -> bool
    """True if deferred mode is active"""
```

**Environment and serverless:**

- `JVSPATIAL_ENABLE_DEFERRED_SAVES` - Raw env preference (default: `true`). When `false`, batching is never allowed.
- `deferred_saves_globally_allowed()` - Effective runtime check: raw env allows **and** not `is_serverless_mode()`. Use this (or rely on the mixin) when you need to branch.
- `flush()` - Ends deferred batching for the entity and persists when dirty (safe to call when deferral was never active).
- `flush_deferred_entities(*entities, strict=False)` - Calls `flush()` on each non-`None` argument; with `strict=False`, logs and continues on failure; with `strict=True`, re-raises after logging.

**Usage Example:**

```python
# Deferred mode is already on when globally allowed; optional:
# entity.enable_deferred_saves()

entity.counter = 1
await entity.save()  # Marks dirty only

entity.status = "done"
await entity.save()  # Still just marks dirty

await entity.flush()  # Single DB write for both changes
```

See [Optimization Guide - Deferred Saves](optimization.md#deferred-saves) for detailed usage patterns.

### Decorators

#### `@on_visit(target_type=None)`
Register methods to execute when visiting nodes. Can be used on both Walker classes and Node/Edge classes.

**Execution Order**: When a walker visits a node/edge:
1. Walker hooks (methods on the walker class) execute first
2. Node/Edge hooks (methods on the node/edge class) execute automatically after

```python
# Walker visiting specific node types (walker hook)
class MyWalker(Walker):
    @on_visit(City)
    async def visit_city(self, here: City): ...

    # Walker visiting any node
    @on_visit()
    async def visit_any(self, here: Node): ...

# Node being visited by specific walker (node hook - automatically executed)
class City(Node):
    @on_visit(Tourist)  # On Node class
    async def handle_tourist(self, visitor: Tourist):
        """Automatically called when Tourist walker visits this node."""
        ...

    # Node hook for any walker
    @on_visit(Walker)
    async def execute(self, visitor: Walker):
        """Automatically called when any walker visits this node."""
        ...
```

#### `@on_exit`
Register cleanup methods after traversal completion.

```python
@on_exit
async def cleanup(self):
    self.response["completed_at"] = datetime.now()
```

## See Also

- [MongoDB-Style Query Interface](mongodb-query-interface.md) - Advanced querying capabilities
- [Object Pagination Guide](pagination.md) - Detailed pagination documentation
- [Walker Queue Operations](walker-queue-operations.md) - Walker queue management
- [Examples](examples.md) - Practical usage examples
- [GraphContext & Database Management](graph-context.md) - Database integration (includes `find_one_and_update` / `find_one_and_delete` on all adapters)

---

**[← Back to README](../../README.md)** | **[Examples →](examples.md)**
