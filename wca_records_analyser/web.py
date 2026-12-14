"""Web page for searching World Cube Association competitors by name."""

import hashlib
import html
import os
import secrets
import time
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.status import HTTP_303_SEE_OTHER

from wca_records_analyser.admin_log import parse_visits, usage_by_wca_id
from wca_records_analyser.cache import ttl_cached
from wca_records_analyser.chart import (
    to_consistency_series,
    to_daily_range_series,
    to_gap_series,
    to_record_series,
)
from wca_records_analyser.events import EVENT_NAMES, named_events
from wca_records_analyser.flags import flag_class
from wca_records_analyser.formatting import (
    MULTI_BLIND_EVENT_ID,
    event_has_average,
    format_average,
    format_single,
    result_unit,
)
from wca_records_analyser.overview import overview_rows
from wca_records_analyser.records import (
    all_solves_over_time,
    average_record_progression,
    average_results_over_time,
    consistency_over_time,
    daily_solve_range_over_time,
    single_record_progression,
)
from wca_records_analyser.map import (
    pr_volume_by_location,
    to_map_series,
    to_overview_map_series,
)
from wca_records_analyser.wca_client import (
    PersonNotFound,
    get_competition_dates,
    get_competitions,
    get_export_date,
    get_profile,
    get_results,
    search_persons,
)

