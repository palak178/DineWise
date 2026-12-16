"""Record/replay for outbound HTTP, so the eval suite is deterministic and runs offline.

The seam is an `httpx` transport rather than a wrapper around each tool. A transport sits
below every code path that can reach the network — `SiteFetcher`, the search backends,
anything else that is handed the same client — so there is no second route to the network
that forgot to go through the recorder.

Four decisions are worth recording:

1. **A cassette miss in `replay` mode raises.** The alternative — falling through to the
   network — would make an eval *look* reproducible while quietly depending on a live SERP.
   A run that silently hit the network is worse than a run that failed, because only one of
   them is detectable later.
2. **Keys are canonicalised before hashing.** Query parameters are sorted and JSON bodies
   are key-sorted, because `?a=1&b=2` and `?b=2&a=1` are the same request and a cassette
   that misses on parameter order is a cassette that gets re-recorded until someone deletes
   the whole idea.
3. **Secrets are redacted before the key is derived, not just before the write.** That is
   what lets a cassette recorded with a real Tavily key replay in CI where there is no key:
   the key never participated in the identity of the request. The redaction therefore does
   double duty, and the ordering is load-bearing.
4. **Bodies are stored decoded, with `Content-Encoding` dropped.** A cassette is a committed
   artifact that a human reviews; base64 gzip would make it unreadable, and the recomputed
   `Content-Length` keeps the size caps in `SiteFetcher` meaningful on replay.

Cassettes live under `evals/cassettes/<name>.json`. They are committed: that is the point.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from enum import StrEnum
from pathlib import Path
from typing import Any, Final, Self
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from dinewise.config import Settings

__all__ = [
    "CASSETTE_EXTENSION_KEY",
    "REDACTED",
    "CassetteError",
    "CassetteMiss",
    "CassetteMode",
    "CassetteTransport",
    "HttpCassette",
    "RecordedInteraction",
    "canonical_body",
    "canonical_url",
    "cassette_key",
    "redact_text",
    "was_replayed",
]

REDACTED: Final = "<redacted>"

CASSETTE_EXTENSION_KEY: Final = "from_cassette"
"""Set on every response this transport produces, so `ToolCallEvent.from_cassette` can be
filled in truthfully rather than guessed from the mode."""

CASSETTE_FORMAT_VERSION: Final = 1

# Parameter and header names whose *value* is a credential. Matched case-insensitively,
# both exactly and as a substring, because the long tail (`x-api-key`, `apiKey`,
# `access_token`) is not worth enumerating exhaustively.
_SECRET_NAME_EXACT: Final[frozenset[str]] = frozenset(
    {"auth", "authorization", "cookie", "key", "password", "pwd", "sig", "signature", "token"}
)
_SECRET_NAME_SUBSTRINGS: Final[tuple[str, ...]] = (
    "api_key",
    "apikey",
    "api-key",
    "secret",
    "token",
    "passwd",
    "password",
    "credential",
    "authorization",
)

# Headers that describe the *transfer* rather than the content. Dropped on write because the
# stored body is already decoded; keeping `Content-Encoding: gzip` next to plain text would
# make httpx try to gunzip it on replay.
_TRANSFER_HEADERS: Final[frozenset[str]] = frozenset(
    {"content-encoding", "content-length", "transfer-encoding", "connection", "keep-alive"}
)

# Value-shaped detection, for keys that arrive somewhere we did not anticipate. Covers the
# common vendor prefixes (Tavily `tvly-`, OpenAI/Anthropic `sk-`, Groq `gsk_`, GitHub `ghp_`).
#
# Google is a SEPARATE alternative with no separator, and the first version of this pattern got
# that wrong: `AIza` was folded in with the prefixes above and so required `[-_]` after it.
# Real Google keys are `AIzaSy...` with nothing between, so that alternative had never matched
# a key in its life. Found when five recorded cassettes turned out to carry live Google Maps
# keys lifted from restaurants' own page source - see `RecordedInteraction.from_exchange`.
# Mapbox is a THIRD separate alternative, for the same reason Google is a second one: its
# tokens are `pk.eyJ...` / `sk.eyJ...`, dot-separated, so the `[-_]` branch never matched one.
# GitHub's push protection caught 18 of them across the cassettes - tokens belonging to
# `jpopmenu`, the platform several restaurants in this corpus host their menus on. Scoped to
# the pk./sk. prefix rather than matching bare `eyJ`, because a plain JWT is not a credential
# and blanking every one would corrupt page content the evals replay.
_KEY_SHAPED: Final = re.compile(
    r"\b(?:tvly|sk|sk-ant|gsk|ghp|gho|pplx|xai)[-_][A-Za-z0-9_\-]{8,}\b"
    r"|\bAIza[A-Za-z0-9_\-]{30,}\b"
    r"|\b[ps]k\.eyJ[A-Za-z0-9_\-]{10,}(?:\.[A-Za-z0-9_\-]+){0,2}"
)


class CassetteError(RuntimeError):
    """Base class for cassette failures."""


class CassetteMiss(CassetteError):
    """Raised in `replay` mode when no recorded interaction matches the request.

    Deliberately loud and deliberately not recoverable: the correct response to a miss is to
    re-record, not to fall through to the network.
    """

    def __init__(self, *, key: str, method: str, url: str, cassette: HttpCassette) -> None:
        self.key = key
        self.method = method
        self.url = url
        self.cassette_name = cassette.name
        super().__init__(
            f"cassette miss in replay mode: {method} {url} (key={key}) is not in cassette "
            f"{cassette.name!r} at {cassette.path}. "
            f"It has {len(cassette.interactions)} interaction(s). "
            "Re-record with CASSETTE_MODE=record rather than letting the run hit the network."
        )


class CassetteMode(StrEnum):
    """What the transport does with a request."""

    RECORD = "record"
    """Hit the network and save what came back. Overwrites an existing entry for the key."""

    REPLAY = "replay"
    """Serve from disk. A miss raises `CassetteMiss`; it never passes through."""

    OFF = "off"
    """Straight passthrough, no reading and no writing. Production."""

    @classmethod
    def parse(cls, raw: str) -> CassetteMode:
        """Accept the spellings `Settings.cassette_mode` allows.

        `config.Settings` calls the passthrough mode "live" because that reads better in a
        `.env`; this module calls it "off" because that reads better at a call site. Mapping
        here keeps both, rather than adding a fourth name to the settings enum.
        """
        normalised = raw.strip().lower()
        if normalised == "live":
            return cls.OFF
        try:
            return cls(normalised)
        except ValueError as exc:
            allowed = sorted({*(m.value for m in cls), "live"})
            raise ValueError(f"unknown cassette mode {raw!r}; expected one of {allowed}") from exc

    @classmethod
    def from_settings(cls, settings: Settings) -> CassetteMode:
        return cls.parse(settings.cassette_mode)


def _is_secret_name(name: str) -> bool:
    lowered = name.strip().lower()
    if lowered in _SECRET_NAME_EXACT:
        return True
    return any(fragment in lowered for fragment in _SECRET_NAME_SUBSTRINGS)


def redact_text(text: str) -> str:
    """Blank out anything key-shaped in free text.

    The named-parameter redaction below catches the cases we know about; this catches a key
    that turns up somewhere nobody thought to look. Cheap, and the failure mode it prevents
    is a credential committed to a repo that gets submitted.
    """
    return _KEY_SHAPED.sub(REDACTED, text)


def _redact_pairs(pairs: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
    return [(k, REDACTED if _is_secret_name(k) else redact_text(v)) for k, v in pairs]


def _redact_json(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(k): (REDACTED if _is_secret_name(str(k)) else _redact_json(v))
            for k, v in sorted(value.items(), key=lambda item: str(item[0]))
        }
    if isinstance(value, list):
        return [_redact_json(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


def redact_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Header map with credential headers blanked and transfer headers dropped."""
    out: dict[str, str] = {}
    for name, value in headers.items():
        lowered = name.lower()
        if lowered in _TRANSFER_HEADERS:
            continue
        out[lowered] = REDACTED if _is_secret_name(lowered) else redact_text(value)
    return out


