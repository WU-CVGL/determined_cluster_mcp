"""Render the same Determined resources for planning, admission and submission."""

from __future__ import annotations

import copy
import math
import re
from typing import Any, Mapping

from .gpu_groups import normalize_gpu_groups
from .models import ValidationError
from .profile import ComputeProfile

# These properties have request-level aliases and participate in capacity checks.
_SCHEDULING = {
    "resource_pool": "pool",
    "slots": "slots",
    "slots_per_trial": "slots",
    "gpu_groups": "gpu_groups",
    "prefer_gpu_topology": "prefer_gpu_topology",
}
_EXTRA = {
    "devices",
    "priority",
    "weight",
    "max_slots",
    "native_parallel",
    "is_single_node",
    "shm_size",
}


def _devices(value: Any, profile: ComputeProfile, field: str) -> list[dict[str, str]]:
    if not isinstance(value, list):
        raise ValidationError(f"{field} must be a list")
    result = []
    destinations = set()
    for index, item in enumerate(value):
        key = f"{field}[{index}]"
        if isinstance(item, str):
            if item not in profile.read_only_devices:
                raise ValidationError(f"{key} must name a configured read_only_devices path")
            item = {"host_path": item, "container_path": item, "mode": "r"}
        if not isinstance(item, Mapping) or set(item) - {"host_path", "container_path", "mode"}:
            raise ValidationError(f"{key} must be a path or a host_path/container_path/mode object")
        device = dict(item)
        host = device.get("host_path")
        target = device.get("container_path")
        if host in profile.read_only_devices or target in profile.read_only_devices:
            if host != target or device.get("mode", "r") != "r":
                raise ValidationError(f"{key} requires the same path and read-only mode 'r'")
            device["mode"] = "r"
        else:
            profile.validate_host_path(host, f"{key}.host_path")
            target = profile.validate_container_path(target, f"{key}.container_path")
            mode = device.get("mode", "mrw")
            if (
                not isinstance(mode, str)
                or not re.fullmatch(r"[rwm]{1,3}", mode)
                or len(set(mode)) != len(mode)
            ):
                raise ValidationError(f"{key}.mode must contain distinct r, w or m permissions")
        if target in destinations:
            raise ValidationError(f"{key}.container_path duplicates {target}")
        destinations.add(target)
        result.append(device)
    return result


def _validate_options(raw: Mapping[str, Any]) -> None:
    """Reject malformed request values offline. Cluster-specific limits belong to the master."""
    for key in ("is_single_node", "native_parallel"):
        if key in raw and not isinstance(raw[key], bool):
            raise ValidationError(f"resources.{key} must be a boolean")
    for key in ("priority", "max_slots"):
        if key in raw and type(raw[key]) is not int:
            raise ValidationError(f"resources.{key} must be an integer")
    if "weight" in raw:
        weight = raw["weight"]
        if type(weight) not in (int, float) or (
            isinstance(weight, float) and not math.isfinite(weight)
        ):
            raise ValidationError("resources.weight must be a finite number")
    if "shm_size" in raw:
        size = raw["shm_size"]
        if not ((type(size) is int and size >= 0) or (isinstance(size, str) and size.strip())):
            raise ValidationError(
                "resources.shm_size must be a size string or a non-negative integer"
            )


def render_resources(
    request: Mapping[str, Any], kind: str, profile: ComputeProfile
) -> tuple[dict[str, Any], bool]:
    """Return the native config and whether a topology preference was ignored."""
    raw = request.get("resources", {})
    if not isinstance(raw, Mapping):
        raise ValidationError("resources must be an object")
    unknown = set(raw) - _SCHEDULING.keys() - _EXTRA
    if unknown:
        raise ValidationError(f"resources has unknown fields: {sorted(unknown)}")
    _validate_options(raw)
    slot_key = "slots_per_trial" if kind == "experiment" else "slots"
    if "slots_per_trial" in raw and kind != "experiment":
        raise ValidationError("resources.slots_per_trial requires experiment kind")

    # Preserve experiment_config's existing defaults and pass-through fields.
    experiment = request.get("experiment_config") or {}
    if any(str(k).casefold() == "resources" and k != "resources" for k in experiment):
        raise ValidationError("use experiment_config.resources")
    legacy = experiment.get("resources", {})
    if not isinstance(legacy, Mapping):
        raise ValidationError("experiment_config.resources must be an object")
    for key in ("prefer_gpu_topology", "gpu_groups"):
        if key in legacy:
            raise ValidationError(f"set {key} at the top level")
    for key in legacy:
        if str(key).casefold() in {*_SCHEDULING, "devices"} and key != str(key).casefold():
            raise ValidationError(f"use experiment_config.resources.{key.casefold()}")
    overlap = set(raw) & set(legacy)
    if {"slots", "slots_per_trial"} & set(raw) and {"slots", "slots_per_trial"} & set(legacy):
        overlap.add("slots")
    if overlap:
        raise ValidationError(
            f"duplicate fields in resources and experiment_config.resources: {sorted(overlap)}"
        )

    scheduling = {name: request[name] for name in _SCHEDULING.values() if name in request}
    resources = copy.deepcopy(dict(legacy))
    for key, value in raw.items():
        if key in _SCHEDULING:
            name = _SCHEDULING[key]
            if name in scheduling:
                raise ValidationError(f"resources.{key} duplicates {name}")
            scheduling[name] = value
        else:
            resources[key] = copy.deepcopy(value)

    slots = scheduling.get("slots", profile.default_slots)
    if isinstance(slots, bool) or not isinstance(slots, int) or slots < 0:
        raise ValidationError("slots must be a non-negative integer")
    pool = scheduling.get("pool", profile.default_pool)
    if not isinstance(pool, str) or not pool:
        raise ValidationError("pool must be a non-empty string")
    resources.update({slot_key: slots, "resource_pool": pool})
    preference = scheduling.get("prefer_gpu_topology")
    if preference is not None and preference is not False and preference not in ("soft", "strong"):
        raise ValidationError('prefer_gpu_topology must be "soft", "strong", false, or null')
    if preference and slots >= 2:
        resources["prefer_gpu_topology"] = preference
    try:
        groups = normalize_gpu_groups(scheduling.get("gpu_groups"), slots)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    if groups is not None:
        resources["gpu_groups"] = groups

    if resources.get("devices") is not None:
        source = "resources" if "devices" in raw else "experiment_config.resources"
        resources["devices"] = _devices(resources["devices"], profile, f"{source}.devices")
    return resources, bool(preference and slots < 2)
