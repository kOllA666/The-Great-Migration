import json
import logging
import re
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from fakes import FakeClock, make_plan, make_profile

from pmcore.models import plan_to_dict, profile_to_dict
from pmcore.states import PlanState, StepName, StepStatus, VmState
from pmworker.admins import CONSOLE, CONSOLE_CODE_TTL, AdminRegistry
from pmworker.api import Api, Request, admin_routes
from pmworker.api_routes import monitoring_routes, plan_routes, settings_routes
from pmworker.commands import PlanCommands
from pmworker.profile_store import ProfileStore
from pmworker.store import Store
from pmworker.teams import TeamsError, TeamsSettings, TeamsSink
from pmworker.vault import CredentialVault

LOGGER = logging.getLogger("pmworker.test_api_plans")
SECRET = "S3cr3t-X"
URL = "https://prod-12.westeurope.logic.azure.com/workflows/abc/triggers/manual/paths/invoke?sig=SigS3cr3t"


class Env:
    """Real store, vault, commands and registry behind one Api; Teams posts go to ``posts``."""

    def __init__(self, tmp_path):
        self.clock = FakeClock(datetime(2027, 1, 1, tzinfo=UTC))
        self.vault = CredentialVault()
        self.store = Store(tmp_path / "state.sqlite", redact=self.vault.redact, clock=self.clock)
        self.profiles = ProfileStore(tmp_path / "profile.json")
        self.registry = AdminRegistry(tmp_path / "admins.sqlite", self.clock)
        self.commands = PlanCommands(
            self.store, self.vault, self.profiles, lambda plan_id: None, lambda plan_id: None, LOGGER,
            steps_available=True, clock=self.clock,
        )
        self.posts = []
        self.post_result = 202
        self.settings = TeamsSettings(tmp_path / "teams.url", self.vault)
        self.sink = TeamsSink(self.settings, LOGGER, post=self._post)
        self.health_calls = 0
        routes = [
            *admin_routes(self.registry, "test"),
            *plan_routes(self.commands, self.store, self.vault, self.profiles),
            *settings_routes(self.settings, self.sink),
            *monitoring_routes(self._health),
        ]
        self.api = Api(routes, self.registry, LOGGER)
        self.mae = self.enroll("Mae")
        self.kim = self.enroll("Kim")

    def _post(self, url, body, timeout):
        self.posts.append(url)
        if isinstance(self.post_result, Exception):
            raise self.post_result
        return self.post_result

    def _health(self):
        self.health_calls += 1
        return {"prtg": {"result": [], "text": "ok"}}

    def enroll(self, name):
        code, _ = self.registry.create_code(CONSOLE, CONSOLE_CODE_TTL)
        body = json.dumps({"code": code, "name": name}).encode()
        r = self.api.handle(Request("POST", "/v1/enroll", {}, {}, body))
        assert r.status == 201, r.body
        return r.body["token"]

    def call(self, method, path, body=None, token=None, query=None):
        raw = b"" if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
        headers = {"authorization": f"Bearer {token or self.mae}"}
        return self.api.handle(Request(method, path, query or {}, headers, raw))

    def close(self):
        self.store.close()
        self.registry.close()


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    e.profiles.save(make_profile())
    yield e
    e.close()


def plan_body(**changes):
    return {**plan_to_dict(make_plan()), **changes}


def put_plan(env, token=None, **changes):
    return env.call("PUT", "/v1/plans/plan-1", plan_body(**changes), token=token)


def text(response):
    return json.dumps(response.body, ensure_ascii=False)


# -- authentication --------------------------------------------------------------------------------------------

ADMIN_ROUTES = [
    ("GET", "/v1/profile"),
    ("PUT", "/v1/profile"),
    ("GET", "/v1/plans"),
    ("GET", "/v1/plans/plan-1"),
    ("PUT", "/v1/plans/plan-1"),
    ("POST", "/v1/plans/plan-1/schedule"),
    ("POST", "/v1/plans/plan-1/resume"),
    ("POST", "/v1/plans/plan-1/reschedule"),
    ("POST", "/v1/plans/plan-1/cancel"),
    ("POST", "/v1/plans/plan-1/vms/w1-vm1/reset"),
    ("PUT", "/v1/plans/plan-1/credentials"),
    ("GET", "/v1/plans/plan-1/events"),
    ("GET", "/v1/settings/teams"),
    ("PUT", "/v1/settings/teams"),
    ("DELETE", "/v1/settings/teams"),
    ("POST", "/v1/settings/teams/test"),
]


