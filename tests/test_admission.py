from __future__ import annotations

import copy

import pytest

from determined_compute.compute.admission import ResourceInspector
from determined_compute.core.api_client import APIError


def pool(name="gpu", *, total=4, used=0, agents=1, aux=8, aux_running=0,
         type="RESOURCE_POOL_TYPE_STATIC"):
    value = {
        "name": name,
        "type": type,
        "numAgents": agents,
        "slotsAvailable": total,
        "slotsUsed": used,
        "slotType": "CUDA",
        "auxContainerCapacity": aux,
        "auxContainersRunning": aux_running,
    }
    return value


def agent(name="agent-1", pool_name="gpu", slots=4, occupied=0, **extra):
    values = {}
    for index in range(slots):
        slot = {"id": str(index), "enabled": True, "draining": False}
        if index < occupied:
            slot["container"] = {"id": f"container-{index}"}
        values[str(index)] = slot
    return {
        "id": name,
        "enabled": True,
        "draining": False,
        "resourcePools": [pool_name],
        "slots": values,
        **extra,
    }


class Client:
    def __init__(self, pools, agents, error=None):
        self.pools = pools
        self.agents = agents
        self.error = error
        self.calls = []

    def _get(self, endpoint, params=None):
        self.calls.append((endpoint, params))
        if self.error:
            raise self.error
        if endpoint == "api/v1/resource-pools":
            return {"resourcePools": self.pools}
        if endpoint == "api/v1/agents":
            return {"agents": self.agents}
        raise AssertionError(endpoint)


def command_config(slots=1, pool_name="gpu", **resources):
    return {
        "resources": {"slots": slots, "resource_pool": pool_name, **resources}
    }


def test_busy_pool_is_unavailable_even_if_slots_are_low_utilization():
    client = Client([pool(total=4, used=4)], [agent(occupied=4)])
    inspector = ResourceInspector(client)

    with pytest.raises(APIError) as caught:
        inspector.require_capacity("command", command_config())

    assert caught.value.code == "capacity_unavailable"
    assert caught.value.details["available"] == 0
    assert client.calls == [
        ("api/v1/agents", {"limit": 0}),
        ("api/v1/resource-pools", {"limit": 0}),
    ]


def test_missing_statistics_are_unknown_not_zero():
    incomplete = pool()
    incomplete.pop("slotsAvailable")
    inspector = ResourceInspector(Client([incomplete], [agent()]))

    report = inspector.resources(pool="gpu")
    assert report["selected_pool"]["available"] is None
    assert report["selected_pool"]["available_capacity"] is None
    with pytest.raises(APIError) as caught:
        inspector.require_capacity("command", command_config())
    assert caught.value.code == "capacity_unknown"

    missing_used = pool()
    missing_used.pop("slotsUsed")
    report = ResourceInspector(Client([missing_used], [agent()])).resources(pool="gpu")
    assert report["selected_pool"]["available"] is None


def test_a_pool_missing_from_the_list_is_not_present_or_not_available():
    # The pool list holds only the pools the account may use.
    inspector = ResourceInspector(Client([pool()], [agent()]))

    report = inspector.resources(pool="restricted")
    assert report["selected_pool"] is None
    assert report["available"] is None
    assert report["explanation"] == (
        "resource pool 'restricted' is not present or not available to you"
    )
    with pytest.raises(APIError) as caught:
        inspector.require_capacity("command", command_config(pool_name="restricted"))
    assert caught.value.code == "capacity_unknown"
    assert str(caught.value) == "resource pool 'restricted' is not present or not available to you"
    assert caught.value.details["resource_pool"] == "restricted"
    assert caught.value.details["candidate_pools"] == ["gpu"]


def test_authentication_error_propagates_unchanged():
    failure = APIError("unauthorized", code=401)
    inspector = ResourceInspector(Client([], [], error=failure))

    with pytest.raises(APIError) as caught:
        inspector.resources()
    assert caught.value is failure


def test_zero_gpu_uses_auxiliary_capacity_not_free_gpu_slots():
    inspector = ResourceInspector(
        Client([pool(total=8, used=8, aux=3, aux_running=2)], [agent(slots=8, occupied=8)])
    )
    admitted = inspector.require_capacity("command", command_config(slots=0))
    selected = admitted["selected_pool"]

    assert selected["capacity_kind"] == "aux_containers"
    assert selected["available_capacity"] == 1
    assert admitted["admitted"] is True

    busy = ResourceInspector(
        Client([pool(total=8, used=0, aux=3, aux_running=3)], [agent(slots=8)])
    )
    with pytest.raises(APIError) as caught:
        busy.require_capacity("shell", command_config(slots=0))
    assert caught.value.code == "capacity_unavailable"
    assert caught.value.details["available"] == 0


SPAN_UNKNOWN = (
    "capacity for resource pool 'gpu' is unknown: this experiment may span agents, which "
    "this service does not check; set is_single_node: true, or launch with allow_queue=true"
)


def experiment_config(slots, **resources):
    return {"resources": {"slots_per_trial": slots, "resource_pool": "gpu", **resources}}


@pytest.mark.parametrize("extra", [{}, {"is_single_node": None}, {"is_single_node": False}])
def test_a_multi_agent_experiment_that_fits_no_single_agent_is_unknown(extra):
    pools = [pool(total=4, used=2, agents=2)]
    agents = [agent("a", slots=2, occupied=1), agent("b", slots=2, occupied=1)]
    inspector = ResourceInspector(Client(pools, agents))

    with pytest.raises(APIError) as caught:
        inspector.require_capacity("experiment", experiment_config(2, **extra))
    assert caught.value.code == "capacity_unknown"
    assert caught.value.retryable is False
    assert str(caught.value) == SPAN_UNKNOWN
    assert caught.value.details["available"] == 1


def test_a_single_node_experiment_that_fits_no_agent_is_unavailable():
    pools = [pool(total=4, used=2, agents=2)]
    agents = [agent("a", slots=2, occupied=1), agent("b", slots=2, occupied=1)]
    inspector = ResourceInspector(Client(pools, agents))

    with pytest.raises(APIError) as caught:
        inspector.require_capacity("experiment", experiment_config(2, is_single_node=True))
    assert caught.value.code == "capacity_unavailable"
    assert caught.value.retryable is True
    assert caught.value.details["available"] == 1


@pytest.mark.parametrize("kind", ["command", "shell", "generic", "experiment"])
@pytest.mark.parametrize("value", ["yes", 1, [], {}])
def test_a_non_boolean_is_single_node_is_rejected(kind, value):
    config = experiment_config(2) if kind == "experiment" else command_config(slots=2)
    config["resources"]["is_single_node"] = value
    inspector = ResourceInspector(Client([pool()], [agent()]))

    with pytest.raises(ValueError, match="is_single_node must be a boolean or null"):
        inspector.require_capacity(kind, config)


def test_a_multi_agent_experiment_is_admitted_when_one_agent_has_the_slots():
    pools = [pool(total=16, agents=2)]
    agents = [agent("a", slots=8), agent("b", slots=8)]
    inspector = ResourceInspector(Client(pools, agents))

    admitted = inspector.require_capacity("experiment", experiment_config(8))
    assert admitted["admitted"] is True
    assert admitted["selected_pool"]["available_capacity"] == 8
    assert admitted["selected_pool"]["capacity_kind"] == "slots_single_agent"

    # Free slots are never summed across agents.
    with pytest.raises(APIError) as caught:
        inspector.require_capacity("experiment", experiment_config(16))
    assert caught.value.code == "capacity_unknown"
    assert str(caught.value) == SPAN_UNKNOWN
    assert caught.value.details["available"] == 8

    with pytest.raises(APIError) as caught:
        inspector.require_capacity("experiment", experiment_config(16, is_single_node=True))
    assert caught.value.code == "capacity_unavailable"


@pytest.mark.parametrize("kind", ["command", "shell", "generic"])
def test_single_agent_kinds_never_span_agents(kind):
    pools = [pool(total=16, agents=2)]
    agents = [agent("a", slots=8), agent("b", slots=8)]
    inspector = ResourceInspector(Client(pools, agents))

    with pytest.raises(APIError) as caught:
        inspector.require_capacity(kind, command_config(slots=16, is_single_node=False))
    assert caught.value.code == "capacity_unavailable"
    assert caught.value.details["available"] == 8


def test_a_one_slot_experiment_uses_the_single_agent_rule():
    inspector = ResourceInspector(
        Client([pool(total=2, used=2)], [agent(slots=2, occupied=2)])
    )

    with pytest.raises(APIError) as caught:
        inspector.require_capacity("experiment", experiment_config(1, is_single_node=False))
    assert caught.value.code == "capacity_unavailable"


def test_a_multi_agent_experiment_keeps_an_unknown_pool_cause():
    inspector = ResourceInspector(Client([pool(total=7, agents=2)], [agent("a", slots=8)]))

    with pytest.raises(APIError) as caught:
        inspector.require_capacity("experiment", experiment_config(2))
    assert caught.value.code == "capacity_unknown"
    assert "pool reports 7 slot(s) on 2 agent(s)" in str(caught.value)


