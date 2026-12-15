"""Schema invariant tests.

These are not "does Pydantic work" tests. Each one pins an invariant that the rest of the
system relies on being impossible to violate — most importantly the allergy-safety rules,
which must be unrepresentable rather than merely discouraged.
"""

from __future__ import annotations

import datetime as dt

import pytest
from pydantic import ValidationError

from dinewise.schemas import (
    DietaryNeed,
    DietarySupport,
    DietKind,
    EvidenceLevel,
    PriceBand,
    Provenanced,
    Restaurant,
    Severity,
    SourceKind,
    TimeRange,
)
from dinewise.schemas.api import DiningStyle, PlanRequest
from dinewise.schemas.hours import DayHours, HoursRecord, WeeklyHours

UTC = dt.UTC
NOW = dt.datetime(2026, 12, 15, 12, 0, tzinfo=UTC)


def _prov(value: str, source: SourceKind = SourceKind.OSM, **kw: object) -> Provenanced[str]:
    defaults: dict[str, object] = {"fetched_at": NOW}
    if source in (SourceKind.SITE, SourceKind.WEB_SEARCH):
        defaults["source_url"] = "https://example.com/menu"
    return Provenanced[str](value=value, source=source, **(defaults | kw))  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Provenance
# ---------------------------------------------------------------------------


class TestProvenance:
    def test_naive_timestamp_rejected(self) -> None:
        """SF observes DST; a naive timestamp compares wrong across the boundary."""
        with pytest.raises(ValidationError, match="timezone-aware"):
            Provenanced[str](
                value="x", source=SourceKind.OSM, fetched_at=dt.datetime(2026, 12, 15, 12, 0)
            )

    def test_site_source_requires_url(self) -> None:
        with pytest.raises(ValidationError, match="requires a source_url"):
            Provenanced[str](value="x", source=SourceKind.SITE, fetched_at=NOW)

    def test_non_http_url_rejected(self) -> None:
        with pytest.raises(ValidationError, match="http"):
            Provenanced[str](
                value="x", source=SourceKind.SITE, source_url="ftp://x", fetched_at=NOW
            )

    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            (SourceKind.OSM, True),
            (SourceKind.SITE, True),
            (SourceKind.DERIVED, True),
            (SourceKind.PLACES, False),
            (SourceKind.WEB_SEARCH, False),
        ],
    )
    def test_redistributable_follows_licence(self, source: SourceKind, expected: bool) -> None:
        """The KB sample exporter keys off this, so it is the licence boundary in code."""
        assert _prov("x", source).redistributable is expected

    def test_staleness(self) -> None:
        p = _prov("x")
        assert p.is_stale(NOW + dt.timedelta(days=8), dt.timedelta(days=7))
        assert not p.is_stale(NOW + dt.timedelta(days=6), dt.timedelta(days=7))


# ---------------------------------------------------------------------------
# Dietary — the safety core
# ---------------------------------------------------------------------------


