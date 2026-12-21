package io.pureview.remote;

import java.io.UnsupportedEncodingException;
import java.net.URI;
import java.net.URLDecoder;
import java.util.HashMap;
import java.util.Map;

/** Parse only the expected code flow. Never show, log or persist the callback URI. */
final class LoginCallback {
    static final long TTL_MS = 10 * 60 * 1000L;
    final String code;
    final String message;
    final boolean matched;

    private LoginCallback(String code, String message, boolean matched) {
        this.code = code;
        this.message = message;
        this.matched = matched;
    }

    static boolean live(long created, long now) {
        return created > 0 && now >= created && now - created < TTL_MS;
    }

    private static String decode(String value) throws UnsupportedEncodingException {
        return URLDecoder.decode(value, "UTF-8");
    }

    static LoginCallback parse(String url, String expected, String state) {
        LoginCallback ignored = new LoginCallback(null, "收到的登录回调不匹配，仍在等待本次登录。", false);
        if (url == null || url.length() > 32768 || state == null || state.isEmpty()) return ignored;
        try {
            URI uri = URI.create(url);
            URI target = URI.create(expected);
            // Accept equivalent percent encoding of the certificate hash (+ and =).
            if (!target.getScheme().equals(uri.getScheme())
                    || !target.getRawAuthority().equals(uri.getRawAuthority())
                    || !target.getPath().equals(uri.getPath())
                    || (uri.getRawFragment() != null && !uri.getRawFragment().isEmpty())
                    || uri.getRawQuery() == null) return ignored;
            Map<String, String> values = new HashMap<>();
            for (String pair : uri.getRawQuery().split("&")) {
                int sep = pair.indexOf('=');
                if (sep <= 0) return ignored;
                String key = decode(pair.substring(0, sep));
                if (values.put(key, decode(pair.substring(sep + 1))) != null) return ignored;
            }
            if (!state.equals(values.get("state")) || values.containsKey("access_token")
                    || values.containsKey("id_token")) return ignored;
            String error = values.get("error");
            String code = values.get("code");
            if (error != null && code == null) {
                String message = switch (error) {
                    case "access_denied" -> "微软未授予 OneDrive 访问权限，请重新登录并确认授权。";
                    case "login_required", "interaction_required", "consent_required" ->
                            "微软要求继续验证账号，请重新登录。";
                    case "invalid_client", "invalid_scope", "unauthorized_client" ->
                            "微软未接受应用配置，请核对客户端 ID 和 OneDrive 权限。";
                    default -> "微软未能完成授权，请稍后重试。";
                };
                return new LoginCallback(null, message, true);
            }
            if (error != null || code == null || code.isEmpty()
                    || code.chars().anyMatch(c -> c <= 32 || c >= 127)) return ignored;
            return new LoginCallback(code, "", true);
        } catch (IllegalArgumentException | UnsupportedEncodingException invalid) {
            return ignored;
        }
    }
}
