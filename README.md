# Show Aggregator

Builds subscribable calendar feeds (`.ics`) of upcoming shows from a list of venues: one feed per
venue, one per city, one per region, and one for everything. It runs as a one-shot Docker job,
normally once a day, and publishes the feeds to GitHub Pages.

Each venue is read in the cheapest way that works for its site: a calendar feed or events API
where one exists, structured data embedded in the page where it does not, and a Claude model
reading the page (or its flyer images) as the last resort.

```
venues.yaml ─▶ fetch ─▶ extract ─▶ filter ─▶ merge into store ─▶ render .ics ─▶ publish
               http or   feed/API   karaoke,   stable UIDs,        venue, city,   GitHub
               browser   or model   trivia…    change tracking     region, all    Pages
```

## Quick start

```sh
mkdir -p state out secrets
cp .env.example .env          # add ANTHROPIC_API_KEY (see "Model use and cost")
docker compose build
docker compose run --rm shows validate
docker compose run --rm shows run --no-llm    # structured venues only, no API key needed
docker compose run --rm shows run             # everything, without publishing
docker compose run --rm shows                 # everything, then publish (needs a publish section)
```

Feeds land in `out/`; open `out/index.html` for the list. The store that tracks events between
runs lives in `state/` and must be kept.

Without Docker, with [uv](https://docs.astral.sh/uv/):

```sh
uv sync --extra browser
uv run playwright install chromium      # only for venues with fetch: browser
uv run shows run --no-llm
```

## Commands

| Command | What it does |
| --- | --- |
| `shows run` | Crawl venues, update the store, render feeds. `--publish` pushes them, `--venue ID` limits the crawl (repeatable), `--no-llm` leaves model-read venues untouched (they are reported as skipped), `--dry-run` writes nothing at all (no state, cache, feeds or report), `--strict` exits 1 if any venue failed. |
| `shows render` | Re-render feeds from the store without crawling. |
| `shows publish` | Push the already rendered feeds. |
| `shows validate` | Check the spec file. |
| `shows probe URL` | Inspect a venue's events page and draft its spec entry. `--browser` also renders it in headless Chromium. |
| `shows preview --venue ID` | Print what would be read for one venue: the events from a structured source, or the exact text a model would be given. Costs nothing. |
| `shows check-model --venue ID --page URL --tiers haiku,sonnet` | For a venue with a structured source, give its human-facing page to each model tier and score the result against the feed. Spends API credits. |

Paths default to `venues.yaml`, `./state` and `./out`, or `SHOWS_SPEC`, `SHOWS_STATE` and
`SHOWS_OUT`. `shows run` exits 2 when every venue it tried failed, or when rendering or publishing
failed (nothing is published after a failed render), 64 for a bad spec or arguments, and 0
otherwise.

## The spec file

`venues.yaml` in this repository is a working example covering Somerville, Cambridge and Boston.
Unknown keys are rejected, so a typo is an error rather than a silently ignored setting.

```yaml
title: Greater Boston Shows          # name of the everything feed

defaults:
  timezone: America/New_York
  model: haiku                       # haiku | sonnet | opus, for venues read by a model
  effort: medium                     # low | medium | high | xhigh | max
  default_duration_minutes: 120      # used when a listing gives no end time
  horizon_days: 120                  # how far ahead feeds look
  filters:
    exclude_title: ['\bkaraoke\b', '\btrivia\b', 'open mic', 'private event']
    exclude_category: ['^(karaoke|trivia|open_mic|private)$']

llm:
  max_cost_usd_per_run: 2.00         # stop calling the model past this; null removes the cap

publish:
  repo: git@github.com:YOU/show-feeds.git
  base_url: https://YOU.github.io/show-feeds

regions:
  greater-boston:
    name: Greater Boston
    cities:
      somerville: {name: Somerville}
      cambridge: {name: Cambridge}

venues:
  - id: rockwell                     # becomes venues/rockwell.ics; never change it once published
    name: The Rockwell
    city: somerville
    address: 255 Elm St, Somerville, MA 02144
    source:
      type: tribe
      url: https://therockwell.org
```

### Source types

| `type` | Reads | Model | Use when |
| --- | --- | --- | --- |
| `ical` | An iCalendar feed (`.ics`, `?ical=1`, Tockify, Google Calendar public feed) | no | The venue publishes a calendar feed. |
| `tribe` | The REST API of the WordPress plugin The Events Calendar | no | `probe` reports a WordPress events API. |
| `squarespace` | The event list markup of a Squarespace events page | no | The site is on Squarespace and the page is an events collection. |
| `jsonld` | schema.org `Event` data embedded in the page (optionally on each event's own page) | no | Ticketing platforms that embed structured data. |
| `html` | The page text, read by a model | yes | Hand-built listings and widgets with no structured data. |
| `images` | Poster and flyer images on the page, read by a model | yes | The schedule exists only as images. The address may also be the image itself. |

Per-venue `source` options:

| Key | Applies to | Meaning |
| --- | --- | --- |
| `url` / `urls` | all | The feed or page(s) to read. |
| `fetch: browser` | `jsonld`, `html`, `images` | Render the page in headless Chromium first, for lists drawn by JavaScript. Content inside embedded frames is included. |
| `browser:` | with `fetch: browser` | `wait_for` (CSS selector that must appear), `wait_ms`, `scroll`, `click` (selectors to click, such as a "view all" button) and `click_repeat`. |
| `pagination:` | `jsonld`, `html`, `images` | `next_selector` (the "next page" link) or `url_template` with `{page}` and `start`; `max_pages` caps it (default 3). Links off the venue's site are never followed. The report says when a listing goes on past the cap; a numbered listing is asked for one page beyond it to find that out, and ends at a page with nothing on it only if the page after that has nothing new either. |
| `detail_links:` | `jsonld` | Follow links from the listing to each event's page: `selector`, `pattern`, `max`. |
| `assume_local_time` | `jsonld`, `html` with `script_records` | Ignore UTC offsets in the data, for sites that label local times as UTC. |
| `content_selector` | `html`, `images` | Only read this part of the page. |
| `include_scripts` | `html` | Also give the model inline scripts matching this pattern, for pages whose events sit in script data. |
| `script_records` | `html` | Also give the model the data records in the page's scripts that have this field, such as `startsAt`. Prefer it to `include_scripts` when the data is JSON: the records come out in a fixed order, so a page that sends its data differently on every request (Next.js sites do) is only read by the model again when a show changes, and times that name a UTC offset (such as `2027-01-01T01:00:00Z`) are converted to the venue's local time first, so the model does no time arithmetic. |
| `image_selector`, `min_image_px`, `max_images` | `images` | Which images count as flyers, and how many to read per run. |
| `{year}` and `{month}` in `url`, with `months_ahead` | `html`, `images`, `jsonld` | For a venue that posts each month at its own address, such as `/calendars/{year}-{month}.png`. The current month is read, and `months_ahead` more; a later month that is not posted yet is passed over. |
| `model`, `effort` | `html`, `images` | Raise the model tier or effort for a hard venue. |
| `hints` | `html`, `images` | A sentence of guidance for the model, e.g. "Shows are in the right column; ignore the bar menu." |
| `respect_robots` | all but `ical` | Override `defaults.respect_robots` for this venue. |
| `complete_feed` | `ical` | Whether the feed lists every upcoming event. Left unset, this is worked out from the feed (see "Shows that vanish" below). |

A venue can also set `timezone`, `default_duration_minutes`, `filters`, `enabled: false` and
free-text `notes`.

### Filters

Filters are case-insensitive regular expressions searched in the title or in each category.
An event is dropped when any `exclude_*` pattern matches. If a venue has `include_*` patterns, an
event must match one of them to be kept. Venue filters add to the defaults. Events read by a
model are also given one category from a fixed list (`music`, `comedy`, `theater`, `dance_party`,
`karaoke`, `trivia`, `open_mic`, `film`, `talk`, `class`, `private`, `other`), so
`exclude_category: ['^karaoke$']` works even when the title does not say karaoke.

Changing a filter takes effect on the next run, including for events already in the store.

## Adding a venue

1. `shows probe https://venue.example/events --city somerville` tries each source type and prints
   a draft entry for the cheapest one that works. Add `--browser` if the plain page is empty.
2. Paste the entry into `venues.yaml`, set the city and address, and run `shows validate`.
3. `shows preview --venue ID` shows the events (structured sources) or the text a model would be
   given (`html`). Check that the listing is all there and not buried in navigation; narrow it
   with `content_selector` if it is.
4. `shows run --venue ID` reads just that venue and reports what it found.

For a venue that needs a model, start on the default tier. If a test run misses or misreads
shows, add `hints`, then try `effort: high`, then `model: sonnet`. `check-model` puts numbers on
the choice for any venue that also has a structured feed.

## How events are tracked

- **Stable identity.** Every event keeps one UID for life, so calendar apps update an entry
  instead of duplicating it. The UID comes from the source's own event id when there is one,
  otherwise from the venue, date, title and time. A re-read listing is matched to its stored
  event by source id on the same day, then by date, title and time, then by source id on another
  day (a rescheduled show), then by an event-specific link, then by a similar title on the same
  day. A changed start time does not create a second entry, and neither does a new support act:
  "Wilco" becoming "Wilco with Special Guests" at the same hour is one show. If the source's ids
  change (a rebuilt site, a switch to another source type), the later rules still find each event
  and it keeps its UID. An id that a source puts on several listings at once is extended with
  each listing's date, time and title, never with its position on the page. The record of a show
  that has already taken place is never moved to a new date: when a venue reuses an id or a page
  address for its next night, that night is a new entry.
- **Status.** Cancelled, postponed and sold out come from the source when it states them. When
  it says nothing, or only that the event is on, a banner in the title counts ("CANCELLED: …",
  "… (sold out)", "… SOLD OUT"). A band called The Postponed, "NOT CANCELLED" and "ALMOST SOLD
  OUT" do not.
- **Changes.** When an event's details change, its `SEQUENCE` and `LAST-MODIFIED` are raised.
  An unchanged run rewrites no files and publishes nothing.
- **Shows that vanish.** A show that is missing from two consecutive good reads of its venue,
  within the dates the listing covered, is kept in the feed for a week as cancelled, titled
  "No longer listed: …", then removed. Subscribers see that something changed instead of an
  entry quietly disappearing. Tune with `missing_runs_before_unlisted` and
  `drop_unlisted_after_days`. These safeguards apply:
  - A page only vouches for the days before the last one it lists, so a show on that day or
    later is left alone: a page of "the next N shows" may be cut off between two shows of one
    evening. A few "featured" shows printed above the dated list do not stretch that. A `tribe`
    source asks for the whole look-ahead window, so any show missing from its answer counts. An
    `ical` feed counts the same way when it is plainly the whole calendar: it also holds an
    event that ended more than a week ago, or one beyond the look-ahead. A feed holding only
    current and upcoming events may be an export of "the next N events", from which a far-off
    show drops out whenever a nearer one is added, so it is treated like a page, one that
    reaches as far as its last one-off event (the nights of a repeating entry run on whatever
    the feed lists). Set `complete_feed: true` on a venue whose feed you know to be complete, or
    `false` to never assume it.
  - A read that had to skip part of the listing (a listing page that failed or loaded without
    its list, a detail page or flyer that failed, more flyers than `max_images`) adds and
    updates shows but never counts one as missing. A feed entry that could not be read is not
    counted as gone either, and the report says how many there were.
  - A listing that goes on past `pagination.max_pages` is trusted up to its last show only if
    the pages that were read are in date order. If they are not, a known show may simply sit on
    an unread page, and nothing is counted as missing until `max_pages` is raised.
  - For a model-read venue, the second read is a fresh model call even if the page has not
    changed. An answer replayed from the cache is never taken as confirmation.
  - Not covered: a multi-day entry (an exhibit, a festival) that the venue withdraws after it
    has begun stays in the feed until its stated last day.
- **Broken reads.** A failed fetch leaves the stored events alone. So does a read that comes
  back empty, or without most of the shows on file: it is reported as `suspect` and set aside
  whole. If the listing looks the same three runs in a row (three real reads, not cached
  answers) it is accepted as real, so a venue that truly clears its calendar is still reported,
  a few days later. Any read that brings the known shows back ends the count. When a cached
  answer is what looked broken, the next run asks the model again instead of waiting for the
  cache to expire.
- **Times.** Feeds carry UTC times, which every calendar app converts correctly. Listings
  without a time become all-day entries. Venues file a late show under the night before
  ("Saturday, 12:30am"): the model is asked which night such a start belongs to, and evening
  doors ahead of it settle the matter too, so the show lands on the following morning. Events
  are marked as not blocking your availability.

## Model use and cost

Model-read venues call the Claude API through the official SDK. The reply is constrained to a
fixed schema, the model has no tools, and page content is treated as untrusted data.

- **Credentials.** The container reads `ANTHROPIC_API_KEY` from `.env`. Create the key in the
  Claude Console, ideally in a workspace of its own with a spend limit. Claude Max, Ultra and
  Team plans include monthly API credits that this use draws on: claim them on claude.ai under
  Settings > Billing and create the key in the Console organization they are linked to. For
  runs outside Docker on your own machine:

  ```sh
  ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
  ```

- **Tiers.** `haiku` is `claude-haiku-5-5`, `sonnet` is `claude-sonnet-5-6`, `opus` is
  `claude-opus-5-6`. Override the model behind a tier with `llm.models`.
- **Cost controls.** A page or flyer that has not changed since the last run is answered from
  a cache (`llm.cache_days`, default 7) and costs nothing. `llm.max_cost_usd_per_run` stops
  model calls once the run's estimated spend passes the cap; venues after that fail for the run
  and keep their stored events. A model with no price on file (an `llm.models` override) is
  counted at a ceiling rate, so the cap holds for it too. The run report shows calls, tokens and
  estimated cost per venue.
  As a guide, reading a 20,000-token listing page with 100 shows costs about one cent on Haiku.
- **Declined requests.** On the `sonnet` and `opus` tiers the API is allowed to retry a request
  its safety filters decline on a fallback model (`llm.refusal_fallback`, on by default; Haiku
  has no such fallback).
- **What the model may not do.** Links it returns are published only if they appear in the page
  it was given. Dates outside the look-ahead window are dropped and counted in the report, which
  is how a wrongly guessed year shows up.
- **No key.** Without credentials every model-read venue is reported as failed with "no Claude
  credentials were found", the structured venues are still read, and the stored events stay.

## Publishing to GitHub Pages

1. Decide where the feeds live and enable Pages for that branch under Settings > Pages:
   - **A branch of this repository** (`branch: gh-pages`), which is how `venues.yaml` is set up.
     The code stays on `main`; the feeds branch is created by the first publish.
   - **A repository of their own** (`branch: main`), if you would rather keep the code private.

   Each publish replaces everything on the branch, so the feeds need a branch to themselves. The
   publisher refuses a branch that holds anything other than feeds.
2. Give the job write access, one of:
   - **Deploy key (SSH).** `ssh-keygen -t ed25519 -N '' -f secrets/pages_deploy_key`, then add
     `secrets/pages_deploy_key.pub` under the repository's Settings > Deploy keys with write
     access. Use the `git@github.com:YOU/REPO.git` form of the repository address.
     GitHub's host keys are fetched from its API and pinned; set `PAGES_KNOWN_HOSTS` to supply
     your own file.
   - **Token (HTTPS).** A fine-grained token with "Contents: read and write" on that one
     repository, as `PAGES_TOKEN` in `.env`, with the `https://github.com/YOU/REPO.git` form.
     The token is passed to git through the environment, never on a command line.
3. Add the `publish` section to the spec (`repo`, `base_url`, optionally `branch` and `cname`).

Each publish is one commit containing exactly what is in `out/`. Subscribers add
`https://YOU.github.io/REPO/venues/rockwell.ics` (or a city, region or `all.ics`) as a
calendar subscription; the index page lists every feed with a subscribe link. Calendar apps
refresh on their own schedule, typically every few hours to once a day.

## Scheduling

`deploy/` holds a systemd service and timer that run `docker compose run --rm shows` once a day.
Copy both to `/etc/systemd/system/`, set `User` and `WorkingDirectory`, then
`systemctl enable --now show-aggregator.timer`. With cron instead:

```
30 5 * * *  cd /path/to/show-aggregator && docker compose run --rm shows >> state/cron.log 2>&1
```

`state/report.json` holds the last run's full report. A venue that has failed three runs in a
row says so in the summary.

The container runs as user id 1000. If your user id differs, set `UID` and `GID` in `.env` so
the files in `state/` and `out/` stay yours; SSH publishing needs the id to be 1000, so use the
token method in that case. Build with `--build-arg WITH_BROWSER=0` for a much smaller image if
no venue uses `fetch: browser`.

## Crawling politely and safely

- Requests identify themselves with `defaults.user_agent` and wait `request_delay_seconds`
  (default 1) between requests to the same host. The headless browser keeps its own
  HeadlessChrome identity. Nothing here disguises the crawler; a site that refuses automated
  clients is reported as failing.
- `robots.txt` is honoured for pages and APIs (`defaults.respect_robots`; a venue's own
  `respect_robots` overrides it either way), also for the place a redirect leads to. The first
  512 KiB of the file are read, as UTF-8. A calendar feed a venue publishes for subscription is
  fetched regardless, the same way a calendar app would fetch it.
- Only public internet addresses are reached, so a venue page cannot point the crawler at your
  local network. Every URL and redirect hop is checked, and each connection is then made to the
  address that was checked, so a name that answers differently a moment later gains nothing.
  The headless browser's traffic goes through a built-in filtering proxy that applies the same
  rule to everything a page loads, including its redirects, frames and scripts
  (`defaults.allow_private_hosts` turns all of this off for testing). A host whose name cannot
  be looked up is not tried again in the same run.
- Every request has one budget of time (four times `request_timeout_seconds`) and of size,
  counted as the bytes arrive, headers included; a request that uses it up is not retried, and
  a page with all its redirects and retries gets twice that at most (reading a site's
  `robots.txt` for the first time is a request of its own). A response compressed several times
  over is refused, an image is checked against a pixel limit before it is decoded, and a
  rendered page is held to the same size limit as a fetched one. One browser page may take at
  most three times `request_timeout_seconds`; if that runs out before its embedded frames are
  read, the venue fails for the run rather than being read in part.
- A listing is held to what a venue's calendar can plausibly be: at most 5,000 events from one
  read and 10,000 on file for a venue, no calendar rule that repeats more than four times a day
  or reaches back tens of thousands of occurrences, and only `http(s)` links in what is
  published.
- Pagination and detail links are followed only within the venue's own site.
- Listings are facts about public events, republished with a link back to the venue. Event
  descriptions are trimmed to a short excerpt.

## Development

```sh
uv sync --extra browser
uv run pytest                 # no network, no API calls
uv run pytest -m live         # reaches real venues; needs ANTHROPIC_API_KEY for the model check
```

The model path is tested through the real Anthropic SDK against a stand-in API. Three browser
tests need Chromium and are skipped where it is not installed; they run in the image:

```sh
docker run --rm -u root -v "$PWD/tests:/app/tests:ro" -v "$PWD/pyproject.toml:/app/pyproject.toml:ro" \
  -v "$PWD/venues.yaml:/app/venues.yaml:ro" --entrypoint sh show-aggregator \
  -c "uv pip install -q --python /app/.venv/bin/python pytest && cd /app && python -m pytest"
```

```
src/show_aggregator/
  spec.py        the spec file schema
  fetch.py       http and headless-browser fetching, address and robots checks
  netguard.py    connections pinned to vetted addresses; the browser's filtering proxy
  robots.py      robots.txt matching
  clean.py       page markup to the text a model reads
  sources/       one module per source type
  extract.py     the Claude call, cost accounting and result cache
  store.py       identity matching, change tracking, vanished-show handling
  render.py      .ics files and the index page
  publish.py     git push to the Pages repository
  probe.py       the probe command
  pipeline.py    one run, venue by venue
```
