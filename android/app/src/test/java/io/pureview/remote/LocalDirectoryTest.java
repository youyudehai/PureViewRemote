package io.pureview.remote;

import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.util.HashMap;
import java.util.HashSet;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import org.junit.Test;
import static org.junit.Assert.*;

public final class LocalDirectoryTest {
    private static final String DOC = "content://provider/document/";
    private static final String LIST = DOC + "a", LINK = DOC + "b", OTHER = DOC + "other";
    private static final String WRITER = "0123456789abcdef0123456789abcdef";
    private static final String NAME = "pva1-" + WRITER + ".pvlist";
    private static final String PAIR = "https://10.126.126.1:8443/#pvpin="
            + "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA&did=12345678&mesh=1";

    private static byte[] list(String label) {
        return ("{\"schema\":\"PureViewRemote/account-directory\",\"version\":1,\"writer\":\""
                + WRITER + "\",\"records\":{\"12345678\":{\"seq\":1,\"label\":\"" + label + "\"}}}")
                .getBytes(StandardCharsets.UTF_8);
    }

    private static final class Files implements LocalDirectory.Documents {
        final Map<String, String> names = new HashMap<>();
        final Map<String, byte[]> content = new HashMap<>();
        final Set<String> grants = new HashSet<>(), released = new HashSet<>();
        Set<String> selected = Set.of(), owned = Set.of();
        String denied;
        boolean writeFailed;
        int opens;

        Files() {
            names.put(LIST, NAME);
            names.put(LINK, "pvm1-12345678.pvlink");
            content.put(LIST, list("家里"));
            content.put(LINK, PAIR.getBytes(StandardCharsets.UTF_8));
        }

        public Set<String> files() { return selected; }
        public Set<String> owned() { return owned; }
        public Set<String> persisted() { return new HashSet<>(grants); }
        public boolean save(Set<String> files, Set<String> mine) {
            selected = Set.copyOf(files);
            owned = Set.copyOf(mine);
            return !writeFailed;
        }
        public String name(String uri) { return names.get(uri); }
        public InputStream open(String uri) throws IOException {
            opens++;
            if (!content.containsKey(uri)) throw new IOException("private-account/" + uri);
            return new ByteArrayInputStream(content.get(uri));
        }
        public void take(String uri) {
            if (uri.equals(denied)) throw new SecurityException("private-account/" + uri);
            grants.add(uri);
        }
        public void release(String uri) {
            released.add(uri);
            grants.remove(uri);
        }
    }

    private final Files files = new Files();
    private final LocalDirectory directory = new LocalDirectory(files);

    @Test public void rereadsSelectedDocumentsAcrossRecreationAndDropsRemovedLink() throws IOException {
        assertFalse(directory.enabled());
        DeviceList.Device first = directory.replace(Set.of(LIST, LINK)).get(0);
        assertEquals("家里", first.label);
        assertEquals("12345678", first.pairing.deviceId);
        assertTrue(first.pairing.mesh);
        assertEquals(Set.of(LIST, LINK), files.owned);
        files.content.put(LIST, list("工作室"));
        LocalDirectory reopened = new LocalDirectory(files);
        assertTrue(reopened.enabled());
        assertEquals("工作室", reopened.refresh().get(0).label);
        assertNull(reopened.replace(Set.of(LIST)).get(0).pairing);
        assertEquals(Set.of(LINK), files.released);
        assertEquals(Set.of(LIST), files.grants);
    }

    @Test public void clearLeavesUnrelatedAndPreviouslyGrantedDocumentsAlone() throws IOException {
        files.grants.addAll(Set.of(OTHER, LIST));
        directory.replace(Set.of(LIST, LINK));
        assertEquals(Set.of(LINK), files.owned);
        directory.clear();
        directory.clear();
        assertFalse(directory.enabled());
        assertEquals(Set.of(OTHER, LIST), files.grants);
        assertEquals(Set.of(LINK), files.released);
        assertThrows(IOException.class, directory::refresh);
    }

