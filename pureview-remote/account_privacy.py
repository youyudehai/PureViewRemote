"""Resolve OneDrive's shared facet without inferring public access or ownership."""
import re

from cloud_errors import UserSyncError
import onedrive_graph as graph


_UNKNOWN = "无法核实 OneDrive 访问权限，已停止同账号连接。（AC-ACL）"
_SHARED = "请取消应用目录或连接文件的对外共享后再试。（AC-SHARE）"


def _id(actor):
    value = actor.get("id") if isinstance(actor, dict) else None
    return value if isinstance(value, str) and re.fullmatch(r"[!-~]{1,256}", value) else None


def _recipient(principal, owner, app_id):
    if not isinstance(principal, dict) or len(principal) != 1:
        raise UserSyncError(_UNKNOWN)
    if "user" in principal:
        if not owner:
            raise UserSyncError(_UNKNOWN)
        if _id(principal["user"]) == owner:
            return
    if ("application" in principal and isinstance(app_id, str)
            and re.fullmatch(r"[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}", app_id, re.I | re.ASCII)
            and (_id(principal["application"]) or "").lower() == app_id.lower()):
        return
    raise UserSyncError(_SHARED)


def _grant(grant, owner, app_id):
    if not isinstance(grant, dict):
        raise UserSyncError(_UNKNOWN)
    if grant.get("link") is not None or grant.get("invitation") is not None:
        raise UserSyncError(_SHARED)
    roles = grant.get("roles")
    if not isinstance(roles, list) or not roles or any(r not in ("owner", "read", "write") for r in roles):
        raise UserSyncError(_UNKNOWN)
    recipients = [grant[k] for k in ("grantedTo", "grantedToV2") if grant.get(k) is not None]
    for key in ("grantedToIdentities", "grantedToIdentitiesV2"):
        group = grant.get(key)
        if group is not None:
            if not isinstance(group, list) or not group:
                raise UserSyncError(_UNKNOWN)
            recipients.extend(group)
    if not recipients:
        raise UserSyncError(_UNKNOWN)
    for actor in recipients:
        _recipient(actor, owner, app_id)


def verify(item, app_id, session, token):
    if any(item.get(key) is not None for key in ("deleted", "remoteItem")):
        raise UserSyncError("账号授权项是快捷方式或已删除，请检查应用目录。（AC-ITEM）")
    facet = item.get("shared")
    if facet is None:
        return
    if not isinstance(facet, dict):
        raise UserSyncError(_UNKNOWN)
    if facet.get("scope") not in (None, "users"):
        raise UserSyncError(_SHARED)
    owner = None
    if facet.get("owner") is not None:
        identity = facet["owner"]
        owner = _id(identity.get("user")) if isinstance(identity, dict) else None
        if not owner:
            raise UserSyncError(_UNKNOWN)
    # Neither the folder creator nor the most recent writer establishes ownership.
    url = graph._ITEMS + graph._id(item) + "/permissions"
    try:
        with session.request("GET", url, headers={"Authorization": "Bearer " + token,
                             "Accept-Encoding": "identity", "Cache-Control": "no-cache"},
                             timeout=(5, 12), stream=True, allow_redirects=False) as response:
            if response.status_code != 200:
                raise UserSyncError(_UNKNOWN)
            data = bytearray()
            for chunk in response.iter_content(8192):
                if len(data) + len(chunk) > 32768:
                    raise UserSyncError(_UNKNOWN)
                data.extend(chunk)
            page = graph._json(data)
    except Exception:
        raise UserSyncError(_UNKNOWN) from None
    entries = page.get("value")
    if (not isinstance(entries, list) or page.get("@odata.nextLink") is not None
            or "@odata.count" in page and (type(page["@odata.count"]) is not int
                                          or page["@odata.count"] != len(entries))):
        raise UserSyncError(_UNKNOWN)
    for grant in entries:
        _grant(grant, owner, app_id)
