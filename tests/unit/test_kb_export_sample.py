"""Tests for the committed KB sample export.

`data/kb_sample.json` is published, so a licence mistake here is a published licence mistake.
The central test is the loud one: a value whose terms forbid redistribution must make the
export *fail*, not disappear from the output. Filtering it silently would produce a clean file
and leave the real defect — a never-persist value that got persisted — sitting in the database
with nothing left to detect it.

No database: the licence check runs over detached `RestaurantRow` objects, so the refusal is
provable without PostgreSQL standing between the test and the assertion.
"""

from __future__ import annotations

import datetime as dt
import json
import pathlib
from typing import Any

import pytest

from dinewise.db.models import DietaryRow, RestaurantRow
from dinewise.kb.export_sample import (
    MENU_TEXT_SAMPLE_CHARS,
    PROVENANCED_FIELDS,
    KbSample,
    NonRedistributableValueError,
    build_sample,
    select_rows,
    write_sample,
)
from dinewise.schemas import DietKind, EvidenceLevel, Provenanced, Restaurant, SourceKind
from tests.unit.agent_harness import row

NOW = dt.datetime(2026, 12, 15, 9, 0, tzinfo=dt.UTC)
OSM_URL = "https://www.openstreetmap.org/node/1"
SITE_URL = "https://example.invalid/allergens"


def _prov(
    value: Any, source: SourceKind = SourceKind.OSM, url: str | None = OSM_URL, **extra: Any
) -> dict[str, Any]:
    """A serialised `Provenanced`, in the exact shape `kb.build` writes into the JSONB blob."""
    return Provenanced[Any](
        value=value, source=source, source_url=url, fetched_at=NOW, **extra
    ).model_dump(mode="json")


def _row(rid: str = "osm:node:1", **overrides: Any) -> RestaurantRow:
    overrides.setdefault("built_at", NOW)
    overrides.setdefault(
        "provenance",
        {"website": _prov("https://example.invalid/r1"), "phone": _prov("+14155550123")},
    )
    return row(rid, **overrides)


def _sample(rows: list[RestaurantRow], **kwargs: Any) -> KbSample:
    kwargs.setdefault("limit", None)
    return build_sample(rows, snapshot_at=NOW, generated_at=NOW, **kwargs)


# ---------------------------------------------------------------------------
# The licence boundary
# ---------------------------------------------------------------------------


class TestNonRedistributableValuesFailLoudly:
    def test_a_places_sourced_field_raises_rather_than_being_stripped(self) -> None:
        """Places values are never persisted, so finding one is an upstream bug. An export
        that filtered it would write a clean-looking file and leave the bug in the database
        with nothing left to detect it."""
        rows = [_row(provenance={"rating": _prov(4.4, SourceKind.PLACES, url=None)})]
        with pytest.raises(NonRedistributableValueError, match="rating"):
            _sample(rows)

    def test_the_error_names_the_restaurant_and_the_source(self) -> None:
        """The export is the last line of defence, so its failure has to be actionable:
        whoever reads it needs to know which ingest path to go and fix."""
        rows = [
            _row(
                "osm:way:99",
                provenance={"phone": _prov("+14155550199", SourceKind.PLACES, url=None)},
            )
        ]
        with pytest.raises(NonRedistributableValueError) as exc:
            _sample(rows)
        assert "osm:way:99" in str(exc.value)
        assert "places" in str(exc.value)

    def test_non_redistributable_dietary_evidence_also_raises(self) -> None:
        """Dietary evidence is the most quotable material in the KB and the most likely to be
        copied out of the sample. A licence check that covered only the scalar fields would
        miss the values most likely to be republished."""
        dietary = DietaryRow(
            restaurant_id="osm:node:1",
            kind=DietKind.GLUTEN_FREE.value,
            level=EvidenceLevel.LIKELY.value,
            evidence=[_prov("rated gluten-free", SourceKind.PLACES, url=None)],
        )
        with pytest.raises(NonRedistributableValueError, match="dietary"):
            _sample([_row(dietary=(dietary,))])

    def test_a_web_search_sourced_value_also_raises(self) -> None:
        """Not a Places-only rule. Anything outside `REDISTRIBUTABLE_SOURCES` is refused,
        so the boundary cannot be widened by adding a new source that nobody wired in here."""
        rows = [_row(provenance={"menu_text": _prov("pasta", SourceKind.WEB_SEARCH, url=SITE_URL)})]
        with pytest.raises(NonRedistributableValueError):
            _sample(rows)

    def test_osm_site_and_derived_values_are_exported(self) -> None:
        rows = [
            _row(
                provenance={
                    "website": _prov("https://example.invalid/r1"),
                    "menu_text": _prov("Gluten-free pasta", SourceKind.SITE, url=SITE_URL),
                    "price_band": _prov(2, SourceKind.DERIVED, url=None),
                }
            )
        ]
        exported = _sample(rows).restaurants[0]
        assert set(exported.fields) == {"website", "menu_text", "price_band"}

    def test_a_provenance_blob_that_does_not_match_the_schema_fails(self) -> None:
        """`Provenanced` forbids extra keys, so a drifted storage shape becomes a loud failure
        here instead of a malformed deliverable nobody validates again."""
        rows = [_row(provenance={"website": {**_prov("https://example.invalid/r1"), "x": 1}})]
        with pytest.raises(ValueError, match="does not match"):
            _sample(rows)


