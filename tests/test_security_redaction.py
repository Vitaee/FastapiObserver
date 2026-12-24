from __future__ import annotations

import dataclasses
import enum
import io
import json
import logging
import weakref
from collections import UserList, deque, namedtuple
from collections.abc import Iterator, Mapping
from datetime import datetime, timezone
from threading import get_ident
from typing import Any
from urllib.parse import parse_qsl

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field, PrivateAttr, SecretStr

from fastapiobserver import (
    ObservabilitySettings,
    StructuredJsonFormatter,
    install_observability,
)
from fastapiobserver.logging import flush_logging, shutdown_logging
from fastapiobserver.logging.snapshot import snapshot
from fastapiobserver.middleware.events import _RequestEventBuilder, _sanitize_exception_message
from fastapiobserver.security import (
    SecurityPolicy,
    sanitize_event,
    sanitize_record,
    strip_url_credentials,
)
from fastapiobserver.security.redaction import (
    MAX_SANITIZE_DEPTH,
    redact_body,
    redact_error_text,
)
from tests.helpers import capture_logs


def test_sanitize_event_masks_default_sensitive_fields() -> None:
    payload = {
        "password": "super-secret",
        "token": "token-value",
        "headers": {
            "authorization": "Bearer abc",
            "x-request-id": "req-1",
        },
        "nested": {
            "client_secret": "client-secret",
        },
    }

    sanitized = sanitize_event(payload, SecurityPolicy())

    assert sanitized["password"] == "***"
    assert sanitized["token"] == "***"
    assert sanitized["headers"]["authorization"] == "***"
    assert sanitized["headers"]["x-request-id"] == "req-1"
    assert sanitized["nested"]["client_secret"] == "***"


class LoginModel(BaseModel):
    user: str = "ada"
    password: str = "S3CRET"
    note: str = Field("S3CRET", repr=False)


@dataclasses.dataclass
class LoginDataclass:
    user: str = "ada"
    password: str = "S3CRET"
    note: str = dataclasses.field(default="S3CRET", repr=False)


@dataclasses.dataclass(slots=True)
class SlottedLogin:
    user: str = "ada"
    password: str = "S3CRET"


class FieldName(str, enum.Enum):
    USER = "user"
    PASSWORD = "password"


@pytest.mark.parametrize(
    "value",
    [
        LoginModel(),
        LoginDataclass(),
        SlottedLogin(),
        namedtuple("LoginTuple", "user password")("ada", "S3CRET"),
        {"user": "ada", "password": "S3CRET"}.items(),
        {FieldName.USER: "ada", FieldName.PASSWORD: "S3CRET"},
    ],
    ids=lambda value: type(value).__name__,
)
def test_fields_inside_objects_are_redacted_by_name(value: Any) -> None:
    masked = {"user": "ada", "password": "***"}
    for container in (list, tuple, deque, UserList, lambda items: dict(enumerate(items)).values()):
        sanitized = sanitize_event({"one": value, "many": container([value])}, SecurityPolicy())
        assert sanitized["one"] == masked
        assert list(sanitized["many"]) == [masked]


class OwnRepr:
    def __repr__(self) -> str:
        return "<Login ada>"


@dataclasses.dataclass
class ReprDataclass(OwnRepr):
    note: str = "S3CRET"
    __repr__ = OwnRepr.__repr__


class ReprModel(BaseModel):
    note: str = "S3CRET"
    __repr__ = OwnRepr.__repr__


class StrModel(BaseModel):
    note: str = "S3CRET"
    __str__ = OwnRepr.__repr__


class ReprTuple(namedtuple("ReprTuple", "note")):
    __repr__ = OwnRepr.__repr__


@dataclasses.dataclass(repr=False)
class HiddenFields(OwnRepr):
    note: str = "S3CRET"


@pytest.mark.parametrize(
    "value",
    [ReprDataclass(), ReprModel(), StrModel(), ReprTuple("S3CRET"), HiddenFields()],
    ids=lambda value: type(value).__name__,
)
def test_what_a_class_leaves_out_of_its_own_text_is_not_logged(value: Any) -> None:
    logged = sanitize_event({"login": value}, SecurityPolicy())
    assert logged == {"login": {}}


class ShownModel(BaseModel):
    user: str = "ada"
    password: str = "S3CRET"
    note: str = "left out"

    def __str__(self) -> str:
        return f"Login(user={self.user!r}, password={self.password!r})"


class ShownInRepr(ShownModel):
    password: str = Field("S3CRET", repr=False)
    __str__ = BaseModel.__str__
    __repr__ = ShownModel.__str__


@dataclasses.dataclass(repr=False)
class ShownDataclass:
    user: str = "ada"
    password: str = "S3CRET"
    note: str = "left out"
    not_set: str = dataclasses.field(init=False)
    __repr__ = ShownModel.__str__


class ShownTuple(namedtuple("ShownTuple", "user password note")):
    __str__ = ShownModel.__str__


@pytest.mark.parametrize(
    "value",
    [ShownModel(), ShownInRepr(), ShownDataclass(), ShownTuple("ada", "S3CRET", "left out")],
    ids=lambda value: type(value).__name__,
)
def test_what_a_class_shows_in_its_own_text_is_redacted_by_name(value: Any) -> None:
    shown = {"user": "ada", "password": "***"}
    if isinstance(value, ShownInRepr):
        del shown["password"]  # the field has repr=False
    assert sanitize_event({"login": value}, SecurityPolicy()) == {"login": shown}


class Credentials(BaseModel):
    username: str = "bob"
    password: str = 'S3"CRET'


class JsonModel(BaseModel):
    creds: Credentials = Credentials()
    note: str = "left"  # is in "leftover", but not as a word

    def __str__(self) -> str:
        return self.creds.model_dump_json() + " leftover"


