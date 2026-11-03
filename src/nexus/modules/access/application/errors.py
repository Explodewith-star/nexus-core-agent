"""Access use-case errors."""

from __future__ import annotations

from nexus.shared.domain.errors import DomainError


class AccessStoreUnavailableError(DomainError):
    """Access-control storage is unavailable; retry without sending a reply."""

    code = "access_store_unavailable"
    http_status = 503
    retryable = True


class AccessDeniedError(DomainError):
    """The actor does not hold the required capability."""

    code = "access_denied"
    http_status = 403


class AccessPolicyNotReadyError(DomainError):
    """The channel policy has not been initialized."""

    code = "access_policy_not_ready"
    http_status = 503
    retryable = True
