import base64
import json
import logging
from datetime import UTC, datetime

import pytest
from fakes import FakeClock

from pmworker import __version__
from pmworker.admins import CONSOLE, CONSOLE_CODE_TTL, AdminRegistry
from pmworker.api import (
    Api,
    BadRequest,
    Context,
    Request,
    Response,
    Route,
    admin_routes,
    error,
)
from pmworker.commands import Conflict, Invalid

BAD_CODE = "AAAA-AAAA-AAAA"
LOGGER = logging.getLogger("pmworker.test_api")


@pytest.fixture
def clock():
    return FakeClock(datetime(2026, 12, 11, 10, 0, tzinfo=UTC))


@pytest.fixture
def registry(tmp_path, clock):
    reg = AdminRegistry(tmp_path / "admins.sqlite", clock)
    yield reg
    reg.close()


@pytest.fixture
def api(registry):
    return Api(admin_routes(registry, __version__), registry, LOGGER)


def req(method, path, body=b"", headers=None, query=None):
    return Request(method, path, query or {}, headers or {}, body)


def get(path, token=None, **kw):
    return req("GET", path, headers=_auth(token), **kw)


def post(path, body=b"", token=None):
    if isinstance(body, dict):
        body = json.dumps(body).encode()
    return req("POST", path, body, headers=_auth(token))


def delete(path, token=None):
    return req("DELETE", path, headers=_auth(token))


def _auth(token):
    return {} if token is None else {"authorization": f"Bearer {token}"}


def enroll(api, registry, name="Mae"):
    code, _ = registry.create_code(CONSOLE, CONSOLE_CODE_TTL)
    r = api.handle(post("/v1/enroll", {"code": code, "name": name}))
    assert r.status == 201, r.body
    return r.body


def _extra_routes(registry, *extra):
    return Api([*admin_routes(registry, __version__), *extra], registry, LOGGER)


# -- info / enroll / admins ----------------------------------------------------


def test_info_without_login(api):
    r = api.handle(get("/v1/info"))
    assert r.status == 200
    assert r.body == {"version": __version__, "api": 1}


def test_enroll_then_list_admins_with_token(api, registry, clock):
    body = enroll(api, registry, "Mae")
    assert set(body) == {"admin_id", "name", "token"}
    assert body["name"] == "Mae" and body["token"].startswith("pmw_")
    r = api.handle(get("/v1/admins", token=body["token"]))
    assert r.status == 200
    assert r.body == [
        {
            "admin_id": body["admin_id"],
            "name": "Mae",
            "created_at": clock.now().isoformat(),
            "created_by": CONSOLE,
            "revoked": False,
        }
    ]
    json.dumps(r.body)  # JSON-serializable


def test_missing_or_bad_token_is_401_with_header(api):
    for headers in (
        {},
        {"authorization": "Bearer pmw_nope"},
        {"authorization": "Bearer"},
        {"authorization": "Token abc"},
        {"authorization": ""},
    ):
        r = api.handle(req("GET", "/v1/admins", headers=headers))
        assert r.status == 401, headers
        assert r.headers["WWW-Authenticate"] == "Bearer"
        assert r.body == {"error": "Nicht angemeldet."}


def test_bearer_scheme_is_case_insensitive(api, registry):
    token = enroll(api, registry)["token"]
    r = api.handle(req("GET", "/v1/admins", headers={"authorization": f"bearer {token}"}))
    assert r.status == 200


def test_revoked_admin_gets_401_on_next_request(api, registry):
    first = enroll(api, registry, "Mae")
    second = enroll(api, registry, "Jo")
    assert api.handle(get("/v1/admins", token=second["token"])).status == 200
    r = api.handle(delete(f"/v1/admins/{second['admin_id']}", token=first["token"]))
    assert r.status == 204 and r.body is None
    assert api.handle(get("/v1/admins", token=second["token"])).status == 401
    listed = api.handle(get("/v1/admins", token=first["token"])).body
    assert {a["name"]: a["revoked"] for a in listed} == {"Mae": False, "Jo": True}


def test_delete_unknown_admin_is_404(api, registry):
    token = enroll(api, registry)["token"]
    r = api.handle(delete("/v1/admins/doesnotexist", token=token))
    assert r.status == 404
    assert r.body == {"error": "Unbekannter Admin."}


def test_invitation_records_inviter(api, registry, clock):
    mae = enroll(api, registry, "Mae")
    r = api.handle(post("/v1/admins/invitations", b"", token=mae["token"]))
    assert r.status == 201
    assert set(r.body) == {"code", "expires_at"}
    assert r.body["expires_at"] == "2026-12-11T11:00:00+00:00"  # default 60 minutes
    joined = api.handle(post("/v1/enroll", {"code": r.body["code"], "name": "Jo"}))
    assert joined.status == 201
    listed = api.handle(get("/v1/admins", token=mae["token"])).body
    jo = next(a for a in listed if a["name"] == "Jo")
    assert jo["created_by"] == "Mae"