@dataclasses.dataclass(repr=False)
class JsonDataclass:
    creds: list[Credentials] = dataclasses.field(default_factory=lambda: [Credentials()])

    def __str__(self) -> str:
        return json.dumps([login.model_dump() for login in self.creds])


class JsonTuple(namedtuple("JsonTuple", "creds")):
    def __str__(self) -> str:
        return json.dumps(self.creds)


class PrivateModel(BaseModel):
    username: str = "bob"
    _password: str = PrivateAttr("S3CRET")

    def __str__(self) -> str:
        return f"{self.username}:{self._password}"


@dataclasses.dataclass
class AttributeDataclass:
    username: str = "bob"

    def __post_init__(self) -> None:
        self.password = "S3CRET"

    def __repr__(self) -> str:
        return f"{self.username}:{self.password}"


@pytest.mark.parametrize("copied", [False, True], ids=["direct", "as logged"])
@pytest.mark.parametrize("mode", ["mask", "hash", "drop"])
@pytest.mark.parametrize(
    ("value", "shown"),
    [
        (JsonModel(), {"creds": {"username": "bob", "password": "***"}}),
        (JsonDataclass(), {"creds": [{"username": "bob", "password": "***"}]}),
        (JsonTuple({"password": 'S3"CRET'}), {"creds": {"password": "***"}}),
        (PrivateModel(), {"username": "bob"}),
        (AttributeDataclass(), {"username": "bob"}),
    ],
    ids=lambda value: type(value).__name__,
)
def test_a_secret_inside_an_object_with_its_own_text_is_not_logged(
    value: Any, shown: object, mode: str, copied: bool
) -> None:
    policy = SecurityPolicy(redaction_mode=mode)
    sanitized = sanitize_event({"login": snapshot(value) if copied else value}, policy)
    assert "CRET" not in json.dumps(sanitized)
    if mode == "mask":
        assert sanitized == {"login": shown}


class _Unreadable(Mapping[str, Any]):
    def __getitem__(self, key: str) -> Any:
        raise RuntimeError

    def __iter__(self) -> Iterator[str]:
        raise RuntimeError

    def __len__(self) -> int:
        return 1


@dataclasses.dataclass(repr=False)
class _Login:
    held: Any

    def __str__(self) -> str:
        return "password: S3CRET"


@dataclasses.dataclass(repr=False)
class _NoText:
    password: str = "S3CRET"

    def __str__(self) -> str:
        raise RuntimeError


def _nested(depth: int) -> Any:
    return [_nested(depth - 1)] if depth else {"password": "S3CRET"}


@pytest.mark.parametrize("copied", [False, True], ids=["direct", "as logged"])
@pytest.mark.parametrize(
    "held", [_nested(MAX_SANITIZE_DEPTH + 1), _nested(5), _NoText()], ids=["deep", "cut", "no text"]
)
def test_the_text_of_an_object_that_was_not_checked_is_not_logged(
    monkeypatch: pytest.MonkeyPatch, held: Any, copied: bool
) -> None:
    monkeypatch.setattr("fastapiobserver.logging.snapshot.MAX_SANITIZE_DEPTH", 3)
    value = snapshot(_Login(held)) if copied else _Login(held)
    assert "S3CRET" not in json.dumps(sanitize_event({"login": value}, SecurityPolicy()))


def test_the_text_of_an_object_that_holds_what_it_is_in_is_not_logged() -> None:
    session: dict[str, Any] = {"password": "S3CRET"}
    session["login"] = _Login(session)
    for value in (session, snapshot(session), snapshot({"unreadable": _Login(_Unreadable())})):
        assert "S3CRET" not in json.dumps(sanitize_event({"session": value}, SecurityPolicy()))


def test_a_header_that_is_not_allowed_is_not_in_an_objects_text() -> None:
    @dataclasses.dataclass(repr=False)
    class Call:
        headers: dict[str, str]

        def __str__(self) -> str:
            return str(self.headers)

    call = Call({"accept": "text/html", "x-internal": "S3CRET"})
    policy = SecurityPolicy(header_allowlist=("accept",))
    assert sanitize_event({"call": call}, policy) == {"call": {"headers": {"accept": "text/html"}}}


def test_what_an_object_held_when_it_was_logged_decides_about_its_text() -> None:
    held = {"password": "S3CRET"}
    logged = snapshot(_Login(held))
    held.clear()
    assert sanitize_event({"login": logged}, SecurityPolicy()) == {
        "login": {"held": {"password": "***"}}
    }


def test_a_field_hidden_on_purpose_is_not_logged_because_its_value_is_in_the_text() -> None:
    class Patient(BaseModel):
        id: int = 71234
        name: str = "Fiona"
        sex: str = Field("F", repr=False)
        floor: int = Field(2, repr=False)
        password: str = "S3CRET"

        def __str__(self) -> str:
            return f"{self.name}s bed: patient {self.id} {self.name} in 2 F"

    shown = {"id": 71234, "name": "Fiona"}
    assert sanitize_event({"patient": Patient()}, SecurityPolicy()) == {"patient": shown}


class _Hidden(BaseModel):
    username: str = "bob"
    password: str = Field("S3CRET", repr=False)


@dataclasses.dataclass(repr=False)
class _Printed:
    """Prints all it holds, as JSON where that is possible."""

    held: Any

    def __str__(self) -> str:
        held = self.held.model_dump() if isinstance(self.held, BaseModel) else self.held
        return json.dumps(held, default=str)


