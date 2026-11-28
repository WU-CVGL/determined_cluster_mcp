"""A mutation never follows a redirect: its outcome is unconfirmed instead."""

from __future__ import annotations

import io
import json

import pytest
import requests
from urllib3 import HTTPResponse
from urllib3.exceptions import MaxRetryError, NewConnectionError

from determined_compute.compute import ComputeProfile, ComputeService
from determined_compute.core.api_client import APIError, DeterminedAPIClient, SubmissionUncertainError

MASTER = "http://master:8080"
COMMAND_ID = "12345678-1234-5678-9234-567812345678"
GENERIC_ID = "3f1c2b8e-1111-4c7a-9d55-0123456789ab"
JOB_ID = "99999999-1111-4222-8333-444444444444"
# A redirect target on another host whose query carries a secret no error may repeat.
ELSEWHERE = "https://login.example/landing?token=secret"
REDIRECTS = [301, 302, 303, 307, 308]

# Every mutation the client sends, as (id, method, path, call).
MUTATIONS = [
    ("launch-command", "POST", "/api/v1/commands", lambda c: c.launch_task("command", {"entrypoint": ["true"]})),
    ("launch-shell", "POST", "/api/v1/shells", lambda c: c.launch_task("shell", {})),
    ("launch-experiment", "POST", "/api/v1/experiments", lambda c: c.launch_task("experiment", {"entrypoint": "true"})),
    ("launch-generic", "POST", "/api/v1/generic-tasks", lambda c: c.launch_task("generic", {"entrypoint": ["true"]})),
    ("kill-command", "POST", f"/api/v1/commands/{COMMAND_ID}/kill", lambda c: c.cancel_task("command", COMMAND_ID)),
    ("cancel-experiment", "POST", "/api/v1/experiments/7/cancel", lambda c: c.cancel_task("experiment", "7")),
    ("kill-generic", "POST", f"/api/v1/tasks/{GENERIC_ID}/kill", lambda c: c.cancel_task("generic", GENERIC_ID)),
    ("pause-experiment", "POST", "/api/v1/experiments/7/pause", lambda c: c.pause_task("experiment", "7")),
    ("activate-experiment", "POST", "/api/v1/experiments/7/activate", lambda c: c.unpause_task("experiment", "7")),
    ("pause-generic", "POST", f"/api/v1/tasks/{GENERIC_ID}/pause", lambda c: c.pause_task("generic", GENERIC_ID)),
    ("unpause-generic", "POST", f"/api/v1/tasks/{GENERIC_ID}/unpause", lambda c: c.unpause_task("generic", GENERIC_ID)),
    ("patch-job-sharing", "PATCH", f"/api/v1/jobs/{JOB_ID}/sharing", lambda c: c.patch_job_sharing(JOB_ID, title=False)),
]
MUTATION_IDS = [mutation[0] for mutation in MUTATIONS]


class Transport:
    """Canned replies behind requests' own HTTPAdapter; any other request is refused, as by a
    host that is down."""

    def __init__(self) -> None:
        self.replies = {}
        self.sent = []
        self.bodies = []

    def answer(self, method, path, status, payload=None, headers=None):
        body = b"" if payload is None else json.dumps(payload).encode()
        self.replies[(method, MASTER + path)] = (status, body, headers or {})

    def send(self, adapter, request):
        self.sent.append((request.method, request.url))
        self.bodies.append(request.body)
        reply = self.replies.get((request.method, request.url))
        if reply is None:
            reason = NewConnectionError(None, "Failed to establish a new connection: refused")
            raise requests.exceptions.ConnectionError(MaxRetryError(None, request.url, reason), request=request)
        status, body, headers = reply
        raw = HTTPResponse(body=io.BytesIO(body), headers=headers, status=status, preload_content=False)
        return adapter.build_response(request, raw)


@pytest.fixture
def transport(monkeypatch):
    fake = Transport()
    monkeypatch.setattr(
        requests.adapters.HTTPAdapter, "send", lambda adapter, request, **kwargs: fake.send(adapter, request)
    )
    return fake


def client():
    return DeterminedAPIClient("master:8080", api_token="token")


def service():
    profile = ComputeProfile.from_dict({
        "mounts": [{"host_path": "/shared", "container_path": "/shared"}],
        "defaults": {"image": "image", "pool": "pool"},
    })
    return ComputeService(client(), profile)


@pytest.mark.parametrize("status", REDIRECTS)
@pytest.mark.parametrize(("method", "path", "call"), [mutation[1:] for mutation in MUTATIONS], ids=MUTATION_IDS)
def test_no_mutation_follows_a_redirect(transport, status, method, path, call):
    transport.answer(method, path, status, headers={"Location": ELSEWHERE})

    with pytest.raises(SubmissionUncertainError) as caught:
        call(client())

    assert transport.sent == [(method, MASTER + path)]
    error = caught.value
    assert error.code == "submission_uncertain" and error.retryable is False
    assert error.details["status_code"] == status
    message = str(error)
    assert f"HTTP {status}" in message and "not followed" in message
    assert "landing" not in message and "token" not in message and "login.example" not in message
    assert "server error" not in message


