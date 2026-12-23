"""Merging crawls into stored events: identity, change tracking, disappearance."""

import datetime as dt
from zoneinfo import ZoneInfo

from show_aggregator.models import RawEvent, normalize_title
from show_aggregator.store import VenueState, in_doubt, load_state, merge, save_state, similarity, state_path, web_link

from conftest import NOW, make_spec, venue

NY = ZoneInfo("America/New_York")
DAY = dt.timedelta(days=1)


def raw(title, day=dt.date(2027, 1, 9), hour=20, **extra):
    start = dt.datetime(day.year, day.month, day.day, hour, 0, tzinfo=NY) if hour is not None else None
    return RawEvent(title=title, day=day, start=start, **extra)


def setup(**defaults):
    spec = make_spec(venue(type="html"), defaults=defaults) if defaults else make_spec(venue(type="html"))
    return spec, spec.venues[0], VenueState(venue_id="club")


def test_new_events_get_stable_uids_and_utc_times():
    spec, club, state = setup()
    stats = merge(state, [raw("The Band", source_id="42"), raw("Other Act", hour=22)], club, spec, NOW)
    assert (stats.added, stats.seen) == (2, 2)
    by_title = {e.title: e for e in state.events.values()}
    band = by_title["The Band"]
    assert band.uid == "club-s-42@show-aggregator"
    assert by_title["Other Act"].uid.startswith("club-h-")
    assert band.start == dt.datetime(2027, 1, 10, 1, 0, tzinfo=dt.timezone.utc)
    assert band.end - band.start == dt.timedelta(minutes=120)  # default duration
    assert band.sequence == 0


def test_an_unchanged_recrawl_changes_nothing():
    spec, club, state = setup()
    merge(state, [raw("The Band")], club, spec, NOW)
    before = state.model_dump_json()
    stats = merge(state, [raw("The Band")], club, spec, NOW + DAY)
    assert (stats.added, stats.updated, stats.unchanged) == (0, 0, 1)
    event = next(iter(state.events.values()))
    assert event.sequence == 0 and event.last_modified == NOW and event.last_seen == NOW + DAY
    assert state.model_dump_json().replace((NOW + DAY).isoformat().replace("+00:00", "Z"), NOW.isoformat().replace("+00:00", "Z")) == before


def test_a_changed_time_keeps_the_uid_and_bumps_the_sequence():
    spec, club, state = setup()
    merge(state, [raw("The Band", url="https://club.example/shows/band")], club, spec, NOW)
    uid = next(iter(state.events))
    stats = merge(state, [raw("The Band", hour=21, url="https://club.example/shows/band")], club, spec, NOW + DAY)
    assert stats.updated == 1 and list(state.events) == [uid]
    event = state.events[uid]
    assert event.sequence == 1 and event.last_modified == NOW + DAY
    assert event.start.astimezone(NY).hour == 21


def test_identity_survives_a_retitle_with_added_support_act():
    spec, club, state = setup()
    merge(state, [raw("The Midnight Ramblers")], club, spec, NOW)
    uid = next(iter(state.events))
    merge(state, [raw("The Midnight Ramblers with Special Guests")], club, spec, NOW + DAY)
    assert list(state.events) == [uid]
    assert state.events[uid].title == "The Midnight Ramblers with Special Guests"


def test_identity_survives_a_reschedule_when_the_event_link_is_unique():
    spec, club, state = setup()
    merge(state, [raw("The Band", url="https://club.example/shows/band-123"), raw("Another", url="https://club.example/shows/another")], club, spec, NOW)
    uid = next(u for u, e in state.events.items() if e.title == "The Band")
    moved = dt.date(2027, 2, 20)
    merge(state, [raw("The Band (new date)", day=moved, url="https://club.example/shows/band-123"), raw("Another", url="https://club.example/shows/another")], club, spec, NOW + DAY)
    assert state.events[uid].day == moved and len(state.events) == 2


def test_a_shared_link_does_not_merge_different_shows():
    spec, club, state = setup()
    shared = "https://club.example/calendar"
    merge(state, [raw("Early Show", hour=18, url=shared), raw("Late Show", hour=22, url=shared)], club, spec, NOW)
    merge(state, [raw("Early Show", hour=18, url=shared), raw("Late Show", hour=22, url=shared), raw("Brand New", day=dt.date(2027, 1, 12), url=shared)], club, spec, NOW + DAY)
    assert sorted(e.title for e in state.events.values()) == ["Brand New", "Early Show", "Late Show"]


def test_two_sets_on_one_night_stay_separate():
    spec, club, state = setup()
    merge(state, [raw("Trio", hour=19), raw("Trio", hour=21)], club, spec, NOW)
    assert len(state.events) == 2
    stats = merge(state, [raw("Trio", hour=19), raw("Trio", hour=21)], club, spec, NOW + DAY)
    assert (stats.unchanged, stats.added) == (2, 0)


def test_duplicate_source_ids_do_not_collide():
    spec, club, state = setup()
    merge(state, [raw("Show A", source_id="7"), raw("Show B", day=dt.date(2027, 1, 10), source_id="7")], club, spec, NOW)
    assert len(state.events) == 2 and len({e.uid for e in state.events.values()}) == 2


