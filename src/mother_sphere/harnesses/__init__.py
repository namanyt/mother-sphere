"""Harness adapters: the switchboard is agent-agnostic; each runtime plugs in here."""
from .base import HarnessAdapter, resolve_in_catalog
from .bridge import BRIDGE_TTL_S, BridgeAdapter, BridgeHub, BridgeLine, make_outcome, normalize_bridge_models
from .opencode import OpenCodeAdapter, extract_reply, normalize_models, parse_model_ref

__all__ = [
    "HarnessAdapter", "resolve_in_catalog",
    "OpenCodeAdapter", "extract_reply", "normalize_models", "parse_model_ref",
    "BridgeAdapter", "BridgeHub", "BridgeLine", "BRIDGE_TTL_S", "make_outcome", "normalize_bridge_models",
]
