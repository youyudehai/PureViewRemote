package io.pureview.remote;

import org.junit.Test;

import static org.junit.Assert.*;

public class LoginCallbackTest {
    private static final String RETURN = "msauth://io.pureview.remote/test%2Bcert%3D";
    private static final String RESULT = "?code=test%2Bcode%3D&state=unique&session_state=ignored";
    private LoginCallback parse(String url) {
        return LoginCallback.parse(url, RETURN, "unique");
    }
    private void unrelated(String url) {
        LoginCallback result = parse(url);
        assertFalse(result.matched);
        assertNull(result.code);
        assertFalse(result.message.contains("unique"));
        assertFalse(result.message.contains("test"));
    }
    @Test public void browserReturnAloneIsNotACallbackAndDoesNotConsumeTheRequest() {
        unrelated(null);
        unrelated("");
        unrelated(RETURN);
        unrelated(RETURN + "?state=unique");
        for (String uri : new String[]{RETURN, "msauth://io.pureview.remote/test+cert=",
                "msauth://io.pureview.remote/test%2bcert%3d"}) {
            LoginCallback result = parse(uri + RESULT);
            assertTrue(result.matched);
            assertEquals("test+code=", result.code);
            assertEquals("", result.message);
        }
    }
    @Test public void oneMatchingStateAndOneCompleteCodeRequired() {
        for (String query : new String[]{"code=one", "state=unique&code=", "state=unrelated&code=a",
                "state=unique&state=unique&code=a", "state=unique&%73tate=unique&code=a",
                "state=unique&code=a&code=b", "code=a&state=unique&error=access_denied",
                "code=a&state=unique&access_token=test", "state=unique&code=b%00",
                "state=unique&code=a&id_token=test", "code=%Q&state=unique"})
            unrelated(RETURN + "?" + query);
        assertTrue(parse(RETURN + RESULT + "#").matched);
        unrelated(RETURN + RESULT + "#access_token=test");
        unrelated(RETURN + RESULT + "&x=" + "a".repeat(32768));
    }
    @Test public void acceptOnlyExpectedApplicationAndSignature() {
        for (String uri : new String[]{"https://io.pureview.remote/test+cert=",
                "msauth://io.pureview.remote.attacker.test/test+cert=",
                "msauth://a@io.pureview.remote/test+cert=", "msauth://io.pureview.remote:25/test+cert=",
                "msauth://io.pureview.remote/test%20cert%3D", RETURN + "/", RETURN + "/../test+cert=",
                RETURN.replace("test", "mismatch"), "msauth:test+cert="})
            unrelated(uri + RESULT);
    }
    @Test public void declineAndExpiredLoginHaveDistinctSafeErrors() {
        for (String error : new String[]{"access_denied", "login_required", "invalid_client", "other"}) {
            LoginCallback result = parse(RETURN + "?error=" + error + "&state=unique&error_description=PRIVATE");
            assertTrue(result.matched);
            assertNull(result.code);
            assertFalse(result.message.contains("PRIVATE"));
            assertFalse(result.message.isEmpty());
        }
        unrelated(RETURN + "?error=access_denied&state=other");
    }
    @Test public void requestsHaveABoundedLifetime() {
        assertFalse(LoginCallback.live(0, 0));
        assertTrue(LoginCallback.live(100, 100));
        assertTrue(LoginCallback.live(100, 99 + LoginCallback.TTL_MS));
        assertFalse(LoginCallback.live(100, 100 + LoginCallback.TTL_MS));
        assertFalse(LoginCallback.live(100, 99));
    }
}
