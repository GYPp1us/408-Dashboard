package com.mutsumi.focus

import android.animation.Animator
import android.animation.AnimatorListenerAdapter
import android.animation.ValueAnimator
import android.content.Context
import android.content.res.Configuration
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.Path
import android.graphics.PixelFormat
import android.graphics.Point
import android.graphics.RectF
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.view.Gravity
import android.view.HapticFeedbackConstants
import android.view.MotionEvent
import android.view.VelocityTracker
import android.view.View
import android.view.ViewConfiguration
import android.view.WindowInsets
import android.view.WindowManager
import android.view.accessibility.AccessibilityNodeInfo
import android.view.animation.DecelerateInterpolator
import android.view.animation.OvershootInterpolator
import android.widget.FrameLayout
import android.widget.ScrollView
import kotlin.math.abs
import kotlin.math.roundToInt

internal class ReminderEdgeWindow(private val context: Context, private val onChanged: () -> Unit) {
    private val prefs = PopupReminderStore(context)
    private var sheet: Sheet? = null
    private var phase: String? = null
    private var styleKey = ""
    private var color = PopupReminderPolicy.WAITING_COLOR
    private var countdownStartAt: Long? = null
    private var countdownDueAt: Long? = null
    private var duration = 0
    private var question: ReminderQuestion? = null
    private var reviewing = false
    private var bankSyncFailed = false

    fun update(
        key: String?,
        signalColor: Int,
        @Suppress("UNUSED_PARAMETER") accent: Int,
        @Suppress("UNUSED_PARAMETER") appVisible: Boolean,
        startAt: Long? = null,
        dueAt: Long? = null,
    ) {
        if (key == null || phase != key) dismiss()
        phase = key
        if (key == null) return
        color = signalColor
        countdownStartAt = startAt
        countdownDueAt = dueAt
        val specific = if (Settings.canDrawOverlays(context)) context else FocusAccessibilityService.connectedContext()
        if (specific == null) { dismiss(); return }
        val type = if (specific === context) WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY
            else WindowManager.LayoutParams.TYPE_ACCESSIBILITY_OVERLAY
        val config = context.resources.configuration
        val horizontal = config.orientation == Configuration.ORIENTATION_LANDSCAPE
        val layout = "$type:$horizontal:$signalColor:${config.screenWidthDp}:${config.screenHeightDp}:${config.fontScale}"
        if (layout == styleKey && sheet != null) {
            sheet?.scheduleCountdownTick()
            sheet?.feedback()
            return
        }
        val reopen = sheet?.opened == true
        sheet?.remove()
        val windowContext = if (type == WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY && Build.VERSION.SDK_INT >= 30)
            runCatching { specific.createWindowContext(type, null) }.getOrDefault(specific) else specific
        sheet = Sheet(ReminderUi(windowContext, signalColor), type, horizontal).takeIf { it.attach(reopen) }
        styleKey = layout
    }

    private fun nextQuestion() = ReminderQuestions.next(ReminderQuestions.decode(prefs.bankJson), question)
    fun dismiss() {
        sheet?.remove(); sheet = null; phase = null; styleKey = ""
        countdownStartAt = null; countdownDueAt = null
        duration = 0; question = null; reviewing = false; bankSyncFailed = false
    }