@pytest.mark.parametrize("method, path", ADMIN_ROUTES)
def test_admin_routes_require_login(env, method, path):
    assert env.api.handle(Request(method, path, {}, {}, b"{}")).status == 401
    mon = env.registry.set_monitoring_token()
    r = env.api.handle(Request(method, path, {}, {"authorization": f"Bearer {mon}"}, b"{}"))
    assert r.status == 401


# -- profile ---------------------------------------------------------------------------------------------------

def test_profile_get_404_then_put_and_get(tmp_path):
    e = Env(tmp_path)
    try:
        r = e.call("GET", "/v1/profile")
        assert (r.status, r.body) == (404, {"error": "Kein Kundenprofil gespeichert."})
        r = e.call("PUT", "/v1/profile", profile_to_dict(make_profile()))
        assert r.status == 204 and r.body is None
        r = e.call("GET", "/v1/profile")
        assert r.status == 200 and r.body == profile_to_dict(make_profile())
    finally:
        e.close()


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.pop("pve_host"),
        lambda d: d.update(source_hosts="esxi"),
        lambda d: d.update(source_hosts=[{"kind": "vmware", "host": "h"}]),
        lambda d: d.update(failure_policy="whatever"),
        lambda d: d.update(network_map=5),
        lambda d: d.update(customer_id=7),
    ],
)
def test_invalid_profile_is_422_without_echo(env, mutate):
    data = profile_to_dict(make_profile())
    mutate(data)
    data["name"] = SECRET if isinstance(data["name"], str) else data["name"]
    r = env.call("PUT", "/v1/profile", data)
    assert r.status == 422
    assert r.body["error"].startswith("Profil ungültig: ")
    assert SECRET not in text(r)
    assert env.profiles.load() == make_profile()  # unchanged


PROFILE_TYPE_CASES = {
    "customer_id": lambda d: d.update(customer_id=5),
    "name": lambda d: d.update(name=5),
    "pve_host": lambda d: d.update(pve_host=5),
    "pve_fingerprint": lambda d: d.update(pve_fingerprint=5),
    "worker_host": lambda d: d.update(worker_host=[SECRET]),
    "worker_fingerprint": lambda d: d.update(worker_fingerprint=5),
    "failure_policy": lambda d: d.update(failure_policy=5),
    "source_hosts-str": lambda d: d.update(source_hosts=SECRET),
    "source_hosts-item": lambda d: d.update(source_hosts=[SECRET]),
    "source_hosts.kind": lambda d: d["source_hosts"][0].update(kind=5),
    "source_hosts.host": lambda d: d["source_hosts"][0].update(host=5),
    "network_map-str": lambda d: d.update(network_map=SECRET),
    "network_map-item": lambda d: d.update(network_map=[SECRET]),
    "source_network": lambda d: d["network_map"][0].update(source_network=5),
    "source_vlan-str": lambda d: d["network_map"][0].update(source_vlan="20"),
    "source_vlan-bool": lambda d: d["network_map"][0].update(source_vlan=True),
    "bridge": lambda d: d["network_map"][0].update(bridge=5),
    "vlan_tag-str": lambda d: d["network_map"][1].update(vlan_tag="20"),
    "vlan_tag-bool": lambda d: d["network_map"][1].update(vlan_tag=False),
}


@pytest.mark.parametrize("mutate", PROFILE_TYPE_CASES.values(), ids=PROFILE_TYPE_CASES.keys())
def test_profile_field_types_are_checked(env, mutate):
    data = profile_to_dict(make_profile())
    mutate(data)
    r = env.call("PUT", "/v1/profile", data)
    assert r.status == 422, r.body
    assert re.fullmatch(r"Profil ungültig: Feld '\w+' hat den falschen Typ\.", r.body["error"]), r.body
    assert SECRET not in text(r)
    assert env.profiles.load() == make_profile()


def test_profile_empty_customer_id_is_422(env):
    data = profile_to_dict(make_profile())
    data["customer_id"] = ""
    assert env.call("PUT", "/v1/profile", data).status == 422


def test_profile_put_names_missing_field(env):
    data = profile_to_dict(make_profile())
    del data["pve_host"]
    r = env.call("PUT", "/v1/profile", data)
    assert r.body == {"error": "Profil ungültig: Feld 'pve_host' fehlt."}


