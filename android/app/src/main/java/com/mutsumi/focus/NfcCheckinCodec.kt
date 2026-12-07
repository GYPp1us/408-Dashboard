package com.mutsumi.focus

import android.content.Intent
import android.nfc.FormatException
import android.nfc.NdefMessage
import android.nfc.NdefRecord
import android.nfc.NfcAdapter
import android.nfc.Tag
import android.nfc.TagLostException
import android.nfc.tech.Ndef
import android.nfc.tech.NdefFormatable
import android.os.Build
import java.io.IOException

object NfcCheckinCodec {
    const val SCHEME = "mutsumi"
    const val HOST = "nfc"
    const val URI_PREFIX = "$SCHEME://$HOST/"
    private val TOKEN_REGEX = Regex("^[A-Za-z0-9_-]{8,64}$")

    data class WriteOutcome(val ok: Boolean, val uid: String = "", val error: String = "")

    fun parseToken(uri: String?): String? {
        if (uri.isNullOrBlank()) return null
        val trimmed = uri.trim()
        if (!trimmed.startsWith(URI_PREFIX)) return null
        val candidate = trimmed.removePrefix(URI_PREFIX).substringBefore('?').substringBefore('#')
        return candidate.takeIf { TOKEN_REGEX.matches(it) }
    }

    fun formatUid(bytes: ByteArray?): String {
        if (bytes == null || bytes.isEmpty()) return ""
        val sb = StringBuilder(bytes.size * 2)
        for (b in bytes) {
            sb.append(String.format("%02X", b.toInt() and 0xFF))
        }
        return sb.toString()
    }

    fun extractToken(intent: Intent?): String? {
        if (intent == null) return null
        parseToken(intent.dataString)?.let { return it }
        val messages = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            intent.getParcelableArrayExtra(NfcAdapter.EXTRA_NDEF_MESSAGES, NdefMessage::class.java)
        } else {
            @Suppress("DEPRECATION")
            intent.getParcelableArrayExtra(NfcAdapter.EXTRA_NDEF_MESSAGES)?.mapNotNull { it as? NdefMessage }?.toTypedArray()
        }
        if (messages != null) {
            for (msg in messages) {
                for (record in msg.records) {
                    val uri = record.toUri()?.toString()
                    parseToken(uri)?.let { return it }
                }
            }
        }
        return null
    }

    fun extractTag(intent: Intent?): Tag? {
        if (intent == null) return null
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            intent.getParcelableExtra(NfcAdapter.EXTRA_TAG, Tag::class.java)
        } else {
            @Suppress("DEPRECATION")
            intent.getParcelableExtra(NfcAdapter.EXTRA_TAG)
        }
    }

    fun buildWriteMessage(uri: String, packageName: String): NdefMessage = NdefMessage(
        arrayOf(
            NdefRecord.createUri(uri),
            NdefRecord.createApplicationRecord(packageName),
        )
    )

    fun writeTag(tag: Tag?, uri: String, packageName: String): WriteOutcome {
        if (tag == null) return WriteOutcome(false, error = "未读取到 NFC 卡片，请重试。")
        if (parseToken(uri) == null) return WriteOutcome(false, error = "写卡地址无效。")
        val uid = formatUid(tag.id)
        val message = buildWriteMessage(uri, packageName)
        val size = message.toByteArray().size
        return try {
            val ndef = Ndef.get(tag)
            if (ndef != null) {
                ndef.connect()
                try {
                    if (!ndef.isWritable) return WriteOutcome(false, uid, "该 NFC 卡片已设为只读，无法写入。")
                    if (ndef.maxSize < size) return WriteOutcome(false, uid, "卡片容量不足（需要 $size 字节，当前 ${ndef.maxSize} 字节）。")
                    ndef.writeNdefMessage(message)
                    WriteOutcome(true, uid)
                } finally {
                    runCatching { ndef.close() }
                }
            } else {
                val formatable = NdefFormatable.get(tag)
                    ?: return WriteOutcome(false, uid, "该卡片不支持 NDEF 格式，请更换 NTAG213/215/216 贴纸。")
                formatable.connect()
                try {
                    formatable.format(message)
                    WriteOutcome(true, uid)
                } finally {
                    runCatching { formatable.close() }
                }
            }
        } catch (_: TagLostException) {
            WriteOutcome(false, uid, "贴卡移动过快，请紧贴手机背面 1 秒不要移开。")
        } catch (_: FormatException) {
            WriteOutcome(false, uid, "卡片格式化失败，请换一张空白 NTAG 贴纸重试。")
        } catch (_: IOException) {
            WriteOutcome(false, uid, "写入中断，请重新贴近手机背面。")
        } catch (_: SecurityException) {
            WriteOutcome(false, uid, "系统未授予 NFC 访问权限。")
        }
    }
}
