"""Socket-free API core: routing, authentication, JSON parsing and error mapping, plus the identity endpoints.

``Api.handle`` turns a ``Request`` into a ``Response`` and never raises. The HTTPS server (a later task) only moves
bytes in and out. Every error body is ``{"error": text}``. Request bodies, tokens, codes and Authorization headers
never end up in a log line or a response; an unexpected exception is logged by type name only.
"""

import base64
import binascii
import json
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal

from pmworker.admins import (
    INVITE_TTL_DEFAULT,
    INVITE_TTL_MAX,
    AdminIdentity,
    AdminRegistry,
    EnrollmentError,
    EnrollmentLocked,
)
from pmworker.commands import CommandError, Invalid
from pmworker.profile_store import ProfileDamaged

API_VERSION = 1

_NOT_AN_OBJECT = "Anfrage ist kein gültiges JSON-Objekt."
_TTL_MAX_MINUTES = INVITE_TTL_MAX // timedelta(minutes=1)
_TTL_DEFAULT_MINUTES = INVITE_TTL_DEFAULT // timedelta(minutes=1)


class BadRequest(Exception):
    """The request itself is malformed (maps to 400); the text goes to the client, so keep input out of it."""


@dataclass(frozen=True)
class Request:
    method: str
    path: str
    query: dict[str, str]
    headers: dict[str, str]  # names lower-case
    body: bytes


@dataclass(frozen=True)
class Response:
    status: int
    body: dict | list | None
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class Context:
    request: Request
    params: dict[str, str]
    actor: AdminIdentity | None
    # The Api's logger, for the one actor line of admin actions outside plans (never values, tokens, codes, URLs).
    log: logging.Logger = field(default_factory=lambda: logging.getLogger("pmworker.api"))

    def json(self, *, allow_empty: bool = False) -> dict:
        """The body as a JSON object. With ``allow_empty`` a blank body counts as ``{}``."""
        if allow_empty and not self.request.body.strip():
            return {}
        try:
            value = json.loads(self.request.body.decode("utf-8"))
        except (ValueError, RecursionError):  # bad JSON, bad UTF-8 (both ValueError), absurd nesting
            raise BadRequest(_NOT_AN_OBJECT) from None
        if not isinstance(value, dict):
            raise BadRequest(_NOT_AN_OBJECT)
        return value


@dataclass(frozen=True)
class Route:
    method: str
    pattern: str  # "{name}" matches one path segment
    handler: Callable[[Context], Response]
    auth: Literal["admin", "monitoring", "none"]


def error(status: int, message: str, **extra: object) -> Response:
    return Response(status, {"error": message, **extra})


_UNAUTHENTICATED = Response(401, {"error": "Nicht angemeldet."}, {"WWW-Authenticate": "Bearer"})


def _compile(pattern: str) -> re.Pattern[str]:
    parts = re.split(r"\{(\w+)\}", pattern)  # literal, name, literal, name, ...
    regex = "".join(
        f"(?P<{part}>[^/]+)" if i % 2 else re.escape(part) for i, part in enumerate(parts)
    )
    return re.compile(regex)


def _credential(headers: dict[str, str], schemes: tuple[str, ...]) -> tuple[str, str] | None:
    """Scheme (lower-case) and credential from the Authorization header, if its scheme is one of ``schemes``."""
    parts = headers.get("authorization", "").split(None, 1)
    if len(parts) != 2 or parts[0].lower() not in schemes:
        return None
    return parts[0].lower(), parts[1].strip()


def _basic_password(credential: str) -> str | None:
    try:
        decoded = base64.b64decode(credential, validate=True).decode("utf-8")
    except (binascii.Error, ValueError):  # bad base64, non-ASCII text, bad UTF-8
        return None
    _user, colon, password = decoded.partition(":")
    return password if colon else None