def test_filters_drop_events_and_remove_ones_already_stored():
    spec, club, state = setup()
    merge(state, [raw("The Band"), raw("Karaoke Night", day=dt.date(2027, 1, 10))], club, spec, NOW)
    assert len(state.events) == 2
    strict = make_spec(venue(type="html", filters={"exclude_title": ["karaoke"], "exclude_category": ["^trivia$"]}))
    stats = merge(state, [raw("The Band"), raw("Karaoke Night", day=dt.date(2027, 1, 10)), raw("Quiz", day=dt.date(2027, 1, 11), categories=["Trivia"])], strict.venues[0], strict, NOW + DAY)
    assert [e.title for e in state.events.values()] == ["The Band"]
    assert (stats.filtered, stats.removed) == (2, 1)


def test_include_filters_keep_only_matches():
    spec = make_spec(venue(type="html", filters={"include_category": ["music"]}))
    state = VenueState(venue_id="club")
    merge(state, [raw("Gig", categories=["Live Music"]), raw("Class", day=dt.date(2027, 1, 10), categories=["Yoga"])], spec.venues[0], spec, NOW)
    assert [e.title for e in state.events.values()] == ["Gig"]


def test_a_show_that_vanishes_is_flagged_after_two_crawls_then_dropped():
    spec, club, state = setup()
    listing = [raw("Stays"), raw("Vanishes", day=dt.date(2027, 1, 5)), raw("Later", day=dt.date(2027, 2, 1))]
    merge(state, listing, club, spec, NOW)
    remaining = [listing[0], listing[2]]
    first = merge(state, remaining, club, spec, NOW + DAY)
    gone = next(e for e in state.events.values() if e.title == "Vanishes")
    assert first.unlisted == 0 and gone.listed and gone.missing_count == 1
    second = merge(state, remaining, club, spec, NOW + 2 * DAY)
    assert second.unlisted == 1 and not gone.listed and gone.sequence == 1
    assert gone.unlisted_since == (NOW + 2 * DAY).astimezone(NY).date()
    # It stays in the store (rendered as cancelled) for the notice period, then goes.
    merge(state, remaining, club, spec, NOW + 5 * DAY)
    assert "Vanishes" in {e.title for e in state.events.values()}
    merge(state, remaining, club, spec, NOW + 11 * DAY)
    assert "Vanishes" not in {e.title for e in state.events.values()}


def test_a_flagged_show_that_returns_is_relisted():
    spec, club, state = setup()
    listing = [raw("Stays"), raw("Flickers", day=dt.date(2027, 1, 5))]
    merge(state, listing, club, spec, NOW)
    merge(state, listing[:1] + [raw("Filler", day=dt.date(2027, 1, 20))], club, spec, NOW + DAY)
    merge(state, listing[:1] + [raw("Filler", day=dt.date(2027, 1, 20))], club, spec, NOW + 2 * DAY)
    flickers = next(e for e in state.events.values() if e.title == "Flickers")
    assert not flickers.listed
    stats = merge(state, listing + [raw("Filler", day=dt.date(2027, 1, 20))], club, spec, NOW + 3 * DAY)
    assert stats.relisted == 1 and flickers.listed and flickers.unlisted_since is None and flickers.sequence == 2


def test_shows_beyond_what_the_page_covers_are_not_flagged():
    spec, club, state = setup()
    near, far = raw("Near", day=dt.date(2027, 1, 5)), raw("Far", day=dt.date(2027, 3, 1))
    merge(state, [near, far], club, spec, NOW)
    for step in (1, 2, 3):  # a listing that now only shows the next few weeks
        merge(state, [near], club, spec, NOW + step * DAY)
    far_event = next(e for e in state.events.values() if e.title == "Far")
    assert far_event.listed and far_event.missing_count == 0


def test_an_empty_crawl_is_treated_as_broken_not_as_mass_cancellation():
    spec, club, state = setup()
    merge(state, [raw(f"Show {i}", day=dt.date(2027, 1, 2 + i)) for i in range(8)], club, spec, NOW)
    for step in (1, 2):
        stats = merge(state, [], club, spec, NOW + step * DAY)
        assert stats.suspicious and "no events" in stats.suspicious and not stats.applied
    assert all(e.listed and e.missing_count == 0 for e in state.events.values()) and len(state.events) == 8
    assert state.suspect_runs == 2


def test_losing_most_known_shows_at_once_is_treated_as_broken():
    spec, club, state = setup()
    shows = [raw(f"Show {i}", day=dt.date(2027, 1, 2 + i)) for i in range(8)]
    merge(state, shows, club, spec, NOW)
    stats = merge(state, [shows[0], shows[7]], club, spec, NOW + DAY)
    assert stats.suspicious and "6 of 7" in stats.suspicious  # the last listed day is not vouched for
    assert all(e.missing_count == 0 for e in state.events.values())


def test_past_events_are_never_flagged_and_old_ones_are_pruned():
    spec, club, state = setup()
    yesterday = dt.date(2026, 12, 21)
    merge(state, [raw("Last Night", day=yesterday), raw("Upcoming")], club, spec, NOW)
    for step in (1, 2, 3):
        merge(state, [raw("Upcoming")], club, spec, NOW + step * DAY)
    past = next(e for e in state.events.values() if e.title == "Last Night")
    assert past.listed
    merge(state, [raw("Upcoming", day=dt.date(2027, 3, 1))], club, spec, NOW + 60 * DAY)
    assert "Last Night" not in {e.title for e in state.events.values()}


