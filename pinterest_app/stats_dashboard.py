"""Builds the context of the account statistics pages in the admin."""
import math
from dataclasses import dataclass
from datetime import date, timedelta
from urllib.parse import urlencode

from django.db.models import Count, Sum
from django.urls import reverse
from django.utils.translation import gettext as _

from .analytics import (
    DEFAULT_PERIOD_DAYS,
    MAX_PERIOD_DAYS,
    METRIC_FIELDS,
    latest_data_date,
    preset_period,
)
from .models import AccountDailyStats, PinStatsReport

PERIOD_PRESETS = (7, 14, 30, 90, 180, 365)
CHART_WIDTH = 1000
CHART_HEIGHT = 240
# Gridline intervals the value axis aims for, and date labels along the bottom.
CHART_Y_INTERVALS = 4
CHART_X_LABELS = 7


def metric_labels():
    # Built per request so labels follow the active admin language.
    return {
        "impressions": (_("Impressions"), "visibility"),
        "engagements": (_("Engagements"), "touch_app"),
        "pin_clicks": (_("Pin clicks"), "ads_click"),
        "outbound_clicks": (_("Outbound clicks"), "open_in_new"),
        "saves": (_("Saves"), "bookmark"),
    }


def format_number(value):
    return f"{value:,}".replace(",", " ")


def _delta(current, previous):
    if not previous:
        return None
    percent = round((current / previous - 1) * 100, 1)
    tone = "up" if percent > 0 else "down" if percent < 0 else "flat"
    sign = "+" if percent > 0 else ""
    return {"text": f"{sign}{percent:g}%", "tone": tone}


@dataclass
class Period:
    start: date
    end: date
    key: str  # preset length ("30") or "custom"
    error: str = ""

    @property
    def length(self):
        return (self.end - self.start).days + 1

    @property
    def prev_end(self):
        return self.start - timedelta(days=1)

    @property
    def prev_start(self):
        return self.prev_end - timedelta(days=self.length - 1)

    @property
    def query(self):
        if self.key == "custom":
            return urlencode({"start": self.start.isoformat(), "end": self.end.isoformat()})
        return urlencode({"period": self.key})


def resolve_period(params, today=None):
    """Reads ?period=N or ?start=YYYY-MM-DD&end=YYYY-MM-DD; falls back to 30 days."""
    latest = latest_data_date(today)
    if params.get("start") or params.get("end"):
        try:
            start = date.fromisoformat(params.get("start", ""))
            end = date.fromisoformat(params.get("end", "")) if params.get("end") else latest
        except ValueError:
            start = end = None
        if start is None:
            error = _("Enter the dates as YYYY-MM-DD.")
        elif start > end:
            error = _("The start date must not be after the end date.")
        else:
            end = min(end, latest)
            start = min(max(start, end - timedelta(days=MAX_PERIOD_DAYS - 1)), end)
            return Period(start, end, "custom")
        start, end = preset_period(DEFAULT_PERIOD_DAYS, today)
        return Period(start, end, str(DEFAULT_PERIOD_DAYS), error)
    try:
        days = int(params.get("period", DEFAULT_PERIOD_DAYS))
    except (TypeError, ValueError):
        days = DEFAULT_PERIOD_DAYS
    if days not in PERIOD_PRESETS:
        days = DEFAULT_PERIOD_DAYS
    start, end = preset_period(days, today)
    return Period(start, end, str(days))


def period_choices(period, base_url):
    return [
        {
            "label": _("%(days)s d") % {"days": days},
            "url": f"{base_url}?{urlencode({'period': days})}",
            "active": period.key == str(days),
        }
        for days in PERIOD_PRESETS
    ]


def account_totals(account_ids, start, end):
    """{account_id: {"impressions": .., ..., "days": stored days}}"""
    rows = (
        AccountDailyStats.objects.filter(account_id__in=account_ids, date__range=(start, end))
        .values("account_id")
        .annotate(days=Count("id"), **{field: Sum(field) for field in METRIC_FIELDS})
    )
    return {row.pop("account_id"): row for row in rows}


