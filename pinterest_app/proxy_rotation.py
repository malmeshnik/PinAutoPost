"""
Keeps account proxies alive, each account on an exit IP of its own.

A proxy is checked by a request through it (``proxy_exit_ip``). A dead one is
replaced by a Proxyma residential proxy. A Proxyma proxy list is one login
and password on many ports of ``proxy.proxyma.io`` (10000, 10001, ...), and
every port exits from its own IP (the login options ``_s_`` / ``_c_`` are
ignored by these lists). So a new proxy is a free port of a list: one no
other account uses, with an exit IP no other account has.

Lists come from:
1. accounts that already use a Proxyma proxy (their login and password);
2. the reseller API, when ``PROXYMA_API_KEY`` is set: a list per country
   (``pinautopost-us``, ``pinautopost-gb``), created when first needed. It is
   reached only when the lists above give no free IP in the right country.

The new proxy keeps the country of the old one when Proxyma offers it
(``PROXYMA_COUNTRIES``): the country is remembered from the exit IP of every
working check, or looked up from the host of a dead static proxy. Other
European countries map to GB, the rest to ``PROXYMA_COUNTRY``.

A working proxy whose IP an older account already uses is moved to a free IP
too (unless ``PROXY_ALLOW_SHARED_IP``). A candidate is saved only after a
check through it succeeds, so an outage of our own network never replaces
working proxies with untested ones.
"""
import logging
import re
import secrets
import socket
from dataclasses import dataclass, field
from datetime import timedelta
from html import escape
from time import sleep
from urllib.parse import quote, unquote, urlsplit

import requests
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import PinterestAccount
from .proxies import ProxyFormatError, normalize_proxy
from .services import (
    PinterestServiceError,
    describe_proxy_failure,
    proxy_exit_ip,
    send_telegram_alert,
)

logger = logging.getLogger(__name__)

PROXYMA_DOMAIN = "proxyma.io"
PROXYMA_DEFAULT_HOST = "proxy.proxyma.io"
PROXYMA_DEFAULT_PORT = 10000
# Ports tried from the first one of a list whose port list is unknown.
PROXYMA_PORT_SPAN = 50
PROXY_CHECK_TIMEOUT = 10
# A proxy is dead only after this many failed checks in a row.
PROXY_CHECK_ATTEMPTS = 2
PROXY_CHECK_PAUSE_SECONDS = 3
# A list is given up after this many dead ports in a row (its end, or an
# outage), or this many working ports in another country.
DEAD_PORTS_PER_LIST = 3
FOREIGN_PORTS_PER_LIST = 2
# Checks requested by failed publishes run at most this often per account.
PROXY_CHECK_THROTTLE = timedelta(minutes=10)
API_TIMEOUT = 20
LIST_PREFIX = "pinautopost-"
GEO_TIMEOUT = 10
GEO_CACHE_SECONDS = 24 * 3600
EUROPE = frozenset(
    "AD AL AT BA BE BG BY CH CY CZ DE DK EE ES FI FO FR GB GG GI GR HR HU IE IM IS IT JE "
    "LI LT LU LV MC MD ME MK MT NL NO PL PT RO RS SE SI SK SM UA VA XK".split()
)
# Options Proxyma reads from the login: everything from the first one on is
# not part of the list login.
_LOGIN_OPTIONS = re.compile(r"_(?:c|city|s|r|region|st|state)_.*$", re.IGNORECASE)
_INACTIVE_STATUSES = {"expired", "inactive", "disabled", "deleted", "blocked", "suspended"}


class ProxymaError(Exception):
    pass


@dataclass(frozen=True)
class ProxymaCredentials:
    login: str
    password: str
    host: str = PROXYMA_DEFAULT_HOST
    port: int = PROXYMA_DEFAULT_PORT
    source: str = ""
    # Ports of the list when known (from the API); otherwise a span from ``port``.
    ports: tuple = field(default=(), compare=False)

    @property
    def key(self):
        return (self.login, self.password, self.host.lower())

    def candidate_ports(self):
        if self.ports:
            return list(self.ports)
        first = PROXYMA_DEFAULT_PORT if self.port >= PROXYMA_DEFAULT_PORT else self.port
        return list(range(first, first + PROXYMA_PORT_SPAN))

    def proxy_url(self, port=None):
        return (
            f"http://{quote(self.login, safe='')}:{quote(self.password, safe='')}"
            f"@{self.host}:{port or self.port}"
        )


@dataclass(frozen=True)
class ProxyCheckResult:
    status: str  # "ok", "replaced", "shared" (works, IP of another account), "dead", "changed"
    ip: str = ""
    message: str = ""


