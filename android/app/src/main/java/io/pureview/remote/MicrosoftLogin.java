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

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.security.KeyStore;
import java.util.Arrays;
import java.util.Base64;
import java.util.function.Consumer;
import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;

/** Personal Microsoft accounts, system browser authorization code flow with PKCE.
 * Does not request identity claims or use a client secret. */
final class MicrosoftLogin {
    private static final String AUTHORITY = "https://login.microsoftonline.com/consumers/oauth2/v2.0/";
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
        return id != null && id.matches("(?i)[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}");
    }

    static String scope(boolean appFolder) {
        return "https://graph.microsoft.com/" + (appFolder ? "Files.ReadWrite.AppFolder" : "Files.Read");
    }

    boolean enabled() { return prefs.contains("state"); }
    boolean appFolder() { return prefs.getBoolean("app", false); }
    String clientId() { return prefs.getString("id", ""); }

    private AuthorizationService service() {
        if (service == null) service = new AuthorizationService(activity);
        return service;
    }

    Intent browser(String id, boolean appFolder) {
        if (!validClientId(id)) throw new IllegalArgumentException();
        AuthorizationServiceConfiguration config = new AuthorizationServiceConfiguration(
                Uri.parse(AUTHORITY + "authorize"), Uri.parse(AUTHORITY + "token"));
        Uri redirect = new Uri.Builder().scheme("msauth").authority(activity.getPackageName())
                .appendPath(activity.getString(R.string.login_signature)).build();
        // AppAuth generates a fresh verifier, S256 challenge and state for each request.
        pending = new AuthorizationRequest.Builder(config, id, ResponseTypeValues.CODE, redirect)
                .setScopes(scope(appFolder), "offline_access")
                .setPrompt("select_account").setNonce(null).build();
        if (!"S256".equals(pending.codeVerifierChallengeMethod) || pending.state == null) {
            throw new IllegalStateException();
        }
        pendingAppFolder = appFolder;
        return service().getAuthorizationRequestIntent(pending);
    }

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
    }

    void access(Session session, Consumer<String> result) {
        session.state.performActionWithFreshTokens(service(), (access, identity, error) ->
                result.accept(error == null ? access : null));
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

    // All Android Keystore and storage operations run on the directory worker.
    void save(Session session) throws Exception {
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.ENCRYPT_MODE, key(true));
        cipher.updateAAD(metadata(session.id, session.appFolder));
        byte[] bytes = session.state.jsonSerializeString().getBytes(StandardCharsets.UTF_8);
        try {
            String blob = Base64.getEncoder().encodeToString(cipher.doFinal(bytes));
            if (!prefs.edit().putString("state", blob).putString("id", session.id)
                    .putString("iv", Base64.getEncoder().encodeToString(cipher.getIV()))
                    .putBoolean("app", session.appFolder).commit()) throw new IOException();
        } finally { Arrays.fill(bytes, (byte)0); }
    }

    Session load() throws Exception {
        String id = clientId();
        boolean app = appFolder();
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.DECRYPT_MODE, key(false),
                new GCMParameterSpec(128, Base64.getDecoder().decode(prefs.getString("iv", ""))));
        cipher.updateAAD(metadata(id, app));
        byte[] bytes = cipher.doFinal(Base64.getDecoder().decode(prefs.getString("state", "")));
        try {
            return new Session(AuthState.jsonDeserialize(new String(bytes, StandardCharsets.UTF_8)), id, app);
        } finally { Arrays.fill(bytes, (byte)0); }
    }

    void clear() throws Exception {
        KeyStore store = KeyStore.getInstance(STORE);
        store.load(null);
        store.deleteEntry(KEY);
        if (!prefs.edit().clear().commit()) throw new IOException();
    }

    void dispose() {
        pending = null;
        if (service != null) service.dispose();
        service = null;
    }
}