def test_status_is_read_from_the_title_when_the_source_gives_none():
    spec, club, state = setup()
    merge(state, [raw("CANCELLED - The Band"), raw("Other (SOLD OUT)", day=dt.date(2027, 1, 10)), raw("Third - Postponed", day=dt.date(2027, 1, 11))], club, spec, NOW)
    assert {e.title: e.status for e in state.events.values()} == {"CANCELLED - The Band": "cancelled", "Other (SOLD OUT)": "sold_out", "Third - Postponed": "postponed"}


def test_doors_after_the_show_start_are_discarded():
    spec, club, state = setup()
    start = dt.datetime(2027, 1, 9, 20, 0, tzinfo=NY)
    merge(state, [RawEvent(title="A", day=start.date(), start=start, doors=start - dt.timedelta(hours=1)), RawEvent(title="B", day=start.date(), start=start, doors=start + dt.timedelta(hours=1))], club, spec, NOW)
    doors = {e.title: e.doors for e in state.events.values()}
    assert doors["A"] is not None and doors["B"] is None


def test_state_round_trips_and_a_corrupt_file_is_set_aside(tmp_path):
    spec, club, state = setup()
    merge(state, [raw("The Band")], club, spec, NOW)
    save_state(tmp_path, state)
    assert load_state(tmp_path, "club").model_dump() == state.model_dump()
    state_path(tmp_path, "club").write_text("{ not json", encoding="utf-8")
    fresh = load_state(tmp_path, "club")
    assert fresh.events == {} and state_path(tmp_path, "club").with_suffix(".corrupt.json").exists()


def test_similarity():
    assert similarity("The Band", "the band!") == 1.0
    assert similarity("The Midnight Ramblers", "The Midnight Ramblers with Guests") >= 0.86
    assert similarity("Jazz Night", "Comedy Night") < 0.86
    assert similarity("", "x") == 0.0


# -- reads that look broken ------------------------------------------------

def eight_shows():
    return [raw(f"Show {i}", day=dt.date(2027, 1, 2 + i)) for i in range(8)]


def test_a_listing_that_stays_empty_is_eventually_believed():
    spec, club, state = setup()
    merge(state, eight_shows(), club, spec, NOW)
    for step in (1, 2):
        merge(state, [], club, spec, NOW + step * DAY)
    third = merge(state, [], club, spec, NOW + 3 * DAY)  # the same picture three runs running: taken as real
    assert third.applied and third.suspicious is None and "accepted" in third.note
    assert all(e.listed and e.missing_count == 1 for e in state.events.values())
    fourth = merge(state, [], club, spec, NOW + 4 * DAY)
    assert fourth.unlisted == 8 and fourth.suspicious is None and state.suspect_runs == 0


def test_a_good_read_clears_the_suspicion():
    spec, club, state = setup()
    merge(state, eight_shows(), club, spec, NOW)
    merge(state, [], club, spec, NOW + DAY)
    assert state.suspect_runs == 1
    stats = merge(state, eight_shows(), club, spec, NOW + 2 * DAY)
    assert stats.unchanged == 8 and state.suspect_runs == 0
    assert merge(state, [], club, spec, NOW + 3 * DAY).suspicious  # and the count starts again from one


def test_a_read_that_loses_most_shows_is_set_aside_whole():
    spec, club, state = setup()
    shows = eight_shows()
    merge(state, shows, club, spec, NOW)
    before = state.model_dump_json(exclude={"suspect_runs"})
    stats = merge(state, [shows[0], raw("Brand New", day=dt.date(2027, 1, 20))], club, spec, NOW + DAY)
    assert stats.suspicious and "7 of 8" in stats.suspicious and not stats.applied and stats.added == 0
    assert state.model_dump_json(exclude={"suspect_runs"}) == before  # nothing from a doubtful read is stored


def test_a_partial_read_adds_and_updates_but_counts_nothing_as_missing():
    spec, club, state = setup()
    a, b = raw("A", day=dt.date(2027, 1, 9)), raw("B", day=dt.date(2027, 1, 10))
    merge(state, [a, b], club, spec, NOW)
    for step in (1, 2, 3):
        stats = merge(state, [b, raw("C", day=dt.date(2027, 1, 11))], club, spec, NOW + step * DAY, complete=False)
        assert stats.suspicious is None
    assert {e.title for e in state.events.values()} == {"A", "B", "C"}
    assert all(e.listed and e.missing_count == 0 for e in state.events.values())


def test_a_source_that_covers_the_whole_window_can_report_its_last_show_gone():
    spec, club, state = setup()
    near, far = raw("Near", day=dt.date(2027, 1, 5)), raw("Far", day=dt.date(2027, 3, 20))
    merge(state, [near, far], club, spec, NOW)
    for step in (1, 2):
        merge(state, [near], club, spec, NOW + step * DAY, covered_until=dt.date(2027, 6, 1))
    far_event = next(e for e in state.events.values() if e.title == "Far")
    assert not far_event.listed


# -- identity when the source's ids move ---------------------------------------

