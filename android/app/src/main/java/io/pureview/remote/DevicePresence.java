package io.pureview.remote;

import java.time.Instant;
import java.time.format.DateTimeParseException;
import java.util.HashMap;
import java.util.Map;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import org.json.JSONObject;

/**
 * Advisory only. A presence record cannot add a device, supply a connection
 * address or establish that the signed-in user may control it.
 */
final class DevicePresence {
    enum State {
        ONLINE("在线"), OFFLINE("离线"), UNKNOWN("状态未知");
        final String label;
        State(String label) { this.label = label; }
    }

    private static final Pattern NAME = Pattern.compile("pvonline1-((?!PV)[A-Z0-9]{4,32})\\.pvstatus");
    private static final int MAX_DEVICES = 256;
    private static final int LIVE_SECONDS = 150;
    private final Map<String, Long> reports = new HashMap<>();

    // A Graph listing gives all timestamps in one operation. The two fixed
    // sizes encode PV1|1|<epoch> or PV1|00|<epoch>, avoiding per-PC downloads.
    void observe(String name, JSONObject item) {
        Matcher match = NAME.matcher(name);
        if (!match.matches()) return;
        String id = match.group(1);
        if (reports.containsKey(id)) {
            reports.put(id, null); // Ambiguous entries must not override each other.
            return;
        }
        if (reports.size() >= MAX_DEVICES) return;
        reports.put(id, null);
        if (!item.isNull("deleted") || !item.isNull("folder") || !item.isNull("remoteItem")
                || item.optJSONObject("file") == null) return;
        Object size = item.opt("size"), modified = item.opt("lastModifiedDateTime");
        if (!(size instanceof Integer || size instanceof Long) || !(modified instanceof String)
                || ((String) modified).length() > 64) return;
        long bytes = ((Number) size).longValue();
        if (bytes != 16 && bytes != 17) return;
        try {
            long time = Instant.parse((String) modified).getEpochSecond();
            if (time >= 1_000_000_000L && time < 10_000_000_000L)
                reports.put(id, bytes == 16 ? time : -time);
        } catch (DateTimeParseException invalid) {
            // A bad heartbeat must not break the account directory.
        }
    }

    State state(String device, long now) {
        Long stamp = reports.get(device);
        if (stamp == null || Math.abs(stamp) > now + 60) return State.UNKNOWN;
        return stamp > 0 && now - stamp <= LIVE_SECONDS ? State.ONLINE : State.OFFLINE;
    }
}