INDEX_ROUTE = "/"
SEARCH_ROUTE = "/search"
API_SEARCH_ROUTE = "/api/search"
RECORDS_ROUTE = "/records"
OVERVIEW_ROUTE = "/overview"
OVERVIEW_ROWS_ROUTE = "/overview/rows"
OVERVIEW_MAP_DATA_ROUTE = "/overview/map-data"
OVERVIEW_LOCATIONS_ROUTE = "/overview/locations"
ADMIN_ROUTE = "/admin"
SEARCH_NAME_PARAMETER = "name"
SEARCH_QUERY_PARAMETER = "q"
WCA_ID_QUERY_PARAMETER = "wca_id"
SINGLE_MATCH_COUNT = 1
MINIMUM_SEARCH_LENGTH = 3
MAX_SEARCH_SUGGESTIONS = 10
SUGGESTION_WCA_ID_KEY = "wca_id"
SUGGESTION_NAME_KEY = "name"
INDEX_TEMPLATE = "index.html"
HOLDING_TEMPLATE = "holding.html"
RECORDS_TEMPLATE = "records.html"
OVERVIEW_TEMPLATE = "overview.html"
OVERVIEW_ROWS_TEMPLATE = "overview_rows.html"
OVERVIEW_LOCATIONS_TEMPLATE = "overview_locations.html"
ADMIN_TEMPLATE = "admin.html"
TEMPLATES_DIRECTORY = Path(__file__).parent / "templates"
STATIC_ROUTE = "/static"
HEALTH_ROUTE = "/healthz"
STATIC_NAME = "static"
STATIC_DIRECTORY = Path(__file__).parent / "static"
RESULTS_CONTEXT_KEY = "results"
SEARCHED_NAME_CONTEXT_KEY = "searched_name"
WCA_ID_CONTEXT_KEY = "wca_id"
NAME_CONTEXT_KEY = "name"
COUNTRY_ID_CONTEXT_KEY = "country_id"
EXPORT_DATE_CONTEXT_KEY = "export_date"
EVENT_ID_CONTEXT_KEY = "event_id"
EVENTS_CONTEXT_KEY = "events"
PROFILE_URL_CONTEXT_KEY = "profile_url"
EVENT_NAME_CONTEXT_KEY = "event_name"
SINGLE_PROGRESSION_CONTEXT_KEY = "single_progression"
AVERAGE_PROGRESSION_CONTEXT_KEY = "average_progression"
SINGLE_CHART_SERIES_CONTEXT_KEY = "single_chart_series"
AVERAGE_CHART_SERIES_CONTEXT_KEY = "average_chart_series"
GAP_CHART_SERIES_CONTEXT_KEY = "gap_chart_series"
ALL_SINGLES_CHART_SERIES_CONTEXT_KEY = "all_singles_chart_series"
ALL_AVERAGES_CHART_SERIES_CONTEXT_KEY = "all_averages_chart_series"
DAILY_RANGE_SERIES_CONTEXT_KEY = "daily_range_series"
CONSISTENCY_SERIES_CONTEXT_KEY = "consistency_series"
RESULT_UNIT_CONTEXT_KEY = "result_unit"
EVENT_HAS_AVERAGE_CONTEXT_KEY = "event_has_average"
OVERVIEW_ROWS_CONTEXT_KEY = "overview_rows"
SKELETON_ROW_COUNT_CONTEXT_KEY = "skeleton_row_count"
OVERVIEW_ROWS_URL_CONTEXT_KEY = "overview_rows_url"
SINGLE_MAP_SERIES_CONTEXT_KEY = "single_map_series"
AVERAGE_MAP_SERIES_CONTEXT_KEY = "average_map_series"
OVERVIEW_LOCATIONS_CONTEXT_KEY = "location_rows"
OVERVIEW_LOCATIONS_URL_CONTEXT_KEY = "overview_locations_url"
SINGLE_FILTER = "single"
AVERAGE_FILTER = "average"
FLAG_CLASS_FILTER = "flag_class"
STATIC_VERSION_GLOBAL = "static_version"
VERSION_HASH_LENGTH = 8
BUILD_NUMBER_GLOBAL = "build_number"
GIT_COMMIT_ENVIRONMENT_VARIABLE = "GIT_COMMIT"
BUILD_NUMBER_LENGTH = 7
USAGE_CONTEXT_KEY = "usage"
ADMIN_PASSWORD_ENVIRONMENT_VARIABLE = "ADMIN_PASSWORD"
ADMIN_LOG_PATH_ENVIRONMENT_VARIABLE = "WCA_ADMIN_LOG_PATH"
ADMIN_USERNAME = "admin"
SKIN_ROUTE = "/skin"
# Like Scramble Challenge's own skins setup: a gear-menu picker remembered in a
# cookie, falling back to DEFAULT_THEME. Folder name under static/themes/ (also
# what the cookie stores): display label, in menu order.
THEME_COOKIE_NAME = "wca_theme"
THEME_COOKIE_MAX_AGE = 60 * 60 * 24 * 365
DEFAULT_THEME = "plain"
THEMES = {
    "plain": "Minimal",
    "dark": "Dark",
    "dos": "DOS",
    "mario64": "Mario",
    "monkeyisland2": "Monkey",
    "neon80s": "VHS",
}
# The WCA changed its API access policy on 24 September 2026, cutting off the
# data every page relies on. While this is on, every page (static assets aside)
# is replaced by a holding page that explains why. Off since the phase 5
# cutover to our own data backend (2026-09-28); flip it back on if the app
# ever needs to show a holding page again.
HOLDING_PAGE_ENABLED = False

app = FastAPI()


@app.exception_handler(PersonNotFound)
def _person_not_found(request: Request, exc: PersonNotFound):
    return HTMLResponse(status_code=404, content=html.escape(str(exc)))


app.mount(
    STATIC_ROUTE,
    StaticFiles(directory=STATIC_DIRECTORY),
    name=STATIC_NAME,
)
def static_asset_version(filename):
    """Return a short content hash of a static file, for cache-busting its URL."""
    contents = (STATIC_DIRECTORY / filename).read_bytes()
    return hashlib.sha256(contents).hexdigest()[:VERSION_HASH_LENGTH]


def build_number():
    """Return the deployed commit's short SHA, or None outside of a built image."""
    commit_sha = os.environ.get(GIT_COMMIT_ENVIRONMENT_VARIABLE)
    if not commit_sha:
        return None
    return commit_sha[:BUILD_NUMBER_LENGTH]


admin_credentials_scheme = HTTPBasic(auto_error=False)
templates = Jinja2Templates(directory=TEMPLATES_DIRECTORY)
templates.env.filters[SINGLE_FILTER] = format_single
templates.env.filters[AVERAGE_FILTER] = format_average
templates.env.filters[FLAG_CLASS_FILTER] = flag_class
templates.env.globals[STATIC_VERSION_GLOBAL] = static_asset_version
templates.env.globals[BUILD_NUMBER_GLOBAL] = build_number