@pytest.mark.parametrize("copied", [False, True], ids=["direct", "as logged"])
@pytest.mark.parametrize(
    ("held", "logged"),
    [
        (_Hidden(), {"username": "bob"}),
        ([ValueError("no route to postgresql://u:S3CRET@db/app")],
         ["no route to postgresql://***:***@db/app"]),
        ({"on": True, "off": None, "at": "Zürich"}, None),  # JSON has "Z\u00fcrich"
        ({"on": True, "off": None, "at": "Bern\nEast"},
         {"on": True, "off": None, "at": "Bern\nEast"}),
        ("***", "***"),
        ([], None),
        ("", None),
    ],
    ids=["hidden field", "error", "written differently", "JSON", "no words", "empty", "blank"],
)
def test_an_object_that_prints_itself_is_logged_by_the_fields_it_shows(
    held: Any, logged: Any, copied: bool
) -> None:
    value = snapshot(_Printed(held)) if copied else _Printed(held)
    assert sanitize_event({"printed": value}, SecurityPolicy()) == {
        "printed": {} if logged is None else {"held": logged}
    }


def test_only_fields_that_the_text_shows_completely_are_logged() -> None:
    class Author(BaseModel):
        name: str = "ada"
        age: int = 36

        def __str__(self) -> str:
            return f"Author {self.name}"

    class City(BaseModel):
        named: str = "Bern"

    @dataclasses.dataclass(repr=False)
    class Book:
        by: Author = dataclasses.field(default_factory=Author)
        printed_in: City = dataclasses.field(default_factory=City)
        pages: int = dataclasses.field(default=300, repr=False)
        mood: str = "🙂"
        parts: Any = None

        def __str__(self) -> str:
            return f"Book by {self.by} from Bern with 300 pages"

    loop: list[Any] = ["book", "by"]
    loop.append(loop)
    shown = {"by": {"name": "ada"}, "printed_in": {"named": "Bern"}}
    for parts, logged in (
        (None, {}),
        (_Unreadable(), {}),
        (_NoText(), {}),
        ({"ada@x.org": 300}, {}),
        (loop, {"parts": ["book", "by", "<circular reference>"]}),
    ):
        assert sanitize_event({"book": Book(parts=parts)}, SecurityPolicy()) == {
            "book": {**shown, **logged}
        }


def test_a_model_that_prints_itself_as_json_keeps_its_dates() -> None:
    class Blood(enum.Enum):
        A_NEGATIVE = 7

    class Visit(BaseModel):
        number: int = 7
        at: datetime = datetime(2026, 12, 24, 10, 0, 37, tzinfo=timezone.utc)
        blood: Blood = Field(Blood.A_NEGATIVE, exclude=True)

        def __str__(self) -> str:
            return self.model_dump_json()

    assert snapshot(Visit()) == {"number": 7, "at": "2026-12-24 10:00:37+00:00"}


def test_logging_an_object_does_not_read_what_the_app_still_needs() -> None:
    rows, file = (row for row in "ab"), io.StringIO("ab")
    for source in (rows, file, map(str, "ab")):
        assert sanitize_event({"login": _Login(source)}, SecurityPolicy()) == {"login": {}}
        assert snapshot(_Login(source)) == {}
        assert "".join(source) == "ab"


