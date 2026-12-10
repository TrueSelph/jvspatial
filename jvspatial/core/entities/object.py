"""Base Object class for jvspatial entities."""

import inspect
from typing import (
    Any,
    AsyncIterator,
    ClassVar,
    Dict,
    List,
    Optional,
    Set,
    Type,
    Union,
)

from pydantic import BaseModel, ConfigDict

from jvspatial.core.context import GraphContext

from ..annotations import (
    AttributeMixin,
    attribute,
    get_compound_indexes,
    get_fulltext_fields,
    get_fulltext_indexes,
    get_indexed_fields,
)
from ..utils import generate_id


class Object(AttributeMixin, BaseModel):
    """Base object with persistence capabilities.

    Attributes:
        id: Unique identifier for the object (protected - cannot be modified after initialization)
        type_code: Type identifier for database partitioning
        _graph_context: GraphContext instance for database operations (transient)
        _initializing: Initialization flag (transient)
    """

    model_config = ConfigDict(extra="ignore")

    # Per-class override of the persisted ``entity`` discriminator. Defaults to
    # ``cls.__name__``. Set this on a subclass when two unrelated ``Object``
    # subtrees share a Python class name (e.g. host-app ``App`` vs library
    # ``App``) and must remain distinguishable at the storage layer.
    __entity_name__: ClassVar[Optional[str]] = None

    # Schema version of the persisted representation. Bump in a subclass
    # when the on-disk shape changes (field rename, removal, restructure)
    # and register a ``@migration`` callable for each version step so the
    # load path can upgrade legacy records in flight. See
    # :mod:`jvspatial.core.migrations` for the framework. Defaults to ``1``
    # (the legacy version); only override on classes that have actually
    # evolved.
    __schema_version__: ClassVar[int] = 1

    @classmethod
    def _entity_name(cls) -> str:
        """Return the persisted entity discriminator for this class.

        Honors ``__entity_name__`` when set on the class (not inherited from a
        parent that happens to set it), otherwise falls back to ``cls.__name__``.
        """
        return cls.__dict__.get("__entity_name__") or cls.__name__

    id: str = attribute(
        protected=True, transient=True, description="Unique identifier for the object"
    )
    entity: str = attribute(
        protected=True,
        transient=True,
        description="Entity class name (protected - cannot be modified after initialization)",
    )
    type_code: str = attribute(transient=True, default="o")
    _initializing: bool = attribute(private=True, default=True)
    _graph_context: Optional["GraphContext"] = attribute(private=True, default=None)

    async def set_context(self: "Object", context: "GraphContext") -> None:
        """Set the GraphContext for this object.

        Args:
            context: GraphContext instance to use for database operations
        """
        self._graph_context = context

    async def get_context(self: "Object") -> "GraphContext":
        """Get the GraphContext, using default if not set.

        Returns:
            GraphContext instance
        """
        if self._graph_context is None:
            from ..context import get_default_context

            self._graph_context = get_default_context()
        return self._graph_context

    def get_collection_name(self: "Object") -> str:
        """Get the collection name for this object type.

        Returns:
            Collection name for database operations
        """
        collection_map = {"n": "node", "e": "edge", "o": "object", "w": "walker"}
        return collection_map.get(self.type_code, "object")

    def __init__(self: "Object", **kwargs: Any) -> None:
        """Initialize an Object with auto-generated ID and obj if not provided."""
        # Prepare kwargs before calling super().__init__() to avoid Pydantic v2 initialization issues
        if "id" not in kwargs:
            # Use class-level type_code or default from Field
            type_code = kwargs.get("type_code")
            if type_code is None:
                # Get the default value from the Field definition
                type_code_field = self.__class__.model_fields.get("type_code")
                if type_code_field and hasattr(type_code_field, "default"):
                    type_code = type_code_field.default
                else:
                    type_code = "o"  # Default type code
            kwargs["id"] = generate_id(type_code, self.__class__._entity_name())
        # Set entity to class name if not provided (protected attribute)
        if "entity" not in kwargs:
            kwargs["entity"] = self.__class__._entity_name()

        # Call super().__init__() first to initialize Pydantic model (including __pydantic_private__)
        # The _initializing attribute defaults to True, so it's already set during Pydantic initialization
        super().__init__(**kwargs)

        # Mark initialization as complete
        self._initializing = False

    def __setattr__(self: "Object", name: str, value: Any) -> None:
        """Set attribute, only allowing fields defined in the class hierarchy.

        This override allows setting fields that are defined in the class or its
        parent classes. It does NOT allow setting arbitrary properties that aren't
        part of the class definition. This ensures type safety and prevents injection
        of unexpected properties.

        Args:
            name: Attribute name
            value: Attribute value

        Raises:
            AttributeError: If trying to set a property that isn't in the class hierarchy
        """
        # Hot path: read the per-class cached frozenset populated by
        # AttributeMixin.__init_subclass__. Falls back to a fresh MRO walk
        # for the rare case where the cache hasn't been populated yet
        # (e.g. very early in Object class construction itself).
        valid_fields = self.__class__.__dict__.get("__hierarchy_fields__")
        if valid_fields is None:
            valid_fields = self._get_class_hierarchy_fields()

        # Private names must also be declared on the class hierarchy. Include
        # methods and descriptors so a declared private helper can be replaced
        # on an instance (for example by a test double), without admitting a
        # new, undeclared underscore attribute.
        private_fields = type(self)._declared_private_fields()
        if name in valid_fields or name in private_fields:
            # Use normal Pydantic setattr for model fields or private attributes
            super().__setattr__(name, value)
        else:
            # Property is not in the class hierarchy - raise error
            raise AttributeError(
                f"Cannot set property '{name}' on {self.__class__.__name__}. "
                f"Property must be defined in the class or one of its parent classes. "
                f"Valid properties: {sorted(valid_fields)}"
            )

    @classmethod
    async def create(cls: Type["Object"], **kwargs: Any) -> "Object":
        """Create and save a new object instance.

        For types using :class:`~jvspatial.core.mixins.DeferredSaveMixin`, the
        first ``save()`` may only mark the instance dirty. An immediate
        ``await flush()`` ensures the row exists in the store so ``get(id)``
        succeeds in the same request

        Args:
            **kwargs: Object attributes

        Returns:
            Created and saved object instance
        """
        obj = cls(**kwargs)
        await obj.save()
        flush_fn = getattr(obj, "flush", None)
        if (
            flush_fn is not None
            and callable(flush_fn)
            and inspect.iscoroutinefunction(flush_fn)
        ):
            await flush_fn()
        return obj

    @classmethod
    async def create_if_absent(
        cls: Type["Object"], **kwargs: Any
    ) -> tuple["Object", bool]:
        """Create and persist only if absent for the given ``id``.

        Idempotent when the caller supplies a deterministic ``id``.
        Unlike :meth:`create` / :meth:`save`, never updates an existing row.
        Returns ``(entity, created)`` where ``entity`` is the stored winner
        (rehydrated from the database when ``created`` is ``False``).

        Does not call through :meth:`save`. For
        :class:`~jvspatial.core.mixins.DeferredSaveMixin` types, ``flush()``
        runs only when ``created`` is ``True`` (mirrors :meth:`create`'s
        end-of-batch clear when the insert won).
        """
        obj = cls(**kwargs)
        context = await obj.get_context()
        await context.ensure_indexes(cls)

        # Build the persistence record the same way GraphContext.save does,
        # but route through insert_if_absent instead of save.
        if hasattr(obj, "type_code"):
            type_code = getattr(obj, "type_code", "")
            if type_code in ("n", "e", "w"):
                record = await obj.export()
                if "entity" not in record:
                    record["entity"] = obj.entity
            else:
                record = await obj.export()
                entity_id = getattr(obj, "id", None)
                if entity_id:
                    id_parts = entity_id.split(".")
                    entity_name_resolver = getattr(cls, "_entity_name", None)
                    expected_entity_name = (
                        entity_name_resolver()
                        if callable(entity_name_resolver)
                        else cls.__name__
                    )
                    if (
                        len(id_parts) != 3
                        or id_parts[0] != obj.type_code
                        or id_parts[1] != expected_entity_name
                    ):
                        new_id = generate_id(obj.type_code, expected_entity_name)
                        object.__setattr__(obj, "id", new_id)
                        record["id"] = new_id
        else:
            record = await obj.export()
            from jvspatial.utils.serialization import serialize_datetime

            record = serialize_datetime(record)
            if "entity" not in record and hasattr(obj, "entity"):
                record["entity"] = obj.entity

        from jvspatial.utils.normalization import (
            is_text_normalization_enabled,
            normalize_data,
        )

        if is_text_normalization_enabled():
            record = normalize_data(record)

        if hasattr(obj, "get_collection_name"):
            collection = obj.get_collection_name()
        else:
            type_code = obj.type_code
            if type_code == "n":
                collection = "node"
            elif type_code == "e":
                collection = "edge"
            else:
                collection = type_code.lower()

        is_node = hasattr(obj, "type_code") and getattr(obj, "type_code", "") == "n"
        if is_node:
            record.pop("edges", None)

        result = await context.database.insert_if_absent(collection, record)

        if result.created:
            entity: Object = obj
            await context._add_to_cache(entity.id, entity, result.record)
            flush_fn = getattr(entity, "flush", None)
            if (
                flush_fn is not None
                and callable(flush_fn)
                and inspect.iscoroutinefunction(flush_fn)
            ):
                await flush_fn()
            return entity, True

        entity_opt = await context._deserialize_entity(cls, result.record)
        if entity_opt is None:
            raise RuntimeError(
                f"create_if_absent could not rehydrate {cls.__name__} "
                f"from stored record id={result.record.get('id')!r}"
            )
        entity = entity_opt
        entity._graph_context = context
        await context._add_to_cache(entity.id, entity, result.record)
        return entity, False

    async def update(
        self: "Object",
        properties: Dict[str, Any],
        skip_protected: bool = True,
        skip_private: bool = True,
    ) -> Dict[str, Any]:
        """Update properties from the class hierarchy.

        This method validates that each property is defined in the class or its
        parent classes (not child classes) before updating. This ensures type
        safety and prevents injection of unexpected properties.

        Args:
            properties: Dictionary of property names to values to update
            skip_protected: If True, skips protected attributes (default: True)
            skip_private: If True, skips private attributes (starting with _) (default: True)

        Returns:
            Dictionary with:
                - success: Boolean indicating if any properties were successfully updated
                - updated: Dict mapping property names to their new values
                - skipped: Dict mapping property names to skip reasons
                - message: Human-readable summary message

        Examples:
            # Update properties on an entity
            result = await entity.update({
                "name": "New Name",
                "description": "New Description",
                "invalid_field": "value"
            })
            # result = {
            #     "success": True,
            #     "updated": {
            #         "name": "New Name",
            #         "description": "New Description"
            #     },
            #     "skipped": {
            #         "invalid_field": "invalid_property"
            #     },
            #     "message": "Partially updated: 2 succeeded, 1 skipped"
            # }
        """
        from ..annotations import get_protected_attrs

        updated: Dict[str, Any] = {}  # property_name -> new_value
        skipped: Dict[str, str] = {}  # property_name -> reason

        # Get all valid fields from the class hierarchy
        valid_fields = self._get_class_hierarchy_fields()

        # Get protected attributes if we need to check them
        protected_attrs: Set[str] = set()
        if skip_protected:
            protected_attrs = get_protected_attrs(self.__class__)

        for prop_name, prop_value in properties.items():
            # Skip private attributes if requested
            if skip_private and prop_name.startswith("_"):
                skipped[prop_name] = "private_attribute"
                continue

            # Check if property is in the class hierarchy
            if prop_name not in valid_fields:
                skipped[prop_name] = "invalid_property"
                continue

            # Check if property is protected
            if skip_protected and prop_name in protected_attrs:
                skipped[prop_name] = "protected_attribute"
                continue

            # Attempt to update the property
            try:
                setattr(self, prop_name, prop_value)
                updated[prop_name] = prop_value
            except (AttributeError, ValueError, TypeError) as e:
                skipped[prop_name] = f"update_failed: {str(e)}"

        # Determine success status and message
        total_requested = len(properties)
        total_updated = len(updated)
        total_skipped = len(skipped)
        success = total_updated > 0

        if total_updated == total_requested:
            message = f"Successfully updated {total_updated} property(ies)"
        elif total_updated > 0:
            message = (
                f"Partially updated: {total_updated} succeeded, {total_skipped} skipped"
            )
        elif total_skipped > 0:
            message = f"Update failed: {total_skipped} property(ies) skipped"
        else:
            message = "No properties to update"

        return {
            "success": success,
            "updated": updated,
            "skipped": skipped,
            "message": message,
        }

    async def export(
        self: "Object",
        exclude_transient: bool = True,
        exclude: Optional[Union[set, Dict[str, Any]]] = None,
        flat: bool = False,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Export the object to a dictionary using model_dump() as the base.

        This is the standard, transparent method for dumping Object contents
        and all of its derivatives. It automatically handles transient properties,
        allows custom exclusions, and includes fields from the class hierarchy
        (the class itself and its parent classes, but not child classes).

        Args:
            exclude_transient: Whether to automatically exclude transient fields (default: True)
            exclude: Additional fields to exclude (can be a set of field names or a dict)
            flat: If True, return attributes at top level instead of nested under context (for API responses)
            **kwargs: Additional arguments passed to model_dump() (e.g., exclude_none, mode, etc.)

        Returns:
            Dictionary representation of the object, excluding transient and specified fields.
            Includes all fields from the class hierarchy (class and parent classes, not child classes).

        Examples:
            # Standard export (excludes transient fields)
            data = await obj.export()

            # Export including transient fields
            data = await obj.export(exclude_transient=False)

            # Export with custom exclusions
            data = await obj.export(exclude={"internal_field", "debug_field"})

            # Export with model_dump options
            data = await obj.export(exclude_none=True, mode="json")
        """
        if hasattr(self, "model_dump"):
            # Build exclude set starting with any provided exclusions
            exclude_set = set(exclude) if exclude else set()

            # Merge with any exclude from kwargs (model_dump format)
            if "exclude" in kwargs:
                kwargs_exclude = kwargs.pop("exclude")
                if isinstance(kwargs_exclude, (set, dict)):
                    exclude_set.update(
                        kwargs_exclude
                        if isinstance(kwargs_exclude, set)
                        else kwargs_exclude.keys()
                    )

            # Add transient fields if requested
            if exclude_transient:
                exclude_set.update(self._get_transient_attrs())

            # Pass exclude to model_dump if we have anything to exclude
            if exclude_set:
                kwargs["exclude"] = exclude_set

            # Use model_dump with all options
            result: Dict[str, Any] = self.model_dump(**kwargs)

            # Include fields from __dict__ that are defined in the class hierarchy
            # (class + parents, not children). This ensures all valid properties are exported.
            # But respect exclusions - don't add back fields that were explicitly excluded
            valid_fields = self._get_class_hierarchy_fields()

            # Include fields from __dict__ that are in the class hierarchy
            # but might not be in model_dump (e.g., if they were set via __setattr__)
            # Skip fields that were explicitly excluded
            for field_name in valid_fields:
                if (
                    field_name in self.__dict__
                    and field_name not in result
                    and field_name not in exclude_set
                ):
                    result[field_name] = self.__dict__[field_name]

            # Serialize datetime objects to ensure JSON compatibility
            from jvspatial.utils.serialization import serialize_datetime

            result = serialize_datetime(result)

            # Return nested persistence format (same as Node/Edge/Walker) or flat for API responses
            if flat:
                return {"id": self.id, "entity": self.entity, **result}
            return {
                "id": self.id,
                "entity": self.entity,
                "context": result,
            }
        else:
            # Handle non-Pydantic objects
            return self._export_with_transient_exclusion(exclude_transient)

    def _get_transient_attrs(self) -> set:
        """Get transient attributes for this object."""
        from ..annotations import get_transient_attrs

        return get_transient_attrs(self.__class__)

    # Per-class cached frozenset of valid field names across the MRO.
    # Populated by ``AttributeMixin.__init_subclass__`` so the hot
    # ``__setattr__`` path can do a single membership check instead of
    # an MRO walk per assignment (audit hot-path fix: dropped per-instance
    # cost from ~16us to <5us).
    __hierarchy_fields__: ClassVar[frozenset] = frozenset()

    @classmethod
    def _declared_private_fields(cls) -> frozenset[str]:
        """Cache the class declaration scan used by every attribute write."""
        cached = cls.__dict__.get("__private_fields_cache__")
        if cached is None:
            cached = frozenset(
                key
                for base in cls.__mro__
                for key in (
                    set(getattr(base, "__private_attributes__", {}) or {})
                    | {
                        field
                        for field in vars(base)
                        if field.startswith("_") and not field.startswith("__")
                    }
                    | {
                        field
                        for field in getattr(base, "__annotations__", {})
                        if field.startswith("_") and not field.startswith("__")
                    }
                )
            )
            type.__setattr__(cls, "__private_fields_cache__", cached)
        return cached

    @classmethod
    def _get_class_hierarchy_fields(cls: Type["Object"]) -> Set[str]:
        """Get all model fields from this class and its parent classes (not children).

        Returns a copy of the per-class ``__hierarchy_fields__`` cache when
        populated. Falls back to a fresh MRO walk only when invoked before
        ``AttributeMixin.__init_subclass__`` has run (e.g. on ``Object``
        itself, where the cache is the empty default).

        Returns:
            Set of field names defined in this class and its parents
        """
        cached = cls.__dict__.get("__hierarchy_fields__")
        if cached:
            return set(cached)

        # Cold path: replicate the legacy MRO walk so behavior is
        # identical for non-cached classes.
        fields: Set[str] = set()
        for klass in cls.__mro__:
            if issubclass(klass, Object) and hasattr(klass, "model_fields"):
                fields.update(klass.model_fields.keys())
        return fields

    @classmethod
    def _get_top_level_fields(cls: Type["Object"]) -> set:
        """Get fields that are stored at top level in persistence format.

        Override this method in subclasses to declare which fields are stored
        at the top level (outside "context") in the export format.

        Returns:
            Set of field names stored at top level (default: empty set)

        Examples:
            # In Edge subclass:
            @classmethod
            def _get_top_level_fields(cls):
                return {"source", "target", "bidirectional"}
        """
        return set()

    def _export_with_transient_exclusion(
        self, exclude_transient: bool = True
    ) -> Dict[str, Any]:
        """Export object data while respecting transient attribute annotations.

        Args:
            exclude_transient: Whether to exclude transient attributes

        Returns:
            Dictionary of object data with transient attributes excluded if requested
        """
        if hasattr(self, "model_dump"):
            # For Pydantic models, get base export
            exclude_set = set()
            if exclude_transient:
                exclude_set.update(self._get_transient_attrs())

            # Use Pydantic's exclude parameter for efficiency
            result: Dict[str, Any] = self.model_dump(
                exclude=exclude_set if exclude_set else None
            )
            return result

        # For regular objects, use __dict__
        result_data: Dict[str, Any] = self.__dict__.copy()

        if exclude_transient:
            # Remove transient attributes
            transient_attrs = self._get_transient_attrs()
            for attr in transient_attrs:
                result_data.pop(attr, None)

        return result_data

    async def save(self: "Object") -> "Object":
        """Save the object to the database.

        Note: Indexes are only created automatically if JVSPATIAL_AUTO_CREATE_INDEXES=true
        is set. By default, indexes are not created automatically.

        Returns:
            The saved object instance
        """
        context = await self.get_context()
        # Ensure indexes are created on first save (only if auto-create is enabled)
        await context.ensure_indexes(self.__class__)
        await context.save(self)
        return self

    async def delete(self: "Object", cascade: bool = False) -> None:
        """Delete the object from the database.

        Object is a fundamental entity type that is NOT connected by edges on the graph.
        This method simply removes the entity from the database. The cascade parameter
        is ignored for Object entities as they have no graph connections.

        For Node entities, use Node.delete() which handles cascading deletion of edges
        and dependent nodes.

        Args:
            cascade: Ignored for Object entities
        """
        context = await self.get_context()
        await context.delete(self, cascade=False)

    @classmethod
    async def get(cls: Type["Object"], obj_id: str) -> Optional["Object"]:
        """Retrieve an object by ID.

        Args:
            obj_id: Object ID to retrieve

        Returns:
            Object instance if found, else None
        """
        from ..context import get_default_context

        context = get_default_context()
        return await context.get(cls, obj_id)

    @classmethod
    async def find(
        cls: Type["Object"], query: Optional[Dict[str, Any]] = None, **kwargs: Any
    ) -> List["Object"]:
        """Find objects matching the given filters.

        Args:
            query: Optional query dictionary (e.g., {"context.active": True})
            **kwargs: Additional filters as keyword arguments (e.g., active=True)

        Returns:
            List of matching Object instances

        Examples:
            # Fetch all matching objects
            users = await User.find({"context.active": True})

            # Count matching objects
            count = await User.count({"context.active": True})
        """
        from ..context import get_default_context

        context = get_default_context()
        # Ensure indexes are created on first find (only if auto-create is enabled)
        await context.ensure_indexes(cls)
        collection, final_query = await cls._build_database_query(
            context, query, kwargs
        )

        results = await context.database.find(collection, final_query)
        objects: List["Object"] = []
        for data in results:
            try:
                obj = await context._deserialize_entity(cls, data)
                if obj:
                    objects.append(obj)
            except Exception:
                continue
        return objects

    @classmethod
    async def find_iter(
        cls: Type["Object"],
        query: Optional[Dict[str, Any]] = None,
        *,
        sort: Optional[List[tuple]] = None,
        batch_size: int = 100,
        cursor: Optional[bytes] = None,
        **kwargs: Any,
    ) -> AsyncIterator["Object"]:
        """Iterate matching objects in constant memory.

        Async-iterator surface over :meth:`Database.find_iter`. Use this
        when ``find()`` would materialize too many rows::

            async for user in User.find_iter({"context.active": True}, batch_size=500):
                await process(user)

        Args:
            query: Optional Mongo-style query (same operators as :meth:`find`).
            sort: Optional ``[(field, direction)]`` for stable ordering.
                When omitted, the backend pages by ``id`` ascending.
            batch_size: Records per round trip. Default 100. Tune up
                for throughput, down for latency.
            cursor: Opaque bytes from a prior iteration to resume.
            **kwargs: Additional field filters merged into ``query``.

        Yields:
            One hydrated ``Object`` (or subclass) instance per iteration.
            Records that fail to deserialize are skipped (matching
            ``find()`` semantics).
        """
        from ..context import get_default_context

        context = get_default_context()
        await context.ensure_indexes(cls)
        collection, final_query = await cls._build_database_query(
            context, query, kwargs
        )

        async for data in context.database.find_iter(
            collection,
            final_query,
            sort=sort,
            batch_size=batch_size,
            cursor=cursor,
        ):
            try:
                obj = await context._deserialize_entity(cls, data)
            except Exception:
                continue
            if obj is not None:
                yield obj

    @classmethod
    async def find_one(
        cls: Type["Object"], query: Optional[Dict[str, Any]] = None, **kwargs: Any
    ) -> Optional["Object"]:
        """Find the first object matching the given filters.

        Args:
            query: Optional query dictionary (e.g., {"context.active": True})
            **kwargs: Additional filters as keyword arguments (e.g., active=True)

        Returns:
            First matching Object instance, or None if not found

        Examples:
            # Find first matching object
            user = await User.find_one({"context.email": "user@example.com"})

            # Find using keyword arguments
            user = await User.find_one(email="user@example.com")
        """
        from ..context import get_default_context

        context = get_default_context()
        collection, final_query = await cls._build_database_query(
            context, query, kwargs
        )

        result = await context.database.find_one(collection, final_query)
        if not result:
            return None

        try:
            obj = await context._deserialize_entity(cls, result)
            return obj
        except Exception:
            return None

    @classmethod
    async def count(
        cls: Type["Object"], query: Optional[Dict[str, Any]] = None, **kwargs: Any
    ) -> int:
        """Count objects matching the provided filters.

        Args:
            query: Optional query dictionary (e.g., {"context.active": True})
            **kwargs: Additional filters as keyword arguments (e.g., active=True)

        Returns:
            Number of matching records

        Examples:
            # Count all objects
            total = await User.count()

            # Count filtered objects using query dict
            active = await User.count({"context.active": True})

            # Count filtered objects using keyword arguments
            active = await User.count(active=True)
        """
        from ..context import get_default_context

        context = get_default_context()
        collection, final_query = await cls._build_database_query(
            context, query, kwargs
        )
        return await context.database.count(collection, final_query)

    @classmethod
    def _collect_class_names(cls: Type["Object"]) -> Set[str]:
        """Collect class names for this class and all imported subclasses.

        This method uses Python's __subclasses__() to find all imported
        subclasses. Dynamically loaded classes are found once they're imported.

        Returns:
            Set of class names including the class itself and all imported subclasses
        """
        names: Set[str] = {cls._entity_name()}

        # Add all imported subclasses recursively
        for subclass in cls.__subclasses__():
            names.update(subclass._collect_class_names())

        return names

    @classmethod
    async def _build_database_query(
        cls: Type["Object"],
        context: GraphContext,
        query: Optional[Dict[str, Any]],
        kwargs: Dict[str, Any],
    ) -> tuple[str, Dict[str, Any]]:
        """Build the database collection name and query dict.

        Uses __subclasses__() to find all imported subclasses, ensuring queries
        include the base class and all its imported subclasses.

        If an explicit 'entity' filter is provided in the query, it takes precedence
        over the auto-collected class names. This allows querying for specific
        entity types that may be dynamically loaded.

        Args:
            context: Graph context
            query: Query filters
            kwargs: Additional query parameters

        Returns:
            Tuple of (collection_name, query_dict)
        """
        type_code = context._get_entity_type_code(cls)
        collection = context._get_collection_name(type_code)

        combined_filters: Dict[str, Any] = {}
        if query:
            combined_filters.update(query)
        if kwargs:
            combined_filters.update(kwargs)

        # Check if an explicit entity filter was provided
        explicit_entity = combined_filters.get("entity")

        if explicit_entity:
            # Use explicit entity filter - useful for finding specific subclass types
            # that may be dynamically loaded
            class_name_filter: Dict[str, Any] = {"entity": explicit_entity}
        else:
            # Use standard class name collection (imported subclasses only)
            # This leverages __subclasses__() to find all imported subclasses
            # Dynamically loaded classes will be found once they're imported
            class_names = sorted(cls._collect_class_names())
            class_name_filter = {"$or": [{"entity": name} for name in class_names]}

        top_level_fields = {"id", *cls._get_top_level_fields()}
        db_query: Dict[str, Any] = {}

        for key, value in combined_filters.items():
            if key == "entity":
                # Skip entity - already handled in class_name_filter
                continue
            if (
                key.startswith("$")
                or (key in top_level_fields)
                or key.startswith("context.")
            ):
                # $operators, declared top-level fields, and context.* keys map as-is;
                # other field names become context.<name> in storage.
                db_query[key] = value
            else:
                db_query[f"context.{key}"] = value

        final_query = (
            {"$and": [class_name_filter, db_query]} if db_query else class_name_filter
        )
        return collection, final_query

    @classmethod
    def get_indexes(cls: Type["Object"]) -> List[Dict[str, Any]]:
        """Get all index definitions for this class.

        Collects both single-field indexes (from field annotations) and compound indexes
        (from class decorators). Field names are automatically mapped to context.field_name
        for database queries.

        Returns:
            List of index definitions, each containing:
            - For single-field: {"field": "context.field_name", "unique": bool, "direction": int}
            - For compound: {"fields": [("context.field_name", direction), ...], "unique": bool, "name": str}
            - For full-text: {"fields": [...], "fulltext": True, "name": str}
            Annotation-declared definitions carry ``"per_class": True`` (plus
            any ``entity_leading`` / ``partial_by_entity`` option) so
            ``GraphContext.ensure_indexes`` can scope them to the class's
            entity on Postgres.
        """
        indexes: List[Dict[str, Any]] = []
        scope_options = ("entity_leading", "partial_by_entity")

        # Get single-field indexes from field annotations
        indexed_fields = get_indexed_fields(cls)
        for field_name, index_config in indexed_fields.items():
            # Map field name to context.field_name for database
            db_field = f"context.{field_name}"
            single_entry: Dict[str, Any] = {
                "field": db_field,
                "unique": index_config.get("unique", False),
                "direction": index_config.get("direction", 1),
                "per_class": True,
            }
            if "partial_filter_expression" in index_config:
                single_entry["partialFilterExpression"] = index_config[
                    "partial_filter_expression"
                ]
            for option in scope_options:
                if option in index_config:
                    single_entry[option] = index_config[option]
            indexes.append(single_entry)

        # Get compound indexes from class decorators
        compound_indexes = get_compound_indexes(cls)
        for comp_index in compound_indexes:
            # Identity/discriminator live at the record root, not in context.
            mapped_fields = [
                (
                    (
                        field_name
                        if field_name in {"id", "entity"}
                        else f"context.{field_name}"
                    ),
                    direction,
                )
                for field_name, direction in comp_index["fields"]
            ]
            entry: Dict[str, Any] = {
                "fields": mapped_fields,
                "unique": comp_index.get("unique", False),
                "sparse": comp_index.get("sparse", False),
                "name": comp_index.get("name"),
                "per_class": True,
            }
            if "partialFilterExpression" in comp_index:
                entry["partialFilterExpression"] = comp_index["partialFilterExpression"]
            for option in scope_options:
                if option in comp_index:
                    entry[option] = comp_index[option]
            indexes.append(entry)

        # Full-text indexes: every ``attribute(fulltext=True)`` field in
        # declaration order, plus each ``@fulltext_index([...])``.
        fulltext_sets = []
        fulltext_fields = get_fulltext_fields(cls)
        if fulltext_fields:
            fulltext_sets.append(
                {"fields": fulltext_fields, "name": f"fts_{'_'.join(fulltext_fields)}"}
            )
        fulltext_sets.extend(get_fulltext_indexes(cls))
        for ft in fulltext_sets:
            indexes.append(
                {
                    "fields": [(f"context.{f}", 1) for f in ft["fields"]],
                    "fulltext": True,
                    "per_class": True,
                    "name": ft["name"],
                }
            )

        return indexes

    @classmethod
    async def all(cls: Type["Object"]) -> List["Object"]:
        """Retrieve all objects of this type.

        Returns:
            List of all objects of this type
        """
        return await cls.find()

    def __bool__(self: "Object") -> bool:
        """Check if object has meaningful data.

        Returns:
            True if object has meaningful fields (not just id and type_code)
        """
        # Check if object has meaningful fields (not just id and type_code)
        meaningful_fields = set(self.__class__.model_fields.keys()) - {
            "id",
            "type_code",
        }
        return any(
            hasattr(self, field) and getattr(self, field) not in (None, "", 0, [], {})
            for field in meaningful_fields
        )

    def __str__(self: "Object") -> str:
        """String representation of the object.

        Returns:
            String representation
        """
        return f"{self.__class__.__name__}(id={self.id})"

    def __repr__(self: "Object") -> str:
        """Representation of the object.

        Returns:
            Representation string
        """
        return f"{self.__class__.__name__}(id={self.id})"