def test_a_changed_source_id_does_not_duplicate_the_event():
    spec, club, state = setup()
    other_day = dt.date(2027, 1, 12)
    merge(state, [raw("The Band", source_id="old-1"), raw("Other Act", day=other_day, source_id="old-2")], club, spec, NOW)
    uids = set(state.events)
    # The site was rebuilt (or the venue moved to another source type): same shows, new ids.
    stats = merge(state, [raw("The Band", source_id="new-9"), raw("Other Act", day=other_day, source_id="new-8")], club, spec, NOW + DAY)
    assert (stats.added, stats.unchanged) == (0, 2) and set(state.events) == uids
    assert {e.source_id for e in state.events.values()} == {"new-9", "new-8"}
    assert all(e.listed and e.missing_count == 0 for e in state.events.values())
    # From then on the new id is what identifies the event, through a rename and a new time.
    stats = merge(state, [raw("The Band: Early Show", hour=18, source_id="new-9"), raw("Other Act", day=other_day, source_id="new-8")], club, spec, NOW + 2 * DAY)
    assert (stats.added, stats.updated) == (0, 1) and set(state.events) == uids


def test_an_id_match_is_never_lost_to_a_weaker_match():
    spec, club, state = setup()
    merge(state, [raw("Residency Night", source_id="a"), raw("Residency Night", hour=22, source_id="b")], club, spec, NOW)
    by_id = {e.source_id: e.uid for e in state.events.values()}
    # Next read: a listing without an id that looks like the early show comes first.
    stats = merge(state, [raw("Residency Night"), raw("Residency Night", hour=22, source_id="b"), raw("Residency Night", hour=23, source_id="a")], club, spec, NOW + DAY)
    assert stats.added == 1
    assert {e.source_id: e.uid for e in state.events.values() if e.source_id} == by_id


def test_listings_that_share_a_source_id_keep_separate_stable_identities():
    spec, club, state = setup()
    nights = [raw("Residency", day=dt.date(2027, 1, 9), source_id="run-5"), raw("Residency", day=dt.date(2027, 1, 10), source_id="run-5")]
    merge(state, nights, club, spec, NOW)
    uids = {e.day: e.uid for e in state.events.values()}
    assert len(set(uids.values())) == 2
    merge(state, list(reversed(nights)), club, spec, NOW + DAY)  # order on the page does not matter
    assert {e.day: e.uid for e in state.events.values()} == uids
    merge(state, [nights[1]], club, spec, NOW + 2 * DAY)  # one night drops off, so the id is no longer shared
    merge(state, nights, club, spec, NOW + 3 * DAY)  # and comes back
    assert {e.day: e.uid for e in state.events.values()} == uids
    assert all(e.listed and e.missing_count == 0 for e in state.events.values())


# -- status, titles and placeholder dates ---------------------------------------

def test_a_stated_status_beats_words_in_the_title():
    spec, club, state = setup()
    days = iter(dt.date(2027, 1, d) for d in range(9, 20))
    merge(
        state,
        [
            raw("SOLD OUT: Told By The Source", day=next(days), status="scheduled"),
            raw("Sold Out Crowd Tour", day=next(days)),
            raw("The Postponed", day=next(days)),
            raw("The Cancelled Flights", day=next(days)),
            raw("CANCELLED: Quiet Night", day=next(days)),
            raw("Big Show - SOLD OUT", day=next(days)),
            raw("Late Show (sold out)", day=next(days)),
            raw("[POSTPONED] Spring Gala", day=next(days)),
        ],
        club,
        spec,
        NOW,
    )
    status = {e.title: e.status for e in state.events.values()}
    assert status["SOLD OUT: Told By The Source"] == "scheduled"  # the source said so itself
    assert status["Sold Out Crowd Tour"] == status["The Postponed"] == status["The Cancelled Flights"] == "scheduled"
    assert status["CANCELLED: Quiet Night"] == "cancelled" and status["[POSTPONED] Spring Gala"] == "postponed"
    assert status["Big Show - SOLD OUT"] == status["Late Show (sold out)"] == "sold_out"


def test_titles_in_other_scripts_are_told_apart():
    assert normalize_title("Motörhead!") == "motorhead" and normalize_title("東京事変") != normalize_title("坂本龍一") != ""
    spec, club, state = setup()
    stats = merge(state, [raw("東京事変"), raw("坂本龍一"), raw("Ελληνική βραδιά")], club, spec, NOW)
    assert stats.added == 3 and len({e.key for e in state.events.values()}) == 3


def test_placeholder_dates_are_capped_or_dropped():
    spec, club, state = setup()
    forever = dt.date(9999, 12, 31)
    merge(state, [raw("Residency", hour=None, all_day=True, end_day=forever), raw("To Be Announced", day=forever, hour=None, all_day=True)], club, spec, NOW)
    assert [(e.title, e.end_day) for e in state.events.values()] == [("Residency", None)]


# -- second review round ---------------------------------------------------------

def test_a_replayed_answer_can_note_a_miss_but_never_confirm_it():
    spec, club, state = setup()
    a, b = raw("A", day=dt.date(2027, 1, 9)), raw("B", day=dt.date(2027, 1, 10))
    merge(state, [a, b], club, spec, NOW)
    merge(state, [b], club, spec, NOW + DAY, fresh=False)  # a cached model answer that lacks A
    missed = next(e for e in state.events.values() if e.title == "A")
    assert missed.listed and missed.missing_count == 1
    for step in (2, 3, 4):
        stats = merge(state, [b], club, spec, NOW + step * DAY, fresh=False)  # the same answer again proves nothing new
        assert stats.unlisted == 0 and missed.listed and missed.missing_count == 1
    assert merge(state, [b], club, spec, NOW + 5 * DAY).unlisted == 1  # a real second read does