def test_invitation_of_a_revoked_admin_is_refused_with_the_generic_text(api, registry):
    mae = enroll(api, registry, "Mae")
    kim = enroll(api, registry, "Kim")
    code = api.handle(post("/v1/admins/invitations", b"", token=kim["token"])).body["code"]
    assert api.handle(delete(f"/v1/admins/{kim['admin_id']}", token=mae["token"])).status == 204
    r = api.handle(post("/v1/enroll", {"code": code, "name": "Jo"}))
    assert (r.status, r.body) == (403, {"error": "Freischaltcode ungültig, abgelaufen oder schon benutzt."})


def test_reserved_name_is_403_and_does_not_lock(api, registry):
    code, _ = registry.create_code(CONSOLE, CONSOLE_CODE_TTL)
    for _ in range(6):
        r = api.handle(post("/v1/enroll", {"code": code, "name": "KONSOLE"}))
        assert (r.status, r.body) == (403, {"error": "Dieser Name ist reserviert."})
    assert api.handle(post("/v1/enroll", {"code": code, "name": "Mae"})).status == 201


def test_invitation_with_ttl(api, registry):
    token = enroll(api, registry)["token"]
    r = api.handle(post("/v1/admins/invitations", {"ttl_minutes": 1440}, token=token))
    assert r.status == 201
    assert r.body["expires_at"] == "2026-12-12T10:00:00+00:00"


@pytest.mark.parametrize("ttl", [0, -5, 1441, True, False, 1.5, "60", None, [60]])
def test_invitation_bad_ttl_is_400(api, registry, ttl):
    token = enroll(api, registry)["token"]
    r = api.handle(post("/v1/admins/invitations", {"ttl_minutes": ttl}, token=token))
    assert r.status == 400
    assert r.body == {"error": "Feld 'ttl_minutes' muss eine ganze Zahl von 1 bis 1440 sein."}


def test_invitation_body_must_be_object_if_present(api, registry):
    token = enroll(api, registry)["token"]
    assert api.handle(post("/v1/admins/invitations", b"[1]", token=token)).status == 400
    assert api.handle(post("/v1/admins/invitations", b"   ", token=token)).status == 201


def test_monitoring_token_endpoint(api, registry):
    token = enroll(api, registry)["token"]
    assert api.handle(post("/v1/settings/monitoring-token")).status == 401
    r = api.handle(post("/v1/settings/monitoring-token", token=token))
    assert r.status == 201
    assert r.body["token"].startswith("pmm_")
    assert registry.check_monitoring_token(r.body["token"])


# -- actor record in the log (admin actions outside plans) ----------------------


def _info_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.name == LOGGER.name and r.levelno == logging.INFO]


def test_invitation_logs_actor_and_minutes_but_not_the_code(api, registry, caplog):
    token = enroll(api, registry, "Mae")["token"]
    with caplog.at_level(logging.INFO, logger=LOGGER.name):
        r = api.handle(post("/v1/admins/invitations", {"ttl_minutes": 30}, token=token))
    assert _info_lines(caplog) == ["Einladung erstellt von Mae (gültig 30 Minuten)"]
    assert r.body["code"] not in caplog.text and r.body["code"].replace("-", "") not in caplog.text


def test_revoke_logs_revoked_name_and_actor(api, registry, caplog):
    mae = enroll(api, registry, "Mae")
    jo = enroll(api, registry, "Jo")
    with caplog.at_level(logging.INFO, logger=LOGGER.name):
        assert api.handle(delete(f"/v1/admins/{jo['admin_id']}", token=mae["token"])).status == 204
    assert _info_lines(caplog) == ["Admin Jo widerrufen von Mae"]
    assert jo["token"] not in caplog.text


def test_revoke_of_unknown_admin_stays_404_and_logs_nothing(api, registry, caplog):
    token = enroll(api, registry, "Mae")["token"]
    with caplog.at_level(logging.INFO, logger=LOGGER.name):
        r = api.handle(delete("/v1/admins/doesnotexist", token=token))
    assert (r.status, r.body) == (404, {"error": "Unbekannter Admin."})
    assert _info_lines(caplog) == []