def is_local_path(url: str) -> bool:
    """A path on this site. Whitespace, control characters and backslashes are refused
    because browsers drop or rewrite them, which can turn "/<tab>/x" into "//x"."""
    if any(c.isspace() or not c.isprintable() or c == "\\" for c in url):
        return False
    return url.startswith("/") and not url.startswith("//")


def chosen_theme(request: Request):
    """The visitor's own skin if they picked one, otherwise DEFAULT_THEME.

    A Jinja global rather than per-route context, so base.html can read it on
    every page without every route having to pass it through.
    """
    theme = request.cookies.get(THEME_COOKIE_NAME)
    if theme not in THEMES:
        theme = DEFAULT_THEME
    next_path = request.url.path
    if request.url.query:
        next_path = f"{next_path}?{request.url.query}"
    return {"theme": theme, "themes": THEMES, "next": next_path}


templates.env.globals["chosen_theme"] = chosen_theme


@app.middleware("http")
async def serve_holding_page(request: Request, call_next):
    """Answer every non-static request with the holding page while it is enabled."""
    path = request.url.path
    if HOLDING_PAGE_ENABLED and path != HEALTH_ROUTE and not path.startswith(STATIC_ROUTE + "/"):
        # 200 rather than 503: Render health-checks /, and the holding page is
        # the intended content, not an outage of this service.
        return templates.TemplateResponse(request=request, name=HOLDING_TEMPLATE)
    return await call_next(request)


@dataclass(frozen=True)
class RecordProgressions:
    """A competitor's single and average PR progressions, plus per-sitting consistency."""

    singles: list
    averages: list
    all_singles: list = field(default_factory=list)
    all_averages: list = field(default_factory=list)
    daily_ranges: list = field(default_factory=list)
    consistency: list = field(default_factory=list)


@dataclass(frozen=True)
class Overview:
    """A competitor's identity and their per-event latest-PR age rows."""

    person: object
    rows: list


# A competitor's WCA data changes at most once per competition, so caching each
# fetch for an hour spares the overview its burst of per-event calls on revisits
# (and speeds the records pages, which share the same lookups).
CACHE_TTL_SECONDS = 60 * 60
cached_profile = ttl_cached(CACHE_TTL_SECONDS, time.monotonic)(get_profile)
cached_competition_dates = ttl_cached(CACHE_TTL_SECONDS, time.monotonic)(
    get_competition_dates
)
cached_competitions = ttl_cached(CACHE_TTL_SECONDS, time.monotonic)(get_competitions)
cached_results = ttl_cached(CACHE_TTL_SECONDS, time.monotonic)(get_results)
# Search results shift slowly (only as competitors register), so a short window
# is plenty to blunt the repeated identical prefixes that live typing produces.
SEARCH_CACHE_TTL_SECONDS = 5 * 60
cached_search = ttl_cached(SEARCH_CACHE_TTL_SECONDS, time.monotonic)(
    search_persons
)
cached_export_date = ttl_cached(CACHE_TTL_SECONDS, time.monotonic)(get_export_date)


def get_export_date_function():
    """Provide the function used to get the WCA export date (overridable in tests)."""
    return cached_export_date


def get_search_function():
    """Provide the function used to search for competitors (overridable in tests)."""
    return cached_search


def get_overview_function():
    """Provide the function used to build a competitor's overview (overridable in tests)."""

    def build_overview(wca_id):
        profile = cached_profile(wca_id)
        competition_dates = cached_competition_dates(wca_id)
        # Each lookup is an indexed SQLite read (no network round-trip to hide),
        # so fetching sequentially is both simplest and, measured, faster than
        # fanning the per-event fetches out across threads.
        results_by_event = {
            event_id: cached_results(wca_id, event_id) for event_id in profile.event_ids
        }
        rows = overview_rows(
            profile.event_ids,
            results_by_event,
            competition_dates,
            date.today().isoformat(),
        )
        return Overview(person=profile.person, rows=rows)

    return build_overview