def test_resources_report_one_agent_free_slots_only():
    pools = [pool(total=16, used=4, agents=2)]
    agents = [agent("a", slots=8), agent("b", slots=8, occupied=4)]
    report = ResourceInspector(Client(pools, agents)).resources(slots=12, pool="gpu")
    selected = report["selected_pool"]

    assert report["single_node"] is True
    assert report["available"] is False
    assert selected["capacity_kind"] == "slots_single_agent"
    assert selected["available_capacity"] == 8
    assert selected["max_single_agent_free_slots"] == 8
    assert "aggregate_schedulable_free_slots" not in selected


def test_draining_disabled_and_allocated_slots_are_not_free():
    draining = agent("draining", slots=2, draining=True)
    mixed = agent("mixed", slots=3, occupied=1)
    mixed["slots"]["1"]["draining"] = True
    mixed["slots"]["2"]["enabled"] = False
    # The pool counts only the busy slot: the draining agent's slots are idle, and the
    # idle draining slot and the disabled slot leave the pool.
    inspector = ResourceInspector(
        Client([pool(total=1, used=1, agents=2)], [draining, mixed])
    )

    selected = inspector.resources(pool="gpu")["selected_pool"]
    assert selected["per_agent_free_slots"] == {"draining": 0, "mixed": 0}
    assert selected["aggregate_reported_free_slots"] == 0
    assert selected["available"] is False


def set_slot(value, index, **fields):
    value["slots"][str(index)].update(fields)
    return value


def test_a_drained_idle_slot_leaves_the_pool_and_the_rest_stays_known():
    drained = set_slot(agent(slots=8), 0, draining=True)
    report = ResourceInspector(Client([pool(total=7)], [drained])).resources(pool="gpu")

    assert report["selected_pool"]["available"] is True
    assert report["selected_pool"]["available_capacity"] == 7


def test_a_drained_busy_slot_is_counted_but_not_free():
    drained = set_slot(agent(slots=8, occupied=1), 0, draining=True)
    report = ResourceInspector(Client([pool(total=8, used=1)], [drained])).resources(pool="gpu")

    assert report["selected_pool"]["available"] is True
    assert report["selected_pool"]["available_capacity"] == 7


def test_a_disabled_idle_slot_is_not_counted():
    disabled = set_slot(agent(slots=8), 3, enabled=False)
    report = ResourceInspector(Client([pool(total=7)], [disabled])).resources(pool="gpu")

    assert report["selected_pool"]["available_capacity"] == 7


def test_a_slot_disabled_without_drain_is_not_counted_while_its_container_is_killed():
    # The device leaves the pool at once, although the container is still listed.
    killing = set_slot(agent(slots=8, occupied=1), 0, enabled=False)
    report = ResourceInspector(Client([pool(total=7)], [killing])).resources(pool="gpu")

    assert report["selected_pool"]["available"] is True
    assert report["selected_pool"]["available_capacity"] == 7

    # Its container is not among the used slots either (the pool reports 0 used).
    selected = ResourceInspector(Client([pool(total=7, used=0)], [killing])).resources(
        slots=2, pool="gpu"
    )["selected_pool"]
    assert selected["available"] is True
    assert selected["available_capacity"] == 7

    # Under an agent drain it is not counted either.
    drained = agent(slots=8, occupied=2, enabled=False, draining=True)
    set_slot(drained, 0, enabled=False)
    report = ResourceInspector(Client([pool(total=1, used=1)], [drained])).resources(pool="gpu")
    assert report["selected_pool"]["available"] is False
    assert report["selected_pool"]["available_capacity"] == 0

    selected = ResourceInspector(Client([pool(total=1, used=1)], [drained])).resources(
        slots=2, pool="gpu"
    )["selected_pool"]
    assert selected["available"] is False
    assert selected["available_capacity"] == 0


def test_a_busy_enabled_slot_on_a_disabled_agent_counts_as_used():
    # A slot re-enabled on a disabled agent gets its device back with its container: the
    # pool counts it as used although the agent adds no slots.
    off = agent("off", slots=4, occupied=1, enabled=False, draining=False)
    for index in range(1, 4):
        set_slot(off, index, enabled=False)
    on = agent("on", slots=4)
    selected = ResourceInspector(
        Client([pool(total=4, used=1, agents=2)], [off, on])
    ).resources(slots=2, pool="gpu")["selected_pool"]

    assert selected["available"] is True
    assert selected["available_capacity"] == 4
    assert selected["per_agent_free_slots"] == {"off": 0, "on": 4}


def test_a_disabled_agent_counts_no_slots():
    disabled = agent(slots=8, occupied=0, enabled=False, draining=False)
    inspector = ResourceInspector(Client([pool(total=0)], [disabled]))

    selected = inspector.resources(pool="gpu")["selected_pool"]
    assert selected["available"] is False
    assert selected["available_capacity"] == 0
    with pytest.raises(APIError) as caught:
        inspector.require_capacity("command", command_config())
    assert caught.value.code == "capacity_unavailable"


def test_an_agent_under_disable_drain_counts_only_its_busy_slots():
    drained = agent(slots=8, occupied=2, enabled=False, draining=True)
    selected = ResourceInspector(
        Client([pool(total=2, used=2)], [drained])
    ).resources(pool="gpu")["selected_pool"]

    assert selected["available"] is False
    assert selected["available_capacity"] == 0
    assert selected["per_agent_free_slots"] == {"agent-1": 0}


def test_an_agent_with_an_excluded_gpu_matches_its_pool():
    report = ResourceInspector(Client([pool(total=7)], [agent(slots=7)])).resources(pool="gpu")

    assert report["selected_pool"]["available"] is True
    assert report["selected_pool"]["available_capacity"] == 7


def test_a_slot_count_mismatch_is_unknown_and_names_both_counts():
    inspector = ResourceInspector(Client([pool(total=7)], [agent(slots=8)]))

    selected = inspector.resources(pool="gpu")["selected_pool"]
    assert selected["available"] is None
    assert selected["available_capacity"] is None
    expected = (
        "pool reports 7 slot(s) on 1 agent(s); "
        "the agent list gives 8 counted slot(s) on 1 agent(s)"
    )
    assert selected["explanation"] == expected
    with pytest.raises(APIError) as caught:
        inspector.require_capacity("command", command_config())
    assert caught.value.code == "capacity_unknown"
    assert caught.value.retryable is False
    assert str(caught.value) == f"capacity for resource pool 'gpu' is unknown: {expected}"


def test_an_agent_count_mismatch_names_both_counts():
    selected = ResourceInspector(
        Client([pool(total=4, agents=2)], [agent(slots=4)])
    ).resources(pool="gpu")["selected_pool"]

    assert selected["available"] is None
    assert selected["explanation"] == (
        "pool reports 4 slot(s) on 2 agent(s); "
        "the agent list gives 4 counted slot(s) on 1 agent(s)"
    )


def test_inventory_reports_multiple_pools_and_only_suggests_alternatives():
    pools = [
        pool("busy", total=2, used=2),
        pool("idle", total=4, used=0),
    ]
    agents = [
        agent("busy-agent", "busy", slots=2, occupied=2),
        agent("idle-agent", "idle", slots=4),
    ]
    inspector = ResourceInspector(Client(pools, agents))
    report = inspector.resources(slots=2, pool="busy")

    assert [item["resource_pool"] for item in report["pools"]] == ["busy", "idle"]
    assert report["candidate_pools"] == ["idle"]
    assert report["alternatives"] == [
        {
            "resource_pool": "idle",
            "available_capacity": 4,
            "capacity_kind": "slots_single_agent",
        }
    ]
    assert "compatibility was not checked" in report["advisory"]


@pytest.mark.parametrize("slots", [True, -1, 1.5, "1"])
def test_slot_bounds_and_bool_are_rejected(slots):
    inspector = ResourceInspector(Client([], []))
    with pytest.raises(ValueError, match="non-negative integer"):
        inspector.resources(slots=slots)


def test_generic_task_uses_slots_for_admission():
    inspector = ResourceInspector(Client([pool(total=1, used=0)], [agent(slots=1)]))
    assert inspector.require_capacity("generic", command_config())["admitted"] is True
    busy = ResourceInspector(Client([pool(total=1, used=1)], [agent(slots=1, occupied=1)]))
    with pytest.raises(APIError) as caught:
        busy.require_capacity("generic", command_config())
    assert caught.value.code == "capacity_unavailable"


def test_every_call_reads_agents_then_pools_exactly_once():
    client = Client([pool()], [agent()])
    inspector = ResourceInspector(client)
    expected = [("api/v1/agents", {"limit": 0}), ("api/v1/resource-pools", {"limit": 0})]

    inspector.resources(slots=2, pool="gpu")
    assert client.calls == expected
    client.calls.clear()
    inspector.require_capacity("command", command_config(slots=2))
    assert client.calls == expected
    client.calls.clear()
    inspector.require_capacity("experiment", {
        "resources": {"slots_per_trial": 2, "resource_pool": "gpu"}
    })
    assert client.calls == expected