@pytest.mark.parametrize(("method", "path", "call"), [mutation[1:] for mutation in MUTATIONS], ids=MUTATION_IDS)
def test_an_empty_3xx_without_a_location_is_no_acknowledgement(transport, method, path, call):
    transport.answer(method, path, 300)

    with pytest.raises(SubmissionUncertainError) as caught:
        call(client())

    assert transport.sent == [(method, MASTER + path)]
    assert "HTTP 300" in str(caught.value) and caught.value.details["status_code"] == 300


# A bad IPv6 host, a non-numeric port and a header byte that is not UTF-8.
@pytest.mark.parametrize(
    "location", ["http://[::1/landing", "http://master:80x/landing", "http://master/caf\xe9"]
)
@pytest.mark.parametrize("status", [300, 303])
@pytest.mark.parametrize(("method", "path", "call"), [mutation[1:] for mutation in MUTATIONS], ids=MUTATION_IDS)
def test_an_unparseable_redirect_target_is_unconfirmed(transport, status, location, method, path, call):
    # requests parses a 303's Location although it does not follow it; a 300's is parsed only
    # for the message.
    transport.answer(method, path, status, headers={"Location": location})

    with pytest.raises(SubmissionUncertainError) as caught:
        call(client())

    assert transport.sent == [(method, MASTER + path)]
    error = caught.value
    assert error.code == "submission_uncertain" and error.retryable is False
    message = str(error)
    assert "server error" not in message and "80x" not in message and "[::1" not in message


@pytest.mark.parametrize(("method", "path", "call"), [mutation[1:] for mutation in MUTATIONS], ids=MUTATION_IDS)
def test_a_refused_connection_is_still_a_transport_error(transport, method, path, call):
    with pytest.raises(APIError) as caught:
        call(client())

    assert transport.sent == [(method, MASTER + path)]
    assert not isinstance(caught.value, SubmissionUncertainError)
    assert caught.value.code == "transport_error" and caught.value.retryable is True


def test_a_2xx_is_unchanged(transport):
    transport.answer("POST", "/api/v1/experiments/7/cancel", 200)
    transport.answer("POST", "/api/v1/commands", 200, {"command": {"id": COMMAND_ID, "state": "STATE_QUEUED"}})

    assert client().cancel_task("experiment", "7") == {"id": "7", "acknowledged": True}
    assert client().launch_task("command", {"entrypoint": ["true"]}) == {"id": COMMAND_ID, "state": "STATE_QUEUED"}


def test_a_redirected_launch_whose_follow_up_fails_keeps_its_marker(transport):
    # The redirect target is unreachable: following it used to report that nothing was sent.
    transport.answer("POST", "/api/v1/commands", 303, headers={"Location": ELSEWHERE})

    with pytest.raises(SubmissionUncertainError) as caught:
        service().launch({"name": "probe", "command": "true", "workdir": "/shared/work",
                          "output_dir": "/shared/out", "allow_queue": True})

    # Each search for the marker finds the master down.
    me = ("GET", MASTER + "/api/v1/me")
    assert transport.sent == [("POST", MASTER + "/api/v1/commands"), me, me, me]
    details = caught.value.details
    marker = details["submission_marker"]
    assert details == {"kind": "command", "submission_marker": marker, "lookups": 3,
                       "next_step": details["next_step"], "lookup_error": details["lookup_error"]}
    assert details["lookup_error"].startswith("transport_error: ")
    assert f"COMPUTE_SUBMISSION_MARKER={marker}".encode() in transport.bodies[0]
    message = str(caught.value)
    assert "HTTP 303" in message and "not followed" in message and "landing" not in message
    assert "could not search for its submission marker (transport_error)" in message
    assert "token" not in message


def test_a_redirected_cancel_has_an_unknown_outcome(transport):
    transport.answer("GET", "/api/v1/me", 200, {"user": {"id": 7, "username": "alice"}})
    transport.answer("GET", "/api/v1/experiments/7", 200,
                     {"experiment": {"id": 7, "userId": 7, "state": "STATE_ACTIVE"}})
    transport.answer("POST", "/api/v1/experiments/7/cancel", 303, headers={"Location": ELSEWHERE})

    with pytest.raises(SubmissionUncertainError) as caught:
        service().cancel("experiment", 7)

    assert transport.sent == [
        ("GET", MASTER + "/api/v1/me"),
        ("GET", MASTER + "/api/v1/experiments/7"),
        ("POST", MASTER + "/api/v1/experiments/7/cancel"),
    ]
    assert caught.value.code == "submission_uncertain"
    assert caught.value.details["status_code"] == 303