def test_profile_put_body_must_be_object(env):
    assert env.call("PUT", "/v1/profile", b"[1]").status == 400


# -- plan lifecycle --------------------------------------------------------------------------------------------

def test_plan_lifecycle_records_actors(env):
    r = put_plan(env, token=env.mae)
    assert (r.status, r.body) == (200, {"state": "DRAFT"})
    r = env.call("PUT", "/v1/plans/plan-1/credentials", {"values": {"pve_token": SECRET}}, token=env.mae)
    assert (r.status, r.body) == (200, {"stored": ["pve_token"]})
    r = env.call("POST", "/v1/plans/plan-1/schedule", token=env.kim)
    assert (r.status, r.body) == (200, {"state": "SCHEDULED"})
    r = env.call("GET", "/v1/plans/plan-1/events")
    assert r.status == 200
    assert [e["actor"] for e in r.body["events"]] == ["Mae", "Mae", "Kim"]
    assert [e["kind"] for e in r.body["events"]] == ["plan_saved", "credentials_entered", "plan_scheduled"]
    assert env.store.plan_state("plan-1") == PlanState.SCHEDULED
    assert SECRET not in text(r)


def test_plan_list(env):
    assert env.call("GET", "/v1/plans").body == []
    put_plan(env)
    env.store.mark_started("plan-1", datetime(2027, 1, 1, 12, 0, tzinfo=UTC))
    second = replace(make_plan(), plan_id="plan-2")
    env.store.save_plan(second, PlanState.DONE)
    r = env.call("GET", "/v1/plans")
    assert r.status == 200
    assert r.body == [
        {"plan_id": "plan-1", "customer_id": "kunde-1", "state": "DRAFT", "started_at": "2027-01-01T12:00:00+00:00"},
        {"plan_id": "plan-2", "customer_id": "kunde-1", "state": "DONE", "started_at": None},
    ]


def test_plan_detail_shows_presence_not_values(env):
    plan = replace(make_plan(), required_credentials=("pve_token", "esxi_password"))
    env.store.save_plan(plan, PlanState.DRAFT)
    env.call("PUT", "/v1/plans/plan-1/credentials", {"values": {"pve_token": SECRET}}, token=env.mae)
    r = env.call("GET", "/v1/plans/plan-1")
    assert r.status == 200
    assert r.body["credentials"] == {
        "pve_token": {"present": True, "entered_by": "Mae"},
        "esxi_password": {"present": False, "entered_by": None},
    }
    assert SECRET not in text(r)
    assert r.body["plan"] == plan_to_dict(plan)
    assert r.body["state"] == "DRAFT" and r.body["started_at"] is None
    json.dumps(r.body)


def test_plan_detail_vms_and_steps(env):
    put_plan(env)
    started = datetime(2027, 1, 1, 9, 0, tzinfo=UTC)
    env.store.mark_started("plan-1", started)
    env.store.set_vm_state("plan-1", "w1-vm1", VmState.RUNNING)
    env.store.set_step("plan-1", "w1-vm1", StepName.PRECHECK, StepStatus.DONE, detail="ok", data={"disks": 2})
    r = env.call("GET", "/v1/plans/plan-1")
    assert r.body["started_at"] == "2027-01-01T09:00:00+00:00"
    vm = r.body["vms"]["w1-vm1"]
    assert vm["state"] == "RUNNING"
    step = vm["steps"]["PRECHECK"]
    assert step["status"] == "DONE" and step["detail"] == "ok" and step["data"] == {"disks": 2}
    assert step["needs_rework"] is False
    assert set(step) == {"status", "detail", "needs_rework", "data", "started_at", "finished_at"}
    json.dumps(r.body)


def test_plan_detail_lists_untouched_vms_as_pending(env):
    put_plan(env)
    assert env.call("GET", "/v1/plans/plan-1").body["vms"] == {"w1-vm1": {"state": "PENDING", "steps": {}}}


def test_credentials_response_never_echoes_values(env):
    put_plan(env)
    r = env.call("PUT", "/v1/plans/plan-1/credentials", {"values": {"pve_token": SECRET}})
    assert r.status == 200 and SECRET not in text(r)
    r = env.call("PUT", "/v1/plans/plan-1/credentials", {"values": {"nope": SECRET}})
    assert r.status == 422 and SECRET not in text(r)


