"""Per-job privacy/sharing support across API client, profile, and compute service."""

from __future__ import annotations

import copy
import json
import uuid

import pytest
import requests

import determined_compute.compute.service as service_module
from determined_compute.compute import (
    APIError,
    ComputeProfile,
    ComputeService,
    ConflictError,
    SubmissionUncertainError,
    ValidationError,
)
from determined_compute.core.api_client import DeterminedAPIClient


COMMAND_ID = "12345678-1234-5678-9234-567812345678"
GENERIC_ID = "3f1c2b8e-1111-4c7a-9d55-0123456789ab"
JOB_ID = "99999999-1111-4222-8333-444444444444"


class Response:
    def __init__(self, payload=None, status=200, text=None):
        self.payload = payload
        self.status_code = status
        if text is not None:
            self.text = text
        else:
            self.text = "" if payload is None else json.dumps(payload)
        self.content = self.text.encode()
        self.reason = "error"

    def json(self):
        if self.payload is None:
            raise ValueError("no json")
        return self.payload


def api_client():
    return DeterminedAPIClient("master:8080", api_token="token")


def policy_payload(*, title_allowed=True, logs_allowed=True, config_allowed=True,
                   title_new=True, logs_new=True, config_new=True):
    return {
        "rules": [
            {
                "kind": "JOB_CONTENT_KIND_TITLE",
                "sharingAllowed": title_allowed,
                "newJobAudience": {"allUsers": title_new},
            },
            {
                "kind": "JOB_CONTENT_KIND_LOGS",
                "sharingAllowed": logs_allowed,
                "newJobAudience": {"allUsers": logs_new},
            },
            {
                "kind": "JOB_CONTENT_KIND_RESOURCES",
                "sharingAllowed": True,
                "newJobAudience": {"allUsers": True},
            },
            {
                "kind": "JOB_CONTENT_KIND_CONFIG",
                "sharingAllowed": config_allowed,
                "newJobAudience": {"allUsers": config_new},
            },
        ]
    }


def make_profile(sharing=None):
    defaults = {"image": "registry/image:stable", "pool": "gpu", "slots": 1}
    if sharing is not None:
        defaults["sharing"] = sharing
    return ComputeProfile.from_dict(
        {
            "mounts": [{"host_path": "/shared/host", "container_path": "/shared/container"}],
            "defaults": defaults,
        }
    )


def base_request(**overrides):
    req = {
        "kind": "command",
        "name": "eval-run",
        "command": "python eval.py",
        "workdir": "/shared/container/work",
        "output_dir": "/shared/container/out",
        "allow_queue": True,
    }
    req.update(overrides)
    return req


def marker_of(config):
    return next(
        item.partition("=")[2]
        for item in config["environment"]["environment_variables"]
        if item.startswith("COMPUTE_SUBMISSION_MARKER=")
    )