@pytest.mark.parametrize("used, holding", [(2, 1), (0, 1)])
def test_used_slots_that_differ_from_busy_slots_are_unknown_for_two_slots(used, holding):
    agents = [agent(slots=4, occupied=holding)]
    inspector = ResourceInspector(Client([pool(total=4, used=used)], agents))

    selected = inspector.resources(slots=2, pool="gpu")["selected_pool"]
    expected = (
        f"used slots ({used}) differ from slots holding containers ({holding}); "
        "a task may be starting or stopping"
    )
    assert selected["available"] is None
    assert selected["available_capacity"] is None
    assert selected["explanation"] == expected
    with pytest.raises(APIError) as caught:
        inspector.require_capacity("command", command_config(slots=2))
    assert caught.value.code == "capacity_unknown"
    assert caught.value.retryable is False
    assert caught.value.details["available"] is None
    assert str(caught.value) == f"capacity for resource pool 'gpu' is unknown: {expected}"


@pytest.mark.parametrize("used", [2, 0])
def test_the_used_slot_check_does_not_apply_to_zero_slots(used):
    inspector = ResourceInspector(
        Client([pool(total=4, used=used)], [agent(slots=4, occupied=1)])
    )

    assert inspector.require_capacity("command", command_config(slots=0))["admitted"] is True


@pytest.mark.parametrize("used, holding", [(4, 3), (0, 1)])
def test_used_slots_that_differ_from_busy_slots_are_unknown_for_one_slot(used, holding):
    # A reserved slot counts as used before its container is visible on the agent.
    inspector = ResourceInspector(
        Client([pool(total=4, used=used)], [agent(slots=4, occupied=holding)])
    )

    selected = inspector.resources(slots=1, pool="gpu")["selected_pool"]
    assert selected["available"] is None
    assert selected["available_capacity"] is None
    assert selected["explanation"] == (
        f"used slots ({used}) differ from slots holding containers ({holding}); "
        "a task may be starting or stopping"
    )
    with pytest.raises(APIError) as caught:
        inspector.require_capacity("command", command_config(slots=1))
    assert caught.value.code == "capacity_unknown"


def test_the_used_slot_count_includes_busy_slots_of_a_draining_agent():
    drained = agent("drained", slots=4, occupied=2, draining=True)
    idle = agent("idle", slots=4)
    selected = ResourceInspector(
        Client([pool(total=6, used=2, agents=2)], [drained, idle])
    ).resources(slots=2, pool="gpu")["selected_pool"]

    assert selected["available"] is True
    assert selected["per_agent_free_slots"] == {"drained": 0, "idle": 4}


# prefer_gpu_topology "strong": all slots on one NUMA node of one agent.

PENDING = "not reported since the master started"


def numa_agent(name="agent-1", pool_name="gpu", nodes=((0, 1, 2, 3), (4, 5, 6, 7)),
               busy=(), reason="", **extra):
    """An agent whose CUDA slot ids sit on the NUMA nodes given in order (node 0, node 1, ...).

    A node given as -1 entries is written as {"ids": [...], "node": -1}.
    """
    placement = []
    for index, ids in enumerate(nodes):
        if isinstance(ids, dict):
            placement.extend((device_id, ids["node"]) for device_id in ids["ids"])
        else:
            placement.extend((device_id, index) for device_id in ids)
    slots = {}
    gpus = []
    for device_id, node in sorted(placement):
        slot = {
            "id": str(device_id),
            "enabled": True,
            "draining": False,
            "device": {"id": device_id, "type": "TYPE_CUDA", "uuid": f"GPU-{name}-{device_id}"},
        }
        if device_id in busy:
            slot["container"] = {"id": f"container-{device_id}"}
        slots[str(device_id)] = slot
        gpus.append({
            "deviceId": device_id,
            "excluded": False,
            "numaNode": node,
            "health": "GPU_HEALTH_OK",
            "nvmlError": "",
            "uuid": f"GPU-{name}-{device_id}",
        })
    value = {
        "id": name,
        "enabled": True,
        "draining": False,
        "resourcePools": [pool_name],
        "slots": slots,
        "gpuTopology": {"unknownReason": reason, "gpus": gpus, "links": []},
    }
    value.update(extra)
    return value


def strong_config(slots, kind="command", **resources):
    key = "slots_per_trial" if kind == "experiment" else "slots"
    return {"resources": {
        key: slots, "resource_pool": "gpu", "prefer_gpu_topology": "strong", **resources,
    }}


def numa_pool(agents, **fields):
    slots = sum(
        len(item["slots"]) for item in agents if item["enabled"] and not item["draining"]
    )
    busy = sum(
        1 for item in agents for slot in item["slots"].values()
        if slot.get("container") is not None
    )
    fields.setdefault("total", slots)
    fields.setdefault("used", busy)
    fields.setdefault("agents", len(agents))
    return pool(**fields)


def strong_inspector(agents, **fields):
    return ResourceInspector(Client([numa_pool(agents, **fields)], agents))


def refused(inspector, config, kind="command"):
    with pytest.raises(APIError) as caught:
        inspector.require_capacity(kind, config)
    return caught.value


def wait_message(slots, most):
    return (
        f"no schedulable agent in pool 'gpu' has {slots} free GPUs on one NUMA node now "
        f"(most on one node: {most}); a \"strong\" task would wait"
    )


NO_NODES = "no agent in pool gpu reports NUMA nodes; use soft"


def no_node_holds(slots):
    return f"no NUMA node in pool gpu has {slots} slots; use soft"


def no_agent_holds(slots):
    return f"no agent in pool gpu has {slots} slots; request fewer slots or use another pool"


@pytest.mark.parametrize("kind", ["command", "shell", "generic", "experiment"])
def test_strong_is_admitted_when_one_numa_node_has_the_free_gpus(kind):
    # T1: node 0 is free, node 1 is busy.
    inspector = strong_inspector([numa_agent(busy={4, 5, 6, 7})])

    admitted = inspector.require_capacity(kind, strong_config(4, kind))
    selected = admitted["selected_pool"]
    assert admitted["admitted"] is True
    assert admitted["prefer_gpu_topology"] == "strong"
    assert selected["capacity_kind"] == "slots_one_numa_node"
    assert selected["available_capacity"] == 4
    assert selected["max_numa_node_free_slots"] == 4
    assert selected["max_numa_node_slots"] == 4


def test_strong_waits_when_the_free_gpus_span_numa_nodes():
    # T2: 2 + 2 free; without a preference, or with soft, one agent has the 4 free slots.
    agents = [numa_agent(busy={0, 1, 4, 5})]
    inspector = strong_inspector(agents)

    error = refused(inspector, strong_config(4))
    assert error.code == "capacity_unavailable"
    assert error.retryable is True
    assert error.details["available"] == 2
    assert str(error) == wait_message(4, 2)
    for preference in (None, False, "soft"):
        config = command_config(slots=4, prefer_gpu_topology=preference)
        assert inspector.require_capacity("command", config)["admitted"] is True


def test_strong_larger_than_every_numa_node_is_refused_as_the_master_does():
    # T3: 8 free slots, but no node has 5.
    inspector = strong_inspector([numa_agent()])

    error = refused(inspector, strong_config(5))
    assert error.code == "capacity_unavailable"
    assert error.retryable is False
    assert str(error) == no_node_holds(5)
    assert error.details["available"] == 4
    selected = inspector.resources(5, "gpu", "strong")["selected_pool"]
    assert selected["available"] is False
    assert selected["max_numa_node_slots"] == 4
    assert selected["max_numa_node_free_slots"] == 4


def test_strong_equal_to_the_largest_agent_is_not_refused_by_step_b():
    # One 8-slot agent with every slot on node 0: n equal to its slot count fits the agent.
    full = strong_inspector([numa_agent(nodes=(range(8),))])
    admitted = full.require_capacity("command", strong_config(8))
    assert admitted["admitted"] is True
    assert admitted["selected_pool"]["available_capacity"] == 8
    error = refused(strong_inspector([numa_agent(nodes=(range(8),), busy={0})]), strong_config(8))
    assert error.code == "capacity_unavailable"
    assert error.retryable is True
    assert str(error) == wait_message(8, 7)


def test_strong_waits_with_one_free_gpu_per_numa_node():
    # T4
    error = refused(strong_inspector([numa_agent(busy={1, 2, 3, 5, 6, 7})]), strong_config(2))
    assert error.code == "capacity_unavailable"
    assert error.retryable is True
    assert str(error) == wait_message(2, 1)


@pytest.mark.parametrize("slots, retryable, message", [
    (4, True, wait_message(4, 0)),
    (5, True, wait_message(5, 0)),
    (9, False, no_agent_holds(9)),
])
def test_an_agent_pending_its_topology_lets_strong_wait(slots, retryable, message):
    # T5: the master waits for a pending agent's report; a request larger than every agent is
    # still refused from slot counts.
    # The fork lists a pending agent's slots with numaNode -1.
    pending = numa_agent("pending", reason=PENDING, nodes=({"ids": range(8), "node": -1},))
    busy = numa_agent("busy", busy=set(range(8)))
    inspector = strong_inspector([pending, busy])

    error = refused(inspector, strong_config(slots))
    assert error.code == "capacity_unavailable"
    assert error.retryable is retryable
    assert str(error) == message
    selected = inspector.resources(slots, "gpu", "strong")["selected_pool"]
    assert selected["max_numa_node_slots"] is None
    assert "agent pending has not reported GPU topology" in selected["explanation"]