# ---------------------------------------------------------------------------
# Provenance completeness
# ---------------------------------------------------------------------------


class TestProvenanceIsExportedPerField:
    def test_every_provenanced_field_on_the_domain_model_is_exported(self) -> None:
        """A field the schema provenances but the exporter does not know about would be
        published without its provenance — a value a reviewer cannot check, which is the one
        thing this file exists to avoid."""
        provenanced = {
            name
            for name, field in Restaurant.model_fields.items()
            if "Provenanced" in str(field.annotation)
        }
        assert set(PROVENANCED_FIELDS) == provenanced

    def test_an_unknown_provenance_key_is_exported_rather_than_dropped(self) -> None:
        """Dropping it would make provenance quietly incomplete the moment the build starts
        provenancing something new."""
        rows = [_row(provenance={"future_field": _prov("x")})]
        assert "future_field" in _sample(rows).restaurants[0].fields

    def test_the_value_keeps_its_url_and_fetch_time(self) -> None:
        """Provenance without a resolvable URL and a timestamp is a claim of provenance, not
        provenance. Those two fields are the whole verifiability story."""
        rows = [_row(provenance={"website": _prov("https://example.invalid/r1")})]
        field = _sample(rows).restaurants[0].fields["website"]
        assert field.source_url == OSM_URL
        assert field.fetched_at == NOW

    def test_identity_fields_carry_the_osm_permalink(self) -> None:
        """Name, coordinates and cuisines are not individually provenanced, so without the
        element permalink they would be the only unverifiable values in the document."""
        rows = [_row(osm_type="node", osm_id=1)]
        assert _sample(rows).restaurants[0].osm_url == OSM_URL


# ---------------------------------------------------------------------------
# Sampling
# ---------------------------------------------------------------------------