def is_proxyma_host(host):
    host = (host or "").lower()
    return host == PROXYMA_DOMAIN or host.endswith("." + PROXYMA_DOMAIN)


def proxyma_credentials(proxy, source=""):
    """Credentials of a Proxyma proxy in any supported format, or None."""
    try:
        parts = urlsplit(normalize_proxy(proxy))
        port = parts.port
    except (ProxyFormatError, ValueError):
        return None
    if not is_proxyma_host(parts.hostname) or not parts.username or not parts.password:
        return None
    login = _LOGIN_OPTIONS.sub("", unquote(parts.username))
    if not login:
        return None
    return ProxymaCredentials(login, unquote(parts.password), parts.hostname, port, source)


# --- Proxyma reseller API ---------------------------------------------------

def _field(record, *names):
    for name in names:
        value = record.get(name)
        if value not in (None, ""):
            return value
    return None


_NAME_FIELDS = ("List name", "list_name", "name", "title")
_ID_FIELDS = ("List id", "list_id", "id", "proxy_list_id")


def _records(value):
    """The list of records of an API answer whose exact shape is not documented."""
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    if not isinstance(value, dict):
        return []
    for key in ("data", "packages", "lists", "items", "list", "message"):
        if key in value and isinstance(value[key], (list, dict)):
            return _records(value[key])
    nested = list(value.values())
    if nested and all(isinstance(item, dict) for item in nested):
        return nested  # {"<id>": {...}, ...}
    return [value] if value else []


def _strings(value):
    if isinstance(value, str):
        yield from value.splitlines()
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


class ProxymaClient:
    def __init__(self, api_key, base_url):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")

    def _call(self, method, path, **kwargs):
        try:
            response = requests.request(
                method,
                self.base_url + path,
                headers={"api-key": self.api_key, "Accept": "application/json"},
                timeout=API_TIMEOUT,
                **kwargs,
            )
        except requests.RequestException as exc:
            raise ProxymaError(f"Proxyma API is unreachable ({type(exc).__name__}).") from None
        if response.status_code in (401, 403):
            raise ProxymaError("Proxyma rejected the API key.")
        if response.status_code >= 400:
            raise ProxymaError(f"Proxyma API returned HTTP {response.status_code} for {path}.")
        try:
            payload = response.json()
        except ValueError:
            raise ProxymaError(f"Proxyma API returned an invalid answer for {path}.") from None
        result = payload.get("result", payload) if isinstance(payload, dict) else payload
        if isinstance(result, dict):
            status = result.get("status")
            if isinstance(status, int) and status >= 400:
                raise ProxymaError(
                    f"Proxyma API error {status} for {path}: {str(result.get('message', ''))[:150]}"
                )
        return result

    def package_keys(self):
        keys = []
        for record in _records(self._call("GET", "/api/reseller/get/packages")):
            status = str(_field(record, "status", "state") or "").lower()
            if status in _INACTIVE_STATUSES or record.get("is_active") is False:
                continue
            key = _field(record, "package_key", "packageKey", "key")
            if isinstance(key, str):
                keys.append(key)
        return keys

    def lists(self, package_key):
        return _records(
            self._call("GET", "/api/reseller/get/lists", params={"package_key": package_key})
        )

    def list_content(self, package_key, list_id, list_name):
        return self._call(
            "GET",
            "/api/reseller/get/proxy",
            params={"package_key": package_key, "list_id": list_id, "list_name": list_name},
        )

    def create_list(self, package_key, name, country=""):
        body = {
            "package_key": package_key,
            "list_name": name,
            "list_login": f"pap{secrets.token_hex(5)}",
            "rotation_period": settings.PROXYMA_ROTATION_PERIOD,
            "format": 1,
        }
        if country:
            body.update(location_preset="custom", country_code=country)
        else:
            body["location_preset"] = "world-mix"
        return self._call(
            "POST", "/api/reseller/create/proxy", params={"package_key": package_key}, json=body
        )

    def list_credentials(self, package_key, record):
        """The list's login and password with all of its ports, or None."""
        list_id = _field(record, *_ID_FIELDS)
        list_name = _field(record, *_NAME_FIELDS)
        if list_id is None or list_name is None:
            return None
        found, ports = None, []
        for line in _strings(self.list_content(package_key, list_id, list_name)):
            credentials = proxyma_credentials(line.strip())
            if credentials is None:
                continue
            if found is None:
                found = credentials
            if credentials.key == found.key:
                ports.append(credentials.port)
        if found is None:
            return None
        return ProxymaCredentials(
            found.login,
            found.password,
            found.host,
            min(ports),
            source=f"Proxyma API, list {list_name}",
            ports=tuple(sorted(set(ports))),
        )

    def country_list(self, package_key, country):
        """Credentials of the list kept for ``country``, created when missing."""
        name = f"{LIST_PREFIX}{(country or 'any').lower()}"
        record = next((r for r in self.lists(package_key) if _field(r, *_NAME_FIELDS) == name), None)
        if record is None:
            self.create_list(package_key, name, country)
            record = next(
                (r for r in self.lists(package_key) if _field(r, *_NAME_FIELDS) == name), None
            )
            if record is None:
                raise ProxymaError(f"Proxyma did not create the list {name}.")
        credentials = self.list_credentials(package_key, record)
        if credentials is None:
            raise ProxymaError(f"Proxyma list {name} has no proxies yet.")
        return credentials