def test_monitoring_token_logs_actor_but_not_the_token(api, registry, caplog):
    token = enroll(api, registry, "Mae")["token"]
    with caplog.at_level(logging.INFO, logger=LOGGER.name):
        r = api.handle(post("/v1/settings/monitoring-token", token=token))
    assert _info_lines(caplog) == ["Monitoring-Token neu erzeugt von Mae"]
    assert r.body["token"] not in caplog.text


def test_context_has_a_log_by_default():
    assert Context(req("GET", "/x"), {}, None).log.name == "pmworker.api"


# -- request parsing -----------------------------------------------------------


def test_bad_json_is_400_without_echo(api):
    r = api.handle(post("/v1/enroll", b'{"code": "S3cr3t-X",'))
    assert r.status == 400 and "S3cr3t-X" not in json.dumps(r.body)
    assert r.body == {"error": "Anfrage ist kein gültiges JSON-Objekt."}


@pytest.mark.parametrize("raw", [b"[]", b'"S3cr3t-X"', b"5", b"null", b"\xff\xfe{}", b"", b"[" * 100000])
def test_non_object_or_garbage_body_is_400(api, raw):
    r = api.handle(post("/v1/enroll", raw))
    assert r.status == 400
    assert r.body == {"error": "Anfrage ist kein gültiges JSON-Objekt."}


@pytest.mark.parametrize(
    "payload, field",
    [
        ({"name": "Jo"}, "code"),
        ({"code": 123, "name": "Jo"}, "code"),
        ({"code": None, "name": "Jo"}, "code"),
        ({"code": BAD_CODE}, "name"),
        ({"code": BAD_CODE, "name": ["Jo"]}, "name"),
    ],
)
def test_enroll_field_types_are_checked(api, payload, field):
    r = api.handle(post("/v1/enroll", payload))
    assert r.status == 400
    assert r.body == {"error": f"Feld '{field}' fehlt oder ist kein Text."}


def test_bad_code_is_403_without_echo(api):
    r = api.handle(post("/v1/enroll", {"code": BAD_CODE, "name": "Jo"}))
    assert r.status == 403
    assert BAD_CODE not in json.dumps(r.body)


def test_lockout_is_429(api):
    statuses = [
        api.handle(post("/v1/enroll", {"code": BAD_CODE, "name": "Jo"})).status for _ in range(6)
    ]
    assert statuses == [403, 403, 403, 403, 403, 429]
    r = api.handle(post("/v1/enroll", {"code": BAD_CODE, "name": "Jo"}))
    assert r.body == {"error": "Zu viele Fehlversuche, bitte in 10 Minuten erneut versuchen."}


def test_get_and_delete_bodies_are_ignored(api, registry):
    token = enroll(api, registry)["token"]
    r = api.handle(req("GET", "/v1/admins", b"not json \xff", headers=_auth(token)))
    assert r.status == 200
    r = api.handle(req("DELETE", "/v1/admins/zzz", b"{{{", headers=_auth(token)))
    assert r.status == 404


# -- routing / auth modes / error mapping ---------------------------------------


def test_unknown_path_404_and_wrong_method_405(api, registry):
    r = api.handle(get("/v1/nope"))
    assert r.status == 404 and r.body == {"error": "Unbekannter Endpunkt."}
    r = api.handle(post("/v1/info"))
    assert r.status == 405 and r.body == {"error": "Methode nicht erlaubt."}
    r = api.handle(get("/v1/admins/invitations/extra"))
    assert r.status == 404
    r = api.handle(get("/v1/admins/"))
    assert r.status == 404


def test_path_params_match_single_segment(registry):
    seen = []

    def handler(ctx):
        seen.append(dict(ctx.params))
        return Response(200, {})

    api = _extra_routes(registry, Route("GET", "/v1/x/{a}/y/{b}", handler, "none"))
    assert api.handle(get("/v1/x/1/y/2")).status == 200
    assert api.handle(get("/v1/x/1/2/y/2")).status == 404
    assert api.handle(get("/v1/x//y/2")).status == 404
    assert seen == [{"a": "1", "b": "2"}]


def test_admin_token_not_accepted_for_monitoring_route(registry):
    api = _extra_routes(registry, Route("GET", "/v1/mon", lambda ctx: Response(200, {"ok": True}), "monitoring"))
    admin = enroll(api, registry)["token"]
    mon = registry.set_monitoring_token()
    assert api.handle(get("/v1/mon", token=admin)).status == 401
    assert api.handle(get("/v1/mon")).status == 401
    ok = api.handle(get("/v1/mon", token=mon))
    assert ok.status == 200
    # and a monitoring token does not open admin routes
    assert api.handle(get("/v1/admins", token=mon)).status == 401


