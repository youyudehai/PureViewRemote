package io.pureview.remote;

import java.io.IOException;
import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;
import io.pureview.remote.GraphDirectory.SyncError;

/** Check effective access on a personal app-folder item if Graph returns a shared facet. */
final class GraphPrivacy {
    private GraphPrivacy() {}

    interface Loader {
        JSONObject load(String url) throws IOException, JSONException;
    }

    private static final String UNKNOWN = "无法核实 OneDrive 访问权限，已停止同账号连接。（AC-ACL）";
    private static final String SHARED = "请取消应用目录或连接文件的对外共享后再试。（AC-SHARE）";

    static void verify(JSONObject item, String appId, Loader loader) throws SyncError {
        if (!item.isNull("deleted") || !item.isNull("remoteItem")) throw new SyncError(UNKNOWN);
        if (item.isNull("shared")) return;
        JSONObject facet = item.optJSONObject("shared");
        if (facet == null) throw new SyncError(UNKNOWN);
        if (!facet.isNull("scope") && !"users".equals(facet.opt("scope"))) throw new SyncError(SHARED);

        // Do not infer ownership from the folder creator or the last writer.
        String owner = null;
        if (!facet.isNull("owner")) {
            JSONObject set = facet.optJSONObject("owner");
            owner = set == null ? null : id(set.optJSONObject("user"));
            if (owner == null) throw new SyncError(UNKNOWN);
        }
        JSONObject page;
        try {
            page = loader.load(GraphDirectory.ITEMS + GraphDirectory.itemId(item) + "/permissions");
        } catch (IOException | JSONException | RuntimeException malformed) {
            throw new SyncError(UNKNOWN);
        }
        JSONArray list = page == null ? null : page.optJSONArray("value");
        if (list == null || !page.isNull("@odata.nextLink")
                || (page.has("@odata.count") && !Integer.valueOf(list.length()).equals(page.opt("@odata.count")))) {
            throw new SyncError(UNKNOWN);
        }
        for (int i = 0; i < list.length(); i++) {
            JSONObject grant = list.optJSONObject(i);
            if (grant == null) throw new SyncError(UNKNOWN);
            if (!grant.isNull("link") || !grant.isNull("invitation")) throw new SyncError(SHARED);
            JSONArray roles = grant.optJSONArray("roles");
            if (roles == null || roles.length() == 0) throw new SyncError(UNKNOWN);
            for (int j = 0; j < roles.length(); j++) {
                Object role = roles.opt(j);
                if (!"owner".equals(role) && !"read".equals(role) && !"write".equals(role))
                    throw new SyncError(UNKNOWN);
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
                if (sets == null || sets.length() == 0) throw new SyncError(UNKNOWN);
                for (int j = 0; j < sets.length(); j++) check(sets.optJSONObject(j), owner, appId);
                seen = true;
            }
            if (!seen) throw new SyncError(UNKNOWN);
        }
    }

    private static String id(JSONObject actor) {
        Object id = actor == null ? null : actor.opt("id");
        return id instanceof String && ((String) id).matches("[!-~]{1,256}") ? (String) id : null;
    }

    private static void check(JSONObject actors, String owner, String appId) throws SyncError {
        if (actors == null || actors.length() != 1) throw new SyncError(UNKNOWN);
        if (actors.has("user")) {
            if (owner == null) throw new SyncError(UNKNOWN);
            if (owner.equals(id(actors.optJSONObject("user")))) return;
        }
        if (actors.has("application") && appId != null
                && appId.matches("(?i)[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}")
                && appId.equalsIgnoreCase(id(actors.optJSONObject("application")))) return;
        throw new SyncError(SHARED);
    }
}
