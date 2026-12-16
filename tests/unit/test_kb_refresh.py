"""Per-field staleness: the maintenance half of the freshness answer.

The query-time half lives in `retrieval.search` and is the half that protects a diner - stale
hours raise a gap and force a live check whether or not anyone ever runs a refresh. What is
tested here is the maintenance loop: does it find the right fields, and does it refuse to
spend a request on the wrong ones?

Two failure modes this file exists to prevent, both of which look like success:

* **A refresh that re-crawls everything.** It would work, cost 121 requests to other people's
  servers to discover that three pages changed, and make the per-field TTL table decorative.
* **A refresh that re-crawls nothing.** A boundary off by one, or treating an undated field as
  fresh, produces a tool that always reports "nothing to do" and is believed.

Every TTL assertion is therefore made from both sides of its threshold.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from dinewise.db.models import RestaurantRow
from dinewise.kb.refresh import (
    CRAWLABLE,
    FIELD_TTL_DAYS,
    FieldStaleness,
    plan_refresh,
)
from dinewise.retrieval.search import HOURS_TTL_DAYS

NOW = dt.datetime(2026, 12, 16, 12, 0, tzinfo=dt.UTC)


def _row(
    rid: str = "osm:node:1",
    *,
    hours_age_days: float | None = 1.0,
    menu_age_days: float | None = 1.0,
    website_age_days: float | None = 1.0,
    has_hours: bool = True,
    has_menu: bool = True,
    hours_undated: bool = False,
) -> RestaurantRow:
    """A real `RestaurantRow`, not a stub.

    The module reads `hours_fetched_at` for hours and the provenance blob for everything else,
    and that split is exactly the kind of detail a stub with two attributes would hide.
    """

    def _stamp(age: float | None) -> str | None:
        if age is None:
            return None
        return (NOW - dt.timedelta(days=age)).isoformat()

    provenance: dict[str, Any] = {}
    if has_menu and (stamp := _stamp(menu_age_days)):
        provenance["menu_text"] = {"value": "menu", "fetched_at": stamp, "source": "site"}
    if stamp := _stamp(website_age_days):
        provenance["website"] = {"value": "https://example.com", "fetched_at": stamp}
        provenance["phone"] = {"value": "+1 555 555 0100", "fetched_at": stamp}

    return RestaurantRow(
        id=rid,
        name=f"Example {rid}",
        lat=37.75,
        lon=-122.42,
        neighborhood="mission",
        website="https://example.com",
        phone="+1 555 555 0100",
        cuisines=["mexican"],
        style_tags=[],
        hours={"weekly": {}} if has_hours else None,
        hours_fetched_at=(
            None
            if (hours_undated or hours_age_days is None or not has_hours)
            else NOW - dt.timedelta(days=hours_age_days)
        ),
        menu_text="a menu" if has_menu else None,
        provenance=provenance,
    )


# ---------------------------------------------------------------------------
# The thresholds, from both sides
# ---------------------------------------------------------------------------


def test_fresh_hours_are_not_stale() -> None:
    plan = plan_refresh([_row(hours_age_days=HOURS_TTL_DAYS - 0.5)], now=NOW)
    assert plan.stale == ()


def test_hours_past_the_ttl_are_stale() -> None:
    plan = plan_refresh([_row(hours_age_days=HOURS_TTL_DAYS + 0.5)], now=NOW)
    assert [f.field for f in plan.stale] == ["hours"]


def test_hours_exactly_at_the_ttl_are_still_fresh() -> None:
    """Matches `retrieval.search`, which uses `>`. Two different boundaries for the same
    number would mean a field the query layer calls fresh and the refresh layer re-crawls."""
    assert plan_refresh([_row(hours_age_days=float(HOURS_TTL_DAYS))], now=NOW).stale == ()


def test_the_hours_ttl_is_read_from_the_retrieval_layer_not_restated() -> None:
    """One number, one home. A second copy would eventually disagree, and the copy a diner
    feels is the query-time one."""
    assert FIELD_TTL_DAYS["hours"] == HOURS_TTL_DAYS


def test_menu_text_has_a_longer_ttl_than_hours() -> None:
    """Menus turn over seasonally and only ever feed ranking; hours send people to a locked
    door. The TTLs differing is the point of having a table rather than one constant."""
    assert FIELD_TTL_DAYS["menu_text"] > FIELD_TTL_DAYS["hours"]
    fresh = plan_refresh([_row(hours_age_days=1, menu_age_days=20)], now=NOW)
    assert fresh.stale == ()
    stale = plan_refresh([_row(hours_age_days=1, menu_age_days=40)], now=NOW)
    assert [f.field for f in stale.stale] == ["menu_text"]


def test_contact_details_have_the_longest_ttl() -> None:
    plan = plan_refresh([_row(hours_age_days=1, menu_age_days=1, website_age_days=100)], now=NOW)
    assert sorted(f.field for f in plan.stale) == ["phone", "website"]


def test_coordinates_are_never_refreshed() -> None:
    """A building does not move. A TTL on coordinates would spend requests confirming a
    constant, which is the kind of thoroughness that reads as rigour and is waste."""
    assert "lat" not in FIELD_TTL_DAYS
    assert "lon" not in FIELD_TTL_DAYS


# ---------------------------------------------------------------------------
# Absent is not stale; undated is
# ---------------------------------------------------------------------------


def test_a_field_that_holds_nothing_is_not_reported_as_stale() -> None:
    """Absence is a fill-rate fact that `make kb-stats` already reports. Calling it staleness
    would turn a first-ever crawl into maintenance and inflate the work this tool claims."""
    plan = plan_refresh([_row(has_menu=False, has_hours=False)], now=NOW)
    assert {f.field for f in plan.findings} == {"website", "phone"}


def test_an_undated_field_counts_as_stale() -> None:
    """Same asymmetry as everywhere else in this system: when in doubt, treat the evidence as
    weaker than it looks. A field nobody can date is a field nobody can vouch for, and one
    page fetch is cheaper than being wrong about closing time."""
    plan = plan_refresh([_row(hours_undated=True)], now=NOW)
    assert [f.field for f in plan.stale] == ["hours"]
    assert plan.stale[0].age_days is None


def test_an_undated_field_is_counted_separately_in_the_report() -> None:
    text = plan_refresh([_row(hours_undated=True)], now=NOW).render()
    assert "no fetch timestamp" in text


def test_a_malformed_provenance_timestamp_is_treated_as_undated() -> None:
    """This runs over rows written by older builds of this code. A report that crashes on one
    bad row tells you less than one that calls that row stale."""
    row = _row(menu_age_days=1)
    row.provenance = {**row.provenance, "menu_text": {"value": "menu", "fetched_at": "not-a-date"}}
    plan = plan_refresh([row], now=NOW)
    assert any(f.field == "menu_text" and f.stale for f in plan.stale)


def test_a_naive_provenance_timestamp_is_read_as_utc_not_rejected() -> None:
    row = _row(menu_age_days=1)
    row.provenance = {
        **row.provenance,
        "menu_text": {"value": "menu", "fetched_at": (NOW - dt.timedelta(days=2)).isoformat()[:19]},
    }
    plan = plan_refresh([row], now=NOW)
    assert plan.stale == (), "two days old is well inside the 30-day menu TTL"


# ---------------------------------------------------------------------------
# What a crawl would actually visit
# ---------------------------------------------------------------------------


def test_one_visit_per_restaurant_not_per_stale_field() -> None:
    """Hours and menu text come off the same pages. Splitting them would double the requests
    made to one site to fix one site."""
    plan = plan_refresh([_row(hours_age_days=99, menu_age_days=99)], now=NOW)
    assert len(plan.stale) == 2
    assert plan.crawl_ids == ("osm:node:1",)


def test_a_stale_field_a_crawl_cannot_fix_is_reported_but_not_crawled() -> None:
    """`website` and `phone` come from OSM and are mandatory for every stored row, so a row
    that lost one is dropped by the build rather than patched here. Reporting that they have
    aged past 90 days is still worth doing - it is the signal to re-run the ingest."""
    plan = plan_refresh([_row(hours_age_days=1, menu_age_days=1, website_age_days=200)], now=NOW)
    assert plan.stale, "the contact fields are past their TTL"
    assert plan.crawl_ids == (), "but no site crawl would fix them"
    assert "not re-crawlable" in plan.render()


def test_only_crawlable_fields_drive_the_visit_list() -> None:
    assert set(CRAWLABLE) == {"hours", "menu_text"}
    assert CRAWLABLE.issubset(FIELD_TTL_DAYS), "every crawlable field must carry a TTL"


def test_a_fresh_corpus_says_so_plainly() -> None:
    plan = plan_refresh([_row() for _ in range(5)], now=NOW)
    assert plan.crawl_ids == ()
    assert "nothing to re-crawl" in plan.render()


def test_the_report_counts_by_field_and_names_the_oldest() -> None:
    rows = [
        _row("osm:node:1", hours_age_days=60),
        _row("osm:node:2", hours_age_days=9),
        _row("osm:node:3", menu_age_days=45),
    ]
    plan = plan_refresh(rows, now=NOW)
    assert plan.by_field() == {"hours": 2, "menu_text": 1}
    text = plan.render()
    assert "60.0d" in text
    assert "restaurants a crawl would visit: 3" in text


def test_rows_examined_counts_rows_not_findings() -> None:
    """The denominator a reader uses to judge the numerator. Four fields per row would make
    a clean corpus of 121 read as 484 of something."""
    plan = plan_refresh([_row(f"osm:node:{i}") for i in range(3)], now=NOW)
    assert plan.rows_examined == 3
    assert len(plan.findings) > 3


# ---------------------------------------------------------------------------
# The staleness verdict itself
# ---------------------------------------------------------------------------


def test_a_finding_knows_whether_it_is_stale() -> None:
    fresh = FieldStaleness(
        restaurant_id="a", name="n", website="w", field="hours", age_days=1.0, ttl_days=7
    )
    stale = FieldStaleness(
        restaurant_id="a", name="n", website="w", field="hours", age_days=8.0, ttl_days=7
    )
    undated = FieldStaleness(
        restaurant_id="a", name="n", website="w", field="hours", age_days=None, ttl_days=7
    )
    assert not fresh.stale
    assert stale.stale
    assert undated.stale
