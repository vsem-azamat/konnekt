"""Errors reach Sentry by name, and nothing secret or personal goes with them."""

import logging
import time
from collections.abc import Iterator
from typing import Any

import pytest
import sentry_sdk
from pydantic import SecretStr
from sentry_sdk.transport import Transport

from students_cz.core import error_tracking
from students_cz.core.config import Settings

_TOKEN = "123456789:AAH" + "x" * 32
# Personal text, kept away from the calls below: an event carries a few
# source lines around each frame, and a literal there would show in them.
_PERSON = "Ivan Petrov"
_QUERY = "Ivan+Petrov"
_BODY = "body of Ivan"
_AUTH = "query_id=AA"
_AGENT = "Ivan's phone UA"
_IP = "203.0.113.77"
_COOKIE = "c00kie"


class Captured(Transport):
    def __init__(self) -> None:
        super().__init__()
        self.events: list[dict] = []
        self.kinds: list[str] = []
        self.spans: list[str] = []

    def capture_envelope(self, envelope: Any) -> None:
        for item in envelope.items:
            self.kinds.append(item.type)
            if item.type == "span":
                self.spans.append(item.get_bytes().decode())
            if item.type == "event":
                self.events.append(item.payload.json)


def _reporting(settings: Settings, **update: Any) -> Iterator[Captured]:
    dsn = SecretStr("https://key@o0.ingest.sentry.io/0")
    configured = settings.model_copy(update={"sentry_dsn": dsn, **update})
    assert error_tracking.setup_error_tracking(configured)
    transport = Captured()
    sentry_sdk.get_client().transport = transport
    yield transport
    sentry_sdk.get_client().close()
    sentry_sdk.init(dsn=None)


@pytest.fixture
def sentry(settings: Settings) -> Iterator[Captured]:
    yield from _reporting(settings)


@pytest.fixture
def sentry_traced(settings: Settings) -> Iterator[Captured]:
    yield from _reporting(settings, sentry_traces_sample_rate=1.0)


def test_off_without_a_dsn(settings: Settings) -> None:
    assert error_tracking.setup_error_tracking(settings) is False


def test_an_error_keeps_its_name_and_not_its_fields(sentry: Captured) -> None:
    logging.getLogger("students_cz.x").error(
        "notify_failed", extra={"fields": {"tg_id": 5, "text": "мой номер"}}
    )

    [event] = sentry.events
    assert event["logentry"]["message"] == "notify_failed"
    assert "мой номер" not in repr(event)


@pytest.mark.parametrize(
    ("value", "secret"),
    [
        (f"https://api.telegram.org/bot{_TOKEN}/sendMessage", _TOKEN),
        ("tma query_id=AA&user=%7B%7D&auth_date=1&hash=abc", "query_id=AA"),
        ("call +420 777 123 456 now", "777 123"),
    ],
)
def test_secrets_in_any_value_are_filtered(value: str, secret: str) -> None:
    event = {"extra": {"anything": value}}

    assert secret not in repr(error_tracking._before_send(event, {}))


def test_a_request_keeps_its_route_not_the_ids_or_query_in_it() -> None:
    event = {
        "request": {
            "method": "GET",
            "url": "https://konnekt.cz/api/v1/admin/profiles/555777999?q=Ivan",
            "query_string": "q=Ivan",
            "headers": {"Authorization": "tma user=1"},
        },
        "release": "0064152123456aa7711d",
    }

    scrubbed = error_tracking._before_send(event, {})

    assert scrubbed["request"] == {
        "method": "GET",
        "url": "https://konnekt.cz/api/v1/admin/profiles/:id",
    }
    assert scrubbed["release"] == "0064152123456aa7711d"


async def test_a_deliberate_503_is_not_an_issue(sentry: Captured) -> None:
    from fastapi import FastAPI, HTTPException
    from httpx import ASGITransport, AsyncClient

    app = FastAPI()

    @app.get("/down")
    async def down() -> None:
        raise HTTPException(503, "search is off")

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://t") as client:
        assert (await client.get("/down")).status_code == 503

    assert sentry.events == []


def test_a_log_line_goes_by_its_format_string_not_its_arguments(
    sentry: Captured,
) -> None:
    log = logging.getLogger("students_cz.x")
    log.warning("service_call operator=%s %s", 268388996, "GET /x")
    log.error("no status mapped for %s", "268388996")

    [event] = sentry.events
    assert event["logentry"] == {"message": "no status mapped for %s"}
    crumbs = [c.get("message") for c in event["breadcrumbs"]["values"]]
    assert "service_call operator=%s %s" in crumbs
    assert "268388996" not in repr(event)


