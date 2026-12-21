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
    private static final String UNKNOWN = "的权限信息不完整，已停止同账号连接。（AC-ACL）";
    private static final String OTHER_USER = shared("允许其他账号访问");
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

    private static String shared(String reason) {
        return reason + "，已停止同账号连接。（AC-SHARE）";
    }

    private static void rejected(String message, JSONObject item, GraphPrivacy.Loader loader) {
        GraphDirectory.SyncError error = assertThrows(GraphDirectory.SyncError.class,
                () -> GraphPrivacy.verify(item, APP, loader));
        assertEquals("OneDrive " + (item.has("folder") ? "应用目录" : "授权文件") + message, error.getMessage());
        assertFalse(error.getMessage().contains(PRIVATE));
        assertFalse(error.getMessage().contains(APP));
        assertFalse(error.getMessage().contains("alice"));
        assertNull(error.getCause());
    }

    @Test public void noLookupForUnsharedOrAlreadyDisallowedItems() throws Exception {
        GraphPrivacy.verify(new JSONObject(), APP, NO_REQUEST);
        GraphPrivacy.verify(new JSONObject().put("shared", JSONObject.NULL), APP, NO_REQUEST);
        for (String field : new String[]{"remoteItem", "deleted"}) {
            rejected(UNKNOWN, item().put(field, new JSONObject()), NO_REQUEST);
        }
        for (String scope : new String[]{"anonymous", "organization", " \tANonyMous ", "\u3000OrGaNiZaTion\n"}) {
            JSONObject value = item().put("shared", new JSONObject().put("scope", scope));
            rejected(shared("已设为公开或组织范围"), value, NO_REQUEST);
            rejected(shared("已设为公开或组织范围"), value.put("folder", new JSONObject()), NO_REQUEST);
        }
        for (Object scope : new Object[]{1, false, new JSONArray(), new JSONObject()}) {
            rejected(UNKNOWN, item().put("shared", new JSONObject().put("scope", scope)), NO_REQUEST);
        }
        rejected(UNKNOWN, item().put("shared", PRIVATE), NO_REQUEST);
        rejected(UNKNOWN, item().put("id", "../" + PRIVATE), NO_REQUEST);
    }

    @Test public void deprecatedScopeNeverSubstitutesForCompletePermissions() throws Exception {
        for (Object scope : new Object[]{JSONObject.NULL, "", " \t ", PRIVATE, "users", "unknownFutureValue"}) {
            JSONObject source = item();
            source.getJSONObject("shared").put("scope", scope);
            JSONObject owner = grant("owner", actor("user", "alice"));
            JSONObject app = grant("write", actor("application", APP));
            for (JSONObject result : new JSONObject[]{page(), page(owner), page(owner, app), page(app)}) {
                List<String> requests = new ArrayList<>();
                GraphPrivacy.verify(source, APP, url -> {
                    requests.add(url);
                    return result;
                });
                assertEquals(List.of(GraphDirectory.ITEMS + "item!1/permissions"), requests);
            }
            rejected(OTHER_USER, source, url -> page(owner, grant("read", actor("user", PRIVATE))));
            rejected(UNKNOWN, source, url -> page(owner).put("@odata.nextLink", PRIVATE));
            rejected(UNKNOWN, source.put("folder", new JSONObject()), url -> { throw new IOException(PRIVATE); });
        }
    }

    @Test public void comparesOnlyCanonicalHexOwnerIdsWithoutRegardToCase() throws Exception {
        for (String owner : new String[]{"abcdef0123456789", "db982c8a-6c21-4eae-9a0b-aac7387cff31"}) {
            JSONObject source = item();
            source.getJSONObject("shared").put("owner", actor("user", owner));
            GraphPrivacy.verify(source, APP, url -> page(grant("read", actor("user", owner.toUpperCase(java.util.Locale.ROOT)))));
            rejected(OTHER_USER, source, url -> page(grant("read", actor("user", "0" + owner))));
        }
        for (String owner : new String[]{"alice", "abcde0123456789", "abcdef01234567890", "zbcdef0123456789",
                "db982c8a6c214eae9a0baac7387cff31", "{db982c8a-6c21-4eae-9a0b-aac7387cff31}"}) {
            JSONObject source = item();
            source.getJSONObject("shared").put("owner", actor("user", owner));
            GraphPrivacy.verify(source, APP, url -> page(grant("owner", actor("user", owner))));
            String other = owner.toUpperCase(java.util.Locale.ROOT);
            rejected(OTHER_USER, source, url -> page(grant("owner", actor("user", other))));
        }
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
        rejected(OTHER_USER, item(), url -> page(grant("owner", actor("user", PRIVATE))));
        rejected(shared("允许其他应用访问"), item(),
                url -> page(grant("write", actor("application", "bbbbbbbb-1234-4321-abcd-123456789abc"))));
        for (String type : new String[]{"guest", "group", PRIVATE}) {
            rejected(shared("允许其他访问者访问"), item(), url -> page(grant("owner", actor(type, PRIVATE))));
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
        rejected(OTHER_USER, item(), url -> page(allowed, grant("read", extra)));
        rejected(OTHER_USER, item(), url -> page(grant("read", extra).put("grantedTo", actor("user", "alice"))));
        for (String field : new String[]{"grantedToIdentities", "grantedToIdentitiesV2"}) {
            JSONArray identities = new JSONArray().put(actor("application", APP)).put(extra);
            rejected(OTHER_USER, item(), url -> page(grant("read", actor("user", "alice")).put(field, identities)));
        }
        for (String field : new String[]{"invitation", "link"}) {
            String reason = shared(field.equals("invitation") ? "存在共享邀请" : "存在共享链接");
            rejected(reason, item(), url -> page(grant("write", actor("user", "alice"))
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
