"""Small, read-only project tools. Importing does not configure any remote service."""

from .evidence import verify_evidence

__all__ = ["verify_evidence"]
