"""
Account statistics from Pinterest Analytics (analytics.pinterest.com).

The analytics site talks to a GraphQL endpoint with persisted queries: the
request names a stored query by its hash and only passes variables, so the
fields of the answer are fixed by the hash. Two queries of the Overview page
are used:

- the daily chart ("PinPerformanceSection ... TimeSeries"): one metric per
  request, one value per day. Days are stored, so totals for any period and
  the change against the previous period are computed locally;
- the top pins list ("TopPins"): the best pins of a period with their metrics.

The hashes change when Pinterest rebuilds its frontend; they can be replaced
through settings without a code change (see README).
"""
import json
import logging
from datetime import date, datetime, time as dt_time, timedelta, timezone as dt_timezone
from email.utils import parsedate_to_datetime
from time import sleep

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import AccountDailyStats, PinStatsReport, PinterestAccount
from .services import PinterestServiceError, describe_proxy_failure, get_session_and_csrf

logger = logging.getLogger(__name__)

ANALYTICS_GRAPHQL_URL = "https://analytics.pinterest.com/_/graphql/"
TIMESERIES_QUERY_NAME = "PinPerformanceSectionWithData_CorePrimaryTimeSeriesQuery"
TOP_PINS_QUERY_NAME = "TopPinsWithCoreDataQuery"

# Pinterest finalizes daily data with a delay; its own "last N days" views
# end two days before today.
STATS_DATA_LAG_DAYS = 2
DEFAULT_PERIOD_DAYS = 30
# History loaded the first time (Pinterest keeps about a year) and on later
# refreshes (recent days are still being corrected by Pinterest).
INITIAL_HISTORY_DAYS = 365
REFRESH_HISTORY_DAYS = 90
MAX_PERIOD_DAYS = 366
TOP_PINS_LIMIT = 50
STATS_REFRESH_INTERVAL = timedelta(hours=1)
REQUEST_TIMEOUT_SECONDS = 30

# (Pinterest metric type, response key, model field)
METRICS = (
    ("IMPRESSION", "impression", "impressions"),
    ("ENGAGEMENT", "engagement", "engagements"),
    ("PIN_CLICK", "pinClick", "pin_clicks"),
    ("OUTBOUND_CLICK", "outboundClick", "outbound_clicks"),
    ("SAVE", "save", "saves"),
)
METRIC_FIELDS = tuple(field for _type, _key, field in METRICS)


def utc_today():
    return timezone.now().astimezone(dt_timezone.utc).date()


def latest_data_date(today=None):
    """The last day whose numbers Pinterest shows in its own period views."""
    return (today or utc_today()) - timedelta(days=STATS_DATA_LAG_DAYS)


def preset_period(days, today=None):
    """
    (start, end) of a "last N days" period, inclusive. Like the analytics UI,
    the period starts N days before its last day.
    """
    end = latest_data_date(today)
    return end - timedelta(days=days), end


def stats_period(today=None):
    return preset_period(DEFAULT_PERIOD_DAYS, today)


def _utc_timestamp(day, at):
    return int(datetime.combine(day, at, tzinfo=dt_timezone.utc).timestamp())


def build_variables(user_id, start, end):
    """Filters shared by the analytics queries: all content, all audiences."""
    return {
        "user": user_id,
        "startDate": start.isoformat(),
        "endDate": end.isoformat(),
        "startTimestamp": _utc_timestamp(start, dt_time.min),
        "endTimestamp": _utc_timestamp(end, dt_time(23, 59, 59)),
        "appTypes": "all",
        "ownedContentList": [],
        "pinFormat": None,
        # "2" means "any" for these filters in the analytics UI.
        "paid": "2",
        "inProfile": "2",
        "fromOwnedContent": "2",
        "includeCurated": "0",
        "boardIds": None,
        "ages": "all",
        "genders": "all",
        "productGroupIds": None,
        "includeRealtimeData": True,
        "includeOfflineData": True,
    }


def _request(session, url, **kwargs):
    try:
        return session.request(**kwargs, url=url, timeout=REQUEST_TIMEOUT_SECONDS)
    except Exception as exc:
        raise PinterestServiceError("proxy_error", describe_proxy_failure(exc)) from None


def _json(response):
    try:
        return response.json()
    except ValueError:
        raise PinterestServiceError("api_error", "Pinterest returned an invalid response.") from None


