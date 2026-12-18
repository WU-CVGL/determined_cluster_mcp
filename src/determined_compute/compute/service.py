"""Transport-independent planning and stateless control of Determined tasks."""

from __future__ import annotations

import contextlib
import copy
import math
import posixpath
import re
import shlex
import threading
import time
import unicodedata
import uuid
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from determined_compute.core.api_client import DeterminedAPIClient

from .gpu_groups import describe_gpu_groups, normalize_gpu_groups
from .models import (
    APIError,
    ConflictError,
    NotFoundError,
    SubmissionUncertainError,
    ValidationError,
)
from .profile import ComputeProfile


_REQUEST_FIELDS = {
    "kind",
    "name",
    "description",
    "allow_queue",
    "interactive",
    "overnight",
    "command",
    "workdir",
    "output_dir",
    "slots",
    "pool",
    "prefer_gpu_topology",
    "gpu_groups",
    "image",
    "code_revision",
    "experiment_config",
    "parent",
    "inherit_context",
    "pausable",
    "preemption_timeout",
    "sharing",
}
# Request fields that only a generic task accepts.
_GENERIC_FIELDS = ("parent", "inherit_context", "pausable", "preemption_timeout")
_SHARING_FIELDS = ("title", "logs", "config", "resources")
_TASK_KINDS = {"command", "shell", "experiment", "generic"}
# The fork's prefer_gpu_topology values that take effect; false and null are off.
_GPU_TOPOLOGY_PREFERENCES = ("soft", "strong")
_NAME_MAX_LENGTH = 128
_DESCRIPTION_MAX_LENGTH = 2048
_SUBMISSION_MARKER_VARIABLE = "COMPUTE_SUBMISSION_MARKER"
# Searches by submission marker after a launch whose answer was lost, and the wait between them.
_LOOKUP_ATTEMPTS = 3
_LOOKUP_SPACING_SECONDS = 5.0
_LOOKUP_PAGE_SIZE = 10
# The time all searches may take together, and the cap on each of their requests.
_LOOKUP_BUDGET_SECONDS = 15.0
_LOOKUP_REQUEST_TIMEOUT_SECONDS = 5.0


def _clock() -> float:
    return time.monotonic()


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


class _LookupOutOfTime(Exception):
    """The search for a submission marker used up its time budget."""


# Units of the fixed metric names served by the task resources API.
_USAGE_METRICS = {
    "allocation_active": "count",
    "cpu_cores": "cores",
    "memory_working_set_bytes": "bytes",
    "memory_rss_bytes": "bytes",
    "gpu_utilization_percent": "percent",
    "gpu_memory_used_bytes": "bytes",
    "gpu_power_watts": "watts",
    "gpu_temperature_celsius": "celsius",
}
# Server limits: at most seven days, a 15-second step, and 1,440 points per series.
_USAGE_MIN_WINDOW_SECONDS = 60
_USAGE_MAX_WINDOW_SECONDS = 7 * 24 * 60 * 60
_USAGE_MIN_STEP_SECONDS = 15
_USAGE_MAX_POINTS = 1440
_USAGE_MAX_RETURNED_SAMPLES = 2880
# Context lookups are bounded: allocation details for the newest allocations, and a
# fixed number of trial summary metrics.
_USAGE_MAX_ALLOCATION_DETAILS = 8
_USAGE_MAX_SUMMARY_METRICS = 100
# compute_status reads one page of the task's pool queue and never pages further.
_QUEUE_LIMIT = 1000
_USAGE_SUMMARY_STATISTICS = ("count", "sum", "min", "max", "last", "mean")
# A GPU utilization sample below this percentage counts as idle.
_GPU_IDLE_PERCENT = 10
# A master whose observability.task_mapping_delay is nonzero (the fork's default, also when
# the key is absent; only 0s turns it off) attributes measurements to a task only after the
# allocation has run that long. The MCP cannot read the setting, so it assumes the default.
_USAGE_MAPPING_DELAY_SECONDS = 300
_USAGE_MAPPING_DELAY = (
    "If the cluster's task-mapping delay is nonzero (5 minutes by default in the Determined "
    "fork), measurements from the first minutes of each allocation, counted from its start "
    "including image pull, are not attributed to the task and are never backfilled, so an "
    "allocation that ended sooner has none; a wider window or an allocation_id can still "
    "return an earlier allocation's data."
)
_USAGE_ADVISORY = (
    "Values are point samples taken every step seconds, so min, max, and mean describe "
    "those samples rather than every moment of the window. A missing value means no "
    "measurement, not zero use. GPU metrics describe each whole assigned device and may "
    "include other processes. allocation_active above zero means the allocation was running. "
    f"idle_fraction is the share of GPU utilization samples below {_GPU_IDLE_PERCENT}%, and "
    "p50 and p95 are nearest-rank percentiles of the available samples. "
    "Coverage depends on the cluster's monitoring retention."
)
_TIMESTAMP = re.compile(
    r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?(Z|[+-]\d{2}:\d{2})?"
)


def _normalized_key(key: Any) -> str:
    return "".join(character for character in str(key).lower() if character.isalnum())


def _required_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValidationError(f"{field} must be a non-empty string")
    return value


def _display_name(value: Any, field: str = "name") -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{field} must be a string")
    result = value.strip()
    if not result:
        raise ValidationError(f"{field} must not be empty")
    if len(result) > _NAME_MAX_LENGTH:
        raise ValidationError(f"{field} must be at most {_NAME_MAX_LENGTH} characters")
    if any(
        unicodedata.category(character).startswith("C")
        or unicodedata.category(character) in {"Zl", "Zp"}
        for character in result
    ):
        raise ValidationError(f"{field} must not contain control characters")
    return result


def _display_description(value: Any, field: str = "description") -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValidationError(f"{field} must be a string or null")
    result = value.strip()
    if not result:
        return None
    if len(result) > _DESCRIPTION_MAX_LENGTH:
        raise ValidationError(
            f"{field} must be at most {_DESCRIPTION_MAX_LENGTH} characters"
        )
    if any(
        unicodedata.category(character).startswith("C")
        and character not in {"\n", "\t"}
        for character in result
    ):
        raise ValidationError(f"{field} contains an unsupported control character")
    return result


def _unix_seconds(value: Optional[str]) -> Optional[int]:
    """Floor an RFC 3339 timestamp to Unix seconds; a missing offset means UTC."""
    if value is None:
        return None
    match = _TIMESTAMP.fullmatch(value)
    try:
        if match is None:
            raise ValueError(value)
        base, offset = match.groups()
        parsed = datetime.fromisoformat(base + ("+00:00" if offset in {None, "Z"} else offset))
    except ValueError as exc:
        raise APIError("Task response contained an invalid timestamp", code="invalid_response") from exc
    return int(parsed.timestamp())


def _finite(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
    )


def _percentile(ordered: Sequence[float], fraction: float) -> Optional[float]:
    """Nearest-rank percentile of already sorted values."""
    if not ordered:
        return None
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def _idle_fraction(values: Sequence[float]) -> Optional[float]:
    if not values:
        return None
    return round(sum(value < _GPU_IDLE_PERCENT for value in values) / len(values), 6)


def _lenient_unix_seconds(value: Optional[str]) -> Optional[int]:
    try:
        return _unix_seconds(value)
    except APIError:
        return None


def _utc_text(value: Optional[str]) -> Optional[str]:
    """Mark an offset-less allocation time, stored by Determined in UTC, as UTC."""
    if value is None:
        return None
    match = _TIMESTAMP.fullmatch(value)
    return value + "Z" if match is not None and match.group(2) is None else value