class TestDietarySafety:
    def test_halal_cannot_be_an_allergy(self) -> None:
        """A dietary practice is not an allergen. Someone may keep halal *and* have a wheat
        allergy, but recording halal as an allergy misrepresents both."""
        with pytest.raises(ValidationError, match="cannot have severity=allergy"):
            DietaryNeed(kind=DietKind.HALAL, severity=Severity.ALLERGY)

    @pytest.mark.parametrize(
        "kind", [DietKind.VEGAN, DietKind.VEGETARIAN, DietKind.KOSHER, DietKind.PESCATARIAN]
    )
    def test_all_preference_only_kinds_reject_allergy(self, kind: DietKind) -> None:
        with pytest.raises(ValidationError):
            DietaryNeed(kind=kind, severity=Severity.ALLERGY)

    def test_gluten_free_can_be_either(self) -> None:
        """Gluten-free is the canonical example of an axis that is a preference for some and
        a medical requirement for others. Both must be representable."""
        assert (
            DietaryNeed(
                kind=DietKind.GLUTEN_FREE, severity=Severity.PREFERENCE
            ).requires_verified_evidence
            is False
        )
        assert (
            DietaryNeed(
                kind=DietKind.GLUTEN_FREE, severity=Severity.ALLERGY
            ).requires_verified_evidence
            is True
        )

    def test_verified_support_requires_evidence(self) -> None:
        with pytest.raises(ValidationError, match="requires at least one piece of evidence"):
            DietarySupport(kind=DietKind.GLUTEN_FREE, level=EvidenceLevel.VERIFIED)

    def test_verified_support_requires_quoted_snippet(self) -> None:
        """`verified` is the level that can get someone hurt, so it must have something
        quotable behind it rather than being an assertion."""
        with pytest.raises(ValidationError, match="quoted snippet"):
            DietarySupport(
                kind=DietKind.GLUTEN_FREE,
                level=EvidenceLevel.VERIFIED,
                evidence=(_prov("gf", SourceKind.SITE),),  # no snippet
            )

    def test_verified_support_requires_resolvable_url(self) -> None:
        with pytest.raises(ValidationError, match="resolvable URL"):
            DietarySupport(
                kind=DietKind.GLUTEN_FREE,
                level=EvidenceLevel.VERIFIED,
                evidence=(
                    Provenanced[str](
                        value="gf",
                        source=SourceKind.OSM,  # OSM needs no URL, so none is set
                        fetched_at=NOW,
                        snippet="dedicated gluten-free fryer",
                    ),
                ),
            )

    def test_well_formed_verified_support_constructs(self) -> None:
        support = DietarySupport(
            kind=DietKind.GLUTEN_FREE,
            level=EvidenceLevel.VERIFIED,
            evidence=(
                _prov("gf menu", SourceKind.SITE, snippet="We have a dedicated gluten-free fryer."),
            ),
        )
        assert support.level is EvidenceLevel.VERIFIED

    def test_likely_and_unknown_need_no_evidence(self) -> None:
        """Inference is allowed to be cheap; it just may never satisfy an allergy."""
        assert DietarySupport(kind=DietKind.VEGAN, level=EvidenceLevel.LIKELY).evidence == ()
        assert DietarySupport(kind=DietKind.VEGAN, level=EvidenceLevel.UNKNOWN).evidence == ()


# ---------------------------------------------------------------------------
# Hours
# ---------------------------------------------------------------------------


class TestHours:
    def test_past_midnight_close_is_representable(self) -> None:
        r = TimeRange(open_min=18 * 60, close_min=26 * 60)  # 18:00 - 02:00
        assert r.crosses_midnight
        assert r.contains(23 * 60 + 30)
        assert not r.contains(17 * 60)

    def test_close_before_open_rejected(self) -> None:
        with pytest.raises(ValidationError, match="must be after"):
            TimeRange(open_min=20 * 60, close_min=9 * 60)

    def test_overlapping_ranges_rejected(self) -> None:
        """Overlap means the parser misread the page; failing loudly beats double-counting
        a split lunch/dinner service."""
        with pytest.raises(ValidationError, match="overlapping"):
            DayHours(
                ranges=(
                    TimeRange(open_min=11 * 60, close_min=15 * 60),
                    TimeRange(open_min=14 * 60, close_min=22 * 60),
                )
            )

    def test_split_service_allowed(self) -> None:
        d = DayHours(
            ranges=(
                TimeRange(open_min=11 * 60, close_min=14 * 60),
                TimeRange(open_min=17 * 60, close_min=22 * 60),
            )
        )
        assert len(d.ranges) == 2

    def test_unknown_hours_distinct_from_closed(self) -> None:
        """`days={}` means we have no data and must escalate. `DayHours()` positively asserts
        closure. Collapsing them would let the system claim closure on no evidence."""
        assert WeeklyHours().is_empty
        assert HoursRecord().is_empty
        assert DayHours().is_closed


# ---------------------------------------------------------------------------
# Restaurant — mandatory field enforcement
# ---------------------------------------------------------------------------


