"""Identify the signed-in OneDrive user independently of any connection file.

Links describe access, not who wrote a request. Never derive the expected user
from a mailbox, its contents, a display name, the app ID or an address book.
"""
import re
import secrets

from cloud_errors import UserSyncError
import onedrive_graph as graph


IDENTITY = "无法确认授权文件由同一微软用户创建和修改，已拒绝账号连接。（AC-AUTH）"
_PROOF = "无法核实 OneDrive 当前账号，请确认应用登录和文件写入权限。（AC-USER）"
_GUID = re.compile(r"[0-9A-Fa-f]{8}-(?:[0-9A-Fa-f]{4}-){3}[0-9A-Fa-f]{12}")
_CID = re.compile(r"[0-9A-Fa-f]{16}")
ETAG = re.compile(r'"[!#-~]{1,512}"')


def user(identity):
    if identity is None:
        return None
    if not isinstance(identity, dict):
        raise UserSyncError(IDENTITY)
    principal = identity.get("user")
    if principal is None:
        return None
    if not isinstance(principal, dict):
        raise UserSyncError(IDENTITY)
    value = principal.get("id")
    if value is None:
        return None
    if (not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,256}", value)
            or not value.strip("0-") or value.lower() in
            {"anonymous", "unknown", "guest", "none", "null", "system"}):
        raise UserSyncError(IDENTITY)
    # Only standard hexadecimal Microsoft account IDs have case variants.
    return value.lower() if _GUID.fullmatch(value) or _CID.fullmatch(value) else value


def _owner(item):
    if any(item.get(key) is not None for key in ("deleted", "remoteItem")):
        raise UserSyncError("账号授权项是快捷方式或已删除，请检查应用目录。（AC-ITEM）")
    facet = item.get("shared")
    if facet is None:
        return None
    if not isinstance(facet, dict):
        raise UserSyncError(IDENTITY)
    return user(facet.get("owner"))


def actors(item, expected):
    """Reject contradictions even in sparse PUT responses. Require both actors on GET."""
    creator = user(item.get("createdBy"))
    editor = user(item.get("lastModifiedBy"))
    if not expected or any(x and x != expected for x in (creator, editor, _owner(item))):
        raise UserSyncError(IDENTITY)
    return bool(creator and editor)


def _probe(session, token, folder):
    # AppFolder does not guarantee access to /me or /me/drive. A unique create
    # (never an overwrite) supplies Graph's own, immutable creation actor.
    name = f"pvcheck-{secrets.token_hex(16)}.tmp"
    data = secrets.token_hex(16).encode("ascii")
    path = f"{graph._ITEMS}{folder}:/{name}:/content?@microsoft.graph.conflictBehavior=fail"
    headers = {"Authorization": "Bearer " + token, "Accept-Encoding": "identity"}
    create = {**headers, "Content-Type": "application/octet-stream", "If-None-Match": "*"}
    with session.request("PUT", path, data=data, headers=create, stream=True,
                         timeout=(5, 12), allow_redirects=False) as response:
        if response.status_code != 201:
            if response.status_code != 200:
                graph._failure(response.status_code, response.headers)
            raise UserSyncError(_PROOF)
        raw = bytearray()
        for chunk in response.iter_content(8192):
            if len(raw) + len(chunk) > 65536:
                raise UserSyncError(_PROOF)
            raw.extend(chunk)
        receipt = graph._json(raw)
    item_id = graph._id(receipt)
    tag = receipt.get("eTag")
    parent = receipt.get("parentReference")
    if (item_id == folder or receipt.get("name", name) != name or receipt.get("folder") is not None
            or "file" in receipt and not isinstance(receipt["file"], dict)
            or "size" in receipt and (type(receipt["size"]) is not int or receipt["size"] != len(data))
            or parent is not None and (not isinstance(parent, dict) or parent.get("id") not in (None, folder))
            or tag is not None and (not isinstance(tag, str) or not ETAG.fullmatch(tag))):
        raise UserSyncError(_PROOF)
    url = graph._ITEMS + item_id
    item = receipt
    if (not tag or not parent or not parent.get("id")
            or any(receipt.get(k) is None for k in ("name", "file", "size"))
            or not user(receipt.get("createdBy")) or not user(receipt.get("lastModifiedBy"))):
        item = graph._json(graph._fetch(session, token, url))
    version = graph._File.parse(item)
    creator = user(item.get("createdBy"))
    if (version.item_id != item_id or item.get("name") != name or version.size != len(data)
            or not isinstance(item.get("parentReference"), dict) or item["parentReference"].get("id") != folder
            or not ETAG.fullmatch(version.tag) or item.get("eTag") != version.tag
            or tag and version.tag != tag or not creator or not actors(item, creator)):
        raise UserSyncError(_PROOF)
    actors(receipt, creator)
    # Never delete by path, on a collision or after replacement.
    try:
        with session.request("DELETE", url, headers={**headers, "If-Match": version.tag},
                             stream=True, timeout=(5, 12), allow_redirects=False):
            pass
    except OSError:
        pass  # Failed cleanup leaves a random string, never credentials.
    return creator


def identify(root, session, token, previous=None):
    """Called only with a live /me/drive/special/approot, never a shared shortcut."""
    owner = _owner(root)
    if previous and owner and previous != owner:
        raise UserSyncError(IDENTITY)
    return owner or previous or _probe(session, token, graph._id(root))