def test_a_replayed_answer_does_not_get_a_doubtful_listing_accepted():
    spec, club, state = setup()
    merge(state, eight_shows(), club, spec, NOW)
    for step in range(1, 8):
        stats = merge(state, [], club, spec, NOW + step * DAY, fresh=False)
        assert stats.suspicious and not stats.applied
    assert state.suspect_runs == 0 and all(e.listed and e.missing_count == 0 for e in state.events.values())


def test_only_upcoming_shows_stay_in_doubt():
    spec, club, state = setup()
    soon, later = raw("Soon", day=dt.date(2026, 12, 23)), raw("Later", day=dt.date(2027, 1, 10))
    merge(state, [soon, later, raw("Last", day=dt.date(2027, 1, 20))], club, spec, NOW)
    merge(state, [raw("Last", day=dt.date(2027, 1, 20))], club, spec, NOW + DAY / 2)
    today = lambda now: now.astimezone(NY).date()  # noqa: E731
    assert len(in_doubt(state, NOW + DAY / 2, today(NOW + DAY / 2))) == 2
    after = NOW + 3 * DAY  # "Soon" has taken place by now: it can no longer be settled either way
    assert [state.events[uid].title for uid in in_doubt(state, after, today(after))] == ["Later"]
    merge(state, [later, raw("Last", day=dt.date(2027, 1, 20))], club, spec, after)
    assert next(e for e in state.events.values() if e.title == "Soon").missing_count == 0


def test_a_stale_id_does_not_take_a_listing_from_the_record_it_plainly_belongs_to():
    spec, club, state = setup()
    # "run-5" was once the id of the Jan 9 night alone. The Jan 10 night was stored before the site gave ids.
    merge(state, [raw("Residency", day=dt.date(2027, 1, 9), source_id="run-5"), raw("Residency", day=dt.date(2027, 1, 10))], club, spec, NOW)
    uids = {e.day: e.uid for e in state.events.values()}
    # Now only the Jan 10 night is listed, and the site has put that id on it.
    stats = merge(state, [raw("Residency", day=dt.date(2027, 1, 10), source_id="run-5")], club, spec, NOW + DAY)
    by_day = {e.day: e for e in state.events.values()}
    assert {day: e.uid for day, e in by_day.items()} == uids and stats.updated == 0 and stats.added == 0
    assert by_day[dt.date(2027, 1, 10)].missing_count == 0  # matched as the same night, not left to be reported gone
    assert by_day[dt.date(2027, 1, 9)].day == dt.date(2027, 1, 9)  # and the other night was not moved onto it


def test_a_rescheduled_show_still_follows_its_id_to_the_new_day():
    spec, club, state = setup()
    merge(state, [raw("The Band", source_id="42")], club, spec, NOW)
    uid = next(iter(state.events))
    stats = merge(state, [raw("The Band (new date)", day=dt.date(2027, 2, 6), source_id="42")], club, spec, NOW + DAY)
    assert stats.updated == 1 and list(state.events) == [uid] and state.events[uid].day == dt.date(2027, 2, 6)


def test_listings_sharing_an_id_day_and_time_are_told_apart_by_title_not_position():
    spec, club, state = setup()
    trio = raw("Trio", hour=None, all_day=True, source_id="page")
    open_mic = raw("Open Mic", hour=None, all_day=True, source_id="page")
    merge(state, [trio, open_mic], club, spec, NOW)
    uids = {e.title: e.uid for e in state.events.values()}
    assert len(set(uids.values())) == 2
    stats = merge(state, [open_mic, trio], club, spec, NOW + DAY)  # the page lists them the other way round
    assert stats.unchanged == 2 and {e.title: e.uid for e in state.events.values()} == uids
    stats = merge(state, [open_mic, raw("Later Show", day=dt.date(2027, 1, 20))], club, spec, NOW + 2 * DAY)  # Trio is taken off
    by_title = {e.title: e for e in state.events.values()}
    assert by_title["Open Mic"].uid == uids["Open Mic"] and by_title["Open Mic"].missing_count == 0 and stats.updated == 0
    assert by_title["Trio"].uid == uids["Trio"] and by_title["Trio"].missing_count == 1  # the removal is Trio's, not Open Mic's
    merge(state, [trio, open_mic, raw("Later Show", day=dt.date(2027, 1, 20))], club, spec, NOW + 3 * DAY)
    assert {e.title: e.uid for e in state.events.values() if e.title != "Later Show"} == uids


def test_status_banners_are_told_from_names_and_from_denials():
    spec, club, state = setup()
    titles = {
        "CANCELLED The Band": "cancelled",
        "The Band SOLD OUT": "sold_out",
        "THE BAND - SOLD OUT": "sold_out",  # capitals throughout, but set off by a dash
        "Sold Out": "sold_out",
        "Tonight is NOT CANCELLED": "scheduled",
        "ALMOST SOLD OUT": "scheduled",
        "Tickets nearly SOLD OUT": "scheduled",
        "AN EVENING WITH THE CANCELLED": "scheduled",  # a title in capitals that merely ends in the word
        "RIOT NIGHT SOLD OUT": "scheduled",
        "Sold Out Crowd Tour": "scheduled",
        "The Postponed": "scheduled",
    }
    merge(state, [raw(title, day=dt.date(2027, 1, 2) + n * DAY) for n, title in enumerate(titles)], club, spec, NOW)
    assert {e.title: e.status for e in state.events.values()} == titles