def _restaurant(**overrides: object) -> Restaurant:
    base: dict[str, object] = {
        "id": "node/1",
        "name": "Test Kitchen",
        "lat": 37.76,
        "lon": -122.42,
        "neighborhood": "Mission",
        "website": _prov("https://example.com"),
        "phone": _prov("+1 415 555 0100"),
        "built_at": NOW,
    }
    return Restaurant(**(base | overrides))  # type: ignore[arg-type]


class TestRestaurantMandatoryFields:
    def test_constructs_with_mandatory_fields(self) -> None:
        assert _restaurant().website.value == "https://example.com"

    @pytest.mark.parametrize("field", ["website", "phone"])
    def test_missing_mandatory_field_is_unrepresentable(self, field: str) -> None:
        """The brief requires both so the data can be verified. Enforcing it at the type
        level turns 'dropped, never guessed' into something that cannot be bypassed."""
        payload: dict[str, object] = {
            "id": "node/1",
            "name": "X",
            "lat": 37.76,
            "lon": -122.42,
            "neighborhood": "Mission",
            "website": _prov("https://example.com"),
            "phone": _prov("+1 415 555 0100"),
            "built_at": NOW,
        }
        del payload[field]
        with pytest.raises(ValidationError):
            Restaurant(**payload)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad", ["", "   ", "N/A", "unknown", "-", "none", "TBD"])
    def test_placeholder_contact_values_rejected(self, bad: str) -> None:
        """A placeholder phone number is worse than a missing row: it looks verified. This is
        precisely the failure the brief's verification request is designed to catch."""
        with pytest.raises(ValidationError):
            _restaurant(phone=_prov(bad))

    def test_price_band_renders_dollars(self) -> None:
        assert PriceBand.UPSCALE.dollars == "$$$"


# ---------------------------------------------------------------------------
# PlanRequest
# ---------------------------------------------------------------------------


class TestPlanRequest:
    def _req(self, **kw: object) -> PlanRequest:
        base: dict[str, object] = {
            "party_size": 8,
            "when": dt.datetime(2026, 12, 25, 19, 30, tzinfo=UTC),
        }
        return PlanRequest(**(base | kw))  # type: ignore[arg-type]

    def test_naive_when_rejected(self) -> None:
        with pytest.raises(ValidationError, match="timezone-aware"):
            PlanRequest(party_size=4, when=dt.datetime(2026, 12, 25, 19, 30))

    def test_inverted_budget_rejected(self) -> None:
        with pytest.raises(ValidationError, match="budget_min cannot exceed"):
            self._req(budget_min=PriceBand.FINE, budget_max=PriceBand.BUDGET)

    def test_duplicate_dietary_kinds_rejected(self) -> None:
        """Group needs are merged per axis at the strictest severity before the API, so a
        duplicate axis here means the merge was skipped — and skipping it could downgrade an
        allergy to a preference."""
        with pytest.raises(ValidationError, match="duplicate dietary kinds"):
            self._req(
                dietary_needs=(
                    DietaryNeed(kind=DietKind.GLUTEN_FREE, severity=Severity.ALLERGY),
                    DietaryNeed(kind=DietKind.GLUTEN_FREE, severity=Severity.PREFERENCE),
                )
            )

    def test_allergies_and_preferences_partition(self) -> None:
        req = self._req(
            dietary_needs=(
                DietaryNeed(kind=DietKind.HALAL, severity=Severity.PREFERENCE),
                DietaryNeed(kind=DietKind.GLUTEN_FREE, severity=Severity.ALLERGY),
            ),
            styles=(DiningStyle.CELEBRATORY,),
        )
        assert [n.kind for n in req.allergies] == [DietKind.GLUTEN_FREE]
        assert [n.kind for n in req.preferences] == [DietKind.HALAL]

    def test_citywide_sentinel(self) -> None:
        assert self._req().is_citywide
        assert not self._req(neighborhoods=("Mission",)).is_citywide
