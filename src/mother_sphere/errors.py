"""Fault types with stable codes (the switchboard's alarm vocabulary)."""
from __future__ import annotations


class SphereError(Exception):
    """A switchboard fault with a stable machine-readable code."""

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


def error_payload(err: Exception) -> dict:
    """Convert any exception to the standard API error payload (SphereError keeps its code)."""
    if isinstance(err, SphereError):
        return {"ok": False, "error": err.code, "detail": err.detail}
    return {"ok": False, "error": "internal", "detail": str(err)}