def test_agents_without_topology_support_are_refused_with_no_numa_nodes():
    # T6
    reason = "agent 0.40.0 does not report GPU topology"
    agents = [numa_agent("a", reason=reason), numa_agent("b", reason=reason)]
    inspector = strong_inspector(agents)

    error = refused(inspector, strong_config(4))
    assert error.code == "capacity_unavailable"
    assert error.retryable is False
    assert str(error) == NO_NODES
    selected = inspector.resources(4, "gpu", "strong")["selected_pool"]
    assert selected["max_numa_node_slots"] == 0
    assert f"agent a reports no NUMA nodes ({reason!r})" in selected["explanation"]


def _null_topology(value):
    value["gpuTopology"] = None


def _absent_topology(value):
    del value["gpuTopology"]


def _missing_entry(value):
    value["gpuTopology"]["gpus"].pop(2)


def _duplicate_device(value):
    value["gpuTopology"]["gpus"][1]["deviceId"] = 0


def _text_numa_node(value):
    value["gpuTopology"]["gpus"][0]["numaNode"] = "0"


def _bool_numa_node(value):
    value["gpuTopology"]["gpus"][0]["numaNode"] = False


def _no_device(value):
    del value["slots"]["3"]["device"]


def _untyped_device(value):
    del value["slots"]["3"]["device"]["type"]


def _non_text_reason(value):
    value["gpuTopology"]["unknownReason"] = None


def _non_list_gpus(value):
    value["gpuTopology"]["gpus"] = {}


def _extra_entry(value):
    value["gpuTopology"]["gpus"].append(dict(value["gpuTopology"]["gpus"][0], deviceId=9))


def _redacted(value):
    del value["gpuTopology"]
    for slot in value["slots"].values():
        slot["device"]["id"] = -1
        slot["device"]["uuid"] = "********"


HIDDEN_CASES = [_null_topology, _absent_topology, _redacted]
MALFORMED_CASES = [
    _missing_entry, _duplicate_device, _text_numa_node, _bool_numa_node, _no_device,
    _untyped_device, _non_text_reason, _non_list_gpus, _extra_entry,
]


@pytest.mark.parametrize("change", HIDDEN_CASES + MALFORMED_CASES)
def test_unreadable_topology_is_unknown_never_an_exception(change):
    # T7 and T7b at n=4
    value = numa_agent()
    change(value)
    inspector = strong_inspector([value])

    error = refused(inspector, strong_config(4))
    assert error.code == "capacity_unknown"
    assert error.retryable is False
    assert error.details["available"] is None
    cause = (
        "is not visible to this account" if change in HIDDEN_CASES
        else "is inconsistent with its slots"
    )
    assert str(error) == (
        f"capacity for resource pool 'gpu' is unknown: GPU topology of agent agent-1 {cause}"
    )
    selected = inspector.resources(4, "gpu", "strong")["selected_pool"]
    assert selected["available"] is None
    assert selected["available_capacity"] is None
    assert selected["max_numa_node_free_slots"] is None
    assert selected["max_numa_node_slots"] is None


@pytest.mark.parametrize("change", HIDDEN_CASES + MALFORMED_CASES)
def test_a_request_larger_than_every_agent_is_refused_even_with_unreadable_topology(change):
    # T7b at n=9: the slot count survives redaction.
    value = numa_agent()
    change(value)
    inspector = strong_inspector([value])

    error = refused(inspector, strong_config(9))
    assert error.code == "capacity_unavailable"
    assert error.retryable is False
    assert str(error) == no_agent_holds(9)
    assert error.details["available"] is None


def test_a_free_gpu_without_a_known_numa_node_does_not_count():
    # T8: node 0 holds 3 free slots plus one free slot with no known node; node 1 is busy.
    value = numa_agent(nodes=((0, 1, 2), (4, 5, 6, 7), {"ids": [3], "node": -1}),
                       busy={4, 5, 6, 7})
    error = refused(strong_inspector([value]), strong_config(4))
    assert error.code == "capacity_unavailable"
    assert error.retryable is True
    assert str(error) == wait_message(4, 3)


def test_gpus_with_no_numa_node_form_no_node():
    # Every GPU reports numaNode -1 with an empty unknownReason: no node holds a slot.
    inspector = strong_inspector([numa_agent(nodes=({"ids": range(8), "node": -1},))])
    error = refused(inspector, strong_config(4))
    assert error.code == "capacity_unavailable"
    assert error.retryable is False
    assert str(error) == NO_NODES
    selected = inspector.resources(4, "gpu", "strong")["selected_pool"]
    assert selected["max_numa_node_free_slots"] == 0
    assert selected["max_numa_node_slots"] == 0


def test_an_excluded_gpu_is_not_a_slot():
    # T9: a 7-slot agent whose topology also lists the excluded GPU.
    value = numa_agent(nodes=((0, 1, 2, 3), (5, 6, 7)), busy={5, 6, 7})
    value["gpuTopology"]["gpus"].append({
        "deviceId": -1, "excluded": True, "numaNode": 1, "health": "GPU_HEALTH_LINK_BELOW_MAX",
        "nvmlError": "", "uuid": "GPU-excluded",
    })
    inspector = strong_inspector([value])

    admitted = inspector.require_capacity("command", strong_config(4))
    assert admitted["selected_pool"]["available_capacity"] == 4
    assert admitted["selected_pool"]["total_slots"] == 7


@pytest.mark.parametrize("state", [{"enabled": False}, {"draining": True}])
def test_a_disabled_or_draining_agent_has_no_free_numa_slots(state):
    # T10: its slots still count toward the node, so the request waits.
    value = numa_agent(**state)
    inspector = ResourceInspector(Client([pool(total=0, agents=1)], [value]))

    error = refused(inspector, strong_config(4))
    assert error.code == "capacity_unavailable"
    assert error.retryable is True
    assert str(error) == wait_message(4, 0)
    selected = inspector.resources(4, "gpu", "strong")["selected_pool"]
    assert selected["max_numa_node_free_slots"] == 0
    assert selected["max_numa_node_slots"] == 4


def test_a_disabled_slot_counts_toward_its_node_but_is_not_free():
    # T11
    value = numa_agent(busy={4, 5, 6, 7})
    value["slots"]["2"]["enabled"] = False
    inspector = ResourceInspector(Client([pool(total=7, used=4)], [value]))

    error = refused(inspector, strong_config(4))
    assert error.code == "capacity_unavailable"
    assert error.retryable is True
    assert str(error) == wait_message(4, 3)


def test_a_draining_slot_counts_toward_its_node_but_is_not_free():
    # T11 variant: idle slots 0-3 on node 0 are draining; node 1 is busy.
    value = numa_agent(busy={4, 5, 6, 7})
    for index in range(4):
        value["slots"][str(index)]["draining"] = True
    inspector = ResourceInspector(Client([pool(total=4, used=4)], [value]))

    error = refused(inspector, strong_config(4))
    assert error.code == "capacity_unavailable"
    assert error.retryable is True
    assert str(error) == wait_message(4, 0)
    selected = inspector.resources(4, "gpu", "strong")["selected_pool"]
    assert selected["max_numa_node_free_slots"] == 0
    assert selected["max_numa_node_slots"] == 4


@pytest.mark.parametrize("fields", [
    {"health": "GPU_HEALTH_LINK_BELOW_MAX"}, {"nvmlError": "GPU is lost"},
])
def test_gpu_health_does_not_change_the_fit(fields):
    # T12
    value = numa_agent(busy={4, 5, 6, 7})
    for entry in value["gpuTopology"]["gpus"]:
        entry.update(fields)

    assert strong_inspector([value]).require_capacity("command", strong_config(4))["admitted"]


def test_strong_uses_the_agent_whose_node_holds_the_request():
    # T13
    agents = [numa_agent("a", busy={0, 1, 4, 5}), numa_agent("b", busy={0, 1, 2, 3})]
    admitted = strong_inspector(agents).require_capacity("command", strong_config(4))
    assert admitted["admitted"] is True
    assert admitted["selected_pool"]["max_numa_node_free_slots"] == 4


@pytest.mark.parametrize("extra", [{}, {"is_single_node": False}, {"is_single_node": None}])
def test_a_strong_experiment_always_uses_one_agent(extra):
    # T14: two idle 4-slot agents (2 + 2 each) never hold 8 on one node.
    agents = [numa_agent("a", nodes=((0, 1), (2, 3))), numa_agent("b", nodes=((0, 1), (2, 3)))]
    inspector = strong_inspector(agents)

    error = refused(inspector, strong_config(8, "experiment", **extra), "experiment")
    assert error.code == "capacity_unavailable"
    assert error.retryable is False
    assert str(error) == no_agent_holds(8)
    # Without strong the experiment may span agents, which is not checked.
    plain = refused(inspector, experiment_config(8, **extra), "experiment")
    assert plain.code == "capacity_unknown"
    assert str(plain) == SPAN_UNKNOWN

    # A strong experiment that fits on no single node now waits, as a single-agent request
    # does, and never gets the may-span-agents answer.
    agents = [numa_agent("a", busy={0, 1, 4, 5}), numa_agent("b", busy={2, 3, 6, 7})]
    inspector = strong_inspector(agents)
    error = refused(inspector, strong_config(4, "experiment", **extra), "experiment")
    assert error.code == "capacity_unavailable"
    assert error.retryable is True
    assert str(error) == wait_message(4, 2)
    assert inspector.require_capacity("experiment", experiment_config(4, **extra))["admitted"]