class FakeClient:
    api_url = "https://det.example.test"

    def __init__(self):
        self.user = {"id": "7", "username": "alice"}
        self.calls = []
        self.entities = {}
        self.policy = {
            "title": {"sharing_allowed": True, "new_job_shared": True},
            "logs": {"sharing_allowed": True, "new_job_shared": True},
            "config": {"sharing_allowed": True, "new_job_shared": True},
            "resources": {"sharing_allowed": True, "new_job_shared": True},
        }
        self.policy_error = None
        self.sharing_by_job = {}
        self.patch_error = None
        self.launch_error = None
        self.include_job_id_on_launch = True
        self.include_job_id_on_get = True

    def get_current_user(self):
        self.calls.append(("get_current_user",))
        return dict(self.user)

    def require_generic_task_list(self):
        self.calls.append(("require_generic_task_list",))

    def get_job_privacy_policy(self):
        self.calls.append(("get_job_privacy_policy",))
        if self.policy_error is not None:
            raise self.policy_error
        return copy.deepcopy(self.policy)

    def get_job_sharing(self, job_id):
        self.calls.append(("get_job_sharing", job_id))
        sharing = self.sharing_by_job.get(
            job_id,
            {"title": True, "logs": True, "config": True, "resources": True, "updated_by": None, "updated_at": None},
        )
        return {"sharing": copy.deepcopy(sharing), "policy": copy.deepcopy(self.policy)}

    def patch_job_sharing(self, job_id, *, title=None, logs=None, config=None, resources=None):
        self.calls.append(("patch_job_sharing", job_id, title, logs, config))
        if self.patch_error is not None:
            raise self.patch_error
        current = copy.deepcopy(
            self.sharing_by_job.get(
                job_id,
                {"title": True, "logs": True, "config": True, "resources": True, "updated_by": None, "updated_at": None},
            )
        )
        if title is not None:
            current["title"] = title
        if logs is not None:
            current["logs"] = logs
        if config is not None:
            current["config"] = config
        if resources is not None:
            current["resources"] = resources
        current["updated_by"] = 7
        current["updated_at"] = "2026-11-29T00:00:00Z"
        self.sharing_by_job[job_id] = current
        return copy.deepcopy(current)

    def _create(self, kind, config):
        number = len(self.entities) + 1
        remote_id = str(number) if kind == "experiment" else str(uuid.UUID(int=number))
        job_id = str(uuid.UUID(int=1000 + number))
        entity = {
            "id": number if kind == "experiment" else remote_id,
            "userId": 7,
            "username": "alice",
            "state": "STATE_ACTIVE" if kind in {"experiment", "generic"} else "QUEUED",
            "resourcePool": config["resources"]["resource_pool"],
            "submissionMarker": marker_of(config),
        }
        if self.include_job_id_on_get:
            entity["jobId"] = job_id
        for field in ("name", "description"):
            if field in config:
                entity[field] = config[field]
        self.entities[(kind, remote_id)] = entity
        return remote_id, job_id, entity

    def launch_task(self, kind, config, options=None):
        self.calls.append(("launch_task", kind))
        remote_id, _job_id, entity = self._create(kind, config)
        if self.launch_error is not None:
            err = self.launch_error
            self.launch_error = None
            raise err
        if kind == "generic":
            # Matches CreateGenericTaskResponse, which returns only taskId and warnings.
            return {"id": remote_id, "warnings": []}
        result = copy.deepcopy(entity)
        result.pop("submissionMarker", None)
        if not self.include_job_id_on_launch:
            result.pop("jobId", None)
        return result

    def get_task(self, kind, remote_id):
        self.calls.append(("get_task", kind, remote_id))
        if (kind, remote_id) not in self.entities:
            raise APIError(f"404 {kind} not found", code=404)
        return copy.deepcopy(self.entities[(kind, remote_id)])

    def list_remote_tasks(self, kind, *, user_id, limit, offset, states=None):
        owned = [
            {k: v for k, v in entity.items() if k != "submissionMarker"}
            for (entity_kind, _id), entity in reversed(list(self.entities.items()))
            if entity_kind == kind and str(entity.get("userId")) == user_id
        ]
        return {
            "tasks": owned[offset : offset + limit],
            "pagination": {"limit": limit, "offset": offset, "total": len(owned)},
        }


# --- API client tests ---


def test_client_get_job_privacy_policy_parses_rules_and_proto3_empty_audience(monkeypatch):
    payload = policy_payload(title_allowed=True, logs_allowed=True, config_allowed=False)
    payload["rules"][1]["newJobAudience"] = {}  # proto3 omitted false -> False
    payload["rules"][3]["newJobAudience"] = {"allUsers": False}
    monkeypatch.setattr(requests, "get", lambda *a, **k: Response(payload))

    policy = api_client().get_job_privacy_policy()

    assert policy == {
        "title": {"sharing_allowed": True, "new_job_shared": True},
        "logs": {"sharing_allowed": True, "new_job_shared": False},
        "config": {"sharing_allowed": False, "new_job_shared": False},
        "resources": {"sharing_allowed": True, "new_job_shared": True},
    }


@pytest.mark.parametrize("status", [404, 405, 501])
def test_client_get_job_privacy_policy_unsupported_on_older_master(monkeypatch, status):
    monkeypatch.setattr(requests, "get", lambda *a, **k: Response({"message": "Not Found"}, status))
    with pytest.raises(APIError) as caught:
        api_client().get_job_privacy_policy()
    assert caught.value.code == "unsupported"
    assert caught.value.retryable is False


