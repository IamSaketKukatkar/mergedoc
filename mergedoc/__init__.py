"""mergedoc: CRDTs for collaborative editing, written from scratch."""

from .codec import DecodeError
from .doc import Doc, UpdateError
from .types import Array, Counter, Map, ORSet, Text

__version__ = "0.1.0"

__all__ = [
    "Array",
    "Counter",
    "DecodeError",
    "Doc",
    "Map",
    "ORSet",
    "Text",
    "UpdateError",
    "__version__",
]