def test_an_object_that_never_ends_is_not_searched_forever(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Endless(Mapping[str, Any]):
        def __getitem__(self, key: str) -> Any:
            return Endless()

        def __iter__(self) -> Iterator[str]:
            return iter(["s3cret"])

        def __len__(self) -> int:
            return 1

    monkeypatch.setattr("fastapiobserver.security.redaction.MAX_SANITIZE_CONTAINERS", 100)
    assert sanitize_event({"login": _Login(Endless())}, SecurityPolicy()) == {"login": {}}


def test_two_objects_in_a_pair_are_not_taken_for_a_name_and_a_value() -> None:
    pairs = [(ShownModel(), {"id": 1})]
    for value in (pairs, snapshot(pairs)):
        [[login, order]] = sanitize_event({"pairs": value}, SecurityPolicy())["pairs"]
        assert (login, order) == ({"user": "ada", "password": "***"}, {"id": 1})


def test_what_an_object_is_linked_to_does_not_use_up_what_a_line_can_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @dataclasses.dataclass(eq=False)
    class Post:
        id: int
        links: list["Post"] = dataclasses.field(default_factory=list)
        by_user: dict[str, int] = dataclasses.field(default_factory=lambda: {"ada@x.org": 1})

        def __repr__(self) -> str:
            return f"Post {self.id} by 1 user"

    monkeypatch.setattr("fastapiobserver.logging.snapshot.MAX_SANITIZE_CONTAINERS", 100)
    posts = [Post(number) for number in range(1, 30)]
    for post in posts:
        post.links = [other for other in posts if other is not post]

    logged = sanitize_event(snapshot({"post": posts[0], "cart": {"total": 1}}), SecurityPolicy())

    assert logged == {"post": {"id": 1}, "cart": {"total": 1}}


def test_an_object_that_cannot_be_looked_at_does_not_lose_the_line_or_the_response() -> None:
    class Service:
        pass

    gone = weakref.proxy(Service())  # as a lazy object that isn't set up yet, any use of it fails
    app = FastAPI()

    @app.get("/")
    def index() -> None:
        logging.getLogger("tests").debug("held", extra={"event": {"id": 1, "service": gone}})
        logging.getLogger("tests").info("written", extra={"event": {"id": 1, "service": gone}})

    settings = ObservabilitySettings(log_level_on_error="DEBUG")
    install_observability(app, settings, metrics_enabled=False)
    collector = capture_logs(settings)

    assert TestClient(app).get("/").status_code == 200
    assert flush_logging()
    direct = sanitize_event({"service": gone}, SecurityPolicy())
    assert direct["service"].startswith("<unprintable ")
    [line] = [line for line in collector.payloads if line["logger"] == "tests"]
    assert (line["message"], line["event"]["id"]) == ("written", 1)
    assert line["event"]["service"].startswith("<unprintable ")


def test_fields_that_a_dataclass_adds_without_a_repr_are_left_out() -> None:
    @dataclasses.dataclass(repr=False)
    class Admin(LoginDataclass):
        recovery_code: str = "S3CRET"

    @dataclasses.dataclass(repr=False)
    class Guest(LoginDataclass):
        user: str = dataclasses.field(default="S3CRET", repr=False)

    assert sanitize_event({"login": Guest()}, SecurityPolicy()) == {"login": {"password": "***"}}
    assert "recovery_code" not in repr(Admin())
    assert sanitize_event({"login": Admin()}, SecurityPolicy()) == {
        "login": {"user": "ada", "password": "***"}
    }


@pytest.mark.parametrize("name", ["headers", "Headers"])
def test_headers_logged_as_pairs_are_redacted_by_name(name: str) -> None:
    pairs = [("Authorization", "Bearer S3CRET"), ("x-internal-key", "S3CRET"), ("accept", "*/*")]
    raw = [(key.encode(), value.encode()) for key, value in pairs]
    policy = SecurityPolicy(redacted_headers=("x-internal-key",))

    sanitized = sanitize_event({name: pairs, "scope": {"headers": raw}, "form": pairs}, policy)

    assert sanitized[name] == [
        ("Authorization", "***"), ("x-internal-key", "***"), ("accept", "*/*"),
    ]
    assert sanitized["scope"]["headers"] == [
        (b"Authorization", "***"), (b"x-internal-key", "***"), (b"accept", b"*/*"),
    ]
    assert sanitized["form"][0] == ("Authorization", "***")
    policy = SecurityPolicy(header_allowlist=("accept",))
    assert sanitize_event({name: pairs}, policy) == {name: [("accept", "*/*")]}
    assert sanitize_event({name: raw}, policy) == {name: [(b"accept", b"*/*")]}


def test_names_in_a_list_are_not_taken_for_a_name_and_a_value() -> None:
    event = {"missing": ["password", "email"], "loc": [["body", "password"]]}
    assert sanitize_event(event, SecurityPolicy()) == event


def test_objects_that_all_refer_to_each_other_do_not_fill_the_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("fastapiobserver.security.redaction.MAX_SANITIZE_CONTAINERS", 100)
    nodes: list[dict[str, Any]] = [{"id": number} for number in range(8)]
    for node in nodes:
        node["links"] = [other for other in nodes if other is not node]

    line = json.dumps(sanitize_event({"node": nodes[0], "last": 1}, SecurityPolicy()))

    assert line.count('"links"') <= 100
    assert json.loads(line)["last"] == 1


def test_an_object_that_fails_to_list_its_fields_is_not_written_as_text() -> None:
    class Broken(BaseModel):
        password: str = "S3CRET"

        def __repr_args__(self) -> Any:
            raise RuntimeError("no fields")

    assert sanitize_event({"login": Broken()}, SecurityPolicy()) == {
        "login": "<unprintable Broken object>"
    }


def test_objects_that_refer_to_each_other_are_written_once_per_path() -> None:
    @dataclasses.dataclass
    class Order:
        id: int
        user: Any

    user: dict[str, Any] = {"name": "ada"}
    user["orders"] = [Order(number, user) for number in range(50)]

    sanitized = sanitize_event({"user": user, "same user": user}, SecurityPolicy())

    orders = [{"id": number, "user": "<circular reference>"} for number in range(50)]
    assert sanitized["user"] == sanitized["same user"] == {"name": "ada", "orders": orders}


def test_an_exception_in_an_event_is_redacted_like_a_raised_one() -> None:
    error = ConnectionError("postgresql://ada:S3CRET@db/app is down")
    assert sanitize_event({"cause": error}, SecurityPolicy()) == {
        "cause": "postgresql://***:***@db/app is down"
    }


def test_logging_a_database_model_never_queries_the_database() -> None:
    sa = pytest.importorskip("sqlalchemy")
    orm = pytest.importorskip("sqlalchemy.orm")

    @dataclasses.dataclass
    class User:
        id: int
        password: str

    registry = orm.registry()
    columns = sa.Column("id", sa.Integer, primary_key=True), sa.Column("password", sa.String)
    registry.map_imperatively(User, sa.Table("users", registry.metadata, *columns))
    engine = sa.create_engine("sqlite://")
    registry.metadata.create_all(engine)
    statements: list[str] = []
    with orm.Session(engine) as session:
        user = User(id=1, password="S3CRET")
        session.add(user)
        session.commit()  # expires what was loaded, so reading an attribute loads it again
        sa.event.listen(engine, "before_cursor_execute", lambda *args: statements.append(args[2]))

        assert sanitize_event({"user": user}, SecurityPolicy()) == {"user": {}}
        assert statements == []
        session.refresh(user)
        row = session.execute(sa.select(User.id, User.password)).one()
        assert sanitize_event({"user": user, "row": row}, SecurityPolicy()) == {
            "user": {"id": 1, "password": "***"},
            "row": {"id": 1, "password": "***"},
        }


def test_a_database_model_is_read_only_by_the_thread_that_logs_it() -> None:
    sa = pytest.importorskip("sqlalchemy")
    orm = pytest.importorskip("sqlalchemy.orm")
    threads: list[int] = []

    class NotACustomer(Exception):
        def __str__(self) -> str:
            threads.append(get_ident())
            return f"{self.args[0]} is not a customer"

    class User:
        def __repr__(self) -> str:
            return f"User({self.id})"  # type: ignore[attr-defined]

    registry = orm.registry()
    registry.map_imperatively(
        User, sa.Table("users", registry.metadata, sa.Column("id", sa.Integer, primary_key=True))
    )
    engine = sa.create_engine(
        "sqlite://", poolclass=sa.pool.StaticPool, connect_args={"check_same_thread": False}
    )
    registry.metadata.create_all(engine)
    collector = capture_logs()
    sa.event.listen(engine, "before_cursor_execute", lambda *_: threads.append(get_ident()))
    log = logging.getLogger("tests.orm")
    with orm.Session(engine) as session:
        for _ in range(3):
            user = User()
            session.add(user)
            session.commit()  # expires the user, so its repr() has to load it again
            context = {"users": {user}}
            log.info("created", extra={"event": {"user": user}, "user_context": context})
            assert flush_logging()
        try:
            raise NotACustomer(user)
        except NotACustomer:
            log.exception("failed")
            assert flush_logging()

    *created, failed = collector.payloads
    error = failed["error"]
    assert error["message"] == "User(3) is not a customer"
    assert error["message"] in error["stacktrace"]
    assert set(threads) == {get_ident()}
    assert [line["event"] for line in created] == [
        {"user": f"User({number})"} for number in (1, 2, 3)
    ]
    assert created[0]["user_context"] == {"users": ["User(1)"]}


@pytest.mark.parametrize(
    "name",
    [
        "new_password", "current_password", "passwordConfirmation", "password2",
        "accessToken", "refreshToken", "clientSecret", "id_token", "X-Auth-Token",
        "secret_key", "x_api_key", "APIKey",
        "passwords", "clientSecrets", "session_cookies", "api_keys", "accessTokens",
        "refresh_tokens",
    ],
)
def test_names_holding_a_sensitive_word_are_masked(name: str) -> None:
    assert sanitize_event({name: "private-value"}, SecurityPolicy()) == {name: "***"}


@pytest.mark.parametrize(
    "name",
    ["max_tokens", "total_tokens", "tokenizer", "secretary", "passwordless", "keyboard", "author"],
)
def test_names_that_only_resemble_a_sensitive_word_stay_visible(name: str) -> None:
    assert sanitize_event({name: "visible"}, SecurityPolicy()) == {name: "visible"}


def test_whole_word_matching_covers_headers_presets_and_bodies() -> None:
    policy = SecurityPolicy()

    headers = sanitize_event({"headers": {"Proxy-Authorization": "Basic abc"}}, policy)
    assert headers == {"headers": {"Proxy-Authorization": "***"}}
    gdpr = sanitize_event({"user_email": "ada@example.com"}, SecurityPolicy.from_preset("gdpr"))
    assert gdpr["user_email"].startswith("hmac-sha256:")
    form = redact_body("new_password=secret&max_tokens=5", policy)
    assert form == "new_password=***&max_tokens=5"
    assert redact_body('{"newPassword":"secret"}', policy) == '{"newPassword":"***"}'


def test_custom_camelcase_redacted_fields_and_headers_match_whole_words(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    custom_fields = ("userSecret", "APIKey", "oauth2Token")
    monkeypatch.setenv("OBS_REDACTED_FIELDS", ",".join(custom_fields))
    monkeypatch.setenv("OBS_REDACTED_HEADERS", "X-CustomToken")
    policies = [
        SecurityPolicy(redacted_fields=custom_fields, redacted_headers=("X-CustomToken",)),
        SecurityPolicy.from_env(),
    ]
    payload = {
        "userSecret": "s1",
        "usersecret": "s2",
        "myUserSecret": "s3",
        "user_secret": "s4",
        "my_api_key": "s5",
        "myOauth2Token": "s6",
        "userSecretive": "visible1",
        "otherSetting": "visible2",
        "headers": {
            "X-Custom-Token": "h1",
            "Proxy-X-Custom-Token": "h2",
            "X-Custom-Tokens": "visible3",
        },
    }
    expected = {
        "userSecret": "***",
        "usersecret": "***",
        "myUserSecret": "***",
        "user_secret": "***",
        "my_api_key": "***",
        "myOauth2Token": "***",
        "userSecretive": "visible1",
        "otherSetting": "visible2",
        "headers": {
            "X-Custom-Token": "***",
            "Proxy-X-Custom-Token": "***",
            "X-Custom-Tokens": "visible3",
        },
    }
    for policy in policies:
        assert sanitize_event(payload, policy) == expected
        assert redact_body('{"myUserSecret":"s3","otherSetting":"ok"}', policy) == (
            '{"myUserSecret":"***","otherSetting":"ok"}'
        )
        assert redact_body("myUserSecret=s3&otherSetting=ok", policy) == (
            "myUserSecret=***&otherSetting=ok"
        )


def test_sensitive_name_lookup_uses_lru_eviction_and_skips_long_keys() -> None:
    from concurrent.futures import ThreadPoolExecutor

    from fastapiobserver.security.redaction import (
        _MAX_REMEMBERED_NAME_LENGTH,
        _MAX_REMEMBERED_NAMES,
        _SensitiveNames,
    )

    names = _SensitiveNames(("password",))
    for i in range(_MAX_REMEMBERED_NAMES + 50):
        assert names[f"field_{i}_password"] is True
        assert names[f"safe_{i}"] is False

    info = names._cached.cache_info()
    assert info.currsize == _MAX_REMEMBERED_NAMES
    # New short keys still enter and hit the cache after exceeding _MAX_REMEMBERED_NAMES.
    assert names["fresh_token_safe"] is False
    hits_before = names._cached.cache_info().hits
    assert names["fresh_token_safe"] is False
    assert names._cached.cache_info().hits == hits_before + 1

    long_key = "a" * (_MAX_REMEMBERED_NAME_LENGTH + 1)
    assert names[long_key] is False
    assert names._cached.cache_info().currsize == _MAX_REMEMBERED_NAMES

    def worker(worker_id: int) -> bool:
        hot_ok = names["user_password"] is True
        flood_ok = all(
            names[f"w{worker_id}_k{j}"] is False
            and names[f"w{worker_id}_password_{j}"] is True
            for j in range(600)
        )
        return hot_ok and flood_ok

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert all(pool.map(worker, range(8)))

    assert names._cached.cache_info().currsize <= _MAX_REMEMBERED_NAMES
    hits_after_flood = names._cached.cache_info().hits
    assert names["hot_cache_key"] is False
    assert names["hot_cache_key"] is False
    assert names._cached.cache_info().hits == hits_after_flood + 1


def test_sanitize_event_drop_mode_removes_sensitive_fields() -> None:
    payload = {"password": "secret", "username": "alice"}

    sanitized = sanitize_event(payload, SecurityPolicy(redaction_mode="drop"))

    assert "password" not in sanitized
    assert sanitized["username"] == "alice"


def test_header_allowlist_drops_unlisted_headers() -> None:
    payload = {
        "headers": {
            "authorization": "Bearer abc",
            "x-request-id": "req-123",
            "user-agent": "pytest",
        }
    }
    policy = SecurityPolicy(header_allowlist=("x-request-id",))

    sanitized = sanitize_event(payload, policy)

    assert sanitized["headers"] == {"x-request-id": "req-123"}


def test_event_key_allowlist_drops_unlisted_keys() -> None:
    payload = {
        "method": "GET",
        "path": "/orders",
        "status_code": 200,
        "client_ip": "127.0.0.1",
    }
    policy = SecurityPolicy(event_key_allowlist=("method", "status_code"))

    sanitized = sanitize_event(payload, policy)

    assert sanitized == {"method": "GET", "status_code": 200}


def test_allowlist_combined_with_redaction() -> None:
    payload = {
        "headers": {
            "authorization": "Bearer abc",
            "x-api-key": "secret-key",
            "x-request-id": "req-999",
        }
    }
    policy = SecurityPolicy(
        header_allowlist=("authorization", "x-request-id"),
        redacted_headers=("authorization",),
    )

    sanitized = sanitize_event(payload, policy)

    assert sanitized["headers"]["authorization"] == "***"
    assert sanitized["headers"]["x-request-id"] == "req-999"
    assert "x-api-key" not in sanitized["headers"]


_ALLOWLIST = SecurityPolicy(event_key_allowlist=("method", "status_code"))


def test_an_event_key_allowlist_filters_the_event_not_the_records_own_fields() -> None:
    from fastapiobserver.security import sanitize_record

    record = {
        "timestamp": "2026-11-01T00:00:00+00:00",
        "message": "request.completed",
        "request_id": "req-1",
        "event": {"method": "GET", "path": "/orders/42", "status_code": 200, "password": "x"},
    }

    assert sanitize_record(record, _ALLOWLIST) == {
        "timestamp": "2026-11-01T00:00:00+00:00",
        "message": "request.completed",
        "request_id": "req-1",
        "event": {"method": "GET", "status_code": 200},
    }


def test_request_lines_keep_their_fields_with_an_event_key_allowlist(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from fastapiobserver import install_observability
    from fastapiobserver.logging import flush_logging

    app = FastAPI()

    @app.get("/orders/{order_id}")
    def order(order_id: int) -> dict[str, int]:
        return {"order_id": order_id}

    install_observability(
        app, ObservabilitySettings(), security_policy=_ALLOWLIST, metrics_enabled=False
    )
    TestClient(app).get("/orders/42")
    flush_logging()

    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line[:1] == "{"]
    [completed] = [line for line in lines if line.get("message") == "request.completed"]
    assert completed["request_id"]
    assert completed["event"] == {"method": "GET", "status_code": 200}


def test_a_database_model_that_prints_itself_is_logged_as_it_is_after_a_commit() -> None:
    sa = pytest.importorskip("sqlalchemy")
    orm = pytest.importorskip("sqlalchemy.orm")

    class Base(orm.MappedAsDataclass, orm.DeclarativeBase):
        pass

    class Item(Base):
        __tablename__ = "items"
        id = orm.mapped_column(sa.Integer, primary_key=True, init=False)
        title = orm.mapped_column(sa.String)
        __annotations__ = {"id": orm.Mapped[int], "title": orm.Mapped[str]}

        def __repr__(self) -> str:
            return f"Item {self.id}: {self.title}"

    engine = sa.create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with orm.Session(engine) as session:
        session.add(item := Item(title="tea"))
        session.commit()  # the repr() has to load the fields again
        assert snapshot(item) == {"id": 1, "title": "tea"}


def test_a_field_name_does_not_mask_the_librarys_own_fields() -> None:
    record = {"app_name": "shop", "request_id": "r-1", "event": {"name": "Ada", "id": 1}}
    policy = SecurityPolicy(redacted_fields=("name", "id"))
    assert sanitize_record(record, policy) == {**record, "event": {"name": "***", "id": "***"}}
    policy = SecurityPolicy(redacted_fields=("request_id",))
    assert sanitize_record(record, policy) == {**record, "request_id": "***"}
    enriched = {"service": {"password": "hunter2"}}
    assert sanitize_record(enriched, SecurityPolicy()) == {"service": {"password": "***"}}


def test_an_event_key_allowlist_also_covers_an_event_without_keys() -> None:
    assert sanitize_record({"event": "S3CRET", "level": "INFO"}, _ALLOWLIST) == {
        "event": {}, "level": "INFO",
    }


def test_otlp_attributes_keep_the_records_fields_with_an_event_key_allowlist() -> None:
    from fastapiobserver.otel.logs import _sanitize_record_custom_attributes

    record = logging.makeLogRecord(
        {
            "msg": "request.completed",
            "request_id": "req-1",
            "event": {"method": "GET", "path": "/x"},
        }
    )
    _sanitize_record_custom_attributes(record, _ALLOWLIST)

    assert record.request_id == "req-1"  # type: ignore[attr-defined]
    assert record.event == {"method": "GET"}  # type: ignore[attr-defined]


def test_otlp_attributes_with_a_leading_underscore_are_redacted_too() -> None:
    from fastapiobserver.otel.logs import _sanitize_record_custom_attributes

    record = logging.makeLogRecord({"msg": "login", "_password": "S3CRET"})
    _sanitize_record_custom_attributes(record, SecurityPolicy())

    assert record._password == "***"  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (r'{"pass\u0077ord":"secret","name":"ada"}', {"password": "***", "name": "ada"}),
        (r'[{"credentials":{"pass\u0077ord":"secret"}}]', [{"credentials": {"password": "***"}}]),
        ('{"password":{"nested":"secret"}}', {"password": "***"}),
        ('{"password":["secret"]}', {"password": "***"}),
        ('{"password":"secret","password":"***"}', {"password": "***"}),
    ],
)
def test_body_redaction_decodes_json_before_redacting(body: str, expected: object) -> None:
    result = redact_body(body, SecurityPolicy())

    assert "secret" not in result
    assert json.loads(result) == expected