@pytest.mark.parametrize(
    "values",
    [None, "x", ["pve_token"], {"pve_token": 5}, {"pve_token": None}, {"pve_token": [SECRET]}, {"a": SECRET, "b": {"c": 1}}],
)
def test_credentials_values_must_be_text_object(env, values):
    put_plan(env)
    body = {} if values is None else {"values": values}
    r = env.call("PUT", "/v1/plans/plan-1/credentials", body)
    assert (r.status, r.body) == (400, {"error": "Feld 'values' muss ein Objekt mit Text-Werten sein."})
    assert SECRET not in text(r)


def test_credentials_empty_values_is_422(env):
    put_plan(env)
    assert env.call("PUT", "/v1/plans/plan-1/credentials", {"values": {}}).status == 422


def test_plan_id_mismatch_is_400(env):
    r = env.call("PUT", "/v1/plans/plan-2", plan_body())
    assert r.status == 400
    assert r.body == {"error": "Die Plan-ID im Körper stimmt nicht mit dem Pfad überein."}
    r = env.call("PUT", "/v1/plans/plan-1", {k: v for k, v in plan_body().items() if k != "plan_id"})
    assert r.status == 400
    with pytest.raises(KeyError):
        env.store.plan_state("plan-2")


def test_invalid_plan_dict_is_422_with_errors(env):
    r = put_plan(env, waves=[])  # semantically invalid: validate_plan errors
    assert r.status == 422
    assert r.body["errors"] == ["Der Plan braucht mindestens eine Welle."]
    r = put_plan(env, customer_id="kunde-2")  # profile belongs to kunde-1
    assert r.status == 422 and "kunde-2" in r.body["errors"][0]


def test_malformed_plan_dict_is_422_without_echo(env):
    bad_window = {"start_local": SECRET, "end_local": "2027-01-01T10:00:00", "tz": "Europe/Berlin"}
    cases = [
        {"waves": SECRET},
        {"waves": [{"vms": SECRET}]},
        {"waves": [SECRET]},
        {"window": bad_window},
        {"window": SECRET},
        {"max_parallel": SECRET},
        {"max_parallel": None},
        {"required_credentials": SECRET},
        {"required_credentials": 5},
        {"required_credentials": [5]},
    ]
    for changes in cases:
        r = put_plan(env, **changes)
        assert r.status == 422, (changes, r.body)
        assert r.body["error"].startswith("Plan ungültig: "), r.body
        assert SECRET not in text(r), r.body
    with pytest.raises(KeyError):
        env.store.plan_state("plan-1")


def _vm(d):
    return d["waves"][0]["vms"][0]


PLAN_TYPE_CASES = {
    "customer_id": lambda d: d.update(customer_id=5),
    "package_set": lambda d: d.update(package_set=[SECRET]),
    "max_parallel-float": lambda d: d.update(max_parallel=2.5),
    "max_parallel-bool": lambda d: d.update(max_parallel=True),
    "max_parallel-str": lambda d: d.update(max_parallel=SECRET),
    "required_credentials-str": lambda d: d.update(required_credentials=SECRET),
    "required_credentials-item": lambda d: d.update(required_credentials=[5]),
    "waves-str": lambda d: d.update(waves=SECRET),
    "waves-item": lambda d: d.update(waves=[SECRET]),
    "vms-str": lambda d: d["waves"][0].update(vms=SECRET),
    "vms-item": lambda d: d["waves"][0].update(vms=[SECRET]),
    "vm_key": lambda d: _vm(d).update(vm_key=5),
    "source_vm_name": lambda d: _vm(d).update(source_vm_name=5),
    "path": lambda d: _vm(d).update(path=5),
    "target_node": lambda d: _vm(d).update(target_node=5),
    "target_storage": lambda d: _vm(d).update(target_storage=5),
    "vmid-str": lambda d: _vm(d).update(vmid="100"),
    "vmid-bool": lambda d: _vm(d).update(vmid=True),
    "guest_credential_key": lambda d: _vm(d).update(guest_credential_key=7),
    "service_checks-str": lambda d: _vm(d).update(service_checks=SECRET),
    "service_checks-item": lambda d: _vm(d).update(service_checks=[SECRET]),
    "port-str": lambda d: _vm(d).update(service_checks=[{"port": "x"}]),
    "port-bool": lambda d: _vm(d).update(service_checks=[{"port": True}]),
    "source-str": lambda d: _vm(d).update(source=SECRET),
    "source.kind": lambda d: _vm(d)["source"].update(kind=5),
    "source.host": lambda d: _vm(d)["source"].update(host=9),
    "window-str": lambda d: d.update(window=SECRET),
    "window.start_local": lambda d: d.update(window={"start_local": 5, "end_local": "2027-01-01T10:00:00", "tz": "UTC"}),
    "window.end_local": lambda d: d.update(window={"start_local": "2027-01-01T08:00:00", "end_local": 5, "tz": "UTC"}),
    "window.tz": lambda d: d.update(window={"start_local": "2027-01-01T08:00:00", "end_local": "2027-01-01T10:00:00", "tz": 5}),
}


