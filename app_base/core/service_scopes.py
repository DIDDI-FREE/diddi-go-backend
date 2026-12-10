"""Canonical service-to-service permissions owned by DiddiGo."""

from __future__ import annotations

DIDDIGO_AUDIENCE = "diddigo"

DRIVERS_READ = "diddigo:drivers:read"
DRIVERS_WRITE = "diddigo:drivers:write"
KYC_READ = "diddigo:kyc:read"
KYC_DECIDE = "diddigo:kyc:decide"
RIDES_READ = "diddigo:rides:read"
RIDES_CANCEL = "diddigo:rides:cancel"
WALLETS_READ = "diddigo:wallets:read"
PAYMENTS_READ = "diddigo:payments:read"
PAYMENTS_RECONCILE = "diddigo:payments:reconcile"
PARTNERS_READ = "diddigo:partners:read"
PARTNERS_WRITE = "diddigo:partners:write"
OPERATIONS_READ = "diddigo:operations:read"
RIDE_SUMMARY_READ = "diddigo:ride-summary:read"
COMMS_TASK_READ = "diddigo:comms-task:read"
SUPPORT_CONTEXT_READ = "diddigo:support-context:read"
SCORES_READ = "diddigo:scores:read"
DISPATCH_READ = "diddigo:dispatch:read"
DISPATCH_WRITE = "diddigo:dispatch:write"
PRICING_READ = "diddigo:pricing:read"
PRICING_WRITE = "diddigo:pricing:write"
FISSA_READ = "diddigo:fissa:read"

KNOWN_SCOPES = frozenset(
    {
        DRIVERS_READ,
        DRIVERS_WRITE,
        KYC_READ,
        KYC_DECIDE,
        RIDES_READ,
        RIDES_CANCEL,
        WALLETS_READ,
        PAYMENTS_READ,
        PAYMENTS_RECONCILE,
        PARTNERS_READ,
        PARTNERS_WRITE,
        OPERATIONS_READ,
        RIDE_SUMMARY_READ,
        COMMS_TASK_READ,
        SUPPORT_CONTEXT_READ,
        SCORES_READ,
        DISPATCH_READ,
        DISPATCH_WRITE,
        PRICING_READ,
        PRICING_WRITE,
        FISSA_READ,
    }
)

# Remove after all Pilotage clients have migrated to the namespaced scope.
LEGACY_SCOPE_ALIASES = {"ride-summary:read": RIDE_SUMMARY_READ}


def canonicalize_scopes(scopes: set[str]) -> set[str]:
    return {LEGACY_SCOPE_ALIASES.get(scope, scope) for scope in scopes}
