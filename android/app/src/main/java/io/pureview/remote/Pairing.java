package io.pureview.remote;

import java.util.Base64;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/** Parse a trusted, scanned Windows pairing link. Never forward any URI fields verbatim. */
public final class Pairing {
    static final String MESH_SERVER = "10.126.126.1";
    private static final Pattern LINK = Pattern.compile(
            "https://([0-9]{1,3}(?:\\.[0-9]{1,3}){3}):([1-9][0-9]{0,4})/"
            + "(?:\\?pair=([0-9a-f]{24}))?#pvpin=([A-Za-z0-9_-]{43})&did=([A-Z0-9]{4,32})(&mesh=1)?");

    public final String host;
    public final int port;
    public final String deviceId;
    public final String token;
    public final String pin;
    public final boolean mesh;

    private Pairing(String host, int port, String token, String pin, String deviceId, boolean mesh) {
        this.host = host;
        this.port = port;
        this.deviceId = deviceId;
        this.token = token;
        this.pin = pin;
        this.mesh = mesh;
    }

    /** A manually entered address never substitutes for the PC's complete TLS pin. */
    static Pairing mesh(String deviceId, int port, String canonicalPin) {
        if (deviceId == null || !deviceId.matches("[A-Z0-9]{4,32}") || port < 1 || port > 65535
                || canonicalPin == null || !canonicalPin.matches("[A-Za-z0-9_-]{43}")) throw invalid();
        return parse("https://" + MESH_SERVER + ":" + port + "/#pvpin=" + canonicalPin
                + "&did=" + deviceId + "&mesh=1");
    }

    public static Pairing parse(String input) {
        if (input == null || input.length() > 320) throw invalid();
        Matcher m = LINK.matcher(input.trim());
        if (!m.matches()) throw invalid();
        String host = m.group(1);
        int port = Integer.parseInt(m.group(2));
        if (port > 65535 || !privateAddress(host)) throw invalid();
        String pin = m.group(4);
        // Exact length and canonical base64url encoding of the 32-byte SPKI digest.
        if (!Base64.getUrlEncoder().withoutPadding().encodeToString(
                Base64.getUrlDecoder().decode(pin)).equals(pin)) throw invalid();
        boolean mesh = m.group(6) != null;
        if (mesh && (m.group(3) != null || !MESH_SERVER.equals(host))) throw invalid();
        return new Pairing(host, port, m.group(3) == null ? "" : m.group(3), pin, m.group(5), mesh);
    }

    private static boolean privateAddress(String host) {
        String[] fields = host.split("\\.");
        for (String field : fields) {
            if ((field.length() > 1 && field.charAt(0) == '0') || Integer.parseInt(field) > 255) return false;
        }
        int first = Integer.parseInt(fields[0]);
        int second = Integer.parseInt(fields[1]);
        return first == 10 || (first == 172 && second >= 16 && second <= 31)
                || (first == 192 && second == 168);
    }

    private static IllegalArgumentException invalid() {
        return new IllegalArgumentException("请使用新版电脑端生成的配对链接，需含端口、设备码和证书指纹。");
    }
}
