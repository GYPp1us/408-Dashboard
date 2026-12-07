package com.mutsumi.focus

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class NfcCheckinTest {
    @Test fun `parseToken validates mutsumi nfc uri and rejects malformed inputs`() {
        assertEquals("AbCd1234_-xyz987", NfcCheckinCodec.parseToken("mutsumi://nfc/AbCd1234_-xyz987"))
        assertEquals("AbCd1234_-xyz987", NfcCheckinCodec.parseToken("mutsumi://nfc/AbCd1234_-xyz987?ref=1"))
        assertNull(NfcCheckinCodec.parseToken("https://example.com/nfc/AbCd1234"))
        assertNull(NfcCheckinCodec.parseToken("mutsumi://nfc/short"))
        assertNull(NfcCheckinCodec.parseToken("mutsumi://nfc/bad token!"))
        assertNull(NfcCheckinCodec.parseToken(null))
    }

    @Test fun `formatUid encodes bytes to uppercase hex`() {
        val uid = byteArrayOf(0x04, 0xA1.toByte(), 0x0B, 0xFF.toByte())
        assertEquals("04A10BFF", NfcCheckinCodec.formatUid(uid))
        assertEquals("", NfcCheckinCodec.formatUid(null))
        assertEquals("", NfcCheckinCodec.formatUid(ByteArray(0)))
    }

    @Test fun `atomic island confirmation banner uses doc896 template 4 and native progressState`() {
        val loading = NfcCheckinBanner.loading(1L, 1_000L).toAtomicLayout().wire(forceShowCard = true)
        assertEquals(4, loading["notification.superx.template"])
        @Suppress("UNCHECKED_CAST")
        val loadingBase = loading["notification.superx.baseInfos"] as Map<String, Any>
        assertEquals(6, loadingBase["notification.superx.baseInfos.subInfo"])
        @Suppress("UNCHECKED_CAST")
        val loadingIsland = loading["notification.superx.island"] as Map<String, Any>
        assertEquals(3, loadingIsland["island.superx.rightTemplate"])
        assertEquals(2, loadingIsland["island.superx.islandClick"])
        assertEquals(true, loadingIsland["island.superx.forceShowCard"])

        val okResult = FocusApi.NfcTapResult(ok = true, status = 200, changed = true, ruleName = "图书馆开盘", localTime = "07:52")
        val okWire = NfcCheckinBanner.fromResult(2L, okResult, 2_000L).toAtomicLayout()
            .wire(forceShowCard = true, showSeconds = NfcCheckinBanner.RESULT_SHOW_SECONDS)
        assertEquals(4, okWire["notification.superx.template"])
        @Suppress("UNCHECKED_CAST")
        val okBase = okWire["notification.superx.baseInfos"] as Map<String, Any>
        assertEquals(5, okBase["notification.superx.baseInfos.subInfo"])
        assertEquals(1, okBase["notification.superx.baseInfos.progressState"])
        @Suppress("UNCHECKED_CAST")
        val okIsland = okWire["notification.superx.island"] as Map<String, Any>
        assertEquals(2, okIsland["island.superx.rightTemplate"])
        assertEquals(6, okIsland["island.superx.showTime"])
        @Suppress("UNCHECKED_CAST")
        val okRight = okIsland["island.superx.rightInfo"] as Map<String, Any>
        assertEquals(1, okRight["island.superx.rightInfo.progressState"])

        val failResult = FocusApi.NfcTapResult(ok = false, status = 409, ruleName = "图书馆开盘", timeWindow = "07:45–08:15", errorCode = "checkin_outside_time_window")
        val failBanner = NfcCheckinBanner.fromResult(3L, failResult, 3_000L)
        assertTrue(failBanner.subtitle.contains("07:45–08:15"))
        val failWire = failBanner.toAtomicLayout().wire(forceShowCard = true, showSeconds = NfcCheckinBanner.RESULT_SHOW_SECONDS)
        @Suppress("UNCHECKED_CAST")
        val failBase = failWire["notification.superx.baseInfos"] as Map<String, Any>
        assertEquals(-1, failBase["notification.superx.baseInfos.progressState"])
    }
}
