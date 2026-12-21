package io.pureview.remote;

import java.io.IOException;
import java.util.Locale;
import java.util.regex.Pattern;
import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;
import io.pureview.remote.GraphDirectory.SyncError;

/** Check effective access on a personal app-folder item if Graph returns a shared facet. */
final class GraphPrivacy {
    private static final Pattern GUID = Pattern.compile("[a-fA-F0-9]{8}-(?:[a-fA-F0-9]{4}-){3}[a-fA-F0-9]{12}");
    private static final Pattern CID = Pattern.compile("[a-fA-F0-9]{16}");
    // String.strip() is newer than our minimum Android version.
    private static final Pattern PUBLIC = Pattern.compile("[\\s\\p{Z}\\u0085]*(?:anonymous|organization)[\\s\\p{Z}\\u0085]*");
    private final String target;

    private GraphPrivacy(JSONObject item) {
        target = item.optJSONObject("folder") == null ? "授权文件" : "应用目录";
    }

    interface Loader {
        JSONObject load(String url) throws IOException, JSONException;
    }

    private SyncError unknown() {
        return new SyncError("OneDrive " + target + "的权限信息不完整，已停止同账号连接。（AC-ACL）");
    }

    private SyncError shared(String reason) {
        return new SyncError("OneDrive " + target + reason + "，已停止同账号连接。（AC-SHARE）");
    }

    static void verify(JSONObject item, String appId, Loader loader) throws SyncError {
        new GraphPrivacy(item).verifyItem(item, appId, loader);
    }

    private void verifyItem(JSONObject item, String appId, Loader loader) throws SyncError {
        if (!item.isNull("deleted") || !item.isNull("remoteItem")) throw unknown();
        if (item.isNull("shared")) return;
        JSONObject facet = item.optJSONObject("shared");
        if (facet == null) throw unknown();
        // Graph deprecated scope. Unknown strings cannot establish either privacy or exposure.
        if (!facet.isNull("scope")) {
            Object scope = facet.opt("scope");
            if (!(scope instanceof String)) throw unknown();
            if (PUBLIC.matcher(((String) scope).toLowerCase(Locale.ROOT)).matches()) {
                throw shared("已设为公开或组织范围");
            }
        }

        // Do not infer ownership from the folder creator or the last writer.
        String owner = null;
        if (!facet.isNull("owner")) {
            JSONObject set = facet.optJSONObject("owner");
            owner = set == null ? null : id(set.optJSONObject("user"));
            if (owner == null) throw unknown();
        }
        JSONObject page;
        try {
            page = loader.load(GraphDirectory.ITEMS + GraphDirectory.itemId(item) + "/permissions");
        } catch (Exception malformed) {
            throw unknown();
        }
        JSONArray list = page == null ? null : page.optJSONArray("value");
        if (list == null || !page.isNull("@odata.nextLink")
                || (page.has("@odata.count") && !Integer.valueOf(list.length()).equals(page.opt("@odata.count")))) {
            throw unknown();
        }
        for (int i = 0; i < list.length(); i++) {
            JSONObject grant = list.optJSONObject(i);
            if (grant == null) throw unknown();
            if (!grant.isNull("link")) throw shared("存在共享链接");
            if (!grant.isNull("invitation")) throw shared("存在共享邀请");
            JSONArray roles = grant.optJSONArray("roles");
            if (roles == null || roles.length() == 0) throw unknown();
            for (int j = 0; j < roles.length(); j++) {
                Object role = roles.opt(j);
                if (!"owner".equals(role) && !"read".equals(role) && !"write".equals(role))
                    throw unknown();
            }
            boolean seen = false;
            for (String field : new String[]{"grantedTo", "grantedToV2"}) {
                if (grant.isNull(field)) continue;
                check(grant.optJSONObject(field), owner, appId);
                seen = true;
            }
            for (String field : new String[]{"grantedToIdentities", "grantedToIdentitiesV2"}) {
                if (grant.isNull(field)) continue;
                JSONArray sets = grant.optJSONArray(field);
                if (sets == null || sets.length() == 0) throw unknown();
                for (int j = 0; j < sets.length(); j++) check(sets.optJSONObject(j), owner, appId);
                seen = true;
            }
            if (!seen) throw unknown();
        }
    }

    private static String id(JSONObject actor) {
        Object id = actor == null ? null : actor.opt("id");
        return id instanceof String && ((String) id).matches("[!-~]{1,256}") ? (String) id : null;
    }

    private void check(JSONObject actors, String owner, String appId) throws SyncError {
        if (actors == null || actors.length() != 1) throw unknown();
        if (actors.has("user")) {
            String user = id(actors.optJSONObject("user"));
            if (owner == null || user == null) throw unknown();
            // Only recognized hexadecimal identifiers are case-insensitive. Other IDs are opaque.
            if (owner.equals(user) || ((CID.matcher(owner).matches() || GUID.matcher(owner).matches())
                    && owner.equalsIgnoreCase(user))) return;
            throw shared("允许其他账号访问");
        }
        if (actors.has("application")) {
            String application = id(actors.optJSONObject("application"));
            if (application == null || appId == null || !GUID.matcher(appId).matches()) throw unknown();
            if (appId.equalsIgnoreCase(application)) return;
            throw shared("允许其他应用访问");
        }
        throw shared("允许其他访问者访问");
    }
}