def api_credentials(country=""):
    """The API list for ``country``: ([credentials], "") or ([], why not)."""
    if not settings.PROXYMA_API_KEY:
        return [], ""
    client = ProxymaClient(settings.PROXYMA_API_KEY, settings.PROXYMA_API_URL)
    try:
        package_keys = (
            [settings.PROXYMA_PACKAGE_KEY] if settings.PROXYMA_PACKAGE_KEY else client.package_keys()
        )
        if not package_keys:
            return [], "Proxyma has no active package."
        return [client.country_list(package_keys[0], country)], ""
    except ProxymaError as exc:
        logger.warning("Proxyma API: %s", exc)
        return [], str(exc)


def stored_credentials(account):
    """Proxyma lists the accounts already use (this one first), one entry per list."""
    others = (
        PinterestAccount.objects.filter(is_active=True, proxy__icontains=PROXYMA_DOMAIN)
        .exclude(pk=account.pk)
        .order_by("pk")
    )
    unique = {}
    for other in [account, *others]:
        credentials = proxyma_credentials(other.proxy, source=f"account {other.name}")
        if credentials:
            unique.setdefault(credentials.key, credentials)
    return list(unique.values())


# --- Countries ---------------------------------------------------------------

def ip_country(ip):
    """ISO country code of a public IP ("" when unknown); cached for a day."""
    if not ip:
        return ""
    key = f"proxy-ip-country:{ip}"
    cached = cache.get(key)
    if cached is not None:
        return cached
    country = ""
    lookups = (
        (f"https://ipinfo.io/{ip}/country", lambda response: response.text.strip()),
        (
            f"http://ip-api.com/json/{ip}?fields=countryCode",
            lambda response: response.json().get("countryCode", ""),
        ),
    )
    for url, parse in lookups:
        try:
            response = requests.get(url, timeout=GEO_TIMEOUT)
            value = parse(response) if response.status_code == 200 else ""
        except (requests.RequestException, ValueError, AttributeError):
            continue
        if isinstance(value, str) and re.fullmatch(r"[A-Z]{2}", value):
            country = value
            break
    cache.set(key, country, GEO_CACHE_SECONDS if country else 600)
    return country


def proxy_host_country(proxy):
    """Country of a static proxy's host: for such proxies it is the exit IP."""
    try:
        host = urlsplit(normalize_proxy(proxy)).hostname
    except (ProxyFormatError, ValueError):
        return ""
    if not host or is_proxyma_host(host):
        return ""  # A gateway: its address says nothing about the exit IP.
    try:
        address = socket.gethostbyname(host.strip("[]"))
    except OSError:
        return ""
    return ip_country(address)


def target_country(account):
    """The country the replacement proxy should exit from ("" = any)."""
    allowed = settings.PROXYMA_COUNTRIES
    fallback = settings.PROXYMA_COUNTRY
    country = account.proxy_country or proxy_host_country(account.proxy)
    if not allowed:
        return country or fallback
    if country in allowed:
        return country
    if country in EUROPE and "GB" in allowed:
        return "GB"
    return fallback if fallback in allowed else allowed[0]


# --- Checking and replacing ---------------------------------------------------

def probe_proxy(proxy, attempts=PROXY_CHECK_ATTEMPTS):
    """(exit IP, "") for a working proxy, (None, reason) for a dead one."""
    message = ""
    for attempt in range(attempts):
        if attempt:
            sleep(PROXY_CHECK_PAUSE_SECONDS)
        try:
            return proxy_exit_ip(proxy, timeout=PROXY_CHECK_TIMEOUT), ""
        except PinterestServiceError as exc:
            message = exc.message
    return None, message