class Api:
    def __init__(self, routes: Sequence[Route], registry: AdminRegistry, log: logging.Logger) -> None:
        self._routes = [(route, _compile(route.pattern)) for route in routes]
        self._registry = registry
        self._log = log

    def handle(self, request: Request) -> Response:
        route: Route | None = None
        try:
            route, params = self._resolve(request)
            if isinstance(route, Response):
                return route
            actor = None
            if route.auth == "admin":
                actor = self._authenticate_admin(request)
                if actor is None:
                    return _UNAUTHENTICATED
            elif route.auth == "monitoring" and not self._monitoring_ok(request):
                return _UNAUTHENTICATED
            return route.handler(Context(request, params, actor, self._log))
        except BadRequest as exc:
            return error(400, str(exc))
        except Invalid as exc:
            return error(exc.status, str(exc), errors=exc.errors)
        except CommandError as exc:
            return error(exc.status, str(exc))
        except ProfileDamaged as exc:  # the text names no file content; PUT /v1/profile repairs it
            return error(409, str(exc))
        except EnrollmentLocked:
            return error(429, "Zu viele Fehlversuche, bitte in 10 Minuten erneut versuchen.")
        except EnrollmentError as exc:
            return error(403, str(exc))
        except Exception as exc:  # noqa: BLE001 - the dispatcher must not raise
            # Type name only: the message or traceback could carry request data (codes, tokens, passwords).
            where = route.pattern if isinstance(route, Route) else "-"
            self._log.error("Unbehandelte Ausnahme (%s) in Route %s", type(exc).__name__, where)
            return error(500, "Interner Fehler.")

    def _resolve(self, request: Request) -> tuple[Route, dict[str, str]] | tuple[Response, None]:
        path_matched = False
        for route, regex in self._routes:
            match = regex.fullmatch(request.path)
            if match is None:
                continue
            path_matched = True
            if route.method == request.method:
                return route, match.groupdict()
        if path_matched:
            return error(405, "Methode nicht erlaubt."), None
        return error(404, "Unbekannter Endpunkt."), None

    def _authenticate_admin(self, request: Request) -> AdminIdentity | None:
        found = _credential(request.headers, ("bearer",))
        return None if found is None else self._registry.authenticate(found[1])

    def _monitoring_ok(self, request: Request) -> bool:
        found = _credential(request.headers, ("bearer", "basic"))
        if found is None:
            return False
        scheme, credential = found
        token = credential if scheme == "bearer" else _basic_password(credential)
        return token is not None and self._registry.check_monitoring_token(token)


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat()


def _text_field(body: dict, name: str) -> str:
    value = body.get(name)
    if not isinstance(value, str):
        raise BadRequest(f"Feld '{name}' fehlt oder ist kein Text.")
    return value


def admin_routes(registry: AdminRegistry, version: str) -> list[Route]:
    def info(ctx: Context) -> Response:
        return Response(200, {"version": version, "api": API_VERSION})

    def enroll(ctx: Context) -> Response:
        body = ctx.json()
        code = _text_field(body, "code")
        name = _text_field(body, "name")
        identity, token = registry.redeem(code, name)
        return Response(201, {"admin_id": identity.admin_id, "name": identity.name, "token": token})

    def list_admins(ctx: Context) -> Response:
        return Response(
            200,
            [
                {
                    "admin_id": a.admin_id,
                    "name": a.name,
                    "created_at": _iso(a.created_at),
                    "created_by": a.created_by,
                    "revoked": a.revoked_at is not None,
                }
                for a in registry.list_admins()
            ],
        )

    def invite(ctx: Context) -> Response:
        assert ctx.actor is not None
        body = ctx.json(allow_empty=True)
        minutes = body.get("ttl_minutes", _TTL_DEFAULT_MINUTES)
        if not isinstance(minutes, int) or isinstance(minutes, bool) or not 1 <= minutes <= _TTL_MAX_MINUTES:
            raise BadRequest(f"Feld 'ttl_minutes' muss eine ganze Zahl von 1 bis {_TTL_MAX_MINUTES} sein.")
        code, expires_at = registry.create_code(
            ctx.actor.name, timedelta(minutes=minutes), creator_id=ctx.actor.admin_id
        )
        ctx.log.info("Einladung erstellt von %s (gültig %d Minuten)", ctx.actor.name, minutes)
        return Response(201, {"code": code, "expires_at": _iso(expires_at)})

    def revoke(ctx: Context) -> Response:
        assert ctx.actor is not None
        admin_id = ctx.params["admin_id"]
        target = next((a for a in registry.list_admins() if a.admin_id == admin_id), None)
        if target is None:
            return error(404, "Unbekannter Admin.")
        try:
            registry.revoke(admin_id)
        except KeyError:
            return error(404, "Unbekannter Admin.")
        ctx.log.info("Admin %s widerrufen von %s", target.name, ctx.actor.name)
        return Response(204, None)

    def monitoring_token(ctx: Context) -> Response:
        assert ctx.actor is not None
        token = registry.set_monitoring_token()
        ctx.log.info("Monitoring-Token neu erzeugt von %s", ctx.actor.name)
        return Response(201, {"token": token})

    return [
        Route("GET", "/v1/info", info, "none"),
        Route("POST", "/v1/enroll", enroll, "none"),
        Route("GET", "/v1/admins", list_admins, "admin"),
        Route("POST", "/v1/admins/invitations", invite, "admin"),
        Route("DELETE", "/v1/admins/{admin_id}", revoke, "admin"),
        Route("POST", "/v1/settings/monitoring-token", monitoring_token, "admin"),
    ]