@pytest.mark.parametrize(
    "bad_payload",
    [
        {},
        {"rules": "not-a-list"},
        {"rules": [{"kind": "JOB_CONTENT_KIND_TITLE", "sharingAllowed": True, "newJobAudience": {"allUsers": True}}]},
        {
            "rules": [
                {"kind": "JOB_CONTENT_KIND_TITLE", "sharingAllowed": True, "newJobAudience": {"allUsers": True}},
                {"kind": "JOB_CONTENT_KIND_TITLE", "sharingAllowed": True, "newJobAudience": {"allUsers": True}},
                {"kind": "JOB_CONTENT_KIND_CONFIG", "sharingAllowed": True, "newJobAudience": {"allUsers": True}},
            ]
        },
        {
            "rules": [
                {"kind": "JOB_CONTENT_KIND_TITLE", "sharingAllowed": "yes", "newJobAudience": {"allUsers": True}},
                {"kind": "JOB_CONTENT_KIND_LOGS", "sharingAllowed": True, "newJobAudience": {"allUsers": True}},
                {"kind": "JOB_CONTENT_KIND_CONFIG", "sharingAllowed": True, "newJobAudience": {"allUsers": True}},
            ]
        },
        {
            "rules": [
                {"kind": "JOB_CONTENT_KIND_TITLE", "sharingAllowed": True},
                {"kind": "JOB_CONTENT_KIND_LOGS", "sharingAllowed": True, "newJobAudience": {"allUsers": True}},
                {"kind": "JOB_CONTENT_KIND_CONFIG", "sharingAllowed": True, "newJobAudience": {"allUsers": True}},
            ]
        },
    ],
)
def test_client_get_job_privacy_policy_rejects_malformed(monkeypatch, bad_payload):
    monkeypatch.setattr(requests, "get", lambda *a, **k: Response(bad_payload))
    with pytest.raises(APIError) as caught:
        api_client().get_job_privacy_policy()
    assert caught.value.code == "invalid_response"


def test_client_get_job_sharing_parses_all_states_including_legacy_null(monkeypatch):
    seen = []

    def get(url, **kwargs):
        seen.append(url)
        return Response(
            {
                "sharing": {
                    "title": {"allUsers": False},
                    "logs": {},
                    "config": None,
                    "resources": {"allUsers": True},
                    "updatedBy": 7,
                    "updatedAt": "2026-11-29T01:02:03Z",
                },
                **policy_payload(),
            }
        )

    monkeypatch.setattr(requests, "get", get)
    result = api_client().get_job_sharing("job/with space")

    assert seen == ["http://master:8080/api/v1/jobs/job%2Fwith%20space/sharing"]
    assert result["sharing"] == {
        "title": False,
        "logs": False,
        "config": None,
        "resources": True,
        "updated_by": 7,
        "updated_at": "2026-11-29T01:02:03Z",
    }
    assert set(result["policy"]) == {"title", "logs", "config", "resources"}


@pytest.mark.parametrize(
    ("status", "body", "expected_code"),
    [
        (501, {"message": "Not Implemented"}, "unsupported"),
        (501, {"code": 12, "message": "Not Implemented"}, "unsupported"),
        (405, {"message": "Method Not Allowed"}, "unsupported"),
        (404, {"message": "Not Found"}, "unsupported"),
        # Real missing job from Determined 0.44.0 (gRPC NotFound = code 5) stays not-found.
        (404, {"code": 5, "message": 'not found: job "j1" not found'}, 5),
        (404, {"message": 'job "j1" not found'}, 404),
    ],
)
def test_client_get_and_patch_job_sharing_distinguish_unsupported_from_missing_job(
    monkeypatch, status, body, expected_code
):
    monkeypatch.setattr(requests, "get", lambda *a, **k: Response(body, status))
    with pytest.raises(APIError) as get_caught:
        api_client().get_job_sharing(JOB_ID)
    assert get_caught.value.code == expected_code

    monkeypatch.setattr(requests, "patch", lambda *a, **k: Response(body, status))
    with pytest.raises(APIError) as patch_caught:
        api_client().patch_job_sharing(JOB_ID, title=False)
    assert patch_caught.value.code == expected_code