def fetch_pinterest_user_id(session, csrf_token, base_url, username):
    """
    Returns the id of the user the cookies are logged in as. Pinterest puts it
    in client_context of every resource response; the requested profile is
    the fallback.
    """
    data = {"options": {"username": username, "field_set_key": "profile"}, "context": {}}
    response = _request(
        session,
        f"https://{base_url}/resource/UserResource/get/",
        method="GET",
        params={"source_url": f"/{username}/", "data": json.dumps(data)},
        headers={
            "x-csrftoken": csrf_token,
            "x-requested-with": "XMLHttpRequest",
            "accept": "application/json, text/javascript, */*; q=0.01",
            # Without the page headers Pinterest answers 403 "Invalid Resource Request".
            "x-pinterest-appstate": "active",
            "x-pinterest-pws-handler": "www/[username].js",
            "x-pinterest-source-url": f"/{username}/",
            "referer": f"https://{base_url}/{username}/",
        },
    )
    if response.status_code == 401:
        raise PinterestServiceError("auth_error", "Pinterest rejected the account cookies.")
    if response.status_code != 200:
        raise PinterestServiceError("api_error", "Pinterest could not load the account profile.")
    payload = _json(response)
    if not isinstance(payload, dict):
        payload = {}
    user_id = None
    for container in (payload.get("client_context"), payload.get("resource_response")):
        if not isinstance(container, dict):
            continue
        user = container.get("user") if "user" in container else container.get("data")
        if isinstance(user, dict) and str(user.get("id") or "").isdigit():
            user_id = user["id"]
            break
    if not user_id:
        raise PinterestServiceError("api_error", "Pinterest returned no user id for this account.")
    return str(user_id)


GRAPHQL_ATTEMPTS = 2
GRAPHQL_RETRY_PAUSE_SECONDS = 2


def _graphql(session, csrf_token, user_id, name, query_hash, variables):
    """
    Runs a persisted query. Pinterest occasionally answers a valid query with
    a GraphQL error, so an error answer is retried once before it is reported.
    """
    for attempt in range(1, GRAPHQL_ATTEMPTS + 1):
        try:
            return _graphql_once(session, csrf_token, user_id, name, query_hash, variables)
        except PinterestServiceError as exc:
            if exc.code != "api_error" or attempt == GRAPHQL_ATTEMPTS:
                raise
            logger.info("Retrying the %s query after: %s", name, exc.message)
            sleep(GRAPHQL_RETRY_PAUSE_SECONDS)


def _graphql_once(session, csrf_token, user_id, name, query_hash, variables):
    response = _request(
        session,
        ANALYTICS_GRAPHQL_URL,
        method="POST",
        data=json.dumps({"queryHash": query_hash, "variables": variables}),
        headers={
            "content-type": "application/json",
            "accept": "application/json",
            "x-csrftoken": csrf_token,
            "x-requested-with": "XMLHttpRequest",
            "x-pinterest-appstate": "active",
            "x-pinterest-graphql-name": name,
            "x-pinterest-pws-handler": "analytics/overview.js",
            "x-pinterest-source-url": f"/overview/?actingBusinessId={user_id}",
            "origin": "https://analytics.pinterest.com",
            "referer": "https://analytics.pinterest.com/",
        },
    )
    if response.status_code in (401, 403):
        raise PinterestServiceError(
            "auth_error",
            "Pinterest Analytics denied access. Check the cookies and that the account is a business account.",
        )
    if response.status_code != 200:
        code = "proxy_error" if response.status_code >= 500 else "api_error"
        raise PinterestServiceError(code, f"Pinterest Analytics returned HTTP {response.status_code}.")
    payload = _json(response)
    if not isinstance(payload, dict) or payload.get("errors") or not isinstance(payload.get("data"), dict):
        # A changed query hash shows up here (Pinterest updated its frontend).
        raise PinterestServiceError(
            "api_error",
            f"Pinterest Analytics rejected the {name} query. The query hash may be outdated.",
        )
    return payload["data"]