@pytest.mark.parametrize("mutate", PLAN_TYPE_CASES.values(), ids=PLAN_TYPE_CASES.keys())
def test_plan_field_types_are_checked(env, mutate):
    body = plan_body()
    mutate(body)
    r = env.call("PUT", "/v1/plans/plan-1", body)
    assert r.status == 422, r.body
    assert re.fullmatch(r"Plan ungültig: Feld '\w+' hat den falschen Typ\.", r.body["error"]), r.body
    assert "errors" not in r.body and SECRET not in text(r)
    assert env.store.list_plans() == []


def test_non_text_plan_id_is_400_by_mismatch(env):
    assert env.call("PUT", "/v1/plans/5", plan_body(plan_id=5)).status == 400


def test_plan_type_error_names_the_field(env):
    body = plan_body()
    _vm(body).update(vmid="100")
    r = env.call("PUT", "/v1/plans/plan-1", body)
    assert r.body == {"error": "Plan ungültig: Feld 'vmid' hat den falschen Typ."}


def test_plan_with_null_window_and_credential_key_is_accepted(env):
    body = plan_body(window=None)
    _vm(body).update(guest_credential_key="guest_pw")
    assert env.call("PUT", "/v1/plans/plan-1", body).status == 200


def test_plan_dict_missing_field_names_it(env):
    body = plan_body()
    del body["max_parallel"]
    r = env.call("PUT", "/v1/plans/plan-1", body)
    assert (r.status, r.body) == (422, {"error": "Plan ungültig: Feld 'max_parallel' fehlt."})


def test_plan_dict_unknown_timezone_is_422(env):
    window = {"start_local": "2027-01-02T20:00:00", "end_local": "2027-01-03T04:00:00", "tz": "Mars/Olympus"}
    r = put_plan(env, window=window)
    assert r.status == 422 and r.body["errors"] == ["Zeitzone 'Mars/Olympus' ist unbekannt."]


@pytest.mark.parametrize(
    "window",
    [
        {"start_local": "2027-01-01T08:00:00", "end_local": "2027-01-01T10:00:00", "tz": "x" * 5000},
        {"start_local": "0001-01-01T00:00:00", "end_local": "2027-01-01T10:00:00", "tz": "Europe/Berlin"},
    ],
    ids=["long-tz", "year-1"],
)
def test_unevaluable_window_is_422_not_500(env, window):
    r = put_plan(env, window=window)
    assert r.status == 422, r.body
    assert r.body["error"].startswith("Plan ungültig: Wartungsfenster nicht auswertbar (")
    assert "xxxx" not in text(r)
    assert env.store.list_plans() == []


def test_conflict_maps_to_409(env):
    put_plan(env)
    env.call("POST", "/v1/plans/plan-1/schedule")
    env.store.mark_started("plan-1", datetime(2027, 1, 1, 9, 0, tzinfo=UTC))
    r = put_plan(env)
    assert r.status == 409
    assert r.body["error"] == "Plan wurde schon gestartet und kann nicht mehr geändert werden."
    r = env.call("POST", "/v1/plans/plan-1/resume")
    assert r.status == 409


def test_cancel_and_resume(env):
    put_plan(env)
    r = env.call("POST", "/v1/plans/plan-1/cancel")
    assert (r.status, r.body) == (200, {"state": "CANCELLED"})
    assert env.call("POST", "/v1/plans/plan-1/cancel").status == 409
    env.store.save_plan(make_plan(), PlanState.HALTED)
    r = env.call("POST", "/v1/plans/plan-1/resume")
    assert r.status == 200 and r.body == {"state": "HALTED"}  # the fake start callback does nothing


NEW_WINDOW = {"start_local": "2030-06-01T22:00:00", "end_local": "2030-06-02T06:00:00", "tz": "Europe/Berlin"}