def test_client_patch_job_sharing_sends_only_specified_fields(monkeypatch):
    sent = []

    def patch(url, **kwargs):
        sent.append((url, kwargs["json"], kwargs["allow_redirects"]))
        return Response(
            {
                "sharing": {
                    "title": {"allUsers": False},
                    "logs": {"allUsers": True},
                    "config": {"allUsers": False},
                    "resources": {"allUsers": False},
                    "updatedBy": 7,
                    "updatedAt": "2026-11-29T00:00:00Z",
                }
            }
        )

    monkeypatch.setattr(requests, "patch", patch)
    result = api_client().patch_job_sharing(JOB_ID, title=False, config=False, resources=False)

    assert sent == [
        (
            f"http://master:8080/api/v1/jobs/{JOB_ID}/sharing",
            {"title": {"allUsers": False}, "config": {"allUsers": False}, "resources": {"allUsers": False}},
            False,
        )
    ]
    assert result == {
        "title": False,
        "logs": True,
        "config": False,
        "resources": False,
        "updated_by": 7,
        "updated_at": "2026-11-29T00:00:00Z",
    }


@pytest.mark.parametrize("patch", [{"logs": False}, {"resources": False}])
def test_three_rule_master_is_unsupported_before_patch(monkeypatch, patch):
    payload = policy_payload()
    payload["rules"] = [r for r in payload["rules"] if r["kind"] != "JOB_CONTENT_KIND_RESOURCES"]
    payload["sharing"] = {"title": None, "logs": None, "config": None}
    monkeypatch.setattr(requests, "get", lambda *a, **k: Response(payload))
    monkeypatch.setattr(requests, "patch", lambda *a, **k: pytest.fail("unexpected PATCH"))
    service = ComputeService(api_client(), make_profile())
    monkeypatch.setattr(service, "_owned", lambda kind, rid: (kind, rid, {"jobId": JOB_ID}))
    with pytest.raises(APIError) as read:
        service.get_sharing("command", COMMAND_ID)
    assert read.value.code == "unsupported"
    with pytest.raises(APIError) as write:
        service.set_sharing("command", COMMAND_ID, **patch)
    assert write.value.code == "unsupported"


def test_client_job_sharing_requires_resources_but_accepts_explicit_null(monkeypatch):
    sharing = {"title": None, "logs": None, "config": None}
    payload = {**policy_payload(), "sharing": sharing}
    monkeypatch.setattr(requests, "get", lambda *a, **k: Response(payload))
    with pytest.raises(APIError) as caught:
        api_client().get_job_sharing(JOB_ID)
    assert caught.value.code == "invalid_response"
    sharing["resources"] = None
    assert api_client().get_job_sharing(JOB_ID)["sharing"]["resources"] is None


@pytest.mark.parametrize(
    ("patch", "reply"),
    [
        ({"logs": False}, {}),
        ({"resources": False}, {}),
        ({"resources": False}, {"resources": None}),
        ({"resources": False}, {"resources": {}}),
        ({"resources": False}, {"resources": {"allUsers": True}}),
        ({"logs": True, "resources": False}, {"resources": {"allUsers": False}}),
    ],
)
def test_client_patch_requires_confirmation_for_each_change(monkeypatch, patch, reply):
    sharing = {"title": None, "logs": {"allUsers": False}, "config": None, **reply}
    monkeypatch.setattr(requests, "patch", lambda *a, **k: Response({"sharing": sharing}))
    with pytest.raises(SubmissionUncertainError) as caught:
        api_client().patch_job_sharing(JOB_ID, **patch)
    assert caught.value.code == "submission_uncertain"
    assert not caught.value.retryable


