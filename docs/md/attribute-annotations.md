# Attribute Annotation System

The jvspatial framework provides an elegant annotation system for marking entity attributes with special behaviors using the `attribute()` field helper.

## Overview

- **`attribute(protected=True)`**: Prevents modification after initial assignment during object construction
- **`attribute(transient=True)`**: Excludes fields from serialization/export operations
- **`attribute(private=True)`**: Marks fields as private/internal use only
- **`attribute(indexed=True)`**: Creates a database index on the field for query optimization
- **`attribute(index_unique=True)`**: Requests a unique index when combined with `indexed=True`
- **`@compound_index([...])`**: Creates a compound index on multiple fields
- **Compound decorators**: Combine both annotations for fields that are both immutable and non-persistent

## Quick Example

```python
from pydantic import BaseModel, Field
from jvspatial.core.annotations import attribute, AttributeMixin

class MyEntity(AttributeMixin, BaseModel):
    # Protected - cannot be modified after initialization
    id: str = attribute(protected=True, description="Unique identifier")

    # Normal - can be freely modified
    name: str = "Default Name"

    # Transient - excluded from exports
    cache: dict = attribute(transient=True, default_factory=dict)

    # Both protected and transient
    internal_state: dict = attribute(protected=True, transient=True, default_factory=dict)
```

## Core Concepts

### Indexed Attributes

Use `indexed=True` to declare a single-field index.

```python
from jvspatial import Object, attribute

class User(Object):
    # Single-field index
    user_id: str = attribute(indexed=True, description="User identifier")

    # Unique index
    email: str = attribute(indexed=True, index_unique=True, description="Email address")

    # Indexed nested field (stored in context)
    status: str = attribute(indexed=True, default="active")
```

The adapter and its index policy determine which declarations are applied. The query planner chooses whether to use an index. See the [PostgreSQL guide](postgres-guide.md) for managed and constraints-only policies.

### Compound Indexes

For multi-field indexes, use the `@compound_index` decorator:

```python
from jvspatial import Object, attribute
from jvspatial.core.annotations import compound_index

@compound_index([("user_id", 1), ("status", 1)])
class User(Object):
    user_id: str = attribute(indexed=True)
    status: str = attribute(indexed=True)
    email: str = ""
```

The decorator takes a list of tuples: `(field_name, direction)` where direction is `1` for ascending or `-1` for descending.

### Protected, transient and private attributes

Declare persisted fields on the entity class. `protected=True` prevents reassignment after construction. `transient=True` excludes a field from the exported record. For mutable defaults use a factory to give each instance its own value.

```python
from pydantic import PrivateAttr
from jvspatial import Object, attribute


class ImportRecord(Object):
    source: str = attribute(protected=True)
    rows_processed: int = attribute(default=0, ge=0)
    warnings: list[str] = attribute(transient=True, default_factory=list)
    _scratch: dict = PrivateAttr(default_factory=dict)
```

A private attribute holds runtime state on the instance. Declare it before assigning it. Use a normal model field with `attribute(protected=True, transient=True)` when the field should be readable, protected against reassignment, and omitted from export.

## See Also

- [Entity Reference](entity-reference.md) - Core entity types
- [Walker Trail Tracking](walker-trail-tracking.md) - Walker-specific features
- [Examples](examples.md) - More usage examples