def get_profile_function():
    """Provide the function used to look up a competitor's profile (overridable in tests)."""
    return cached_profile


def get_admin_log_text_function():
    """Provide the function used to read the filtered access log (overridable in tests).

    deploy/collect_admin_log.py writes this file on the VM; the app has no docker access of
    its own. Missing (not yet collected, or running outside the VM) reads as no usage yet.
    """

    def read_admin_log_text():
        path = os.environ.get(ADMIN_LOG_PATH_ENVIRONMENT_VARIABLE)
        if not path or not Path(path).is_file():
            return ""
        return Path(path).read_text()

    return read_admin_log_text


def get_progression_function():
    """Provide the function used to build a record progression (overridable in tests)."""

    def record_progression(wca_id, event_id):
        results = cached_results(wca_id, event_id)
        competition_dates = cached_competition_dates(wca_id)
        return RecordProgressions(
            singles=single_record_progression(results, competition_dates),
            averages=average_record_progression(results, competition_dates),
            all_singles=all_solves_over_time(results, competition_dates),
            all_averages=average_results_over_time(results, competition_dates),
            daily_ranges=daily_solve_range_over_time(results, competition_dates),
            consistency=consistency_over_time(results, competition_dates),
        )

    return record_progression


def get_map_function():
    """Provide the function used to build city-grouped map series (overridable in tests)."""

    def build_map_series(wca_id, event_id):
        results = cached_results(wca_id, event_id)
        competitions = cached_competitions(wca_id)
        return {
            "singles": to_map_series(results, competitions, event_id, is_average=False),
            "averages": to_map_series(results, competitions, event_id, is_average=True),
        }

    return build_map_series


def get_overview_map_function():
    """Provide the function used to build the overview map series (overridable in tests)."""

    def build_overview_map(wca_id):
        profile = cached_profile(wca_id)
        competitions = cached_competitions(wca_id)
        results_by_event = {
            event_id: cached_results(wca_id, event_id) for event_id in profile.event_ids
        }
        return to_overview_map_series(results_by_event, competitions, EVENT_NAMES)

    return build_overview_map


def get_location_table_function():
    """Provide the function used to build the PR-volume-by-location table (overridable in tests)."""

    def build_location_table(wca_id):
        profile = cached_profile(wca_id)
        competitions = cached_competitions(wca_id)
        results_by_event = {
            event_id: cached_results(wca_id, event_id) for event_id in profile.event_ids
        }
        return pr_volume_by_location(results_by_event, competitions, EVENT_NAMES)

    return build_location_table


def _render_index(request, searched_name, results, export_date):
    return templates.TemplateResponse(
        request=request,
        name=INDEX_TEMPLATE,
        context={
            SEARCHED_NAME_CONTEXT_KEY: searched_name,
            RESULTS_CONTEXT_KEY: results,
            EXPORT_DATE_CONTEXT_KEY: export_date,
        },
    )


@app.get(HEALTH_ROUTE, response_class=PlainTextResponse)
def health():
    """Liveness for the container's health check: never touches the database (docs/runbook.md)."""
    return "ok"


@app.post(SKIN_ROUTE)
def choose_skin(skin: str = Form(...), next: str = Form("")):
    if skin not in THEMES:
        raise HTTPException(status_code=400)
    next_url = next if is_local_path(next) else "/"
    response = RedirectResponse(next_url, status_code=HTTP_303_SEE_OTHER)
    response.set_cookie(
        THEME_COOKIE_NAME,
        skin,
        max_age=THEME_COOKIE_MAX_AGE,
        httponly=True,
        samesite="lax",
    )
    return response


@app.get(INDEX_ROUTE, response_class=HTMLResponse)
def index(
    request: Request,
    export_date_function=Depends(get_export_date_function),
):
    return _render_index(
        request, searched_name=None, results=None, export_date=export_date_function()
    )