def cpu_agent(name, slots=4):
    value = agent(name, slots=slots)
    for index, slot in value["slots"].items():
        slot["device"] = {"id": int(index), "type": "TYPE_CPU", "uuid": ""}
    value["gpuTopology"] = None
    return value


def test_cpu_agents_have_no_numa_nodes():
    # T15
    inspector = strong_inspector([cpu_agent("a"), cpu_agent("b")])

    error = refused(inspector, strong_config(2))
    assert error.code == "capacity_unavailable"
    assert error.retryable is False
    assert str(error) == NO_NODES
    explanation = inspector.resources(2, "gpu", "strong")["selected_pool"]["explanation"]
    assert "agent a has no CUDA slots" in explanation


@pytest.mark.parametrize("slots, retryable, message", [
    (5, False, no_node_holds(5)),
    (4, True, wait_message(4, 0)),
])
def test_cpu_agents_next_to_a_known_cuda_agent(slots, retryable, message):
    # T15b: everything is busy.
    cpu = cpu_agent("cpu", slots=8)
    for slot in cpu["slots"].values():
        slot["container"] = {"id": "c"}
    agents = [cpu, numa_agent("gpu-agent", busy=set(range(8)))]

    error = refused(strong_inspector(agents), strong_config(slots))
    assert error.code == "capacity_unavailable"
    assert error.retryable is retryable
    assert str(error) == message


def test_a_static_pool_without_agents_refuses_strong():
    # T16: ValidateResources gives errStrongNoNUMANodes for a static pool without agents.
    inspector = ResourceInspector(Client([pool(total=0, agents=0)], []))

    error = refused(inspector, strong_config(2))
    assert error.code == "capacity_unavailable"
    assert error.retryable is False
    assert str(error) == NO_NODES
    assert error.details["available"] == 0


def test_strong_larger_than_every_agent_does_not_suggest_soft():
    # soft cannot fit 9 slots on an 8-slot agent either.
    error = refused(strong_inspector([numa_agent()]), strong_config(9))
    assert error.code == "capacity_unavailable"
    assert error.retryable is False
    assert str(error) == no_agent_holds(9)
    assert "soft" not in str(error)


@pytest.mark.parametrize("pool_type", ["RESOURCE_POOL_TYPE_AWS", None])
def test_a_pool_that_is_not_static_waits_without_agents(pool_type):
    # T16: a provisioned pool checks its instance size itself and waits for its agents.
    empty = pool(total=0, agents=0, type=pool_type)
    if pool_type is None:
        del empty["type"]
    error = refused(ResourceInspector(Client([empty], [])), strong_config(2))
    assert error.code == "capacity_unavailable"
    assert error.retryable is True
    assert str(error) == wait_message(2, 0)


@pytest.mark.parametrize("pool_type", ["RESOURCE_POOL_TYPE_AWS", None])
@pytest.mark.parametrize("slots, message", [(5, no_node_holds(5)), (9, no_agent_holds(9))])
def test_a_pool_that_is_not_static_refuses_strong_with_its_reported_agents(
    pool_type, slots, message
):
    # The master's strongCannotFit applies to the pool's current agents whatever the pool type.
    error = refused(strong_inspector([numa_agent()], type=pool_type), strong_config(slots))
    assert error.code == "capacity_unavailable"
    assert error.retryable is False
    assert str(error) == message


def test_a_pool_that_is_not_static_waits_for_a_pending_agent():
    pending = numa_agent("pending", reason=PENDING, nodes=({"ids": range(8), "node": -1},))
    inspector = strong_inspector([pending], type="RESOURCE_POOL_TYPE_AWS")

    error = refused(inspector, strong_config(5))
    assert error.retryable is True
    assert str(error) == wait_message(5, 0)


@pytest.mark.parametrize("change", [_redacted, _duplicate_device])
def test_an_unreadable_agent_makes_strong_unknown_even_when_another_fits(change):
    # T17
    other = numa_agent("other")
    change(other)
    agents = [numa_agent("fits"), other]
    inspector = strong_inspector(agents)

    error = refused(inspector, strong_config(4))
    assert error.code == "capacity_unknown"
    assert "GPU topology of agent other" in str(error)
    selected = inspector.resources(4, "gpu", "strong")["selected_pool"]
    assert selected["max_numa_node_free_slots"] is None
    assert selected["max_numa_node_slots"] is None
    report = inspector.resources(4, None, "strong")
    assert report["candidate_pools"] == []
    assert report["alternatives"] == []


@pytest.mark.parametrize("used", [3, 5])
def test_a_used_slot_mismatch_is_unknown_for_strong_after_the_slot_count_check(used):
    # T18: n=4 is unknown; n=9 is refused from slot counts first.
    agents = [numa_agent(busy={4, 5, 6, 7})]
    inspector = strong_inspector(agents, used=used)

    error = refused(inspector, strong_config(4))
    assert error.code == "capacity_unknown"
    assert str(error) == (
        f"capacity for resource pool 'gpu' is unknown: used slots ({used}) differ from slots "
        "holding containers (4); a task may be starting or stopping"
    )
    error = refused(inspector, strong_config(9))
    assert error.code == "capacity_unavailable"
    assert error.retryable is False
    assert str(error) == no_agent_holds(9)
    selected = inspector.resources(9, "gpu", "strong")["selected_pool"]
    assert selected["available"] is False
    assert selected["max_numa_node_free_slots"] is None
    assert selected["max_numa_node_slots"] is None


def test_incomplete_agent_data_is_unknown_for_strong_without_a_refusal():
    agents = [numa_agent()]
    inspector = ResourceInspector(Client([pool(total=7)], agents))

    error = refused(inspector, strong_config(9))
    assert error.code == "capacity_unknown"
    assert "pool reports 7 slot(s) on 1 agent(s)" in str(error)


NUMA_FIELDS = {"max_numa_node_free_slots", "max_numa_node_slots"}


@pytest.mark.parametrize("slots, preference", [
    (0, "strong"), (1, "strong"), (2, None), (2, False), (2, "soft"), (4, "soft"),
])
def test_resources_without_strong_from_two_slots_match_no_preference(slots, preference):
    # T19
    agents = [numa_agent(busy={0, 1, 4, 5})]
    inspector = strong_inspector(agents)

    report = inspector.resources(slots, "gpu", preference)
    plain = inspector.resources(slots, "gpu")
    assert report["prefer_gpu_topology"] == preference
    for item in (report, plain):
        item.pop("observed_at")
        item.pop("prefer_gpu_topology")
    assert report == plain
    assert not NUMA_FIELDS & set(report["selected_pool"])
    assert report["selected_pool"]["capacity_kind"] != "slots_one_numa_node"


def test_resources_with_strong_report_both_numa_maxima():
    # T20: agent a has 2 + 1 free, agent b has 3 + 0 free on 4 + 4 slots.
    agents = [numa_agent("a", busy={0, 1, 5, 6, 7}), numa_agent("b", busy={3, 4, 5, 6, 7})]
    inspector = strong_inspector(agents, name="gpu")

    report = inspector.resources(2, "gpu", "strong")
    selected = report["selected_pool"]
    assert report["prefer_gpu_topology"] == "strong"
    assert report["available"] is True
    assert selected["capacity_kind"] == "slots_one_numa_node"
    assert selected["max_numa_node_free_slots"] == 3
    assert selected["max_numa_node_slots"] == 4
    assert selected["available_capacity"] == 3
    assert selected["explanation"] == (
        "3 GPU(s) are currently free on one NUMA node of one schedulable agent; 2 requested"
    )
    assert inspector.resources(4, "gpu", "strong")["available"] is False


@pytest.mark.parametrize("value", [True, "Soft", "off", 1, 0, {}])
def test_resources_reject_other_preferences(value):
    inspector = strong_inspector([numa_agent()])
    with pytest.raises(ValueError, match="prefer_gpu_topology must be"):
        inspector.resources(2, "gpu", value)
    with pytest.raises(ValueError, match="prefer_gpu_topology must be"):
        inspector.require_capacity("command", command_config(slots=2, prefer_gpu_topology=value))


SOFT_CASES = [
    # (pools, agents, kind, config) with the verdict compared against no preference
    ([pool(total=4, used=4)], [agent(occupied=4)], "command", command_config(slots=2)),
    ([pool(total=16, agents=2)], [agent("a", slots=8), agent("b", slots=8)],
     "experiment", experiment_config(8)),
    ([pool(total=16, agents=2)], [agent("a", slots=8), agent("b", slots=8)],
     "experiment", experiment_config(16)),
    ([pool(total=16, agents=2)], [agent("a", slots=8), agent("b", slots=8)],
     "experiment", experiment_config(16, is_single_node=True)),
    ([pool(total=4, used=2)], [agent(slots=4, occupied=1)], "command", command_config(slots=2)),
    ([pool(total=7, agents=2)], [agent("a", slots=8)], "command", command_config(slots=2)),
    ([pool(total=8)], [numa_agent(busy={0, 1, 4, 5})], "command", command_config(slots=4)),
    ([pool(total=8)], [numa_agent(busy={0, 1, 4, 5})], "shell", command_config(slots=5)),
]


def _verdict(inspector, kind, config):
    try:
        result = inspector.require_capacity(kind, config)
    except APIError as exc:
        return exc.code, exc.retryable, str(exc), exc.details
    result.pop("observed_at")
    result.pop("prefer_gpu_topology")
    return result


