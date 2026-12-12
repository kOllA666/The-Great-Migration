"""Routes for plans, the customer profile, Teams settings and PRTG monitoring (the socket-free API layer).

Every handler returns a ``Response``; errors raised by the commands are mapped by ``Api.handle``. Nothing here puts
credential values, the Teams URL or raw input into a response: error texts name fields or exception types only.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime

from pmcore.models import (
    CustomerProfile,
    MaintenanceWindow,
    MigrationPlan,
    plan_from_dict,
    plan_to_dict,
    profile_from_dict,
    profile_to_dict,
    validate_plan,
)
from pmcore.states import StepName, VmState
from pmworker.api import BadRequest, Context, Response, Route, _iso, error
from pmworker.commands import Invalid, PlanCommands
from pmworker.profile_store import ProfileStore
from pmworker.store import Store
from pmworker.teams import TeamsError, TeamsSettings, TeamsSink
from pmworker.vault import CredentialVault

_EVENTS_LIMIT_DEFAULT = 200
_EVENTS_LIMIT_MAX = 500
_SQLITE_MAX_INT = 2**63 - 1
_STEP_ORDER = {step: n for n, step in enumerate(StepName)}


def _no_content() -> Response:
    return Response(204, None)


def _unknown_plan(plan_id: str) -> Response:
    return error(404, f"Unbekannter Plan: {plan_id}")


def _malformed(what: str, reason: str) -> Response:
    return error(422, f"{what} ungültig: {reason}")


# -- field-type gate: runs before the *_from_dict calls, which accept almost any type ----------------------------
# A spec maps a field name to a predicate, or to ("list", spec) / ("dict", spec) / ("dict?", spec) for nested
# objects. The problem texts name the field only, never its value.


def _is_str(value: object) -> bool:
    return isinstance(value, str)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_str_or_none(value: object) -> bool:
    return value is None or isinstance(value, str)


def _is_int_or_none(value: object) -> bool:
    return value is None or _is_int(value)


def _is_str_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


_SOURCE_SPEC = {"kind": _is_str, "host": _is_str}
_VM_SPEC = {
    "vm_key": _is_str,
    "source": ("dict", _SOURCE_SPEC),
    "source_vm_name": _is_str,
    "path": _is_str,
    "target_node": _is_str,
    "target_storage": _is_str,
    "vmid": _is_int,
    "service_checks": ("list", {"port": _is_int}),
    "guest_credential_key": _is_str_or_none,
}
_WINDOW_SPEC = {"start_local": _is_str, "end_local": _is_str, "tz": _is_str}
_PLAN_SPEC = {
    "plan_id": _is_str,
    "customer_id": _is_str,
    "waves": ("list", {"vms": ("list", _VM_SPEC)}),
    "window": ("dict?", _WINDOW_SPEC),
    "max_parallel": _is_int,
    "package_set": _is_str,
    "required_credentials": _is_str_list,
}
_RESCHEDULE_SPEC = {"window": ("dict", _WINDOW_SPEC)}
_PROFILE_SPEC = {
    "customer_id": _is_str,
    "name": _is_str,
    "pve_host": _is_str,
    "pve_fingerprint": _is_str,
    "worker_host": _is_str,
    "worker_fingerprint": _is_str,
    "source_hosts": ("list", _SOURCE_SPEC),
    "network_map": (
        "list",
        {"source_network": _is_str, "source_vlan": _is_int_or_none, "bridge": _is_str, "vlan_tag": _is_int_or_none},
    ),
    "failure_policy": _is_str,
}


def _problem(data: object, spec: dict) -> str | None:
    """The first field of ``data`` that is missing or has the wrong type, as a German text; None if all fit."""
    assert isinstance(data, dict)
    for name, rule in spec.items():
        if name not in data:
            return f"Feld '{name}' fehlt."
        value = data[name]
        wrong = f"Feld '{name}' hat den falschen Typ."
        if callable(rule):
            if not rule(value):
                return wrong
            continue
        kind, sub = rule
        if kind == "dict?" and value is None:
            continue
        if kind == "list":
            if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
                return wrong
            items = value
        else:
            if not isinstance(value, dict):
                return wrong
            items = [value]
        for item in items:
            nested = _problem(item, sub)
            if nested is not None:
                return nested
    return None


def _parse_plan(data: dict) -> MigrationPlan | Response:
    """The plan from its dict. A structurally broken dict gives the 422 Response; semantic errors raise Invalid."""
    problem = _problem(data, _PLAN_SPEC)
    if problem is not None:
        return _malformed("Plan", problem)
    try:
        plan = plan_from_dict(data)
    except ValueError as exc:  # unknown enum value, unreadable date; the exception text may hold the input
        return _malformed("Plan", type(exc).__name__)
    try:
        problems = validate_plan(plan)
    except (OSError, OverflowError) as exc:
        # After the type gate only the window can still fail here: a time zone name the OS rejects (too long), or a
        # date whose UTC conversion leaves the supported range. Anything else is a bug and stays a 500.
        return _malformed("Plan", f"Wartungsfenster nicht auswertbar ({type(exc).__name__}).")
    if problems:
        raise Invalid(problems)
    return plan


def _parse_profile(data: dict) -> CustomerProfile | Response:
    problem = _problem(data, _PROFILE_SPEC)
    if problem is None and not data["customer_id"]:
        problem = "Feld 'customer_id' ist leer."
    if problem is not None:
        return _malformed("Profil", problem)
    try:
        return profile_from_dict(data)
    except ValueError as exc:  # unknown enum value; the exception text may hold the input
        return _malformed("Profil", type(exc).__name__)


def _int_param(ctx: Context, name: str, default: int, low: int, high: int) -> int:
    raw = ctx.request.query.get(name)
    if raw is None:
        return default
    # ASCII digits only (int() also takes signs, spaces, underscores and other scripts); the length cap comes first
    # so a huge number is never converted.
    if not re.fullmatch(r"[0-9]{1,19}", raw) or not low <= int(raw) <= high:
        raise BadRequest(f"Parameter '{name}' ungültig.")
    return int(raw)


def _plan_exists(store: Store, plan_id: str) -> bool:
    try:
        store.plan_state(plan_id)
    except KeyError:
        return False
    return True


def plan_routes(commands: PlanCommands, store: Store, vault: CredentialVault, profiles: ProfileStore) -> list[Route]:
    def get_profile(ctx: Context) -> Response:
        profile = profiles.load()
        if profile is None:
            return error(404, "Kein Kundenprofil gespeichert.")
        return Response(200, profile_to_dict(profile))

    def put_profile(ctx: Context) -> Response:
        assert ctx.actor is not None
        profile = _parse_profile(ctx.json())
        if isinstance(profile, Response):
            return profile
        profiles.save(profile)
        ctx.log.info(
            "Kundenprofil %s gespeichert von %s (Fehlerverhalten: %s)",
            profile.customer_id, ctx.actor.name, profile.failure_policy.value,
        )
        return _no_content()

    def list_plans(ctx: Context) -> Response:
        listed = []
        for plan_id, state in store.list_plans():
            listed.append(
                {
                    "plan_id": plan_id,
                    "customer_id": store.load_plan(plan_id).customer_id,
                    "state": state.value,
                    "started_at": _iso_or_none(store.started_at(plan_id)),
                }
            )
        return Response(200, listed)

    def get_plan(ctx: Context) -> Response:
        plan_id = ctx.params["plan_id"]
        try:
            plan = store.load_plan(plan_id)
            state = store.plan_state(plan_id)
        except KeyError:
            return _unknown_plan(plan_id)
        states = store.vm_states(plan_id)
        records = store.step_records(plan_id)
        vms = {}
        for wave in plan.waves:
            for vm in wave.vms:
                steps = sorted(
                    ((step, rec) for (key, step), rec in records.items() if key == vm.vm_key),
                    key=lambda item: _STEP_ORDER[item[0]],
                )
                vms[vm.vm_key] = {
                    "state": states.get(vm.vm_key, VmState.PENDING).value,
                    "steps": {
                        step.value: {
                            "status": rec.status.value,
                            "detail": rec.detail,
                            "needs_rework": rec.needs_rework,
                            "data": rec.data,
                            "started_at": _iso_or_none(rec.started_at),
                            "finished_at": _iso_or_none(rec.finished_at),
                        }
                        for step, rec in steps
                    },
                }
        missing = set(vault.missing(plan_id, plan.required_credentials))
        credentials = {}
        for key in plan.required_credentials:
            present = key not in missing
            credentials[key] = {"present": present, "entered_by": vault.entered_by(plan_id, key) if present else None}
        return Response(
            200,
            {
                "plan": plan_to_dict(plan),
                "state": state.value,
                "started_at": _iso_or_none(store.started_at(plan_id)),
                "vms": vms,
                "credentials": credentials,
            },
        )

    def put_plan(ctx: Context) -> Response:
        assert ctx.actor is not None
        plan_id = ctx.params["plan_id"]
        body = ctx.json()
        if body.get("plan_id") != plan_id:
            raise BadRequest("Die Plan-ID im Körper stimmt nicht mit dem Pfad überein.")
        plan = _parse_plan(body)
        if isinstance(plan, Response):
            return plan
        return Response(200, {"state": commands.save_plan(plan, ctx.actor).value})

    def state_command(name: str) -> Callable[[Context], Response]:
        def handler(ctx: Context) -> Response:
            assert ctx.actor is not None
            state = getattr(commands, name)(ctx.params["plan_id"], ctx.actor)
            return Response(200, {"state": state.value})

        return handler

    def reschedule(ctx: Context) -> Response:
        assert ctx.actor is not None
        body = ctx.json()
        problem = _problem(body, _RESCHEDULE_SPEC)
        if problem is not None:
            return _malformed("Wartungsfenster", problem)
        raw = body["window"]
        try:
            window = MaintenanceWindow(
                start_local=datetime.fromisoformat(raw["start_local"]),
                end_local=datetime.fromisoformat(raw["end_local"]),
                tz=raw["tz"],
            )
        except ValueError as exc:  # unreadable date; the exception text may hold the input
            return _malformed("Wartungsfenster", type(exc).__name__)
        state = commands.reschedule(ctx.params["plan_id"], window, ctx.actor)
        return Response(200, {"state": state.value})

    def reset_vm(ctx: Context) -> Response:
        assert ctx.actor is not None
        commands.reset_vm(ctx.params["plan_id"], ctx.params["vm_key"], ctx.actor)
        return _no_content()

    def enter_credentials(ctx: Context) -> Response:
        assert ctx.actor is not None
        values = ctx.json().get("values")
        if not isinstance(values, dict) or not all(isinstance(v, str) for v in values.values()):
            raise BadRequest("Feld 'values' muss ein Objekt mit Text-Werten sein.")
        keys = commands.enter_credentials(ctx.params["plan_id"], values, ctx.actor)
        return Response(200, {"stored": keys})

    def events(ctx: Context) -> Response:
        plan_id = ctx.params["plan_id"]
        after = _int_param(ctx, "after", 0, 0, _SQLITE_MAX_INT)
        limit = _int_param(ctx, "limit", _EVENTS_LIMIT_DEFAULT, 1, _EVENTS_LIMIT_MAX)
        if not _plan_exists(store, plan_id):
            return _unknown_plan(plan_id)
        rows = store.events_since(plan_id, after, limit)
        return Response(
            200,
            {
                "events": [
                    {"id": event_id, "at": _iso(e.at), "kind": e.kind, "message": e.message, "actor": e.actor}
                    for event_id, e in rows
                ],
                "last_id": rows[-1][0] if rows else after,
            },
        )

    return [
        Route("GET", "/v1/profile", get_profile, "admin"),
        Route("PUT", "/v1/profile", put_profile, "admin"),
        Route("GET", "/v1/plans", list_plans, "admin"),
        Route("GET", "/v1/plans/{plan_id}", get_plan, "admin"),
        Route("PUT", "/v1/plans/{plan_id}", put_plan, "admin"),
        Route("POST", "/v1/plans/{plan_id}/schedule", state_command("schedule"), "admin"),
        Route("POST", "/v1/plans/{plan_id}/resume", state_command("resume"), "admin"),
        Route("POST", "/v1/plans/{plan_id}/reschedule", reschedule, "admin"),
        Route("POST", "/v1/plans/{plan_id}/cancel", state_command("cancel"), "admin"),
        Route("POST", "/v1/plans/{plan_id}/vms/{vm_key}/reset", reset_vm, "admin"),
        Route("PUT", "/v1/plans/{plan_id}/credentials", enter_credentials, "admin"),
        Route("GET", "/v1/plans/{plan_id}/events", events, "admin"),
    ]


def _iso_or_none(at) -> str | None:
    return None if at is None else _iso(at)


def settings_routes(teams: TeamsSettings, sink: TeamsSink) -> list[Route]:
    def get_teams(ctx: Context) -> Response:
        return Response(200, {"configured": teams.configured()})

    def put_teams(ctx: Context) -> Response:
        assert ctx.actor is not None
        url = ctx.json().get("url")
        if not isinstance(url, str):
            raise BadRequest("Feld 'url' fehlt oder ist kein Text.")
        try:
            teams.save(url)
        except ValueError as exc:  # validate_webhook_url: its texts never contain the URL
            return error(422, str(exc))
        ctx.log.info("Teams-Adresse geändert von %s", ctx.actor.name)
        return _no_content()

    def delete_teams(ctx: Context) -> Response:
        assert ctx.actor is not None
        teams.clear()
        ctx.log.info("Teams-Adresse entfernt von %s", ctx.actor.name)
        return _no_content()

    def test_teams(ctx: Context) -> Response:
        assert ctx.actor is not None
        if not teams.configured():
            return error(409, "Teams ist nicht eingerichtet.")
        ctx.log.info("Teams-Testnachricht ausgelöst von %s", ctx.actor.name)
        try:
            return Response(200, {"status": sink.send_test()})
        except TeamsError as exc:  # URL-free by contract
            return error(502, str(exc))

    return [
        Route("GET", "/v1/settings/teams", get_teams, "admin"),
        Route("PUT", "/v1/settings/teams", put_teams, "admin"),
        Route("DELETE", "/v1/settings/teams", delete_teams, "admin"),
        Route("POST", "/v1/settings/teams/test", test_teams, "admin"),
    ]


def monitoring_routes(health: Callable[[], dict]) -> list[Route]:
    return [Route("GET", "/v1/monitoring/prtg", lambda ctx: Response(200, health()), "monitoring")]