def test_client_patch_job_sharing_validates_before_sending(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("no request may be sent")

    monkeypatch.setattr(requests, "patch", fail)
    c = api_client()
    with pytest.raises(ValueError, match="job_id"):
        c.patch_job_sharing("", title=False)
    with pytest.raises(ValueError, match="at least one"):
        c.patch_job_sharing(JOB_ID)
    with pytest.raises(ValueError, match="boolean"):
        c.patch_job_sharing(JOB_ID, title=0)  # type: ignore[arg-type]


def test_client_patch_job_sharing_malformed_200_is_uncertain(monkeypatch):
    monkeypatch.setattr(requests, "patch", lambda *a, **k: Response({"sharing": "bad"}))
    with pytest.raises(SubmissionUncertainError):
        api_client().patch_job_sharing(JOB_ID, title=False)


# --- ComputeProfile defaults.sharing tests ---


def test_profile_sharing_is_disabled_by_default():
    profile = make_profile()
    assert profile.default_sharing is None
    assert profile.sharing_defaults() is None

    explicit_null = ComputeProfile.from_dict(
        {
            "mounts": [{"host_path": "/shared/host", "container_path": "/shared/container"}],
            "defaults": {"image": "img", "pool": "gpu", "slots": 1, "sharing": None},
        }
    )
    assert explicit_null.default_sharing is None
    assert explicit_null.sharing_defaults() is None


def test_profile_sharing_parses_partial_and_full_and_stays_hashable():
    profile = make_profile({"config": False, "title": False})
    assert profile.sharing_defaults() == {"title": False, "config": False}
    assert hash(profile) == hash(profile)


@pytest.mark.parametrize(
    "bad_sharing",
    [
        "private",
        [],
        {},
        {"unknown": False},
        {"title": 0},
        {"logs": "false"},
        {"config": None},
    ],
)
def test_profile_sharing_rejects_invalid_shapes(bad_sharing):
    with pytest.raises(ValidationError):
        make_profile(bad_sharing)


# --- ComputeService.plan tests ---


def test_plan_has_no_sharing_by_default():
    service = ComputeService(FakeClient(), make_profile())
    plan = service.plan(base_request())
    assert "sharing" not in plan
    assert not any(
        item["code"] in {"job_sharing_after_launch", "title_hides_logs_and_config"}
        for item in plan["advisories"]
    )


def test_plan_accepts_request_sharing_and_adds_advisories():
    service = ComputeService(FakeClient(), make_profile())
    all_hidden = service.plan(
        base_request(sharing={"title": False, "logs": False, "config": False})
    )
    assert all_hidden["sharing"] == {"title": False, "logs": False, "config": False}
    codes = {item["code"] for item in all_hidden["advisories"]}
    assert "job_sharing_after_launch" in codes
    assert "title_hides_logs_and_config" not in codes

    # Hiding title while leaving logs=True warns that Determined still hides logs/config.
    mixed = service.plan(base_request(sharing={"title": False, "logs": True}))
    assert mixed["sharing"] == {"title": False, "logs": True}
    mixed_codes = {item["code"] for item in mixed["advisories"]}
    assert {"job_sharing_after_launch", "title_hides_logs_and_config"} <= mixed_codes


def test_plan_merges_request_sharing_over_profile_defaults_and_allows_opting_out():
    service = ComputeService(
        FakeClient(), make_profile({"title": False, "logs": False, "config": False})
    )

    inherited = service.plan(base_request())
    assert inherited["sharing"] == {"title": False, "logs": False, "config": False}

    opted_out = service.plan(base_request(sharing=None))
    assert "sharing" not in opted_out
    assert not any(item["code"] == "job_sharing_after_launch" for item in opted_out["advisories"])

    partial = service.plan(base_request(sharing={"title": None, "logs": True}))
    assert partial["sharing"] == {"logs": True, "config": False}

    cleared_all = service.plan(
        base_request(sharing={"title": None, "logs": None, "config": None})
    )
    assert "sharing" not in cleared_all


@pytest.mark.parametrize(
    "bad_sharing",
    [
        "private",
        True,
        [],
        {},
        {"unknown": False},
        {"title": 0},
        {"logs": "false"},
    ],
)
def test_plan_rejects_invalid_request_sharing(bad_sharing):
    service = ComputeService(FakeClient(), make_profile())
    with pytest.raises(ValidationError):
        service.plan(base_request(sharing=bad_sharing))


# --- ComputeService.launch with sharing tests ---


def test_launch_without_sharing_makes_no_privacy_calls():
    client = FakeClient()
    client.policy_error = APIError("not supported", code="unsupported")
    service = ComputeService(client, make_profile())

    launched = service.launch(base_request())

    assert "sharing" not in launched
    assert "sharing_applied" not in launched
    assert client.calls == [("launch_task", "command")]


def test_launch_inherits_profile_sharing_defaults_and_can_opt_out():
    client = FakeClient()
    service = ComputeService(
        client, make_profile({"title": False, "logs": False, "config": False})
    )

    inherited = service.launch(base_request())
    assert inherited["sharing_applied"] is True
    assert inherited["sharing"]["title"] is False
    assert inherited["sharing"]["logs"] is False
    assert inherited["sharing"]["config"] is False

    client.calls.clear()
    client.policy_error = APIError("not supported", code="unsupported")
    opted_out = service.launch(base_request(sharing=None))
    assert "sharing" not in opted_out
    assert "sharing_applied" not in opted_out
    assert client.calls == [("launch_task", "command")]


@pytest.mark.parametrize("kind", ["command", "shell", "experiment"])
def test_launch_with_sharing_applies_patch_using_launch_job_id(kind):
    client = FakeClient()
    service = ComputeService(client, make_profile())
    req = base_request(kind=kind, sharing={"title": False, "logs": False, "config": False})
    if kind == "shell":
        req.pop("command")
        req["interactive"] = True

    launched = service.launch(req)

    assert launched["sharing_applied"] is True
    assert launched["sharing"] == {
        "title": False,
        "logs": False,
        "config": False,
        "resources": True,
        "updated_by": 7,
        "updated_at": "2026-11-29T00:00:00Z",
    }
    # No extra get_task call needed when launch response carries jobId.
    assert [call[0] for call in client.calls] == [
        "get_job_privacy_policy",
        "launch_task",
        "patch_job_sharing",
    ]


def test_launch_generic_with_sharing_fetches_job_id_then_patches():
    client = FakeClient()
    service = ComputeService(client, make_profile())

    launched = service.launch(
        base_request(kind="generic", sharing={"title": False, "logs": False, "config": False})
    )

    assert launched["sharing_applied"] is True
    assert launched["sharing"]["title"] is False
    assert [call[0] for call in client.calls] == [
        "require_generic_task_list",
        "get_job_privacy_policy",
        "launch_task",
        "get_task",
        "patch_job_sharing",
    ]


def test_launch_with_sharing_refuses_before_creating_task_on_unsupported_master():
    client = FakeClient()
    client.policy_error = APIError("no job privacy", code="unsupported")
    service = ComputeService(client, make_profile())

    with pytest.raises(APIError) as caught:
        service.launch(base_request(sharing={"title": False}))

    assert caught.value.code == "unsupported"
    assert client.entities == {}
    assert client.calls == [("get_job_privacy_policy",)]


def test_launch_with_sharing_refuses_before_creating_task_when_policy_forbids_true():
    client = FakeClient()
    client.policy["config"]["sharing_allowed"] = False
    service = ComputeService(client, make_profile())

    with pytest.raises(ValidationError) as caught:
        service.launch(base_request(sharing={"config": True}))

    assert caught.value.code == "sharing_forbidden"
    assert client.entities == {}

    # Hiding (False) when policy forbids sharing is still allowed.
    launched = service.launch(base_request(sharing={"config": False}))
    assert launched["sharing_applied"] is True
    assert launched["sharing"]["config"] is False


@pytest.mark.parametrize("lookup", [False, True])
def test_launch_with_lost_sharing_reply_advises_readback(monkeypatch, lookup):
    class LostReplyClient(FakeClient):
        def patch_job_sharing(self, job_id, **kwargs):
            super().patch_job_sharing(job_id, **kwargs)
            raise SubmissionUncertainError("patch timed out")

    client = LostReplyClient()
    if lookup:
        monkeypatch.setattr(service_module, "_LOOKUP_SPACING_SECONDS", 0.0)
        client.launch_error = SubmissionUncertainError("launch reply lost")
    service = ComputeService(client, make_profile())

    launched = service.launch(base_request(sharing={"resources": False}))

    assert launched["kind"] == "command"
    assert launched["id"]
    assert launched["submission_marker"].startswith("determined-compute:")
    if lookup:
        assert launched["confirmation"] == "lookup"
    assert launched["sharing_applied"] is None
    assert launched["sharing"] is None
    assert launched["sharing_error"]["code"] == "submission_uncertain"
    assert launched["sharing_error"]["retryable"] is False
    advisories = {item["code"]: item["message"] for item in launched["advisories"]}
    assert "sharing_not_applied" not in advisories
    readback = f"compute_sharing_get(kind='command', id={launched['id']!r})"
    assert readback in advisories["sharing_uncertain"]
    assert "compute_sharing_set" not in str(launched)
    assert "compute_cancel" not in str(launched)
    current = service.get_sharing(launched["kind"], launched["id"])
    assert current["sharing"]["resources"] is False
    assert sum(call[0] == "patch_job_sharing" for call in client.calls) == 1


def test_launch_reports_definite_sharing_rejection():
    client = FakeClient()
    client.patch_error = APIError("sharing forbidden", code=403)
    launched = ComputeService(client, make_profile()).launch(base_request(sharing={"logs": True}))

    assert launched["sharing_applied"] is False
    assert launched["sharing_error"]["code"] == 403
    codes = {item["code"] for item in launched["advisories"]}
    assert "sharing_not_applied" in codes
    assert "sharing_uncertain" not in codes


def test_launch_reports_sharing_not_applied_when_task_has_no_job_id():
    client = FakeClient()
    client.include_job_id_on_launch = False
    client.include_job_id_on_get = False
    service = ComputeService(client, make_profile())

    launched = service.launch(base_request(sharing={"title": False}))

    assert launched["sharing_applied"] is False
    assert launched["sharing"] is None
    assert launched["sharing_error"]["code"] == "invalid_response"
    assert any(item["code"] == "sharing_not_applied" for item in launched["advisories"])


def test_launch_with_title_false_warns_when_server_keeps_logs_shared():
    client = FakeClient()
    service = ComputeService(client, make_profile())

    launched = service.launch(base_request(sharing={"title": False}))

    assert launched["sharing_applied"] is True
    assert launched["sharing"]["title"] is False
    assert launched["sharing"]["logs"] is True
    assert any(item["code"] == "title_hides_logs_and_config" for item in launched["advisories"])


def test_lookup_confirmed_launch_still_applies_sharing(monkeypatch):
    monkeypatch.setattr(service_module, "_LOOKUP_SPACING_SECONDS", 0.0)
    client = FakeClient()
    client.launch_error = SubmissionUncertainError("dropped response")
    service = ComputeService(client, make_profile())

    launched = service.launch(
        base_request(sharing={"title": False, "logs": False, "config": False})
    )

    assert launched["confirmation"] == "lookup"
    assert launched["sharing_applied"] is True
    assert launched["sharing"]["title"] is False
    assert launched["sharing"]["logs"] is False
    assert launched["sharing"]["config"] is False


def test_unconfirmed_launch_with_sharing_notes_sharing_pending(monkeypatch):
    monkeypatch.setattr(service_module, "_LOOKUP_SPACING_SECONDS", 0.0)
    monkeypatch.setattr(service_module, "_LOOKUP_ATTEMPTS", 1)

    class MissingLaunchClient(FakeClient):
        def launch_task(self, kind, config, options=None):
            self.calls.append(("launch_task", kind))
            raise SubmissionUncertainError("dropped response")

    service = ComputeService(MissingLaunchClient(), make_profile())
    with pytest.raises(SubmissionUncertainError) as caught:
        service.launch(base_request(sharing={"title": False}))

    assert "compute_sharing_set" in caught.value.details["next_step"]


# --- ComputeService.get_sharing & set_sharing tests ---


def test_get_and_set_sharing_for_owned_task_and_advisories():
    client = FakeClient()
    client.entities[("command", COMMAND_ID)] = {
        "id": COMMAND_ID,
        "jobId": JOB_ID,
        "userId": 7,
        "username": "alice",
        "description": "secret-run",
        "state": "RUNNING",
        "resourcePool": "gpu",
    }
    service = ComputeService(client, make_profile())

    before = service.get_sharing("command", COMMAND_ID)
    assert before["kind"] == "command"
    assert before["id"] == COMMAND_ID
    assert before["job_id"] == JOB_ID
    assert before["sharing"]["title"] is True
    assert before["policy"]["config"]["sharing_allowed"] is True
    assert before["advisories"] == []

    updated = service.set_sharing("command", COMMAND_ID, title=False)
    assert updated["sharing"]["title"] is False
    assert updated["sharing"]["logs"] is True
    assert any(item["code"] == "title_hides_logs_and_config" for item in updated["advisories"])

    all_hidden = service.set_sharing("command", COMMAND_ID, logs=False, config=False, resources=False)
    assert all_hidden["sharing"]["title"] is False
    assert all_hidden["sharing"]["logs"] is False
    assert all_hidden["sharing"]["config"] is False
    assert all_hidden["sharing"]["resources"] is False
    assert all_hidden["advisories"] == []


def test_get_and_set_sharing_enforce_ownership_before_calling_sharing_api():
    client = FakeClient()
    client.entities[("command", COMMAND_ID)] = {
        "id": COMMAND_ID,
        "jobId": JOB_ID,
        "userId": 99,
        "username": "bob",
        "description": "bobs-run",
        "state": "RUNNING",
        "resourcePool": "gpu",
    }
    service = ComputeService(client, make_profile())

    with pytest.raises(ConflictError) as get_err:
        service.get_sharing("command", COMMAND_ID)
    assert get_err.value.code == "ownership_mismatch"

    with pytest.raises(ConflictError) as set_err:
        service.set_sharing("command", COMMAND_ID, title=False)
    assert set_err.value.code == "ownership_mismatch"

    assert not any(call[0] in {"get_job_privacy_policy", "get_job_sharing", "patch_job_sharing"} for call in client.calls)


def test_set_sharing_validates_inputs_before_contacting_master():
    client = FakeClient()
    service = ComputeService(client, make_profile())

    with pytest.raises(ValidationError):
        service.set_sharing("command", COMMAND_ID)
    with pytest.raises(ValidationError):
        service.set_sharing("command", COMMAND_ID, title=0)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        service.set_sharing("notebook", COMMAND_ID, title=False)
    with pytest.raises(ValidationError):
        service.set_sharing("experiment", "not-an-int", title=False)

    assert client.calls == []


def test_get_and_set_sharing_fail_when_task_has_no_job_id():
    client = FakeClient()
    client.entities[("generic", GENERIC_ID)] = {
        "id": GENERIC_ID,
        "userId": 7,
        "username": "alice",
        "name": "worker",
        "state": "STATE_ACTIVE",
        "resourcePool": "gpu",
    }
    service = ComputeService(client, make_profile())

    with pytest.raises(APIError) as get_err:
        service.get_sharing("generic", GENERIC_ID)
    assert get_err.value.code == "invalid_response"

    with pytest.raises(APIError) as set_err:
        service.set_sharing("generic", GENERIC_ID, config=False)
    assert set_err.value.code == "invalid_response"

def test_resources_sharing_is_independent_of_logs():
    client = FakeClient()
    service = ComputeService(client, make_profile({"resources": False}))
    request = base_request()
    assert service.plan(request)["sharing"] == {"resources": False}
    launched = service.launch(request)
    assert launched["sharing"]["resources"] is False
    assert launched["sharing"]["logs"] is True
    result = service.set_sharing("command", launched["id"], resources=True, logs=False)
    assert result["sharing"]["resources"] is True
    assert result["sharing"]["logs"] is False

def test_resource_sharing_obeys_policy_and_title():
    client = FakeClient()
    service = ComputeService(client, make_profile())
    req = base_request(sharing={"title": False, "resources": True})
    assert any("resource charts" in a["message"] for a in service.plan(req)["advisories"])
    client.policy["resources"]["sharing_allowed"] = False
    with pytest.raises(ValidationError) as denied:
        service.launch(req)
    assert denied.value.code == "sharing_forbidden"
    assert not client.entities