@pytest.mark.parametrize("pools, agents, kind, config", SOFT_CASES)
def test_soft_is_admitted_exactly_like_no_preference(pools, agents, kind, config):
    # T21
    soft = copy.deepcopy(config)
    soft["resources"]["prefer_gpu_topology"] = "soft"
    inspector = ResourceInspector(Client(pools, agents))

    assert _verdict(inspector, kind, soft) == _verdict(inspector, kind, config)


def test_every_strong_call_reads_agents_then_pools_exactly_once():
    # T22
    client = Client([numa_pool([numa_agent()])], [numa_agent()])
    inspector = ResourceInspector(client)
    expected = [("api/v1/agents", {"limit": 0}), ("api/v1/resource-pools", {"limit": 0})]

    inspector.resources(2, "gpu", "strong")
    assert client.calls == expected
    for slots in (2, 5, 9):
        client.calls.clear()
        try:
            inspector.require_capacity("command", strong_config(slots))
        except APIError:
            pass
        assert client.calls == expected


def gpu_agent(name="agent-1", pool_name="gpu", brands=("Model A",) * 4, type="TYPE_CUDA",
              occupied=0, **extra):
    value = agent(name, pool_name, slots=len(brands), occupied=occupied, **extra)
    for (index, slot), brand in zip(value["slots"].items(), brands):
        slot["device"] = {"id": int(index), "type": type, "uuid": f"GPU-{name}-{index}",
                          "brand": brand}
    return value


def pool_report(pools, agents, slots=1, pool_name="gpu", preference=None):
    report = ResourceInspector(Client(pools, agents)).resources(slots, pool_name, preference)
    return {item["resource_pool"]: item for item in report["pools"]}, report


def test_a_pool_reports_the_sorted_distinct_gpu_models_of_its_agents():
    agents = [
        gpu_agent("a", brands=("Model B", "Model A", "Model B")),
        gpu_agent("b", brands=("Model C", "Model A")),
        gpu_agent("other", "other", brands=("Model Z",)),
    ]
    pools = [pool(total=5, agents=2), pool("other", total=1)]
    by_name, report = pool_report(pools, agents)

    assert by_name["gpu"]["gpu_models"] == ["Model A", "Model B", "Model C"]
    assert by_name["other"]["gpu_models"] == ["Model Z"]
    assert report["selected_pool"]["gpu_models"] == ["Model A", "Model B", "Model C"]


def test_a_cpu_pool_reports_no_gpu_models():
    cpu = cpu_agent("cpu-agent", slots=1)
    cpu["resourcePools"] = ["cpu"]
    cpu["slots"]["0"]["device"]["brand"] = "Some CPU x 64 cores"
    pools = [pool("cpu", total=1), pool()]
    by_name, _report = pool_report(pools, [cpu, gpu_agent()])

    assert by_name["cpu"]["gpu_models"] == []
    assert by_name["gpu"]["gpu_models"] == ["Model A"]


@pytest.mark.parametrize("slot_type", ["TYPE_CUDA", "TYPE_CPU"])
def test_a_pool_without_agents_reports_unknown_gpu_models(slot_type):
    # With no agent connected nothing reports the pool's GPUs, so [] would pass a GPU pool
    # off as a CPU pool.
    empty = {**pool("empty", total=0, agents=0), "slotType": slot_type}
    by_name, _report = pool_report([empty, pool()], [gpu_agent()])

    assert by_name["empty"]["gpu_models"] is None
    # The capacity verdict is still known: no slot is free.
    assert by_name["empty"]["available"] is False
    assert by_name["gpu"]["gpu_models"] == ["Model A"]


def test_rocm_slots_are_gpus():
    agents = [gpu_agent("a", brands=("AMD",) * 2, type="TYPE_ROCM"), gpu_agent("b")]
    by_name, _report = pool_report([pool(total=6, agents=2)], agents)
    assert by_name["gpu"]["gpu_models"] == ["AMD", "Model A"]


def test_an_agent_in_two_pools_gives_its_models_to_both():
    shared = gpu_agent("shared")
    shared["resourcePools"] = ["gpu", "other"]
    by_name, _report = pool_report([pool(), pool("other")], [shared])
    assert by_name["gpu"]["gpu_models"] == by_name["other"]["gpu_models"] == ["Model A"]


def test_gpu_models_include_busy_disabled_and_draining_slots_and_agents():
    # The models describe the pool's hardware, not its free slots.
    disabled = gpu_agent("disabled", brands=("Model D",) * 2, enabled=False)
    draining = gpu_agent("draining", brands=("Model E",) * 2, occupied=1, draining=True)
    mixed = gpu_agent("mixed", brands=("Model A", "Model B", "Model C"), occupied=1)
    mixed["slots"]["1"]["enabled"] = False
    mixed["slots"]["2"]["draining"] = True
    pools = [pool(total=2, used=2, agents=3)]
    by_name, _report = pool_report(pools, [disabled, draining, mixed])

    assert by_name["gpu"]["explanation"].startswith("0 slot(s) are currently free")
    assert by_name["gpu"]["gpu_models"] == [
        "Model A", "Model B", "Model C", "Model D", "Model E",
    ]


def test_gpu_models_survive_obfuscated_devices():
    # Without the sensitive-agent permission the master hides device ids and UUIDs and the
    # topology, but keeps each device's brand.
    value = gpu_agent(gpuTopology=None)
    for slot in value["slots"].values():
        slot["device"].update({"id": -1, "uuid": "********"})
    by_name, _report = pool_report([pool()], [value])
    assert by_name["gpu"]["gpu_models"] == ["Model A"]


def test_an_excluded_gpu_is_not_a_slot_and_adds_no_model():
    value = numa_agent(nodes=((0, 1, 2, 3), (5, 6, 7)))
    for slot in value["slots"].values():
        slot["device"]["brand"] = "Model A"
    value["gpuTopology"]["gpus"].append({
        "deviceId": -1, "excluded": True, "numaNode": 1, "health": "GPU_HEALTH_OK",
        "nvmlError": "", "uuid": "GPU-excluded",
    })
    by_name, _report = pool_report([pool(total=7)], [value], slots=2, preference="strong")
    assert by_name["gpu"]["available"] is True
    assert by_name["gpu"]["gpu_models"] == ["Model A"]


def _slot_without_device(value):
    del value["slots"]["1"]["device"]


def _slot_without_type(value):
    del value["slots"]["1"]["device"]["type"]


def _gpu_without_brand(value):
    del value["slots"]["1"]["device"]["brand"]


def _gpu_with_empty_brand(value):
    value["slots"]["1"]["device"]["brand"] = ""


def _gpu_with_numeric_brand(value):
    value["slots"]["1"]["device"]["brand"] = 4090


@pytest.mark.parametrize("change", [
    _slot_without_device, _slot_without_type, _gpu_without_brand, _gpu_with_empty_brand,
    _gpu_with_numeric_brand,
])
def test_an_unreadable_gpu_slot_gives_unknown_models_not_a_partial_list(change):
    value = gpu_agent()
    change(value)
    by_name, _report = pool_report([pool()], [value])
    assert by_name["gpu"]["gpu_models"] is None
    # Capacity does not depend on the models.
    assert by_name["gpu"]["available"] is True


def test_a_cpu_slot_without_a_brand_still_gives_known_models():
    value = cpu_agent("cpu-agent", slots=1)
    by_name, _report = pool_report([pool(total=1)], [value])
    assert by_name["gpu"]["gpu_models"] == []


@pytest.mark.parametrize("fields", [
    {"numAgents": 2},
    {"slotsAvailable": 8},
    {"numAgents": None},
])
def test_agents_that_do_not_match_the_pool_give_unknown_models(fields):
    by_name, _report = pool_report([{**pool(), **fields}], [gpu_agent()])
    assert by_name["gpu"]["available"] is None
    assert by_name["gpu"]["gpu_models"] is None


def test_a_used_slot_mismatch_keeps_the_models():
    by_name, _report = pool_report([pool(used=1)], [gpu_agent()], slots=2)
    assert by_name["gpu"]["available"] is None
    assert by_name["gpu"]["gpu_models"] == ["Model A"]


def test_a_long_gpu_model_name_is_truncated():
    by_name, _report = pool_report([pool(total=1)], [gpu_agent(brands=("M" * 300,))])
    assert by_name["gpu"]["gpu_models"] == ["M" * 256]


@pytest.mark.parametrize("raw, expected", [
    ("  48 cores, 512 GB RAM per agent\n", "48 cores, 512 GB RAM per agent"),
    ("", None),
    ("   ", None),
    (None, None),
    (42, None),
    ("x" * 5000, "x" * 4096),
])
def test_a_pool_reports_its_description_as_compute_usage_does(raw, expected):
    value = pool()
    value["description"] = raw
    by_name, report = pool_report([value], [gpu_agent()])
    assert by_name["gpu"]["description"] == expected
    assert report["selected_pool"]["description"] == expected


def test_a_pool_without_a_description_field_reports_null():
    by_name, _report = pool_report([pool()], [gpu_agent()])
    assert by_name["gpu"]["description"] is None


