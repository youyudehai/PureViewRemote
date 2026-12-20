package io.pureview.remote;

import java.util.ArrayList;
import java.util.Collections;
import java.util.List;

/** Local, most-recent-first history of verified endpoints. No session credentials. */
final class RecentPairings {
    private static final int LIMIT = 32;
    // Keep an empty history distinct from a first launch with only a legacy record.
    private static final String HEADER = "v1\n";
    private final List<Pairing> entries = new ArrayList<>();

    RecentPairings(String stored, String legacyLast) {
        if (stored == null || stored.isEmpty()) {
            if (legacyLast != null && !legacyLast.isEmpty()) restore(legacyLast);
            return;
        }
        // Parse independently without splitting a damaged preference into unbounded records.
        int start = stored.startsWith(HEADER) ? HEADER.length() : 0;
        while (start < stored.length() && entries.size() < LIMIT) {
            int end = stored.indexOf('\n', start);
            if (end < 0) end = stored.length();
            if (end > start && end - start <= 320) restore(stored.substring(start, end));
            if (end == stored.length()) break;
            start = end + 1;
        }
    }

    private void restore(String link) {
        try {
            Pairing pc = Pairing.parse(link);
            if (known(pc.deviceId) == null) entries.add(clean(pc));
        } catch (IllegalArgumentException ignored) {
            // Invalid rows may contain secrets. Skip just this row and never log it.
        }
    }

    List<Pairing> all() {
        return Collections.unmodifiableList(new ArrayList<>(entries));
    }

    Pairing known(String deviceId) {
        for (Pairing pc : entries) if (pc.deviceId.equals(deviceId)) return pc;
        return null;
    }

    void remember(Pairing pc) {
        if (pc == null) return;
        Pairing safe = clean(pc);
        forget(safe.deviceId);
        entries.add(0, safe);
        if (entries.size() > LIMIT) entries.remove(LIMIT);
    }

    void forget(String deviceId) {
        entries.removeIf(pc -> pc.deviceId.equals(deviceId));
    }

    String encode() {
        StringBuilder result = new StringBuilder(HEADER);
        for (Pairing pc : entries) result.append(address(pc)).append('\n');
        return result.toString();
    }

    private static Pairing clean(Pairing pc) {
        return pc.token.isEmpty() ? pc : Pairing.parse(address(pc));
    }

    // pin is the public certificate fingerprint. Never copy the original query string.
    private static String address(Pairing pc) {
        return "https://" + pc.host + ":" + pc.port + "/#pvpin=" + pc.pin
                + "&did=" + pc.deviceId + (pc.mesh ? "&mesh=1" : "");
    }
}
