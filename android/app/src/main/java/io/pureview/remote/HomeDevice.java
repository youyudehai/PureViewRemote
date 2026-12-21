package io.pureview.remote;

import java.util.ArrayList;
import java.util.HashSet;
import java.util.List;
import java.util.Set;

/** Presentation of a single device. No access token or user-entered credentials. */
final class HomeDevice {
    enum Method {
        ACCOUNT("同账号连接"), PASSWORD("连接密码"), PIN("授权码");

        final String label;
        Method(String label) { this.label = label; }

        String form() {
            return switch (this) {
                case PASSWORD -> "password";
                case PIN -> "pin";
                case ACCOUNT -> throw new IllegalStateException("账号连接不使用手动凭据。");
            };
        }
    }

    final String id, name, subtitle;
    final DeviceList.Device synced;
    final boolean account, paired, conflict;

    private HomeDevice(DeviceList.Device device, Pairing known, boolean sameAccount) {
        synced = device;
        paired = known != null;
        id = device != null ? device.id : known.deviceId;
        name = device != null ? device.label : known.mesh ? "跨网电脑" : "局域网电脑";
        conflict = device != null && device.pairing != null && paired && !device.pairing.pin.equals(known.pin);
        account = device != null && sameAccount && !conflict;
        subtitle = conflict ? "请核对证书" : account ? "同账号连接" : device != null ? "同步设备" : "本机已配对";
    }

    Method preferred() {
        return account ? Method.ACCOUNT : paired ? Method.PASSWORD : Method.PIN;
    }

    boolean offers(Method method) {
        if (conflict) return false;
        if (method == Method.ACCOUNT) return account;
        return paired || id.matches("[0-9]{8}") || (synced != null && synced.pairing != null);
    }

    /** A directory can suggest a destination port. It cannot verify a new PC on its own. */
    String suggestedPort() {
        Pairing hint = synced == null ? null : synced.pairing;
        return paired || hint == null || hint.port == DeviceCode.DEFAULT_PORT ? "" : Integer.toString(hint.port);
    }

    static String displayId(String id) {
        return id.matches("[0-9]{8}") ? id.substring(0, 4) + " " + id.substring(4) : id;
    }

    /** Synced names come first. Keep matching local pins for validation and removal. */
    static List<HomeDevice> rows(List<DeviceList.Device> devices, RecentPairings recent, boolean sameAccount) {
        List<HomeDevice> result = new ArrayList<>();
        Set<String> shown = new HashSet<>();
        for (DeviceList.Device device : devices) {
            if (shown.add(device.id)) result.add(new HomeDevice(device, recent.known(device.id), sameAccount));
        }
        for (Pairing pc : recent.all()) {
            if (shown.add(pc.deviceId)) result.add(new HomeDevice(null, pc, false));
        }
        return result;
    }
}
