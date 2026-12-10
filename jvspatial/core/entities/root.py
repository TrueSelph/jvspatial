"""Root node class for jvspatial graph."""

import asyncio
import threading
import weakref
from typing import Any, ClassVar, Optional, Type

from typing_extensions import override

from .node import Node


class Root(Node):
    """Singleton root node for the graph.

    Attributes:
        id: Fixed ID for the root node (protected)
    """

    id: str = "n.Root.root"
    _locks: ClassVar[weakref.WeakKeyDictionary] = weakref.WeakKeyDictionary()
    _locks_guard: ClassVar[threading.Lock] = threading.Lock()

    @classmethod
    def _loop_lock(cls) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        with cls._locks_guard:
            lock = cls._locks.get(loop)
            if lock is None:
                lock = asyncio.Lock()
                cls._locks[loop] = lock
            return lock

    def __init__(self, **kwargs: Any) -> None:
        """Initialize Root with fixed ID.

        Args:
            **kwargs: Node attributes (id will be overridden)
        """
        # Always use the fixed ID for Root, ignore any passed ID
        kwargs["id"] = "n.Root.root"
        super().__init__(**kwargs)

    @override
    @classmethod
    async def get(cls: Type["Root"], id: Optional[str] = None) -> "Root":  # type: ignore[override]
        """Retrieve the root node, creating it if it doesn't exist.

        Returns:
            Root instance
        """
        from ..context import get_default_context

        context = get_default_context()
        root_id = "n.Root.root"
        stored = await context.database.get("node", root_id)
        if stored is None:
            candidate = cls()
            candidate._graph_context = context
            insert = getattr(context.database, "insert_if_absent", None)
            if insert is not None:
                await context.ensure_indexes(cls)
                collection, record = await context._prepare_save(candidate)
                try:
                    outcome = await insert(collection, record)
                except NotImplementedError:
                    # Custom adapters predating conditional inserts retain their
                    # single-process creation path.
                    pass
                else:
                    if outcome.created:
                        await context._add_to_cache(root_id, candidate, outcome.record)
                        return candidate
                    stored = outcome.record
            if stored is None:
                async with cls._loop_lock():
                    stored = await context.database.get("node", root_id)
                    if stored is None:
                        return await candidate.save()

        fields = stored.get("context")
        root = cls(**fields) if isinstance(fields, dict) else cls()
        root._graph_context = context
        return root

    @override
    @classmethod
    async def create(cls: Type["Root"], **kwargs: Any) -> "Root":
        """Create root node - delegates to get() to ensure singleton.

        This method ensures Root nodes always use the fixed ID 'n.Root.root'
        and prevents duplicate root nodes from being created.

        Args:
            **kwargs: Ignored - Root always uses fixed ID

        Returns:
            Root instance (singleton)
        """
        # Ignore any ID passed in kwargs - Root must always use fixed ID
        kwargs.pop("id", None)
        return await cls.get()

    @override
    async def save(self: "Root") -> "Root":
        """Save root node, ensuring ID is never changed.

        Returns:
            Saved Root instance
        """
        # Ensure ID is always the fixed value
        if self.id != "n.Root.root":
            self.id = "n.Root.root"
        return await super().save()