@app.get(SEARCH_ROUTE, response_class=HTMLResponse)
def search(
    request: Request,
    name: str,
    search_function=Depends(get_search_function),
    export_date_function=Depends(get_export_date_function),
):
    results = search_function(name)
    # A search that pins down exactly one competitor may as well skip the
    # single-item results list and take them straight to that overview.
    if len(results) == SINGLE_MATCH_COUNT:
        overview_url = (
            f"{OVERVIEW_ROUTE}?{WCA_ID_QUERY_PARAMETER}={results[0].wca_id}"
        )
        return RedirectResponse(overview_url, status_code=HTTP_303_SEE_OTHER)
    return _render_index(
        request, searched_name=name, results=results, export_date=export_date_function()
    )


@app.get(API_SEARCH_ROUTE)
def api_search(
    q: str,
    search_function=Depends(get_search_function),
):
    # Guard the unindexed LIKE scan server-side too, not just in the browser: a
    # 1-2 character query would make WCA scan its whole persons table.
    if len(q.strip()) < MINIMUM_SEARCH_LENGTH:
        return []
    results = search_function(q)
    return [
        {
            SUGGESTION_WCA_ID_KEY: person.wca_id,
            SUGGESTION_NAME_KEY: person.name,
        }
        for person in results[:MAX_SEARCH_SUGGESTIONS]
    ]


@app.get(OVERVIEW_ROUTE, response_class=HTMLResponse)
def overview(
    request: Request,
    wca_id: str,
    profile_function=Depends(get_profile_function),
    export_date_function=Depends(get_export_date_function),
):
    # Only the profile (one fetch) is needed to render the shell instantly; the
    # slow per-event rows arrive afterwards from the fragment endpoint. One
    # skeleton row per competed event keeps the table from jumping once they land.
    profile = profile_function(wca_id)
    person = profile.person
    return templates.TemplateResponse(
        request=request,
        name=OVERVIEW_TEMPLATE,
        context={
            WCA_ID_CONTEXT_KEY: wca_id,
            NAME_CONTEXT_KEY: person.name,
            COUNTRY_ID_CONTEXT_KEY: person.country_id,
            PROFILE_URL_CONTEXT_KEY: person.profile_url,
            SKELETON_ROW_COUNT_CONTEXT_KEY: len(profile.event_ids),
            OVERVIEW_ROWS_URL_CONTEXT_KEY: (
                f"{OVERVIEW_ROWS_ROUTE}?{WCA_ID_QUERY_PARAMETER}={wca_id}"
            ),
            OVERVIEW_LOCATIONS_URL_CONTEXT_KEY: (
                f"{OVERVIEW_LOCATIONS_ROUTE}?{WCA_ID_QUERY_PARAMETER}={wca_id}"
            ),
            EXPORT_DATE_CONTEXT_KEY: export_date_function(),
        },
    )


@app.get(OVERVIEW_ROWS_ROUTE, response_class=HTMLResponse)
def overview_rows_fragment(
    request: Request,
    wca_id: str,
    overview_function=Depends(get_overview_function),
):
    competitor_overview = overview_function(wca_id)
    return templates.TemplateResponse(
        request=request,
        name=OVERVIEW_ROWS_TEMPLATE,
        context={
            WCA_ID_CONTEXT_KEY: wca_id,
            OVERVIEW_ROWS_CONTEXT_KEY: competitor_overview.rows,
        },
    )


@app.get(OVERVIEW_MAP_DATA_ROUTE)
def overview_map_data(
    wca_id: str,
    overview_map_function=Depends(get_overview_map_function),
):
    return overview_map_function(wca_id)


@app.get(OVERVIEW_LOCATIONS_ROUTE, response_class=HTMLResponse)
def overview_locations_fragment(
    request: Request,
    wca_id: str,
    location_table_function=Depends(get_location_table_function),
):
    return templates.TemplateResponse(
        request=request,
        name=OVERVIEW_LOCATIONS_TEMPLATE,
        context={
            OVERVIEW_LOCATIONS_CONTEXT_KEY: location_table_function(wca_id),
        },
    )