def canonical_url(url: str | httpx.URL) -> str:
    """URL reduced to what identifies the request, with secrets already removed.

    Lowercases scheme and host, drops the default port, drops the fragment, drops any
    userinfo, and **sorts the query parameters** — without which a cassette recorded from
    `?query=x&max=5` misses on `?max=5&query=x` for no reason a reader could ever guess.
    """
    parts = urlsplit(str(url))
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower().rstrip(".")
    default_port = {"http": 80, "https": 443}.get(scheme)
    netloc = host if parts.port in (None, default_port) else f"{host}:{parts.port}"
    query = urlencode(sorted(_redact_pairs(parse_qsl(parts.query, keep_blank_values=True))))
    return urlunsplit((scheme, netloc, parts.path or "/", query, ""))


def canonical_body(body: bytes, content_type: str | None = None) -> str:
    """Request body reduced to a stable, redacted string.

    JSON is re-serialised with sorted keys so that a provider client reordering its payload
    does not invalidate every recorded cassette. Anything that is not JSON or form data is
    kept verbatim where it is text and hashed where it is not — a binary upload has no
    canonical form worth inventing.
    """
    if not body:
        return ""
    mime = (content_type or "").split(";")[0].strip().lower()
    if mime == "application/x-www-form-urlencoded":
        try:
            decoded = body.decode("utf-8")
        except UnicodeDecodeError:
            return f"sha256:{hashlib.sha256(body).hexdigest()}"
        return urlencode(sorted(_redact_pairs(parse_qsl(decoded, keep_blank_values=True))))
    try:
        parsed = json.loads(body)
    except (UnicodeDecodeError, ValueError):
        try:
            return redact_text(body.decode("utf-8"))
        except UnicodeDecodeError:
            return f"sha256:{hashlib.sha256(body).hexdigest()}"
    return json.dumps(_redact_json(parsed), sort_keys=True, separators=(",", ":"))