def test_body_redaction_decodes_form_keys_and_preserves_repeated_fields() -> None:
    body = "name=Ada+Lovelace&note=a%26b%3Dc&pass%77ord=secret&password=second&empty="

    result = redact_body(body, SecurityPolicy())

    assert parse_qsl(result, keep_blank_values=True) == [
        ("name", "Ada Lovelace"),
        ("note", "a&b=c"),
        ("password", "***"),
        ("password", "***"),
        ("empty", ""),
    ]


@pytest.mark.parametrize("body", [r'{"pass\u0077ord":"secret"}', "pass%77ord=secret"])
@pytest.mark.parametrize("mode", ["mask", "drop", "hash"])
def test_encoded_body_keys_follow_the_redaction_mode(body: str, mode: str) -> None:
    policy = SecurityPolicy(redaction_mode=mode, hash_key=SecretStr("test-key"))

    result = redact_body(body, policy)
    parsed = json.loads(result) if body.startswith("{") else dict(parse_qsl(result))

    assert "secret" not in result
    if mode == "hash":
        assert parsed["password"].startswith("hmac-sha256:")
    else:
        assert parsed["password"] == "***"


@pytest.mark.parametrize(
    "body",
    [
        r'{"pass\u0077ord":"secret',
        '{"password":"secret=unfinished',
        '\ufeff{"password":"secret"}',
        "plain secret text",
        '{"access_token": "abc.de',
        # Text with an "=" in it isn't a form: these used to be logged as one field.
        '--b\r\nContent-Disposition: form-data; name="password"\r\n\r\nsecret\r\n--b--',
        '<login user="ada" password="secret"/>',
        "note=my password is secret",
        "user=ada;password=secret",
    ],
)
def test_body_redaction_masks_bodies_it_cannot_safely_inspect(body: str) -> None:
    assert redact_body(body, SecurityPolicy()) == "***"


