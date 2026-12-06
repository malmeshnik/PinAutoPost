from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.contrib import admin
from django.contrib.auth.models import User
from django_celery_beat.models import (
    ClockedSchedule,
    CrontabSchedule,
    IntervalSchedule,
    PeriodicTask,
    SolarSchedule,
)
from pinterest_app.models import (
    PinterestAccount,
    PinterestBoard,
    PinPublishTask,
    SystemAlertState,
)
from pinterest_app.monitoring import (
    HEALTH_SNAPSHOT_KEY,
    _check_database_alert,
    _probe_beat,
    check_and_alert_system_health,
    save_health_snapshot,
)
from pinterest_app.cookies import CookieFormatError, normalize_cookies
from pinterest_app.proxies import ProxyFormatError, normalize_proxy
from pinterest_app.serializers import PinPublishSerializer
from pinterest_app.services import (
    PinterestServiceError,
    check_proxy,
    extract_base_url,
    get_session_and_csrf,
    publish_pin_for_task,
    refresh_boards,
)
from pinterest_app.proxy_rotation import (
    check_account_proxy,
    proxyma_credentials,
    request_proxy_check,
    target_country,
)
from pinterest_app.services import describe_proxy_failure
from pinterest_app.tasks import (
    check_all_account_proxies_task,
    publish_pin_task,
    refresh_all_accounts_boards_task,
)
from rest_framework.test import APIClient
from rest_framework import status
from unittest.mock import Mock, patch
from datetime import timedelta
from django.utils import timezone
import uuid


class BaseURLExtractionTests(TestCase):
    def test_extract_base_url_from_dict_with_url(self):
        """Test extracting base URL from cookies dict with url field"""
        cookies = {
            "url": "https://ru.pinterest.com",
            "cookies": [{"name": "test", "value": "123"}]
        }
        base_url = extract_base_url(cookies)
        self.assertEqual(base_url, "ru.pinterest.com")

    def test_extract_base_url_from_dict_with_www(self):
        """Test extracting base URL from www.pinterest.com"""
        cookies = {
            "url": "https://www.pinterest.com",
            "cookies": [{"name": "test", "value": "123"}]
        }
        base_url = extract_base_url(cookies)
        self.assertEqual(base_url, "www.pinterest.com")

    def test_extract_base_url_default_for_list(self):
        """Test that list format returns default www.pinterest.com"""
        cookies = [{"name": "test", "value": "123"}]
        base_url = extract_base_url(cookies)
        self.assertEqual(base_url, "www.pinterest.com")

    def test_extract_base_url_default_for_dict_without_url(self):
        """Test that dict without url field returns default"""
        cookies = {"cookies": [{"name": "test", "value": "123"}]}
        base_url = extract_base_url(cookies)
        self.assertEqual(base_url, "www.pinterest.com")

    def test_extract_base_url_handles_invalid_url(self):
        cookies = {"url": "http://127.0.0.1/admin", "cookies": []}
        with self.assertRaises(ValueError):
            extract_base_url(cookies)


class CookieNormalizationTests(TestCase):
    NOW = 1_800_000_000

    def test_extension_export_is_filtered_deduplicated_and_trimmed(self):
        exported = [
            {
                "name": "csrftoken", "value": "old", "domain": ".pinterest.com",
                "path": "/", "hostOnly": False, "httpOnly": False, "secure": True,
                "sameSite": "lax", "storeId": "0", "expirationDate": self.NOW + 100.5,
            },
            {"name": "csrftoken", "value": "new", "domain": ".pinterest.com", "path": "/"},
            {"name": "_pinterest_sess", "value": "sess", "domain": ".pinterest.com"},
            {"name": "_auth", "value": "1", "domain": ".pinterest.com",
             "expirationDate": self.NOW - 1},
            {"name": "NID", "value": "x", "domain": ".google.com"},
        ]

        result = normalize_cookies(exported, now=self.NOW)

        self.assertEqual(result["url"], "https://www.pinterest.com")
        self.assertEqual(
            result["cookies"],
            [
                {"name": "_pinterest_sess", "value": "sess",
                 "domain": ".pinterest.com", "path": "/"},
                {"name": "csrftoken", "value": "new",
                 "domain": ".pinterest.com", "path": "/"},
            ],
        )

    def test_header_string_and_url_object(self):
        result = normalize_cookies(
            {
                "url": "https://ru.pinterest.com/some/page/",
                "cookies": "csrftoken=abc; _pinterest_sess=a=b=c",
            },
            now=self.NOW,
        )
        self.assertEqual(result["url"], "https://ru.pinterest.com")
        values = {c["name"]: c["value"] for c in result["cookies"]}
        self.assertEqual(values, {"csrftoken": "abc", "_pinterest_sess": "a=b=c"})

    def test_netscape_and_json_string_formats(self):
        netscape = (
            "# Netscape HTTP Cookie File\n"
            f".pinterest.com\tTRUE\t/\tTRUE\t{self.NOW + 60}\tcsrftoken\tabc\n"
            "#HttpOnly_.pinterest.com\tTRUE\t/\tTRUE\t0\t_pinterest_sess\tsess\n"
            ".example.com\tTRUE\t/\tFALSE\t0\tother\tx\n"
        )
        result = normalize_cookies(netscape, now=self.NOW)
        self.assertEqual(
            {c["name"] for c in result["cookies"]}, {"csrftoken", "_pinterest_sess"}
        )
        csrf = next(c for c in result["cookies"] if c["name"] == "csrftoken")
        self.assertEqual(csrf["expires"], self.NOW + 60)

        json_string = '[{"name":"csrftoken","value":"a"},{"name":"_pinterest_sess","value":"b"}]'
        self.assertEqual(len(normalize_cookies(json_string)["cookies"]), 2)

    def test_missing_login_cookies_are_reported(self):
        with self.assertRaisesMessage(CookieFormatError, "_pinterest_sess"):
            normalize_cookies([{"name": "csrftoken", "value": "a"}])
        with self.assertRaises(CookieFormatError):
            normalize_cookies({"url": "https://evil.example", "cookies": [
                {"name": "csrftoken", "value": "a"},
                {"name": "_pinterest_sess", "value": "b"},
            ]})

    def test_normalized_cookies_work_for_publishing_session(self):
        user = User.objects.create_user(username="cookie-user", password="pw")
        account = PinterestAccount.objects.create(
            user=user,
            name="normalized",
            cookies=normalize_cookies(
                {"url": "https://ru.pinterest.com", "cookies": "csrftoken=t; _pinterest_sess=s"}
            ),
            proxy="http://proxy.example:8080",
        )
        session, csrf_token, base_url = get_session_and_csrf(account)
        session.close()
        self.assertEqual(csrf_token, "t")
        self.assertEqual(base_url, "ru.pinterest.com")