def test_reschedule_paused_plan(env):
    put_plan(env)
    env.store.save_plan(make_plan(), PlanState.PAUSED_WINDOW_END)
    r = env.call("POST", "/v1/plans/plan-1/reschedule", {"window": NEW_WINDOW})
    assert (r.status, r.body) == (200, {"state": "SCHEDULED"})
    assert env.store.load_plan("plan-1").window.start_local.isoformat() == "2030-06-01T22:00:00"
    assert env.call("POST", "/v1/plans/plan-1/reschedule", {"window": NEW_WINDOW}).status == 409


@pytest.mark.parametrize(
    "body, reason",
    [
        ({}, "window"),
        ({"window": None}, "window"),
        ({"window": {**NEW_WINDOW, "tz": 5}}, "tz"),
        ({"window": {**NEW_WINDOW, "start_local": "morgen früh"}}, "ValueError"),
    ],
    ids=["missing", "null", "tz-type", "bad-date"],
)
def test_reschedule_malformed_window_is_422_without_echo(env, body, reason):
    put_plan(env)
    env.store.save_plan(make_plan(), PlanState.HALTED)
    r = env.call("POST", "/v1/plans/plan-1/reschedule", body)
    assert r.status == 422 and r.body["error"].startswith("Wartungsfenster ungültig: ")
    assert reason in r.body["error"] and "morgen" not in text(r)
    assert env.store.plan_state("plan-1") == PlanState.HALTED


@pytest.mark.parametrize(
    "window",
    [{**NEW_WINDOW, "tz": "x" * 5000}, {**NEW_WINDOW, "start_local": "0001-01-01T00:00:00"}],
    ids=["long-tz", "year-1"],
)
def test_reschedule_unevaluable_window_is_422_not_500(env, window):
    put_plan(env)
    env.store.save_plan(make_plan(), PlanState.HALTED)
    r = env.call("POST", "/v1/plans/plan-1/reschedule", {"window": window})
    assert r.status == 422, r.body
    assert r.body["errors"][0].startswith("Wartungsfenster nicht auswertbar (")


def test_reset_vm(env):
    put_plan(env)
    env.store.set_vm_state("plan-1", "w1-vm1", VmState.NEEDS_ADMIN)
    r = env.call("POST", "/v1/plans/plan-1/vms/w1-vm1/reset")
    assert r.status == 204 and r.body is None
    assert env.store.vm_state("plan-1", "w1-vm1") == VmState.PENDING
    assert env.call("POST", "/v1/plans/plan-1/vms/w1-vm1/reset").status == 409
    r = env.call("POST", "/v1/plans/plan-1/vms/nope/reset")
    assert r.status == 404


@pytest.mark.parametrize(
    "method, suffix, body",
    [
        ("GET", "", None),
        ("PUT", "/credentials", {"values": {"pve_token": SECRET}}),
        ("GET", "/events", None),
        ("POST", "/schedule", None),
        ("POST", "/resume", None),
        ("POST", "/cancel", None),
        ("POST", "/vms/w1-vm1/reset", None),
    ],
)
def test_unknown_plan_is_404(env, method, suffix, body):
    r = env.call(method, f"/v1/plans/gibt-es-nicht{suffix}", body)
    assert (r.status, r.body) == (404, {"error": "Unbekannter Plan: gibt-es-nicht"})


# -- events ----------------------------------------------------------------------------------------------------

def test_events_paging_with_after(env):
    put_plan(env)
    for n in range(5):
        env.store.append_event("plan-1", "note", f"Ereignis {n}", actor=None)
    r = env.call("GET", "/v1/plans/plan-1/events", query={"limit": "2"})
    assert r.status == 200
    assert [e["message"] for e in r.body["events"]] == ["Plan gespeichert von Mae.", "Ereignis 0"]
    first = r.body["events"][0]
    assert set(first) == {"id", "at", "kind", "message", "actor"}
    assert first["at"] == "2027-01-01T00:00:00+00:00" and first["actor"] == "Mae"
    assert r.body["last_id"] == r.body["events"][-1]["id"]
    r2 = env.call("GET", "/v1/plans/plan-1/events", query={"after": str(r.body["last_id"]), "limit": "3"})
    assert [e["message"] for e in r2.body["events"]] == ["Ereignis 1", "Ereignis 2", "Ereignis 3"]
    r3 = env.call("GET", "/v1/plans/plan-1/events", query={"after": str(r2.body["last_id"])})
    assert [e["message"] for e in r3.body["events"]] == ["Ereignis 4"]
    assert r3.body["events"][0]["actor"] is None
    r4 = env.call("GET", "/v1/plans/plan-1/events", query={"after": str(r3.body["last_id"])})
    assert r4.body == {"events": [], "last_id": r3.body["last_id"]}