def test_body_redaction_reads_forms_sent_without_percent_encoding() -> None:
    # What `curl -d` sends: reserved characters as they are.
    result = redact_body("email=ada@example.com&next=/home?tab=1&password=secret", SecurityPolicy())

    assert parse_qsl(result) == [
        ("email", "ada@example.com"),
        ("next", "/home?tab=1"),
        ("password", "***"),
    ]


def test_body_redaction_masks_excessive_nesting() -> None:
    body = "[" * 1100 + '{"password":"secret"}' + "]" * 1100

    result = redact_body(body, SecurityPolicy())

    assert "secret" not in result
    assert "***" in result
    assert len(result) < len(body)


def test_hash_redaction_accepts_unpaired_surrogates_in_json_values() -> None:
    policy = SecurityPolicy(redaction_mode="hash", hash_key=SecretStr("test-key"))

    result = redact_body(r'{"password":"\ud800"}', policy)

    assert json.loads(result)["password"].startswith("hmac-sha256:")
    assert "\\ud800" not in result


def test_event_allowlist_does_not_remove_body_fields() -> None:
    policy = SecurityPolicy(event_key_allowlist=("method",))

    result = redact_body(r'{"name":"ada","pass\u0077ord":"secret"}', policy)

    assert json.loads(result) == {"name": "ada", "password": "***"}


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("username=ada&password=hunter2&x=1", "username=ada&password=***&x=1"),
        (
            '{"user":{"secret":7},"items":[{"token":"t"}]}',
            '{"user":{"secret":"***"},"items":[{"token":"***"}]}',
        ),
        ('{"note":"no secrets, 10:00"}', '{"note":"no secrets, 10:00"}'),
    ],
)
def test_body_redaction_keeps_the_original_layout(body: str, expected: str) -> None:
    assert redact_body(body, SecurityPolicy()) == expected


