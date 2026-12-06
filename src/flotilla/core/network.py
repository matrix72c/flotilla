"""Compile a plan's service topology and each unit's egress for a phase."""

from __future__ import annotations

from flotilla.models.plan import TrialPlan
from flotilla.platform.base import ExternalPolicy, LinkNetwork, Topology

NONE = ExternalPolicy(mode="none")


def topology(plan: TrialPlan) -> Topology:
    """The plan's Compose networks and `extra_hosts`, as `connect` takes them; empty networks are left out."""
    return Topology(
        networks={
            name: LinkNetwork(members=net.members, names=net.names)
            for name, net in plan.networks.items()
            if net.members
        },
        extra_hosts={name: unit.extra_hosts for name, unit in plan.units.items() if unit.extra_hosts},
    )


def egress(plan: TrialPlan, unit: str, phase: ExternalPolicy) -> ExternalPolicy:
    """A unit's egress under the phase policy `phase`: `phase` for units in `external_units`, `none` for the rest
    (internal-only networks, `network_mode: none`).

    `external_units` comes from the manifest; re-check against networks here so translation cannot let out a
    unit that is only on internal networks.
    """
    if unit not in plan.external_units:
        return NONE
    if not any(unit in net.members and not net.internal for net in plan.networks.values()):
        raise ValueError(f"{unit} is in external_units but not on any non-internal network")
    return phase
