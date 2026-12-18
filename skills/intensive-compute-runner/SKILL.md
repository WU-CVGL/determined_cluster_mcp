---
name: intensive-compute-runner
description: Plan, launch, monitor, and stop GPU or CPU jobs through the Determined compute MCP tools. Use for Determined cluster workloads and cluster capacity questions, and for a user-authorized short local run of a cluster task; ordinary local runs and hardware inspection are out of scope.
---

# Intensive Compute Runner

Use the project's configured account, image, pool, and mount mappings. Keep credentials service-side. Get the command, inputs, output location, and success criteria from the task. Links to `../../docs/` are relative to this skill directory's real path; if the base directory is a symlink, resolve it first (for example `realpath <base directory>`) before reading them.

## Choose execution

Use the cluster for training, long runs, and heavy CPU or memory use.

| Kind | Use |
| --- | --- |
| `command` | Finite, non-interactive work. |
| `shell` | Interactive debugging or environment inspection. |
| `generic` | Child tasks or batch work with `pausable: true`. Resume reruns the command, so it must tolerate interruption and reruns. |
| `experiment` | Trials, automatic restarts, or checkpoints. Continuing from a checkpoint requires workload support. |

Use `kind: auto` when intent is clear; it never selects `generic`. Use the minimum suitable slots; CPU-only work can use `slots: 0` where supported. See the [compute reference](../../docs/compute-service.md) for request fields and kind selection.

For a short single-GPU task already authorized to run locally, read [local workstation runs](../../docs/agent-workflow.md#local-workstation-runs) first.

## Run a cluster task

1. Prepare code, dependencies, and outputs on mapped shared storage. Use container paths for `workdir` and `output_dir`. For durable work, stage each revision in its own directory, record it as `code_revision`, and do not sync into that directory afterwards: a restart or resume runs whatever it then holds. If needed, stage files through the [storage workflow](../../docs/shared-storage-access.md), reviewing the transfer preview and secret exclusions. Submit mapped paths without a source archive.
2. Give the request a meaningful `name` (at most 128 characters) and `description` (at most 2,048). `compute_launch` validates the request as `compute_plan` does; call `compute_plan` first when you want to check the resolved kind, image, paths, mounts, pool, and slots. Planning is offline. Every kind accepts `request.resources` for options such as `shm_size`, `priority` and `devices`. For GPU profiling, use the exact `read_only_devices` paths approved in the profile and verify the resulting device mappings in `config.resources`. Specify each scheduling field only once.
3. Set `allow_queue: true` when the work can wait for capacity, for example batch or overnight runs, or when the user accepts waiting; keep it `false` when the result is needed soon. Without it, `compute_launch` checks capacity first; use `compute_resources` when a capacity decision needs a live snapshot. Keep a pool, slot count, or execution location that the user or project fixed. When the pool is not fixed, choose a usable pool whose `gpu_models` and `description` fit, also when the first choice is full, and say which pool you used. A launch refused for capacity submitted nothing: queue it, choose another pool, or report it, rather than resubmitting the same request in a loop. For multi-GPU work, follow a GPU topology requirement the user states and otherwise keep the default, no `prefer_gpu_topology` preference (`"strong"` waits for one NUMA node; `"soft"` does not queue extra to wait for a better topology). Pass the same value to `compute_resources` and `compute_launch`. Ask the user only when the topology decides whether the task can run and their intent is unclear. When the user picks a pool by card class (on CUDA), CPU, or memory, read each pool's `gpu_models` and `description` there rather than its name; CPU or memory not stated in `description` is unknown. When one job needs GPUs of different models on one agent, set `gpu_groups` (named groups with a `count` and exact `models` from `gpu_models`, counts adding up to `slots`) and pass the same value to `compute_resources`; in the job, start each process with `CUDA_VISIBLE_DEVICES` set to its group's UUIDs from `DET_GPU_GROUPS`.
4. Call `compute_launch(request)` once. Every call is a new submission. Leave `sharing` unset by default (keeping Determined's cluster/user defaults); pass `sharing: {title, logs, config}` (or call `compute_sharing_get`/`compute_sharing_set` on an existing task) only when the user asks to hide or change visibility of a task's title, logs, or config. Keep the returned `kind`, native Determined `id`, and `submission_marker`; the MCP stores no task records and manages only the configured account's tasks.
5. Follow `compute_status` and `compute_logs` until the task reaches a terminal state; `compute_list(kind, states=["STATE_ACTIVE"])` shows which experiments or generic tasks are still queued or running, one page at a time, but a task that leaves that list may be paused or stopping, so confirm its terminal state with `compute_status` before you check the exit result and expected outputs. While the task has not ended, `compute_status.queue` gives the queue position `jobs_ahead` (not a wait-time prediction) and, once scheduled, the agents and slot device IDs in `placement`; a null `queue` does not mean the task is not queued. Use `compute_usage` when resource measurements are needed; missing values do not mean idle resources, and an allocation's first minutes may have no data. Use `compute_cancel` to stop the intended task.

## Work in a shell

To run commands inside a `shell`, launch it and call `compute_shell_connect(id, wait_seconds=300)` instead of polling its status, then run the returned `ssh_command` followed by the command with a local shell tool where the user allows it; the command stays the same for the session and reuses one connection. An SSH MCP server such as ssh-mcp is optional and must be reconnected by the user after each connect that adds or changes a profile. Connect again if `probe.ok` is still false. The shell logs in as the account's agent user and can change mounted shared storage: stay within the requested scope, and never read or print the key file. Afterwards call `compute_shell_disconnect`, then `compute_cancel` unless the user wants the shell kept. See [work inside a shell](../../docs/agent-workflow.md#work-inside-a-shell).

## Handle failed submissions

If `name` or `description` is rejected as too long with `invalid_request`, shorten it and submit the corrected request; that validation happens before submission.

A `permission_denied` error that names a resource pool means the account may not use that pool. Choose another fitting pool unless the user fixed this one; then report it, and the user can ask an administrator for access.

For `submission_uncertain`, the server has already searched for the task by its `submission_marker`. Follow `details.next_step`: search once more with `compute_list(kind, marker=..., limit=10)` after about 30 seconds and continue with the task if one carries the marker; show several to the user and end your turn; if none, report the marker and the exact request to the user and end your turn. Never wait, poll indefinitely, or launch again on your own; an empty result does not prove failure. See [unconfirmed submissions](../../docs/troubleshooting.md#submission-outcome-is-uncertain).

Stop and report authentication or deployment-configuration errors without reading credential values or changing the secrets file or MCP configuration; see [authentication fails](../../docs/troubleshooting.md#authentication-fails). They do not authorize a local fallback.

## Report

Report the task kind and ID, observed state and exit result, revision, output paths, and whether the expected artifact or metric was verified. Include the next action if work is still running. Omit secrets.

Use the [agent workflow](../../docs/agent-workflow.md) for detailed execution, pause/resume, and ownership guidance.
