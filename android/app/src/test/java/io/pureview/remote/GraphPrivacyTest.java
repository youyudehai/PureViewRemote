package io.pureview.remote;

import java.util.Locale;
import org.json.JSONException;
import org.json.JSONObject;
import org.junit.Test;
import static org.junit.Assert.*;

/** Synthetic Graph author metadata only. */
public final class GraphPrivacyTest {
    private static final String PRIVATE = "synthetic_private_value";

    private static JSONObject user(Object id) throws JSONException {
        return new JSONObject().put("user", new JSONObject().put("id", id));
    }

    private static JSONObject file(Object creator, Object editor) throws JSONException {
        return new JSONObject().put("createdBy", user(creator)).put("lastModifiedBy", user(editor));
    }

    private static JSONObject root() throws JSONException {
        return file("creator", "editor").put("folder", new JSONObject());
    }

    private static JSONObject shared(Object owner) throws JSONException {
        return new JSONObject().put("owner", user(owner));
    }

    private static void rejected(org.junit.function.ThrowingRunnable attempt) {
        GraphDirectory.SyncError error = assertThrows(GraphDirectory.SyncError.class, attempt);
        assertFalse(error.getMessage().contains(PRIVATE));
        assertTrue(error.getMessage().contains("AC-"));
        assertNull(error.getCause());
    }

    @Test public void rootIdentityComesOnlyFromLiveAppFolderOwner() throws Exception {
        assertNull(GraphPrivacy.rootOwner(root()));
        assertNull(GraphPrivacy.rootOwner(root().put("shared", new JSONObject())));
        JSONObject app = new JSONObject().put("application", new JSONObject().put("id", PRIVATE));
        assertNull(GraphPrivacy.rootOwner(root().put("shared", new JSONObject().put("owner", app))));
        assertEquals("alice", GraphPrivacy.rootOwner(root().put("shared", shared("alice"))));
        for (String field : new String[]{"remoteItem", "deleted", "file"}) {
            rejected(() -> GraphPrivacy.rootOwner(root().put(field, new JSONObject())));
        }
        rejected(() -> GraphPrivacy.rootOwner(file("alice", "alice")));
        rejected(() -> GraphPrivacy.rootOwner(root().put("shared", PRIVATE)));
        rejected(() -> GraphPrivacy.rootOwner(root().put("shared", new JSONObject().put("owner", PRIVATE))));
    }

    @Test public void sharedScopeCannotEstablishOrReplaceIdentity() throws Exception {
        for (String scope : new String[]{"anonymous", "users", "organization", "", PRIVATE}) {
            JSONObject facet = shared("alice").put("scope", scope);
            assertEquals("alice", GraphPrivacy.rootOwner(root().put("shared", facet)));
            assertTrue(GraphPrivacy.verified(file("alice", "alice").put("shared", facet), "alice"));
            rejected(() -> GraphPrivacy.verified(file(PRIVATE, PRIVATE).put("shared", facet), "alice"));
            rejected(() -> GraphPrivacy.verified(file("alice", "alice").put("shared", facet), PRIVATE));
        }
        rejected(() -> GraphPrivacy.verified(file("alice", "alice").put("shared", shared(PRIVATE)), "alice"));
        rejected(() -> GraphPrivacy.verified(file("alice", "alice"), null));
    }

    @Test public void bothAuthorsMustMatchEvenWhenOneProjectionIsSparse() throws Exception {
        assertEquals("alice", GraphPrivacy.probeWriter(file("alice", "alice")));
        rejected(() -> GraphPrivacy.probeWriter(file("alice", PRIVATE)));
        rejected(() -> GraphPrivacy.probeWriter(file("alice", "alice").put("shared", shared(PRIVATE))));
        for (String field : new String[]{"lastModifiedBy", "createdBy"}) {
            assertFalse(GraphPrivacy.verified(new JSONObject().put(field, user("alice")), "alice"));
            assertNull(GraphPrivacy.probeWriter(new JSONObject().put(field, user("alice"))));
            rejected(() -> GraphPrivacy.verified(new JSONObject().put(field, user(PRIVATE)), "alice"));
            rejected(() -> GraphPrivacy.verified(file("alice", "alice").put(field, user(PRIVATE)), "alice"));
            rejected(() -> GraphPrivacy.verified(file("alice", "alice").put(field, PRIVATE), "alice"));
        }
        for (String field : new String[]{"remoteItem", "deleted", "folder"}) {
            rejected(() -> GraphPrivacy.verified(file("alice", "alice").put(field, new JSONObject()), "alice"));
        }
        JSONObject actor = new JSONObject().put("application", new JSONObject().put("id", PRIVATE));
        assertFalse(GraphPrivacy.verified(file("alice", "alice").put("createdBy", actor), "alice"));
    }

    @Test public void rejectsAnonymousOrMalformedIdentifiers() throws Exception {
        for (Object invalid : new Object[]{"", " ", "x\nx", "0", "----", "-0-0-", "0000000000000000",
                "00000000-0000-0000-0000-000000000000", "Anonymous", "UNKNOWN", "Guest", "None", "null",
                "System", 1234, true, new JSONObject(), "a".repeat(257)}) {
            rejected(() -> GraphPrivacy.rootOwner(root().put("shared", shared(invalid))));
            rejected(() -> GraphPrivacy.probeWriter(file(invalid, invalid)));
            rejected(() -> GraphPrivacy.verified(file("alice", invalid), "alice"));
        }
    }

    @Test public void comparesOnlyCanonicalHexOwnerIdsWithoutRegardToCase() throws Exception {
        for (String owner : new String[]{"abcdef0123456789", "db982c8a-6c21-4eae-9a0b-aac7387cff31"}) {
            String upper = owner.toUpperCase(Locale.ROOT);
            assertTrue(GraphPrivacy.verified(file(upper, owner).put("shared", shared(upper)), owner));
            assertEquals(upper, GraphPrivacy.probeWriter(file(upper, owner)));
            rejected(() -> GraphPrivacy.verified(file(owner, "0" + upper), owner));
        }
        for (String owner : new String[]{"alice", "abcde0123456789", "abcdef01234567890", "zbcdef0123456789",
                "db982c8a6c214eae9a0baac7387cff31", "{db982c8a-6c21-4eae-9a0b-aac7387cff31}"}) {
            assertTrue(GraphPrivacy.verified(file(owner, owner), owner));
            rejected(() -> GraphPrivacy.verified(file(owner, owner.toUpperCase(Locale.ROOT)), owner));
        }
    }
}