def test_monitoring_route_has_no_actor(registry):
    actors = []

    def handler(ctx):
        actors.append(ctx.actor)
        return Response(200, {})

    api = _extra_routes(registry, Route("GET", "/v1/mon", handler, "monitoring"))
    api.handle(get("/v1/mon", token=registry.set_monitoring_token()))
    assert actors == [None]


def test_admin_route_gets_actor(registry):
    actors = []

    def handler(ctx):
        actors.append(ctx.actor)
        return Response(200, {})

    api = _extra_routes(registry, Route("GET", "/v1/who", handler, "admin"))
    enroll(api, registry, "Mae")
    token = enroll(api, registry, "Jo")["token"]
    api.handle(get("/v1/who", token=token))
    assert [a.name for a in actors] == ["Jo"]


def _basic(user, password):
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def test_basic_auth_with_monitoring_token_accepted(registry):
    api = _extra_routes(registry, Route("GET", "/v1/mon", lambda ctx: Response(200, {}), "monitoring"))
    mon = registry.set_monitoring_token()
    ok = api.handle(req("GET", "/v1/mon", headers={"authorization": _basic("prtg", mon)}))
    assert ok.status == 200
    ok = api.handle(req("GET", "/v1/mon", headers={"authorization": _basic("", mon).replace("Basic", "basic")}))
    assert ok.status == 200
    bad = api.handle(req("GET", "/v1/mon", headers={"authorization": _basic("prtg", "pmm_wrong")}))
    assert bad.status == 401 and bad.headers["WWW-Authenticate"] == "Bearer"


def test_basic_auth_is_not_accepted_for_admin_routes(api, registry):
    token = enroll(api, registry)["token"]
    r = api.handle(req("GET", "/v1/admins", headers={"authorization": _basic("x", token)}))
    assert r.status == 401


@pytest.mark.parametrize(
    "value",
    [
        "Basic !!!not-base64!!!",
        "Basic " + base64.b64encode(b"no-colon-here").decode(),
        "Basic " + base64.b64encode(b"\xff\xfe:\xff").decode(),
        "Basic",
        "Basic ",
        "Basic äö",
    ],
)
def test_malformed_basic_is_401_not_500(registry, value):
    api = _extra_routes(registry, Route("GET", "/v1/mon", lambda ctx: Response(200, {}), "monitoring"))
    registry.set_monitoring_token()
    r = api.handle(req("GET", "/v1/mon", headers={"authorization": value}))
    assert r.status == 401


def test_handler_crash_is_500_and_logs_only_type(registry, caplog):
    def boom(ctx):
        raise RuntimeError("S3cr3t-X in message")

    api = _extra_routes(registry, Route("POST", "/v1/boom", boom, "none"))
    with caplog.at_level(logging.DEBUG):
        r = api.handle(post("/v1/boom", {"password": "S3cr3t-X"}))
    assert r.status == 500 and r.body == {"error": "Interner Fehler."}
    text = caplog.text
    assert "RuntimeError" in text
    assert "S3cr3t-X" not in text
    assert all(rec.exc_info is None for rec in caplog.records)


def test_errors_never_log_body_or_token(registry, caplog):
    api = _extra_routes(registry)
    with caplog.at_level(logging.DEBUG):
        api.handle(post("/v1/enroll", b'{"code": "S3cr3t-X",'))
        api.handle(req("GET", "/v1/admins", headers={"authorization": "Bearer pmw_S3cr3t-X"}))
    assert "S3cr3t-X" not in caplog.text


def test_exception_mapping(registry):
    def bad(ctx):
        raise BadRequest("kaputt")

    def invalid(ctx):
        raise Invalid(["a falsch", "b falsch"])

    def conflict(ctx):
        raise Conflict("Zustand passt nicht.")

    api = _extra_routes(
        registry,
        Route("GET", "/v1/bad", bad, "none"),
        Route("GET", "/v1/invalid", invalid, "none"),
        Route("GET", "/v1/conflict", conflict, "none"),
    )
    r = api.handle(get("/v1/bad"))
    assert (r.status, r.body) == (400, {"error": "kaputt"})
    r = api.handle(get("/v1/invalid"))
    assert r.status == 422
    assert r.body == {"error": "a falsch; b falsch", "errors": ["a falsch", "b falsch"]}
    r = api.handle(get("/v1/conflict"))
    assert (r.status, r.body) == (409, {"error": "Zustand passt nicht."})


def test_error_helper():
    r = error(422, "text", errors=["x"])
    assert r.status == 422 and r.body == {"error": "text", "errors": ["x"]}


def test_context_json_helper():
    ctx = Context(req("POST", "/x", b'{"a": 1}'), {}, None)
    assert ctx.json() == {"a": 1}
