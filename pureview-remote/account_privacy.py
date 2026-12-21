"""Resolve OneDrive's shared facet without inferring public access or ownership."""
import re

from cloud_errors import UserSyncError
import onedrive_graph as graph


_GUID = re.compile(r"[0-9A-Fa-f]{8}-(?:[0-9A-Fa-f]{4}-){3}[0-9A-Fa-f]{12}")
_CID = re.compile(r"[0-9A-Fa-f]{16}")


def _unknown(target):
    return UserSyncError(f"OneDrive {target}的权限信息不完整，已停止同账号连接。（AC-ACL）")


def _shared(target, reason):
    return UserSyncError(f"OneDrive {target}{reason}，已停止同账号连接。（AC-SHARE）")


def _id(actor):
    value = actor.get("id") if isinstance(actor, dict) else None
    return value if isinstance(value, str) and re.fullmatch(r"[!-~]{1,256}", value) else None


def _recipient(principal, owner, app_id, target):
    if not isinstance(principal, dict) or len(principal) != 1:
        raise _unknown(target)
    if "user" in principal:
        user = _id(principal["user"])
        if not owner or not user:
            raise _unknown(target)
        # Keep arbitrary identifiers opaque. Only hexadecimal CIDs and GUIDs
        # have a fixed representation where case does not change the value.
        if user == owner or ((_GUID.fullmatch(owner) or _CID.fullmatch(owner))
                             and user.lower() == owner.lower()):
            return
        raise _shared(target, "允许其他账号访问")
    if "application" in principal:
        application = _id(principal["application"])
        if not application or not isinstance(app_id, str) or not _GUID.fullmatch(app_id):
            raise _unknown(target)
        if application.lower() == app_id.lower():
            return
        raise _shared(target, "允许其他应用访问")
    raise _shared(target, "允许其他访问者访问")


def _grant(grant, owner, app_id, target):
    if not isinstance(grant, dict):
        raise _unknown(target)
    if grant.get("link") is not None:
        raise _shared(target, "存在共享链接")
    if grant.get("invitation") is not None:
        raise _shared(target, "存在共享邀请")
    roles = grant.get("roles")
    if not isinstance(roles, list) or not roles or any(r not in ("owner", "read", "write") for r in roles):
        raise _unknown(target)
    recipients = [grant[k] for k in ("grantedTo", "grantedToV2") if grant.get(k) is not None]
    for key in ("grantedToIdentities", "grantedToIdentitiesV2"):
        group = grant.get(key)
        if group is not None:
            if not isinstance(group, list) or not group:
                raise _unknown(target)
            recipients.extend(group)
    if not recipients:
        raise _unknown(target)
    for actor in recipients:
        _recipient(actor, owner, app_id, target)


def verify(item, app_id, session, token):
    if any(item.get(key) is not None for key in ("deleted", "remoteItem")):
        raise UserSyncError("账号授权项是快捷方式或已删除，请检查应用目录。（AC-ITEM）")
    facet = item.get("shared")
    if facet is None:
        return
    target = "应用目录" if isinstance(item.get("folder"), dict) else "授权文件"
    if not isinstance(facet, dict):
        raise _unknown(target)
    # Graph has deprecated shared.scope. A new or empty string still requires
    # a complete permissions check, and never establishes privacy by itself.
    scope = facet.get("scope")
    if scope is not None:
        if not isinstance(scope, str):
            raise _unknown(target)
        if scope.strip().lower() in ("anonymous", "organization"):
            raise _shared(target, "已设为公开或组织范围")
    owner = None
    if facet.get("owner") is not None:
        identity = facet["owner"]
        owner = _id(identity.get("user")) if isinstance(identity, dict) else None
        if not owner:
            raise _unknown(target)
    # Neither the folder creator nor the most recent writer establishes ownership.
    url = graph._ITEMS + graph._id(item) + "/permissions"
    try:
        with session.request("GET", url, headers={"Authorization": "Bearer " + token,
                             "Accept-Encoding": "identity", "Cache-Control": "no-cache"},
                             timeout=(5, 12), stream=True, allow_redirects=False) as response:
            if response.status_code != 200:
                raise _unknown(target)
            data = bytearray()
            for chunk in response.iter_content(8192):
                if len(data) + len(chunk) > 32768:
                    raise _unknown(target)
                data.extend(chunk)
            page = graph._json(data)
    except Exception:
        raise _unknown(target) from None
    entries = page.get("value")
    if (not isinstance(entries, list) or page.get("@odata.nextLink") is not None
            or "@odata.count" in page and (type(page["@odata.count"]) is not int
                                          or page["@odata.count"] != len(entries))):
        raise _unknown(target)
    for grant in entries:
        _grant(grant, owner, app_id, target)
