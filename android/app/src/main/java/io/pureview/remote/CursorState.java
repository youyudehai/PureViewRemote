package io.pureview.remote;

/** Monitor-normalized coordinates. Only feedback is predicted, never remote input. */
final class CursorState {
    private float x = .5f, y = .5f;
    private boolean embedded, reported;

    float x() { return x; }
    float y() { return y; }
    boolean embedded() { return embedded; }

    void legacyEmbedded(boolean value) {
        // Older PCs report just the capture setting. A live report reflects
        // what the running capture backend actually includes in its frames.
        if (!reported) embedded = value;
    }

    boolean report(float nx, float ny, boolean inFrame) {
        if (!(nx >= 0 && nx <= 1 && ny >= 0 && ny <= 1)) return false;
        boolean moved = !reported || x != nx || y != ny;
        reported = true;
        embedded = inFrame;
        x = nx;
        y = ny;
        return moved;
    }

    // Read the same quantized coordinates that were sent to a legacy PC.
    // Once the host supplies real positions it is the sole source of truth,
    // including pointer acceleration, clipping and physical mouse movement.
    boolean local(byte[] packet, int desktopWidth, int desktopHeight) {
        if (reported || packet.length != 5 || (packet[0] != 0x10 && packet[0] != 0x11)) return false;
        int a = ((packet[1] & 0xff) << 8) | (packet[2] & 0xff);
        int b = ((packet[3] & 0xff) << 8) | (packet[4] & 0xff);
        if (packet[0] == 0x10) {
            x = a / 65535f;
            y = b / 65535f;
        } else if (desktopWidth > 1 && desktopHeight > 1) {
            x = Math.min(1f, Math.max(0f, x + (short) a / (desktopWidth - 1f)));
            y = Math.min(1f, Math.max(0f, y + (short) b / (desktopHeight - 1f)));
        } else return false;
        return true;
    }
}