def test_a_short_title_that_gains_a_support_act_is_the_same_show():
    spec, club, state = setup()
    merge(state, [raw("Wilco"), raw("Low", hour=22)], club, spec, NOW)
    uids = {e.title: e.uid for e in state.events.values()}
    stats = merge(state, [raw("Wilco with Special Guests"), raw("Low + Divide and Dissolve", hour=22)], club, spec, NOW + DAY)
    assert (stats.added, stats.updated) == (0, 2)
    assert {e.uid for e in state.events.values()} == set(uids.values())
    # The same start time is what makes a short name enough: a different show at another hour is its own entry.
    stats = merge(state, [raw("Wilco with Special Guests"), raw("Low + Divide and Dissolve", hour=22), raw("Low Key Karaoke", hour=18)], club, spec, NOW + 2 * DAY)
    assert stats.added == 1 and len(state.events) == 3


def test_a_long_run_keeps_its_end_date_and_only_a_placeholder_loses_it():
    spec, club, state = setup()
    opening = dt.date(2027, 1, 9)
    merge(state, [raw("Winter Exhibition", day=opening, hour=None, all_day=True, end_day=opening + 60 * DAY), raw("Open Ended", day=opening + DAY, hour=None, all_day=True, end_day=dt.date(2999, 1, 1))], club, spec, NOW)
    assert {e.title: e.end_day for e in state.events.values()} == {"Winter Exhibition": dt.date(2027, 3, 10), "Open Ended": None}


def test_titles_made_of_symbols_or_marks_are_still_told_apart():
    assert normalize_title("!!!") and normalize_title("!!!") != normalize_title("+/-") != normalize_title("???")
    assert normalize_title("ハハ") != normalize_title("パパ") != normalize_title("ババ")  # Japanese voicing marks
    assert normalize_title("กิน") != normalize_title("กัน")  # Thai vowel signs
    assert normalize_title("की") != normalize_title("कू")  # Devanagari vowel signs
    assert normalize_title("Motörhead!") == "motorhead" and normalize_title("Ελληνική βραδιά") == normalize_title("ελληνικη βραδια")
    assert normalize_title("  The  Band — Live! ") == "the band live"
    spec, club, state = setup()
    assert merge(state, [raw("!!!"), raw("+/-"), raw("ハハ"), raw("パパ")], club, spec, NOW).added == 4


def test_only_a_listing_that_would_have_been_set_aside_is_reported_as_accepted():
    spec, club, state = setup()
    merge(state, eight_shows(), club, spec, NOW)
    merge(state, [], club, spec, NOW + DAY)
    good = merge(state, eight_shows(), club, spec, NOW + 2 * DAY)  # the listing recovers: nothing was "accepted"
    assert good.note is None and state.suspect_runs == 0
    merge(state, [], club, spec, NOW + 3 * DAY)
    merge(state, [], club, spec, NOW + 4 * DAY)
    good = merge(state, eight_shows(), club, spec, NOW + 5 * DAY)  # even on what would have been the accepting run
    assert good.note is None and good.unchanged == 8


def test_an_entry_the_source_could_not_read_is_not_counted_as_gone():
    spec, club, state = setup()
    shows = [raw("A", day=dt.date(2027, 1, 9), source_id="a@feed"), raw("Weekly", day=dt.date(2027, 1, 10), source_id="w@feed#2027-01-10"), raw("C", day=dt.date(2027, 1, 20), source_id="c@feed")]
    merge(state, shows, club, spec, NOW)
    for step in (1, 2, 3):
        merge(state, [shows[2]], club, spec, NOW + step * DAY, unread_ids=["a@feed", "w@feed"])
    assert all(e.listed and e.missing_count == 0 for e in state.events.values())
    for step in (4, 5):
        merge(state, [shows[2]], club, spec, NOW + step * DAY)  # readable again and truly absent
    assert sorted(e.title for e in state.events.values() if not e.listed) == ["A", "Weekly"]


def test_a_date_at_the_edge_of_the_calendar_costs_only_that_event():
    berlin = ZoneInfo("Europe/Berlin")
    spec = make_spec(venue(type="html", timezone="Europe/Berlin"))
    state = VenueState(venue_id="club")
    edge = RawEvent(title="Placeholder", day=dt.date(1, 1, 1), start=dt.datetime(1, 1, 1, 0, 0, tzinfo=berlin))
    stats = merge(state, [edge, raw("Real Show")], spec.venues[0], spec, NOW)
    assert stats.added == 1 and [e.title for e in state.events.values()] == ["Real Show"]


def test_an_unreadable_state_file_is_left_alone_when_nothing_is_to_be_saved(tmp_path):
    path = state_path(tmp_path, "club")
    path.parent.mkdir(parents=True)
    path.write_text("{ not json")
    assert load_state(tmp_path, "club", quarantine=False).events == {}
    assert path.read_text() == "{ not json" and not path.with_suffix(".corrupt.json").exists()
    assert load_state(tmp_path, "club").events == {}  # a real run moves it aside so it is never overwritten
    assert not path.exists() and path.with_suffix(".corrupt.json").read_text() == "{ not json"