    @Test public void failureDuringReplacementRollsBackOnlyNewGrants() throws IOException {
        files.names.put(OTHER, NAME);
        files.content.put(OTHER, list("旧设备"));
        directory.replace(Set.of(OTHER));
        files.denied = LINK;
        IOException error = assertThrows(IOException.class,
                () -> directory.replace(new LinkedHashSet<>(List.of(LIST, LINK))));
        assertFalse(error.getMessage().contains("private-account"));
        assertNull(error.getCause());
        assertEquals(Set.of(LIST), files.released);
        assertEquals(Set.of(OTHER), files.grants);
        assertEquals("旧设备", directory.refresh().get(0).label);
        files.content.put(LIST, new byte[]{1});
        assertThrows(IOException.class, () -> directory.replace(Set.of(LIST)));
        assertEquals(Set.of(OTHER), files.selected);
    }

    @Test public void requiresAccountDocumentAndChecksEveryNameBeforeOpening() {
        for (String bad : List.of("file:///a.pvlist", "https://example.invalid", LIST + "?s=x", LIST + "#foo")) {
            files.names.put(bad, NAME);
            assertThrows(IOException.class, () -> directory.replace(Set.of(bad)));
        }
        assertThrows(IOException.class, () -> directory.replace(Set.of(LINK)));
        for (String name : List.of("other.txt", "../" + NAME, NAME + ".bak", NAME)) {
            files.names.put(OTHER, name);
            assertThrows(IOException.class, () -> directory.replace(Set.of(LIST, OTHER)));
        }
        assertEquals(0, files.opens);
        assertTrue(files.grants.isEmpty());
    }

    @Test public void failedPreferenceCommitRestoresOldSelectionAndGrantOwnership() throws IOException {
        directory.replace(Set.of(LIST));
        files.writeFailed = true;
        assertThrows(IOException.class, () -> directory.replace(Set.of(LIST, LINK)));
        assertEquals(Set.of(LIST), files.owned);
        assertEquals(Set.of(LIST), files.grants);
        assertNull(directory.refresh().get(0).pairing);
    }

    @Test public void countsBothTypesSeparatelyBeforeDownloading() {
        for (boolean lists : new boolean[]{true, false}) {
            Set<String> selected = new HashSet<>();
            if (!lists) selected.add(LIST);
            for (int i = 0; i <= (lists ? 64 : 128); i++) {
                String uri = DOC + "test-" + i;
                files.names.put(uri, lists ? "pva1-" + String.format("%032x", i) + ".pvlist"
                        : "pvm1-1234" + i + ".pvlink");
                selected.add(uri);
            }
            assertThrows(IOException.class, () -> directory.replace(selected));
        }
        assertEquals(0, files.opens);
    }

    @Test public void refreshRevalidatesNamesAndHidesPrivateProviderErrors() throws IOException {
        directory.replace(Set.of(LIST));
        files.names.put(LIST, "changed.exe");
        assertThrows(IOException.class, directory::refresh);
        assertEquals(1, files.opens);
        files.names.put(LIST, NAME);
        files.content.remove(LIST);
        IOException error = assertThrows(IOException.class, directory::refresh);
        assertFalse(error.getMessage().contains("private-account"));
        assertFalse(error.getMessage().contains(LIST));
        assertNull(error.getCause());
    }

    @Test public void enforcesActualStreamLimitsWithOnlyOneByteOfLookahead() throws IOException {
        for (int limit : new int[]{320, 65536}) {
            byte[] exact = new byte[limit];
            assertArrayEquals(exact, LocalDirectory.bounded(new ByteArrayInputStream(exact), limit));
            ByteArrayInputStream extra = new ByteArrayInputStream(new byte[limit + 2]);
            assertThrows(IOException.class, () -> LocalDirectory.bounded(extra, limit));
            assertEquals(1, extra.available());
            assertThrows(IOException.class, () -> LocalDirectory.bounded(new ByteArrayInputStream(new byte[0]), limit));
        }
    }
}