def cassette_key(
    method: str, url: str | httpx.URL, body: bytes = b"", *, content_type: str | None = None
) -> str:
    """Stable identity of a request: method + canonical URL + canonical body."""
    material = "\n".join((method.upper(), canonical_url(url), canonical_body(body, content_type)))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


class RecordedInteraction(BaseModel):
    """One recorded request/response pair, as it appears in the committed JSON."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    key: str
    method: str
    url: str = Field(description="The canonical, redacted URL. Never the raw one.")
    request_body: str | None = None
    status: int
    headers: dict[str, str] = Field(default_factory=dict)
    body: str = ""
    body_encoding: str = Field(default="text", description="'text' or 'base64'.")
    recorded_at: dt.datetime

    @field_validator("recorded_at")
    @classmethod
    def _require_tz(cls, v: dt.datetime) -> dt.datetime:
        if v.tzinfo is None:
            raise ValueError("recorded_at must be timezone-aware")
        return v

    @field_validator("body_encoding")
    @classmethod
    def _known_encoding(cls, v: str) -> str:
        if v not in ("text", "base64"):
            raise ValueError(f"body_encoding must be 'text' or 'base64', got {v!r}")
        return v

    @classmethod
    def build(
        cls,
        *,
        key: str,
        method: str,
        url: str | httpx.URL,
        request_body: bytes,
        content_type: str | None,
        status: int,
        headers: Mapping[str, str],
        body: bytes,
        recorded_at: dt.datetime,
    ) -> RecordedInteraction:
        try:
            # The RESPONSE body is redacted too, which is not obvious and is the point.
            # Headers and request bodies were already covered because that is where *our* keys
            # live. A response body holds a third party's page, and it turns out those carry
            # credentials: five cassettes recorded on 2026-12-16 each contained a live Google
            # Maps key (`AIzaSy...`) embedded in a restaurant's own HTML, and those files are
            # committed to a repository that gets submitted.
            #
            # Not our secret, but that is not the test. Re-publishing someone else's
            # browser-embedded key in a public artifact is careless regardless of how
            # semi-public it already was, and a cassette is exactly the kind of file nobody
            # re-reads before committing. Keys are never restaurant facts, so nothing a grader
            # or the researcher depends on is lost by blanking them.
            text, encoding = redact_text(body.decode("utf-8")), "text"
        except UnicodeDecodeError:
            # Base64 of a binary body: not text, so there is nothing for a text pattern to
            # match, and the bodies that reach here are images rather than pages.
            text, encoding = base64.b64encode(body).decode("ascii"), "base64"
        canonical_request_body = canonical_body(request_body, content_type)
        return cls(
            key=key,
            method=method.upper(),
            url=canonical_url(url),
            request_body=canonical_request_body or None,
            status=status,
            headers=redact_headers(headers),
            body=text,
            body_encoding=encoding,
            recorded_at=recorded_at,
        )

    def content(self) -> bytes:
        if self.body_encoding == "base64":
            return base64.b64decode(self.body)
        return self.body.encode("utf-8")

    def to_response(self) -> httpx.Response:
        return httpx.Response(
            status_code=self.status,
            headers=self.headers,
            content=self.content(),
            extensions={CASSETTE_EXTENSION_KEY: True},
        )


class HttpCassette:
    """A named set of recorded interactions, backed by one JSON file."""

    def __init__(self, path: Path, *, name: str | None = None) -> None:
        self.path = path
        self.name = name or path.stem
        self.interactions: dict[str, RecordedInteraction] = {}

    @classmethod
    def load(cls, directory: Path | str, name: str) -> Self:
        """Load `<directory>/<name>.json`, tolerating absence.

        An absent cassette is not an error here: in `record` mode it is the normal starting
        state. A *miss* against an empty cassette is where replay mode complains, and it
        complains there because that is where the message can name the request.
        """
        path = Path(directory) / f"{name}.json"
        cassette = cls(path, name=name)
        if not path.exists():
            return cassette
        raw = json.loads(path.read_text("utf-8"))
        version = raw.get("version")
        if version != CASSETTE_FORMAT_VERSION:
            raise CassetteError(
                f"cassette {path} has format version {version!r}, expected "
                f"{CASSETTE_FORMAT_VERSION}; re-record it"
            )
        for key, entry in raw.get("interactions", {}).items():
            cassette.interactions[key] = RecordedInteraction.model_validate(entry)
        return cassette

    def get(self, key: str) -> RecordedInteraction | None:
        return self.interactions.get(key)

    def put(self, interaction: RecordedInteraction) -> None:
        self.interactions[interaction.key] = interaction

    def save(self) -> None:
        """Write the cassette, sorted, so a re-record produces a reviewable diff."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": CASSETTE_FORMAT_VERSION,
            "name": self.name,
            "interactions": {
                key: self.interactions[key].model_dump(mode="json")
                for key in sorted(self.interactions)
            },
        }
        self.path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", "utf-8")