@app.get(RECORDS_ROUTE, response_class=HTMLResponse)
def records(
    request: Request,
    wca_id: str,
    event_id: str,
    progression_function=Depends(get_progression_function),
    profile_function=Depends(get_profile_function),
    map_function=Depends(get_map_function),
    export_date_function=Depends(get_export_date_function),
):
    progressions = progression_function(wca_id, event_id)
    profile = profile_function(wca_id)
    map_series = map_function(wca_id, event_id)
    person = profile.person
    single_chart_series = to_record_series(
        progressions.singles, event_id, is_average=False
    )
    average_chart_series = to_record_series(
        progressions.averages, event_id, is_average=True
    )
    # Multi-Blind solves are encoded scores, not times, so a fastest-to-slowest
    # band over them would be meaningless; it is shown for every other event.
    daily_range_series = None
    if event_id != MULTI_BLIND_EVENT_ID and progressions.daily_ranges:
        daily_range_series = to_daily_range_series(
            progressions.daily_ranges, event_id
        )
    return templates.TemplateResponse(
        request=request,
        name=RECORDS_TEMPLATE,
        context={
            WCA_ID_CONTEXT_KEY: wca_id,
            NAME_CONTEXT_KEY: person.name,
            EVENT_ID_CONTEXT_KEY: event_id,
            EVENTS_CONTEXT_KEY: named_events(profile.event_ids),
            PROFILE_URL_CONTEXT_KEY: person.profile_url,
            EVENT_NAME_CONTEXT_KEY: EVENT_NAMES[event_id],
            SINGLE_PROGRESSION_CONTEXT_KEY: progressions.singles,
            AVERAGE_PROGRESSION_CONTEXT_KEY: progressions.averages,
            SINGLE_CHART_SERIES_CONTEXT_KEY: single_chart_series,
            AVERAGE_CHART_SERIES_CONTEXT_KEY: average_chart_series,
            GAP_CHART_SERIES_CONTEXT_KEY: to_gap_series(
                single_chart_series, average_chart_series, event_id
            ),
            ALL_SINGLES_CHART_SERIES_CONTEXT_KEY: to_record_series(
                progressions.all_singles, event_id, is_average=False
            ),
            ALL_AVERAGES_CHART_SERIES_CONTEXT_KEY: to_record_series(
                progressions.all_averages, event_id, is_average=True
            ),
            DAILY_RANGE_SERIES_CONTEXT_KEY: daily_range_series,
            CONSISTENCY_SERIES_CONTEXT_KEY: to_consistency_series(
                progressions.consistency, event_id
            ),
            RESULT_UNIT_CONTEXT_KEY: result_unit(event_id),
            EVENT_HAS_AVERAGE_CONTEXT_KEY: event_has_average(event_id),
            SINGLE_MAP_SERIES_CONTEXT_KEY: map_series["singles"],
            AVERAGE_MAP_SERIES_CONTEXT_KEY: map_series["averages"],
            EXPORT_DATE_CONTEXT_KEY: export_date_function(),
        },
    )


@app.get(ADMIN_ROUTE, response_class=HTMLResponse)
def admin(
    request: Request,
    credentials: HTTPBasicCredentials = Depends(admin_credentials_scheme),
    admin_log_text_function=Depends(get_admin_log_text_function),
):
    # No password configured: 404, not 401, so an admin page nobody has set up isn't even
    # visible to find, let alone try passwords against.
    configured_password = os.environ.get(ADMIN_PASSWORD_ENVIRONMENT_VARIABLE)
    if not configured_password:
        raise HTTPException(status_code=404)
    if credentials is None or not (
        secrets.compare_digest(credentials.username, ADMIN_USERNAME)
        and secrets.compare_digest(credentials.password, configured_password)
    ):
        raise HTTPException(
            status_code=401, headers={"WWW-Authenticate": "Basic"}
        )
    usage = usage_by_wca_id(parse_visits(admin_log_text_function()))
    return templates.TemplateResponse(
        request=request,
        name=ADMIN_TEMPLATE,
        context={USAGE_CONTEXT_KEY: usage},
    )
