package io.pureview.remote;

import java.util.regex.Pattern;

/** Screen protection follows visible input, never persisted credentials. */
final class CapturePolicy {
    private CapturePolicy() {}

    // setRawInputType selects a numeric keyboard but paste can still supply
    // a complete connection token or QR URL in the device ID field.
    private static final Pattern DEVICE_DRAFT = Pattern.compile(
            "(?i)\\s*(?:PV-?)?[0-9]{0,4}[ -]?[0-9]{0,4}\\s*");

    static boolean protectForm(CharSequence deviceId, boolean hasSecret, boolean usingToken) {
        return hasSecret || usingToken || (deviceId != null && !DEVICE_DRAFT.matcher(deviceId).matches());
    }
}