    private inner class Sheet(private val ui: ReminderUi, private val type: Int, private val horizontal: Boolean) {
        private val wm = ui.context.getSystemService(WindowManager::class.java)
        private val config = ui.context.resources.configuration
        private val density = ui.context.resources.displayMetrics.density
        // Bar center sits at 85% of the previous 36dp edge inset (30.6dp -> 30dp).
        private val edgeCenterInset = ui.dp(30)
        private val handleGutter = ui.dp(28)
        private val handleLength = ui.dp(140)
        private val thickness = ui.dp(28)
        private val peekExtent = EdgeSheetMotion.peekExtent(edgeCenterInset, handleGutter).toFloat()
        private val cardWidth = (ui.dp(config.screenWidthDp) - ui.dp(18)).coerceIn(ui.dp(200), ui.dp(if (horizontal) 560 else 356))
        private val maxHeight = (ui.dp(config.screenHeightDp) - ui.dp(44)).coerceAtLeast(ui.dp(120))
        private var panelHeight = 1
        private var currentPanel: View? = null
        private var shown = 0f
        private var animator: ValueAnimator? = null
        private var animating = false
        var opened = false
            private set
        private val extent get() = (if (horizontal) panelHeight else cardWidth).toFloat()
        private val crossSpace = crossSpace()
        private val crossLimit = EdgeSheetMotion.crossLimit(crossSpace, handleLength)
        private var crossOffset = (prefs.edgePosition(horizontal).coerceIn(-1f, 1f) * crossLimit).roundToInt()
        private var sheetAttached = false
        private var collapsedAttached = false
        private var tapPulse = 0f
        private var pulseAnimator: ValueAnimator? = null
        private val countdownHandler = Handler(Looper.getMainLooper())
        private val countdownTick = Runnable {
            feedback()
            scheduleCountdownTick()
        }
        private val gesture = Gesture()
        private val folded = Bar(isFolded = true).apply {
            setOnTouchListener { _, event -> gesture.touch(event, 1, allowMove = true); true }
        }
        private val openBar = Bar(isFolded = false).apply {
            setOnTouchListener { _, event -> gesture.touch(event, 3, allowMove = true); true }
        }
        private val moving = FrameLayout(ui.context)
        private val viewport = object : FrameLayout(ui.context) {
            override fun onInterceptTouchEvent(event: MotionEvent): Boolean {
                if (event.actionMasked == MotionEvent.ACTION_DOWN) {
                    val point = IntArray(2); openBar.getLocationOnScreen(point)
                    if (event.rawX >= point[0] && event.rawX < point[0] + openBar.width &&
                        event.rawY >= point[1] && event.rawY < point[1] + openBar.height) return false
                    // Buttons and vertical scrolling keep taps until an outward pull claims this gesture.
                    gesture.touch(event, 2, allowMove = false)
                    return false
                }
                return gesture.touch(event, 2, allowMove = false)
            }
            override fun onTouchEvent(event: MotionEvent): Boolean {
                gesture.touch(event, 2, allowMove = false)
                return true
            }
        }.apply { clipChildren = true; addView(moving) }
        private val panelParams = params(1, 1, "Focus reminder choices")
        private val visualParams = params(if (horizontal) handleLength else thickness,
            if (horizontal) thickness else handleLength, "Focus reminder edge")

        @Suppress("DEPRECATION")
        private fun crossSpace(): Int {
            if (Build.VERSION.SDK_INT >= 30) {
                val metrics = wm.currentWindowMetrics
                val insets = metrics.windowInsets.getInsetsIgnoringVisibility(WindowInsets.Type.systemBars() or WindowInsets.Type.displayCutout())
                return if (horizontal) metrics.bounds.width() - insets.left - insets.right else metrics.bounds.height() - insets.top - insets.bottom
            }
            val size = Point(); wm.defaultDisplay.getSize(size)
            return if (horizontal) size.x else size.y
        }

        private fun params(width: Int, height: Int, title: String) = WindowManager.LayoutParams(width, height, type,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or WindowManager.LayoutParams.FLAG_NOT_TOUCH_MODAL,
            PixelFormat.TRANSLUCENT).apply {
            gravity = if (horizontal) Gravity.TOP or Gravity.CENTER_HORIZONTAL else Gravity.RIGHT or Gravity.CENTER_VERTICAL
            if (horizontal) y = 0 else x = 0
            if (Build.VERSION.SDK_INT >= 30) {
                setFitInsetsTypes(WindowInsets.Type.systemBars() or WindowInsets.Type.displayCutout())
                setFitInsetsIgnoringVisibility(true)
            }
            setTitle(title)
        }

        fun attach(reopen: Boolean): Boolean = runCatching {
            populate()
            updateCross()
            wm.addView(folded, visualParams); collapsedAttached = true
            opened = reopen
            position(if (reopen) extent else 0f)
            scheduleCountdownTick()
            true
        }.onFailure { remove() }.getOrDefault(false)

        private fun choose(minutes: Int, extraMinute: Boolean = false) {
            // A hold can confirm before its UP arrives. Release the sheet's
            // drag tracker so that UP cannot restore the previous open state.
            gesture.release()
            if (prefs.delayWithoutQuestion(minutes, System.currentTimeMillis(), extraMinute)) {
                duration = 0; question = null; reviewing = false
                populate(); settle(false, 0f); onChanged()
                return
            }
            if (extraMinute || minutes !in prefs.muteOptions) return
            duration = minutes; reviewing = false; question = nextQuestion(); bankSyncFailed = false
            populate(); position(extent)
            if (question == null) syncQuestion()
        }
        private fun changeDuration() {
            duration = 0; question = null; reviewing = false; populate(); position(extent)
        }
        private fun syncQuestion() {
            ReminderBankSync.refresh(context) { count ->
                if (sheet !== this || !opened || duration <= 0 || question != null) return@refresh
                bankSyncFailed = count == null
                question = nextQuestion()
                populate(); position(extent)
            }
        }
        private fun populate() {
            val selected = question
            val body = ui.vertical().apply {
                setPadding(ui.dp(12), ui.dp(10), ui.dp(12), ui.dp(10))
                ui.add(this, ui.tag(if (duration == 0) "专注提醒" else "延迟 $duration 分钟"))
                if (selected == null && duration > 0) {
                    ui.unavailableBank(this, prefs.bankJson.isNotBlank(), bankSyncFailed, ::syncQuestion, ::changeDuration)
                } else if (selected == null) {
                    ui.add(this, ui.label("稍后提醒", 17f, bold = true), 2)
                    ui.delayChoices(this, prefs, compact = true, canHold = { opened && sheet === this@Sheet },
                        onChoose = { choose(it) }, onExtraMinute = { choose(PopupReminderPolicy.EXTRA_DELAY_MINUTES, true) })
                } else if (reviewing) ui.revealedAnswer(this, selected, compact = true, onHeightChanged = ::remeasurePanel)
                else {
                    ui.add(this, ui.label("答对一题，延迟提醒", 16f, bold = true), 2)
                    ui.quiz(this, selected, compact = true, wide = horizontal && config.fontScale <= 1.25f,
                        onHeightChanged = ::remeasurePanel) { index ->
                        if (question !== selected || reviewing) return@quiz
                        if (index != selected.answer) { reviewing = true; populate(); position(extent) }
                        else {
                            prefs.mute(duration, System.currentTimeMillis())
                            duration = 0; question = null; reviewing = false
                            populate(); settle(false, 0f); onChanged()
                        }
                    }
                    ui.add(this, ui.button("更改延迟时长", compact = true, action = ::changeDuration), 6)
                }
            }
            val panel = if (reviewing) ui.reviewCard(body, compact = true, onNext = {
                if (reviewing && question === selected) {
                    question = nextQuestion(); reviewing = false; populate(); position(extent)
                }
            }, onChangeDuration = ::changeDuration) else ScrollView(ui.context).apply { isFillViewport = true; addView(body) }
            panel.background = ui.edgeSurface(Color.WHITE, 12, horizontal, ui.border); panel.clipToOutline = true
            if (horizontal) panel.setPadding(0, 0, 0, handleGutter) else panel.setPadding(handleGutter, 0, 0, 0)
            currentPanel = panel
            panel.measure(View.MeasureSpec.makeMeasureSpec(cardWidth, View.MeasureSpec.EXACTLY),
                View.MeasureSpec.makeMeasureSpec(maxHeight, View.MeasureSpec.AT_MOST))
            panelHeight = panel.measuredHeight.coerceAtLeast(1)
            moving.removeAllViews()
            viewport.getChildAt(0).layoutParams = FrameLayout.LayoutParams(cardWidth, panelHeight)
            moving.addView(panel, FrameLayout.LayoutParams(cardWidth, panelHeight))
            moving.addView(openBar, FrameLayout.LayoutParams(
                if (horizontal) minOf(cardWidth, handleLength) else handleGutter,
                if (horizontal) handleGutter else minOf(panelHeight, handleLength),
                if (horizontal) Gravity.BOTTOM or Gravity.CENTER_HORIZONTAL else Gravity.LEFT or Gravity.CENTER_VERTICAL,
            ))
            panelParams.width = cardWidth; panelParams.height = panelHeight
            updateCross()
        }

        private fun remeasurePanel() {
            val panel = currentPanel ?: return
            if (sheet !== this) return
            panel.measure(View.MeasureSpec.makeMeasureSpec(cardWidth, View.MeasureSpec.EXACTLY),
                View.MeasureSpec.makeMeasureSpec(maxHeight, View.MeasureSpec.AT_MOST))
            val nextHeight = panel.measuredHeight.coerceAtLeast(1)
            if (nextHeight == panelHeight) return
            panelHeight = nextHeight
            moving.layoutParams = FrameLayout.LayoutParams(cardWidth, panelHeight)
            panel.layoutParams = FrameLayout.LayoutParams(cardWidth, panelHeight)
            openBar.layoutParams = FrameLayout.LayoutParams(
                if (horizontal) minOf(cardWidth, handleLength) else handleGutter,
                if (horizontal) handleGutter else minOf(panelHeight, handleLength),
                if (horizontal) Gravity.BOTTOM or Gravity.CENTER_HORIZONTAL else Gravity.LEFT or Gravity.CENTER_VERTICAL,
            )
            panelParams.width = cardWidth; panelParams.height = panelHeight
            updateCross()
            if (opened && !animating && gesture.tracker == null) position(extent)
        }

        private fun updateCross() {
            val limit = EdgeSheetMotion.crossLimit(crossSpace, if (horizontal) cardWidth else panelHeight)
            val edgeOffset = (edgeCenterInset - thickness / 2).coerceAtLeast(0)
            if (horizontal) {
                panelParams.x = crossOffset.coerceIn(-limit, limit)
                panelParams.y = 0
                visualParams.x = crossOffset; visualParams.y = edgeOffset
            } else {
                panelParams.y = crossOffset.coerceIn(-limit, limit)
                panelParams.x = 0
                visualParams.y = crossOffset; visualParams.x = edgeOffset
            }
            if (collapsedAttached) runCatching { wm.updateViewLayout(folded, visualParams) }
            if (sheetAttached) runCatching { wm.updateViewLayout(viewport, panelParams) }
        }

        /** A stable window and hardware view translations keep layout and input coordinates out of the drag loop. */
        private fun position(value: Float) {
            shown = value.coerceIn(0f, extent)
            if (shown > 0f && !sheetAttached) {
                sheetAttached = runCatching { wm.addView(viewport, panelParams) }.isSuccess
            }
            if (horizontal) moving.translationY = shown - extent else moving.translationX = extent - shown
            if (shown <= 0f && sheetAttached) { runCatching { wm.removeViewImmediate(viewport) }; sheetAttached = false }
            feedback()
        }

        private fun settle(open: Boolean, speed: Float) {
            animator?.cancel()
            opened = open
            if (open && question == null) {
                if (duration > 0) syncQuestion() else ReminderBankSync.refresh(context)
            }
            val target = if (open) extent else 0f
            if (abs(shown - target) < 1f) { position(target); return }
            animator = ValueAnimator.ofFloat(shown, target).apply {
                duration = EdgeSheetMotion.duration(abs(shown - target), speed, density)
                interpolator = DecelerateInterpolator(1.4f)
                addUpdateListener { position(it.animatedValue as Float) }
                addListener(object : AnimatorListenerAdapter() {
                    override fun onAnimationStart(animation: Animator) { animating = true; feedback() }
                    override fun onAnimationEnd(animation: Animator) { animating = false; feedback() }
                })
                start()
            }
        }

        private fun peekTo(targetValue: Float) {
            animator?.cancel()
            val target = targetValue.coerceIn(0f, extent)
            if (abs(shown - target) < 1f) { position(target); return }
            if (!ValueAnimator.areAnimatorsEnabled()) { position(target); return }
            animator = ValueAnimator.ofFloat(shown, target).apply {
                duration = 135L
                interpolator = DecelerateInterpolator(1.6f)
                addUpdateListener { position(it.animatedValue as Float) }
                addListener(object : AnimatorListenerAdapter() {
                    override fun onAnimationStart(animation: Animator) { animating = true; feedback() }
                    override fun onAnimationEnd(animation: Animator) { animating = false; feedback() }
                })
                start()
            }
        }

        private fun animatePulse(to: Float, durationMs: Long, bounce: Boolean = false) {
            pulseAnimator?.cancel()
            if (!ValueAnimator.areAnimatorsEnabled()) {
                tapPulse = to
                feedback()
                return
            }
            pulseAnimator = ValueAnimator.ofFloat(tapPulse, to).apply {
                duration = durationMs
                interpolator = if (bounce) OvershootInterpolator(1.6f) else DecelerateInterpolator(1.5f)
                addUpdateListener {
                    tapPulse = (it.animatedValue as Float).coerceIn(0f, 1.35f)
                    folded.invalidate()
                    openBar.invalidate()
                }
                start()
            }
        }

        fun scheduleCountdownTick() {
            countdownHandler.removeCallbacks(countdownTick)
            val start = countdownStartAt ?: return
            val due = countdownDueAt ?: return
            if (!collapsedAttached || due <= start) return
            val remainingMs = due - System.currentTimeMillis()
            if (remainingMs <= 0L) return
            val interval = if (remainingMs <= 120_000L) 1_000L else 2_000L
            countdownHandler.postDelayed(countdownTick, interval)
        }

        fun feedback() {
            // Keep the folded touch window VISIBLE while it owns an active pointer sequence;
            // hiding it mid-drag causes InputDispatcher to cancel the gesture immediately.
            folded.visibility = if (EdgeSheetMotion.foldedVisible(shown, gesture.ownsFoldedTouch)) View.VISIBLE else View.INVISIBLE
            folded.invalidate(); openBar.invalidate()
        }
        fun remove() {
            countdownHandler.removeCallbacksAndMessages(null)
            animator?.cancel(); pulseAnimator?.cancel(); gesture.release()
            if (sheetAttached) runCatching { wm.removeViewImmediate(viewport) }
            if (collapsedAttached) runCatching { wm.removeViewImmediate(folded) }
            sheetAttached = false; collapsedAttached = false
        }

        private inner class Bar(private val isFolded: Boolean) : View(ui.context) {
            private val paint = Paint(Paint.ANTI_ALIAS_FLAG)
            private val rect = RectF()
            private val clipPath = Path()
            init { importantForAccessibility = IMPORTANT_FOR_ACCESSIBILITY_YES; contentDescription = "专注提醒，向内拖动展开" }
            override fun onDraw(canvas: Canvas) {
                if (isFolded && shown > 0f) return
                val engaged = gesture.activated || animating || tapPulse > 0.01f
                val pulse = if (gesture.activated) maxOf(tapPulse, 1f) else tapPulse
                val halfWidth = ui.dp(2) + ui.dp(1) * pulse
                val baseLen = ui.dp(88) + ui.dp(12) * pulse
                val length = minOf(baseLen, ((if (horizontal) width else height) - ui.dp(16)).toFloat()) / 2f
                val cx = width / 2f; val cy = height / 2f
                if (engaged && pulse > 0.01f) {
                    paint.color = Color.argb((34 * pulse.coerceIn(0f, 1f)).roundToInt(), Color.red(color), Color.green(color), Color.blue(color))
                    val halfTouch = ui.dp(12).toFloat()
                    rect.set(cx - if (horizontal) length + ui.dp(6) else halfTouch, cy - if (horizontal) halfTouch else length + ui.dp(6),
                        cx + if (horizontal) length + ui.dp(6) else halfTouch, cy + if (horizontal) halfTouch else length + ui.dp(6))
                    canvas.drawRoundRect(rect, ui.dp(6).toFloat(), ui.dp(6).toFloat(), paint)
                }
                val halo = halfWidth + ui.dp(2)
                rect.set(cx - if (horizontal) length + ui.dp(2) else halo, cy - if (horizontal) halo else length + ui.dp(2),
                    cx + if (horizontal) length + ui.dp(2) else halo, cy + if (horizontal) halo else length + ui.dp(2))
                paint.color = Color.argb(95, 255, 255, 255)
                canvas.drawRoundRect(rect, halo, halo, paint)
                rect.set(cx - if (horizontal) length else halfWidth, cy - if (horizontal) halfWidth else length,
                    cx + if (horizontal) length else halfWidth, cy + if (horizontal) halfWidth else length)
                val barAlpha = if (engaged || opened) 255 else 215
                paint.color = color; paint.alpha = barAlpha
                canvas.drawRoundRect(rect, halfWidth, halfWidth, paint)

                val remaining = PopupReminderPolicy.remainingFraction(countdownStartAt, countdownDueAt, System.currentTimeMillis())
                if (remaining != null && remaining > 0.005f) {
                    val saved = canvas.save()
                    clipPath.reset()
                    clipPath.addRoundRect(rect, halfWidth, halfWidth, Path.Direction.CW)
                    canvas.clipPath(clipPath)
                    paint.color = PopupReminderPolicy.COUNTDOWN_GRAY_COLOR
                    paint.alpha = barAlpha
                    if (horizontal) {
                        canvas.drawRect(rect.left, rect.top, rect.left + rect.width() * remaining, rect.bottom, paint)
                    } else {
                        canvas.drawRect(rect.left, rect.top, rect.right, rect.top + rect.height() * remaining, paint)
                    }
                    canvas.restoreToCount(saved)
                }
                contentDescription = when {
                    gesture.drag == EdgeDrag.REPOSITION -> "正在移动提醒条"
                    gesture.drag == EdgeDrag.PULL -> "正在拖动提醒卡"
                    animating -> if (opened) "正在展开提醒卡" else "正在收起提醒卡"
                    gesture.activated -> "提醒条已按下"
                    opened -> "向外拖动收起提醒卡"
                    else -> "向内拖动展开提醒卡"
                }
            }
            override fun onInitializeAccessibilityNodeInfo(info: AccessibilityNodeInfo) {
                super.onInitializeAccessibilityNodeInfo(info)
                info.addAction(if (opened) AccessibilityNodeInfo.AccessibilityAction.ACTION_COLLAPSE else AccessibilityNodeInfo.AccessibilityAction.ACTION_EXPAND)
            }
            override fun performAccessibilityAction(action: Int, args: android.os.Bundle?): Boolean {
                if (action == AccessibilityNodeInfo.AccessibilityAction.ACTION_EXPAND.id || action == AccessibilityNodeInfo.AccessibilityAction.ACTION_COLLAPSE.id) {
                    settle(action == AccessibilityNodeInfo.AccessibilityAction.ACTION_EXPAND.id, 0f); return true
                }
                return super.performAccessibilityAction(action, args)
            }
        }

        private inner class Gesture {
            var tracker: VelocityTracker? = null
                private set
            var drag: EdgeDrag? = null
                private set
            private var source = -1
            val ownsFoldedTouch: Boolean get() = source == 1 && tracker != null
            var activated = false
                private set
            private var startAxis = 0f
            private var startCross = 0f
            private var startOffset = 0f
            private var startCrossOffset = 0
            private var startTime = 0L
            private var startedOpen = false
            private fun axis(event: MotionEvent) = if (horizontal) event.rawY else -event.rawX
            private fun cross(event: MotionEvent) = if (horizontal) event.rawX else event.rawY
            fun touch(event: MotionEvent, origin: Int, allowMove: Boolean): Boolean {
                if (event.actionMasked == MotionEvent.ACTION_DOWN) {
                    // A child ScrollView may take its UP/CANCEL after the card contents are replaced.
                    // A new pointer sequence always owns a fresh tracker.
                    release()
                    animator?.cancel()
                    source = origin; startAxis = axis(event); startCross = cross(event); startOffset = shown
                    startCrossOffset = crossOffset; startTime = event.eventTime; startedOpen = opened
                    tracker = VelocityTracker.obtain()
                    activated = origin == 1 || origin == 3
                    if (activated) {
                        animatePulse(1f, 120L)
                        if (origin == 1 && !startedOpen) {
                            // Peek the card out just enough to snap around and wrap the bar.
                            peekTo(peekExtent)
                        }
                    }
                    record(event); feedback()
                    return false
                }
                if (tracker == null || source != origin) return false
                if (event.actionMasked == MotionEvent.ACTION_POINTER_DOWN || event.actionMasked == MotionEvent.ACTION_CANCEL) {
                    return cancel()
                }
                record(event)
                val pull = axis(event) - startAxis
                val along = cross(event) - startCross
                if (drag == null) {
                    val candidate = EdgeSheetMotion.drag(pull, along, ui.dp(6))
                    if (allowMove || candidate == EdgeDrag.PULL && pull < 0) {
                        drag = candidate
                        if (candidate == EdgeDrag.PULL) {
                            animator?.cancel()
                            startOffset = shown
                            startAxis = axis(event)
                        }
                    }
                }
                val dragPull = axis(event) - startAxis
                when (drag) {
                    EdgeDrag.PULL -> position(startOffset + dragPull)
                    EdgeDrag.REPOSITION -> {
                        crossOffset = (startCrossOffset + along.roundToInt()).coerceIn(-crossLimit, crossLimit)
                        // Only movement along the screen edge changes a window's geometry.
                        updateCross(); feedback()
                    }
                    null -> Unit
                }
                val claimed = drag != null
                if (event.actionMasked == MotionEvent.ACTION_UP) {
                    tracker?.computeCurrentVelocity(1000, ViewConfiguration.get(ui.context).scaledMaximumFlingVelocity.toFloat())
                    val velocity = if (horizontal) tracker?.yVelocity ?: 0f else -(tracker?.xVelocity ?: 0f)
                    val speed = EdgeSheetMotion.releaseSpeed(velocity, dragPull, event.eventTime - startTime, density)
                    if (BuildConfig.DEBUG) android.util.Log.d("FocusEdgeGesture",
                        "release source=$source drag=$drag pull=$dragPull elapsed=${event.eventTime - startTime} velocity=$velocity shown=$shown extent=$extent speed=$speed")
                    val current = drag
                    val wasBar = source == 1 || source == 3
                    release()
                    if (current == EdgeDrag.REPOSITION && crossLimit > 0) prefs.saveEdgePosition(horizontal, crossOffset.toFloat() / crossLimit)
                    if (current == null && wasBar) {
                        // Intercept taps with tactile + spring visual feedback, and retract any peek without opening.
                        (if (startedOpen) openBar else folded).performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP)
                        animatePulse(0f, 220L, bounce = true)
                    } else {
                        animatePulse(0f, 140L)
                    }
                    val targetOpen = EdgeSheetMotion.targetOpenAfterRelease(current, shown, extent, speed, startedOpen, density)
                    settle(targetOpen, if (current == EdgeDrag.PULL) speed else 0f)
                }
                return claimed
            }
            private fun record(event: MotionEvent) {
                val raw = MotionEvent.obtain(event)
                raw.offsetLocation(event.rawX - event.x, event.rawY - event.y)
                tracker?.addMovement(raw); raw.recycle()
            }
            fun cancel(): Boolean {
                val claimed = drag != null
                if (drag == EdgeDrag.REPOSITION) { crossOffset = startCrossOffset; updateCross() }
                release()
                animatePulse(0f, 140L)
                if (claimed || (shown > 0f) != startedOpen) settle(startedOpen, 0f)
                return claimed
            }
            fun release() {
                tracker?.recycle(); tracker = null; drag = null; source = -1; activated = false
                feedback()
            }
        }
    }
}