class AccountApiTests(TestCase):
    COOKIES = [
        {"name": "csrftoken", "value": "csrf", "domain": ".pinterest.com", "path": "/"},
        {"name": "_pinterest_sess", "value": "sess", "domain": ".pinterest.com"},
        {"name": "NID", "value": "x", "domain": ".google.com"},
    ]

    def setUp(self):
        self.user = User.objects.create_user(username="api-user", password="api-pass-123")

    def _token_client(self):
        response = APIClient().post(
            "/api/v1/auth/token/",
            {"username": "api-user", "password": "api-pass-123"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {response.data['token']}")
        return client

    def test_token_is_required_and_wrong_password_is_rejected(self):
        response = APIClient().post("/api/v1/accounts/", {}, format="json")
        self.assertIn(
            response.status_code,
            {status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN},
        )
        response = APIClient().post(
            "/api/v1/auth/token/",
            {"username": "api-user", "password": "wrong"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_create_account_with_token_normalizes_cookies_and_returns_boards(self):
        def fake_refresh(account, deadline=None):
            PinterestBoard.objects.create(
                account=account, board_id="b1", name="Recipes", url="/recipes/"
            )
            return 1

        with patch("pinterest_app.views.check_proxy"), patch(
            "pinterest_app.views.refresh_boards", side_effect=fake_refresh
        ):
            response = self._token_client().post(
                "/api/v1/accounts/",
                {
                    "name": "Kitchen",
                    "cookies": self.COOKIES,
                    "proxy": " http://user:pass@proxy.example:8080 ",
                },
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["boards"][0]["board_id"], "b1")
        self.assertIn("/api/v1/publish/", response.data["webhook_url"])
        self.assertNotIn("cookies", response.data)
        account = PinterestAccount.objects.get(name="Kitchen")
        self.assertEqual(account.user, self.user)
        self.assertEqual(account.proxy, "http://user:pass@proxy.example:8080")
        self.assertEqual(account.cookies["url"], "https://www.pinterest.com")
        self.assertEqual(
            [c["name"] for c in account.cookies["cookies"]],
            ["_pinterest_sess", "csrftoken"],
        )

    def test_create_account_accepts_provider_proxy_format_and_type(self):
        with patch("pinterest_app.views.check_proxy") as check_proxy_mock, patch(
            "pinterest_app.views.refresh_boards", return_value=1
        ):
            response = self._token_client().post(
                "/api/v1/accounts/",
                {
                    "name": "Garden",
                    "cookies": self.COOKIES,
                    "proxy": "10.1.2.3:8000:login:secret",
                    "proxy_type": "socks5",
                },
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        check_proxy_mock.assert_called_once_with("socks5://login:secret@10.1.2.3:8000")
        self.assertEqual(
            PinterestAccount.objects.get(name="Garden").proxy,
            "socks5://login:secret@10.1.2.3:8000",
        )

    def test_create_account_rejects_bad_proxy_without_echoing_it(self):
        with patch("pinterest_app.views.check_proxy") as check_proxy_mock:
            response = self._token_client().post(
                "/api/v1/accounts/",
                {"name": "Bad", "cookies": self.COOKIES, "proxy": "login:secret"},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("proxy", response.data)
        self.assertNotIn("secret", str(response.data))
        check_proxy_mock.assert_not_called()

    def test_rejected_cookies_do_not_leave_an_account_behind(self):
        with patch("pinterest_app.views.check_proxy"), patch(
            "pinterest_app.views.refresh_boards",
            side_effect=PinterestServiceError("auth_error", "expired"),
        ):
            response = self._token_client().post(
                "/api/v1/accounts/",
                {"name": "Expired", "cookies": self.COOKIES, "proxy": "http://p.example:1"},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["account"]["error"], "auth_error")
        self.assertIn("not saved", str(response.data["account"]["message"]))
        self.assertFalse(PinterestAccount.objects.exists())

    def test_invalid_cookie_format_is_rejected_before_network(self):
        with patch("pinterest_app.views.check_proxy") as check_proxy_mock:
            response = self._token_client().post(
                "/api/v1/accounts/",
                {"name": "Bad", "cookies": [{"name": "csrftoken", "value": "a"}],
                 "proxy": "http://p.example:1"},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("cookies", response.data)
        check_proxy_mock.assert_not_called()


class ProxyNormalizationTests(TestCase):
    def test_supported_formats(self):
        cases = [
            ("10.0.0.1:8000:user:secret", None, "http://user:secret@10.0.0.1:8000"),
            ("10.0.0.1:8000:user:secret", "socks5", "socks5://user:secret@10.0.0.1:8000"),
            ("user:secret:10.0.0.1:8000", None, "http://user:secret@10.0.0.1:8000"),
            ("user:secret@proxy.example:3128", None, "http://user:secret@proxy.example:3128"),
            ("proxy.example:3128", "socks5h", "socks5h://proxy.example:3128"),
            (" socks5://u:p%40@proxy.example:1080 ", None, "socks5://u:p%40@proxy.example:1080"),
            ("http://u:p@proxy.example:1080", "socks5", "socks5://u:p@proxy.example:1080"),
            ("10.0.0.1:8000:user:pa:ss", None, "http://user:pa%3Ass@10.0.0.1:8000"),
        ]
        for raw, proxy_type, expected in cases:
            with self.subTest(raw=raw, proxy_type=proxy_type):
                self.assertEqual(normalize_proxy(raw, proxy_type), expected)

    def test_invalid_proxies_do_not_leak_credentials(self):
        for raw in (
            "10.0.0.1:99999:user:secret",
            "ftp://user:secret@host:21",
            "user:secret",
            "http://user:secret@host",
            "",
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(ProxyFormatError) as context:
                    normalize_proxy(raw)
                self.assertNotIn("secret", str(context.exception))


class AdminCreateTests(TestCase):
    INLINE_MANAGEMENT = {
        "boards-TOTAL_FORMS": "0",
        "boards-INITIAL_FORMS": "0",
        "boards-MIN_NUM_FORMS": "0",
        "boards-MAX_NUM_FORMS": "1000",
    }

    def setUp(self):
        from django.urls import reverse

        self.reverse = reverse
        self.admin_user = User.objects.create_superuser(username="root", password="pw")
        self.client = Client()
        self.client.force_login(self.admin_user)

    def _account_payload(self, **overrides):
        payload = {
            "name": "kitchen_pins",
            "user": str(self.admin_user.pk),
            "proxy_type": "socks5",
            "proxy": "10.1.2.3:8000:login:p@ss:word",
            "cookies_input": "csrftoken=abc; _pinterest_sess=sess; other=1",
            **self.INLINE_MANAGEMENT,
        }
        payload.update(overrides)
        return payload

    def test_admin_can_add_account_with_normalized_cookies_and_boards(self):
        with patch("pinterest_app.forms.check_proxy"), patch(
            "pinterest_app.forms.fetch_boards",
            return_value=[{"board_id": "b1", "name": "Recipes", "url": "/recipes/"}],
        ):
            response = self.client.post(
                self.reverse("admin:pinterest_app_pinterestaccount_add"),
                self._account_payload(),
            )

        self.assertEqual(response.status_code, 302)
        account = PinterestAccount.objects.get(name="kitchen_pins")
        self.assertTrue(account.is_active)
        self.assertEqual(account.proxy, "socks5://login:p%40ss%3Aword@10.1.2.3:8000")
        self.assertEqual(
            {c["name"] for c in account.cookies["cookies"]},
            {"csrftoken", "_pinterest_sess", "other"},
        )
        self.assertEqual(list(account.boards.values_list("board_id", flat=True)), ["b1"])

    def test_admin_account_with_rejected_cookies_is_not_saved(self):
        with patch("pinterest_app.forms.check_proxy"), patch(
            "pinterest_app.forms.fetch_boards",
            side_effect=PinterestServiceError("auth_error", "expired"),
        ):
            response = self.client.post(
                self.reverse("admin:pinterest_app_pinterestaccount_add"),
                self._account_payload(),
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn("cookies_input", response.context["adminform"].form.errors)
        self.assertFalse(PinterestAccount.objects.exists())

    def test_admin_account_add_page_renders(self):
        response = self.client.get(self.reverse("admin:pinterest_app_pinterestaccount_add"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="cookies_input"')

    def test_admin_can_add_publish_task_and_it_is_queued_after_commit(self):
        account = PinterestAccount.objects.create(
            user=self.admin_user,
            name="kitchen_pins",
            cookies=[{"name": "csrftoken", "value": "x"}],
            proxy="http://proxy.example:8080",
        )
        board = PinterestBoard.objects.create(
            account=account, board_id="b1", name="Recipes", url="/recipes/"
        )
        add_url = self.reverse("admin:pinterest_app_pinpublishtask_add")
        self.assertContains(self.client.get(add_url), "kitchen_pins → Recipes")

        with patch("pinterest_app.admin.publish_pin_task.delay") as delay_mock:
            delay_mock.return_value.id = "celery-admin"
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    add_url,
                    {
                        "board": str(board.pk),
                        "title": "Soup",
                        "description": "",
                        "link": "",
                        "image_url": "https://image.example/soup.jpg",
                    },
                )

        self.assertEqual(response.status_code, 302)
        task = PinPublishTask.objects.get()
        self.assertEqual(task.account, account)
        self.assertEqual(task.board_id, "b1")
        self.assertTrue(task.idempotency_key.startswith("admin:"))
        delay_mock.assert_called_once_with(task.id)
        task.refresh_from_db()
        self.assertEqual(task.celery_task_id, "celery-admin")

        change = self.client.get(
            self.reverse("admin:pinterest_app_pinpublishtask_change", args=[task.pk])
        )
        self.assertEqual(change.status_code, 200)


class ProxyDiagnosticTests(TestCase):
    def test_socks_authentication_failure_has_actionable_safe_message(self):
        with patch(
            "pinterest_app.services.curl_requests.get",
            side_effect=RuntimeError(
                "User was rejected by the SOCKS5 server; user=private password=secret"
            ),
        ):
            with self.assertRaises(PinterestServiceError) as context:
                check_proxy("socks5://private:secret@proxy.example:1080")

        self.assertEqual(context.exception.code, "proxy_error")
        self.assertIn("логін і пароль", context.exception.message)
        self.assertIn("закодуйте їх для URL", context.exception.message)
        self.assertNotIn("private", context.exception.message)
        self.assertNotIn("secret", context.exception.message)

    def test_proxy_timeout_message_suggests_checks(self):
        with patch(
            "pinterest_app.services.curl_requests.get",
            side_effect=RuntimeError("Connection timed out"),
        ):
            with self.assertRaises(PinterestServiceError) as context:
                check_proxy("http://proxy.example:8080")

        self.assertIn("очікування відповіді проксі", context.exception.message)
        self.assertIn("hostname і порт", context.exception.message)

    def test_proxy_http_407_is_reported_as_authentication_failure(self):
        response = Mock(status_code=407)
        with patch("pinterest_app.services.curl_requests.get", return_value=response):
            with self.assertRaises(PinterestServiceError) as context:
                check_proxy("http://proxy.example:8080")

        self.assertIn("відхилив авторизацію", context.exception.message)

    def test_proxy_connection_refused_suggests_endpoint_checks(self):
        with patch(
            "pinterest_app.services.curl_requests.get",
            side_effect=RuntimeError("Connection refused"),
        ):
            with self.assertRaises(PinterestServiceError) as context:
                check_proxy("socks5://proxy.example:1080")

        self.assertIn("Не вдалося підключитися до проксі", context.exception.message)
        self.assertIn("порт і тип проксі", context.exception.message)


class MonitoringAlertTests(TestCase):
    def test_database_alert_is_throttled_and_sends_recovery(self):
        redis_client = Mock()
        redis_client.set.side_effect = [True, None]
        redis_client.get.return_value = b"1"

        with patch(
            "pinterest_app.monitoring.redis.Redis.from_url",
            return_value=redis_client,
        ), patch(
            "pinterest_app.monitoring.send_telegram_alert", return_value=True
        ) as send_alert:
            _check_database_alert(database_ok=False, redis_ok=True)
            _check_database_alert(database_ok=False, redis_ok=True)
            _check_database_alert(database_ok=True, redis_ok=True)

        self.assertEqual(send_alert.call_count, 2)
        self.assertIn("не може підключитися", send_alert.call_args_list[0].args[0])
        self.assertIn("відновлено", send_alert.call_args_list[1].args[0])
        redis_client.delete.assert_called_once()


class AdminRegistrationTests(TestCase):
    def test_celery_beat_models_are_hidden_from_admin(self):
        beat_models = (
            PeriodicTask,
            IntervalSchedule,
            CrontabSchedule,
            SolarSchedule,
            ClockedSchedule,
        )

        for model in beat_models:
            with self.subTest(model=model.__name__):
                self.assertFalse(admin.site.is_registered(model))

    def test_admin_index_renders_monitoring_dashboard(self):
        from django.urls import reverse

        user = User.objects.create_superuser(
            username="dashboard-admin",
            password="test-password",
        )
        client = Client()
        self.assertTrue(client.login(username=user.username, password="test-password"))

        save_health_snapshot(
            [
                {"name": "Database", "ok": True, "detail": "PostgreSQL connection"},
                {"name": "Redis", "ok": False, "detail": "Celery broker connection"},
                {"name": "Celery workers", "ok": True, "detail": "ping"},
                {"name": "Celery beat", "ok": None, "detail": "heartbeat"},
            ]
        )
        with patch("pinterest_app.monitoring.get_system_health") as probe_mock:
            response = client.get(reverse("admin:index"))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTemplateUsed(response, "admin/dashboard.html")
        probe_mock.assert_not_called()
        dashboard = response.context["dashboard"]
        self.assertEqual(
            [component["state"] for component in dashboard["health"]],
            ["ok", "issue", "ok", "unknown"],
        )
        self.assertFalse(dashboard["health_stale"])
        self.assertEqual(dashboard["health_issues"], 1)

    def test_dashboard_marks_health_unknown_when_monitor_stops_reporting(self):
        from django.urls import reverse

        user = User.objects.create_superuser(username="stale-admin", password="pw")
        client = Client()
        client.force_login(user)
        SystemAlertState.objects.create(
            key=HEALTH_SNAPSHOT_KEY,
            payload={
                "checked_at": (timezone.now() - timedelta(minutes=10)).isoformat(),
                "components": [{"name": "Redis", "ok": True, "detail": "broker"}],
            },
        )

        response = client.get(reverse("admin:index"))

        dashboard = response.context["dashboard"]
        self.assertTrue(dashboard["health_stale"])
        self.assertEqual(dashboard["health"][1]["state"], "unknown")


class HealthDebounceTests(TestCase):
    def test_single_failed_check_does_not_alert(self):
        def services(workers_ok):
            return [
                {"name": "Database", "ok": True, "detail": "db"},
                {"name": "Redis", "ok": True, "detail": "redis"},
                {"name": "Celery workers", "ok": workers_ok, "detail": "ping"},
            ]

        with patch(
            "pinterest_app.monitoring._check_database_alert"
        ), patch(
            "pinterest_app.monitoring.send_telegram_alert", return_value=True
        ) as send_alert, patch(
            "pinterest_app.monitoring.get_system_health",
            side_effect=[services(False), services(True), services(False), services(False)],
        ):
            check_and_alert_system_health()
            snapshot = SystemAlertState.objects.get(key=HEALTH_SNAPSHOT_KEY).payload
            self.assertIsNone(snapshot["components"][2]["ok"])
            check_and_alert_system_health()
            check_and_alert_system_health()
            send_alert.assert_not_called()

            check_and_alert_system_health()

        send_alert.assert_called_once()
        self.assertIn("Celery workers", send_alert.call_args.args[0])


class BeatHeartbeatTests(TestCase):
    def test_beat_probe_uses_heartbeat_age(self):
        client = Mock()
        with patch(
            "pinterest_app.monitoring.redis.Redis.from_url", return_value=client
        ):
            client.get.return_value = str(timezone.now().timestamp()).encode()
            self.assertTrue(_probe_beat())
            client.get.return_value = str(
                (timezone.now() - timedelta(minutes=5)).timestamp()
            ).encode()
            self.assertFalse(_probe_beat())
            client.get.return_value = None
            self.assertIsNone(_probe_beat())


class SessionCreationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='testuser', password='password')

    def test_get_session_extracts_csrf_token(self):
        """Test that CSRF token is extracted from cookies"""
        account = PinterestAccount.objects.create(
            user=self.user,
            name="Test Account",
            cookies={
                "url": "https://www.pinterest.com",
                "cookies": [
                    {"name": "csrftoken", "value": "test_csrf_123", "domain": ".pinterest.com", "path": "/"},
                    {"name": "_auth", "value": "1", "domain": ".pinterest.com", "path": "/"}
                ]
            },
            proxy="http://user:pass@proxy.example.com:8080"
        )

        session, csrf_token, base_url = get_session_and_csrf(account)
        self.assertEqual(csrf_token, "test_csrf_123")
        self.assertEqual(base_url, "www.pinterest.com")
        session.close()

    def test_refresh_boards_replaces_data_after_valid_api_response(self):
        account = PinterestAccount.objects.create(
            user=self.user,
            name="Test Account",
            cookies=[{"name": "csrftoken", "value": "csrf"}],
            proxy="http://proxy.example.com:8080",
        )
        PinterestBoard.objects.create(
            account=account, board_id="old", name="Old Board", url="/old/"
        )
        session = Mock()
        session.post.return_value.status_code = 200
        session.post.return_value.json.return_value = {
            "resource_response": {
                "data": [{"id": "new", "name": "New Board", "url": "/new/"}]
            }
        }
        with patch(
            "pinterest_app.services.get_session_and_csrf",
            return_value=(session, "csrf", "www.pinterest.com"),
        ):
            self.assertEqual(refresh_boards(account), 1)

        self.assertFalse(account.boards.filter(board_id="old").exists())
        self.assertEqual(account.boards.get().board_id, "new")

    def test_retryable_board_api_error_preserves_existing_data(self):
        account = PinterestAccount.objects.create(
            user=self.user,
            name="Test Account",
            cookies=[{"name": "csrftoken", "value": "csrf"}],
            proxy="http://proxy.example.com:8080",
        )
        existing_board = PinterestBoard.objects.create(
            account=account, board_id="old", name="Old Board", url="/old/"
        )
        session = Mock()
        session.post.return_value.status_code = 503
        with patch(
            "pinterest_app.services.get_session_and_csrf",
            return_value=(session, "csrf", "www.pinterest.com"),
        ):
            with self.assertRaises(PinterestServiceError) as context:
                refresh_boards(account)

        self.assertEqual(context.exception.code, "proxy_error")
        self.assertTrue(PinterestBoard.objects.filter(pk=existing_board.pk).exists())

    def test_get_session_handles_list_cookies(self):
        """Test that old list format cookies still work"""
        account = PinterestAccount.objects.create(
            user=self.user,
            name="Test Account",
            cookies=[
                {"name": "csrftoken", "value": "csrf_456", "domain": ".pinterest.com", "path": "/"}
            ],
            proxy="http://proxy.example.com:8080"
        )

        session, csrf_token, base_url = get_session_and_csrf(account)
        self.assertEqual(csrf_token, "csrf_456")
        self.assertEqual(base_url, "www.pinterest.com")
        session.close()


class PinterestAppTests(TestCase):
    def setUp(self):
        self.user1 = User.objects.create_user(username='user1', password='password')
        self.user2 = User.objects.create_user(username='user2', password='password')
        self.admin = User.objects.create_superuser(username='admin', password='password')

        self.acc1 = PinterestAccount.objects.create(
            user=self.user1,
            name="Acc 1",
            cookies=[{"name": "test", "value": "123"}],
            proxy="http://proxy1"
        )
        self.acc2 = PinterestAccount.objects.create(
            user=self.user2,
            name="Acc 2",
            cookies=[{"name": "test", "value": "456"}],
            proxy="http://proxy2"
        )

        self.board1 = PinterestBoard.objects.create(
            account=self.acc1,
            board_id="p1",
            name="Board 1",
            url="/b1/"
        )

    def test_multi_tenancy_api(self):
        client = APIClient()
        client.force_authenticate(user=self.user1)

        # User 1 should only see their own account
        response = client.get('/api/v1/accounts/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['name'], "Acc 1")
        self.assertNotIn("cookies", response.data[0])
        self.assertNotIn("proxy", response.data[0])

        # User 2 should only see their own
        client.force_authenticate(user=self.user2)
        response = client.get('/api/v1/accounts/')
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['name'], "Acc 2")

        # Admin should see everything
        client.force_authenticate(user=self.admin)
        response = client.get('/api/v1/accounts/')
        self.assertEqual(len(response.data), 2)

    def test_account_creation_returns_actionable_proxy_diagnostic(self):
        client = APIClient()
        client.force_authenticate(user=self.user1)
        message = "Проксі відхилив авторизацію. Перевірте логін і пароль."
        with patch(
            "pinterest_app.views.check_proxy",
            side_effect=PinterestServiceError("proxy_error", message),
        ):
            response = client.post(
                "/api/v1/accounts/",
                {
                    "name": "Proxy test",
                    "cookies": [
                        {"name": "csrftoken", "value": "csrf", "domain": ".pinterest.com"},
                        {"name": "_pinterest_sess", "value": "s", "domain": ".pinterest.com"},
                    ],
                    "proxy": "socks5://proxy.example:1080",
                },
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["proxy"], message)
        self.assertFalse(PinterestAccount.objects.filter(name="Proxy test").exists())

    def test_monitor_alerts_repeated_proxy_errors_once_and_notifies_recovery(self):
        for index in range(3):
            PinPublishTask.objects.create(
                account=self.acc1,
                image_url=f"https://image.example/{index}.jpg",
                board_id="p1",
                status="FAILED",
                error_json={"error": "proxy_error", "message": "Proxy unavailable."},
            )

        healthy_services = [
            {"name": name, "ok": True, "detail": "available"}
            for name in ("Database", "Redis", "Celery workers", "Celery beat")
        ]
        with patch(
            "pinterest_app.monitoring.get_system_health",
            return_value=healthy_services,
        ), patch(
            "pinterest_app.monitoring._check_database_alert"
        ), patch(
            "pinterest_app.monitoring.send_telegram_alert"
        ) as send_alert:
            check_and_alert_system_health()
            check_and_alert_system_health()

            self.assertEqual(send_alert.call_count, 1)
            self.assertIn("3 помилки", send_alert.call_args.args[0])
            self.assertNotIn("Proxy unavailable", send_alert.call_args.args[0])

            PinPublishTask.objects.update(updated_at=timezone.now() - timedelta(minutes=20))
            check_and_alert_system_health()

        self.assertEqual(send_alert.call_count, 2)
        self.assertIn("відновлено", send_alert.call_args.args[0])

    def test_webhook_returns_raw_pinterest_response_without_wait_parameters(self):
        client = APIClient()
        url = f'/api/v1/publish/{self.acc1.webhook_token}/'
        pinterest_response = Mock()
        pinterest_response.status_code = status.HTTP_200_OK
        pinterest_response.content = b'{"resource_response":{"data":{"id":"pin-123"}}}'
        pinterest_response.headers = {"content-type": "application/json"}
        pinterest_response.json.return_value = {
            "resource_response": {"data": {"id": "pin-123"}}
        }
        with patch(
            "pinterest_app.services.create_pin", return_value=pinterest_response
        ) as create_pin_mock, patch(
            "pinterest_app.services.check_proxy", return_value=True
        ), patch("pinterest_app.services.refresh_boards", return_value=1):
            response = client.post(
                url,
                {
                    "image_url": "https://image.example/image.jpg",
                    "board_name": "Board 1"
                },
                format='json',
                HTTP_IDEMPOTENCY_KEY="publish-test-1",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.content, pinterest_response.content)
        self.assertEqual(response["Content-Type"], "application/json")
        create_pin_mock.assert_called_once()
        task = PinPublishTask.objects.get()
        self.assertEqual(task.account, self.acc1)
        self.assertEqual(task.status, "SUCCESS")
        self.assertEqual(response["X-PinAutoPost-Task-ID"], str(task.id))
        self.assertIn(str(task.status_token), response["X-PinAutoPost-Status-URL"])

    def test_webhook_preserves_pinterest_error_response(self):
        client = APIClient()
        url = f'/api/v1/publish/{self.acc1.webhook_token}/'
        pinterest_response = Mock()
        pinterest_response.status_code = status.HTTP_400_BAD_REQUEST
        pinterest_response.content = b'{"resource_response":{"error":{"message":"Invalid board"}}}'
        pinterest_response.headers = {"content-type": "application/json"}
        pinterest_response.json.return_value = {
            "resource_response": {"error": {"message": "Invalid board"}}
        }
        with patch(
            "pinterest_app.services.create_pin", return_value=pinterest_response
        ), patch(
            "pinterest_app.services.check_proxy", return_value=True
        ), patch("pinterest_app.services.refresh_boards", return_value=1):
            response = client.post(
                url,
                {
                    "image_url": "https://image.example/image.jpg",
                    "board_name": "Board 1"
                },
                format='json',
                HTTP_IDEMPOTENCY_KEY="publish-error-1",
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.content, pinterest_response.content)
        task = PinPublishTask.objects.get()
        self.assertEqual(task.status, "FAILED")
        self.assertEqual(task.error_json["error"], "api_error")

    def _ok_pin_response(self):
        pinterest_response = Mock()
        pinterest_response.status_code = status.HTTP_200_OK
        pinterest_response.content = b'{"resource_response":{"data":{"id":"pin-1"}}}'
        pinterest_response.headers = {"content-type": "application/json"}
        pinterest_response.json.return_value = {
            "resource_response": {"data": {"id": "pin-1"}}
        }
        return pinterest_response

    def test_publish_without_idempotency_key_is_accepted_without_dedup(self):
        url = f'/api/v1/publish/{self.acc1.webhook_token}/'
        payload = {"image_url": "https://image.example/image.jpg", "board_name": "Board 1"}
        with patch(
            "pinterest_app.services.create_pin", return_value=self._ok_pin_response()
        ) as create_pin_mock, patch("pinterest_app.services.check_proxy"):
            first = APIClient().post(url, payload, format="json")
            second = APIClient().post(url, payload, format="json")

        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertEqual(create_pin_mock.call_count, 2)
        self.assertEqual(PinPublishTask.objects.count(), 2)

    def test_wait_false_queues_task_and_returns_status_url(self):
        url = f'/api/v1/publish/{self.acc1.webhook_token}/?wait=false'
        with patch("pinterest_app.views.publish_pin_task.delay") as delay_mock:
            delay_mock.return_value.id = "celery-1"
            response = APIClient().post(
                url,
                {"image_url": "https://image.example/image.jpg", "board_name": "Board 1"},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        task = PinPublishTask.objects.get()
        delay_mock.assert_called_once_with(task.id)
        self.assertEqual(task.celery_task_id, "celery-1")
        self.assertIn(str(task.status_token), response.data["status_url"])

    def test_wait_false_reports_queue_outage_as_retryable(self):
        url = f'/api/v1/publish/{self.acc1.webhook_token}/?wait=false'
        with patch(
            "pinterest_app.views.publish_pin_task.delay",
            side_effect=ConnectionError("redis down"),
        ):
            response = APIClient().post(
                url,
                {"image_url": "https://image.example/image.jpg", "board_name": "Board 1"},
                format="json",
                HTTP_IDEMPOTENCY_KEY="queue-down",
            )

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertTrue(PinPublishTask.objects.get().error_json["retryable"])

    def test_legacy_integer_status_route_exposes_status_only(self):
        task = PinPublishTask.objects.create(
            account=self.acc1,
            image_url="https://image.example/image.jpg",
            board_id="p1",
            status="FAILED",
            error_json={"error": "proxy_error", "message": "secret details"},
        )
        response = APIClient().get(f"/api/v1/task/{task.id}/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["status"], "failed")
        self.assertEqual(response.data["error"], "proxy_error")
        self.assertNotIn("message", response.data)

    def test_equivalent_retry_with_nulls_is_not_a_conflict(self):
        url = f'/api/v1/publish/{self.acc1.webhook_token}/'
        with patch(
            "pinterest_app.services.create_pin", return_value=self._ok_pin_response()
        ) as create_pin_mock, patch("pinterest_app.services.check_proxy"):
            first = APIClient().post(
                url,
                {
                    "image_url": "https://image.example/image.jpg",
                    "board_name": "Board 1",
                    "link": None,
                    "board_id": None,
                    "description": "",
                },
                format="json",
                HTTP_IDEMPOTENCY_KEY="same-request",
            )
            second = APIClient().post(
                url,
                {"image_url": "https://image.example/image.jpg", "board_name": "Board 1"},
                format="json",
                HTTP_IDEMPOTENCY_KEY="same-request",
            )

        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertEqual(create_pin_mock.call_count, 1)

    def test_retry_with_same_key_republishes_after_retryable_failure(self):
        url = f'/api/v1/publish/{self.acc1.webhook_token}/'
        payload = {"image_url": "https://image.example/image.jpg", "board_name": "Board 1"}
        with patch(
            "pinterest_app.services.check_proxy",
            side_effect=PinterestServiceError("proxy_error", "Proxy down."),
        ), patch("pinterest_app.services.sleep"), patch(
            "pinterest_app.services.create_pin"
        ) as create_pin_mock:
            first = APIClient().post(
                url, payload, format="json", HTTP_IDEMPOTENCY_KEY="retry-me"
            )
        self.assertEqual(first.status_code, status.HTTP_502_BAD_GATEWAY)
        create_pin_mock.assert_not_called()

        with patch(
            "pinterest_app.services.create_pin", return_value=self._ok_pin_response()
        ) as create_pin_mock, patch("pinterest_app.services.check_proxy"):
            second = APIClient().post(
                url, payload, format="json", HTTP_IDEMPOTENCY_KEY="retry-me"
            )

        self.assertEqual(second.status_code, status.HTTP_200_OK)
        create_pin_mock.assert_called_once()
        self.assertEqual(PinPublishTask.objects.get().status, "SUCCESS")

    def test_publish_unknown_is_not_republished_with_same_key(self):
        url = f'/api/v1/publish/{self.acc1.webhook_token}/'
        payload = {"image_url": "https://image.example/image.jpg", "board_name": "Board 1"}
        with patch("pinterest_app.services.check_proxy"), patch(
            "pinterest_app.services.create_pin",
            side_effect=PinterestServiceError("publish_unknown", "maybe sent"),
        ) as create_pin_mock:
            first = APIClient().post(
                url, payload, format="json", HTTP_IDEMPOTENCY_KEY="unknown"
            )
            second = APIClient().post(
                url, payload, format="json", HTTP_IDEMPOTENCY_KEY="unknown"
            )

        self.assertEqual(first.status_code, status.HTTP_504_GATEWAY_TIMEOUT)
        self.assertEqual(second.content, first.content)
        self.assertEqual(create_pin_mock.call_count, 1)

    def test_stale_processing_task_is_resolved_on_retry(self):
        from pinterest_app.views import _request_fingerprint

        payload = {"image_url": "https://image.example/image.jpg", "board_name": "Board 1"}
        task = PinPublishTask.objects.create(
            account=self.acc1,
            status="PROCESSING",
            idempotency_key="crashed",
            request_fingerprint=_request_fingerprint(payload),
            **payload,
        )
        PinPublishTask.objects.filter(pk=task.pk).update(
            updated_at=timezone.now() - timedelta(minutes=5)
        )
        with patch("pinterest_app.services.create_pin") as create_pin_mock:
            response = APIClient().post(
                f'/api/v1/publish/{self.acc1.webhook_token}/',
                payload,
                format="json",
                HTTP_IDEMPOTENCY_KEY="crashed",
            )

        self.assertEqual(response.status_code, status.HTTP_504_GATEWAY_TIMEOUT)
        create_pin_mock.assert_not_called()
        task.refresh_from_db()
        self.assertEqual(task.status, "FAILED")
        self.assertEqual(task.error_json["error"], "publish_unknown")

    def test_webhook_rejects_title_over_pinterest_limit_before_creating_task(self):
        response = APIClient().post(
            f'/api/v1/publish/{self.acc1.webhook_token}/',
            {
                "title": "x" * 101,
                "image_url": "https://image.example/image.jpg",
                "board_name": "Board 1",
            },
            format="json",
            HTTP_IDEMPOTENCY_KEY="long-title",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("title", response.data)
        self.assertEqual(PinPublishTask.objects.count(), 0)

    def test_webhook_accepts_title_at_pinterest_limit(self):
        serializer = PinPublishSerializer(
            data={
                "title": "x" * 100,
                "image_url": "https://image.example/image.jpg",
                "board_name": "Board 1",
            }
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_repeated_idempotency_key_returns_same_response_without_reposting(self):
        pinterest_response = Mock()
        pinterest_response.status_code = status.HTTP_200_OK
        pinterest_response.content = b'{"resource_response":{"data":{"id":"pin-123"}}}'
        pinterest_response.headers = {"content-type": "application/json"}
        pinterest_response.json.return_value = {
            "resource_response": {"data": {"id": "pin-123"}}
        }
        url = f'/api/v1/publish/{self.acc1.webhook_token}/'
        payload = {
            "image_url": "https://image.example/image.jpg",
            "board_name": "Board 1",
        }
        with patch(
            "pinterest_app.services.create_pin", return_value=pinterest_response
        ) as create_pin_mock, patch(
            "pinterest_app.services.check_proxy", return_value=True
        ), patch("pinterest_app.services.refresh_boards", return_value=1):
            first = APIClient().post(
                url, payload, format="json", HTTP_IDEMPOTENCY_KEY="logical-pin-1"
            )
            second = APIClient().post(
                url, payload, format="json", HTTP_IDEMPOTENCY_KEY="logical-pin-1"
            )

        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertEqual(second.status_code, first.status_code)
        self.assertEqual(second.content, first.content)
        self.assertEqual(
            second["X-PinAutoPost-Task-ID"], first["X-PinAutoPost-Task-ID"]
        )
        self.assertEqual(create_pin_mock.call_count, 1)
        self.assertEqual(PinPublishTask.objects.count(), 1)

    def test_idempotency_key_cannot_be_reused_for_different_payload(self):
        response_mock = Mock()
        response_mock.status_code = status.HTTP_200_OK
        response_mock.content = b'{"resource_response":{"data":{"id":"pin-123"}}}'
        response_mock.headers = {"content-type": "application/json"}
        response_mock.json.return_value = {
            "resource_response": {"data": {"id": "pin-123"}}
        }
        url = f'/api/v1/publish/{self.acc1.webhook_token}/'
        with patch(
            "pinterest_app.services.create_pin", return_value=response_mock
        ), patch(
            "pinterest_app.services.check_proxy", return_value=True
        ), patch("pinterest_app.services.refresh_boards", return_value=1):
            first = APIClient().post(
                url,
                {
                    "image_url": "https://image.example/image.jpg",
                    "board_name": "Board 1",
                },
                format="json",
                HTTP_IDEMPOTENCY_KEY="logical-pin-2",
            )
            second = APIClient().post(
                url,
                {
                    "image_url": "https://image.example/other.jpg",
                    "board_name": "Board 1",
                },
                format="json",
                HTTP_IDEMPOTENCY_KEY="logical-pin-2",
            )

        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertEqual(second.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(second.data["error"], "idempotency_key_conflict")
        self.assertEqual(PinPublishTask.objects.count(), 1)

    def test_board_refresh_mock(self):
        # This tests if the action is reachable
        client = APIClient()
        client.force_authenticate(user=self.user1)
        response = client.get(f'/api/v1/accounts/{self.acc1.id}/boards/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['name'], "Board 1")

    def test_inactive_account_webhook_rejected(self):
        """Test that inactive accounts cannot publish pins"""
        self.acc1.is_active = False
        self.acc1.save()

        client = APIClient()
        url = f'/api/v1/publish/{self.acc1.webhook_token}/'
        response = client.post(url, {
            "image_url": "http://image.jpg",
            "board_name": "Board 1"
        }, format='json')

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('error', response.data)

    def test_get_task_status_pending(self):
        """Test getting status of a pending task"""
        client = APIClient()
        task = PinPublishTask.objects.create(
            account=self.acc1,
            image_url="http://image.jpg",
            board_id="123",
            status='PENDING'
        )

        response = client.get(
            f'/api/v1/publish/status/{task.status_token}/'
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['status'], 'pending')

    def test_get_task_status_success(self):
        """Test getting status of a successful task"""
        client = APIClient()
        task = PinPublishTask.objects.create(
            account=self.acc1,
            image_url="http://image.jpg",
            board_id="123",
            status='SUCCESS'
        )

        response = client.get(
            f'/api/v1/publish/status/{task.status_token}/'
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['status'], 'success')
        self.assertIn('message', response.data)

    def test_get_task_status_failed(self):
        """Test getting status of a failed task with error details"""
        client = APIClient()
        task = PinPublishTask.objects.create(
            account=self.acc1,
            image_url="http://image.jpg",
            board_id="123",
            status='FAILED',
            error_json={
                "error": "auth_error",
                "message": "Cookies expired at https://proxy-user:secret@example.com"
            }
        )

        response = client.get(
            f'/api/v1/publish/status/{task.status_token}/'
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(response.data['error'], 'auth_error')
        self.assertIn('message', response.data)
        self.assertNotIn("proxy-user:secret", response.data["message"])

    def test_get_task_status_preserves_actionable_proxy_message(self):
        message = "Проксі відхилив авторизацію. Перевірте логін і пароль."
        task = PinPublishTask.objects.create(
            account=self.acc1,
            image_url="https://image.example/image.jpg",
            board_id="123",
            status="FAILED",
            error_json={"error": "proxy_error", "message": message},
        )

        response = APIClient().get(
            f"/api/v1/publish/status/{task.status_token}/"
        )

        self.assertEqual(response.status_code, status.HTTP_502_BAD_GATEWAY)
        self.assertEqual(response.data["message"], message)

    def test_task_status_requires_the_task_status_token(self):
        PinPublishTask.objects.create(
            account=self.acc1,
            image_url="https://image.example/image.jpg",
            board_id="123",
        )
        response = APIClient().get(
            f'/api/v1/publish/status/{uuid.uuid4()}/'
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class PinPublishTaskTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='testuser', password='password')
        self.account = PinterestAccount.objects.create(
            user=self.user,
            name="Test Account",
            cookies=[{"name": "test", "value": "123"}],
            proxy="http://proxy.example.com:8080"
        )
        PinterestBoard.objects.create(
            account=self.account,
            board_id="123",
            name="Test Board",
            url="/test-board/",
        )

    def test_task_creation(self):
        """Test that task is created with correct default status"""
        task = PinPublishTask.objects.create(
            account=self.account,
            title="Test Pin",
            description="Test Description",
            image_url="http://example.com/image.jpg",
            board_id="123"
        )

        self.assertEqual(task.status, 'PENDING')
        self.assertIsNone(task.error_json)

    def test_scheduled_board_refresh_without_account_ids_targets_active_accounts(self):
        with patch("pinterest_app.tasks.refresh_boards") as refresh_mock:
            refresh_all_accounts_boards_task.run()

        refresh_mock.assert_called_once()
        self.assertEqual(refresh_mock.call_args.args[0], self.account)

    def test_task_error_json_structure(self):
        """Test that error_json has correct structure"""
        task = PinPublishTask.objects.create(
            account=self.account,
            title="Test Pin",
            image_url="http://example.com/image.jpg",
            board_id="123",
            status='FAILED',
            error_json={
                "error": "auth_error",
                "message": "Cookies expired"
            }
        )

        self.assertEqual(task.error_json['error'], 'auth_error')
        self.assertIn('message', task.error_json)

    def test_proxy_preflight_failure_prevents_pin_request(self):
        task = PinPublishTask.objects.create(
            account=self.account,
            image_url="https://image.example/image.jpg",
            board_id="123",
        )
        with patch(
            "pinterest_app.services.check_proxy",
            side_effect=PinterestServiceError(
                "proxy_error", "Проксі відхилив авторизацію."
            ),
        ) as check_proxy_mock, patch(
            "pinterest_app.services.sleep"
        ), patch("pinterest_app.services.create_pin") as create_pin_mock:
            publish_pin_for_task(task)

        task.refresh_from_db()
        self.assertEqual(task.status, "FAILED")
        self.assertEqual(task.error_json["error"], "proxy_error")
        self.assertIn("відхилив авторизацію", task.error_json["message"])
        self.assertEqual(task.error_json["retry_count"], 2)
        self.assertTrue(task.error_json["retryable"])
        self.assertEqual(check_proxy_mock.call_count, 3)
        self.assertEqual(task.response_status_code, status.HTTP_502_BAD_GATEWAY)
        create_pin_mock.assert_not_called()

    def test_cached_board_id_does_not_refresh_boards(self):
        task = PinPublishTask.objects.create(
            account=self.account,
            image_url="https://image.example/image.jpg",
            board_id="123",
        )
        pin_response = Mock(status_code=200, content=b"{}", headers={})
        pin_response.json.return_value = {"resource_response": {"data": {}}}
        with patch("pinterest_app.services.check_proxy"), patch(
            "pinterest_app.services.refresh_boards"
        ) as refresh_mock, patch(
            "pinterest_app.services.create_pin", return_value=pin_response
        ):
            publish_pin_for_task(task)

        refresh_mock.assert_not_called()
        task.refresh_from_db()
        self.assertEqual(task.status, "SUCCESS")

    def test_unknown_board_name_refreshes_boards_once(self):
        task = PinPublishTask.objects.create(
            account=self.account,
            image_url="https://image.example/image.jpg",
            board_name="New Board",
        )

        def add_board(account, deadline=None):
            PinterestBoard.objects.create(
                account=account, board_id="456", name="New Board", url="/new/"
            )
            return 1

        pin_response = Mock(status_code=200, content=b"{}", headers={})
        pin_response.json.return_value = {"resource_response": {"data": {}}}
        with patch("pinterest_app.services.check_proxy"), patch(
            "pinterest_app.services.refresh_boards", side_effect=add_board
        ) as refresh_mock, patch(
            "pinterest_app.services.create_pin", return_value=pin_response
        ) as create_pin_mock:
            publish_pin_for_task(task)

        refresh_mock.assert_called_once()
        self.assertEqual(create_pin_mock.call_args.kwargs["board_id"], "456")

    def test_task_rejects_legacy_title_over_pinterest_limit_before_network(self):
        task = PinPublishTask.objects.create(
            account=self.account,
            title="x" * 101,
            image_url="https://image.example/image.jpg",
            board_id="123",
        )
        with patch(
            "pinterest_app.services.check_proxy"
        ) as check_proxy_mock, patch(
            "pinterest_app.services.create_pin"
        ) as create_pin_mock:
            publish_pin_for_task(task)

        task.refresh_from_db()
        self.assertEqual(task.status, "FAILED")
        self.assertEqual(task.error_json["error"], "validation_error")
        self.assertEqual(task.response_status_code, status.HTTP_400_BAD_REQUEST)
        check_proxy_mock.assert_not_called()
        create_pin_mock.assert_not_called()

    def test_board_id_must_belong_to_account_before_pin_request(self):
        task = PinPublishTask.objects.create(
            account=self.account,
            image_url="https://image.example/image.jpg",
            board_id="other-account-board",
        )
        with patch(
            "pinterest_app.services.check_proxy", return_value=True
        ), patch(
            "pinterest_app.services.refresh_boards", return_value=1
        ), patch("pinterest_app.services.create_pin") as create_pin_mock:
            publish_pin_for_task(task)

        task.refresh_from_db()
        self.assertEqual(task.status, "FAILED")
        self.assertEqual(task.error_json["error"], "validation_error")
        create_pin_mock.assert_not_called()

    def test_ambiguous_pin_timeout_is_not_retried(self):
        task = PinPublishTask.objects.create(
            account=self.account,
            image_url="https://image.example/image.jpg",
            board_id="123",
        )
        with patch(
            "pinterest_app.services.check_proxy", return_value=True
        ), patch(
            "pinterest_app.services.refresh_boards", return_value=1
        ), patch(
            "pinterest_app.services.create_pin",
            side_effect=PinterestServiceError(
                "publish_unknown", "safe timeout message"
            ),
        ) as create_pin_mock:
            publish_pin_task.apply(args=[task.id], throw=False)

        task.refresh_from_db()
        self.assertEqual(create_pin_mock.call_count, 1)
        self.assertEqual(task.status, "FAILED")
        self.assertEqual(task.error_json["error"], "publish_unknown")


def _json_response(payload, status_code=200):
    response = Mock()
    response.status_code = status_code
    response.json.return_value = payload
    return response


def _daily_payload(key, days):
    """days: [(date, value, status)]"""
    return {
        "data": {
            "v3AnalyticsMetricsGraphqlQuery": {
                "__typename": "V3AnalyticsMetricsGraphql",
                "data": [
                    {
                        "key": "all",
                        "series": {
                            "dailyMetrics": [
                                {
                                    "dataStatus": status,
                                    "date": day.isoformat(),
                                    "metrics": {f"{key}Float": float(value)},
                                }
                                for day, value, status in days
                            ]
                        },
                    }
                ],
            }
        }
    }


def _top_pin(pin_id, impressions, saves=0, title="", created="Wed, 18 Feb 2026 18:54:56 +0000"):
    return {
        "metrics": {
            "impressionFloat": float(impressions),
            "engagementFloat": 2.0,
            "pinClickFloat": 1.0,
            "outboundClickFloat": 0.0,
            "saveFloat": float(saves),
        },
        "pin": {
            "entityId": pin_id,
            "title": title,
            "gridTitle": "",
            "description": " ",
            "createdAt": created,
            "images_200x": {"url": f"https://i.pinimg.com/236x/{pin_id}.jpg"},
        },
    }


def _top_pins_payload(**lists):
    return {"data": {"v3AnalyticsTopPinsGraphqlQuery": {"data": lists}}}


class AnalyticsPinterestMock:
    """Answers the analytics requests by query name and requested metric."""

    def __init__(self, daily_value=10, statuses=None, top_pins=None, errors=0):
        self.daily_value = daily_value
        self.statuses = statuses or {}
        self.top_pins = top_pins or {}
        self.errors_left = errors
        self.graphql_bodies = []

    def __call__(self, method, url, **kwargs):
        import json as json_module
        from datetime import date as date_cls, timedelta as td

        if "UserResource" in url:
            return _json_response({"client_context": {"user": {"id": "1099793308911756505"}}})
        body = json_module.loads(kwargs["data"])
        self.graphql_bodies.append((kwargs["headers"]["x-pinterest-graphql-name"], body))
        if self.errors_left:
            self.errors_left -= 1
            return _json_response({"data": None, "errors": [{"message": "CLIENT GRAPHQL ERROR"}]})
        variables = body["variables"]
        if kwargs["headers"]["x-pinterest-graphql-name"].startswith("TopPins"):
            sort = variables["sortByMetrics"][0]
            key = {"IMPRESSION": "impression", "SAVE": "save"}.get(sort)
            return _json_response(_top_pins_payload(**({key: self.top_pins.get(key, [])} if key else {})))
        metric = variables["metricTypes"][0]
        key = {"IMPRESSION": "impression", "ENGAGEMENT": "engagement", "PIN_CLICK": "pinClick",
               "OUTBOUND_CLICK": "outboundClick", "SAVE": "save"}[metric]
        start = date_cls.fromisoformat(variables["startDate"])
        end = date_cls.fromisoformat(variables["endDate"])
        days = []
        day = start
        while day <= end:
            days.append((day, self.daily_value, self.statuses.get(day, "READY")))
            day += td(days=1)
        return _json_response(_daily_payload(key, days))


class AccountStatsTests(TestCase):
    def setUp(self):
        from datetime import date

        self.today = date(2026, 11, 8)
        self.user = User.objects.create_user(username="stats-user", password="pw")
        self.account = PinterestAccount.objects.create(
            user=self.user,
            name="stats_account",
            cookies=[{"name": "csrftoken", "value": "csrf"}],
            proxy="http://proxy.example.com:8080",
        )

    def _refresh(self, pinterest):
        from pinterest_app.analytics import refresh_account_stats

        session = Mock()
        session.request.side_effect = pinterest
        with patch(
            "pinterest_app.analytics.get_session_and_csrf",
            return_value=(session, "csrf", "www.pinterest.com"),
        ), patch("pinterest_app.analytics.sleep"):
            result = refresh_account_stats(self.account, today=self.today)
        return result, session

    def test_period_and_variables_match_the_analytics_ui(self):
        from datetime import date
        from pinterest_app.analytics import build_variables, preset_period, stats_period

        start, end = stats_period(self.today)
        self.assertEqual((start, end), (date(2026, 10, 7), date(2026, 11, 6)))
        self.assertEqual(preset_period(7, self.today), (date(2026, 10, 30), date(2026, 11, 6)))
        variables = build_variables("1121326144629908734", start, end)
        self.assertEqual(variables["startTimestamp"], 1791331200)
        self.assertEqual(variables["endTimestamp"], 1794009599)
        self.assertEqual(variables["startDate"], "2026-10-07")
        self.assertEqual(variables["endDate"], "2026-11-06")

    def test_parse_daily_series_skips_days_before_business_account(self):
        from datetime import date
        from pinterest_app.analytics import parse_daily_series

        payload = _daily_payload(
            "save",
            [
                (date(2026, 1, 1), 0, "BEFORE_BUSINESS_CREATED"),
                (date(2026, 1, 2), 4, "READY"),
                (date(2026, 1, 3), 2.6, "PARTIAL"),
            ],
        )
        rows = parse_daily_series(payload["data"], "save")
        self.assertEqual(
            rows,
            [
                {"date": date(2026, 1, 2), "value": 4, "is_final": True},
                {"date": date(2026, 1, 3), "value": 3, "is_final": False},
            ],
        )

    def test_parse_top_pin_fields(self):
        from pinterest_app.analytics import parse_top_pin

        pin = parse_top_pin(_top_pin("111", 898, saves=3, title=""))
        self.assertEqual(pin["pin_id"], "111")
        self.assertEqual(pin["created_at"], "2026-02-18")
        self.assertEqual(pin["impressions"], 898)
        self.assertEqual(pin["saves"], 3)
        self.assertEqual(pin["title"], "")  # a blank description is not a title
        self.assertTrue(pin["image_url"].endswith("111.jpg"))
        self.assertIsNone(parse_top_pin({"pin": {"entityId": "not-a-number"}}))

    def test_first_refresh_loads_a_year_and_merges_top_pin_lists(self):
        from pinterest_app.models import AccountDailyStats, PinStatsReport

        pinterest = AnalyticsPinterestMock(
            daily_value=10,
            top_pins={
                "impression": [_top_pin("1", 500), _top_pin("2", 300)],
                "save": [_top_pin("3", 50, saves=40), _top_pin("1", 500)],
            },
        )
        stored, session = self._refresh(pinterest)

        self.assertEqual(stored, 366)
        self.account.refresh_from_db()
        self.assertEqual(self.account.pinterest_user_id, "1099793308911756505")
        self.assertIsNotNone(self.account.stats_updated_at)
        session.cookies.set.assert_called_once_with(
            "csrftoken", "csrf", domain="analytics.pinterest.com", path="/"
        )
        daily = [body for name, body in pinterest.graphql_bodies if "TimeSeries" in name]
        self.assertEqual(len(daily), 5)  # one request per metric
        self.assertEqual(daily[0]["variables"]["startDate"], "2025-11-06")
        self.assertEqual(daily[0]["variables"]["user"], "1099793308911756505")
        day = AccountDailyStats.objects.get(account=self.account, date="2026-11-06")
        self.assertEqual(
            (day.impressions, day.engagements, day.pin_clicks, day.outbound_clicks, day.saves),
            (10, 10, 10, 10, 10),
        )
        report = PinStatsReport.objects.get(account=self.account)
        self.assertEqual([pin["pin_id"] for pin in report.pins], ["1", "2", "3"])
        self.assertEqual(str(report.period_start), "2026-10-07")

    def test_later_refresh_updates_recent_days_in_place(self):
        from datetime import date
        from pinterest_app.models import AccountDailyStats

        self._refresh(AnalyticsPinterestMock(daily_value=10))
        pinterest = AnalyticsPinterestMock(daily_value=25, statuses={date(2026, 11, 6): "PARTIAL"})
        stored, _session = self._refresh(pinterest)

        self.assertEqual(stored, 91)
        daily = [body for name, body in pinterest.graphql_bodies if "TimeSeries" in name]
        self.assertEqual(daily[0]["variables"]["startDate"], "2026-08-08")
        self.assertEqual(AccountDailyStats.objects.filter(account=self.account).count(), 366)
        latest = AccountDailyStats.objects.get(account=self.account, date="2026-11-06")
        self.assertEqual(latest.impressions, 25)
        self.assertFalse(latest.is_final)
        old = AccountDailyStats.objects.get(account=self.account, date="2026-01-01")
        self.assertEqual(old.impressions, 10)

    def test_graphql_error_is_retried_once(self):
        stored, _session = self._refresh(AnalyticsPinterestMock(errors=1))
        self.assertEqual(stored, 366)

    def test_failed_refresh_records_error_without_deactivating(self):
        self.account.pinterest_user_id = "1"
        self.account.save()
        with self.assertRaises(PinterestServiceError):
            self._refresh(AnalyticsPinterestMock(errors=10))

        self.account.refresh_from_db()
        self.assertTrue(self.account.is_active)
        self.assertIn("query hash", self.account.stats_error)
        self.assertFalse(self.account.daily_stats.exists())

    def test_successful_refresh_clears_previous_error(self):
        self.account.stats_error = "old error"
        self.account.save()
        self._refresh(AnalyticsPinterestMock())
        self.account.refresh_from_db()
        self.assertEqual(self.account.stats_error, "")

    def test_refresh_requests_are_limited_to_one_per_hour(self):
        from pinterest_app.analytics import request_stats_refresh

        with patch("pinterest_app.tasks.refresh_account_stats_task.delay") as delay_mock:
            with self.captureOnCommitCallbacks(execute=True):
                self.assertTrue(request_stats_refresh(self.account))
                self.assertFalse(request_stats_refresh(self.account))
            PinterestAccount.objects.filter(pk=self.account.pk).update(
                stats_requested_at=timezone.now() - timedelta(minutes=61)
            )
            with self.captureOnCommitCallbacks(execute=True):
                self.assertTrue(request_stats_refresh(self.account))
                self.assertTrue(request_stats_refresh(self.account, force=True))
        self.assertEqual(delay_mock.call_count, 3)

    def test_queue_failure_allows_the_next_request(self):
        from pinterest_app.analytics import request_stats_refresh

        with patch(
            "pinterest_app.tasks.refresh_account_stats_task.delay",
            side_effect=ConnectionError("redis down"),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                request_stats_refresh(self.account)
        self.account.refresh_from_db()
        self.assertIsNone(self.account.stats_requested_at)

    def test_successful_publish_requests_stats_refresh(self):
        PinterestBoard.objects.create(
            account=self.account, board_id="b1", name="Board", url="/b/"
        )
        task = PinPublishTask.objects.create(
            account=self.account, image_url="https://image.example/i.jpg", board_id="b1"
        )
        response = Mock(status_code=200, headers={}, content=b"{}")
        response.json.return_value = {"resource_response": {"data": {"id": "pin"}}}
        with patch("pinterest_app.services.check_proxy"), patch(
            "pinterest_app.services.create_pin", return_value=response
        ), patch("pinterest_app.analytics.request_stats_refresh") as request_mock:
            publish_pin_for_task(task)

        task.refresh_from_db()
        self.assertEqual(task.status, "SUCCESS")
        request_mock.assert_called_once()

    def test_failed_publish_does_not_request_stats_refresh(self):
        task = PinPublishTask.objects.create(
            account=self.account, image_url="https://image.example/i.jpg", board_id="b1"
        )
        with patch(
            "pinterest_app.services.check_proxy",
            side_effect=PinterestServiceError("auth_error", "denied"),
        ), patch("pinterest_app.analytics.request_stats_refresh") as request_mock:
            publish_pin_for_task(task)
        request_mock.assert_not_called()

    def test_renaming_account_resets_user_id(self):
        self.account.pinterest_user_id = "123"
        self.account.save()
        account = PinterestAccount.objects.get(pk=self.account.pk)
        account.name = "new_name"
        account.save()
        account.refresh_from_db()
        self.assertEqual(account.pinterest_user_id, "")


class ChartAxisTests(TestCase):
    def test_ticks_are_round_and_cover_the_peak(self):
        from pinterest_app.stats_dashboard import _axis_ticks

        self.assertEqual(_axis_ticks(0), [0, 1])
        self.assertEqual(_axis_ticks(3), [0, 1, 2, 3])
        self.assertEqual(_axis_ticks(99), [0, 25, 50, 75, 100])
        self.assertEqual(_axis_ticks(48414), [0, 20000, 40000, 60000])

    def test_labels_are_compact_on_a_large_axis(self):
        from django.utils import translation
        from pinterest_app.stats_dashboard import compact_number

        self.assertEqual(compact_number(0, 60000), "0")
        self.assertEqual(compact_number(2000, 3000), "2 000")
        with translation.override("uk"):
            self.assertEqual(compact_number(7500, 10000), "7,5 тис.")
            self.assertEqual(compact_number(2_000_000, 3_000_000), "2 млн")


class StatsPeriodTests(TestCase):
    def test_presets_custom_ranges_and_previous_period(self):
        from datetime import date
        from pinterest_app.stats_dashboard import resolve_period

        today = date(2026, 11, 8)
        period = resolve_period({}, today)
        self.assertEqual((period.start, period.end, period.length), (date(2026, 10, 7), date(2026, 11, 6), 31))
        self.assertEqual((period.prev_start, period.prev_end), (date(2026, 9, 6), date(2026, 10, 6)))
        self.assertEqual(resolve_period({"period": "7"}, today).length, 8)
        # Unknown presets fall back to 30 days.
        self.assertEqual(resolve_period({"period": "13"}, today).key, "30")

        custom = resolve_period({"start": "2026-10-01", "end": "2026-12-31"}, today)
        self.assertEqual((custom.start, custom.end, custom.key), (date(2026, 10, 1), date(2026, 11, 6), "custom"))
        self.assertEqual(custom.query, "start=2026-10-01&end=2026-11-06")
        long = resolve_period({"start": "2020-01-01", "end": "2026-11-06"}, today)
        self.assertEqual(long.length, 366)

        wrong = resolve_period({"start": "2026-11-05", "end": "2026-11-01"}, today)
        self.assertEqual(wrong.key, "30")
        self.assertTrue(wrong.error)
        self.assertTrue(resolve_period({"start": "yesterday"}, today).error)


class AccountStatsAdminTests(TestCase):
    def setUp(self):
        from pinterest_app.analytics import stats_period
        from pinterest_app.models import AccountDailyStats, PinStatsReport

        self.admin_user = User.objects.create_superuser(username="stats-admin", password="pw")
        self.owner = User.objects.create_user(username="owner", password="pw", is_staff=True)
        self.other = User.objects.create_user(username="other", password="pw")
        self.account = PinterestAccount.objects.create(
            user=self.owner, name="mine", cookies=[], proxy="http://p:1"
        )
        self.foreign = PinterestAccount.objects.create(
            user=self.other, name="foreign", cookies=[], proxy="http://p:1"
        )
        self.start, self.end = stats_period()
        rows = []
        # 31 days of the current period and 31 of the previous one.
        for offset in range(62):
            day = self.end - timedelta(days=offset)
            current = offset < 31
            rows.append(AccountDailyStats(
                account=self.account, date=day,
                impressions=10 if current else 8, saves=1, engagements=2,
            ))
            rows.append(AccountDailyStats(
                account=self.foreign, date=day,
                impressions=100 if current else 200, saves=0, engagements=5,
            ))
        AccountDailyStats.objects.bulk_create(rows)
        PinStatsReport.objects.create(
            account=self.account, period_start=self.start, period_end=self.end,
            pins=[
                {"pin_id": "1", "title": "Most seen", "image_url": "", "created_at": "2026-01-01",
                 "impressions": 900, "engagements": 9, "pin_clicks": 1, "outbound_clicks": 0, "saves": 1},
                {"pin_id": "2", "title": "Most saved", "image_url": "", "created_at": "2026-02-01",
                 "impressions": 100, "engagements": 50, "pin_clicks": 5, "outbound_clicks": 1, "saves": 30},
            ],
        )

    def _url(self, account=None, query=""):
        from django.urls import reverse

        if account is None:
            url = reverse("admin:pinterest_app_accountstatistics_changelist")
        else:
            url = reverse("admin:pinterest_app_accountstatistics_change", args=[account.pk])
        return f"{url}?{query}" if query else url

    def _client(self, user=None):
        client = Client()
        client.force_login(user or self.admin_user)
        return client

    def test_overview_totals_deltas_and_default_sort(self):
        response = self._client().get(self._url())

        self.assertEqual(response.status_code, 200)
        stats = response.context["stats"]
        self.assertEqual([row["account"].name for row in stats["rows"]], ["foreign", "mine"])
        impressions = stats["totals"][0]
        self.assertEqual(impressions["value"], "3 410")  # 31 * (100 + 10)
        # 3410 now against 31 * (200 + 8) = 6448 before.
        self.assertEqual(impressions["delta"]["text"], "-47.1%")
        # An account without a full previous period hides the total change.
        from pinterest_app.models import AccountDailyStats
        AccountDailyStats.objects.filter(account=self.foreign, date__lt=self.start).delete()
        stats = self._client().get(self._url()).context["stats"]
        self.assertIsNone(stats["totals"][0]["delta"])
        self.assertEqual(stats["rows"][1]["metrics"][0]["delta"]["text"], "+25%")
        self.assertEqual(stats["rows"][1]["metrics"][0]["delta"]["text"], "+25%")
        self.assertEqual(len(stats["chart"]["points"]), 31)
        self.assertContains(response, self.account.created_at.strftime("%d.%m.%Y"))
        self.assertContains(response, self._url(self.account, "period=30"))

    def test_overview_period_and_sorting(self):
        client = self._client()
        week = client.get(self._url(query="period=7")).context["stats"]
        self.assertEqual(week["totals"][0]["value"], "880")  # 8 days * 110
        by_name = client.get(self._url(query="sort=name")).context["stats"]
        self.assertEqual([row["account"].name for row in by_name["rows"]], ["foreign", "mine"])
        by_saves = client.get(self._url(query="sort=-saves")).context["stats"]
        self.assertEqual(by_saves["rows"][0]["account"].name, "mine")
        old = client.get(self._url(query="start=2020-01-01&end=2020-01-31")).context["stats"]
        self.assertEqual(old["totals"][0]["value"], "—")
        self.assertFalse(old["chart"]["has_data"])

    def test_detail_page_shows_metrics_chart_and_sorted_pins(self):
        import re
        from django.utils import translation

        client = self._client()
        response = client.get(self._url(self.account))
        self.assertEqual(response.status_code, 200)
        stats = response.context["stats"]
        self.assertEqual(stats["metrics"][0]["value"], "310")
        self.assertEqual(stats["metrics"][0]["delta"]["text"], "+25%")
        self.assertEqual([pin["pin_id"] for pin in stats["pins"]], ["1", "2"])
        self.assertContains(response, "https://www.pinterest.com/pin/2/")
        # Chart coordinates use "." even in languages with a decimal comma.
        with translation.override("ru"):
            ru = client.get(self._url(self.account), HTTP_ACCEPT_LANGUAGE="ru").content.decode()
        lines = re.findall(r'<path class="pap-chart__line" d="([^"]+)"', ru)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].count("L"), 30)
        self.assertNotRegex(lines[0], r"\d,\d")
        self.assertFalse(re.findall(r'(?:top|left): \d+,\d|data-[xy]="\d+,\d', ru))
        self.assertEqual(len(re.findall(r'<tr data-x="', ru)), 31)

        by_saves = client.get(self._url(self.account, "pin_sort=saves")).context["stats"]
        self.assertEqual([pin["pin_id"] for pin in by_saves["pins"]], ["2", "1"])
        by_rate = client.get(self._url(self.account, "pin_sort=engagement_rate")).context["stats"]
        self.assertEqual(by_rate["pins"][0]["engagement_rate_text"], "50.0%")

        other_period = client.get(self._url(self.account, "period=7")).context["stats"]
        self.assertIsNone(other_period["report"])

    def test_staff_user_sees_only_own_accounts(self):
        from django.contrib.auth.models import Permission

        self.owner.user_permissions.add(
            Permission.objects.get(codename="view_pinterestaccount")
        )
        client = self._client(self.owner)
        response = client.get(self._url())
        self.assertEqual(
            [row["account"].name for row in response.context["stats"]["rows"]], ["mine"]
        )
        self.assertEqual(response.context["stats"]["totals"][0]["value"], "310")
        self.assertEqual(client.get(self._url(self.foreign)).status_code, 404)
        # View permission alone does not allow loading data from Pinterest.
        self.assertEqual(client.post(self._url(self.account)).status_code, 403)

    def test_user_without_account_permission_is_denied(self):
        self.assertEqual(self._client(self.owner).get(self._url()).status_code, 403)

    def test_manual_refresh_runs_immediately(self):
        with patch("pinterest_app.admin.refresh_account_stats", return_value=91) as refresh_mock:
            response = self._client().post(
                self._url(self.account, "period=7"), {"action": "refresh"}, follow=True
            )
        refresh_mock.assert_called_once_with(self.account)
        self.assertEqual(response.context["stats"]["period"].key, "7")
        self.assertContains(response, "91")
        self.account.refresh_from_db()
        self.assertIsNotNone(self.account.stats_requested_at)

    def test_manual_refresh_shows_pinterest_error(self):
        with patch(
            "pinterest_app.admin.refresh_account_stats",
            side_effect=PinterestServiceError("api_error", "Pinterest Analytics returned HTTP 418."),
        ):
            response = self._client().post(self._url(self.account), follow=True)
        self.assertContains(response, "Pinterest Analytics returned HTTP 418.")

    def test_load_pins_for_selected_period(self):
        from datetime import date
        from pinterest_app.models import PinStatsReport

        report = PinStatsReport(pins=[{"pin_id": "5"}])
        with patch("pinterest_app.admin.refresh_pin_report", return_value=report) as load_mock:
            response = self._client().post(
                self._url(self.account, "start=2026-01-01&end=2026-01-31"), {"action": "pins"}
            )
        self.assertEqual(response.status_code, 302)
        load_mock.assert_called_once_with(self.account, date(2026, 1, 1), date(2026, 1, 31))

    def test_refresh_all_queues_active_accounts(self):
        PinterestAccount.objects.filter(pk=self.foreign.pk).update(is_active=False)
        with patch("pinterest_app.admin.request_stats_refresh", return_value=True) as request_mock:
            response = self._client().post(self._url())
        self.assertEqual(response.status_code, 302)
        self.assertEqual([c.args[0] for c in request_mock.call_args_list], [self.account])
        self.assertTrue(request_mock.call_args.kwargs["force"])

    def test_account_list_links_to_statistics(self):
        from django.urls import reverse

        response = self._client().get(reverse("admin:pinterest_app_pinterestaccount_changelist"))
        self.assertContains(response, self._url(self.account))

    def test_main_dashboard_shows_statistics_tile(self):
        from django.urls import reverse

        response = self._client().get(reverse("admin:index"))
        self.assertEqual(response.context["dashboard"]["statistics"]["impressions"], "3 410")


def _port_of(proxy):
    return int(proxy.rsplit(":", 1)[1])


@override_settings(PROXYMA_API_KEY="", PROXYMA_PACKAGE_KEY="")
class ProxyRotationTests(TestCase):
    PROXYMA = "http://ILMZ42x23:secretpw@proxy.proxyma.io:10000"

    def setUp(self):
        self.user = User.objects.create_user(username="proxyowner", password="password")
        self.account = PinterestAccount.objects.create(
            user=self.user,
            name="deadproxy",
            cookies=[{"name": "test", "value": "1"}],
            proxy="http://user:pass@10.0.0.1:8000",
        )
        for target, attribute, value in (
            ("sleep", None, None),
            ("send_telegram_alert", "alert", None),
            ("ip_country", "ip_country", "US"),
            ("proxy_host_country", "host_country", ""),
        ):
            patcher = patch(f"pinterest_app.proxy_rotation.{target}", return_value=value)
            mock = patcher.start()
            self.addCleanup(patcher.stop)
            if attribute:
                setattr(self, attribute, mock)

    def _account(self, name, proxy=None, **fields):
        return PinterestAccount.objects.create(
            user=self.user, name=name, cookies=[{"name": "t", "value": "1"}],
            proxy=proxy or self.PROXYMA, **fields
        )

    def _donor(self, proxy=None, **fields):
        return self._account("donor", proxy, **fields)

    @staticmethod
    def _exit_ip(same_ip=False, auth_failing=(), dead_ports=()):
        """Every Proxyma port exits from its own IP (or all from one with same_ip)."""
        def fake(proxy, timeout=5):
            if any(part in proxy for part in auth_failing):
                raise PinterestServiceError("proxy_error", describe_proxy_failure("HTTP 407"))
            if "proxyma" not in proxy or _port_of(proxy) in dead_ports:
                raise PinterestServiceError("proxy_error", "Час очікування відповіді проксі вичерпано.")
            return "203.0.113.7" if same_ip else f"203.0.113.{_port_of(proxy) - 9999}"

        return fake

    def _check(self, account=None, **exit_ip):
        with patch("pinterest_app.proxy_rotation.proxy_exit_ip", side_effect=self._exit_ip(**exit_ip)), \
                patch("pinterest_app.monitoring.send_telegram_alert", return_value=True):
            result = check_account_proxy(account or self.account)
        (account or self.account).refresh_from_db()
        return result

    def test_proxyma_credentials_strip_login_options(self):
        credentials = proxyma_credentials(
            "proxy.proxyma.io:10003:ILMZ42x23_c_US_s_old1:secret@pw", source="x"
        )
        self.assertEqual(credentials.login, "ILMZ42x23")
        self.assertEqual(credentials.password, "secret@pw")
        self.assertEqual(credentials.port, 10003)
        self.assertEqual(credentials.candidate_ports()[:2], [10000, 10001])
        self.assertEqual(
            credentials.proxy_url(10005), "http://ILMZ42x23:secret%40pw@proxy.proxyma.io:10005"
        )
        self.assertIsNone(proxyma_credentials("http://u:p@10.0.0.1:8000"))
        self.assertIsNone(proxyma_credentials("http://u:p@evilproxyma.io:10000"))
        self.assertIsNone(proxyma_credentials("not a proxy"))

    def test_working_proxy_is_kept(self):
        with patch("pinterest_app.proxy_rotation.proxy_exit_ip", return_value="198.51.100.1"):
            result = check_account_proxy(self.account)

        self.account.refresh_from_db()
        self.assertEqual(result.status, "ok")
        self.assertEqual(self.account.proxy, "http://user:pass@10.0.0.1:8000")
        self.assertEqual(self.account.proxy_error, "")
        self.assertEqual(self.account.proxy_ip, "198.51.100.1")
        self.alert.assert_not_called()

    def test_a_working_check_remembers_the_country(self):
        with patch("pinterest_app.proxy_rotation.proxy_exit_ip", return_value="198.51.100.1"):
            check_account_proxy(self.account)
            check_account_proxy(self.account)

        self.account.refresh_from_db()
        self.assertEqual(self.account.proxy_country, "US")
        self.ip_country.assert_called_once_with("198.51.100.1")

    def test_dead_proxy_gets_a_free_port_of_a_list(self):
        self._donor(proxy_ip="203.0.113.1")  # port 10000
        result = self._check()

        self.assertEqual(result.status, "replaced")
        self.assertEqual(self.account.proxy, "http://ILMZ42x23:secretpw@proxy.proxyma.io:10001")
        self.assertEqual(self.account.proxy_ip, "203.0.113.2")
        self.assertIsNotNone(self.account.proxy_replaced_at)
        self.assertIn("port 10001", result.message)
        self.alert.assert_called_once()
        self.assertNotIn("secretpw", self.alert.call_args.args[0])

    def test_ports_and_ips_of_other_accounts_are_skipped(self):
        self._donor(proxy_ip="203.0.113.1")  # port 10000
        self._account("other", "http://ZZZ:pw@proxy.proxyma.io:10000", proxy_ip="203.0.113.2")
        result = self._check()

        self.assertEqual(result.status, "replaced")
        # 10000 is taken; 10001 exits from the IP of "other": 10002 is free.
        self.assertTrue(self.account.proxy.endswith(":10002"))
        self.assertEqual(self.account.proxy_ip, "203.0.113.3")

    def test_a_list_is_given_up_after_dead_ports(self):
        self._donor()
        exit_ip = Mock(side_effect=self._exit_ip(dead_ports=range(10001, 10100)))
        with patch("pinterest_app.proxy_rotation.proxy_exit_ip", exit_ip), \
                patch("pinterest_app.monitoring.send_telegram_alert", return_value=True):
            result = check_account_proxy(self.account)

        self.assertEqual(result.status, "dead")
        # Two checks of the old proxy, then three dead ports of the list.
        self.assertEqual(exit_ip.call_count, 5)

    def test_rejected_credentials_are_not_retried_on_other_ports(self):
        self._donor()
        exit_ip = Mock(side_effect=self._exit_ip(auth_failing=("ILMZ42x23",)))
        with patch("pinterest_app.proxy_rotation.proxy_exit_ip", exit_ip), \
                patch("pinterest_app.monitoring.send_telegram_alert", return_value=True):
            result = check_account_proxy(self.account)

        self.assertEqual(result.status, "dead")
        self.assertEqual(exit_ip.call_count, 3)

    def test_without_proxyma_credentials_the_proxy_stays_and_the_error_is_stored(self):
        result = self._check()

        self.assertEqual(result.status, "dead")
        self.assertEqual(self.account.proxy, "http://user:pass@10.0.0.1:8000")
        self.assertIn("PROXYMA_API_KEY", self.account.proxy_error)

    @override_settings(PROXY_AUTO_REPLACE=False)
    def test_auto_replace_can_be_disabled(self):
        self._donor()
        result = self._check()

        self.assertEqual(result.status, "dead")
        self.assertEqual(self.account.proxy, "http://user:pass@10.0.0.1:8000")

    def test_proxy_edited_during_the_check_is_not_overwritten(self):
        self._donor()

        def exit_ip(proxy, timeout=5):
            if "proxyma" in proxy:
                PinterestAccount.objects.filter(pk=self.account.pk).update(
                    proxy="http://new:manual@10.0.0.2:8000"
                )
                return "203.0.113.50"
            raise PinterestServiceError("proxy_error", "timeout")

        with patch("pinterest_app.proxy_rotation.proxy_exit_ip", side_effect=exit_ip):
            result = check_account_proxy(self.account)

        self.assertEqual(result.status, "changed")
        self.assertEqual(self.account.proxy, "http://new:manual@10.0.0.2:8000")

    def test_the_target_country_follows_the_old_proxy(self):
        cases = (("US", "", "US"), ("GB", "", "GB"), ("DE", "", "GB"), ("BR", "", "US"), ("", "GB", "GB"))
        for stored, host, expected in cases:
            self.account.proxy_country = stored
            self.host_country.return_value = host
            with self.subTest(stored=stored, host=host):
                self.assertEqual(target_country(self.account), expected)
        with override_settings(PROXYMA_COUNTRIES=[]):
            self.account.proxy_country = "BR"
            self.assertEqual(target_country(self.account), "BR")

    def test_another_country_is_the_last_resort(self):
        self.account.proxy_country = "GB"
        self.account.save()
        self._donor()
        exit_ip = Mock(side_effect=self._exit_ip())
        with patch("pinterest_app.proxy_rotation.proxy_exit_ip", exit_ip):
            result = check_account_proxy(self.account)

        self.account.refresh_from_db()
        self.assertEqual(result.status, "replaced")
        self.assertIn("country US instead of GB", result.message)
        self.assertEqual(self.account.proxy_country, "US")
        self.assertIn("замість GB", self.alert.call_args.args[0])
        # The US list is given up after two US ports.
        self.assertEqual(exit_ip.call_count, 4)

    @override_settings(PROXYMA_API_KEY="api-key-1", PROXYMA_API_URL="https://api.proxyma.test")
    def test_the_api_list_of_the_country_is_used_when_stored_lists_are_elsewhere(self):
        self.account.proxy_country = "GB"
        self.account.save()
        self._donor()  # a US list
        lists = [{"List name": "PinterestAgent-US", "List id": 1}]
        created = []

        def fake_request(method, url, **kwargs):
            self.assertEqual(kwargs["headers"]["api-key"], "api-key-1")
            path = url.removeprefix("https://api.proxyma.test")
            if path == "/api/reseller/get/packages":
                return _json_response({"result": {"status": 200, "data": [
                    {"package_key": "old1", "status": "expired"},
                    {"package_key": "pk1", "status": "active"},
                ]}})
            if path == "/api/reseller/get/lists":
                self.assertEqual(kwargs["params"], {"package_key": "pk1"})
                return _json_response({"status": 200, "data": list(lists)})
            if path == "/api/reseller/create/proxy":
                created.append(kwargs["json"])
                lists.append({"List name": "pinautopost-gb", "List id": 7})
                return _json_response({"result": {"status": 200}})
            if path == "/api/reseller/get/proxy":
                self.assertEqual(kwargs["params"]["list_id"], 7)
                return _json_response({"result": {"status": 200, "data": [
                    "gblogin:gbpw@proxy.proxyma.io:10000", "gblogin:gbpw@proxy.proxyma.io:10001",
                ]}})
            raise AssertionError(path)

        def exit_ip(proxy, timeout=5):
            if "gblogin" in proxy:
                return f"198.51.100.{_port_of(proxy) - 9999}"
            return self._exit_ip()(proxy, timeout)

        self.ip_country.side_effect = lambda ip: "GB" if ip.startswith("198.51.100.") else "US"
        with patch("pinterest_app.proxy_rotation.requests.request", side_effect=fake_request), \
                patch("pinterest_app.proxy_rotation.proxy_exit_ip", side_effect=exit_ip):
            result = check_account_proxy(self.account)
            self.assertEqual(len(created), 1)
            # The list exists now: a second account reuses it on the next port.
            second = self._account("second", "http://user:pass@10.0.0.9:8000", proxy_country="GB")
            check_account_proxy(second)

        self.account.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(result.status, "replaced")
        self.assertEqual(self.account.proxy, "http://gblogin:gbpw@proxy.proxyma.io:10000")
        self.assertEqual(self.account.proxy_country, "GB")
        self.assertEqual(second.proxy, "http://gblogin:gbpw@proxy.proxyma.io:10001")
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0]["list_name"], "pinautopost-gb")
        self.assertEqual(created[0]["country_code"], "GB")
        self.assertEqual(created[0]["rotation_period"], 86400)

    @override_settings(PROXYMA_API_KEY="api-key-1", PROXYMA_API_URL="https://api.proxyma.test")
    def test_the_api_is_not_called_when_a_stored_list_has_a_free_ip(self):
        self._donor()
        with patch("pinterest_app.proxy_rotation.requests.request") as request:
            result = self._check()

        self.assertEqual(result.status, "replaced")
        request.assert_not_called()

    def test_a_shared_ip_is_never_given_unless_allowed(self):
        self._donor(proxy_ip="203.0.113.7")
        result = self._check(same_ip=True)
        self.assertEqual(result.status, "dead")
        self.assertIn("якого ще немає в інших акаунтів", result.message)

        with override_settings(PROXY_ALLOW_SHARED_IP=True):
            result = self._check(same_ip=True)
        self.assertEqual(result.status, "replaced")
        self.assertIn("IP shared with donor", result.message)

    def test_a_younger_account_on_a_shared_ip_moves_to_a_free_port(self):
        older = self._account("older")
        younger = self._account("younger")
        self.assertEqual(self._check(older).status, "ok")
        result = self._check(younger)

        self.assertEqual(result.status, "replaced")
        self.assertTrue(younger.proxy.endswith(":10001"))
        self.assertEqual(older.proxy_ip, "203.0.113.1")
        self.assertEqual(younger.proxy_ip, "203.0.113.2")
        self.assertIn("уже використовує акаунт older", self.alert.call_args.args[0])

    def test_a_shared_working_proxy_stays_when_there_is_no_free_ip(self):
        older = self._account("older")
        younger = self._account("younger")
        self._check(older, same_ip=True)
        with patch("pinterest_app.proxy_rotation.proxy_exit_ip", side_effect=self._exit_ip(same_ip=True)), \
                patch("pinterest_app.monitoring.send_telegram_alert", return_value=True) as alert:
            result = check_account_proxy(younger)

        younger.refresh_from_db()
        self.assertEqual(result.status, "shared")
        self.assertEqual(younger.proxy, self.PROXYMA)
        self.assertIn("older", alert.call_args.args[0])

        admin_user = User.objects.create_superuser("root", "root@example.com", "password")
        client = Client()
        client.force_login(admin_user)
        response = client.get(reverse("admin:pinterest_app_pinterestaccount_changelist"))
        self.assertContains(response, "⚠ US · 203.0.113.7", count=2)

    def test_failed_publish_with_proxy_error_requests_a_check_once_per_throttle(self):
        PinterestBoard.objects.create(account=self.account, board_id="1", name="B", url="/b/")
        task = PinPublishTask.objects.create(
            account=self.account, image_url="https://image.example/i.jpg", board_id="1"
        )
        with patch(
            "pinterest_app.services.check_proxy",
            side_effect=PinterestServiceError("proxy_error", "timeout"),
        ), patch("pinterest_app.services.sleep"), patch(
            "pinterest_app.proxy_rotation._enqueue_check"
        ) as enqueue, self.captureOnCommitCallbacks(execute=True):
            publish_pin_for_task(task)

        enqueue.assert_called_once_with(self.account.pk)
        self.assertFalse(request_proxy_check(self.account))
        self.assertTrue(request_proxy_check(self.account, force=True))

    def test_scheduled_check_covers_active_accounts(self):
        self.account.is_active = False
        self.account.save()
        donor = self._donor()
        with patch("pinterest_app.proxy_rotation.check_account_proxy") as check:
            check_all_account_proxies_task.run()

        self.assertEqual([c.args[0] for c in check.call_args_list], [donor])

    def test_admin_action_queues_checks(self):
        admin_user = User.objects.create_superuser("root", "root@example.com", "password")
        client = Client()
        client.force_login(admin_user)
        with patch("pinterest_app.proxy_rotation._enqueue_check") as enqueue, \
                self.captureOnCommitCallbacks(execute=True):
            response = client.post(
                reverse("admin:pinterest_app_pinterestaccount_changelist"),
                {"action": "check_proxy_action", "_selected_action": [self.account.pk]},
            )

        self.assertEqual(response.status_code, 302)
        enqueue.assert_called_once_with(self.account.pk)

    def test_account_list_shows_the_proxy_status(self):
        PinterestAccount.objects.filter(pk=self.account.pk).update(
            proxy_checked_at=timezone.now(), proxy_error="Проксі не відповідає"
        )
        admin_user = User.objects.create_superuser("root", "root@example.com", "password")
        client = Client()
        client.force_login(admin_user)
        response = client.get(reverse("admin:pinterest_app_pinterestaccount_changelist"))

        self.assertContains(response, "Проксі не відповідає")