def test_sanitize_event_masks_data_beyond_depth_limit() -> None:
    deep_dict: dict = {"password": "secret"}
    deep_list: list = [{"password": "secret"}]
    for _ in range(MAX_SANITIZE_DEPTH + 20):
        deep_dict = {"nested": deep_dict}
        deep_list = [deep_list]

    result = sanitize_event({"dict": deep_dict, "list": deep_list}, SecurityPolicy())

    assert "secret" not in repr(result)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "Cannot connect to postgres://admin:s3cret@db.example.com:5432/prod",
            "Cannot connect to postgres://***:***@db.example.com:5432/prod",
        ),
        (
            "DB: postgres://u1:p1@host1/db Cache: redis://u2:p2@host2/0",
            "DB: postgres://***:***@host1/db Cache: redis://***:***@host2/0",
        ),
        ("redis://:s3cret@cache:6379/0", "redis://***:***@cache:6379/0"),
        ("Connection refused on port 8080", "Connection refused on port 8080"),
        (
            'GET http://api:8080/users failed\n    @app.get("/users")',
            'GET http://api:8080/users failed\n    @app.get("/users")',
        ),
    ],
)
def test_url_credentials_are_stripped_from_text(text: str, expected: str) -> None:
    assert strip_url_credentials(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "(IntegrityError) failed: u.email\n[SQL: insert into u values (?, ?)]\n"
            "[parameters: ('ada', 'h]ash')]\n(Background on this error at: https://e)",
            "(IntegrityError) failed: u.email\n[SQL: insert into u values (?, ?)]\n"
            "[parameters: ***]\n(Background on this error at: https://e)",
        ),
        (
            "DETAIL:  Key (lower(email), org)=(ada (a) b, 4) already exists.",
            "DETAIL:  Key (lower(email), org)=(***) already exists.",
        ),
        (
            'Key (id)=(7) is still referenced from table "orders".',
            'Key (id)=(***) is still referenced from table "orders".',
        ),
        (
            "Key (room)=(ada) conflicts with existing key (room)=(bob).",
            "Key (room)=(***) conflicts with existing key (room)=(***).",
        ),
        (
            "Failing row contains (1, ada\nlovelace, null).\nCONTEXT:  COPY",
            "Failing row contains (***).\nCONTEXT:  COPY",
        ),
        ("Duplicate entry 'ada' for key 'u.email'", "Duplicate entry '***' for key 'u.email'"),
        ("The duplicate key value is (ada). (2627)", "The duplicate key value is (***). (2627)"),
        (
            "[type=int_parsing, input_value='ada', input_type=str]",
            "[type=int_parsing, input_value=***, input_type=str]",
        ),
        ("no end: [parameters: ('ada', 'lovel", "no end: [parameters: ***"),
        ("KeyError: 'name' in {'input': 5}", "KeyError: 'name' in {'input': 5}"),
    ],
)
def test_values_that_errors_repeat_are_masked(text: str, expected: str) -> None:
    assert redact_error_text(text) == expected


