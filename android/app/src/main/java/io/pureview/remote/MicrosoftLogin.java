package io.pureview.remote;

import android.app.Activity;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.net.Uri;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;

import net.openid.appauth.AuthState;
import net.openid.appauth.AuthorizationRequest;
import net.openid.appauth.AuthorizationResponse;
import net.openid.appauth.AuthorizationService;
import net.openid.appauth.AuthorizationServiceConfiguration;
import net.openid.appauth.ResponseTypeValues;
import net.openid.appauth.TokenResponse;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.security.KeyStore;
import java.util.Arrays;
import java.util.Base64;
import java.util.Set;
import java.util.function.Consumer;
import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;

/** Personal Microsoft accounts, system browser authorization code flow with PKCE.
 * Does not request identity claims or use a client secret. */
final class MicrosoftLogin {
    private static final String AUTHORITY = "https://login.microsoftonline.com/consumers/oauth2/v2.0/";
    enum Prompt {
        CHOOSE("select_account"), SIGN_IN("login");
        final String value;
        Prompt(String value) { this.value = value; }
    }
    private static final String KEY = "PureView.OneDrive.v1";
    private static final String STORE = "AndroidKeyStore";
    private final Activity activity;
    private final SharedPreferences prefs;
    private AuthorizationService service;
    private AuthorizationRequest pending;
    private boolean pendingAppFolder;

    MicrosoftLogin(Activity activity) {
        this.activity = activity;
        prefs = activity.getSharedPreferences("onedrive", Context.MODE_PRIVATE);
    }

    static boolean validClientId(String id) {
        return id != null && !"00000000-0000-0000-0000-000000000000".equals(id)
                && id.matches("(?i)[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}");
    }

    static String preferredClientId(String saved, String bundled) {
        if (validClientId(saved)) return saved;
        return validClientId(bundled) ? bundled : "";
    }

    /** New logins default to the app folder. Never reinterpret an existing profile on upgrade. */
    static boolean preferredAppFolder(String savedId, boolean savedAppFolder) {
        return !validClientId(savedId) || savedAppFolder;
    }

    static String scope(boolean appFolder) {
        return "https://graph.microsoft.com/" + (appFolder ? "Files.ReadWrite.AppFolder" : "Files.Read");
    }

    static boolean matchesGrant(String id, boolean appFolder, String authorizedId, String tokenId,
                                Set<String> requested, Set<String> granted) {
        if (!validClientId(id) || !id.equals(authorizedId) || !id.equals(tokenId)) return false;
        String expected = scope(appFolder);
        if (requested == null || requested.size() != 2 || !requested.contains(expected)
                || !requested.contains("offline_access")) return false;
        // OAuth can omit scope for an unchanged grant. Graph may return short names.
        if (granted == null) return true;
        String shortName = expected.substring(expected.lastIndexOf('/') + 1);
        for (String value : granted) {
            if (expected.equalsIgnoreCase(value) || shortName.equalsIgnoreCase(value)) return true;
        }
        return false;
    }

    boolean enabled() { return prefs.contains("state"); }
    boolean appFolder() { return prefs.getBoolean("app", false); }
    String clientId() { return prefs.getString("id", ""); }

    private AuthorizationService service() {
        if (service == null) service = new AuthorizationService(activity);
        return service;
    }

    Uri redirectUri() {
        // The copied URI must have exactly the same escaping as the authorization request.
        return new Uri.Builder().scheme("msauth").authority(activity.getPackageName())
                .appendPath(activity.getString(R.string.login_signature)).build();
    }

    Intent browser(String id, boolean appFolder, Prompt prompt) {
        if (!validClientId(id)) throw new IllegalArgumentException();
        AuthorizationServiceConfiguration config = new AuthorizationServiceConfiguration(
                Uri.parse(AUTHORITY + "authorize"), Uri.parse(AUTHORITY + "token"));
        // AppAuth generates a fresh verifier, S256 challenge and state for each request.
        // Do not include login_hint: AppAuth persists the complete request in AuthState.
        pending = new AuthorizationRequest.Builder(config, id, ResponseTypeValues.CODE, redirectUri())
                .setScopes(scope(appFolder), "offline_access")
                .setPrompt(prompt.value).setNonce(null).build();
        if (!"S256".equals(pending.codeVerifierChallengeMethod) || pending.state == null) {
            throw new IllegalStateException();
        }
        pendingAppFolder = appFolder;
        return service().getAuthorizationRequestIntent(pending);
    }

    void cancelPending() { pending = null; }