class TestSelection:
    def test_the_limit_spreads_across_neighborhoods(self) -> None:
        """A sample taken off the top of an id-ordered table comes from whichever
        neighborhoods sort first, and a reviewer reads a sample as the coverage story."""
        rows = [
            _row("osm:node:1", neighborhood="bayview"),
            _row("osm:node:2", neighborhood="bayview"),
            _row("osm:node:3", neighborhood="bayview"),
            _row("osm:node:4", neighborhood="mission"),
        ]
        picked = {r.neighborhood for r in select_rows(rows, 2)}
        assert picked == {"bayview", "mission"}

    def test_selection_is_deterministic(self) -> None:
        """The file is committed. A selection that wanders between runs churns the diff and
        makes a real data change impossible to spot."""
        rows = [
            _row(f"osm:node:{i}", neighborhood="bayview" if i % 2 else "mission") for i in range(6)
        ]
        assert [r.id for r in select_rows(rows, 3)] == [r.id for r in select_rows(rows, 3)]

    def test_a_limit_of_zero_exports_everything(self) -> None:
        """`--limit 0` is the documented full export; treating it as "export nothing" would
        silently publish an empty deliverable."""
        rows = [_row("osm:node:1"), _row("osm:node:2")]
        sample = build_sample(rows, snapshot_at=NOW, generated_at=NOW, limit=0)
        assert sample.exported == 2
        assert sample.limit is None

    def test_the_full_row_count_is_reported_beside_the_exported_count(self) -> None:
        """Without `total_in_kb` a 25-row sample reads as a 25-row knowledge base."""
        rows = [_row(f"osm:node:{i}") for i in range(5)]
        sample = build_sample(rows, snapshot_at=NOW, generated_at=NOW, limit=2)
        assert (sample.exported, sample.total_in_kb) == (2, 5)


# ---------------------------------------------------------------------------
# The document
# ---------------------------------------------------------------------------


class TestDocument:
    def test_it_carries_the_odbl_attribution(self) -> None:
        """ODbL requires attribution, and a JSON file gets copied around on its own — an
        attribution that lives in a sibling README is one that gets separated from the data."""
        licence = _sample([_row()]).license
        assert "OpenStreetMap contributors" in licence.attribution
        assert "ODbL" in licence.attribution

    def test_it_states_that_places_data_is_excluded(self) -> None:
        """The document should answer "what did you leave out, and why" without a reader
        having to find the source file that enforces it."""
        assert any("places" in note for note in _sample([_row()]).license.excluded_sources)

    def test_a_long_menu_snapshot_is_capped_and_says_so(self) -> None:
        """First-party pages are redistributable as a short quoted snippet; a full menu dump
        is not. Capping silently would publish a changed value as if it were the stored one."""
        long_text = "Gluten-free pasta. " * 200
        rows = [_row(provenance={"menu_text": _prov(long_text, SourceKind.SITE, url=SITE_URL)})]
        exported = _sample(rows).restaurants[0]
        assert exported.menu_text_truncated is True
        assert exported.menu_text_chars == len(long_text)
        assert len(str(exported.fields["menu_text"].value)) == MENU_TEXT_SAMPLE_CHARS

    def test_a_short_menu_snapshot_is_not_marked_truncated(self) -> None:
        rows = [_row(provenance={"menu_text": _prov("Tacos", SourceKind.SITE, url=SITE_URL)})]
        assert _sample(rows).restaurants[0].menu_text_truncated is False

    def test_the_embedding_is_reported_as_present_but_not_exported(self) -> None:
        """384 floats per row would dominate the file and prove nothing; whether the row is
        semantically retrievable at all is the fact a reader wants."""
        exported = _sample([_row(embedding=[0.1] * 384)]).restaurants[0]
        assert exported.has_embedding is True
        assert "embedding" not in exported.model_dump()

    def test_a_naive_timestamp_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="timezone-aware"):
            build_sample([], snapshot_at=dt.datetime(2026, 1, 1), generated_at=NOW)


def test_the_written_file_is_valid_json_and_revalidates(tmp_path: pathlib.Path) -> None:
    """A committed artifact that cannot be parsed back is a committed artifact nobody can
    check. Re-validating through the model also proves the provenance survived the round
    trip rather than being flattened into bare values."""
    target = tmp_path / "kb_sample.json"
    write_sample(
        _sample([_row(provenance={"website": _prov("https://example.invalid/r1")})]), target
    )
    reloaded = KbSample.model_validate(json.loads(target.read_text(encoding="utf-8")))
    assert reloaded.restaurants[0].fields["website"].source is SourceKind.OSM
