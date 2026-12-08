from . import amc, fixture, live  # noqa: F401  (registers adapters)
from .base import REGISTRY, ChainAdapter, get_adapter

__all__ = ["REGISTRY", "ChainAdapter", "get_adapter"]
