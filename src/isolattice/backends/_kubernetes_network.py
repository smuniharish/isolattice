"""Owned Kubernetes NetworkPolicy objects and their per-Pod enforcement probe.

A NetworkPolicy object is only a request: enforcement depends on the cluster's
network plug-in and can start after the Pod does. Isolattice therefore gates the
workload behind an init container in the same network namespace. The probe
first observes the canary endpoint (the Kubernetes API service) as reachable,
the backend then creates the owned policy, and the probe must observe the canary
as denied several consecutive times before the workload container can start.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..errors import SandboxCapabilityError

if TYPE_CHECKING:
    from collections.abc import Mapping

    from ..models import EgressRule, NetworkAccess

PROBE_CONTAINER = "network-probe"
REACHABLE = "ISOLATTICE_NETWORK_REACHABLE"
ENFORCED = "ISOLATTICE_NETWORK_ENFORCED"
PROBE_FAILURE_EXIT = 125
_DENIALS = 3
_ATTEMPT_SECONDS = 2


@dataclass(frozen=True, slots=True)
class NetworkPlan:
    """The network restriction one session enforces through owned policies."""

    access: NetworkAccess
    rules: tuple[EgressRule, ...]
    probe_image: str
    attempts: int

    def probe_command(self) -> list[str]:
        """Return a bounded POSIX ``sh`` probe that needs ``nc`` in the image."""
        reach = (
            f'nc -w {_ATTEMPT_SECONDS} "$KUBERNETES_SERVICE_HOST" "$KUBERNETES_SERVICE_PORT" '
            "</dev/null >/dev/null 2>&1"
        )
        fail = f"exit {PROBE_FAILURE_EXIT}"
        script = "\n".join(
            (
                f'[ -n "$KUBERNETES_SERVICE_HOST" ] && [ -n "$KUBERNETES_SERVICE_PORT" ] || {fail}',
                "command -v nc >/dev/null 2>&1 || " + fail,
                "tries=0",
                f"until {reach}; do",
                f' tries=$((tries+1)); [ "$tries" -lt {self.attempts} ] || {fail}; sleep 1',
                "done",
                f"echo {REACHABLE}",
                "denied=0; tries=0",
                f'while [ "$denied" -lt {_DENIALS} ]; do',
                f' tries=$((tries+1)); [ "$tries" -le {self.attempts} ] || {fail}',
                f" if {reach}; then denied=0; sleep 1; else denied=$((denied+1)); fi",
                "done",
                f"echo {ENFORCED}",
            )
        )
        return ["/bin/sh", "-c", script]

    def probe_container(self, user: int) -> dict[str, object]:
        return {
            "name": PROBE_CONTAINER,
            "image": self.probe_image,
            "imagePullPolicy": "Never",
            "command": self.probe_command(),
            "securityContext": {
                "allowPrivilegeEscalation": False,
                "privileged": False,
                "readOnlyRootFilesystem": True,
                "capabilities": {"drop": ["ALL"]},
                "runAsUser": user,
                "runAsGroup": user,
                "runAsNonRoot": True,
            },
        }

    def policy_spec(self, selector: Mapping[str, str]) -> dict[str, object]:
        egress: list[object] = []
        for rule in self.rules:
            ports: list[object] = (
                [{"protocol": rule.protocol.value, "port": port} for port in rule.ports]
                if rule.ports
                else [{"protocol": rule.protocol.value}]
            )
            egress.append({"to": [{"ipBlock": {"cidr": rule.cidr}}], "ports": ports})
        return {
            "podSelector": {"matchLabels": dict(selector)},
            "policyTypes": ["Ingress", "Egress"],
            "egress": egress,
        }

    def policy(
        self,
        *,
        name: str,
        namespace: str,
        labels: Mapping[str, str],
        selector: Mapping[str, str],
        owner_uid: str,
        owner_kind: str = "Pod",
        owner_api_version: str = "v1",
    ) -> dict[str, object]:
        return {
            "apiVersion": "networking.k8s.io/v1",
            "kind": "NetworkPolicy",
            "metadata": {
                "name": name,
                "namespace": namespace,
                "labels": dict(labels),
                # Garbage collection removes the policy with its owning Pod or Job,
                # so the policy never outlives the boundary it restricts.
                "ownerReferences": [
                    {
                        "apiVersion": owner_api_version,
                        "kind": owner_kind,
                        "name": name,
                        "uid": owner_uid,
                    }
                ],
            },
            "spec": self.policy_spec(selector),
        }

    def validate_policy(self, policy: Mapping[str, object], selector: Mapping[str, str]) -> None:
        """Reject an admitted policy that differs from the requested restriction."""
        spec = policy.get("spec")
        if not isinstance(spec, dict):
            raise SandboxCapabilityError("Kubernetes returned a NetworkPolicy without a spec")
        expected = self.policy_spec(selector)
        if (
            spec.get("podSelector") != expected["podSelector"]
            or spec.get("policyTypes") != expected["policyTypes"]
            or (spec.get("ingress") or []) != []
            or (spec.get("egress") or []) != expected["egress"]
        ):
            raise SandboxCapabilityError("Kubernetes changed the owned NetworkPolicy")

    def validate_probe(self, container: Mapping[str, object], user: int) -> None:
        expected = self.probe_container(user)
        if (
            {key: container.get(key) for key in expected} != expected
            or any(
                container.get(key) not in (None, [])
                for key in ("args", "env", "envFrom", "volumeMounts", "volumeDevices")
            )
            or any(
                container.get(key) is not None
                for key in ("restartPolicy", "lifecycle", "startupProbe")
            )
        ):
            raise SandboxCapabilityError("Kubernetes changed the network probe container")


def selector_matches(selector: object, labels: Mapping[str, str]) -> bool:
    """Evaluate a ``LabelSelector``; anything not understood is treated as a match."""
    if not isinstance(selector, dict):
        return True
    match_labels = selector.get("matchLabels") or {}
    expressions = selector.get("matchExpressions") or []
    if not isinstance(match_labels, dict) or not isinstance(expressions, list):
        return True
    if any(labels.get(key) != value for key, value in match_labels.items()):
        return False
    for expression in expressions:
        if not isinstance(expression, dict):
            return True
        key = expression.get("key")
        operator = expression.get("operator")
        values = expression.get("values") or []
        if not isinstance(key, str) or not isinstance(values, list):
            return True
        present = key in labels
        if operator == "In":
            satisfied = present and labels[key] in values
        elif operator == "NotIn":
            satisfied = not present or labels[key] not in values
        elif operator == "Exists":
            satisfied = present
        elif operator == "DoesNotExist":
            satisfied = not present
        else:
            return True
        if not satisfied:
            return False
    return True
