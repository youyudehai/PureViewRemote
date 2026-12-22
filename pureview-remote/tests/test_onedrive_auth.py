"""Microsoft sign-in with synthetic accounts and no browser or real endpoints."""
import json
import logging
import time
import unittest
from unittest.mock import patch

import requests
from requests.exceptions import ConnectionError

import onedrive_auth as auth
from cloud_errors import UserSyncError


APP = "42a0d5af-d6a9-4939-91dc-c3602d018f06"
PERSONAL = {"home_account_id": "first.personal", "username": "user@example.test", "realm": "consumers"}
OTHER = dict(PERSONAL, home_account_id="other.personal")  # Same display name.
SCOPE = ["Files.ReadWrite.AppFolder"]
MARKER = "synthetic-sensitive-value"


class DiscoveryTests(unittest.TestCase):
    """Use the real MSAL HTTP cache against a synthetic public authority."""

    def setUp(self):
        logger = logging.getLogger("msal")
        self.addCleanup(logger.setLevel, logger.level)
        self.enterContext(patch.object(auth, "_discovery", {}))
        self.send = self.enterContext(patch.object(requests.Session, "request", autospec=True))
        self.metadata = self.response(200, {
            "authorization_endpoint": auth._AUTHORITY + "/oauth2/v2.0/authorize",
            "token_endpoint": auth._AUTHORITY + "/oauth2/v2.0/token",
        })

    @staticmethod
    def response(status, data):
        reply = requests.Response()
        reply.status_code = status
        reply._content = json.dumps(data).encode()
        reply.headers["Set-Cookie"] = MARKER
        return reply

    def test_repeat_discovery_skips_one_get_without_sharing_credentials_or_post_cache(self):
        self.send.side_effect = [self.metadata, self.response(400, {"error": MARKER}), self.response(200, {})]
        first = auth.MicrosoftLogin(APP)._client(json.dumps({"Account": {"first": PERSONAL}}))
        url = first.authority.token_endpoint
        self.assertEqual(first.http_client.post(url, data={"code": MARKER}).status_code, 400)
        second = auth.MicrosoftLogin(APP)._client("")
        self.assertIsNot(first.token_cache, second.token_cache)
        self.assertNotIn(PERSONAL["home_account_id"], second.token_cache.serialize())
        self.assertEqual(second.http_client.post(url, data={"code": MARKER}).status_code, 200)
        self.assertEqual([c.args[1] for c in self.send.call_args_list], ["GET", "POST", "POST"])
        discovery_url = auth._AUTHORITY + "/v2.0/.well-known/openid-configuration"
        self.assertEqual(self.send.call_args_list[0].args[2], discovery_url)
        self.assertFalse(second.http_client.get(discovery_url).headers)

    def test_failed_fetch_is_not_cached_and_success_expires_on_msals_schedule(self):
        self.send.side_effect = [ConnectionError(MARKER), self.metadata, self.metadata]
        with self.assertRaises(ConnectionError):
            auth.MicrosoftLogin(APP)._client("")
        self.assertFalse(auth._discovery)
        now = time.time()
        auth.MicrosoftLogin(APP)._client("")
        with patch("time.time", return_value=now + 23 * 3600):
            auth.MicrosoftLogin(APP)._client("")
            self.assertEqual(self.send.call_count, 2)
        with patch("time.time", return_value=now + 25 * 3600):
            auth.MicrosoftLogin(APP)._client("")
            self.assertEqual(self.send.call_count, 3)


