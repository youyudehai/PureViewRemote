package io.pureview.remote;

import java.util.Locale;
import java.util.regex.Pattern;
import org.json.JSONObject;
import io.pureview.remote.GraphDirectory.SyncError;

/** Only Graph's user IDs establish authorship. Sharing status and display names never do. */
final class GraphPrivacy {
    private static final Pattern GUID = Pattern.compile("[a-fA-F0-9]{8}-(?:[a-fA-F0-9]{4}-){3}[a-fA-F0-9]{12}");
    private static final Pattern CID = Pattern.compile("[a-fA-F0-9]{16}");
    private static final String INVALID = "无法核实 OneDrive 当前账号，请确认应用登录和文件写入权限。（AC-USER）";
    private static final String MISMATCH = "授权文件的账号与当前微软账号不一致，已停止连接。（AC-AUTH）";

    private GraphPrivacy() {}

    /** Called only on the authenticated /me/drive/special/approot response. */
    static String rootOwner(JSONObject root) throws SyncError {
        if (root.optJSONObject("folder") == null || !root.isNull("file")
                || !root.isNull("remoteItem") || !root.isNull("deleted")) throw new SyncError(INVALID);
        return owner(root);
    }

    /** Called only for a fresh file created by this login with fail-on-conflict and HTTP 201. */
    static String probeWriter(JSONObject item) throws SyncError {
        return inspect(item, null);
    }

    /** False means a field is absent. Disagreements must fail even on partial responses. */
    static boolean verified(JSONObject item, String expected) throws SyncError {
        if (expected == null) throw new SyncError(INVALID);
        return inspect(item, expected) != null;
    }

    private static String inspect(JSONObject item, String expected) throws SyncError {
        if (!item.isNull("remoteItem") || !item.isNull("folder") || !item.isNull("deleted")) {
            throw new SyncError(INVALID);
        }
        String creator = user(item, "createdBy");
        String editor = user(item, "lastModifiedBy");
        String claimed = owner(item);
        String anchor = expected != null ? expected : creator != null ? creator : editor;
        if (anchor != null && ((creator != null && !same(anchor, creator))
                || (editor != null && !same(anchor, editor))
                || (claimed != null && !same(anchor, claimed)))) throw new SyncError(MISMATCH);
        return creator != null && editor != null ? creator : null;
    }

    // Only recognized hexadecimal identifiers are case-insensitive. Other IDs are opaque.
    private static boolean same(String a, String b) {
        return a.equals(b) || ((CID.matcher(a).matches() || GUID.matcher(a).matches()) && a.equalsIgnoreCase(b));
    }

    private static String owner(JSONObject item) throws SyncError {
        if (item.isNull("shared")) return null;
        JSONObject shared = item.optJSONObject("shared");
        if (shared == null) throw new SyncError(INVALID);
        return user(shared, "owner");
    }

    private static String user(JSONObject metadata, String field) throws SyncError {
        if (metadata.isNull(field)) return null;
        JSONObject identity = metadata.optJSONObject(field);
        if (identity == null) throw new SyncError(INVALID);
        // Some Graph projections include just an application. It cannot identify its user.
        if (identity.isNull("user")) return null;
        JSONObject user = identity.optJSONObject("user");
        if (user == null) throw new SyncError(INVALID);
        if (user.isNull("id")) return null;
        Object raw = user.opt("id");
        if (!(raw instanceof String) || !((String) raw).matches("[!-~]{1,256}")) throw new SyncError(INVALID);
        String value = (String) raw;
        if (value.matches("[0-]+")) throw new SyncError(INVALID);
        return switch (value.toLowerCase(Locale.ROOT)) {
            case "anonymous", "unknown", "guest", "system", "none", "null" -> throw new SyncError(INVALID);
            default -> value;
        };
    }
}
