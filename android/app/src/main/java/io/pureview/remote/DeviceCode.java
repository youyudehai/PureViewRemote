package io.pureview.remote;

import java.util.regex.Matcher;
import java.util.regex.Pattern;

/** A destination on the private mesh, never an authenticated pairing on its own. */
final class DeviceCode {
    static final int DEFAULT_PORT = 8443;
    private static final Pattern ID = Pattern.compile(
            "(?i)(?:PV-?)?([0-9]{4})[ -]?([0-9]{4})");
    private static final Pattern TOKEN = Pattern.compile(
            "(?i)(?:PV1?-|PUREVIEW-)?([0-9]{4}[ -]?[0-9]{4})[-:/]([A-Za-z0-9]{4,32})");

    final String id;
    final int port;

    static final class InvalidPort extends IllegalArgumentException {
        InvalidPort() { super("电脑端口应为 1 到 65535，留空使用 8443。"); }
    }

    private DeviceCode(String id, int port) {
        this.id = id;
        this.port = port;
    }

    static DeviceCode parse(String input, String portText) {
        if (input == null || input.length() > 32) throw invalid();
        Matcher m = ID.matcher(input.trim());
        if (!m.matches()) throw invalid();
        String value = portText == null ? "" : portText.trim();
        int port;
        if (value.isEmpty()) port = DEFAULT_PORT;
        else if (value.matches("[1-9][0-9]{0,4}") && Integer.parseInt(value) <= 65535)
            port = Integer.parseInt(value);
        else throw new InvalidPort();
        return new DeviceCode(m.group(1) + m.group(2), port);
    }

    private static IllegalArgumentException invalid() {
        return new IllegalArgumentException("请填写电脑上的 8 位设备码，例如 1234 5678。");
    }

    /** Accept a full Windows connection token only after an explicit paste. */
    static String[] token(String input) {
        if (input == null || input.length() > 80) return null;
        Matcher m = TOKEN.matcher(input.trim());
        return m.matches() ? new String[]{parse(m.group(1), "").id, m.group(2)} : null;
    }

    Pairing withKnownPin(Pairing known) {
        if (known == null) return null;
        if (!id.equals(known.deviceId)) throw invalid();
        // A LAN QR and the mesh service use the same host key. Never reuse a LAN token.
        return Pairing.mesh(id, port, known.pin);
    }
}
