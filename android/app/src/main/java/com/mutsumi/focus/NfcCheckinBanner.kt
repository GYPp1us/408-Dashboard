package com.mutsumi.focus

/**
 * Ephemeral Atomic Island confirmation banner for NFC tap check-ins.
 * Uses Vivo doc896 template 4 (compact 4x1 basic confirmation card) with:
 * - subInfo=6 / rightTemplate=3 while verifying
 * - subInfo=5, progressState=1 / rightTemplate=2, progressState=1 on success
 * - subInfo=5, progressState=-1 / rightTemplate=2, progressState=-1 on failure
 * - islandClick=2 so tapping the island gives haptic/visual feedback without entering the app.
 */
data class NfcCheckinBanner(
    val id: Long,
    val phase: Phase,
    val title: String,
    val subtitle: String,
    val collapsedText: String,
    val expiresAtMs: Long,
) {
    enum class Phase { LOADING, SUCCESS, ALREADY_DONE, FAILURE }

    val key: String get() = "nfc:$id:${phase.name}"

    fun isActive(now: Long): Boolean = now < expiresAtMs

    fun toAtomicLayout(): AtomicIslandLayout {
        val node = 1_100_000 + (id % 99_999L).toInt()
        return when (phase) {
            Phase.LOADING -> AtomicIslandLayout(
                template = 4,
                title = title,
                subtitle = subtitle,
                rightTemplate = 3,
                subInfo = 6,
                islandClick = 2,
                button = AtomicIslandLayout.Button("", ""),
                collapsedText = collapsedText,
                displayNode = node,
            )
            Phase.SUCCESS, Phase.ALREADY_DONE -> AtomicIslandLayout(
                template = 4,
                title = title,
                subtitle = subtitle,
                rightTemplate = 2,
                progress = 100,
                completed = true,
                subInfo = 5,
                progressState = 1,
                islandClick = 2,
                button = AtomicIslandLayout.Button("", ""),
                collapsedText = collapsedText,
                displayNode = node,
            )
            Phase.FAILURE -> AtomicIslandLayout(
                template = 4,
                title = title,
                subtitle = subtitle,
                rightTemplate = 2,
                progress = 0,
                completed = false,
                subInfo = 5,
                progressState = -1,
                islandClick = 2,
                button = AtomicIslandLayout.Button("", ""),
                collapsedText = collapsedText,
                displayNode = node,
            )
        }
    }

    companion object {
        const val LOADING_TTL_MS = 10_000L
        const val RESULT_TTL_MS = 6_000L
        const val RESULT_SHOW_SECONDS = 6

        fun loading(id: Long, now: Long): NfcCheckinBanner = NfcCheckinBanner(
            id = id,
            phase = Phase.LOADING,
            title = "NFC 打卡中",
            subtitle = "正在确认卡片…",
            collapsedText = "打卡中",
            expiresAtMs = now + LOADING_TTL_MS,
        )

        fun fromResult(id: Long, result: FocusApi.NfcTapResult, now: Long): NfcCheckinBanner {
            val name = FocusPresentation.shortName(result.ruleName.ifBlank { "每日打卡" })
            if (result.ok) {
                val time = result.localTime.takeIf { it.isNotBlank() }?.let { "$it 完成" } ?: "已完成"
                return if (result.changed) {
                    NfcCheckinBanner(
                        id = id,
                        phase = Phase.SUCCESS,
                        title = "已打卡 · $name",
                        subtitle = time,
                        collapsedText = "已打卡",
                        expiresAtMs = now + RESULT_TTL_MS,
                    )
                } else {
                    NfcCheckinBanner(
                        id = id,
                        phase = Phase.ALREADY_DONE,
                        title = "今日已打卡",
                        subtitle = "$name · $time",
                        collapsedText = "已打卡",
                        expiresAtMs = now + RESULT_TTL_MS,
                    )
                }
            }
            val reason = when (result.errorCode) {
                "checkin_outside_time_window" -> if (result.timeWindow.isNotBlank()) "$name · 仅限 ${result.timeWindow}" else "$name · 不在打卡时间段内"
                "nfc_tag_not_found" -> "该卡片未绑定或已吊销"
                "nfc_tag_uid_mismatch" -> "$name · 卡片硬件校验未通过"
                "checkin_nfc_not_enabled" -> "$name · 未启用 NFC 验证"
                "checkin_item_not_found" -> "对应打卡规则已移除"
                "authentication_required", "guest_read_only" -> "登录态已失效，请先在应用内登录"
                else -> if (result.status == 0) "网络未连接，请稍后重试" else "打卡未通过，请稍后重试"
            }
            return NfcCheckinBanner(
                id = id,
                phase = Phase.FAILURE,
                title = "打卡未通过",
                subtitle = reason,
                collapsedText = "未通过",
                expiresAtMs = now + RESULT_TTL_MS,
            )
        }
    }
}
