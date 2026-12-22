package io.pureview.remote;

import android.net.ConnectivityManager;
import android.net.Network;
import android.net.NetworkCapabilities;
import android.os.Handler;
import android.os.SystemClock;

import java.util.List;
import java.util.concurrent.CompletionStage;
import java.util.function.Predicate;

/** At most one speculative route per visit to the foreground device list.
 * All ownership changes, including network callbacks, run on the main thread. */
final class DevicePreconnect {
    static final int WINDOW_MS = 30_000;
    private final MainActivity ui;
    private final MicrosoftLogin login;
    private final Handler main;
    private final ConnectivityManager networks;
    private Pending pending;
    private boolean attempted;
    private int generation;

    DevicePreconnect(MainActivity ui, MicrosoftLogin login, Handler main) {
        this.ui = ui;
        this.login = login;
        this.main = main;
        networks = ui.getSystemService(ConnectivityManager.class);
    }

    static HomeDevice recent(RecentPairings history, List<HomeDevice> rows, Predicate<HomeDevice> eligible) {
        for (Pairing pc : history.all()) {
            for (HomeDevice row : rows) {
                if (row.account && row.paired && row.id.equals(pc.deviceId) && eligible.test(row)) return row;
            }
        }
        return null;
    }

    static boolean same(AccountTrust first, AccountTrust current) {
        return first != null && current != null && first.resuming() && current.resuming()
                && first.deviceId.equals(current.deviceId) && first.version.equals(current.version)
                && first.sealed != null && first.sealed.equals(current.sealed);
    }

    static boolean allowed(boolean mobileOrMetered, boolean cellular, boolean unmetered) {
        return mobileOrMetered || (!cellular && unmetered);
    }

    private boolean permitted(NetworkCapabilities caps) {
        return caps != null && caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
                && allowed(SessionPreferences.allowMetered(ui),
                        caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR),
                        caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_NOT_METERED));
    }

    boolean targets(String id) {
        return pending != null && pending.trust.deviceId.equals(id);
    }

    String status(String id) {
        if (!targets(id)) return "";
        return pending.ready ? "已就绪" : "预连接中";
    }

    // Presence refreshes and timer callbacks never rearm an expired attempt.
    void visit(HomeDevice device, String version) {
        if (attempted || !SessionPreferences.preconnect(ui) || networks == null) return;
        attempted = true;
        try {
            AccountTrust trust = login.cached(device.id, version);
            if (trust == null) return;
            Network network = networks.getActiveNetwork();
            if (network == null || !permitted(networks.getNetworkCapabilities(network))) return;
            pending = new Pending(trust, network);
            networks.registerDefaultNetworkCallback(pending, main);
            pending.registered = true;
            main.postDelayed(pending.timeout, WINDOW_MS);
            pending.unlock(ui.known(device.id), device.synced.pairing);
        } catch (RuntimeException unavailable) {
            stop();
        }
    }

    void leave() {
        stop();
        attempted = false;
    }

    // Returning from a verified desktop is a new visit. Do not start a
    // second EasyTier process while the old socket is flushing, or let a
    // late close rearm a cancelled visit, account switch or newer tap.
    void afterDisconnect(CompletionStage<Void> released) {
        int ticket = generation;
        released.thenRun(() -> main.post(() -> {
            if (ticket != generation || pending != null || !ui.deviceListVisible()) return;
            attempted = false;
            ui.updateDevices();
        }));
    }

    void stop() {
        generation++;
        attempted = true;
        Pending current = pending;
        if (current == null) return;
        pending = null;
        main.removeCallbacks(current.timeout);
        if (current.registered) {
            try { networks.unregisterNetworkCallback(current); }
            catch (RuntimeException ignored) { /* Already unregistered by the OS. */ }
        }
        if (current.opening != null) current.opening.link().close();
    }

    // Take ownership only after the tap has independently unlocked and
    // revalidated this exact account, trust record, route and certificate.
    MeshLink.Opening take(AccountTrust trust, Pairing pc) {
        Pending current = pending;
        try {
            if (current == null) return null;
            if (current.opening == null || !same(current.trust, trust) || !current.valid()
                    || current.opening.claim(pc) == null) return null;
            MeshLink.Opening result = current.opening;
            current.opening = null;
            return result;
        } finally {
            stop();
        }
    }

    private final class Pending extends ConnectivityManager.NetworkCallback {
        final AccountTrust trust;
        final Network network;
        final long deadline = SystemClock.elapsedRealtime() + WINDOW_MS;
        final Runnable timeout = this::discard;
        MeshLink.Opening opening;
        boolean ready, registered;

        Pending(AccountTrust trust, Network network) {
            this.trust = trust;
            this.network = network;
        }

        void unlock(Pairing known, Pairing cloud) {
            new Thread(() -> {
                try {
                    AccountTrust.Route route = login.route(trust, known, cloud);
                    main.post(() -> launch(route));
                } catch (Exception unavailable) {
                    main.post(timeout);
                }
            }, "PureView-Route").start();
        }

        boolean valid() {
            try {
                return pending == this && SystemClock.elapsedRealtime() < deadline && ui.atHome()
                        && SessionPreferences.preconnect(ui) && network.equals(networks.getActiveNetwork())
                        && permitted(networks.getNetworkCapabilities(network))
                        && login.enabled() && login.appFolder() && !login.waiting()
                        && same(trust, login.cached(trust.deviceId, login.sessionVersion()));
            } catch (RuntimeException unavailable) {
                return false;
            }
        }

        void launch(AccountTrust.Route route) {
            if (!valid()) { discard(); return; }
            try {
                MeshLink link = new MeshLink(ui.getApplicationContext(), route.pc);
                opening = link.preconnect(route, ok -> main.post(() -> {
                    if (!ok || !valid()) { discard(); return; }
                    ready = true;
                    ui.updateDevices();
                }));
                opening.whenReady(port -> { if (port <= 0) main.post(timeout); });
            } catch (RuntimeException unavailable) {
                discard();
            }
        }

        private void discard() {
            if (pending != this) return;
            stop();
            ui.updateDevices();
        }

        @Override public void onLost(Network lost) {
            if (network.equals(lost)) discard();
        }

        @Override public void onAvailable(Network active) {
            if (!network.equals(active)) discard();
        }

        @Override public void onCapabilitiesChanged(Network active, NetworkCapabilities caps) {
            if (network.equals(active) && !permitted(caps)) discard();
        }
    }
}