internal enum class EdgeDrag { PULL, REPOSITION }
internal object EdgeSheetMotion {
    fun peekExtent(edgeCenterInset: Int, handleGutter: Int): Int = edgeCenterInset + handleGutter / 2
    fun foldedVisible(shown: Float, ownsFoldedTouch: Boolean): Boolean = shown <= 0f || ownsFoldedTouch
    fun targetOpenAfterRelease(
        drag: EdgeDrag?,
        offset: Float,
        extent: Float,
        speed: Float,
        startedOpen: Boolean,
        density: Float,
    ): Boolean = when (drag) {
        EdgeDrag.PULL -> opens(offset, extent, speed, startedOpen, density)
        EdgeDrag.REPOSITION, null -> startedOpen
    }
    fun drag(pull: Float, cross: Float, slop: Int): EdgeDrag? {
        if (maxOf(abs(pull), abs(cross)) < slop) return null
        return if (abs(pull) >= abs(cross)) EdgeDrag.PULL else EdgeDrag.REPOSITION
    }
    fun crossLimit(available: Int, size: Int): Int = ((available - size) / 2).coerceAtLeast(0)
    fun releaseSpeed(tracked: Float, displacement: Float, elapsedMs: Long, density: Float): Float =
        if (elapsedMs in 1..155 && abs(tracked) < 240 * density) displacement * 1000f / elapsedMs else tracked
    fun opens(offset: Float, extent: Float, speed: Float, opened: Boolean, density: Float): Boolean {
        if (abs(speed) >= 320 * density) return speed > 0
        val projected = (offset + speed * .12f).coerceIn(0f, extent)
        return projected >= extent * if (opened) .60f else .35f
    }
    fun duration(remaining: Float, speed: Float, density: Float): Long =
        (90 + remaining / (density.coerceAtLeast(1f) * 1.4f + abs(speed) / 1000f)).toLong().coerceIn(100, 240)
}
