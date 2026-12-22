"""Personal OneDrive public-client login. The caller protects all cache data."""
from __future__ import annotations

from copy import deepcopy
import logging
from uuid import UUID

import msal
from msal.oauth2cli.authcode import _is_inside_docker
from requests.exceptions import RequestException

from cloud_errors import UserSyncError


_AUTHORITY = "https://login.microsoftonline.com/consumers"
_DISCOVERY_GET = f"GET {_AUTHORITY}/v2.0/.well-known/openid-configuration "
_discovery = {}
_PERSONAL_TENANT = "9188040d-6c67-4c5b-b112-36a304b66dad"
_SCOPE = "Files.ReadWrite.AppFolder"
_LOGIN_AGAIN = "OneDrive 登录已失效，请重新登录个人 Microsoft 账户。"
_WRONG_ACCOUNT = "Microsoft 账户与当前设备目录不匹配，请使用原个人账户重新登录。"
_APP_SETTINGS = "请检查 Microsoft 应用的客户端 ID、个人账户支持、桌面重定向地址和应用文件夹权限。"
_TEMPORARY = "暂时无法连接 Microsoft 登录服务，请检查网络后重试。"


def _remember_discovery(http_cache):
    """Publish only MSAL's successful public discovery GET and its original expiry."""
    global _discovery
    # MSAL 1.40 keeps its expiry index beside the responses. A changed cache
    # format or any additional request just disables this optimization.
    if len(http_cache) != 2 or "_index_" not in http_cache:
        return
    (key,) = http_cache.keys() - {"_index_"}
    response = http_cache[key]
    if (not isinstance(key, str) or not key.startswith(_DISCOVERY_GET)
            or set(getattr(response, "__dict__", {})) != {"status_code", "text", "headers"}
            or response.status_code != 200 or not isinstance(response.text, str)):
        return
    snapshot = deepcopy(http_cache)
    snapshot[key].headers = {}  # No cookies or request identifiers between workers.
    _discovery = snapshot


def _access_token(result: dict | None) -> str:
    # Never expose OAuth error descriptions or redirect URLs in logs or the GUI.
    if not isinstance(result, dict):
        raise UserSyncError(_LOGIN_AGAIN)
    error = result.get("error")
    if error in ("temporarily_unavailable", "server_error", "too_many_requests", "service_not_available"):
        raise UserSyncError(_TEMPORARY, retryable=True)
    if error in ("invalid_client", "unauthorized_client", "invalid_request", "invalid_scope"):
        raise UserSyncError(_APP_SETTINGS)
    if error in ("access_denied", "abort", "user_cancelled"):
        raise UserSyncError("已取消 Microsoft 登录或未授予 OneDrive 应用文件夹权限。")
    token = result.get("access_token")
    if error or not isinstance(token, str) or not token or not token.isprintable():
        raise UserSyncError(_LOGIN_AGAIN)
    tenant = (result.get("id_token_claims") or {}).get("tid")
    if tenant and tenant != _PERSONAL_TENANT:
        raise UserSyncError("请使用个人 Microsoft 账户登录。")
    return token


class MicrosoftLogin:
    """MSAL and its authority discovery are initialized only on a worker's first request."""

    def __init__(self, client_id: str, cache: str = "", home_id: str = ""):
        self._client_id = client_id
        self._state = cache
        self._app = None
        self.home_id = home_id
        self.username = ""

    def _client(self, state: str):
        try:
            public_id = UUID(self._client_id.strip())
            if public_id.int == 0:
                raise ValueError
            client_id = str(public_id)
        except (ValueError, AttributeError, TypeError):
            raise UserSyncError(_APP_SETTINGS) from None
        # MSAL's browser helper can log the authorization URL even at INFO.
        logging.getLogger("msal").setLevel(logging.CRITICAL + 1)
        cache = msal.SerializableTokenCache()
        if state:
            cache.deserialize(state)
        # Workers must never share a mutable cache or a client. Snapshot the
        # public metadata before OAuth can add account-specific HTTP results.
        http_cache = deepcopy(_discovery)
        app = msal.PublicClientApplication(
            client_id, authority=_AUTHORITY, token_cache=cache, timeout=(5, 15),
            instance_discovery=False, enable_pii_log=False, http_cache=http_cache,
        )
        _remember_discovery(http_cache)
        return app

    def sign_in(self) -> None:
        """Open the system browser only in response to an explicit sign-in."""
        self._acquire(interactive=True)

    def token(self) -> str:
        """Silent renewal must never choose another cached account or open a browser."""
        return self._acquire(interactive=False)

    def _acquire(self, *, interactive: bool) -> str:
        try:
            if interactive:
                # MSAL 1.40 binds to every interface in containers. Never
                # start such a listener for the desktop callback.
                if _is_inside_docker():
                    raise UserSyncError("请在 Windows 桌面应用中通过本机浏览器登录。")
                # MSAL supplies PKCE, state and a random localhost callback
                # port. A fresh cache identifies exactly this browser login.
                app = self._client("")
                result = app.acquire_token_interactive(
                    scopes=[_SCOPE], prompt="select_account", timeout=180, port=0,
                    success_template="<meta charset=utf-8>请返回 PureView 查看登录结果，现可关闭此页。",
                    error_template="<meta charset=utf-8>登录未完成，请返回 PureView 重试。",
                )
                token = _access_token(result)
                accounts = app.get_accounts()
            else:
                if not self.home_id or not (self._app or self._state):
                    raise UserSyncError(_LOGIN_AGAIN)
                app = self._app or self._client(self._state)
                accounts = [a for a in app.get_accounts() if a.get("home_account_id") == self.home_id]
            if len(accounts) != 1:
                raise UserSyncError(_WRONG_ACCOUNT)
            account = accounts[0]
            identity = account.get("home_account_id")
            if (not isinstance(identity, str) or not identity or (self.home_id and self.home_id != identity)
                    or account.get("realm") not in (None, "consumers", _PERSONAL_TENANT)):
                raise UserSyncError(_WRONG_ACCOUNT)
            if not interactive:
                token = _access_token(app.acquire_token_silent_with_error(scopes=[_SCOPE], account=account))
            self._app, self.home_id = app, identity
            self._state = ""
            self.username = account.get("username") or ""
            return token
        except UserSyncError:
            raise
        except msal.BrowserInteractionTimeoutError:
            raise UserSyncError("Microsoft 登录超时，请重新登录并在 3 分钟内完成确认。") from None
        except (OSError, RequestException):
            raise UserSyncError(_TEMPORARY, retryable=True) from None
        except Exception:
            raise UserSyncError(_APP_SETTINGS if interactive else _LOGIN_AGAIN) from None

    def serialize(self) -> str:
        """Contains tokens. Pass directly to the caller's local encrypted storage."""
        try:
            return self._app.token_cache.serialize() if self._app else self._state
        except Exception:
            raise UserSyncError("无法保存 Microsoft 登录状态，请重新登录。") from None