def test_failed_requests_are_logged_without_the_data_they_failed_on() -> None:
    sqlalchemy = pytest.importorskip("sqlalchemy")
    engine = sqlalchemy.create_engine("sqlite://", poolclass=sqlalchemy.pool.StaticPool)

    class User(BaseModel):
        id: int

    user_data = {"id": "ada@x"}  # stack traces quote the lines below, not this one
    app = FastAPI()

    @app.get("/query")
    async def query() -> None:
        try:
            with engine.connect() as connection:
                connection.execute(sqlalchemy.text("SELECT :id FROM missing"), user_data)
        except sqlalchemy.exc.OperationalError as error:
            raise RuntimeError("signup failed") from error

    @app.get("/validate")
    def validate() -> None:
        User.model_validate(user_data)

    @app.get("/respond", response_model=User)
    def respond() -> dict[str, str]:
        return user_data

    install_observability(app, metrics_enabled=False)
    collector = capture_logs()
    client = TestClient(app, raise_server_exceptions=False)
    statuses = [client.get(path).status_code for path in ("/query", "/validate", "/respond")]
    shutdown_logging()

    assert statuses == [500, 500, 500]
    errors = [p["error"] for p in collector.payloads if "error" in p]
    assert [e["type"] for e in errors] == [
        "RuntimeError", "ValidationError", "ResponseValidationError",
    ]
    assert not [line for line in collector.lines if "ada@x" in line]
    # What went wrong, and where, is still there.
    assert "[SQL: SELECT ? FROM missing]" in errors[0]["stacktrace"]
    assert "Input should be a valid integer" in errors[1]["message"]
    assert "'loc': ('response', 'id')" in errors[2]["message"]


@pytest.mark.parametrize("library", ["httpx", "httpx2"])
def test_http_clients_do_not_log_the_urls_they_call_unless_asked(library: str) -> None:
    module = pytest.importorskip(library)
    client_logger = logging.getLogger(library)
    original_level = client_logger.level

    def logged_during_a_call() -> list[str]:
        collector = capture_logs()
        with module.Client(transport=module.MockTransport(lambda _: module.Response(200))) as c:
            c.get("https://api.example.com/v1?key=k-123")
        shutdown_logging()
        return collector.lines

    try:
        client_logger.setLevel(logging.NOTSET)
        assert logged_during_a_call() == []
        client_logger.setLevel(logging.INFO)  # an application that wants the lines
        assert "k-123" in logged_during_a_call()[0]
    finally:
        client_logger.setLevel(original_level)


def test_exception_messages_are_stripped_and_truncated() -> None:
    assert len(_sanitize_exception_message("x" * 1000, max_length=256)) == 256
    event = _RequestEventBuilder(SecurityPolicy()).build(
        method="GET",
        path="/test",
        status_code=500,
        duration_seconds=0.1,
        client_ip=None,
        request_body=None,
        response_body=None,
        error_type="server_error",
        exception=ConnectionError("Failed: postgres://admin:secret123@db.prod.internal:5432/mydb"),
    )
    assert event["exception_message"] == "Failed: postgres://***:***@db.prod.internal:5432/mydb"


def _formatted_error(error: Exception) -> dict[str, Any]:
    """The "error" object of the line that logs *error*, raised here."""
    try:
        raise error
    except type(error):
        record = logging.LogRecord(
            "t", logging.ERROR, __file__, 1, "db.failed", None,
            (type(error), error, error.__traceback__),
        )
    return json.loads(StructuredJsonFormatter(ObservabilitySettings()).format(record))["error"]


def test_formatter_strips_credentials_from_error() -> None:
    error = _formatted_error(
        ConnectionError("could not connect to postgresql://admin:hunter2@db/app")
    )

    assert "hunter2" not in str(error)
    assert error["message"] == "could not connect to postgresql://***:***@db/app"
    assert "postgresql://***:***@db/app" in error["stacktrace"]


def test_a_long_error_keeps_the_start_and_end_of_its_text() -> None:
    error = _formatted_error(ValueError("start " + "x" * 1_000_000 + " end"))

    for text in (error["message"], error["stacktrace"]):
        assert len(text) < 33_000
        assert " characters cut] ..." in text
        assert text.endswith(" end")
    assert error["message"].startswith("start ")
    assert error["stacktrace"].startswith("Traceback")