class MicrosoftLoginTests(unittest.TestCase):
    def setUp(self):
        logger = logging.getLogger("msal")
        self.addCleanup(logger.setLevel, logger.level)
        self.enterContext(patch.object(auth, "_discovery", {}))
        self.container = self.enterContext(patch.object(auth, "_is_inside_docker", return_value=False))
        self.client = self.enterContext(patch.object(auth.msal, "PublicClientApplication", autospec=True))
        self.cache = self.enterContext(patch.object(auth.msal, "SerializableTokenCache", autospec=True))
        self.app = self.client.return_value
        self.app.token_cache = self.cache.return_value
        self.app.get_accounts.return_value = [PERSONAL]
        self.app.acquire_token_interactive.return_value = {"access_token": "browser-token"}
        self.app.acquire_token_silent_with_error.return_value = {"access_token": "cached-token"}
        self.app.token_cache.serialize.return_value = "updated local cache"

    def test_lazy_creation_fresh_cache_and_interactive_settings(self):
        login = auth.MicrosoftLogin(APP, "prior cache")
        self.assertEqual(login.serialize(), "prior cache")
        self.client.assert_not_called()
        self.cache.assert_not_called()
        login.sign_in()
        self.cache.return_value.deserialize.assert_not_called()
        self.client.assert_called_once_with(
            APP, authority="https://login.microsoftonline.com/consumers", token_cache=self.cache.return_value,
            timeout=(5, 15), instance_discovery=False, enable_pii_log=False, http_cache={},
        )
        options = self.app.acquire_token_interactive.call_args.kwargs
        self.assertEqual(options["scopes"], SCOPE)
        self.assertNotIn("extra_scopes_to_consent", options)
        self.assertEqual(options["prompt"], "select_account")
        self.assertEqual(options["port"], 0)
        self.assertTrue(0 < options["timeout"] <= 180)
        self.assertEqual((login.home_id, login.username), ("first.personal", PERSONAL["username"]))
        self.assertEqual(login.token(), "cached-token")
        self.app.acquire_token_silent_with_error.assert_called_once_with(scopes=SCOPE, account=PERSONAL)
        self.app.acquire_token_interactive.assert_called_once()
        self.client.assert_called_once()
        self.assertEqual(login.serialize(), "updated local cache")

    def test_silent_uses_exact_saved_identity_and_rotated_cache(self):
        self.app.get_accounts.return_value = [OTHER, PERSONAL]
        login = auth.MicrosoftLogin(APP, "saved state", "first.personal")
        self.assertEqual(login.token(), "cached-token")
        self.app.token_cache.deserialize.assert_called_once_with("saved state")
        self.app.acquire_token_silent_with_error.assert_called_once_with(scopes=SCOPE, account=PERSONAL)
        self.assertEqual(login.username, PERSONAL["username"])
        self.assertEqual(login.serialize(), "updated local cache")
        self.app.acquire_token_interactive.assert_not_called()

    def test_missing_cache_or_identity_never_launches_discovery(self):
        for state, account in (("", ""), ("saved", ""), ("", "missing")):
            with self.subTest(state=state, account=account), self.assertRaises(UserSyncError):
                auth.MicrosoftLogin(APP, state, account).token()
        self.client.assert_not_called()

    def test_wrong_missing_duplicate_or_business_account_never_refreshes(self):
        for accounts in ([OTHER], [], [PERSONAL, PERSONAL], [dict(PERSONAL, realm="organizations")]):
            self.app.get_accounts.return_value = accounts
            with self.subTest(accounts=accounts), self.assertRaises(UserSyncError) as caught:
                auth.MicrosoftLogin(APP, "saved", "first.personal").token()
            self.assertFalse(caught.exception.retryable)
        self.app.acquire_token_silent_with_error.assert_not_called()
        self.app.acquire_token_interactive.assert_not_called()

    def test_failed_relogin_does_not_replace_an_existing_directory(self):
        login = auth.MicrosoftLogin(APP, "original", "first.personal")
        for accounts in ([OTHER], [OTHER, PERSONAL], []):
            self.app.get_accounts.return_value = accounts
            with self.subTest(accounts=accounts), self.assertRaises(UserSyncError):
                login.sign_in()
            self.assertEqual(login.serialize(), "original")
            self.assertEqual(login.home_id, "first.personal")
        self.app.get_accounts.return_value = [PERSONAL]
        self.app.acquire_token_interactive.return_value = {
            "access_token": MARKER, "id_token_claims": {"tid": "organization-tenant"}}
        with self.assertRaises(UserSyncError):
            login.sign_in()
        self.assertEqual(login.serialize(), "original")

    def test_renewal_failures_never_expose_provider_details_or_prompt(self):
        for response, retryable in (
            (None, False),
            ({"error": "invalid_grant", "error_description": MARKER}, False),
            ({"error": "temporarily_unavailable", "error_description": MARKER}, True),
            ({"error": "invalid_scope", "error_description": MARKER}, False),
            ({"access_token": ""}, False),
        ):
            self.app.acquire_token_silent_with_error.return_value = response
            with self.subTest(response=response), self.assertRaises(UserSyncError) as caught:
                auth.MicrosoftLogin(APP, "saved", "first.personal").token()
            self.assertEqual(caught.exception.retryable, retryable)
            self.assertNotIn(MARKER, str(caught.exception))
        self.app.acquire_token_interactive.assert_not_called()

    def test_browser_timeout_cancellation_network_failure_and_bad_cache_are_sanitized(self):
        for exc, retryable in (
            (auth.msal.BrowserInteractionTimeoutError(MARKER), False),
            (ConnectionError(MARKER), True),
            (RuntimeError(MARKER), False),
        ):
            self.app.acquire_token_interactive.side_effect = exc
            with self.subTest(exc=type(exc)), self.assertRaises(UserSyncError) as caught:
                auth.MicrosoftLogin(APP).sign_in()
            self.assertEqual(caught.exception.retryable, retryable)
            self.assertNotIn(MARKER, str(caught.exception))
            self.assertTrue(caught.exception.__suppress_context__)
        self.app.acquire_token_interactive.side_effect = None
        self.app.acquire_token_interactive.return_value = {"error": "access_denied", "error_description": MARKER}
        with self.assertRaisesRegex(UserSyncError, "取消") as caught:
            auth.MicrosoftLogin(APP).sign_in()
        self.assertNotIn(MARKER, str(caught.exception))
        self.app.token_cache.deserialize.side_effect = ValueError(MARKER)
        with self.assertRaises(UserSyncError) as caught:
            auth.MicrosoftLogin(APP, "invalid", "first.personal").token()
        self.assertNotIn(MARKER, str(caught.exception))
        self.app.acquire_token_silent_with_error.assert_not_called()

    def test_no_wildcard_callback_or_invalid_public_application(self):
        with self.assertRaises(UserSyncError):
            auth.MicrosoftLogin("invalid").sign_in()
        with self.assertRaises(UserSyncError):
            auth.MicrosoftLogin("00000000-0000-0000-0000-000000000000").sign_in()
        self.container.return_value = True
        with self.assertRaises(UserSyncError):
            auth.MicrosoftLogin(APP).sign_in()
        self.client.assert_not_called()
