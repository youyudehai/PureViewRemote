package io.pureview.remote;

import java.io.IOException;
import java.util.ArrayList;
import java.util.List;
import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;
import org.junit.Test;
import static org.junit.Assert.*;

/** Synthetic OneDrive personal permission responses. No live account or network. */
public final class GraphPrivacyTest {
    private static final String APP = "aaaaaaaa-1234-4321-abcd-123456789abc";
    private static final String PRIVATE = "synthetic_private_value";
    private static final String UNKNOWN = "无法核实 OneDrive 访问权限，已停止同账号连接。（AC-ACL）";
    private static final String SHARED = "请取消应用目录或连接文件的对外共享后再试。（AC-SHARE）";
    private static final GraphPrivacy.Loader NO_REQUEST = url -> {
        throw new AssertionError("Unexpected permission request");
    };

    private static JSONObject actor(String type, String id) throws JSONException {
        return new JSONObject().put(type, new JSONObject().put("id", id));
    }

    private static JSONObject item() throws JSONException {
        return new JSONObject().put("id", "item!1").put("shared", new JSONObject()
                .put("scope", "users").put("owner", actor("user", "alice")));
    }

    private static JSONObject grant(String role, JSONObject recipient) throws JSONException {
        return new JSONObject().put("roles", new JSONArray().put(role)).put("grantedToV2", recipient);
    }

    private static JSONObject page(Object... grants) throws JSONException {
        return new JSONObject().put("value", new JSONArray(grants)).put("@odata.count", grants.length);
    }

    private static void rejected(String message, JSONObject item, GraphPrivacy.Loader loader) {
        GraphDirectory.SyncError error = assertThrows(GraphDirectory.SyncError.class,
                () -> GraphPrivacy.verify(item, APP, loader));
        assertEquals(message, error.getMessage());
        assertFalse(error.getMessage().contains(PRIVATE));
        assertNull(error.getCause());
    }

    @Test public void noLookupForUnsharedOrAlreadyDisallowedItems() throws Exception {
        GraphPrivacy.verify(new JSONObject(), APP, NO_REQUEST);
        GraphPrivacy.verify(new JSONObject().put("shared", JSONObject.NULL), APP, NO_REQUEST);
        for (String field : new String[]{"remoteItem", "deleted"}) {
            rejected(UNKNOWN, item().put(field, new JSONObject()), NO_REQUEST);
        }
        for (String scope : new String[]{"anonymous", "organization"}) {
            rejected(SHARED, item().put("shared", new JSONObject().put("scope", scope)), NO_REQUEST);
        }
        rejected(UNKNOWN, item().put("shared", PRIVATE), NO_REQUEST);
        rejected(UNKNOWN, item().put("id", "../" + PRIVATE), NO_REQUEST);
    }

    @Test public void acceptsOnlyCompleteOwnerAndAppOrEmptyPermissions() throws Exception {
        JSONObject owner = grant("owner", actor("user", "alice"));
        JSONObject app = grant("write", actor("application", "AAAAAAAA-1234-4321-ABCD-123456789ABC"));
        for (JSONObject response : new JSONObject[]{page(owner, app), page(owner), page(app), page()}) {
            List<String> requests = new ArrayList<>();
            GraphPrivacy.verify(item(), APP, url -> {
                requests.add(url);
                return response;
            });
            assertEquals(List.of(GraphDirectory.ITEMS + "item!1/permissions"), requests);
        }
        GraphPrivacy.verify(item().put("shared", new JSONObject()), APP, url -> page(app));
    }

    @Test public void rejectsGuestOtherAppUnknownActorAndUnverifiedOwner() throws Exception {
        for (JSONObject actor : new JSONObject[]{actor("user", PRIVATE), actor("guest", PRIVATE),
                actor("group", PRIVATE), actor("application", "bbbbbbbb-1234-4321-abcd-123456789abc")}) {
            rejected(SHARED, item(), url -> page(grant("owner", actor)));
        }
        JSONObject noOwner = item().put("shared", new JSONObject()).put("createdBy", actor("user", "alice"))
                .put("lastModifiedBy", actor("user", "alice"));
        rejected(UNKNOWN, noOwner, url -> page(grant("owner", actor("user", "alice"))));
        JSONObject mixed = actor("user", "alice").put("application", new JSONObject().put("id", APP));
        rejected(UNKNOWN, item(), url -> page(grant("write", mixed)));
    }

    @Test public void checksEveryRecipientAndEveryGrantIncludingLegacyFields() throws Exception {
        JSONObject allowed = grant("read", actor("user", "alice"));
        JSONObject extra = actor("user", PRIVATE);
        rejected(SHARED, item(), url -> page(allowed, grant("read", extra)));
        rejected(SHARED, item(), url -> page(grant("read", extra).put("grantedTo", actor("user", "alice"))));
        for (String field : new String[]{"grantedToIdentities", "grantedToIdentitiesV2"}) {
            JSONArray identities = new JSONArray().put(actor("application", APP)).put(extra);
            rejected(SHARED, item(), url -> page(grant("read", actor("user", "alice")).put(field, identities)));
        }
        for (String field : new String[]{"invitation", "link"}) {
            rejected(SHARED, item(), url -> page(grant("write", actor("user", "alice"))
                    .put(field, new JSONObject().put("value", PRIVATE))));
        }
    }

    @Test public void rejectsIncompleteOrMalformedPermissionListsWithoutFollowingLinks() throws Exception {
        for (JSONObject response : new JSONObject[]{null, new JSONObject(), page(PRIVATE),
                page().put("@odata.nextLink", "https://example.invalid/" + PRIVATE),
                page().put("@odata.count", 1), page().put("value", PRIVATE),
                page(new JSONObject()), page(grant("unrecognized", actor("user", "alice"))),
                page(new JSONObject().put("roles", new JSONArray().put("read")))}) {
            List<String> requests = new ArrayList<>();
            rejected(UNKNOWN, item(), url -> {
                requests.add(url);
                return response;
            });
            assertEquals(List.of(GraphDirectory.ITEMS + "item!1/permissions"), requests);
        }
    }

    @Test public void deniedAndMalformedResponsesNeverExposeProviderDetails() throws Exception {
        rejected(UNKNOWN, item(), url -> { throw new IOException("403 " + PRIVATE); });
        rejected(UNKNOWN, item(), url -> { throw new JSONException(PRIVATE); });
        rejected(UNKNOWN, item(), url -> { throw new IllegalArgumentException(PRIVATE); });
    }
}
