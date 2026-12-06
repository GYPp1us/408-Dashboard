package com.mutsumi.focus

import java.time.Instant
import java.time.ZoneId

/** Popup timing and the always-available edge share one stable non-focus period. */
internal object PopupReminderPolicy {
    const val LEAD_MS = 60_000L
    const val EXTRA_DELAY_MINUTES = 3
    val DEFAULT_MUTE = listOf(5, 30, 60)

    const val WAITING_COLOR = 0xffce792f.toInt()
    const val IMMINENT_COLOR = 0xff8162ad.toInt()
    const val COUNTDOWN_GRAY_COLOR = 0xff9a9896.toInt()
    data class Window(
        val key: String,
        val edge: Boolean = true,
        val due: Boolean,
        val imminent: Boolean,
        val dueAt: Long? = null,
        val startAt: Long? = null,
    )

    fun window(state: FocusRuntimeState, schedule: IslandContext, now: Long, muteUntil: Long,
               pauseMinutes: Int, idleMinutes: Int, muteStartedAt: Long = 0L): Window? {
        if (state.mode == FocusMode.FOCUSING) return null
        val local = Instant.ofEpochMilli(now).atZone(ZoneId.of(schedule.timezone))
        val period = schedule.sessions.firstOrNull { local.toLocalTime() >= it.start && local.toLocalTime() < it.end }
            ?: return null
        val opening = local.toLocalDate().atTime(period.start).atZone(local.zone).toInstant().toEpochMilli()
        val transition = when (state.mode) {
            FocusMode.PAUSED -> state.pausedAtEpochMs
            FocusMode.ENDED -> state.endedAtEpochMs
            FocusMode.REST -> state.restStartedAtEpochMs
            else -> 0
        }
        val anchor = maxOf(opening, transition)
        val key = "${state.mode}:${state.sessionId}:$anchor"
        val minutes = if (state.mode == FocusMode.PAUSED) pauseMinutes else idleMinutes
        val triggers = minutes > 0 && state.mode != FocusMode.SETTLED
        val muted = muteUntil > anchor
        val dueAt = if (muted) muteUntil else anchor + minutes * 60_000L
        val startAt = if (muted && muteStartedAt in 1 until muteUntil) muteStartedAt else anchor
        return Window(
            key,
            due = triggers && now >= dueAt,
            imminent = triggers && now >= dueAt - LEAD_MS,
            dueAt = dueAt.takeIf { triggers },
            startAt = startAt.takeIf { triggers },
        )
    }

    fun remainingFraction(startAt: Long?, dueAt: Long?, now: Long): Float? {
        if (startAt == null || dueAt == null || dueAt <= startAt) return null
        val remaining = (dueAt - now).coerceIn(0L, dueAt - startAt)
        return (remaining.toFloat() / (dueAt - startAt).toFloat()).coerceIn(0f, 1f)
    }
}