def _metrics(current, previous, labels):
    metrics = []
    for field in METRIC_FIELDS:
        label, icon = labels[field]
        value = current.get(field) if current else None
        metrics.append(
            {
                "key": field,
                "label": label,
                "icon": icon,
                "value": format_number(value or 0) if current else "—",
                "raw": value or 0,
                "delta": _delta(value or 0, previous.get(field)) if current and previous else None,
            }
        )
    return metrics


def _comparable(previous, period):
    """The previous period counts only when every one of its days is stored."""
    return previous if previous and previous["days"] >= period.length else None


def _axis_ticks(peak):
    """Round gridline values from 0 up to at least ``peak``, in whole steps."""
    if peak <= 0:
        return [0, 1]
    raw = peak / CHART_Y_INTERVALS
    if raw <= 1:
        step = 1
    else:
        magnitude = 10 ** math.floor(math.log10(raw))
        multipliers = (1, 2, 5, 10) if magnitude == 1 else (1, 2, 2.5, 5, 10)
        step = int(next(m * magnitude for m in multipliers if m * magnitude >= raw))
    return [step * i for i in range(math.ceil(peak / step) + 1)]


def compact_number(value, axis_top):
    """Axis label: in full below 10 000, else 10K / 1.5M in the admin language."""
    def short(number):
        text = f"{number:.1f}".rstrip("0").rstrip(".")
        return text.replace(".", ",")

    if value == 0:
        return "0"
    if axis_top >= 1_000_000:
        return _("%(value)sM") % {"value": short(value / 1_000_000)}
    if axis_top >= 10_000:
        return _("%(value)sK") % {"value": short(value / 1000)}
    return format_number(int(value))


def _num(value):
    # Coordinates are strings: the template must not localize the decimal point.
    return f"{value:.2f}".rstrip("0").rstrip(".")


def daily_chart(account_ids, period, field, label=""):
    """
    A line chart of one metric by day: value axis with round gridlines, date
    labels, and per-day points for the hover readout and the table view.
    """
    by_date = dict(
        AccountDailyStats.objects.filter(
            account_id__in=account_ids, date__range=(period.start, period.end)
        )
        .values("date")
        .annotate(value=Sum(field))
        .values_list("date", "value")
    )
    days = [period.start + timedelta(days=i) for i in range(period.length)]
    values = [by_date.get(day) or 0 for day in days]
    peak = max(values) if values else 0
    ticks = _axis_ticks(peak)
    top = ticks[-1]

    def x_of(index):
        return CHART_WIDTH * index / (len(days) - 1) if len(days) > 1 else CHART_WIDTH / 2

    def y_of(value):
        return CHART_HEIGHT * (1 - value / top)

    points = []
    for index, (day, value) in enumerate(zip(days, values)):
        x, y = x_of(index), y_of(value)
        points.append(
            {
                "date": day,
                "value": value,
                "value_text": format_number(value),
                "x": _num(x / CHART_WIDTH * 100),
                "y": _num(y / CHART_HEIGHT * 100),
            }
        )
    coords = [(x_of(i), y_of(v)) for i, v in enumerate(values)]
    if len(coords) == 1:
        coords = [(0, coords[0][1]), (CHART_WIDTH, coords[0][1])]
    line = " ".join(
        f"{'M' if i == 0 else 'L'}{_num(x)} {_num(y)}" for i, (x, y) in enumerate(coords)
    )
    area = f"{line} L{_num(coords[-1][0])} {CHART_HEIGHT} L{_num(coords[0][0])} {CHART_HEIGHT} Z" if coords else ""

    label_count = min(len(days), CHART_X_LABELS)
    label_indexes = sorted(
        {round(i * (len(days) - 1) / (label_count - 1)) for i in range(label_count)}
    ) if label_count > 1 else list(range(len(days)))
    total = sum(values)
    return {
        "label": label,
        "points": points,
        "line": line,
        "area": area,
        "ticks": [
            {
                "label": compact_number(value, top),
                "y": _num(y_of(value)),
                "top": _num(y_of(value) / CHART_HEIGHT * 100),
            }
            for value in ticks
        ],
        "x_labels": [
            {"date": days[i], "left": points[i]["x"], "edge": "start" if i == 0 else "end" if i == len(days) - 1 else ""}
            for i in label_indexes
        ],
        "total": format_number(total),
        "peak": format_number(peak),
        "average": format_number(round(total / len(days))) if days else "0",
        "has_data": bool(by_date),
        "first": days[0] if days else None,
        "last": days[-1] if days else None,
        "width": CHART_WIDTH,
        "height": CHART_HEIGHT,
    }