def was_replayed(response: httpx.Response) -> bool:
    """Whether this response came off a cassette.

    Read from the response rather than inferred from the mode, because in `record` mode some
    responses are live and some may already have been present.
    """
    return bool(response.extensions.get(CASSETTE_EXTENSION_KEY, False))


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class CassetteTransport(httpx.AsyncBaseTransport):
    """An `httpx` transport that records, replays, or does neither.

    Wraps an inner transport rather than owning a client, so it composes with the fetch
    allowlist guard in `tools.web_fetch`: the allowlist goes *outside* this, which is what
    makes "a refused host reaches neither the network nor a cassette" true.
    """

    def __init__(
        self,
        cassette: HttpCassette,
        *,
        mode: CassetteMode = CassetteMode.REPLAY,
        inner: httpx.AsyncBaseTransport | None = None,
        now: Any = _utcnow,
        autosave: bool = True,
    ) -> None:
        self.cassette = cassette
        self.mode = mode
        self._inner = inner if inner is not None else httpx.AsyncHTTPTransport()
        self._now = now
        self._autosave = autosave
        self.replayed_count = 0
        self.recorded_count = 0
        self.passthrough_count = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.mode is CassetteMode.OFF:
            self.passthrough_count += 1
            return await self._inner.handle_async_request(request)

        body = await _request_body(request)
        content_type = request.headers.get("content-type")
        key = cassette_key(request.method, request.url, body, content_type=content_type)

        if self.mode is CassetteMode.REPLAY:
            interaction = self.cassette.get(key)
            if interaction is None:
                raise CassetteMiss(
                    key=key,
                    method=request.method,
                    url=str(request.url),
                    cassette=self.cassette,
                )
            self.replayed_count += 1
            return interaction.to_response()

        return await self._record(request, key=key, body=body, content_type=content_type)

    async def _record(
        self,
        request: httpx.Request,
        *,
        key: str,
        body: bytes,
        content_type: str | None,
    ) -> httpx.Response:
        response = await self._inner.handle_async_request(request)
        try:
            # Decoded, not raw: a committed cassette has to be readable, and httpx will set a
            # correct Content-Length when the stored bytes are handed back on replay.
            content = await response.aread()
        finally:
            await response.aclose()
        interaction = RecordedInteraction.build(
            key=key,
            method=request.method,
            url=request.url,
            request_body=body,
            content_type=content_type,
            status=response.status_code,
            headers=response.headers,
            body=content,
            recorded_at=self._now(),
        )
        self.cassette.put(interaction)
        if self._autosave:
            self.cassette.save()
        self.recorded_count += 1
        return httpx.Response(
            status_code=response.status_code,
            headers=_strip_transfer_headers(response.headers),
            content=content,
            extensions={CASSETTE_EXTENSION_KEY: False},
        )

    async def aclose(self) -> None:
        await self._inner.aclose()


def _strip_transfer_headers(headers: httpx.Headers) -> list[tuple[str, str]]:
    return [(k, v) for k, v in headers.items() if k.lower() not in _TRANSFER_HEADERS]


async def _request_body(request: httpx.Request) -> bytes:
    """The request body, without consuming a stream the client still needs."""
    try:
        return request.content
    except httpx.RequestNotRead:
        return await request.aread()