    void complete(Intent data, Consumer<Session> result) {
        AuthorizationRequest original = pending;
        pending = null;
        boolean app = pendingAppFolder;
        AuthorizationResponse response = data == null ? null : AuthorizationResponse.fromIntent(data);
        if (response == null || original == null || response.authorizationCode == null
                || !original.state.equals(response.state)
                || !original.jsonSerialize().toString().equals(response.request.jsonSerialize().toString())) {
            result.accept(null);
            return;
        }
        service().performTokenRequest(response.createTokenExchangeRequest(), (tokens, failure) -> {
            if (tokens == null || failure != null || tokens.accessToken == null) result.accept(null);
            else result.accept(new Session(new AuthState(response, tokens, null), original.clientId, app));
        });
    }

    static final class Session {
        final AuthState state;
        final String id;
        final boolean appFolder;
        Session(AuthState state, String id, boolean appFolder) {
            this.state = state;
            this.id = id;
            this.appFolder = appFolder;
        }

        boolean matchesProfile() {
            AuthorizationResponse auth = state.getLastAuthorizationResponse();
            TokenResponse token = state.getLastTokenResponse();
            return auth != null && token != null && matchesGrant(id, appFolder,
                    auth.request.clientId, token.request.clientId,
                    auth.request.getScopeSet(), token.scope == null ? null : token.getScopeSet());
        }
    }

    void access(Session session, Consumer<String> result) {
        if (!session.matchesProfile()) {
            result.accept(null);
            return;
        }
        session.state.performActionWithFreshTokens(service(), (access, identity, error) ->
                result.accept(error == null && session.matchesProfile() ? access : null));
    }

    private static SecretKey key(boolean create) throws Exception {
        KeyStore store = KeyStore.getInstance(STORE);
        store.load(null);
        if (store.containsAlias(KEY)) return (SecretKey) store.getKey(KEY, null);
        if (!create) throw new IOException();
        KeyGenerator gen = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, STORE);
        gen.init(new KeyGenParameterSpec.Builder(KEY, KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM).setKeySize(256)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE).build());
        return gen.generateKey();
    }

    private static byte[] metadata(String id, boolean app) {
        return (KEY + "/" + id + "/" + scope(app)).getBytes(StandardCharsets.UTF_8);
    }

    private SharedPreferences.Editor record(String id, boolean app, String state, String iv) {
        SharedPreferences.Editor edit = prefs.edit().remove("state").remove("iv").remove("id").remove("app");
        if (validClientId(id)) edit.putString("id", id).putBoolean("app", app);
        if (state != null && iv != null) edit.putString("state", state).putString("iv", iv);
        return edit;
    }

    private void replace(String id, boolean app, String state, String iv) throws IOException {
        // Android updates the in-memory preference map even when its disk commit fails.
        SharedPreferences.Editor previous = record(clientId(), appFolder(),
                prefs.getString("state", null), prefs.getString("iv", null));
        if (!record(id, app, state, iv).commit()) {
            previous.commit();
            throw new IOException();
        }
    }

    // All Android Keystore and storage operations run on the directory worker.
    void save(Session session) throws Exception {
        if (!session.matchesProfile()) throw new IOException();
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.ENCRYPT_MODE, key(true));
        cipher.updateAAD(metadata(session.id, session.appFolder));
        byte[] bytes = session.state.jsonSerializeString().getBytes(StandardCharsets.UTF_8);
        try {
            String blob = Base64.getEncoder().encodeToString(cipher.doFinal(bytes));
            replace(session.id, session.appFolder, blob, Base64.getEncoder().encodeToString(cipher.getIV()));
        } finally { Arrays.fill(bytes, (byte)0); }
    }

    Session load() throws Exception {
        // The bundled defaults are only for starting a new interactive login.
        String id = clientId();
        boolean app = appFolder();
        if (!validClientId(id)) throw new IOException();
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.DECRYPT_MODE, key(false),
                new GCMParameterSpec(128, Base64.getDecoder().decode(prefs.getString("iv", ""))));
        cipher.updateAAD(metadata(id, app));
        byte[] bytes = cipher.doFinal(Base64.getDecoder().decode(prefs.getString("state", "")));
        try {
            return new Session(AuthState.jsonDeserialize(new String(bytes, StandardCharsets.UTF_8)), id, app);
        } finally { Arrays.fill(bytes, (byte)0); }
    }

    void clear(boolean keepConfiguration) throws Exception {
        replace(keepConfiguration ? clientId() : null, appFolder(), null, null);
        KeyStore store = KeyStore.getInstance(STORE);
        store.load(null);
        store.deleteEntry(KEY);
    }

    void dispose() {
        pending = null;
        if (service != null) service.dispose();
        service = null;
    }
}