def test_a_placeholder_end_date_in_an_old_state_file_is_dropped_on_load(tmp_path):
    spec, club, state = setup()
    merge(state, [raw("Residency", hour=None, all_day=True), raw("Festival", day=dt.date(2027, 1, 15), hour=None, all_day=True, end_day=dt.date(2027, 1, 17))], club, spec, NOW)
    next(e for e in state.events.values() if e.title == "Residency").end_day = dt.date(9999, 12, 31)
    save_state(tmp_path, state)
    loaded = {e.title: e.end_day for e in load_state(tmp_path, "club").events.values()}
    assert loaded == {"Residency": None, "Festival": dt.date(2027, 1, 17)}


# -- third review round -----------------------------------------------------------


def test_a_listing_does_not_vouch_for_the_whole_of_its_last_day():
    # A page of "the next N shows" may be cut off between two shows of one evening.
    spec, club, state = setup()
    early = raw("Early Show", day=dt.date(2027, 1, 16), hour=19)
    late = raw("Late Show", day=dt.date(2027, 1, 16), hour=22)
    merge(state, [raw("Opener", day=dt.date(2027, 1, 12)), early, late], club, spec, NOW)
    for step in (1, 2, 3):  # a new show pushes Late Show off the end of the page
        stats = merge(state, [raw("Just Announced", day=dt.date(2027, 1, 10)), raw("Opener", day=dt.date(2027, 1, 12)), early], club, spec, NOW + step * DAY)
        assert stats.unlisted == 0
    late_show = next(e for e in state.events.values() if e.title == "Late Show")
    assert late_show.listed and late_show.missing_count == 0
    # A show on an earlier day that leaves the page is still noticed.
    merge(state, [raw("Just Announced", day=dt.date(2027, 1, 10)), early], club, spec, NOW + 4 * DAY)
    stats = merge(state, [raw("Just Announced", day=dt.date(2027, 1, 10)), early], club, spec, NOW + 5 * DAY)
    assert stats.unlisted == 1 and not next(e for e in state.events.values() if e.title == "Opener").listed


def test_a_featured_show_printed_above_the_list_does_not_stretch_what_the_list_covers():
    spec, club, state = setup()
    featured = raw("Spring Gala", day=dt.date(2027, 4, 10))
    listing = [raw(f"Show {i}", day=dt.date(2027, 1, 5 + i)) for i in range(6)]
    pushed_off = raw("Show G", day=dt.date(2027, 1, 24))
    merge(state, [featured, *listing, pushed_off], club, spec, NOW)
    for step in (1, 2, 3):
        stats = merge(state, [featured, raw("Just Announced", day=dt.date(2027, 1, 4)), *listing], club, spec, NOW + step * DAY)
        assert stats.unlisted == 0 and not stats.suspicious
    assert next(e for e in state.events.values() if e.title == "Show G").missing_count == 0


def test_runs_in_a_row_start_again_after_a_read_that_brings_the_shows_back():
    # The good reads here are all incomplete (one page of the venue never loads), which used to
    # leave the count from an old outage standing for good.
    spec, club, state = setup()
    shows = [raw(f"Show {i}", day=dt.date(2027, 1, 2 + i)) for i in range(8)]
    merge(state, shows, club, spec, NOW, complete=False)
    merge(state, [], club, spec, NOW + DAY)
    merge(state, [], club, spec, NOW + 2 * DAY)
    assert state.suspect_runs == 2
    merge(state, shows, club, spec, NOW + 3 * DAY, complete=False)
    assert state.suspect_runs == 0
    stats = merge(state, [], club, spec, NOW + 4 * DAY)  # weeks later this would be a new outage: run 1, not run 3
    assert "run 1 of 3" in stats.suspicious and all(e.listed for e in state.events.values())
    # An incomplete read that returns hardly any of the known shows proves nothing either way.
    merge(state, shows[:1] + shows[7:], club, spec, NOW + 5 * DAY, complete=False)
    assert state.suspect_runs == 1


def test_a_shared_id_names_the_show_and_not_its_slot():
    spec, club, state = setup()
    later = raw("Later Show", day=dt.date(2027, 2, 1), source_id="later")
    night = dict(day=dt.date(2027, 1, 16), source_id="https://club.example/#event")
    merge(state, [raw("Jazz Night", **night), later], club, spec, NOW)
    merge(state, [raw("The Quartet", **night), raw("DJ Marlowe", **night), later], club, spec, NOW + DAY)  # two rooms now
    merge(state, [raw("The Quartet", **night), raw("DJ Marlowe", **night), later], club, spec, NOW + 2 * DAY)
    quartet = next(e for e in state.events.values() if e.title == "The Quartet")
    for step in (3, 4, 5):  # DJ Marlowe is taken off; The Quartet is untouched
        merge(state, [raw("The Quartet", **night), later], club, spec, NOW + step * DAY)
    listed = {e.title: e.uid for e in state.events.values() if e.listed}
    assert listed == {"The Quartet": quartet.uid, "Later Show": "club-s-later@show-aggregator"}
    assert state.events[quartet.uid].sequence == 0
    assert sorted(e.title for e in state.events.values() if not e.listed) == ["DJ Marlowe", "Jazz Night"]