def test_events_defaults_return_everything_up_to_200(env):
    put_plan(env)
    for n in range(250):
        env.store.append_event("plan-1", "note", str(n))
    r = env.call("GET", "/v1/plans/plan-1/events")
    assert len(r.body["events"]) == 200
    assert env.call("GET", "/v1/plans/plan-1/events", query={"limit": "500"}).body["events"].__len__() == 251


def test_events_without_any_event_echoes_after_as_last_id(env):
    env.store.save_plan(make_plan(), PlanState.DRAFT)
    assert env.call("GET", "/v1/plans/plan-1/events").body == {"events": [], "last_id": 0}
    assert env.call("GET", "/v1/plans/plan-1/events", query={"after": "7"}).body == {"events": [], "last_id": 7}


@pytest.mark.parametrize(
    "name, value",
    [
        ("after", "-1"), ("after", "abc"), ("after", ""), ("after", "1.5"), ("after", " 1"), ("after", "+1"),
        ("after", "1_0"), ("after", "²"), ("after", "9" * 40), ("after", str(2**63)),
        ("limit", "0"), ("limit", "501"), ("limit", "-3"), ("limit", "x"), ("limit", ""), ("limit", "9" * 40),
    ],
)
def test_events_bad_params_are_400_without_echo(env, name, value):
    put_plan(env)
    r = env.call("GET", "/v1/plans/plan-1/events", query={name: value})
    assert (r.status, r.body) == (400, {"error": f"Parameter '{name}' ungültig."})


def test_events_accept_boundaries(env):
    put_plan(env)
    assert env.call("GET", "/v1/plans/plan-1/events", query={"limit": "1"}).status == 200
    assert env.call("GET", "/v1/plans/plan-1/events", query={"limit": "500", "after": str(2**63 - 1)}).status == 200


# -- Teams settings --------------------------------------------------------------------------------------------

def test_teams_settings_never_return_url(env):
    assert env.call("GET", "/v1/settings/teams").body == {"configured": False}
    r = env.call("PUT", "/v1/settings/teams", {"url": URL})
    assert r.status == 204 and r.body is None
    r = env.call("GET", "/v1/settings/teams")
    assert (r.status, r.body) == (200, {"configured": True})
    assert "azure" not in text(r) and "SigS3cr3t" not in text(r)
    r = env.call("DELETE", "/v1/settings/teams")
    assert r.status == 204
    assert env.call("GET", "/v1/settings/teams").body == {"configured": False}


@pytest.mark.parametrize("url", ["http://example.com/x?sig=SigS3cr3t", "SigS3cr3t", "https://", "", "https://a b?sig=SigS3cr3t"])
def test_teams_invalid_url_is_422_without_url(env, url):
    r = env.call("PUT", "/v1/settings/teams", {"url": url})
    assert r.status == 422
    assert "SigS3cr3t" not in text(r) and "example.com" not in text(r)
    assert env.call("GET", "/v1/settings/teams").body == {"configured": False}


@pytest.mark.parametrize("body", [{}, {"url": None}, {"url": 5}, {"url": [URL]}])
def test_teams_url_must_be_text(env, body):
    r = env.call("PUT", "/v1/settings/teams", body)
    assert (r.status, r.body) == (400, {"error": "Feld 'url' fehlt oder ist kein Text."})


def test_teams_test_endpoint_reports_status(env):
    env.call("PUT", "/v1/settings/teams", {"url": URL})
    r = env.call("POST", "/v1/settings/teams/test")
    assert (r.status, r.body) == (200, {"status": 202})
    assert env.posts == [URL]
    env.post_result = 400  # Teams answered, just not happily: still the status, not an error
    assert env.call("POST", "/v1/settings/teams/test").body == {"status": 400}


def test_teams_test_endpoint_not_configured_is_409(env):
    r = env.call("POST", "/v1/settings/teams/test")
    assert (r.status, r.body) == (409, {"error": "Teams ist nicht eingerichtet."})
    assert env.posts == []


def test_teams_test_endpoint_teams_error_is_502(env):
    env.call("PUT", "/v1/settings/teams", {"url": URL})
    env.post_result = TeamsError("Teams nicht erreichbar (URLError).")
    r = env.call("POST", "/v1/settings/teams/test")
    assert (r.status, r.body) == (502, {"error": "Teams nicht erreichbar (URLError)."})