def _chart_metric(params):
    metric = params.get("metric", "impressions")
    return metric if metric in METRIC_FIELDS else "impressions"


def stats_overview_context(accounts, params, today=None):
    period = resolve_period(params, today)
    labels = metric_labels()
    accounts = list(accounts)
    ids = [account.id for account in accounts]
    current = account_totals(ids, period.start, period.end)
    previous = account_totals(ids, period.prev_start, period.prev_end)

    rows = []
    for account in accounts:
        cur = current.get(account.id)
        prev = _comparable(previous.get(account.id), period)
        rows.append(
            {
                "account": account,
                "metrics": _metrics(cur, prev, labels),
                "has_data": cur is not None,
                "error": account.stats_error,
                "url": reverse("admin:pinterest_app_accountstatistics_change", args=[account.pk])
                + f"?{period.query}",
            }
        )

    sort = params.get("sort", "-impressions")
    descending = sort.startswith("-")
    sort_key = sort.lstrip("-")
    if sort_key == "name":
        rows.sort(key=lambda row: row["account"].name.lower(), reverse=descending)
    elif sort_key == "created":
        rows.sort(key=lambda row: row["account"].created_at, reverse=descending)
    else:
        if sort_key not in METRIC_FIELDS:
            sort_key, descending = "impressions", True
        index = METRIC_FIELDS.index(sort_key)
        # Accounts without data stay at the end in both directions.
        rows.sort(key=lambda row: (not row["has_data"], row["metrics"][index]["raw"] * (-1 if descending else 1)))

    totals_current = {f: sum((current.get(i) or {}).get(f) or 0 for i in ids) for f in METRIC_FIELDS}
    comparable_ids = [i for i in ids if _comparable(previous.get(i), period) and i in current]
    totals_prev = {
        f: sum(previous[i][f] or 0 for i in comparable_ids) for f in METRIC_FIELDS
    }
    totals_matched = {
        f: sum(current[i][f] or 0 for i in comparable_ids) for f in METRIC_FIELDS
    }
    # The total change is shown only when every account with data in the
    # period can be compared; a change of a few accounts next to the total of
    # all of them would be misleading.
    all_comparable = bool(current) and len(comparable_ids) == len(current)
    totals = []
    for metric in _metrics(totals_current if current else None, None, labels):
        if all_comparable:
            metric["delta"] = _delta(totals_matched[metric["key"]], totals_prev[metric["key"]])
        totals.append(metric)

    base_url = reverse("admin:pinterest_app_accountstatistics_changelist")
    chart_metric = _chart_metric(params)
    sort_links = _sort_links(base_url, period, sort_key, descending)
    return {
        "period": period,
        "period_choices": period_choices(period, base_url),
        "totals": totals,
        "rows": rows,
        "sort": f"{'-' if descending else ''}{sort_key}",
        "sort_links": sort_links,
        "metric_sort_links": [
            {**sort_links[field], "label": labels[field][0]} for field in METRIC_FIELDS
        ],
        "chart": daily_chart(ids, period, chart_metric, labels[chart_metric][0]),
        "chart_metric": chart_metric,
        "chart_links": _chart_links(base_url, period, chart_metric, labels, {"sort": params.get("sort", "")}),
        "accounts_total": len(accounts),
        "accounts_with_data": len(current),
        "accounts_with_errors": sum(1 for row in rows if row["error"]),
        "base_url": base_url,
    }


def _sort_links(base_url, period, sort_key, descending):
    links = {}
    for key in ("name", "created", *METRIC_FIELDS):
        # Numbers sort from the largest first, names from A, dates from the newest.
        first_descending = key != "name"
        next_descending = (not descending) if key == sort_key else first_descending
        links[key] = {
            "url": f"{base_url}?{period.query}&sort={'-' if next_descending else ''}{key}",
            "active": key == sort_key,
            "arrow": ("↓" if descending else "↑") if key == sort_key else "",
        }
    return links