def test_a_show_that_has_taken_place_is_not_moved_to_a_new_date_by_its_id_or_link():
    spec, club, state = setup()
    link = "https://club.example/residency"
    merge(state, [raw("Residency", day=dt.date(2026, 12, 23), source_id="run", url=link)], club, spec, NOW)
    past_uid = next(iter(state.events))
    after = NOW + 7 * DAY  # that night has passed; the venue reuses the id and the page for the next one
    stats = merge(state, [raw("Residency: Closing Night", day=dt.date(2027, 1, 6), hour=21, source_id="run", url=link)], club, spec, after)
    assert stats.added == 1 and stats.updated == 0
    assert state.events[past_uid].day == dt.date(2026, 12, 23) and len(state.events) == 2


def test_only_web_links_are_published():
    assert web_link(" https://club.example/shows/1 ") == "https://club.example/shows/1"
    for bad in ("javascript:alert(document.domain)", "file:///etc/passwd", "ms-msdt:/id", "//evil.example/x", "not a url at all", "https://", "http://[::1", None, ""):
        assert web_link(bad) is None, bad
    spec, club, state = setup()
    merge(state, [raw("The Band", url="javascript:alert(1)", ticket_url="https://tickets.example/1", image_url="data:image/png;base64,AAAA")], club, spec, NOW)
    event = next(iter(state.events.values()))
    assert (event.url, event.ticket_url, event.image_url) == (None, "https://tickets.example/1", None)


def test_a_replay_that_could_not_settle_something_asks_for_a_real_read():
    spec, club, state = setup()
    shows = [raw(f"Show {i}", day=dt.date(2027, 1, 2 + i)) for i in range(8)]
    merge(state, shows, club, spec, NOW)
    assert not state.replay_blocked
    merge(state, shows[:1] + shows[7:], club, spec, NOW + DAY, fresh=False)  # looks broken, but it is only a replay
    assert state.replay_blocked and state.suspect_runs == 0
    merge(state, shows, club, spec, NOW + 2 * DAY)
    assert not state.replay_blocked
    merge(state, shows[1:], club, spec, NOW + 3 * DAY)  # Show 0 is missed by a real read
    merge(state, shows[1:], club, spec, NOW + 4 * DAY, fresh=False)  # a replay may not confirm it
    assert state.replay_blocked and all(e.listed for e in state.events.values())
    stats = merge(state, shows[1:], club, spec, NOW + 5 * DAY)
    assert stats.unlisted == 1 and not state.replay_blocked


# -- follow-ups to the third review round ---------------------------------------


def test_a_page_that_prints_new_names_every_time_cannot_grow_the_store_without_end(monkeypatch):
    from show_aggregator import store

    monkeypatch.setattr(store, "MAX_STORED", 25)
    monkeypatch.setattr(store, "FUZZY_DAY_LIMIT", 15)
    spec, club, state = setup()
    refused = 0
    import hashlib

    for step in range(6):  # ten shows on one evening, under new names on every read
        names = [hashlib.md5(f"{step}-{n}".encode()).hexdigest()[:14] for n in range(10)]
        stats = merge(state, [raw(name) for name in names], club, spec, NOW + step * DAY)
        refused += stats.refused
    assert len(state.events) == 25 and refused == 35


def test_a_date_only_show_moved_on_its_own_day_is_still_the_same_show():
    spec, club, state = setup()
    today = NOW.astimezone(NY).date()
    merge(state, [raw("The Band", day=today, hour=None, all_day=True, source_id="42")], club, spec, NOW)
    uid = next(iter(state.events))
    stats = merge(state, [raw("The Band", day=today + 7 * DAY, hour=None, all_day=True, source_id="42")], club, spec, NOW + dt.timedelta(hours=3))
    assert stats.updated == 1 and list(state.events) == [uid] and state.events[uid].day == today + 7 * DAY


def test_an_incomplete_read_does_not_take_a_known_start_time_away():
    spec, club, state = setup()
    merge(state, [raw("The Band", source_id="42")], club, spec, NOW)
    event = next(iter(state.events.values()))
    start = event.start
    stats = merge(state, [raw("The Band", hour=None, all_day=True, source_id="42")], club, spec, NOW + DAY, complete=False)  # its own page failed
    assert stats.unchanged == 1 and event.start == start and not event.all_day and event.sequence == 0
    stats = merge(state, [raw("The Band", hour=None, all_day=True, source_id="42")], club, spec, NOW + 2 * DAY)  # a whole read says so
    assert stats.updated == 1 and event.start is None and event.all_day


def test_a_source_can_say_how_far_its_listing_reaches():
    # The nights of a repeating entry run to the end of the window whatever the feed lists.
    spec, club, state = setup()
    nights = [raw("Weekly Jam", day=dt.date(2027, 1, 5) + 7 * n * DAY, source_id=f"jam#{n}") for n in range(20)]
    far_off = raw("Spring Show", day=dt.date(2027, 4, 10), source_id="spring")
    near = raw("Winter Show", day=dt.date(2027, 1, 20), source_id="winter")
    merge(state, [*nights, near, far_off], club, spec, NOW, listed_until=dt.date(2027, 4, 10))
    for step in (1, 2, 3):  # the feed now lists one-off events only as far as January
        stats = merge(state, [*nights, near], club, spec, NOW + step * DAY, listed_until=dt.date(2027, 1, 20))
        assert stats.unlisted == 0
    assert next(e for e in state.events.values() if e.title == "Spring Show").missing_count == 0