def ips_in_use(account):
    """Exit IPs of the other accounts, to give every account an IP of its own."""
    return set(
        PinterestAccount.objects.exclude(pk=account.pk)
        .exclude(proxy_ip="")
        .values_list("proxy_ip", flat=True)
    )


def ports_in_use(account, credentials):
    """Ports of the same Proxyma list that other accounts use."""
    ports = set()
    for other in PinterestAccount.objects.exclude(pk=account.pk).filter(
        proxy__icontains=PROXYMA_DOMAIN
    ):
        theirs = proxyma_credentials(other.proxy)
        if theirs and theirs.key == credentials.key:
            ports.add(theirs.port)
    return ports


def find_free_port(account, credentials, country, used_ips):
    """
    Walks the free ports of one list. Returns (best, rank): the first port with
    a free IP in ``country`` ends the walk; otherwise the best fallback seen.
    """
    auth_failure = describe_proxy_failure("HTTP 407")
    taken = ports_in_use(account, credentials)
    best, best_rank = None, None
    dead = foreign = 0
    for port in credentials.candidate_ports():
        if port in taken:
            continue
        proxy = credentials.proxy_url(port)
        ip, message = probe_proxy(proxy, attempts=1)
        if ip is None:
            if message == auth_failure:
                break  # Another port will not fix wrong credentials.
            dead += 1
            if dead >= DEAD_PORTS_PER_LIST:
                break
            continue
        dead = 0
        unique = ip not in used_ips
        if not unique and not settings.PROXY_ALLOW_SHARED_IP:
            continue
        exit_country = ip_country(ip)
        rank = (not country or exit_country == country, unique)
        if best_rank is None or rank > best_rank:
            best, best_rank = (proxy, ip, exit_country, credentials), rank
        if rank == (True, True):
            break
        if not rank[0]:
            foreign += 1
            if foreign >= FOREIGN_PORTS_PER_LIST:
                break  # The list is in another country.
    return best, best_rank


def find_working_proxy(account, country=""):
    """
    (proxy URL, exit IP, exit country, credentials) of the best free Proxyma
    port, or None; plus why the API could not help ("" when it was not needed).
    Lists the accounts already use come first; the API list for the country
    is reached only when they have no free IP in that country.
    """
    used_ips = ips_in_use(account)
    best, best_rank = None, None
    for credentials in stored_credentials(account):
        found, rank = find_free_port(account, credentials, country, used_ips)
        if found and (best_rank is None or rank > best_rank):
            best, best_rank = found, rank
        if best_rank == (True, True):
            return best, ""
    api_lists, api_error = api_credentials(country)
    for credentials in api_lists:
        found, rank = find_free_port(account, credentials, country, used_ips)
        if found and (best_rank is None or rank > best_rank):
            best, best_rank = found, rank
    return best, api_error


def _store(account, **fields):
    PinterestAccount.objects.filter(pk=account.pk).update(**fields)
    for name, value in fields.items():
        setattr(account, name, value)


def _alert_failure(account, message):
    from .monitoring import _send_transition_alert

    _send_transition_alert(
        f"proxy-replace:{account.pk}",
        f"Проксі акаунта {account.name}",
        message,
        True,
    )


def _resolve_failure_alert(account):
    from .models import SystemAlertState
    from .monitoring import _send_transition_alert

    key = f"proxy-replace:{account.pk}"
    if SystemAlertState.objects.filter(key=key, is_active=True).exists():
        _send_transition_alert(key, f"Проксі акаунта {account.name}", "Проксі знову працює.", False)


def accounts_sharing_ip(account, ip):
    """Other accounts whose last check exited from the same IP, oldest first."""
    if not ip:
        return []
    return list(
        PinterestAccount.objects.filter(proxy_ip=ip).exclude(pk=account.pk).order_by("pk")
    )


