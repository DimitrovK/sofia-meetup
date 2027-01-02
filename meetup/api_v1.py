"""The versioned public API: ``/v1`` read endpoints, their response models and the one error shape.

The read handlers are the same callables that serve ``/api/*`` (see the module docstring of ``meetup.app``
for every field); ``/v1`` only adds response models and ``{"error": code, "detail": str|null}`` error bodies.
``POST /v1/meet`` is a stateless meet-up: the room's decision (``_State.meet_once``) for two origins sent
in the request, sharing the rooms' compute queue. Coordinates are never logged.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Literal

from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.routing import APIRoute
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.cors import CORSMiddleware

from meetup.inference import RateLimit

if TYPE_CHECKING:
    from meetup.app import _State

V1 = "/v1"

ErrorCode = Literal["invalid", "unknown_place", "not_found", "method_not_allowed", "too_large", "rate_limited",
                    "busy", "unavailable"]
_CODES = {404: "not_found", 405: "method_not_allowed", 413: "too_large", 422: "invalid", 429: "rate_limited",
          503: "unavailable"}

MEET_MAX_BODY = 4096  # bytes, the same cap as /api/ask
MEET_QUEUE_WAIT_S = 5.0  # longest a /v1/meet call queues for the compute permit before 503 busy
MEET_LIMIT = RateLimit(per_min=20, per_day=2000)  # a template: each app gets its own copy (install_v1)

log = logging.getLogger("meetup.app")


def _env_int(name: str, default: int) -> int:
    """A positive int from the environment (MEET_PER_MIN / MEET_PER_DAY: the limit, raised for measurements)."""
    try:
        v = int(os.environ.get(name, default))
    except ValueError:
        return default
    return v if v > 0 else default


class Busy(Exception):
    """The compute queue did not free up within MEET_QUEUE_WAIT_S."""


class ErrorBody(BaseModel):
    error: ErrorCode
    detail: str | None = None


class Health(BaseModel):
    ok: bool
    service_date: str
    rt_age_s: int | None = None
    rooms: int
    ask: bool


class LineString(BaseModel):
    type: Literal["LineString"]
    coordinates: list[list[float]] = Field(description="[lon, lat] pairs")


class Point(BaseModel):
    type: Literal["Point"]
    coordinates: list[float] = Field(description="[lon, lat]")


class MetroLineProps(BaseModel):
    route: str
    color: str | None = None


class MetroStationProps(BaseModel):
    name: str
    stop_id: str


class MetroLineFeature(BaseModel):
    type: Literal["Feature"]
    geometry: LineString
    properties: MetroLineProps


class MetroStationFeature(BaseModel):
    type: Literal["Feature"]
    geometry: Point
    properties: MetroStationProps


class MetroCollection(BaseModel):
    type: Literal["FeatureCollection"]
    features: list[MetroLineFeature | MetroStationFeature]


class StopProps(BaseModel):
    stop_id: str
    name: str
    type: int = Field(description="lowest route type serving the stop: 0 tram, 3 bus, 11 trolleybus")


class StopFeature(BaseModel):
    type: Literal["Feature"]
    geometry: Point
    properties: StopProps


class StopCollection(BaseModel):
    type: Literal["FeatureCollection"]
    features: list[StopFeature]


class LineGeoProps(BaseModel):
    kind: Literal["line", "stop"]
    color: str | None = None  # kind "line"
    stop_id: str | None = None  # kind "stop"
    name: str | None = None  # kind "stop"


class LineGeoFeature(BaseModel):
    type: Literal["Feature"]
    geometry: LineString | Point
    properties: LineGeoProps


class LineGeoCollection(BaseModel):
    type: Literal["FeatureCollection"]
    route_id: str
    name: str
    line_type: int
    color: str | None = None
    features: list[LineGeoFeature]


class LineHit(BaseModel):
    route_id: str
    name: str
    type: int
    color: str | None = None


LineCollection = list[LineHit]  # /v1/lines


class Vehicle(BaseModel):
    model_config = ConfigDict(extra="allow")  # the feed's own fields ride along
    id: str | None = None
    route_id: str | None = None
    route: str | None = None
    type: int | None = None
    color: str | None = None
    lat: float | None = None
    lon: float | None = None
    bearing: float | None = None
    heading: float | None = None
    speed_kmh: float | None = None
    next_stop: str | None = None
    occupancy: Any = None
    ts: int | None = None


class Vehicles(BaseModel):
    ts: int
    feed_ts: int | None = None
    vehicles: list[Vehicle]


class Departure(BaseModel):
    route: str
    route_id: str
    type: int
    color: str | None = None
    headsign: str | None = None
    stop_id: str
    trip_id: str | None = None
    scheduled: str
    predicted: str | None = None
    live: bool
    sched_s: int
    pred_s: int | None = None
    in_s: int
    vehicle_id: str | None = None
    stops_away: int | None = None
    walk_s: int | None = None
    allow_s: int | None = None
    spare_s: int | None = None
    verdict: str | None = None


class RouteType(BaseModel):
    name: str
    type: int


class PlaceHit(BaseModel):
    id: str
    name: str
    cat: str
    lat: float
    lon: float
    lines: list[RouteType] | None = None
    area: str | None = None


# ---- POST /v1/meet ----

class LatLon(BaseModel):
    lat: float = Field(strict=True, allow_inf_nan=False)
    lon: float = Field(strict=True, allow_inf_nan=False)

    @model_validator(mode="after")
    def _inside_sofia(self) -> LatLon:
        from meetup.app import _in_sofia
        if not _in_sofia(self.lat, self.lon):
            raise ValueError("outside Sofia (lat 42.4..43.0, lon 23.0..23.7)")
        return self


class Area(BaseModel):
    lat: float = Field(strict=True, allow_inf_nan=False)
    lon: float = Field(strict=True, allow_inf_nan=False)
    radius_m: float = Field(strict=True, allow_inf_nan=False, description="300..3000")

    @model_validator(mode="after")
    def _valid(self) -> Area:
        from meetup.app import parse_area
        parse_area(self.model_dump())  # the room's rules; its ValueError carries no input value
        return self


class Where(BaseModel):
    mode: Literal["anywhere", "area", "place"] = "anywhere"
    cat: Literal["coffee", "food", "drinks", "shisha", "any", "station"] = "any"
    area: Area | None = Field(None, description="required in area mode")
    place_id: str | None = Field(None, max_length=200,
                                 description='required in place mode: a place id, "stop:<stop_id>" or "pin:<lat>,<lon>"')

    @model_validator(mode="after")
    def _complete(self) -> Where:
        if self.mode == "area" and self.area is None:
            raise ValueError("area mode needs an area")
        if self.mode == "place" and self.place_id is None:
            raise ValueError("place mode needs a place_id")
        return self


class MeetRequest(BaseModel):
    a: LatLon
    b: LatLon
    where: Where = Where()
    deadline: str | None = Field(None, description='"HH:MM" meet-by, local time (its next occurrence)')

    @field_validator("deadline")
    @classmethod
    def _hhmm(cls, v: str | None) -> str | None:
        from meetup.app import parse_hhmm
        if v is not None:
            parse_hhmm(v)
        return v


class Leg(BaseModel):
    kind: Literal["walk", "ride"]
    route: str | None = None
    color: str | None = None
    headsign: str | None = None
    from_name: str | None = None
    to_name: str
    dep: str
    arr: str
    path: list[list[float]] = Field(description="[lon, lat] pairs")


class Plan(BaseModel):
    leave_at: str
    arrive_at: str
    legs: list[Leg]
    frozen: bool


class Suggestion(BaseModel):
    id: str
    name: str
    cat: str
    lat: float
    lon: float
    opening_hours: str | None = None
    open_at_meet: bool | None = None
    closes_at: str | None = None
    stop_id: str | None = None
    meet_at: str
    worst_min: int
    a: Plan | None = None
    b: Plan | None = None


class MeetError(BaseModel):
    code: Literal["no_stop_nearby", "no_connection", "deadline_passed", "no_places_in_area"]
    who: Literal["a", "b"] | None = None
    reason: Literal["closed"] | None = None


class MeetResponse(BaseModel):
    meet_at: str | None = Field(description="the first suggestion's meet_at")
    suggestions: list[Suggestion]
    error: MeetError | None


def error_body(status: int, detail: str | None, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"error": _CODES.get(status, "invalid"), "detail": detail}, status_code=status,
                        headers=headers)


class _CappedRoute(APIRoute):
    """A route that answers 413 before parsing a body over MEET_MAX_BODY bytes (content-length, then bytes read)."""

    def get_route_handler(self) -> Callable:
        inner = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                declared = int(request.headers.get("content-length", "0"))
            except ValueError:
                declared = 0
            too_big = declared > MEET_MAX_BODY or len(await request.body()) > MEET_MAX_BODY
            if too_big:
                log.info("meet mode=- cat=- status=413 ms=0")
                return error_body(413, None)
            return await inner(request)

        return handler


CACHE_CONTROL = "public, max-age=3600"


class _V1Cors:
    """CORS for ``/v1/*`` only: any origin, GET and POST, ``content-type``, no credentials."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.cors = CORSMiddleware(app, allow_origins=["*"], allow_methods=["GET", "POST"],
                                   allow_headers=["content-type"], allow_credentials=False)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and scope["path"].startswith(V1 + "/"):
            await self.cors(scope, receive, send)
        else:
            await self.app(scope, receive, send)


def v1_openapi(app: FastAPI) -> dict:
    """The OpenAPI document for the ``/v1`` routes only (deterministic: the same routes give the same dict)."""
    return get_openapi(title="Sofia transit API", version="1", routes=app.state.v1_router.routes)


def _etag_matches(header: str | None, tag: str) -> bool:
    if not header:
        return False
    return any(t.strip().removeprefix("W/") in (tag, "*") for t in header.split(","))


def install_v1(app: FastAPI, st: _State, handlers: dict[str, Callable]) -> APIRouter:
    """Register the read endpoints under /v1 and the /v1 error handlers."""
    router = APIRouter(prefix=V1, tags=["v1"], responses={404: {"model": ErrorBody}, 422: {"model": ErrorBody}})

    version: list[str] = []

    def schema_version() -> str:
        """Short stable hash of the /v1 schema, computed once: a new release changes it, so old ETags miss."""
        if not version:
            doc = json.dumps(v1_openapi(app), sort_keys=True, ensure_ascii=False)
            version.append(hashlib.sha256(doc.encode()).hexdigest()[:8])
        return version[0]

    def get(path: str, name: str, model: Any, **kw: Any) -> None:
        router.add_api_route(path, handlers[name], methods=["GET"], response_model=model, **kw)

    def cached(request: Request, response: Response, result: Any) -> Any:
        """ETag from the service date and a one-hour Cache-Control; 304 when the client already has it."""
        tag = f'"tt-{st.tt.service_date.isoformat()}-{schema_version()}"'
        headers = {"ETag": tag, "Cache-Control": CACHE_CONTROL}
        if _etag_matches(request.headers.get("if-none-match"), tag):
            return Response(status_code=304, headers=headers)
        target = result if isinstance(result, Response) else response
        target.headers.update(headers)
        return result

    def cached_get(path: str, name: str, model: Any, doc: str) -> None:
        fn = handlers[name]
        if "{route_id}" in path:
            def endpoint(request: Request, response: Response, route_id: str):
                return cached(request, response, fn(route_id))
        else:
            def endpoint(request: Request, response: Response):
                return cached(request, response, fn())
        endpoint.__doc__ = doc
        router.add_api_route(path, endpoint, methods=["GET"], response_model=model, name=name,
                             responses={304: {"description": "the If-None-Match ETag is current"}})

    get("/health", "health", Health)
    cached_get("/metro", "metro", MetroCollection, "Metro lines and stations. Cached with an ETag per service date.")
    cached_get("/stops", "stops", StopCollection, "Surface stops. Cached with an ETag per service date.")
    get("/lines", "lines", LineCollection)
    cached_get("/lines/{route_id}", "line", LineGeoCollection,
               "One line's shapes and stops. Cached with an ETag per service date.")
    get("/vehicles", "vehicles", Vehicles)
    get("/stops/{stop_id}/departures", "departures", list[Departure], response_model_exclude_unset=True)
    get("/places/search", "places_search", list[PlaceHit], response_model_exclude_unset=True)

    if getattr(st, "meet_limit", None) is None:
        st.meet_limit = RateLimit(per_min=_env_int("MEET_PER_MIN", MEET_LIMIT.per_min),
                                  per_day=_env_int("MEET_PER_DAY", MEET_LIMIT.per_day))

    async def meet(body: MeetRequest, request: Request):
        """Where and when two people should meet: the same decision a room makes for these inputs."""
        from meetup.app import _client_ip, effective_cat, parse_hhmm, resolve_place, target_dict
        t0 = time.perf_counter()
        w = body.where
        cat = effective_cat(w.cat, st.index)

        def done(status: int, resp: Any) -> Any:
            log.info("meet mode=%s cat=%s status=%d ms=%d", w.mode, cat, status,
                     int((time.perf_counter() - t0) * 1000))
            return resp

        place = None
        if w.mode == "place":
            target = resolve_place(st.tt, st.index, w.place_id)
            if target is None:
                return done(422, JSONResponse({"error": "unknown_place", "detail": "place_id does not resolve"},
                                              status_code=422))
            place = target_dict(target)
        if not st.meet_limit.allow(_client_ip(request, st.trust_proxy)):
            return done(429, error_body(429, None))
        origins = {"a": (body.a.lat, body.a.lon), "b": (body.b.lat, body.b.lon)}
        area = w.area.model_dump() if w.mode == "area" else None
        deadline = None if body.deadline is None else parse_hhmm(body.deadline)
        try:
            sugs, error = await st.meet_once(origins, w.mode, cat, area, place, deadline)
        except Busy:
            return done(503, JSONResponse({"error": "busy", "detail": "the compute queue is full, retry"},
                                          status_code=503))
        return done(200, {"meet_at": sugs[0]["meet_at"] if sugs else None, "suggestions": sugs, "error": error})

    router.add_api_route("/meet", meet, methods=["POST"], response_model=MeetResponse,
                         response_model_exclude_unset=True, route_class_override=_CappedRoute,
                         responses={413: {"model": ErrorBody}, 429: {"model": ErrorBody}, 503: {"model": ErrorBody}})
    app.include_router(router)
    app.state.v1_router = router
    app.add_middleware(_V1Cors)

    @app.get(V1 + "/openapi.json", include_in_schema=False)
    def openapi_doc():
        if not hasattr(app.state, "v1_openapi"):
            app.state.v1_openapi = v1_openapi(app)
        return app.state.v1_openapi

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException):
        if not request.url.path.startswith(V1 + "/"):
            return await http_exception_handler(request, exc)
        return error_body(exc.status_code, str(exc.detail) if exc.detail is not None else None,
                          dict(exc.headers) if exc.headers else None)

    @app.exception_handler(RequestValidationError)
    async def _invalid(request: Request, exc: RequestValidationError):
        if not request.url.path.startswith(V1 + "/"):
            return await request_validation_exception_handler(request, exc)
        detail = "; ".join(f"{'.'.join(map(str, e['loc'][1:]))}: {e['msg']}" for e in exc.errors())
        if request.url.path == V1 + "/meet" and request.method == "POST":
            log.info("meet mode=- cat=- status=422 ms=0")
        return error_body(422, detail)

    return router