@pytest.mark.parametrize("slots, preference", [(0, None), (1, None), (2, "strong")])
def test_every_capacity_kind_reports_the_pool_facts(slots, preference):
    value = numa_agent()
    for slot in value["slots"].values():
        slot["device"]["brand"] = "Model A"
    raw = numa_pool([value])
    raw["description"] = "described"
    by_name, _report = pool_report([raw], [value], slots=slots, preference=preference)
    assert by_name["gpu"]["description"] == "described"
    assert by_name["gpu"]["gpu_models"] == ["Model A"]


def test_admission_returns_the_pool_facts_with_two_get_requests_only():
    raw = pool()
    raw["description"] = "described"
    client = Client([raw], [gpu_agent()])
    result = ResourceInspector(client).require_capacity("command", command_config(slots=2))

    assert result["admitted"] is True
    assert result["selected_pool"]["description"] == "described"
    assert result["selected_pool"]["gpu_models"] == ["Model A"]
    assert client.calls == [
        ("api/v1/agents", {"limit": 0}), ("api/v1/resource-pools", {"limit": 0}),
    ]


def test_the_pool_facts_do_not_change_the_verdict():
    plain = [agent(occupied=2)]
    described = [gpu_agent(brands=("Model A",) * 4, occupied=2)]
    raw = pool(used=2)
    with_description = {**raw, "description": "described"}
    for slots in (1, 2, 3):
        config = command_config(slots=slots)
        first = _verdict(ResourceInspector(Client([raw], plain)), "command", config)
        second = _verdict(
            ResourceInspector(Client([with_description], described)), "command", config
        )
        if isinstance(first, dict):
            for item in (first, second):
                for key in ("description", "gpu_models", "per_agent_free_gpus_by_model"):
                    item["selected_pool"].pop(key)
                    for entry in item["pools"]:
                        entry.pop(key, None)
        assert first == second


# Requests no agent can ever hold (ValidateResources) and pools the account may not use.


def oversized(kind, slots, **resources):
    return experiment_config(slots, **resources) if kind == "experiment" else command_config(
        slots=slots, **resources
    )


@pytest.mark.parametrize("kind", ["command", "shell"])
def test_a_single_agent_task_larger_than_every_agent_is_refused_as_the_master_does(kind):
    target = ResourceInspector(Client([pool(total=4, agents=2)], [agent("a", slots=2),
                                                                  agent("b", slots=2)]))
    error = refused(target, oversized(kind, 3), kind)

    assert error.code == "capacity_unavailable" and error.retryable is False
    assert str(error) == no_agent_holds(3)


def test_a_single_node_experiment_larger_than_every_agent_is_refused():
    target = ResourceInspector(Client([pool(total=4, agents=2)], [agent("a", slots=2),
                                                                  agent("b", slots=2)]))
    error = refused(target, oversized("experiment", 3, is_single_node=True), "experiment")

    assert error.retryable is False and str(error) == no_agent_holds(3)


@pytest.mark.parametrize("kind", ["generic", "experiment"])
def test_a_task_that_may_span_agents_is_not_refused_for_its_size(kind):
    # The master only warns about these (CurrentSlotsExceeded); they queue.
    target = ResourceInspector(Client([pool(total=4, agents=2)], [agent("a", slots=2),
                                                                  agent("b", slots=2)]))
    error = refused(target, oversized(kind, 3), kind)

    if kind == "generic":
        assert error.code == "capacity_unavailable" and error.retryable is True
    else:
        assert error.code == "capacity_unknown"
    assert "has 3 slots; request fewer slots" not in str(error)


@pytest.mark.parametrize(("per_instance", "retryable"), [(2, False), (4, True)])
def test_a_provisioned_pool_is_judged_by_its_slots_per_instance(per_instance, retryable):
    empty = {
        **pool(total=0, agents=0, type="RESOURCE_POOL_TYPE_AWS"), "slotsPerAgent": per_instance
    }
    error = refused(ResourceInspector(Client([empty], [])), command_config(slots=4))

    assert error.code == "capacity_unavailable" and error.retryable is retryable
    if not retryable:
        assert str(error) == no_agent_holds(4)


@pytest.mark.parametrize(("per_instance", "retryable"), [(2, False), (4, True)])
def test_strong_in_a_provisioned_pool_is_judged_by_its_slots_per_instance(per_instance, retryable):
    empty = {
        **pool(total=0, agents=0, type="RESOURCE_POOL_TYPE_AWS"), "slotsPerAgent": per_instance
    }
    error = refused(ResourceInspector(Client([empty], [])), strong_config(4))

    assert error.retryable is retryable
    if not retryable:
        assert str(error) == no_node_holds(4)


@pytest.mark.parametrize("kind", ["command", "shell", "generic", "experiment"])
def test_a_pool_the_account_may_not_use_is_refused_with_permission_denied(kind):
    restricted = {**pool(), "usable": False}
    target = ResourceInspector(Client([restricted], [agent()]))
    error = refused(target, oversized(kind, 1), kind)

    assert error.code == "permission_denied" and error.retryable is False
    assert error.details["resource_pool"] == "gpu"
    assert str(error) == "this account may not use resource pool 'gpu': the pool is restricted"


def test_a_pool_the_account_may_not_use_is_no_candidate():
    pools = [{**pool(), "usable": False}, pool("open")]
    agents = [agent(), agent("b", pool_name="open")]
    report = ResourceInspector(Client(pools, agents)).resources(1)
    by_name = {item["resource_pool"]: item for item in report["pools"]}

    assert by_name["gpu"]["usable"] is False and by_name["gpu"]["available"] is False
    assert by_name["gpu"]["explanation"] == (
        "this account may not use resource pool gpu: the pool is restricted"
    )
    assert by_name["open"]["usable"] is True
    assert report["candidate_pools"] == ["open"]


def test_a_pool_without_the_usable_field_is_usable():
    assert ResourceInspector(Client([pool()], [agent()])).resources(1, "gpu")["selected_pool"][
        "usable"
    ] is True


# GetAgents fields as the master's gateway encodes them (JSONPb with EmitDefaults): int64 bytes
# are strings, a reading without a sample is null.
GATEWAY_GPU_MEMORY = """{
  "agents": [{"id": "node01", "gpuTopology": {"gpus": [
    {"deviceId": 0, "uuid": "GPU-a", "excluded": false, "memory": {
      "total": {"bytes": "51527024640", "sampledAt": "2026-11-17T12:57:05.742Z"},
      "used": {"bytes": "0", "sampledAt": "2026-11-17T12:57:05.742Z"},
      "free": null, "reserved": null}},
    {"deviceId": 1, "uuid": "GPU-b", "excluded": false,
     "memory": {"total": null, "used": null, "free": null, "reserved": null}},
    {"deviceId": -1, "uuid": "GPU-x", "excluded": true, "memory": {
      "total": null, "used": null,
      "free": {"bytes": "1048576", "sampledAt": "2026-11-17T12:57:06Z"}, "reserved": null}}
  ]}}],
  "gpuMemoryQueriedAt": "2026-11-17T12:57:20Z"
}"""


def gpu_memory_agent(occupied=0, pool_name="gpu"):
    import json

    measured = json.loads(GATEWAY_GPU_MEMORY)
    value = agent("node01", pool_name=pool_name, slots=2, occupied=occupied)
    for index, uuid in enumerate(("GPU-a", "GPU-b")):
        value["slots"][str(index)]["device"] = {
            "id": index, "brand": "NVIDIA RTX 6000 Ada Generation", "uuid": uuid, "type": "TYPE_CUDA",
        }
    value["gpuTopology"] = measured["agents"][0]["gpuTopology"]
    return value, measured["gpuMemoryQueriedAt"]


class MemoryClient(Client):
    def __init__(self, pools, agents, queried_at):
        super().__init__(pools, agents)
        self.queried_at = queried_at

    def _get(self, endpoint, params=None):
        value = super()._get(endpoint, params)
        if endpoint == "api/v1/agents" and params.get("includeGpuMemory") == "true":
            value = dict(value, gpuMemoryQueriedAt=self.queried_at)
        return value


def test_gpu_memory_comes_from_the_same_agents_request():
    measured, queried_at = gpu_memory_agent()
    client = MemoryClient([pool(total=2)], [measured], queried_at)

    report = ResourceInspector(client).resources(1, "gpu", include_gpu_memory=True)

    assert client.calls == [
        ("api/v1/agents", {"limit": 0, "includeGpuMemory": "true"}),
        ("api/v1/resource-pools", {"limit": 0}),
    ]
    model = "NVIDIA RTX 6000 Ada Generation"
    assert report["gpu_memory"] == {
        "queried_at": "2026-11-17T12:57:20Z",
        "gpus": [
            {
                "agent_id": "node01", "uuid": "GPU-a", "device_id": 0, "model": model,
                "excluded": False,
                "total": {"bytes": 51527024640, "sampled_at": "2026-11-17T12:57:05.742Z"},
            },
            {
                "agent_id": "node01", "uuid": "GPU-b", "device_id": 1, "model": model,
                "excluded": False, "total": None,
            },
            {
                "agent_id": "node01", "uuid": "GPU-x", "device_id": -1, "model": None,
                "excluded": True, "total": None,
            },
        ],
    }


def test_gpu_memory_is_not_requested_by_default():
    measured, queried_at = gpu_memory_agent()
    client = MemoryClient([pool(total=2)], [measured], queried_at)

    report = ResourceInspector(client).resources(1, "gpu")

    assert "gpu_memory" not in report
    assert client.calls[0] == ("api/v1/agents", {"limit": 0})


