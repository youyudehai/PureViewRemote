package io.pureview.remote;

import org.junit.Test;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;

import static org.junit.Assert.*;

public class DeviceListTest {
    private static final String A = "a".repeat(32), B = "b".repeat(32), C = "c".repeat(32);
    private static final String PC = "12345678", LAPTOP = "ABCD1234";
    private static final String PIN = "A".repeat(43);
    private static final String URL = "https://10.126.126.1:8443/#pvpin=" + PIN + "&did=" + PC + "&mesh=1";
    private static final String HOME = "\"12345678\":{\"seq\":1,\"label\":\"家里的电脑\"}";

    private static String name(String writer) { return "pva1-" + writer + ".pvlist"; }
    private static String link(String id) { return "pvm1-" + id + ".pvlink"; }
    private static byte[] utf8(String value) { return value.getBytes(StandardCharsets.UTF_8); }
    private static String document(String writer, String records) {
        return "{\"schema\":\"PureViewRemote/account-directory\",\"version\":1,"
                + "\"writer\":\"" + writer + "\",\"records\":{" + records + "}}";
    }
    private static void reject(Map<String, byte[]> blobs) {
        IOException error = assertThrows(IOException.class, () -> DeviceList.merge(blobs));
        assertFalse(error.getMessage().contains("sensitive"));
        assertFalse(error.getMessage().contains(PIN));
    }

    @Test public void acceptsOnlyCanonicalAccountFilenames() {
        assertTrue(DeviceList.accepts(name(A)));
        assertTrue(DeviceList.accepts(link(PC)));
        assertTrue(DeviceList.accepts(link(LAPTOP)));
        for (String file : new String[]{null, "", "pv1-" + A + ".pvault", name(A.toUpperCase(Locale.ROOT)),
                name(A + "1"), name("x".repeat(32)), name(A) + "\n", "../" + name(A), link("abcD"),
                link("PV12345678"), link("123"), link("A".repeat(33)), link("1234-5678")}) {
            assertFalse(DeviceList.accepts(file));
            reject(Collections.singletonMap(file, utf8(URL)));
        }
    }

    @Test public void readsWindowsDocumentAndOptionalLinkInIdOrder() throws Exception {
        Map<String, byte[]> files = new LinkedHashMap<>();
        assertTrue(DeviceList.merge(files).isEmpty());
        files.put(link(PC), utf8(URL));
        assertTrue(DeviceList.merge(files).isEmpty());
        files.put(name(A), utf8(document(A, "\"ABCD1234\":{\"label\":\"工作 电脑\",\"seq\":2}," + HOME)));
        List<DeviceList.Device> devices = DeviceList.merge(files);
        assertEquals(2, devices.size());
        assertEquals(PC, devices.get(0).id);
        assertEquals("家里的电脑", devices.get(0).label);
        assertEquals(PC, devices.get(0).pairing.deviceId);
        assertEquals(PIN, devices.get(0).pairing.pin);
        assertTrue(devices.get(0).pairing.mesh);
        assertEquals("", devices.get(0).pairing.token);
        assertEquals(LAPTOP, devices.get(1).id);
        assertNull(devices.get(1).pairing);
        files.put(link(PC), utf8(URL.replace(":8443", ":9443")));
        assertEquals(9443, DeviceList.merge(files).get(0).pairing.port);
    }

    @Test public void mergesByCounterDeletionThenWriterIndependentOfOrder() throws Exception {
        for (List<String> order : List.of(List.of(C,B,A), List.of(B,A,C), List.of(A,C,B))) {
            Map<String, byte[]> files = new LinkedHashMap<>();
            files.put(link(PC), utf8(URL));
            for (String writer : order) {
                String label = writer.equals(A) ? "null" : writer.equals(B) ? "\"书房\"" : "\"客厅\"";
                files.put(name(writer), utf8(document(writer, HOME.replace("\"家里的电脑\"", label))));
            }
            assertTrue(DeviceList.merge(files).isEmpty());
            files.remove(name(A));
            assertEquals("客厅", DeviceList.merge(files).get(0).label);
            files.put(name(A), utf8(document(A, HOME.replace(":1,", ":9223372036854775807,"))));
            assertEquals("家里的电脑", DeviceList.merge(files).get(0).label);
        }
    }

