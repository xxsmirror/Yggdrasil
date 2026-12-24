"""Domain exceptions for Yggdrasil contracts.

All Yggdralis domain errors derive from :class:`YggdrasilError` so callers can
catch the family explicitly without relying on string matching.
"""

from __future__ import annotations


class YggdrasilError(Exception):
    """Base class for all Yggdrasil domain errors."""


class ContractViolationError(YggdrasilError):
    """Raised when a data contract or protocol invariant is violated."""


class CapabilityNotDeclaredError(ContractViolationError):
    """Raised when a plugin accesses a capability not declared in its manifest."""


class InvalidStateTransitionError(ContractViolationError):
    """Raised when a task state transition is not allowed."""


class LeaseOwnershipError(ContractViolationError):
    """Raised when a worker acts on a lease it does not own."""


class SitePluginError(YggdrasilError):
    """Raised when a site plugin fails to load or execute."""