def test_legacy_gpu_usage_is_omitted_even_for_a_busy_slot():
    measured, queried_at = gpu_memory_agent(occupied=2)
    client = MemoryClient([pool(total=2, used=2)], [measured], queried_at)

    report = ResourceInspector(client).resources(1, "gpu", include_gpu_memory=True)

    assert report["available"] is False
    assert "used" not in report["gpu_memory"]["gpus"][0]


def test_gpu_memory_of_other_pools_is_left_out():
    measured, queried_at = gpu_memory_agent(pool_name="other")
    client = MemoryClient([pool(total=2), pool("other", total=2)], [measured], queried_at)

    assert ResourceInspector(client).resources(
        1, "gpu", include_gpu_memory=True
    )["gpu_memory"]["gpus"] == []
    assert len(ResourceInspector(client).resources(
        1, None, include_gpu_memory=True
    )["gpu_memory"]["gpus"]) == 3


def test_a_master_without_gpu_memory_is_unsupported_not_unmeasured():
    # An older master ignores includeGpuMemory and answers without gpuMemoryQueriedAt.
    measured, _ = gpu_memory_agent()
    for gpu in measured["gpuTopology"]["gpus"]:
        gpu.pop("memory")
    client = Client([pool(total=2)], [measured])

    with pytest.raises(APIError) as caught:
        ResourceInspector(client).resources(1, "gpu", include_gpu_memory=True)

    assert caught.value.code == "unsupported"


def test_a_failed_gpu_memory_read_fails_the_request():
    error = APIError("the GPU memory query failed", code=503)
    client = Client([pool(total=2)], [], error=error)

    with pytest.raises(APIError) as caught:
        ResourceInspector(client).resources(1, "gpu", include_gpu_memory=True)

    assert caught.value is error
    assert client.calls == [("api/v1/agents", {"limit": 0, "includeGpuMemory": "true"})]


@pytest.mark.parametrize(
    "reading",
    [
        {"bytes": "-1", "sampledAt": "2026-11-17T12:57:05Z"},
        {"bytes": "1.5", "sampledAt": "2026-11-17T12:57:05Z"},
        {"bytes": True, "sampledAt": "2026-11-17T12:57:05Z"},
        {"bytes": "10"},
        {"sampledAt": "2026-11-17T12:57:05Z"},
        "10",
    ],
)
def test_a_malformed_gpu_memory_reading_is_an_invalid_response(reading):
    measured, queried_at = gpu_memory_agent()
    measured["gpuTopology"]["gpus"][0]["memory"]["total"] = reading
    client = MemoryClient([pool(total=2)], [measured], queried_at)

    with pytest.raises(APIError) as caught:
        ResourceInspector(client).resources(1, "gpu", include_gpu_memory=True)

    assert caught.value.code == "invalid_response"


def test_include_gpu_memory_must_be_a_boolean():
    with pytest.raises(ValueError):
        ResourceInspector(Client([], [])).resources(1, None, include_gpu_memory="yes")


# GpuPower as the gateway encodes it: watts are JSON numbers, a reading without a sample is null.
GATEWAY_GPU_POWER = {
    "GPU-a": {
        "draw": {"watts": 221.4, "sampledAt": "2026-11-17T12:57:05.742Z"},
        "limit": {"watts": 250, "sampledAt": "2026-11-17T12:57:05.742Z"},
        "maxLimit": {"watts": 350, "sampledAt": "2026-11-17T12:57:05.742Z"},
        "defaultLimit": {"watts": 300, "sampledAt": "2026-11-17T12:57:05.742Z"},
        "enforcedLimit": None,
    },
    "GPU-b": {
        "draw": {"watts": 0, "sampledAt": "2026-11-17T12:57:05.742Z"},
        "limit": None, "defaultLimit": None, "enforcedLimit": None,
    },
    "GPU-x": {"draw": None, "limit": None, "defaultLimit": None, "enforcedLimit": None},
}


class ReadingsClient(Client):
    """A master that answers each requested reading group with its marker."""

    def __init__(self, pools, agents, queried_at, groups=("memory", "power")):
        super().__init__(pools, agents)
        self.queried_at = queried_at
        self.groups = groups

    def _get(self, endpoint, params=None):
        value = super()._get(endpoint, params)
        if endpoint == "api/v1/agents":
            value = dict(value)
            if params.get("includeGpuMemory") == "true" and "memory" in self.groups:
                value["gpuMemoryQueriedAt"] = self.queried_at
            if params.get("includeGpuPower") == "true" and "power" in self.groups:
                value["gpuPowerQueriedAt"] = self.queried_at
        return value


def gpu_power_agent(occupied=0):
    import copy as _copy

    measured, queried_at = gpu_memory_agent(occupied=occupied)
    for gpu in measured["gpuTopology"]["gpus"]:
        gpu["power"] = _copy.deepcopy(GATEWAY_GPU_POWER[gpu["uuid"]])
    return measured, queried_at


def test_gpu_memory_and_power_come_from_one_agents_request():
    measured, queried_at = gpu_power_agent()
    client = ReadingsClient([pool(total=2)], [measured], queried_at)

    report = ResourceInspector(client).resources(
        1, "gpu", include_gpu_memory=True, include_gpu_power=True
    )

    assert client.calls == [
        ("api/v1/agents", {"limit": 0, "includeGpuMemory": "true", "includeGpuPower": "true"}),
        ("api/v1/resource-pools", {"limit": 0}),
    ]
    assert len(report["gpu_memory"]["gpus"]) == 3
    model = "NVIDIA RTX 6000 Ada Generation"
    at = "2026-11-17T12:57:05.742Z"
    assert report["gpu_power"] == {
        "queried_at": "2026-11-17T12:57:20Z",
        "gpus": [
            {
                "agent_id": "node01", "uuid": "GPU-a", "device_id": 0, "model": model,
                "excluded": False,
                "limit": {"watts": 250, "sampled_at": at},
                "max_limit": {"watts": 350, "sampled_at": at},
            },
            {
                "agent_id": "node01", "uuid": "GPU-b", "device_id": 1, "model": model,
                "excluded": False, "limit": None, "max_limit": None,
            },
            {
                "agent_id": "node01", "uuid": "GPU-x", "device_id": -1, "model": None,
                "excluded": True, "limit": None, "max_limit": None,
            },
        ],
    }


def test_gpu_power_alone_leaves_out_gpu_memory():
    measured, queried_at = gpu_power_agent()
    client = ReadingsClient([pool(total=2)], [measured], queried_at)

    report = ResourceInspector(client).resources(1, "gpu", include_gpu_power=True)

    assert client.calls[0] == ("api/v1/agents", {"limit": 0, "includeGpuPower": "true"})
    assert "gpu_memory" not in report
    assert report["gpu_power"]["gpus"][0]["limit"]["watts"] == 250


def test_a_master_with_memory_but_without_power_is_unsupported():
    measured, queried_at = gpu_power_agent()
    client = ReadingsClient([pool(total=2)], [measured], queried_at, groups=("memory",))

    with pytest.raises(APIError) as caught:
        ResourceInspector(client).resources(
            1, "gpu", include_gpu_memory=True, include_gpu_power=True
        )

    assert caught.value.code == "unsupported"
    assert "power" in str(caught.value)


def test_old_master_does_not_expose_draw_or_substitute_a_default_for_maximum():
    measured, queried_at = gpu_power_agent()
    del measured["gpuTopology"]["gpus"][0]["power"]["maxLimit"]
    client = ReadingsClient([pool(total=2)], [measured], queried_at)
    report = ResourceInspector(client).resources(include_gpu_power=True)
    gpu = report["gpu_power"]["gpus"][0]
    assert gpu["max_limit"] is None and gpu["limit"]["watts"] == 250
    assert not {"draw", "default_limit", "enforced_limit"}.intersection(gpu)


def test_power_limits_do_not_make_a_busy_slot_available():
    measured, queried_at = gpu_power_agent(occupied=2)
    client = ReadingsClient([pool(total=2, used=2)], [measured], queried_at)

    report = ResourceInspector(client).resources(1, "gpu", include_gpu_power=True)

    assert report["available"] is False


@pytest.mark.parametrize(
    "reading",
    [
        {"watts": -1, "sampledAt": "2026-11-17T12:57:05Z"},
        {"watts": "250", "sampledAt": "2026-11-17T12:57:05Z"},
        {"watts": True, "sampledAt": "2026-11-17T12:57:05Z"},
        {"watts": float("inf"), "sampledAt": "2026-11-17T12:57:05Z"},
        {"watts": 250},
        {"sampledAt": "2026-11-17T12:57:05Z"},
        250,
    ],
)
def test_a_malformed_gpu_power_reading_is_an_invalid_response(reading):
    measured, queried_at = gpu_power_agent()
    measured["gpuTopology"]["gpus"][0]["power"]["limit"] = reading
    client = ReadingsClient([pool(total=2)], [measured], queried_at)

    with pytest.raises(APIError) as caught:
        ResourceInspector(client).resources(1, "gpu", include_gpu_power=True)

    assert caught.value.code == "invalid_response"


def test_include_gpu_power_must_be_a_boolean():
    with pytest.raises(ValueError):
        ResourceInspector(Client([], [])).resources(1, None, include_gpu_power=1)
