package com.mutsumi.focus

import android.app.Activity
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.res.Configuration
import android.graphics.Color
import android.net.Uri
import android.nfc.NfcAdapter
import android.os.Build
import android.os.Bundle
import android.os.SystemClock
import android.os.VibrationEffect
import android.os.Vibrator
import android.os.VibratorManager
import android.provider.Settings
import android.util.Log
import android.view.Gravity
import android.view.KeyEvent
import android.view.MotionEvent
import android.view.View
import android.webkit.CookieManager
import android.webkit.GeolocationPermissions
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.FrameLayout
import androidx.activity.ComponentActivity
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.core.content.ContextCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat

class MainActivity : ComponentActivity() {
    private lateinit var webView: WebView
    private lateinit var contentRoot: FrameLayout
    private var receiverRegistered = false
    private var backInFlight = false
    private var cacheFallbackUrl: String? = null
    private var cacheFallbackPending = false
    private var fileChooserCallback: ValueCallback<Array<Uri>>? = null
    private var fileChooserPage: String? = null
    @Volatile private var fileChooserInFlight = false
    @Volatile private var fileChooserReturnedAt = 0L
    @Volatile private var systemOrientation = Configuration.ORIENTATION_UNDEFINED
    private var chromeColor = Color.rgb(247, 248, 247)
    private var chromeDark = false
    @Volatile private var pendingFocusDestination: String? = null
    private data class PendingNfcWrite(val tagId: Long, val uri: String, val ruleName: String, val label: String)
    private var pendingNfcWrite: PendingNfcWrite? = null
    @Volatile private var nfcWriteInFlight = false
    private var resumedForNfc = false
    private val nfcExecutor = java.util.concurrent.Executors.newSingleThreadExecutor()
    private var geolocationCallback: GeolocationPermissions.Callback? = null
    private var geolocationOrigin: String? = null
    private var geolocationPage: String? = null
    private val locationPermission = registerForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) {
        val samePage = !isFinishing && !isDestroyed && ::webView.isInitialized && webView.url == geolocationPage && hasTrustedDocument()
        finishGeolocation(samePage && (it[android.Manifest.permission.ACCESS_FINE_LOCATION] == true ||
            it[android.Manifest.permission.ACCESS_COARSE_LOCATION] == true))
    }

    private fun finishGeolocation(allowed: Boolean) {
        val callback = geolocationCallback
        val origin = geolocationOrigin
        geolocationCallback = null; geolocationOrigin = null; geolocationPage = null
        if (callback != null && origin != null) callback.invoke(origin, allowed, false)
    }
    private val imageChooser = registerForActivityResult(ActivityResultContracts.GetContent()) { uri ->
        fileChooserReturnedAt = SystemClock.uptimeMillis()
        if (BuildConfig.DEBUG) Log.d("MutsumiPicker", "result cancelled=${uri == null}")
        fileChooserInFlight = false
        val samePage = !isFinishing && !isDestroyed && ::webView.isInitialized &&
            webView.url == fileChooserPage && webView.url?.let(::isTrustedUrl) == true
        val image = if (samePage) readableImage(uri) else null
        completeFileChooser(image?.let { arrayOf(it) })
    }

    private val refreshReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) {
            refreshTrustedDocument()
        }
    }

    private fun refreshTrustedDocument() {
        if (!hasTrustedDocument()) return
        webView.post {
            if (hasTrustedDocument()) webView.evaluateJavascript("window.MutsumiWeb?.refresh?.()", null)
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        // A restored picker result belongs to the destroyed WebView. Reject
        // another launch until that old result is delivered and discarded.
        fileChooserInFlight = savedInstanceState?.getBoolean("imageChooserInFlight") == true
        CookieManager.getInstance().setAcceptCookie(true)
        setContentView(buildContent())
        configureWebView()
        updateWindowLayout()
        FocusService.acknowledgeFromNotification(this, intent)
        pendingFocusDestination = intent.getStringExtra("focus_destination")
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (BuildConfig.DEBUG) Log.d("MutsumiPicker", "back pending=$fileChooserInFlight sinceResult=${SystemClock.uptimeMillis() - fileChooserReturnedAt}")
                // The system picker owns its cancellation gesture. A trailing
                // Back delivered as it returns must not also close the drawer.
                if (fileChooserInFlight || SystemClock.uptimeMillis() - fileChooserReturnedAt < 300) return
                if (backInFlight) return
                backInFlight = true
                // A modal owns Back before the document's navigation history.
                webView.evaluateJavascript("""(() => {
                    const dialogs = [...document.querySelectorAll('dialog[open]')];
                    const dialog = dialogs[dialogs.length - 1];
                    if (!dialog) return false;
                    const event = new Event('cancel', {cancelable: true});
                    dialog.dispatchEvent(event);
                    if (!event.defaultPrevented) dialog.close();
                    return true;
                })()""") { handled ->
                    backInFlight = false
                    if (!isFinishing && !isDestroyed && handled != "true") {
                        if (webView.canGoBack()) webView.goBack() else {
                            isEnabled = false
                            onBackPressedDispatcher.onBackPressed()
                        }
                    }
                }
            }
        })
        val restored = savedInstanceState != null && webView.restoreState(savedInstanceState) != null
        if (!restored) webView.loadUrl(restorableUrl(FocusStateStore(this).lastPageUrl()))
    }

    private fun buildContent(): View {
        val mode = getSharedPreferences("focus_runtime", Context.MODE_PRIVATE).getString("theme_mode", "system")
        chromeDark = mode == "dark" || mode == "system" && resources.configuration.uiMode and Configuration.UI_MODE_NIGHT_MASK == Configuration.UI_MODE_NIGHT_YES
        chromeColor = if (chromeDark) Color.rgb(25, 31, 39) else Color.rgb(247, 248, 247)
        val root = FrameLayout(this).apply { setBackgroundColor(chromeColor) }
        contentRoot = root
        webView = WebView(this).apply { setBackgroundColor(chromeColor) }
        root.addView(webView, FrameLayout.LayoutParams(-1, -1))
        return root
    }

    @Suppress("SetJavaScriptEnabled")
    private fun configureWebView() {
        WebView.setWebContentsDebuggingEnabled(BuildConfig.DEBUG)
        webView.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            setGeolocationEnabled(true)
            setSupportZoom(false)
            builtInZoomControls = false
            displayZoomControls = false
            textZoom = 100
            useWideViewPort = true
            loadWithOverviewMode = false
            mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            allowFileAccess = false
            allowContentAccess = false
            cacheMode = WebSettings.LOAD_DEFAULT
            setSupportMultipleWindows(false)
            userAgentString = "$userAgentString MutsumiFocus/${BuildConfig.VERSION_NAME}"
        }
        webView.addJavascriptInterface(FocusBridge(this), "MutsumiAndroid")
        webView.setOnKeyListener { _, key, event ->
            key == KeyEvent.KEYCODE_BACK && (fileChooserInFlight || event.downTime <= fileChooserReturnedAt ||
                SystemClock.uptimeMillis() - fileChooserReturnedAt < 300)
        }
        webView.webChromeClient = object : WebChromeClient() {
            override fun onGeolocationPermissionsShowPrompt(origin: String, callback: GeolocationPermissions.Callback) {
                if (!hasTrustedDocument() || !isTrustedUrl(origin) || geolocationCallback != null) {
                    callback.invoke(origin, false, false)
                    return
                }
                geolocationCallback = callback; geolocationOrigin = origin; geolocationPage = webView.url
                val allowed = listOf(android.Manifest.permission.ACCESS_FINE_LOCATION, android.Manifest.permission.ACCESS_COARSE_LOCATION)
                    .any { ContextCompat.checkSelfPermission(this@MainActivity, it) == android.content.pm.PackageManager.PERMISSION_GRANTED }
                if (allowed) finishGeolocation(true) else locationPermission.launch(arrayOf(
                    android.Manifest.permission.ACCESS_FINE_LOCATION, android.Manifest.permission.ACCESS_COARSE_LOCATION))
            }

            override fun onGeolocationPermissionsHidePrompt() { finishGeolocation(false) }
            override fun onShowFileChooser(
                view: WebView,
                callback: ValueCallback<Array<Uri>>,
                params: FileChooserParams,
            ): Boolean {
                if (callback === fileChooserCallback) return true
                val acceptTypes = params.acceptTypes.filter { it.isNotBlank() }
                val imagesOnly = acceptTypes.isNotEmpty() && acceptTypes.all {
                    it.trim().startsWith("image/", ignoreCase = true)
                }
                if (view !== webView || view.url?.let(::isTrustedUrl) != true ||
                    isFinishing || isDestroyed || fileChooserInFlight ||
                    params.mode != FileChooserParams.MODE_OPEN || !imagesOnly
                ) {
                    // We own cancellation, including repeated requests while
                    // the existing system picker still has an outstanding result.
                    deliverFileChoice(callback, null)
                    return true
                }
                fileChooserCallback = callback
                fileChooserPage = view.url
                fileChooserInFlight = true
                try {
                    imageChooser.launch("image/*")
                } catch (_: RuntimeException) {
                    fileChooserInFlight = false
                    completeFileChooser(null)
                }
                return true
            }
        }
        webView.webViewClient = object : WebViewClient() {
            override fun shouldInterceptRequest(view: WebView, request: WebResourceRequest): WebResourceResponse? {
                if (!isTrustedUrl(request.url.toString()) || request.method != "GET") return null
                val asset = when (request.url.path) {
                    "/static/app.js" -> "app.js"
                    "/static/friends.js" -> "friends.js"
                    "/static/dashboard-clock.js" -> "dashboard-clock.js"
                    "/static/status-icons.js" -> "status-icons.js"
                    "/static/paper-tape.js" -> "paper-tape.js"
                    "/static/drawer-gestures.js" -> "drawer-gestures.js"
                    "/static/app-pages.js" -> "app-pages.js"
                    "/static/app-pages.css" -> "app-pages.css"
                    "/static/daily-report.js" -> "daily-report.js"
                    "/static/day-timeline.js" -> "day-timeline.js"
                    "/static/viewport-scale.css" -> "viewport-scale.css"
                    "/static/viewport-scale.js" -> "viewport-scale.js"
                    "/static/dashboard-details.js" -> "dashboard-details.js"
                    "/static/focus-entry.js" -> "focus-entry.js"
                    "/static/focus-entry.css" -> "focus-entry.css"
                    else -> return null
                }
                return WebResourceResponse(if (asset.endsWith(".css")) "text/css" else "application/javascript",
                    "UTF-8", 200, "OK", mapOf("Cache-Control" to "no-store"), if (asset == "app.js") java.io.SequenceInputStream(java.util.Collections.enumeration(listOf("dashboard-clock.js", "status-icons.js", "paper-tape.js", "drawer-gestures.js", "app-pages.js", "friends.js", "app.js").map { assets.open("dashboard/$it") }))
                    else assets.open("dashboard/$asset"))
            }

            override fun onPageStarted(view: WebView, url: String?, favicon: android.graphics.Bitmap?) {
                finishGeolocation(false)
                // Retry cache at most once per navigation, including a second
                // offline visit to the same route after reconnection.
                if (cacheFallbackPending && url == cacheFallbackUrl) {
                    cacheFallbackPending = false
                } else {
                    cacheFallbackUrl = null
                    cacheFallbackPending = false
                    view.settings.cacheMode = WebSettings.LOAD_DEFAULT
                }
                // Never deliver a selected file into a newly navigated document.
                completeFileChooser(null)
                super.onPageStarted(view, url, favicon)
            }

            override fun onReceivedError(view: WebView, request: WebResourceRequest, error: android.webkit.WebResourceError) {
                super.onReceivedError(view, request, error)
                val url = request.url.toString()
                val offlineError = error.errorCode in setOf(ERROR_HOST_LOOKUP, ERROR_CONNECT, ERROR_TIMEOUT, ERROR_IO)
                if (request.isForMainFrame && offlineError && isTrustedUrl(url) && cacheFallbackUrl != url) {
                    cacheFallbackUrl = url
                    cacheFallbackPending = true
                    view.settings.cacheMode = WebSettings.LOAD_CACHE_ELSE_NETWORK
                    view.loadUrl(url)
                }
            }

            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                val target = request.url
                if (isTrustedUrl(target.toString())) return false
                try { startActivity(Intent(Intent.ACTION_VIEW, target)) }
                catch (_: android.content.ActivityNotFoundException) { /* No handler for this external route. */ }
                return true
            }

            override fun doUpdateVisitedHistory(view: WebView, url: String?, isReload: Boolean) {
                super.doUpdateVisitedHistory(view, url, isReload)
                if (url != null && isTrustedUrl(url)) FocusStateStore(this@MainActivity).setLastPageUrl(url)
            }

            override fun onPageFinished(view: WebView, url: String) {
                super.onPageFinished(view, url)
                if (!cacheFallbackPending) view.settings.cacheMode = WebSettings.LOAD_DEFAULT
                if (isTrustedUrl(url)) {
                    FocusStateStore(this@MainActivity).setLastPageUrl(url)
                    if (Uri.parse(url).path in setOf("/login", "/register")) {
                        FocusService.clear(this@MainActivity)
                    } else {
                        view.evaluateJavascript("document.body?.dataset.page === 'home' && document.body?.dataset.role === 'admin'") { home ->
                            if (home == "true" && view.url == url) ReminderBankSync.refresh(this@MainActivity)
                        }
                    }
                    deliverFocusDestination()
                }
            }
        }
    }

    override fun onSaveInstanceState(outState: Bundle) {
        outState.putBoolean("imageChooserInFlight", fileChooserInFlight)
        webView.saveState(outState)
        super.onSaveInstanceState(outState)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        if (handlePendingNfcWriteIntent(intent)) return
        FocusService.acknowledgeFromNotification(this, intent)
        pendingFocusDestination = intent.getStringExtra("focus_destination")
        deliverFocusDestination()
    }

    override fun onResume() {
        super.onResume()
        resumedForNfc = true
        updateNfcForegroundDispatch()
        updateWindowLayout()
        FocusService.setAppVisible(this, true)
        FocusService.requestReminderCheck(this)
        // A notification can change focus while this Activity's receiver is
        // stopped. Reconcile the retained document as soon as it returns.
        refreshTrustedDocument()
    }

    override fun onConfigurationChanged(newConfig: Configuration) {
        super.onConfigurationChanged(newConfig)
        updateWindowLayout()
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (hasFocus && ::contentRoot.isInitialized) {
            updateWindowLayout()
            refreshTrustedDocument()
        }
    }

    private fun updateWindowLayout() {
        systemOrientation = resources.configuration.orientation
        AppWindowLayout.apply(this, contentRoot)
        applyChromeAppearance()
        ViewCompat.requestApplyInsets(contentRoot)
        if (hasTrustedDocument()) webView.post {
            if (hasTrustedDocument()) webView.evaluateJavascript("window.MutsumiViewport?.update?.()", null)
        }
    }

    internal fun updateChromeAppearance(background: String, dark: Boolean) {
        val color = runCatching { Color.parseColor(background) or 0xFF000000.toInt() }.getOrNull() ?: return
        if (chromeColor == color && chromeDark == dark) return
        chromeColor = color
        chromeDark = dark
        applyChromeAppearance()
    }

    private fun applyChromeAppearance() {
        // The padded root is actually behind edge-to-edge system bar insets.
        // Setting only the deprecated Window.statusBarColor cannot cover it.
        contentRoot.setBackgroundColor(chromeColor)
        if (systemOrientation != Configuration.ORIENTATION_LANDSCAPE) {
            WindowCompat.getInsetsController(window, contentRoot).apply {
                isAppearanceLightStatusBars = !chromeDark
                isAppearanceLightNavigationBars = !chromeDark
            }
        }
    }

    internal fun getDisplayOrientation(): String = when (systemOrientation) {
        Configuration.ORIENTATION_LANDSCAPE -> "landscape"
        Configuration.ORIENTATION_PORTRAIT -> "portrait"
        else -> "unknown"
    }

    override fun onStart() {
        super.onStart()
        if (!receiverRegistered) {
            val filter = IntentFilter(FocusService.ACTION_REFRESH_WEB)
            ContextCompat.registerReceiver(this, refreshReceiver, filter, ContextCompat.RECEIVER_NOT_EXPORTED)
            receiverRegistered = true
        }
    }

    override fun onPause() {
        resumedForNfc = false
        disableNfcForegroundDispatch()
        FocusService.setAppVisible(this, false)
        super.onPause()
    }

    override fun onStop() {
        FocusService.setAppVisible(this, false)
        if (receiverRegistered) {
            unregisterReceiver(refreshReceiver)
            receiverRegistered = false
        }
        super.onStop()
    }

    override fun onDestroy() {
        pendingNfcWrite = null
        nfcExecutor.shutdownNow()
        finishGeolocation(false)
        completeFileChooser(null)
        webView.removeJavascriptInterface("MutsumiAndroid")
        webView.destroy()
        super.onDestroy()
    }

    internal fun getNfcStatus(): String {
        val adapter = NfcAdapter.getDefaultAdapter(this) ?: return "unsupported"
        return if (adapter.isEnabled) "ready" else "disabled"
    }

    internal fun openNfcSettings() {
        runCatching {
            startActivity(Intent(Settings.ACTION_NFC_SETTINGS))
        }.onFailure {
            runCatching { startActivity(Intent(Settings.ACTION_WIRELESS_SETTINGS)) }
        }
    }

    internal fun startNfcWrite(tagId: Long, uri: String, ruleName: String, label: String) {
        val status = getNfcStatus()
        if (status != "ready") {
            val message = if (status == "disabled") "请先在系统设置中开启 NFC。" else "当前设备不支持 NFC。"
            deliverNfcWriteResult(ok = false, tagId = tagId, uid = "", error = message, cancelled = false)
            return
        }
        if (NfcCheckinCodec.parseToken(uri) == null) {
            deliverNfcWriteResult(ok = false, tagId = tagId, uid = "", error = "无效的写卡地址。", cancelled = false)
            return
        }
        pendingNfcWrite = PendingNfcWrite(tagId, uri, ruleName, label)
        updateNfcForegroundDispatch()
    }

    internal fun cancelNfcWrite(notifyWeb: Boolean = true) {
        val previous = pendingNfcWrite
        pendingNfcWrite = null
        disableNfcForegroundDispatch()
        if (notifyWeb && previous != null) {
            deliverNfcWriteResult(ok = false, tagId = previous.tagId, uid = "", error = "", cancelled = true)
        }
    }

    private fun updateNfcForegroundDispatch() {
        val adapter = NfcAdapter.getDefaultAdapter(this) ?: return
        if (!resumedForNfc || pendingNfcWrite == null || !adapter.isEnabled) {
            disableNfcForegroundDispatch()
            return
        }
        runCatching {
            val intent = Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP)
            val flags = PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_MUTABLE
            val pendingIntent = PendingIntent.getActivity(this, 4088, intent, flags)
            adapter.enableForegroundDispatch(this, pendingIntent, null, null)
        }
    }

    private fun disableNfcForegroundDispatch() {
        runCatching { NfcAdapter.getDefaultAdapter(this)?.disableForegroundDispatch(this) }
    }

    private fun handlePendingNfcWriteIntent(intent: Intent): Boolean {
        val action = intent.action ?: return false
        if (action !in setOf(NfcAdapter.ACTION_TAG_DISCOVERED, NfcAdapter.ACTION_NDEF_DISCOVERED, NfcAdapter.ACTION_TECH_DISCOVERED)) {
            return false
        }
        val request = pendingNfcWrite ?: return false
        if (nfcWriteInFlight) return true
        val tag = NfcCheckinCodec.extractTag(intent)
        nfcWriteInFlight = true
        nfcExecutor.execute {
            val outcome = NfcCheckinCodec.writeTag(tag, request.uri, packageName)
            runOnUiThread {
                nfcWriteInFlight = false
                if (pendingNfcWrite?.tagId == request.tagId) {
                    pendingNfcWrite = null
                    disableNfcForegroundDispatch()
                }
                vibrateNfcWrite(outcome.ok)
                deliverNfcWriteResult(outcome.ok, request.tagId, outcome.uid, outcome.error, cancelled = false)
            }
        }
        return true
    }

    private fun vibrateNfcWrite(success: Boolean) {
        runCatching {
            val vibrator = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                getSystemService(VibratorManager::class.java)?.defaultVibrator
            } else {
                @Suppress("DEPRECATION")
                getSystemService(Vibrator::class.java)
            } ?: return
            if (!vibrator.hasVibrator()) return
            val effect = if (success) {
                VibrationEffect.createOneShot(45L, VibrationEffect.DEFAULT_AMPLITUDE)
            } else {
                VibrationEffect.createWaveform(longArrayOf(0L, 40L, 65L, 40L), -1)
            }
            vibrator.vibrate(effect)
        }
    }

    private fun deliverNfcWriteResult(ok: Boolean, tagId: Long, uid: String, error: String, cancelled: Boolean) {
        if (!hasTrustedDocument()) return
        val payload = org.json.JSONObject().apply {
            put("ok", ok)
            put("tagId", tagId)
            put("uid", uid)
            put("error", error)
            put("cancelled", cancelled)
        }.toString()
        webView.evaluateJavascript("window.MutsumiNfc?.onWriteResult?.(${org.json.JSONObject.quote(payload)})", null)
    }

    fun openPermissionSetup() {
        startActivity(Intent(this, PermissionSetupActivity::class.java))
    }

    private fun deliverFocusDestination() {
        val destination = pendingFocusDestination ?: return
        if (!hasTrustedDocument()) return
        webView.evaluateJavascript("window.MutsumiWeb?.navigateFocus?.(${org.json.JSONObject.quote(destination)}) || false") { handled ->
            if (handled == "true") pendingFocusDestination = null
        }
    }

    internal fun focusDestination(): String = pendingFocusDestination.orEmpty()
    internal fun clearFocusDestination() { pendingFocusDestination = null }

    private fun restorableUrl(candidate: String?): String =
        candidate?.takeIf(::isTrustedUrl) ?: BuildConfig.DASHBOARD_URL

    private fun isTrustedUrl(candidate: String): Boolean {
        val configured = Uri.parse(BuildConfig.DASHBOARD_URL)
        val target = Uri.parse(candidate)
        return target.scheme == "https" && target.host == configured.host && target.port == configured.port
    }

    internal fun hasTrustedDocument(): Boolean =
        !isFinishing && !isDestroyed && ::webView.isInitialized &&
            webView.url?.let(::isTrustedUrl) == true

    internal fun imagePickerOwnsBack(): Boolean =
        fileChooserInFlight || SystemClock.uptimeMillis() - fileChooserReturnedAt < 750

    private fun readableImage(uri: Uri?): Uri? {
        if (uri?.scheme != "content" || uri.authority.isNullOrBlank()) return null
        // No arbitrary file:// access or app-private provider URIs from an
        // untrusted picker. Backend validation remains authoritative for bytes.
        if (uri.authority == packageName || uri.authority!!.startsWith("$packageName.")) return null
        return try {
            if (contentResolver.getType(uri)?.startsWith("image/", ignoreCase = true) != true) return null
            contentResolver.openAssetFileDescriptor(uri, "r")?.use { uri }
        } catch (_: java.io.IOException) {
            null
        } catch (_: RuntimeException) {
            null
        }
    }

    private fun completeFileChooser(uris: Array<Uri>?) {
        val callback = fileChooserCallback
        // Clear ownership before invoking WebView: callbacks can re-enter.
        fileChooserCallback = null
        fileChooserPage = null
        if (callback != null) deliverFileChoice(callback, uris)
    }

    private fun deliverFileChoice(callback: ValueCallback<Array<Uri>>, uris: Array<Uri>?) {
        try { callback.onReceiveValue(uris) } catch (_: RuntimeException) {
            // An already destroyed renderer must not crash the Activity.
        }
    }

    private fun dp(value: Int): Int = (value * resources.displayMetrics.density).toInt()
}