def _chart_links(base_url, period, chart_metric, labels, extra):
    query = {k: v for k, v in extra.items() if v}
    return [
        {
            "label": labels[field][0],
            "url": f"{base_url}?{period.query}&{urlencode({**query, 'metric': field})}",
            "active": field == chart_metric,
        }
        for field in METRIC_FIELDS
    ]


PIN_SORTS = ("impressions", "engagements", "pin_clicks", "outbound_clicks", "saves", "engagement_rate", "created_at")


def pin_rows(report, sort):
    rows = []
    for pin in report.pins if report else []:
        impressions = pin.get("impressions") or 0
        engagements = pin.get("engagements") or 0
        rate = engagements / impressions if impressions else 0
        try:
            created = date.fromisoformat(pin.get("created_at") or "")
        except ValueError:
            created = None
        rows.append(
            {
                **pin,
                "created_date": created,
                "engagement_rate": rate,
                "engagement_rate_text": f"{rate * 100:.1f}%" if impressions else "—",
                "url": f"https://www.pinterest.com/pin/{pin['pin_id']}/",
                "values": [format_number(pin.get(field) or 0) for field in METRIC_FIELDS],
            }
        )
    rows.sort(key=lambda row: (row.get(sort) or 0) if sort != "created_at" else row.get("created_at") or "", reverse=True)
    return rows


def stats_detail_context(account, params, today=None):
    period = resolve_period(params, today)
    labels = metric_labels()
    current = account_totals([account.id], period.start, period.end).get(account.id)
    previous = _comparable(
        account_totals([account.id], period.prev_start, period.prev_end).get(account.id), period
    )
    base_url = reverse("admin:pinterest_app_accountstatistics_change", args=[account.pk])
    chart_metric = _chart_metric(params)
    pin_sort = params.get("pin_sort", "impressions")
    if pin_sort not in PIN_SORTS:
        pin_sort = "impressions"
    report = PinStatsReport.objects.filter(
        account=account, period_start=period.start, period_end=period.end
    ).first()
    pin_sort_links = [
        {
            "key": key,
            "url": f"{base_url}?{period.query}&{urlencode({'metric': chart_metric, 'pin_sort': key})}#pins",
            "active": key == pin_sort,
        }
        for key in PIN_SORTS
    ]
    links_by_key = {link["key"]: link for link in pin_sort_links}
    return {
        "account": account,
        "period": period,
        "period_choices": period_choices(period, base_url),
        "metrics": _metrics(current, previous, labels),
        "has_data": current is not None,
        "chart": daily_chart([account.id], period, chart_metric, labels[chart_metric][0]),
        "chart_metric": chart_metric,
        "chart_links": _chart_links(base_url, period, chart_metric, labels, {"pin_sort": params.get("pin_sort", "")}),
        "report": report,
        "pins": pin_rows(report, pin_sort),
        "pin_sort": pin_sort,
        "pin_sort_links": links_by_key,
        "pin_metric_headers": [
            {**links_by_key[field], "label": labels[field][0]} for field in METRIC_FIELDS
        ],
        "error": account.stats_error,
        "base_url": base_url,
        "overview_url": reverse("admin:pinterest_app_accountstatistics_changelist") + f"?{period.query}",
        "account_url": reverse("admin:pinterest_app_pinterestaccount_change", args=[account.pk]),
    }


def dashboard_statistics(accounts, today=None):
    """Totals for the main admin dashboard tile."""
    start, end = preset_period(DEFAULT_PERIOD_DAYS, today)
    totals = account_totals([a.id for a in accounts], start, end)
    return {
        "impressions": format_number(sum(t["impressions"] or 0 for t in totals.values())),
        "saves": format_number(sum(t["saves"] or 0 for t in totals.values())),
        "accounts": len(totals),
        "url": reverse("admin:pinterest_app_accountstatistics_changelist"),
    }