# -- monitoring ------------------------------------------------------------------------------------------------

def test_prtg_route_requires_monitoring_token(env):
    path = "/v1/monitoring/prtg"
    assert env.api.handle(Request("GET", path, {}, {}, b"")).status == 401
    assert env.call("GET", path).status == 401  # an admin token is not enough
    assert env.health_calls == 0
    mon = env.registry.set_monitoring_token()
    r = env.api.handle(Request("GET", path, {}, {"authorization": f"Bearer {mon}"}, b""))
    assert (r.status, r.body) == (200, {"prtg": {"result": [], "text": "ok"}})
    assert env.health_calls == 1


# -- actor record in the log (admin actions outside plans) -----------------------------------------------------

def _info_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.name == LOGGER.name and r.levelno == logging.INFO]


def test_put_profile_logs_customer_policy_and_actor(env, caplog):
    data = profile_to_dict(make_profile())
    data["name"] = SECRET
    data["pve_host"] = "geheimer-host.example"
    with caplog.at_level(logging.INFO, logger=LOGGER.name):
        assert env.call("PUT", "/v1/profile", data, token=env.kim).status == 204
    assert _info_lines(caplog) == ["Kundenprofil kunde-1 gespeichert von Kim (Fehlerverhalten: halt_and_wait)"]
    assert SECRET not in caplog.text and "geheimer-host" not in caplog.text


def test_invalid_profile_put_logs_nothing(env, caplog):
    with caplog.at_level(logging.INFO, logger=LOGGER.name):
        assert env.call("PUT", "/v1/profile", {"customer_id": "x"}).status == 422
    assert _info_lines(caplog) == []


def test_teams_settings_log_actor_but_never_the_url(env, caplog):
    with caplog.at_level(logging.INFO, logger=LOGGER.name):
        assert env.call("PUT", "/v1/settings/teams", {"url": URL}, token=env.kim).status == 204
        assert env.call("POST", "/v1/settings/teams/test", token=env.mae).status == 200
        assert env.call("DELETE", "/v1/settings/teams", token=env.kim).status == 204
    assert _info_lines(caplog) == [
        "Teams-Adresse geändert von Kim",
        "Teams-Testnachricht ausgelöst von Mae",
        "Teams-Adresse entfernt von Kim",
    ]
    assert "sig" not in caplog.text and "SigS3cr3t" not in caplog.text and "azure" not in caplog.text


def test_rejected_teams_url_logs_no_change(env, caplog):
    with caplog.at_level(logging.INFO, logger=LOGGER.name):
        assert env.call("PUT", "/v1/settings/teams", {"url": "http://x.example/?sig=SigS3cr3t"}).status == 422
        assert env.call("POST", "/v1/settings/teams/test").status == 409  # not configured: nothing triggered
    assert _info_lines(caplog) == []


# -- damaged profile.json (M4) ---------------------------------------------------------------------------------

DAMAGED = "Kundenprofil beschädigt – bitte neu speichern."


@pytest.fixture(params=["not json {", '{"customer_id": "kunde-1"}', "[1, 2]", '"text"'], ids=["syntax", "shape", "list", "str"])
def damaged_env(env, request):
    (env.profiles._path).write_text(request.param, encoding="utf-8")
    return env


def test_damaged_profile_get_is_409_with_text(damaged_env):
    r = damaged_env.call("GET", "/v1/profile")
    assert (r.status, r.body) == (409, {"error": DAMAGED})


def test_damaged_profile_blocks_save_plan_and_schedule_with_text(damaged_env):
    r = put_plan(damaged_env)
    assert (r.status, r.body) == (409, {"error": DAMAGED})
    damaged_env.store.save_plan(make_plan(), PlanState.DRAFT)
    r = damaged_env.call("POST", "/v1/plans/plan-1/schedule")
    assert (r.status, r.body) == (409, {"error": DAMAGED})
    assert damaged_env.store.plan_state("plan-1") == PlanState.DRAFT


def test_damaged_profile_can_be_repaired_with_put(damaged_env):
    assert damaged_env.call("PUT", "/v1/profile", profile_to_dict(make_profile())).status == 204
    assert damaged_env.call("GET", "/v1/profile").status == 200
    assert put_plan(damaged_env).status == 200