@pytest.mark.parametrize(
    "text",
    [
        "DETAIL:  Failing row contains (1, Ahoj\nIvan, null).\n[SQL: INSERT]",
        "Value error [input_value={'a': [1], 'name': 'Ivan'}, input_type=dict]",
        "  {'type': 'dict_type', 'input': {'a': {}, 'bio': 'Ivan'}}",
        "DETAIL:  Failing row contains (1, a\nHINT: b Ivan, null).\n[SQL: INSERT]",
        "Value error [input_value='a, input_type=b Ivan', input_type=str]",
        "got query_id=1&user=Ivan&auth_date=1&hash=abc from the client",
        "1https://konnekt.cz/x?q=Ivan",
    ],
)
def test_errors_that_quote_their_input_lose_it(text: str) -> None:
    event = {"exception": {"values": [{"value": text}]}}

    assert "Ivan" not in repr(error_tracking._before_send(event, {}))


def test_a_long_value_is_scrubbed_in_good_time() -> None:
    """Patterns that rescan a long run from every start took seconds to forever."""
    event = {
        "extra": {
            "blob": "a" * 400_000,
            "digits": "1" * 400_000,
            "schemes": "a://" * 100_000,
            "url": "https://x/?" + "auth_date=1&" * 20_000 + "hash=f",
        }
    }
    started = time.perf_counter()

    error_tracking._before_send(event, {})

    assert time.perf_counter() - started < 1


def test_log_lines_do_not_leave_as_sentry_logs(sentry: Captured) -> None:
    """sentry-sdk 3 sends as logs what `level` admits, the line and its arguments."""
    logging.getLogger("students_cz.x").info("profile_saved %s", _PERSON)
    logging.getLogger("students_cz.x").warning("profile_slow %s", _PERSON)
    sentry_sdk.flush()

    assert "log" not in sentry.kinds


def test_a_span_is_scrubbed_like_an_error(sentry: Captured) -> None:
    """Spans skip before_send; a span names every URL called, the bot's token in it."""
    span: Any = {
        "name": f"POST https://api.telegram.org/bot{_TOKEN}/sendMessage",
        "attributes": {
            "url.full": f"https://api.telegram.org/bot{_TOKEN}/x?id=555777999"
        },
    }

    hook = sentry_sdk.get_client().options["before_send_span"]

    assert _TOKEN not in repr(hook(span, {}))


def test_values_under_a_secret_key_are_dropped_at_any_depth() -> None:
    event: Any = {
        "extra": {
            "phone": "777123456",
            "nested": {"init_data": "user=Ivan", "Authorization": "x1"},
        },
        "contexts": {
            "db": {"token": "t0ken", "password": "hunter2", "fields": {"bio": "b10"}}
        },
    }

    scrubbed = repr(error_tracking._before_send(event, {}))

    for value in ("777123456", "user=Ivan", "x1", "t0ken", "hunter2", "b10"):
        assert value not in scrubbed


def test_an_exceptions_local_variables_stay_on_the_host(sentry: Captured) -> None:
    def save(bio: str) -> None:
        raise ValueError("refused")

    try:
        save(_PERSON)
    except ValueError:
        logging.getLogger("students_cz.x").exception("profile_save_failed")

    assert sentry.events
    assert _PERSON not in repr(sentry.events)


async def test_a_traced_request_leaves_nothing_about_who_sent_it(
    sentry_traced: Captured,
) -> None:
    """With tracing on, every span gets the request's attributes: none may name them."""
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    app = FastAPI()

    @app.post("/u/{uid}")
    async def handle(uid: int) -> dict:
        return {"ok": True}

    transport = ASGITransport(app=app, client=(_IP, 1234))
    cookies = {"sid": _COOKIE}
    async with AsyncClient(
        transport=transport, base_url="http://t", cookies=cookies
    ) as client:
        await client.post(
            "/u/555777999?q=" + _QUERY,
            json={"text": _BODY},
            headers={"Authorization": "tma " + _AUTH, "User-Agent": _AGENT},
        )
    sentry_sdk.flush()

    sentry_traced.spans or pytest.fail("no span left: the test proves nothing")
    sent = "".join(sentry_traced.spans)
    for value in (_QUERY, _BODY, _AUTH, _AGENT, _IP, _COOKIE, "555777999"):
        assert value not in sent


def test_the_sdk_collects_nothing_about_the_person_by_itself(sentry: Captured) -> None:
    """A category data_collection leaves out, or misspells, is collected."""
    collected = sentry_sdk.get_client().options["data_collection"]

    assert collected["user_info"] is False
    assert collected["http_bodies"] == []
    assert collected["stack_frame_variables"] is False
    assert collected["database_query_data"] is False
    assert collected["queues"] is False
    for key_value in (
        collected["cookies"],
        collected["http_headers"]["request"],
        collected["url_query_params"],
    ):
        assert key_value["mode"] == "off"
    for pair in (collected["gen_ai"], collected["mcp"]):
        assert pair == {"inputs": False, "outputs": False}
    assert collected["graphql"] == {"document": False, "variables": False}
