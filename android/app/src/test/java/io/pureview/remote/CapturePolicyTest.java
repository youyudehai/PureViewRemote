package io.pureview.remote;

import org.junit.Test;

import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

public class CapturePolicyTest {
    @Test public void ordinaryHomeAndDeviceFormsCanBeCaptured() {
        for (String input : new String[]{null, "", "12", "1234 5", "12345678", "PV-1234-5678"}) {
            assertFalse(CapturePolicy.protectForm(input, false, false));
        }
    }

    @Test public void protectsTypedPastedAndScannedSecretsOnlyWhilePresent() {
        assertTrue(CapturePolicy.protectForm("12345678", true, false));
        assertTrue(CapturePolicy.protectForm(null, false, true));
        assertTrue(CapturePolicy.protectForm("PV-12345678-abcdef", false, false));
        assertTrue(CapturePolicy.protectForm("12345678/1234", false, false));
        assertTrue(CapturePolicy.protectForm("https://10.0.0.1:8443/?pair=aaa", false, false));
        assertFalse(CapturePolicy.protectForm("12345678", false, false));
    }
}