def _to_int(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(round(value))


def fetch_daily_metrics(session, csrf_token, user_id, start, end):
    """
    Returns {date: {"impressions": .., ..., "is_final": bool}} for the days of
    the period that Pinterest has data for (days before the account became a
    business account are left out).
    """
    days = {}
    for metric_type, key, field in METRICS:
        variables = build_variables(user_id, start, end)
        variables.update(
            {
                "metricTypes": [metric_type],
                "splitField": "NO_SPLIT",
                "useDailyBuckets": True,
                "useHourlyBuckets": False,
                "shouldFetch": True,
                "downstream": None,
                "publishTypes": None,
            }
        )
        data = _graphql(
            session, csrf_token, user_id, TIMESERIES_QUERY_NAME,
            settings.PINTEREST_ANALYTICS_TIMESERIES_QUERY_HASH, variables,
        )
        for day in parse_daily_series(data, key):
            values = days.setdefault(
                day["date"], {**{f: 0 for f in METRIC_FIELDS}, "is_final": True}
            )
            values[field] = day["value"]
            values["is_final"] = values["is_final"] and day["is_final"]
    return days


def parse_daily_series(data, key):
    try:
        series = data["v3AnalyticsMetricsGraphqlQuery"]["data"]
    except (KeyError, TypeError):
        raise PinterestServiceError("api_error", "Pinterest Analytics returned no daily statistics.") from None
    if not isinstance(series, list):
        raise PinterestServiceError("api_error", "Pinterest Analytics returned no daily statistics.")
    rows = []
    for item in series:
        if not isinstance(item, dict) or item.get("key") not in (None, "all"):
            continue
        for day in ((item.get("series") or {}).get("dailyMetrics") or []):
            status = day.get("dataStatus")
            if status == "BEFORE_BUSINESS_CREATED":
                continue
            try:
                day_date = date.fromisoformat(day["date"])
            except (KeyError, TypeError, ValueError):
                continue
            metrics = day.get("metrics") or {}
            rows.append(
                {
                    "date": day_date,
                    "value": _to_int(metrics.get(f"{key}Float")),
                    "is_final": status == "READY",
                }
            )
    return rows


def fetch_top_pins(session, csrf_token, user_id, start, end, limit=TOP_PINS_LIMIT):
    """
    The best pins of the period. Pinterest sorts by one metric per request,
    so the top list of every metric is requested and the lists are merged:
    a pin that is best by saves but not by impressions is kept too. Sorted by
    impressions.
    """
    metric_types = [metric_type for metric_type, _key, _field in METRICS]
    pins = {}
    for metric_type in metric_types:
        variables = build_variables(user_id, start, end)
        variables.update(
            {
                "metricTypes": metric_types,
                "sortByMetrics": [metric_type],
                "numOfPins": limit,
                "createdInLastNDays": None,
                "isImpression": True,
                "isEngagement": True,
                "isPinClick": True,
                "isOutboundClick": True,
                "isSave": True,
                "isQuartile95PercentView": False,
                "isVideo10sView": False,
                "isVideoAvgWatchTime": False,
                "isVideoMrcView": False,
                "isVideoV50WatchTime": False,
                "eligibleForL2InterestUpsell": False,
            }
        )
        data = _graphql(
            session, csrf_token, user_id, TOP_PINS_QUERY_NAME,
            settings.PINTEREST_ANALYTICS_TOP_PINS_QUERY_HASH, variables,
        )
        for pin in parse_top_pins(data):
            pins.setdefault(pin["pin_id"], pin)
    return sorted(pins.values(), key=lambda p: (-p["impressions"], -p["saves"]))


def parse_top_pins(data):
    """Pins of every top list in the answer (one list per sort metric)."""
    try:
        lists = data["v3AnalyticsTopPinsGraphqlQuery"]["data"]
    except (KeyError, TypeError):
        raise PinterestServiceError("api_error", "Pinterest Analytics returned no pin statistics.") from None
    if not isinstance(lists, dict):
        return []
    pins = []
    for _type, key, _field in METRICS:
        for item in lists.get(key) or []:
            pin = parse_top_pin(item)
            if pin:
                pins.append(pin)
    return pins


def parse_top_pin(item):
    if not isinstance(item, dict) or not isinstance(item.get("pin"), dict):
        return None
    pin = item["pin"]
    pin_id = str(pin.get("entityId") or "")
    if not pin_id.isdigit():
        return None
    metrics = item.get("metrics") or {}
    title = (pin.get("title") or pin.get("gridTitle") or pin.get("description") or "").strip()
    created_at = ""
    try:
        created_at = parsedate_to_datetime(pin["createdAt"]).date().isoformat()
    except (KeyError, TypeError, ValueError, IndexError):
        pass
    image = pin.get("images_200x") or pin.get("images_474x") or pin.get("images_70x") or {}
    values = {field: _to_int(metrics.get(f"{key}Float")) for _type, key, field in METRICS}
    return {
        "pin_id": pin_id,
        "title": title[:200],
        "image_url": image.get("url", "") if isinstance(image, dict) else "",
        "created_at": created_at,
        **values,
    }


def _open_session(account):
    session, csrf_token, base_url = get_session_and_csrf(account)
    # Exported csrftoken cookies are usually bound to www.pinterest.com and
    # are not sent to the analytics subdomain, which then answers
    # 403 "No CSRF cookie".
    session.cookies.set("csrftoken", csrf_token, domain="analytics.pinterest.com", path="/")
    if not account.pinterest_user_id:
        try:
            account.pinterest_user_id = fetch_pinterest_user_id(
                session, csrf_token, base_url, account.name
            )
        except Exception:
            session.close()
            raise
        PinterestAccount.objects.filter(pk=account.pk).update(
            pinterest_user_id=account.pinterest_user_id
        )
    return session, csrf_token


def _record_failure(account, exc):
    # Statistics are informational: a failure never deactivates the account.
    PinterestAccount.objects.filter(pk=account.pk).update(stats_error=exc.message[:255])
    logger.warning(
        "Statistics refresh failed for account %s (%s): %s", account.id, exc.code, exc.message
    )


def store_daily_metrics(account, days):
    rows = [AccountDailyStats(account=account, date=day, **values) for day, values in days.items()]
    AccountDailyStats.objects.bulk_create(
        rows,
        update_conflicts=True,
        unique_fields=("account", "date"),
        update_fields=(*METRIC_FIELDS, "is_final", "updated_at"),
    )
    return len(rows)


def store_pin_report(account, start, end, pins):
    report, _created = PinStatsReport.objects.update_or_create(
        account=account, period_start=start, period_end=end, defaults={"pins": pins}
    )
    return report


def refresh_account_stats(account, today=None):
    """
    Loads the daily statistics (a year the first time, then the recent
    months) and the top pins of the default period. Returns the number of
    stored days.
    """
    end = latest_data_date(today)
    has_history = AccountDailyStats.objects.filter(account=account).exists()
    start = end - timedelta(days=REFRESH_HISTORY_DAYS if has_history else INITIAL_HISTORY_DAYS)
    pin_start, pin_end = stats_period(today)
    try:
        session, csrf_token = _open_session(account)
        try:
            days = fetch_daily_metrics(session, csrf_token, account.pinterest_user_id, start, end)
            pins = fetch_top_pins(session, csrf_token, account.pinterest_user_id, pin_start, pin_end)
        finally:
            session.close()
    except PinterestServiceError as exc:
        _record_failure(account, exc)
        raise

    with transaction.atomic():
        stored = store_daily_metrics(account, days)
        store_pin_report(account, pin_start, pin_end, pins)
        PinterestAccount.objects.filter(pk=account.pk).update(
            stats_error="", stats_updated_at=timezone.now()
        )
    logger.info("Stored %s days and %s top pins for account %s.", stored, len(pins), account.id)
    return stored


def refresh_pin_report(account, start, end):
    """Loads the top pins of any period on demand."""
    try:
        session, csrf_token = _open_session(account)
        try:
            pins = fetch_top_pins(session, csrf_token, account.pinterest_user_id, start, end)
        finally:
            session.close()
    except PinterestServiceError as exc:
        logger.warning(
            "Pin statistics request failed for account %s (%s): %s", account.id, exc.code, exc.message
        )
        raise
    return store_pin_report(account, start, end, pins)


def request_stats_refresh(account, force=False):
    """
    Queues a statistics refresh unless one was queued within the last hour.
    The check and the timestamp update are a single UPDATE, so concurrent
    publications of one account queue at most one refresh. Returns True when
    a refresh was queued.
    """
    now = timezone.now()
    accounts = PinterestAccount.objects.filter(pk=account.pk)
    if not force:
        accounts = accounts.filter(
            Q(stats_requested_at__isnull=True)
            | Q(stats_requested_at__lt=now - STATS_REFRESH_INTERVAL)
        )
    if not accounts.update(stats_requested_at=now):
        return False
    # Enqueue after the surrounding transaction (if any) commits.
    transaction.on_commit(lambda: _enqueue_refresh(account.pk))
    return True


def _enqueue_refresh(account_id):
    from .tasks import refresh_account_stats_task

    try:
        refresh_account_stats_task.delay(account_id)
    except Exception:
        logger.warning("Could not queue a statistics refresh for account %s.", account_id)
        # Let the next publication try again instead of waiting an hour.
        PinterestAccount.objects.filter(pk=account_id).update(stats_requested_at=None)
