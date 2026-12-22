package io.pureview.remote;

import android.app.Activity;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.net.Uri;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;

import net.openid.appauth.AuthState;
import net.openid.appauth.AuthorizationException;
import net.openid.appauth.AuthorizationRequest;
import net.openid.appauth.AuthorizationResponse;
import net.openid.appauth.AuthorizationService;
import net.openid.appauth.AuthorizationServiceConfiguration;
import net.openid.appauth.ResponseTypeValues;
import net.openid.appauth.TokenResponse;

import org.json.JSONObject;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.security.KeyStore;
import java.util.Arrays;
import java.util.Base64;
import java.util.Set;
import java.util.function.BiConsumer;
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
    private static final String TRUST = "trusted_v1_";
    private static final String STORE = "AndroidKeyStore";
    private final Activity activity;
    private final SharedPreferences prefs;
    private AuthorizationService service;
    private static final byte[] PENDING_AAD = "PureView.Microsoft.Pending.v1".getBytes(StandardCharsets.UTF_8);
    private static final String START = "login_started", REQUEST = "login_request", IV = "login_iv";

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

    private static boolean requestedScopes(boolean folder, Set<String> scopes) {
        return scopes != null && scopes.size() == 2 && scopes.contains(scope(folder))
                && scopes.contains("offline_access");
    }

    static boolean matchesGrant(String id, boolean appFolder, String authorizedId, String tokenId,
                                Set<String> requested, Set<String> granted) {
        if (!validClientId(id) || !id.equals(authorizedId) || !id.equals(tokenId)) return false;
        if (!requestedScopes(appFolder, requested)) return false;
        String expected = scope(appFolder);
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
    // Fresh on every encrypted save, including account switches under the same client ID.
    String sessionVersion() { return prefs.getString("iv", ""); }

    private AuthorizationService service() {
        if (service == null) service = new AuthorizationService(activity);
        return service;
    }

    Uri redirectUri() {
        // The copied URI must have exactly the same escaping as the authorization request.
        return new Uri.Builder().scheme("msauth").authority(activity.getPackageName())
                .appendPath(activity.getString(R.string.login_signature)).build();
    }

    // Use a regular browser intent. A browser can resume our task before the
    // redirect arrives. No activity-result or lifecycle event ends a login.
    // Methods touching encrypted pending requests run on the directory worker.
    Intent browser(String id, boolean appFolder, Prompt prompt) throws Exception {
        if (!validClientId(id)) throw new IllegalArgumentException();
        AuthorizationServiceConfiguration config = new AuthorizationServiceConfiguration(
                Uri.parse(AUTHORITY + "authorize"), Uri.parse(AUTHORITY + "token"));
        AuthorizationRequest request = new AuthorizationRequest.Builder(
                config, id, ResponseTypeValues.CODE, redirectUri())
                .setScopes(scope(appFolder), "offline_access")
                .setPrompt(prompt.value).setNonce(null).build();
        if (!"S256".equals(request.codeVerifierChallengeMethod) || request.state == null
                || request.codeVerifier == null) throw new IllegalStateException();

        // Keep only the original request, including PKCE, until exchange or expiry.
        // A distinct AAD isolates this ciphertext from a previously signed-in account.
        long start = System.currentTimeMillis();
        byte[] plain = new JSONObject().put("started", start).put("app", appFolder)
                .put("request", request.jsonSerialize()).toString().getBytes(StandardCharsets.UTF_8);
        try {
            Cipher aes = Cipher.getInstance("AES/GCM/NoPadding");
            aes.init(Cipher.ENCRYPT_MODE, key(true));
            aes.updateAAD(PENDING_AAD);
            String encrypted = Base64.getEncoder().encodeToString(aes.doFinal(plain));
            synchronized (MicrosoftLogin.class) {
                if (!prefs.edit().putLong(START, start).putString(REQUEST, encrypted)
                        .putString(IV, Base64.getEncoder().encodeToString(aes.getIV())).commit()) {
                    cancelPending();
                    throw new IOException();
                }
            }
        } finally { Arrays.fill(plain, (byte) 0); }
        return new Intent(Intent.ACTION_VIEW, request.toUri()).addCategory(Intent.CATEGORY_BROWSABLE);
    }

    boolean waiting() { return prefs.contains(REQUEST); }
    long remaining() {
        long start = prefs.getLong(START, 0);
        long now = System.currentTimeMillis();
        return LoginCallback.live(start, now) ? LoginCallback.TTL_MS - (now - start) : 0;
    }

    void cancelPending() throws IOException {
        synchronized (MicrosoftLogin.class) {
            if (!prefs.edit().remove(START).remove(REQUEST).remove(IV).commit()) throw new IOException();
        }
    }

    private static final class Pending {
        final AuthorizationRequest request;
        final boolean folder;
        Pending(AuthorizationRequest request, boolean folder) {
            this.request = request;
            this.folder = folder;
        }
    }

    private Pending pending() throws Exception {
        if (!waiting() || remaining() == 0) throw new IOException();
        Cipher aes = Cipher.getInstance("AES/GCM/NoPadding");
        aes.init(Cipher.DECRYPT_MODE, key(false), new GCMParameterSpec(128,
                Base64.getDecoder().decode(prefs.getString(IV, ""))));
        aes.updateAAD(PENDING_AAD);
        byte[] data = aes.doFinal(Base64.getDecoder().decode(prefs.getString(REQUEST, "")));
        try {
            JSONObject saved = new JSONObject(new String(data, StandardCharsets.UTF_8));
            AuthorizationRequest request = AuthorizationRequest.jsonDeserialize(saved.getJSONObject("request"));
            boolean app = saved.getBoolean("app");
            if (saved.getLong("started") != prefs.getLong(START, 0) || remaining() == 0
                    || !redirectUri().equals(request.redirectUri) || !validClientId(request.clientId)
                    || !(AUTHORITY + "authorize").equals(request.configuration.authorizationEndpoint.toString())
                    || !(AUTHORITY + "token").equals(request.configuration.tokenEndpoint.toString())
                    || !ResponseTypeValues.CODE.equals(request.responseType) || request.state == null
                    || request.codeVerifier == null || !"S256".equals(request.codeVerifierChallengeMethod)
                    || !requestedScopes(app, request.getScopeSet())) throw new IOException();
            return new Pending(request, app);
        } finally { Arrays.fill(data, (byte) 0); }
    }

    Intent retryBrowser() throws Exception {
        synchronized (MicrosoftLogin.class) {
            Pending old = pending();
            return browser(old.request.clientId, old.folder,
                    Prompt.SIGN_IN.value.equals(old.request.prompt) ? Prompt.SIGN_IN : Prompt.CHOOSE);
        }
    }

    static final class Exchange {
        final AuthorizationResponse response;
        final boolean folder;
        final String message;
        Exchange(AuthorizationResponse response, boolean folder, String message) {
            this.response = response;
            this.folder = folder;
            this.message = message;
        }
    }

    // Atomically take a valid response once, even after process recreation.
    // An unrelated callback cannot cancel a newer request or change its scope.
    Exchange consume(String url) throws Exception {
        synchronized (MicrosoftLogin.class) {
            Pending source;
            try { source = pending(); }
            catch (Exception unavailable) {
                cancelPending();
                return new Exchange(null, false, "本次登录已结束或已过期，请重新登录。");
            }
            AuthorizationRequest req = source.request;
            LoginCallback result = LoginCallback.parse(url, req.redirectUri.toString(), req.state);
            if (result.matched) cancelPending();
            if (result.code == null) return new Exchange(null, false, result.message);
            AuthorizationResponse response = new AuthorizationResponse.Builder(req)
                    .setState(req.state).setAuthorizationCode(result.code).build();
            return new Exchange(response, source.folder, "");
        }
    }

    void complete(Exchange exchange, BiConsumer<Session, String> result) {
        AuthorizationResponse response = exchange.response;
        service().performTokenRequest(response.createTokenExchangeRequest(), (tokens, failure) -> {
            if (tokens == null || failure != null || tokens.accessToken == null) {
                boolean network = failure != null && failure.type == AuthorizationException.TYPE_GENERAL_ERROR
                        && failure.code == AuthorizationException.GeneralErrors.NETWORK_ERROR.code;
                result.accept(null, network ? "已收到微软回调，暂时无法连接微软登录服务。请检查网络后重试。"
                        : "已收到微软回调，授权兑换失败。请重新登录并完成微软验证。");
                return;
            }
            result.accept(new Session(new AuthState(response, tokens, null),
                    response.request.clientId, exchange.folder), "");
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

    private void replace(String id, boolean app, String state, String iv, boolean clearTrust) throws IOException {
        // Android updates the in-memory preference map even when its disk commit fails.
        SharedPreferences.Editor previous = record(clientId(), appFolder(),
                prefs.getString("state", null), prefs.getString("iv", null));
        SharedPreferences.Editor next = record(id, app, state, iv);
        if (clearTrust) {
            for (String name : prefs.getAll().keySet()) {
                if (name.startsWith(TRUST)) next.remove(name);
            }
        }
        if (!next.commit()) {
            previous.commit();
            throw new IOException();
        }
    }

    // All Android Keystore and storage operations run on the directory worker.
    void save(Session session, String expected, boolean signingIn) throws Exception {
        if (!session.matchesProfile()) throw new IOException();
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.ENCRYPT_MODE, key(true));
        cipher.updateAAD(metadata(session.id, session.appFolder));
        byte[] bytes = session.state.jsonSerializeString().getBytes(StandardCharsets.UTF_8);
        try {
            String blob = Base64.getEncoder().encodeToString(cipher.doFinal(bytes));
            synchronized (MicrosoftLogin.class) {
                if (!expected.equals(sessionVersion())) throw new IOException();
                replace(session.id, session.appFolder, blob, Base64.getEncoder().encodeToString(cipher.getIV()), signingIn);
            }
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
        synchronized (MicrosoftLogin.class) {
            cancelPending();
            replace(keepConfiguration ? clientId() : null, appFolder(), null, null, true);
            KeyStore store = KeyStore.getInstance(STORE);
            store.load(null);
            store.deleteEntry(KEY);
        }
    }

    boolean hasTrust(String did) {
        return enabled() && appFolder() && prefs.contains(TRUST + did);
    }

    AccountTrust cached(String did, String version) {
        String blob = prefs.getString(TRUST + did, null);
        return blob == null ? null : AccountTrust.resume(did, version, blob);
    }

    private String binding(Session session, String version) throws IOException {
        if (!session.matchesProfile() || !session.appFolder || !session.state.isAuthorized()
                || !version.equals(sessionVersion()) || !appFolder() || !clientId().equals(session.id)
                || !enabled() || waiting()) throw new IOException();
        return session.state.getLastAuthorizationResponse().request.state;
    }

    AccountTrust.Route route(AccountTrust trust, Pairing known, Pairing cloud) throws Exception {
        Session session = load();
        return trust.route(session.id, binding(session, trust.version), key(false), known, cloud);
    }

    AccountAccess.Grant resume(Session session, AccountTrust trust, Pairing known, Pairing cloud)
            throws AccountAccess.Failure {
        try {
            return trust.open(session.id, binding(session, trust.version), key(false), known, cloud);
        } catch (AccountAccess.Failure mismatch) {
            throw mismatch;
        } catch (Exception unreadable) {
            return null;
        }
    }

    AccountTrust prepare(Session session, AccountAccess.Grant grant, String version) {
        try {
            return AccountTrust.prepare(grant, session.id, binding(session, version), version, key(false));
        } catch (Exception unavailable) {
            // Local trust is optional. A valid one-time host grant still works.
            return null;
        }
    }

    // Only called for a pinned WSS enrollment acknowledgement or an explicit
    // invalid-credential response. No network error invalidates trust.
    void trustResult(AccountTrust trust) {
        synchronized (MicrosoftLogin.class) {
            if (!trust.version.equals(sessionVersion()) || !enabled() || !appFolder() || waiting()) return;
            String name = TRUST + trust.deviceId;
            if (!trust.resuming()) prefs.edit().putString(name, trust.sealed).apply();
            else if (trust.sealed.equals(prefs.getString(name, null))) prefs.edit().remove(name).apply();
        }
    }

    void forgetTrust(String did) {
        synchronized (MicrosoftLogin.class) {
            prefs.edit().remove(TRUST + did).apply();
        }
    }

    void dispose() {
        if (service != null) service.dispose();
        service = null;
    }
}