    @Test public void validatesUtf8AndUnicodeByCodePoint() throws Exception {
        String escaped = "\\ud83d\\udcbb".repeat(32);
        String doc = document(A, HOME.replace("家里的电脑", escaped));
        assertEquals("💻".repeat(32), DeviceList.merge(Map.of(name(A), utf8(doc))).get(0).label);
        for (String label : new String[]{"", " 电脑", "电脑 ", "A\\tB", "A\\u202eB", "A\\u00a0B",
                "A\\u0000B", "\\uD800", "A\\uE000B", "电脑\n", escaped + "x", "\\u12４Ｆ"}) {
            reject(Map.of(name(A), utf8(document(A, HOME.replace("家里的电脑", label)))));
        }
        byte[] bad = utf8(document(A, HOME.replace("家里的电脑", "@")));
        for (int n = 0; n < bad.length; n++) if (bad[n] == '@') bad[n] = (byte)0xff;
        reject(Map.of(name(A), bad));
    }

    @Test public void duplicateKeysUnknownFieldsAndMalformedRowsAbortTheWholeRead() {
        String doc = document(A, HOME);
        for (String wrong : new String[]{
                doc.replace("\"writer\":", "\"writer\":\"sensitive\",\"wr\\u0069ter\":"),
                document(A, HOME + "," + HOME.replace("1234", "\\u0031234")),
                document(A, HOME.replace("\"seq\":", "\"seq\":3,\"seq\":")),
                document(A, HOME.replace("\"label\":", "\"label\":\"sensitive\",\"label\":")),
                doc.replace("\"schema\":", "\"token\":\"sensitive\",\"schema\":"),
                doc.replace("\"seq\":", "\"password\":\"sensitive\",\"seq\":"),
                doc.replace("\"label\":\"家里的电脑\"", "\"label\":false"),
                doc.replace(",\"label\":\"家里的电脑\"", ""), doc.replace("12345678", "PV12345678"),
                doc.replace("12345678", "12345678:123456"), doc.replace("directory", "directory2"),
                doc.replace(A, B), doc.replace("\"version\":1", "\"version\":1.0"),
                doc.replace("\"version\":1", "\"version\":2"), doc + "{}", doc + " //c",
                doc.replace("\"schema\"", "'schema'"), doc.substring(0, doc.length() - 1),
                doc.replace("\"records\":{", "\"records\":{,"),
                doc.replace("}}}", "},}}"), "{}", "[".repeat(10000) + "]".repeat(10000)}) {
            reject(Map.of(name(A), utf8(wrong), name(B), utf8(document(B, HOME))));
        }
        for (String seq : new String[]{"0", "-1", "+1", "01", "true", "1e0", "1.0", "\"1\"",
                "9223372036854775808", "9".repeat(100), "null", "١"}) {
            reject(Map.of(name(A), utf8(doc.replace("\"seq\":1", "\"seq\":" + seq))));
        }
    }

    @Test public void requiresExactTokenFreeMeshLinkMatchingFilename() {
        for (String url : new String[]{"", " " + URL, URL + "\n", URL + "\0", URL + "&x=sensitive",
                URL.replace(PC, LAPTOP), URL.replace("https:", "http:"), URL.replace(":8443", ":0"),
                URL.replace("10.126.126.1", "10.126.126.2"), URL.replace("&mesh=1", ""),
                URL.replace("#", "?pair=" + "b".repeat(24) + "#"),
                URL.replace(PIN, "A".repeat(42) + "B"), URL.replace(PIN, "B".repeat(300))}) {
            reject(Map.of(name(A), utf8(document(A, HOME)), link(PC), utf8(url)));
        }
    }

    @Test public void boundsFileCountsSeparatelyAndUsesByteSize() throws Exception {
        Map<String, byte[]> files = new HashMap<>();
        for (int n = 0; n < 64; n++) {
            String writer = String.format(Locale.ROOT, "%032x", n);
            files.put(name(writer), utf8(document(writer, HOME)));
        }
        for (int n = 0; n < 128; n++) {
            String id = String.valueOf(10000 + n);
            files.put(link(id), utf8(URL.replace(PC, id)));
        }
        assertEquals(1, DeviceList.merge(files).size());
        files.remove(link("10000"));
        files.put(name(A), utf8(document(A, HOME)));
        reject(files);
        files.remove(name(A));
        files.remove(name("0".repeat(32)));
        files.put(link("10000"), utf8(URL.replace(PC, "10000")));
        files.put(link(PC), utf8(URL));
        reject(files);
        byte[] doc = utf8(document(A, HOME));
        byte[] padded = Arrays.copyOf(doc, 65_537);
        Arrays.fill(padded, doc.length, padded.length, (byte)' ');
        assertEquals(1, DeviceList.merge(Map.of(name(A), Arrays.copyOf(padded, 65_536))).size());
        reject(Map.of(name(A), padded));
        reject(Map.of(name(A), new byte[0]));
        reject(Collections.singletonMap(name(A), null));
        reject(null);
    }
}