def _replace(account, old_proxy, reason):
    """
    Puts the best free Proxyma port on the account. Returns (result, "") or
    (None, why) when no candidate works.
    """
    country = target_country(account)
    found, api_error = find_working_proxy(account, country)
    if found is None:
        why = api_error or (
            "Жоден проксі Proxyma не дав робочого IP, якого ще немає в інших акаунтів. "
            "Додайте PROXYMA_API_KEY або окремі списки Proxyma для акаунтів."
            if stored_credentials(account) or settings.PROXYMA_API_KEY
            else "Немає даних Proxyma: вкажіть PROXYMA_API_KEY."
        )
        return None, why

    new_proxy, new_ip, new_country, credentials = found
    now = timezone.now()
    with transaction.atomic():
        # Never overwrite a proxy someone changed while we were checking.
        updated = PinterestAccount.objects.filter(pk=account.pk, proxy=old_proxy).update(
            proxy=new_proxy,
            proxy_checked_at=now,
            proxy_replaced_at=now,
            proxy_error="",
            proxy_ip=new_ip,
            proxy_country=new_country,
            updated_at=now,
        )
    account.refresh_from_db()
    if not updated:
        return ProxyCheckResult("changed"), ""
    port = urlsplit(new_proxy).port
    logger.warning(
        "Replaced the proxy of account %s (%s) with Proxyma port %s (%s): %s",
        account.pk,
        account.name,
        port,
        credentials.source,
        reason,
    )
    sharing = [other.name for other in accounts_sharing_ip(account, new_ip)]
    shared_note = (
        f"\n⚠️ Цей IP також у акаунтів: {escape(', '.join(sharing))}."
        if sharing
        else ""
    )
    country_note = (
        f"\n⚠️ Країна IP {escape(new_country or '?')} замість {escape(country)}: "
        "Proxyma не дала вільного IP у потрібній країні."
        if country and new_country != country
        else ""
    )
    send_telegram_alert(
        f"🔁 <b>Проксі акаунта {escape(account.name)} замінено</b>\n"
        f"Причина: {escape(reason)}\n"
        f"Новий: Proxyma ({escape(credentials.source)}, порт {port}), "
        f"IP {escape(new_ip or '?')} ({escape(new_country or '?')})"
        + shared_note
        + country_note
    )
    _resolve_failure_alert(account)
    message = f"{credentials.source}, port {port}"
    if sharing:
        message += f"; IP shared with {', '.join(sharing)}"
    if country and new_country != country:
        message += f"; country {new_country or '?'} instead of {country}"
    return ProxyCheckResult("replaced", new_ip, message), ""


def check_account_proxy(account, replace=None):
    """
    Checks the account proxy. A dead one is replaced; a working one whose IP an
    older account already uses is moved to a free IP when one can be found
    (unless shared IPs are allowed).
    """
    replace = settings.PROXY_AUTO_REPLACE if replace is None else replace
    old_proxy = account.proxy
    ip, error = probe_proxy(old_proxy)
    now = timezone.now()
    if ip is not None:
        country = account.proxy_country
        if ip != account.proxy_ip or not country:
            country = ip_country(ip) or country
        _store(account, proxy_checked_at=now, proxy_error="", proxy_ip=ip, proxy_country=country)
        sharing = accounts_sharing_ip(account, ip)
        # The oldest account keeps a shared IP; the others look for their own.
        if not sharing or settings.PROXY_ALLOW_SHARED_IP or sharing[0].pk > account.pk:
            _resolve_failure_alert(account)
            return ProxyCheckResult("ok", ip)
        names = ", ".join(other.name for other in sharing)
        reason = f"IP {ip} уже використовує акаунт {names}."
        if replace:
            result, why = _replace(account, old_proxy, reason)
            if result is not None:
                return result
        else:
            why = "автозаміну вимкнено (PROXY_AUTO_REPLACE)."
        message = f"{reason} Проксі працює, але окремого IP не знайдено: {why}"
        _alert_failure(account, message)
        return ProxyCheckResult("shared", ip, message)

    logger.warning("Proxy of account %s does not work: %s", account.pk, error)
    if not replace:
        _store(account, proxy_checked_at=now, proxy_error=error[:255])
        return ProxyCheckResult("dead", message=error)

    result, why = _replace(account, old_proxy, f"старий не працював: {error}")
    if result is not None:
        return result
    message = f"{error} Автозаміна не вдалася: {why}"
    _store(account, proxy_checked_at=timezone.now(), proxy_error=message[:255])
    _alert_failure(account, message)
    return ProxyCheckResult("dead", message=message)


def request_proxy_check(account, force=False):
    """Queues a proxy check; without force at most once per PROXY_CHECK_THROTTLE."""
    now = timezone.now()
    accounts = PinterestAccount.objects.filter(pk=account.pk)
    if not force:
        accounts = accounts.filter(
            Q(proxy_checked_at__isnull=True) | Q(proxy_checked_at__lt=now - PROXY_CHECK_THROTTLE)
        )
    if not accounts.update(proxy_checked_at=now):
        return False
    account_id = account.pk
    transaction.on_commit(lambda: _enqueue_check(account_id))
    return True


def _enqueue_check(account_id):
    from .tasks import check_account_proxy_task

    try:
        check_account_proxy_task.delay(account_id)
    except Exception:
        logger.error("Could not queue a proxy check for account %s.", account_id)