def _iso_seconds(value: float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


def _remote_state(entity: Any) -> Optional[str]:
    if not isinstance(entity, Mapping):
        return None
    value = entity.get("state") or entity.get("status")
    if value is None:
        return None
    state = str(value)
    return state if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", state) else None


class ComputeService:
    """Plan and launch tasks, and act on Determined tasks owned by the account.

    The service keeps no task records: Determined's own task IDs address every task.
    """

    def __init__(
        self,
        client: Any,
        profile: ComputeProfile,
        inspector: Any = None,
    ) -> None:
        self.client = client
        self.profile = profile
        self.inspector = inspector
        self._user: Optional[Dict[str, str]] = None
        self._user_lock = threading.Lock()

    def plan(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """Validate and normalize a request without contacting Determined."""

        if not isinstance(request, Mapping):
            raise ValidationError("request must be an object")
        unknown = set(request) - _REQUEST_FIELDS
        if unknown:
            raise ValidationError(f"request has unknown fields: {sorted(unknown)}")

        raw_kind = request.get("kind", "auto")
        if raw_kind != "auto" and raw_kind not in _TASK_KINDS:
            raise ValidationError("kind must be auto, command, shell, generic, or experiment")
        interactive = request.get("interactive", False)
        overnight = request.get("overnight", False)
        allow_queue = request.get("allow_queue", False)
        if (
            not isinstance(interactive, bool)
            or not isinstance(overnight, bool)
            or not isinstance(allow_queue, bool)
        ):
            raise ValidationError(
                "interactive, overnight, and allow_queue must be booleans"
            )
        experiment_config = request.get("experiment_config")
        if experiment_config is not None and not isinstance(experiment_config, Mapping):
            raise ValidationError("experiment_config must be an object")

        if raw_kind == "auto":
            if interactive:
                kind = "shell"
            elif overnight or experiment_config is not None:
                kind = "experiment"
            else:
                kind = "command"
        else:
            kind = raw_kind
        if interactive and kind != "shell":
            raise ValidationError("interactive work must use a shell")
        if experiment_config is not None and kind != "experiment":
            raise ValidationError("experiment_config requires experiment kind")
        task_options = self._generic_options(request) if kind == "generic" else None
        if kind != "generic":
            present = [field for field in _GENERIC_FIELDS if field in request]
            if present:
                raise ValidationError(f"{', '.join(present)} require generic kind")

        workdir = self.profile.validate_writable_container_path(
            request.get("workdir"), "workdir"
        )
        output_dir = self.profile.validate_writable_container_path(
            request.get("output_dir"), "output_dir"
        )
        slots = request.get("slots", self.profile.default_slots)
        if isinstance(slots, bool) or not isinstance(slots, int) or slots < 0:
            raise ValidationError("slots must be a non-negative integer")
        pool = request.get("pool", self.profile.default_pool)
        image = request.get("image", self.profile.default_image)
        _required_text(pool, "pool")
        preference = request.get("prefer_gpu_topology")
        if not (
            preference is None
            or preference is False
            or (isinstance(preference, str) and preference in _GPU_TOPOLOGY_PREFERENCES)
        ):
            raise ValidationError(
                'prefer_gpu_topology must be "soft", "strong", false, or null'
            )
        # The fork treats a preference as off below 2 slots, so it is sent only from 2 slots up,
        # and false is never sent.
        topology = preference if isinstance(preference, str) and slots >= 2 else None
        try:
            gpu_groups = normalize_gpu_groups(request.get("gpu_groups"), slots)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        _required_text(image, "image")
        code_revision = request.get("code_revision")
        if code_revision is not None and not isinstance(code_revision, str):
            raise ValidationError("code_revision must be a string or null")
        sharing = self._resolve_sharing(request)
        requested_name = request.get("name")
        requested_description = request.get("description")
        if requested_name is not None:
            name = _display_name(requested_name)
        elif (
            kind == "experiment"
            and experiment_config is not None
            and experiment_config.get("name") is not None
        ):
            name = _display_name(
                experiment_config["name"], "experiment_config.name"
            )
        else:
            name = None
        if requested_description is not None:
            description = _display_description(requested_description)
        elif kind == "experiment" and experiment_config is not None:
            description = _display_description(
                experiment_config.get("description"),
                "experiment_config.description",
            )
        else:
            description = None
        generated_name = name is None
        if generated_name:
            basename = PurePosixPath(workdir).name or "shared-root"
            name = _display_name(f"{kind}: {basename}")

        if kind == "experiment":
            config = self._experiment_config(
                experiment_config,
                name,
                description,
                request.get("command"),
                workdir,
                output_dir,
                slots,
                pool,
                topology,
                gpu_groups,
                image,
                code_revision,
            )
        else:
            config = self._task_config(
                kind,
                request,
                name,
                description,
                workdir,
                output_dir,
                slots,
                pool,
                topology,
                gpu_groups,
                image,
                code_revision,
            )
            if task_options is not None and task_options["preemption_timeout"] is not None:
                config["preemption_timeout"] = task_options["preemption_timeout"]

        advisories: List[Dict[str, Any]] = []
        if generated_name:
            advisories.append(
                {
                    "code": "generated_task_name",
                    "message": (
                        f"Generated task name '{name}'. Supply name and description "
                        "to make task lists easier to scan."
                    ),
                }
            )
        if overnight and kind != "experiment":
            advisories.append(
                {
                    "code": "overnight_experiment_recommended",
                    "message": "Long or overnight work is more robust as an experiment.",
                }
            )
        if task_options is not None and task_options["pausable"]:
            advisories.append(
                {
                    "code": "generic_restart_safety",
                    "message": (
                        "A generic task is never restarted automatically, and resuming a "
                        "paused one runs the command again from the start in a new "
                        "container. Make the command skip completed outputs and resume or "
                        "clean up partial ones."
                    ),
                }
            )
        if isinstance(preference, str) and topology is None:
            advisories.append(
                {
                    "code": "gpu_topology_ignored",
                    "message": (
                        "prefer_gpu_topology affects only tasks with 2 or more slots; it was "
                        "not sent."
                    ),
                }
            )
        elif topology == "strong":
            advisories.append(
                {
                    "code": "gpu_topology_strong",
                    "message": (
                        f"strong takes all {slots} GPUs from one NUMA node of one agent; "
                        "is_single_node has no effect. Without allow_queue it launches only if "
                        "such a node is free now; with allow_queue=true, and when resumed, it "
                        "waits without a time limit. Each experiment trial separately needs "
                        f"{slots} free GPUs on one NUMA node; trials can share a node."
                    ),
                }
            )
        elif topology == "soft":
            advisories.append(
                {
                    "code": "gpu_topology_soft",
                    "message": (
                        "soft does not queue extra to wait for a better GPU topology and never "
                        "guarantees one NUMA node: on the chosen agent it prefers the "
                        "best-connected free GPUs (fewer in error, then P2P/NVLink and NUMA "
                        "locality), and in some pools it prefers an agent "
                        "where one NUMA node holds the task. It has no effect when the task "
                        "spans several agents."
                    ),
                }
            )
        if gpu_groups is not None:
            advisories.append(
                {
                    "code": "gpu_groups",
                    "message": (
                        f"gpu_groups {describe_gpu_groups(gpu_groups)}: needs the "
                        "research-cluster fork 0.42.2 or later. The task runs on one agent and "
                        "starts only when that agent has free GPUs for every group at once. "
                        "Without allow_queue it launches only if one agent has them free now. "
                        "The container gets DET_GPU_GROUPS, JSON mapping each group to its GPU "
                        "UUIDs, which replaces a DET_GPU_GROUPS the task sets itself; start "
                        "each process with CUDA_VISIBLE_DEVICES set to its group's UUIDs."
                    ),
                }
            )
        if kind == "shell" and self.profile.shell_inactivity_seconds is not None:
            advisories.append(
                {
                    "code": "shell_inactivity_policy",
                    "seconds": self.profile.shell_inactivity_seconds,
                    "message": (
                        "The deployment may stop an inactive shell after "
                        f"{self.profile.shell_inactivity_seconds} seconds."
                    ),
                }
            )
        if sharing is not None:
            advisories.append(
                {
                    "code": "job_sharing_after_launch",
                    "message": (
                        "Determined creates the task with cluster and user defaults before "
                        "the sharing update. Public defaults can expose content until the update "
                        "takes effect. Set private new-job defaults to avoid this window."
                    ),
                }
            )
            self._append_title_hides_advisory(advisories, sharing)
        result = {
            "kind": kind,
            "name": name,
            "description": description,
            "allow_queue": allow_queue,
            "config": config,
            "code_revision": code_revision,
            "advisories": advisories,
        }
        # Only generic plans carry this key.
        if task_options is not None:
            result["task_options"] = {
                key: task_options[key] for key in ("parent", "inherit_context", "pausable")
            }
        # Only plans with sharing overrides carry this key.
        if sharing is not None:
            result["sharing"] = dict(sharing)
        return result

    def _resolve_sharing(self, request: Mapping[str, Any]) -> Optional[Dict[str, bool]]:
        """Merge optional request sharing overrides on top of profile defaults."""
        base = self.profile.sharing_defaults() or {}
        if "sharing" not in request:
            return dict(base) if base else None
        raw = request["sharing"]
        if raw is None:
            return None
        if not isinstance(raw, Mapping):
            raise ValidationError("sharing must be an object or null")
        unknown = set(raw) - set(_SHARING_FIELDS)
        if unknown:
            raise ValidationError(f"sharing has unknown fields: {sorted(unknown)}")
        if not raw:
            raise ValidationError(
                "sharing must set at least one of title, logs, config, or resources, or be null"
            )
        merged = dict(base)
        for field in _SHARING_FIELDS:
            if field not in raw:
                continue
            value = raw[field]
            if value is None:
                merged.pop(field, None)
            elif isinstance(value, bool):
                merged[field] = value
            else:
                raise ValidationError(f"sharing.{field} must be a boolean or null")
        if not merged:
            return None
        return {field: merged[field] for field in _SHARING_FIELDS if field in merged}

    @staticmethod
    def _validate_sharing_patch(
        *,
        title: Any = None,
        logs: Any = None,
        config: Any = None,
        resources: Any = None,
    ) -> Dict[str, bool]:
        patch: Dict[str, bool] = {}
        for field, value in (("title", title), ("logs", logs), ("config", config), ("resources", resources)):
            if value is None:
                continue
            if not isinstance(value, bool):
                raise ValidationError(f"{field} must be a boolean or null")
            patch[field] = value
        if not patch:
            raise ValidationError("set at least one of title, logs, config, or resources")
        return patch

    @staticmethod
    def _append_title_hides_advisory(
        advisories: List[Dict[str, Any]], sharing: Mapping[str, Any]
    ) -> None:
        if sharing.get("title") is False and any(
            sharing.get(field) is True for field in ("logs", "config", "resources")
        ):
            if any(item.get("code") == "title_hides_logs_and_config" for item in advisories):
                return
            advisories.append(
                {
                    "code": "title_hides_logs_and_config",
                    "message": (
                        "Because title is hidden (false), Determined also blocks other "
                        "non-admin users from reading logs, config and resource charts even when "
                        "their own sharing flags are true."
                    ),
                }
            )

    @staticmethod
    def _generic_options(request: Mapping[str, Any]) -> Dict[str, Any]:
        parent = request.get("parent")
        if parent is not None:
            if not isinstance(parent, str):
                raise ValidationError("parent must be a generic task ID (a UUID) or null")
            try:
                parent = str(uuid.UUID(parent))
            except ValueError as exc:
                raise ValidationError(
                    "parent must be a generic task ID (a UUID) or null"
                ) from exc
        inherit_context = request.get("inherit_context", False)
        pausable = request.get("pausable", False)
        if not isinstance(inherit_context, bool) or not isinstance(pausable, bool):
            raise ValidationError("inherit_context and pausable must be booleans")
        if inherit_context and parent is None:
            raise ValidationError("inherit_context requires parent")
        timeout = request.get("preemption_timeout")
        if timeout is not None and (
            isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 0
        ):
            raise ValidationError("preemption_timeout must be a non-negative integer of seconds")
        return {
            "parent": parent,
            "inherit_context": inherit_context,
            "pausable": pausable,
            "preemption_timeout": timeout,
        }

    def _base_config(
        self,
        kind: str,
        workdir: str,
        output_dir: str,
        slots: int,
        pool: str,
        topology: Optional[str],
        gpu_groups: Optional[List[Dict[str, Any]]],
        image: str,
        code_revision: Optional[str],
    ) -> Dict[str, Any]:
        variables = [
            f"COMPUTE_WORKDIR={workdir}",
            f"COMPUTE_OUTPUT_DIR={output_dir}",
        ]
        if code_revision is not None:
            variables.append(f"COMPUTE_CODE_REVISION={code_revision}")
        resources: Dict[str, Any] = {
            ("slots_per_trial" if kind == "experiment" else "slots"): slots,
            "resource_pool": pool,
        }
        if topology is not None:
            resources["prefer_gpu_topology"] = topology
        if gpu_groups is not None:
            resources["gpu_groups"] = copy.deepcopy(gpu_groups)
        return {
            "resources": resources,
            "environment": {
                "image": image,
                "environment_variables": variables,
            },
            "bind_mounts": [mount.as_config() for mount in self.profile.mounts],
        }

    def _task_config(
        self,
        kind: str,
        request: Mapping[str, Any],
        name: str,
        description: Optional[str],
        workdir: str,
        output_dir: str,
        slots: int,
        pool: str,
        topology: Optional[str],
        gpu_groups: Optional[List[Dict[str, Any]]],
        image: str,
        code_revision: Optional[str],
    ) -> Dict[str, Any]:
        config = self._base_config(
            kind, workdir, output_dir, slots, pool, topology, gpu_groups, image, code_revision
        )
        if kind == "generic":
            # Generic tasks have native display fields; masters without them are
            # handled when the task is submitted.
            config = {
                "name": name,
                **({"description": description} if description is not None else {}),
                **config,
            }
        else:
            config["description"] = name + (
                ("\n" + description) if description is not None else ""
            )
        command = request.get("command")
        if kind in {"command", "generic"}:
            config["entrypoint"] = [
                "/bin/bash",
                "-lc",
                self._render_entrypoint(command, workdir, output_dir),
            ]
        elif command is not None:
            raise ValidationError(
                "shell kind does not accept command; startup is managed by Determined"
            )
        return config

    def _experiment_config(
        self,
        value: Optional[Mapping[str, Any]],
        name: str,
        description: Optional[str],
        command: Any,
        workdir: str,
        output_dir: str,
        slots: int,
        pool: str,
        topology: Optional[str],
        gpu_groups: Optional[List[Dict[str, Any]]],
        image: str,
        code_revision: Optional[str],
    ) -> Dict[str, Any]:
        config = copy.deepcopy(dict(value or {}))
        checkpoint = config.get("checkpoint_storage")
        if checkpoint is not None:
            if not isinstance(checkpoint, Mapping) or checkpoint.get("type") != "shared_fs":
                raise ValidationError("checkpoint_storage must be a shared_fs configuration on mapped storage")
            if any(_normalized_key(key) in {"checkpointpath", "tensorboardpath"} for key in checkpoint):
                raise ValidationError("checkpoint_storage must use storage_path instead of legacy path aliases")
            checkpoint_root = self.profile.validate_writable_host_path(
                checkpoint.get("host_path"), "experiment_config.checkpoint_storage.host_path"
            )
            if checkpoint.get("storage_path") is not None:
                storage_path = checkpoint["storage_path"]
                if not isinstance(storage_path, str):
                    raise ValidationError("checkpoint_storage.storage_path must be a string")
                resolved_storage = self.profile.validate_writable_host_path(
                    posixpath.join(checkpoint_root, storage_path),
                    "experiment_config.checkpoint_storage.storage_path",
                )
                if resolved_storage != checkpoint_root and not resolved_storage.startswith(checkpoint_root.rstrip("/") + "/"):
                    raise ValidationError("checkpoint_storage.storage_path must remain inside host_path")
            if checkpoint.get("container_path") is not None:
                self.profile.validate_writable_container_path(
                    checkpoint["container_path"], "experiment_config.checkpoint_storage.container_path"
                )
        if "bind_mounts" in config or "bindMounts" in config:
            raise ValidationError("experiment bind mounts come only from the compute profile")
        config["name"] = name
        if description is None:
            config.pop("description", None)
        else:
            config["description"] = description

        resources = config.get("resources", {})
        if not isinstance(resources, Mapping):
            raise ValidationError("experiment_config.resources must be an object")
        if "prefer_gpu_topology" in resources:
            raise ValidationError("set prefer_gpu_topology at the top level")
        if "gpu_groups" in resources:
            raise ValidationError("set gpu_groups at the top level")
        self._validate_devices(resources.get("devices"))
        resources = copy.deepcopy(dict(resources))
        resources.update({"slots_per_trial": slots, "resource_pool": pool})
        if topology is not None:
            resources["prefer_gpu_topology"] = topology
        if gpu_groups is not None:
            resources["gpu_groups"] = copy.deepcopy(gpu_groups)
        config["resources"] = resources

        environment = config.get("environment", {})
        if not isinstance(environment, Mapping):
            raise ValidationError("experiment_config.environment must be an object")
        environment = copy.deepcopy(dict(environment))
        environment["image"] = image
        variables = environment.get("environment_variables", [])
        if not isinstance(variables, list) or not all(isinstance(item, str) for item in variables):
            raise ValidationError("environment.environment_variables must be a list of strings")
        managed_names = {
            "COMPUTE_WORKDIR",
            "COMPUTE_OUTPUT_DIR",
            "COMPUTE_CODE_REVISION",
            _SUBMISSION_MARKER_VARIABLE,
        }
        for item in variables:
            if item.split("=", 1)[0] in managed_names:
                raise ValidationError("compute-managed environment variables cannot be overridden")
        variables = list(variables) + [
            f"COMPUTE_WORKDIR={workdir}",
            f"COMPUTE_OUTPUT_DIR={output_dir}",
        ]
        if code_revision is not None:
            variables.append(f"COMPUTE_CODE_REVISION={code_revision}")
        environment["environment_variables"] = variables
        config["environment"] = environment
        config["bind_mounts"] = [mount.as_config() for mount in self.profile.mounts]
        if command is not None:
            if "entrypoint" in config:
                raise ValidationError(
                    "provide command or experiment_config.entrypoint, not both"
                )
            config["entrypoint"] = self._render_entrypoint(command, workdir, output_dir)
        elif "entrypoint" in config:
            config["entrypoint"] = self._render_entrypoint(
                config["entrypoint"], workdir, output_dir
            )
        else:
            raise ValidationError("experiment requires command or experiment_config.entrypoint")
        return config

    def _validate_devices(self, devices: Any) -> None:
        # Besides checkpoint storage and bind mounts, devices are the only experiment config
        # entries with host paths; hyperparameters and other values pass through unchecked.
        if devices is None:
            return
        if not isinstance(devices, list):
            raise ValidationError("experiment_config.resources.devices must be a list")
        for index, device in enumerate(devices):
            path = f"experiment_config.resources.devices[{index}]"
            if not isinstance(device, Mapping):
                raise ValidationError(f"{path} must be an object")
            self.profile.validate_host_path(device.get("host_path"), f"{path}.host_path")
            self.profile.validate_container_path(
                device.get("container_path"), f"{path}.container_path"
            )

    @staticmethod
    def _render_entrypoint(command: Any, workdir: str, output_dir: str) -> str:
        if isinstance(command, str):
            if not command:
                raise ValidationError("command must not be empty")
            rendered = command
        elif isinstance(command, (list, tuple)):
            if not command or not all(isinstance(part, str) and part for part in command):
                raise ValidationError("command list must contain non-empty strings")
            rendered = " ".join(shlex.quote(part) for part in command)
        else:
            raise ValidationError("command must be a string or string-list")
        # The prelude ends in "|| exit $?" on its own line, so a failed mkdir or cd exits with
        # its status before the shell reads any statement of the command, whatever its form.
        prelude = f"mkdir -p {shlex.quote(output_dir)} && cd {shlex.quote(workdir)}"
        return f"{prelude} || exit $?\n{rendered}"

    def launch(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """Submit a request once and return Determined's own task ID.

        Nothing is recorded locally. A launch whose outcome is unknown is never
        retried: the service searches for it by its submission marker, and returns the one
        task found or raises an error that carries the marker and the next step.
        """
        plan = self.plan(request)
        kind = plan["kind"]
        sharing = plan.get("sharing")
        if kind == "generic":
            # Refuse before anything is created when the master could not report the new
            # task's owner, since such a task could not be managed afterwards.
            self.client.require_generic_task_list()
        if sharing is not None:
            # Refuse before anything is created when the master lacks job privacy or forbids
            # one of the requested sharing values.
            self._require_sharing_allowed(sharing)
        launch_options = (
            self._generic_launch_options(plan["task_options"]) if kind == "generic" else None
        )
        if not plan["allow_queue"]:
            self._inspector().require_capacity(kind, plan["config"])
        marker = f"determined-compute:{uuid.uuid4()}"
        launch_config = self._with_submission_marker(plan["config"], marker)
        try:
            if launch_options is None:
                entity = self.client.launch_task(kind, launch_config)
            else:
                entity = self.client.launch_task(kind, launch_config, launch_options)
            remote_id = self._launched_id(kind, entity)
        except SubmissionUncertainError as exc:
            return self._resolve_unconfirmed(plan, marker, str(exc), exc.details, exc)
        except APIError:
            # The request was not sent, or the master answered with a definite rejection, so
            # nothing was submitted.
            raise
        except Exception as exc:
            return self._resolve_unconfirmed(
                plan, marker, "the launch failed unexpectedly", None, exc
            )
        result: Dict[str, Any] = {
            "kind": kind,
            "id": self._public_id(kind, remote_id),
            "name": plan["name"],
            "description": plan["description"],
            "state": _remote_state(entity),
            "submission_marker": marker,
            "advisories": list(plan["advisories"]),
        }
        if kind == "shell" and isinstance(entity.get("reconnectCommand"), str):
            result["reconnect_command"] = entity["reconnectCommand"]
        warnings = entity.get("warnings") if launch_options is not None else None
        if isinstance(warnings, list) and warnings:
            result["warnings"] = warnings
        if sharing is not None:
            self._apply_launch_sharing(kind, remote_id, entity, sharing, result)
        return result

    def _require_sharing_allowed(self, sharing: Mapping[str, bool]) -> None:
        policy = self.client.get_job_privacy_policy()
        for field in _SHARING_FIELDS:
            if sharing.get(field) is True:
                rule = policy.get(field) if isinstance(policy, Mapping) else None
                if not isinstance(rule, Mapping) or not isinstance(rule.get("sharing_allowed"), bool):
                    raise APIError(
                        "Job privacy policy response is malformed", code="invalid_response"
                    )
                if not rule["sharing_allowed"]:
                    raise ValidationError(
                        f"sharing of {field} is forbidden by the cluster job privacy policy",
                        code="sharing_forbidden",
                    )

    @staticmethod
    def _job_id(entity: Mapping[str, Any]) -> str:
        job_id = entity.get("jobId")
        if not isinstance(job_id, str) or not job_id:
            raise APIError(
                "task reports no job ID, so its sharing cannot be managed",
                code="invalid_response",
            )
        return job_id

    def _apply_launch_sharing(
        self,
        kind: str,
        remote_id: str,
        entity: Optional[Mapping[str, Any]],
        sharing: Mapping[str, bool],
        result: Dict[str, Any],
    ) -> None:
        try:
            job_id = entity.get("jobId") if isinstance(entity, Mapping) else None
            if not isinstance(job_id, str) or not job_id:
                fetched = self.client.get_task(kind, remote_id)
                job_id = self._job_id(fetched)
            applied = self.client.patch_job_sharing(job_id, **sharing)
        except (APIError, ValueError) as exc:
            uncertain = isinstance(exc, SubmissionUncertainError)
            result["sharing_applied"] = None if uncertain else False
            result["sharing"] = None
            result["sharing_error"] = {
                "code": getattr(exc, "code", "internal_error"),
                "message": str(exc),
                "retryable": bool(getattr(exc, "retryable", False)),
            }
            if uncertain:
                advisory = {
                    "code": "sharing_uncertain",
                    "message": (
                        f"The {kind} was created. The sharing update may have succeeded. "
                        f"Call compute_sharing_get(kind={kind!r}, id={result['id']!r}) "
                        "first. Retry only if the settings differ from the request."
                    ),
                }
            else:
                advisory = {
                    "code": "sharing_not_applied",
                    "message": (
                        f"The {kind} was created, but applying sharing failed ({exc}). "
                        "It may still have Determined's default sharing. Call "
                        f"compute_sharing_set(kind={kind!r}, id={result['id']!r}, ...) "
                        "to apply sharing or compute_cancel to stop it."
                    ),
                }
            result["advisories"].append(advisory)
            return
        result["sharing_applied"] = True
        result["sharing"] = applied
        self._append_title_hides_advisory(result["advisories"], applied)

    @classmethod
    def _launched_id(cls, kind: str, entity: Any) -> str:
        if not isinstance(entity, Mapping) or entity.get("id") is None:
            raise SubmissionUncertainError("launch response did not contain a task id")
        try:
            return cls._canonical_id(kind, entity["id"])
        except ValidationError as exc:
            raise SubmissionUncertainError("launch response contained a malformed task id") from exc

    def _resolve_unconfirmed(
        self,
        plan: Mapping[str, Any],
        marker: str,
        reason: str,
        cause: Any,
        exc: BaseException,
    ) -> Dict[str, Any]:
        """Search for a launch whose answer was lost; return it when exactly one task matches."""
        kind = plan["kind"]
        deadline = _clock() + _LOOKUP_BUDGET_SECONDS
        # A task read without the marker cannot gain it later, so each is read once.
        unmarked: Set[str] = set()
        found: List[Dict[str, Any]] = []
        lookups = 0
        completed = 0
        lookup_error: Optional[str] = None
        for attempt in range(_LOOKUP_ATTEMPTS):
            if attempt:
                if _clock() + _LOOKUP_SPACING_SECONDS >= deadline:
                    break
                if _LOOKUP_SPACING_SECONDS > 0:
                    _sleep(_LOOKUP_SPACING_SECONDS)
            lookups += 1
            try:
                found = self._find_by_marker(kind, marker, unmarked, deadline)
            except _LookupOutOfTime:
                lookup_error = (
                    f"lookup_timeout: the search did not finish within "
                    f"{_LOOKUP_BUDGET_SECONDS:g} seconds"
                )
                break
            except Exception as lookup_exc:
                # A fast failure, such as a restarting master, may pass by the next search;
                # a slow one uses up the budget.
                code = getattr(lookup_exc, "code", type(lookup_exc).__name__)
                lookup_error = f"{code}: {lookup_exc}"[:500]
                continue
            completed += 1
            if found:
                break
        if len(found) == 1:
            task = found[0]
            result = {
                "kind": kind,
                "id": task["id"],
                "name": plan["name"],
                "description": plan["description"],
                "state": task.get("state"),
                "submission_marker": marker,
                "advisories": list(plan["advisories"]),
                "confirmation": "lookup",
                "note": (
                    "Determined's answer to the launch was lost; the task was found by its "
                    "submission marker."
                ),
            }
            sharing = plan.get("sharing")
            if sharing is not None:
                remote_id = self._canonical_id(kind, task["id"])
                self._apply_launch_sharing(kind, remote_id, None, sharing, result)
            return result
        error = self._uncertain(
            kind,
            marker,
            reason,
            cause,
            lookups=lookups,
            completed=completed,
            found=found,
            lookup_error=lookup_error,
            sharing_pending=plan.get("sharing") is not None,
        )
        raise error from exc

    def _find_by_marker(
        self, kind: str, marker: str, unmarked: Set[str], deadline: float
    ) -> List[Dict[str, Any]]:
        """Search the newest page of the account's tasks, and the next one, for the marker."""
        user = self._in_time(deadline, self._account)
        found: List[Dict[str, Any]] = []
        offset = 0
        for _page in range(2):
            listed, total = self._in_time(
                deadline, self._task_page, kind, user, _LOOKUP_PAGE_SIZE, offset, None
            )
            for remote_id, item in listed:
                if remote_id in unmarked:
                    continue
                task = self._in_time(
                    deadline, self._marked_task, kind, remote_id, item, marker, user
                )
                if task is None:
                    unmarked.add(remote_id)
                else:
                    found.append(task)
            offset += len(listed)
            if found or not listed or offset >= total:
                break
        return found

    def _in_time(self, deadline: float, call: Any, *args: Any) -> Any:
        """Run one step of a marker search with what is left of its time budget."""
        remaining = deadline - _clock()
        if remaining <= 0:
            raise _LookupOutOfTime()
        limit = (
            self.client.read_timeout(min(_LOOKUP_REQUEST_TIMEOUT_SECONDS, remaining))
            if isinstance(self.client, DeterminedAPIClient)
            else contextlib.nullcontext()
        )
        with limit:
            return call(*args)

    @staticmethod
    def _uncertain(
        kind: str,
        marker: str,
        reason: str,
        cause: Any = None,
        lookups: int = 0,
        completed: int = 0,
        found: Sequence[Mapping[str, Any]] = (),
        lookup_error: Optional[str] = None,
        sharing_pending: bool = False,
    ) -> SubmissionUncertainError:
        details: Dict[str, Any] = {"kind": kind, "submission_marker": marker}
        if found:
            details["candidates"] = [
                {key: task.get(key) for key in ("kind", "id", "name", "state")} for task in found
            ]
            searched = f"{len(found)} tasks carry its submission marker"
            next_step = (
                "Show these tasks to the user, who decides which one, if any, is this "
                "submission, and end your turn; do not resubmit on your own."
            )
        else:
            if completed:
                times = "once" if completed == 1 else f"{completed} times"
                searched = (
                    f"the server searched for its submission marker {times} without finding "
                    "it; an empty result does not prove that the submission failed"
                )
            else:
                searched = (
                    "the server could not search for its submission marker "
                    f"({(lookup_error or 'no answer').split(':', 1)[0]})"
                )
            next_step = (
                f"Search once more with compute_list(kind={kind!r}, marker={marker!r}, "
                "limit=10) after about 30 seconds. If one task carries the marker, continue "
                "with its id. Otherwise tell the user that the submission is unconfirmed, give "
                "them this marker and the exact compute_launch request to resubmit, and end "
                "your turn; do not wait, poll indefinitely or resubmit on your own."
            )
        if sharing_pending:
            next_step += (
                " Requested sharing was not applied yet; if the task is found, call "
                "compute_sharing_set(kind, id, ...) to apply it."
            )
        details["lookups"] = lookups
        if lookup_error is not None:
            details["lookup_error"] = lookup_error
        details["next_step"] = next_step
        error = SubmissionUncertainError(
            f"The {kind} submission is unconfirmed ({reason}); Determined may or may not have "
            f"created it, and {searched}. {next_step}"
        )
        if isinstance(cause, Mapping) and cause.get("source") == "proxy":
            # An HTTP proxy, not Determined, answered; keep that label for the caller.
            details.update(
                (key, cause[key]) for key in ("source", "status_code", "proxy_error") if key in cause
            )
        error.details = details
        return error

    def _generic_launch_options(self, options: Mapping[str, Any]) -> Dict[str, Any]:
        """Verify a generic task's parent before launching under it."""
        # Resuming a paused generic task reruns it from the start, so a task is pausable only
        # when the request asks for it. Always send the value: masters differ in how they treat
        # an unset noPause.
        result: Dict[str, Any] = {"noPause": not options["pausable"]}
        if options["parent"] is not None:
            _kind, parent_id, _entity = self._owned("generic", options["parent"])
            result["parentId"] = parent_id
            if options["inherit_context"]:
                result["inheritContext"] = True
        return result

    def _inspector(self) -> Any:
        if self.inspector is None:
            from .admission import ResourceInspector

            self.inspector = ResourceInspector(self.client)
        return self.inspector

    def status(self, kind: str, task_id: Any) -> Dict[str, Any]:
        """Return the current remote state of one task owned by the account."""
        kind, remote_id, entity = self._owned(kind, task_id)
        result = self._summary(kind, remote_id, entity)
        marker = entity.get("submissionMarker")
        if isinstance(marker, str):
            result["submission_marker"] = marker
        result["remote"] = entity
        result.update(self._queue(entity))
        return result

    def _queue(self, entity: Mapping[str, Any]) -> Dict[str, Any]:
        """Find an unended task's job in its pool's queue; ``state`` stays the authority."""
        result: Dict[str, Any] = {"queue": None, "context_unavailable": []}
        # Commands and shells report no end time; STATE_TERMINATED is how they end.
        if (
            self._remote_text(entity.get("endTime")) is not None
            or entity.get("state") == "STATE_TERMINATED"
        ):
            return result
        pool, job_id = entity.get("resourcePool"), entity.get("jobId")
        # An empty pool would query the default pool, where a miss could read as "not queued".
        if not isinstance(pool, str) or not pool:
            result["queue_note"] = "task reports no resource pool"
            return result
        if not isinstance(job_id, str) or not job_id:
            result["queue_note"] = "task reports no job ID"
            return result
        try:
            page = self.client.job_queue(pool, _QUEUE_LIMIT)
        except APIError:
            result["context_unavailable"] = ["queue"]
            return result
        matches = [job for job in page["jobs"] if job["job_id"] == job_id]
        if len(matches) > 1:
            result["context_unavailable"] = ["queue"]
        elif matches:
            result["queue"] = {key: value for key, value in matches[0].items() if key != "job_id"}
        elif page["total"] > _QUEUE_LIMIT:
            result["queue_note"] = f"not among the first {_QUEUE_LIMIT} jobs of pool {pool}"
        else:
            result["queue_note"] = (
                f"not in pool {pool}'s job queue: not yet queued, paused, or just ended"
            )
        return result

    def logs(self, kind: str, task_id: Any, tail: int = 100) -> List[Any]:
        if isinstance(tail, bool) or not isinstance(tail, int) or tail <= 0:
            raise ValidationError("tail must be a positive integer")
        kind, remote_id, _entity = self._owned(kind, task_id)
        result = self.client.task_logs(kind, remote_id, tail)
        if not isinstance(result, list):
            raise APIError("task log response was not a list", code="invalid_api_response")
        return result

    def usage(
        self,
        kind: str,
        task_id: Any,
        window_seconds: int = 3600,
        allocation_id: Optional[str] = None,
        trial_id: Optional[int] = None,
        metrics: Optional[Sequence[str]] = None,
        include_samples: bool = False,
    ) -> Dict[str, Any]:
        """Summarize measured CPU, memory, and GPU use of one owned task."""
        kind = self._task_kind(kind)
        if (
            isinstance(window_seconds, bool)
            or not isinstance(window_seconds, int)
            or not _USAGE_MIN_WINDOW_SECONDS <= window_seconds <= _USAGE_MAX_WINDOW_SECONDS
        ):
            raise ValidationError(
                f"window_seconds must be an integer from {_USAGE_MIN_WINDOW_SECONDS} "
                f"to {_USAGE_MAX_WINDOW_SECONDS}"
            )
        if allocation_id is not None and (
            not isinstance(allocation_id, str)
            or not 1 <= len(allocation_id) <= 256
            or not allocation_id.isprintable()
            or allocation_id.strip() != allocation_id
        ):
            raise ValidationError("allocation_id must be a printable string of 1 to 256 characters")
        if trial_id is not None:
            try:
                trial_id = int(DeterminedAPIClient.normalize_user_id(trial_id))
            except ValueError as exc:
                raise ValidationError("trial_id must be a positive integer") from exc
        if metrics is not None:
            if (
                isinstance(metrics, str)
                or not isinstance(metrics, (list, tuple))
                or not metrics
                or not all(isinstance(item, str) and item in _USAGE_METRICS for item in metrics)
            ):
                raise ValidationError(
                    f"metrics must be a non-empty list drawn from: {', '.join(_USAGE_METRICS)}"
                )
            metrics = list(dict.fromkeys(metrics))
        if not isinstance(include_samples, bool):
            raise ValidationError("include_samples must be a boolean")
        if trial_id is not None and kind != "experiment":
            raise ValidationError("trial_id applies only to experiment tasks")

        kind, remote_id, entity = self._owned(kind, task_id)
        if not self.client.task_resources_enabled():
            raise APIError(
                "task resource monitoring is not enabled on this Determined master",
                code="task_resources_disabled",
            )
        trial = self._usage_trial(remote_id, trial_id) if kind == "experiment" else None
        determined_task_id = trial["task_id"] if trial is not None else remote_id
        info = self.client.get_task_info(determined_task_id)
        allocations = [
            {
                **item,
                "start_time": _utc_text(item["start_time"]),
                "end_time": _utc_text(item["end_time"]),
            }
            for item in info["allocations"]
        ]
        selected = [
            item for item in allocations
            if allocation_id is None or item["allocation_id"] == allocation_id
        ]
        if allocation_id is not None and not selected:
            raise NotFoundError(
                "allocation does not belong to the selected Determined task",
                code="allocation_not_found",
            )

        now = int(time.time())
        task_start = _unix_seconds(info["start_time"])
        task_end = _unix_seconds(info["end_time"])
        # Mirror the WebUI: an ended task shows the window preceding its end.
        end, anchor = (min(task_end, now), "task_end") if task_end is not None else (now, "now")
        # A paused trial has no task end time, and an older allocation of a running task
        # has its own end; nothing is measured after the last selected allocation ends.
        allocation_ends = [_lenient_unix_seconds(item["end_time"]) for item in selected]
        if selected and all(value is not None for value in allocation_ends):
            if max(allocation_ends) < end:
                end, anchor = max(allocation_ends), "allocation_end"
        start = end - window_seconds
        floors = [task_start]
        if allocation_id is not None:
            floors.append(_lenient_unix_seconds(selected[0]["start_time"]))
        for floor in floors:
            if floor is not None:
                start = max(start, floor)
        start = max(0, min(start, end - 1))
        step = max(
            _USAGE_MIN_STEP_SECONDS, math.ceil((end - start) / (_USAGE_MAX_POINTS - 1))
        )
        response = self.client.get_task_resources(
            determined_task_id, start=start, end=end, step=step, allocation_id=allocation_id
        )
        expected = (end - start) // step + 1
        returned = response["series"]
        series = [item for item in returned if metrics is None or item["metric"] in metrics]

        # Context is best-effort: a failed lookup is reported and never hides measurements.
        unavailable: List[str] = []
        unreachable = False

        def context(name: str, operation: Any, *args: Any) -> Any:
            nonlocal unreachable
            if not unreachable:
                try:
                    return operation(*args)
                except APIError as exc:
                    # After a timeout, each further lookup would wait the full timeout too.
                    unreachable = exc.code == "transport_error"
            if name not in unavailable:
                unavailable.append(name)
            return None

        pool_name = self._remote_text(entity.get("resourcePool"), 256)
        resource_pool = None
        if pool_name is not None:
            pools = context("resource_pool", self.client.list_resource_pools) or []
            described = next((item for item in pools if item["name"] == pool_name), None)
            resource_pool = {
                "name": pool_name,
                "description": self._remote_text(described["description"]) if described else None,
            }
        detail_ids = [item["allocation_id"] for item in allocations[:_USAGE_MAX_ALLOCATION_DETAILS]]
        if allocation_id is not None and allocation_id not in detail_ids:
            detail_ids.append(allocation_id)
        details: Dict[str, Dict[str, Any]] = {}
        for detail_id in detail_ids:
            detail = context("allocation_details", self.client.get_allocation, detail_id)
            if detail is not None:
                details[detail_id] = detail
        for item in allocations:
            detail = details.get(item["allocation_id"], {})
            for key in ("slots", "exit_reason", "status_code"):
                item[key] = detail.get(key)
        gpu_models: Dict[str, str] = {}
        if any(item["labels"]["gpu_uuid"] for item in returned):
            gpu_models = context("gpu_models", self.client.list_gpu_devices) or {}

        summaries = [self._usage_series(item, gpu_models) for item in series]
        if summaries:
            explanation = f"{len(summaries)} measurement series over the selected window"
        elif returned:
            others = sorted({item["metric"] for item in returned})
            explanation = (
                "None of the requested metrics were measured in this window; Determined "
                f"returned {len(returned)} other series ({', '.join(others)})"
            )
        else:
            explanation = (
                "No measurements were returned; the task may not have run in this "
                "window, or monitoring retained no data for it"
            )
        if anchor == "allocation_end":
            explanation += (
                "; the window ends when the last selected allocation ended because no "
                "selected allocation is running"
            )
        if trial is not None and (trial["experiment_trial_count"] or 0) > 1:
            explanation += (
                f"; the experiment has {trial['experiment_trial_count']} trials and this "
                f"reports trial {trial['id']}, so pass trial_id to inspect another"
            )
        if trial is not None and trial["total_batches_processed"] == 0:
            explanation += (
                "; the trial reports no batches, which is expected when the workload does "
                "not report training progress through Determined's Core API or has not "
                "reported yet"
            )
        if not returned:
            explanation += ". " + _USAGE_MAPPING_DELAY
        result: Dict[str, Any] = {
            "kind": kind,
            "id": self._public_id(kind, remote_id),
            "determined_task_id": determined_task_id,
            "trial": (
                {key: value for key, value in trial.items() if key != "task_id"}
                if trial is not None
                else None
            ),
            "resource_pool": resource_pool,
            "task_start_time": info["start_time"],
            "task_end_time": info["end_time"],
            "allocations": allocations,
            "allocation_id": allocation_id,
            "window": {
                "start": start,
                "end": end,
                "step": step,
                "start_at": _iso_seconds(start),
                "end_at": _iso_seconds(end),
                "anchor": anchor,
                "expected_points": expected,
            },
            "series": summaries,
            "gpus": self._usage_gpus(returned, gpu_models, details),
            "warnings": response["warnings"],
            "context_unavailable": unavailable,
            "explanation": explanation,
            "observed_at": _iso_seconds(now),
            "advisory": (
                _USAGE_ADVISORY + " " + _USAGE_MAPPING_DELAY
                if self._usage_delay_applies(returned, selected, task_start, start, end)
                else _USAGE_ADVISORY
            ),
        }
        if len(allocations) > _USAGE_MAX_ALLOCATION_DETAILS:
            result["allocation_details_limit"] = _USAGE_MAX_ALLOCATION_DETAILS
        if include_samples:
            omitted = sum(len(item["samples"]) for item in series) > _USAGE_MAX_RETURNED_SAMPLES
            result["samples_omitted"] = omitted
            if omitted:
                result["samples_limit"] = _USAGE_MAX_RETURNED_SAMPLES
            else:
                for summary, item in zip(summaries, series):
                    summary["samples"] = item["samples"]
        return result

    def _usage_trial(self, experiment_id: str, trial_id: Optional[int]) -> Dict[str, Any]:
        count: Optional[int] = None
        if trial_id is None:
            latest = self.client.get_latest_trial(experiment_id)
            trial, count = latest["trial"], latest["total"]
            if trial is None:
                raise ConflictError("experiment has no trials yet", code="task_not_started")
        else:
            trial = self.client.get_trial(str(trial_id))
        try:
            actual_id = int(DeterminedAPIClient.normalize_user_id(trial.get("id")))
            parent = DeterminedAPIClient.normalize_user_id(trial.get("experimentId"))
        except ValueError as exc:
            raise APIError("Trial response is malformed", code="invalid_response") from exc
        if parent != experiment_id or (trial_id is not None and actual_id != trial_id):
            raise NotFoundError("trial does not belong to this experiment", code="trial_not_found")
        task_ids = trial.get("taskIds") or ([trial["taskId"]] if trial.get("taskId") else [])
        if not isinstance(task_ids, list) or not all(
            isinstance(item, str) and item for item in task_ids
        ):
            raise APIError("Trial response is malformed", code="invalid_response")
        if not task_ids:
            raise ConflictError("trial has no Determined task yet", code="task_not_started")
        state = trial.get("state")
        batches, restarts = (
            value if not isinstance(value, bool) and isinstance(value, int) and value >= 0 else None
            for value in (trial.get("totalBatchesProcessed"), trial.get("restarts"))
        )
        wall_clock = trial.get("wallClockTime")
        wall_clock = float(wall_clock) if _finite(wall_clock) and wall_clock >= 0 else None
        summary_metrics, truncated = self._summary_metrics(trial.get("summaryMetrics"))
        return {
            "id": actual_id,
            "state": state if isinstance(state, str) else None,
            "selection": "requested" if trial_id is not None else "latest",
            "experiment_trial_count": count,
            "task_count": len(task_ids),
            "total_batches_processed": batches,
            "wall_clock_seconds": wall_clock,
            "restarts": restarts,
            # Wall-clock time spans every allocation, including image pulls, startup, and
            # restarts, so this is a floor on the training rate.
            "batches_per_second_lower_bound": (
                round(batches / wall_clock, 6) if batches is not None and wall_clock else None
            ),
            "summary_metrics": summary_metrics,
            "summary_metrics_truncated": truncated,
            # taskIds is ordered by task start; a continued trial's newest task is last.
            "task_id": task_ids[-1],
        }

    @staticmethod
    def _summary_metrics(value: Any) -> tuple[Dict[str, Dict[str, Any]], bool]:
        """Keep numeric per-metric statistics from a trial's summary metrics."""
        result: Dict[str, Dict[str, Any]] = {}
        if not isinstance(value, Mapping):
            return result, False
        kept = 0
        # Determined's built-in groups come first so a large training or custom group
        # cannot crowd validation metrics out of the cap.
        builtin = ("validation_metrics", "avg_metrics")
        groups = [key for key in builtin if key in value] + sorted(
            key for key in value if isinstance(key, str) and key not in builtin
        )
        for group in groups:
            metrics = value[group]
            if not isinstance(metrics, Mapping):
                continue
            for name in sorted(key for key in metrics if isinstance(key, str)):
                stats = metrics[name]
                if not isinstance(stats, Mapping):
                    continue
                if kept == _USAGE_MAX_SUMMARY_METRICS:
                    return result, True
                entry: Dict[str, Any] = (
                    {"type": stats["type"]} if isinstance(stats.get("type"), str) else {}
                )
                entry.update(
                    (key, stats[key])
                    for key in _USAGE_SUMMARY_STATISTICS
                    if _finite(stats.get(key))
                )
                result.setdefault(group, {})[name] = entry
                kept += 1
        return result, False

    @staticmethod
    def _usage_delay_applies(
        returned: Sequence[Mapping[str, Any]],
        selected: Sequence[Mapping[str, Any]],
        task_start: Optional[int],
        start: int,
        end: int,
    ) -> bool:
        """Whether the task-mapping delay can explain missing data in the window."""
        if not returned:
            return True
        for item in selected:
            began = _lenient_unix_seconds(item["start_time"])
            if began is None:
                began = task_start
            ended = _lenient_unix_seconds(item["end_time"])
            if ended is None:
                ended = end
            if began is None or began > end or ended < start:
                continue
            # The allocation's unmapped first minutes fall inside the window.
            if began + _USAGE_MAPPING_DELAY_SECONDS > start:
                return True
        return False

    @staticmethod
    def _usage_series(series: Mapping[str, Any], gpu_models: Mapping[str, str]) -> Dict[str, Any]:
        points = sorted(
            (stamp, value) for stamp, value in series["samples"] if value is not None
        )
        values = [value for _stamp, value in points]
        ordered = sorted(values)
        gpu_uuid = series["labels"]["gpu_uuid"]
        summary = {
            "metric": series["metric"],
            "unit": _USAGE_METRICS.get(series["metric"]),
            **series["labels"],
            "gpu_model": gpu_models.get(gpu_uuid) if gpu_uuid else None,
            "points": len(series["samples"]),
            "available_points": len(values),
            "first_at": _iso_seconds(points[0][0]) if points else None,
            "last_at": _iso_seconds(points[-1][0]) if points else None,
            "last": values[-1] if values else None,
            "min": ordered[0] if ordered else None,
            "max": ordered[-1] if ordered else None,
            "mean": round(sum(values) / len(values), 6) if values else None,
            "p50": _percentile(ordered, 0.5),
            "p95": _percentile(ordered, 0.95),
        }
        if series["metric"] == "gpu_utilization_percent":
            summary["idle_fraction"] = _idle_fraction(values)
        return summary

    @staticmethod
    def _usage_gpus(
        series: Sequence[Mapping[str, Any]],
        gpu_models: Mapping[str, str],
        details: Mapping[str, Mapping[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Compare the GPUs of each allocation using every returned GPU series."""
        groups: Dict[Optional[str], Dict[str, Dict[str, List[float]]]] = {}
        for item in series:
            gpu_uuid = item["labels"]["gpu_uuid"]
            if not gpu_uuid or item["metric"] not in {
                "gpu_utilization_percent", "gpu_memory_used_bytes",
            }:
                continue
            values = [value for _stamp, value in item["samples"] if value is not None]
            devices = groups.setdefault(item["labels"]["allocation_id"], {})
            devices.setdefault(gpu_uuid, {}).setdefault(item["metric"], []).extend(values)
        result: List[Dict[str, Any]] = []
        for allocation, devices in sorted(groups.items(), key=lambda pair: pair[0] or ""):
            means = {
                gpu_uuid: sum(values) / len(values)
                for gpu_uuid, metrics in devices.items()
                if (values := metrics.get("gpu_utilization_percent"))
            }
            utilization = [
                value
                for metrics in devices.values()
                for value in metrics.get("gpu_utilization_percent", [])
            ]
            memory = [
                value
                for metrics in devices.values()
                for value in metrics.get("gpu_memory_used_bytes", [])
            ]
            lowest = min(sorted(means), key=means.__getitem__) if means else None
            detail = details.get(allocation) if allocation is not None else None
            result.append({
                "allocation_id": allocation,
                "gpu_count": len(devices),
                "requested_slots": detail["slots"] if detail else None,
                "gpu_models": sorted({gpu_models[key] for key in devices if key in gpu_models}),
                # Each GPU counts equally, whatever its number of available samples.
                "mean_utilization_percent": (
                    round(sum(means.values()) / len(means), 6) if means else None
                ),
                "min_gpu_mean_utilization_percent": round(means[lowest], 6) if means else None,
                "max_gpu_mean_utilization_percent": (
                    round(max(means.values()), 6) if means else None
                ),
                "utilization_spread_percent": (
                    round(max(means.values()) - means[lowest], 6) if means else None
                ),
                "least_utilized_gpu_uuid": lowest,
                "idle_fraction": _idle_fraction(utilization),
                "idle_threshold_percent": _GPU_IDLE_PERCENT,
                "max_memory_used_bytes": max(memory) if memory else None,
            })
        return result

    def cancel(self, kind: str, task_id: Any) -> Dict[str, Any]:
        kind, remote_id, entity = self._owned(kind, task_id)
        response = self.client.cancel_task(kind, remote_id)
        result = self._summary(kind, remote_id, entity)
        state = _remote_state(response)
        if state is not None:
            result["state"] = state
        result["cancellation_acknowledged"] = True
        result["remote"] = response
        return result

    def pause(self, kind: str, task_id: Any) -> Dict[str, Any]:
        """Pause an experiment or a generic task; its containers stop and it keeps its ID."""
        return self._pause_control(kind, task_id, "pause")

    def resume(self, kind: str, task_id: Any) -> Dict[str, Any]:
        """Resume a paused experiment or generic task."""
        return self._pause_control(kind, task_id, "resume")

    def get_sharing(self, kind: str, task_id: Any) -> Dict[str, Any]:
        """Return one owned task's job-sharing settings and the cluster policy."""
        kind, remote_id, entity = self._owned(kind, task_id)
        job_id = self._job_id(entity)
        data = self.client.get_job_sharing(job_id)
        sharing = data["sharing"]
        policy = data["policy"]
        advisories: List[Dict[str, Any]] = []
        self._append_title_hides_advisory(advisories, sharing)
        return {
            **self._summary(kind, remote_id, entity),
            "job_id": job_id,
            "sharing": sharing,
            "policy": policy,
            "advisories": advisories,
        }

    def set_sharing(
        self,
        kind: str,
        task_id: Any,
        *,
        title: Optional[bool] = None,
        logs: Optional[bool] = None,
        config: Optional[bool] = None,
        resources: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Update one owned task's job-sharing settings; omitted fields stay unchanged."""
        kind = self._task_kind(kind)
        remote_id = self._canonical_id(kind, task_id)
        patch = self._validate_sharing_patch(title=title, logs=logs, config=config, resources=resources)
        kind, remote_id, entity = self._owned(kind, remote_id)
        job_id = self._job_id(entity)
        self._require_sharing_allowed(patch)
        sharing = self.client.patch_job_sharing(job_id, **patch)
        advisories: List[Dict[str, Any]] = []
        self._append_title_hides_advisory(advisories, sharing)
        return {
            **self._summary(kind, remote_id, entity),
            "job_id": job_id,
            "sharing": sharing,
            "advisories": advisories,
        }

    def _pause_control(self, kind: str, task_id: Any, action: str) -> Dict[str, Any]:
        kind = self._task_kind(kind)
        if kind not in {"experiment", "generic"}:
            raise ValidationError(
                f"{action} applies only to experiments and generic tasks; this task is a {kind}",
                code="unsupported_kind",
            )
        kind, remote_id, entity = self._owned(kind, task_id)
        operation = self.client.pause_task if action == "pause" else self.client.unpause_task
        response = operation(kind, remote_id)
        result = self._summary(kind, remote_id, entity)
        result[f"{action}_acknowledged"] = True
        result["remote"] = response
        return result

    def list_tasks(
        self,
        kind: str,
        limit: int = 50,
        offset: int = 0,
        marker: Optional[str] = None,
        states: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """List one page of the account's tasks of one kind, newest first.

        With states, Determined lists only experiments or generic tasks in those states, and
        every returned task is checked against them.
        With a marker, each task of that page is read once and every task whose stored config
        carries the marker is returned. A marker is a correlation label, not an identity: a
        config copied outside this service carries the same one, so several tasks can match.
        """
        kind = self._task_kind(kind)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValidationError("limit must be an integer between 1 and 100")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValidationError("offset must be a non-negative integer")
        if marker is not None:
            marker = DeterminedAPIClient._valid_submission_marker(marker)
            if marker is None:
                raise ValidationError(
                    "marker must be a submission marker of the form determined-compute:<uuid>"
                )
        try:
            states = DeterminedAPIClient.validate_list_states(kind, states)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        user = self._account()
        listed, total = self._task_page(kind, user, limit, offset, states)
        tasks: List[Dict[str, Any]] = []
        for remote_id, item in listed:
            if marker is None:
                tasks.append(self._summary(kind, remote_id, item))
                continue
            task = self._marked_task(kind, remote_id, item, marker, user)
            if task is not None:
                tasks.append(task)
        next_offset = offset + len(listed)
        result: Dict[str, Any] = {
            "kind": kind,
            "account": user,
            "tasks": tasks,
            "pagination": {
                "offset": offset,
                "limit": limit,
                "total": total,
                "next_offset": (
                    next_offset if next_offset > offset and next_offset < total else None
                ),
            },
        }
        if states is not None:
            result["filters"] = {"states": states}
        if marker is not None:
            result["marker"] = marker
            result["searched"] = len(listed)
        return result

    def _task_page(
        self,
        kind: str,
        user: Mapping[str, str],
        limit: int,
        offset: int,
        states: Optional[List[str]],
    ) -> Tuple[List[Tuple[str, Mapping[str, Any]]], int]:
        """Return one checked page of the account's tasks as (id, listed task), and the total."""
        page = self.client.list_remote_tasks(
            kind, user_id=user["id"], limit=limit, offset=offset, states=states
        )
        if not isinstance(page, Mapping) or not isinstance(page.get("tasks"), list):
            raise APIError("Remote task page is malformed", code="invalid_response")
        pagination = page.get("pagination")
        if (
            not isinstance(pagination, Mapping)
            or pagination.get("limit") != limit
            or pagination.get("offset") != offset
            or isinstance(pagination.get("total"), bool)
            or not isinstance(pagination.get("total"), int)
            or pagination["total"] < 0
            or (page["tasks"] and pagination["total"] < offset + len(page["tasks"]))
            or len(page["tasks"]) > limit
        ):
            raise APIError("Remote task pagination is malformed", code="invalid_response")
        listed: List[Tuple[str, Mapping[str, Any]]] = []
        for item in page["tasks"]:
            self._check_remote_owner(kind, item, user["id"])
            try:
                remote_id = self._canonical_id(kind, item.get("id"))
            except ValidationError as exc:
                raise APIError(
                    "Remote task identity is malformed", code="invalid_response"
                ) from exc
            listed.append((remote_id, item))
        return listed, pagination["total"]

    def _marked_task(
        self,
        kind: str,
        remote_id: str,
        listed: Mapping[str, Any],
        marker: str,
        user: Mapping[str, str],
    ) -> Optional[Dict[str, Any]]:
        """Read one listed task; return its summary when its config carries the marker."""
        entity = self.client.get_task(kind, remote_id)
        self._check_remote_entity(kind, remote_id, entity, user["id"])
        if entity.get("submissionMarker") != marker:
            return None
        return {
            **self._summary(kind, remote_id, {**listed, **entity}),
            "submission_marker": marker,
        }

    @staticmethod
    def _task_kind(kind: Any) -> str:
        if not isinstance(kind, str) or kind not in _TASK_KINDS:
            raise ValidationError("kind must be command, shell, generic, or experiment")
        return kind

    @staticmethod
    def _canonical_id(kind: str, value: Any) -> str:
        if kind == "experiment":
            try:
                return DeterminedAPIClient.normalize_user_id(value)
            except ValueError as exc:
                raise ValidationError("experiment id must be a positive integer") from exc
        if not isinstance(value, str):
            raise ValidationError("command, shell, and generic task id must be a UUID")
        try:
            return str(uuid.UUID(value))
        except ValueError as exc:
            raise ValidationError("command, shell, and generic task id must be a UUID") from exc

    @staticmethod
    def _public_id(kind: str, remote_id: str) -> Any:
        return int(remote_id) if kind == "experiment" else remote_id

    def _account(self) -> Dict[str, str]:
        """Return the authenticated account; credentials are fixed for the process."""
        if self._user is None:
            with self._user_lock:
                if self._user is None:
                    user = self.client.get_current_user()
                    if (
                        not isinstance(user, Mapping)
                        or not isinstance(user.get("username"), str)
                        or not user["username"].strip()
                    ):
                        raise APIError("Remote account identity is unavailable", code="invalid_response")
                    try:
                        user_id = DeterminedAPIClient.normalize_user_id(user.get("id"))
                    except ValueError as exc:
                        raise APIError(
                            "Remote account identity is unavailable", code="invalid_response"
                        ) from exc
                    self._user = {"id": user_id, "username": user["username"].strip()}
        return dict(self._user)

    def _owned(self, kind: Any, task_id: Any) -> tuple[str, str, Dict[str, Any]]:
        """Fetch one remote task and verify that the authenticated account owns it."""
        kind = self._task_kind(kind)
        remote_id = self._canonical_id(kind, task_id)
        user = self._account()
        entity = self.client.get_task(kind, remote_id)
        self._check_remote_entity(kind, remote_id, entity, user["id"])
        return kind, remote_id, entity

    @staticmethod
    def _check_remote_owner(kind: str, entity: Any, user_id: str) -> None:
        if not isinstance(entity, Mapping):
            raise APIError("Remote task response is malformed", code="invalid_response")
        try:
            task_user_id = DeterminedAPIClient.normalize_user_id(entity.get("userId"))
        except ValueError as exc:
            hint = (
                "; a generic task's owner needs a master with the generic task list "
                "(WU-CVGL/determined#27)"
                if kind == "generic"
                else ""
            )
            raise APIError(
                "Determined did not report the owner of this task, so it cannot be checked "
                "against the authenticated account" + hint,
                code="ownership_unavailable",
            ) from exc
        if task_user_id != user_id:
            raise ConflictError(
                "task is not owned by the authenticated account",
                code="ownership_mismatch",
            )

    def _check_remote_entity(self, kind: str, remote_id: str, entity: Any, user_id: str) -> None:
        self._check_remote_owner(kind, entity, user_id)
        try:
            actual_id = self._canonical_id(kind, entity.get("id"))
        except ValidationError as exc:
            raise APIError("Remote task identity is malformed", code="invalid_response") from exc
        if actual_id != remote_id:
            raise APIError("Remote task identity does not match the request", code="invalid_response")

    @staticmethod
    def _remote_text(value: Any, limit: int = 4096) -> Optional[str]:
        if not isinstance(value, str):
            return None
        text = value.strip()
        return text[:limit] if text else None

    @classmethod
    def _summary(cls, kind: str, remote_id: str, entity: Mapping[str, Any]) -> Dict[str, Any]:
        """Whitelisted, display-oriented fields of one remote task."""
        description = cls._remote_text(entity.get("description"))
        name = cls._remote_text(entity.get("name"), 256)
        if name is None and description:
            # Commands and shells carry the name on the first description line; their
            # displayName is the owner's display name, never the task's.
            name = description.splitlines()[0][:256]
        return {
            "kind": kind,
            "id": cls._public_id(kind, remote_id),
            "name": name,
            "description": description,
            "state": _remote_state(entity),
            "username": cls._remote_text(entity.get("username"), 256),
            "resource_pool": cls._remote_text(entity.get("resourcePool"), 256),
            "start_time": cls._remote_text(entity.get("startTime"), 128),
            "end_time": cls._remote_text(entity.get("endTime"), 128),
        }

    @staticmethod
    def _with_submission_marker(config: Mapping[str, Any], marker: str) -> Dict[str, Any]:
        result = copy.deepcopy(dict(config))
        environment = result.get("environment")
        if not isinstance(environment, Mapping):
            raise ValidationError("config environment must be an object")
        environment = copy.deepcopy(dict(environment))
        variables = environment.get("environment_variables")
        if not isinstance(variables, list) or not all(
            isinstance(item, str) for item in variables
        ):
            raise ValidationError(
                "config environment.environment_variables must be a list of strings"
            )
        for item in variables:
            if item.split("=", 1)[0] == _SUBMISSION_MARKER_VARIABLE:
                raise ValidationError(
                    f"{_SUBMISSION_MARKER_VARIABLE} is reserved for the submission marker"
                )
        environment["environment_variables"] = list(variables) + [
            f"{_SUBMISSION_MARKER_VARIABLE}={marker}"
        ]
        result["environment"] = environment
        return result


__all__ = ["ComputeService"]
