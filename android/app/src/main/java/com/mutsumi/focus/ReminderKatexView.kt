package com.mutsumi.focus

import android.annotation.SuppressLint
import android.content.Context
import android.graphics.Color
import android.os.Handler
import android.os.Looper
import android.view.View
import android.webkit.JavascriptInterface
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayInputStream
import kotlin.math.roundToInt

/**
 * Offline, read-only KaTeX renderer for reminder quiz prompts, options and answer review.
 * Serves the rendered HTML document and bundled assets from a virtual local origin
 * (`https://katex.local/`) via `shouldInterceptRequest`, blocking all external traffic
 * while avoiding `data:` and `file://` WebView restrictions.
 */
internal class ReminderKatexView(
    context: Context,
    private val html: String,
    initialHeightPx: Int,
    private val onAnswer: ((Int) -> Unit)? = null,
    private val onHeightChanged: (() -> Unit)? = null,
) : FrameLayout(context) {
    private val mainHandler = Handler(Looper.getMainLooper())
    private val density = context.resources.displayMetrics.density
    private val appAssets = context.applicationContext.assets
    private var desiredHeightPx = initialHeightPx.coerceAtLeast(1)
    private var webView: WebView? = null
    private var destroyed = false

    init {
        val view = createWebView(context)
        webView = view
        addView(view, LayoutParams(LayoutParams.MATCH_PARENT, desiredHeightPx))
        view.loadUrl(INDEX_URL)
    }

    @SuppressLint("SetJavaScriptEnabled", "AddJavascriptInterface")
    private fun createWebView(context: Context): WebView = WebView(context).apply {
        setBackgroundColor(Color.TRANSPARENT)
        isVerticalScrollBarEnabled = false
        isHorizontalScrollBarEnabled = false
        overScrollMode = View.OVER_SCROLL_NEVER
        isLongClickable = false
        setOnLongClickListener { true }
        settings.apply {
            javaScriptEnabled = true
            // Requests for the virtual origin must reach shouldInterceptRequest;
            // every non-local URL is rejected there with 403 and never hits the network.
            blockNetworkLoads = false
            allowFileAccess = false
            allowContentAccess = false
            @Suppress("DEPRECATION")
            allowFileAccessFromFileURLs = false
            @Suppress("DEPRECATION")
            allowUniversalAccessFromFileURLs = false
            domStorageEnabled = false
            setSupportZoom(false)
            builtInZoomControls = false
            displayZoomControls = false
            cacheMode = WebSettings.LOAD_NO_CACHE
            textZoom = (context.resources.configuration.fontScale * 100f).roundToInt().coerceIn(85, 160)
        }
        addJavascriptInterface(Bridge(), "ReminderBridge")
        webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView?, request: WebResourceRequest?): Boolean = true

            override fun shouldInterceptRequest(view: WebView?, request: WebResourceRequest?): WebResourceResponse {
                val url = request?.url?.toString().orEmpty()
                return serveLocalRequest(url)
            }
        }
    }

    private fun serveLocalRequest(url: String): WebResourceResponse {
        val noCache = mapOf("Cache-Control" to "no-store")
        if (isIndexUrl(url)) {
            val bytes = html.toByteArray(Charsets.UTF_8)
            return WebResourceResponse("text/html", "UTF-8", 200, "OK", noCache, ByteArrayInputStream(bytes))
        }
        val assetPath = resolveAssetPath(url) ?: return forbiddenResponse()
        val mime = mimeTypeFor(assetPath) ?: return forbiddenResponse()
        val encoding = if (mime.startsWith("text/") || mime == "application/javascript") "UTF-8" else null
        return runCatching {
            val stream = appAssets.open("katex/$assetPath")
            WebResourceResponse(mime, encoding, 200, "OK", noCache, stream)
        }.getOrElse {
            WebResourceResponse("text/plain", "UTF-8", 404, "Not Found", noCache, ByteArrayInputStream(ByteArray(0)))
        }
    }

    private fun forbiddenResponse() = WebResourceResponse(
        "text/plain",
        "UTF-8",
        403,
        "Forbidden",
        mapOf("Cache-Control" to "no-store"),
        ByteArrayInputStream(ByteArray(0)),
    )

    override fun onMeasure(widthMeasureSpec: Int, heightMeasureSpec: Int) {
        val heightMode = MeasureSpec.getMode(heightMeasureSpec)
        val heightSize = MeasureSpec.getSize(heightMeasureSpec)
        val targetHeight = when (heightMode) {
            MeasureSpec.EXACTLY -> heightSize
            MeasureSpec.AT_MOST -> desiredHeightPx.coerceAtMost(heightSize)
            else -> desiredHeightPx
        }.coerceAtLeast(1)
        super.onMeasure(widthMeasureSpec, MeasureSpec.makeMeasureSpec(targetHeight, MeasureSpec.EXACTLY))
    }

    override fun onDetachedFromWindow() {
        dispose()
        super.onDetachedFromWindow()
    }

    fun dispose() {
        if (destroyed) return
        destroyed = true
        mainHandler.removeCallbacksAndMessages(null)
        webView?.let { view ->
            removeView(view)
            runCatching {
                view.removeJavascriptInterface("ReminderBridge")
                view.stopLoading()
                view.loadUrl("about:blank")
                view.destroy()
            }
        }
        webView = null
    }

    private inner class Bridge {
        @JavascriptInterface
        fun choose(index: Int) {
            mainHandler.post {
                if (!destroyed) onAnswer?.invoke(index)
            }
        }

        @JavascriptInterface
        fun resize(cssHeight: Double) {
            if (!cssHeight.isFinite() || cssHeight <= 0.0) return
            val nextPx = (cssHeight * density + 2f * density).roundToInt().coerceIn(1, (2400f * density).roundToInt())
            mainHandler.post {
                if (destroyed) return@post
                if (kotlin.math.abs(nextPx - desiredHeightPx) >= 2) {
                    desiredHeightPx = nextPx
                    webView?.layoutParams = LayoutParams(LayoutParams.MATCH_PARENT, desiredHeightPx)
                    requestLayout()
                    onHeightChanged?.invoke()
                }
            }
        }
    }

    companion object {
        const val BASE_URL = "https://katex.local/"
        const val INDEX_URL = "${BASE_URL}index.html"
        private val SAFE_ASSET_PATH = Regex("^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")

        internal fun isIndexUrl(url: String): Boolean {
            val clean = url.substringBefore('?').substringBefore('#')
            return clean == INDEX_URL || clean == BASE_URL
        }

        internal fun resolveAssetPath(url: String): String? {
            val clean = url.substringBefore('?').substringBefore('#')
            if (!clean.startsWith(BASE_URL)) return null
            val rel = clean.removePrefix(BASE_URL)
            if (rel.isEmpty() || rel.contains("..") || !SAFE_ASSET_PATH.matches(rel)) return null
            return rel
        }

        internal fun mimeTypeFor(assetPath: String): String? = when {
            assetPath.endsWith(".css") -> "text/css"
            assetPath.endsWith(".js") -> "application/javascript"
            assetPath.endsWith(".woff2") -> "font/woff2"
            else -> null
        }

        private fun hex(color: Int): String = String.format("#%06x", color and 0xFFFFFF)

        private fun safeScriptJson(json: String): String =
            json.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")

        fun buildQuizHtml(
            item: ReminderQuestion,
            compact: Boolean,
            wide: Boolean,
            ink: Int,
            muted: Int,
            accentInk: Int,
            tint: Int,
            border: Int,
        ): String {
            val payload = JSONObject().apply {
                put("mode", "quiz")
                put("compact", compact)
                put("wide", wide && item.body.length <= 180 && !item.body.contains("```") && item.options.all { it.length <= 42 && '\n' !in it })
                put("body", item.body)
                put("options", JSONArray(item.options))
            }
            return buildHtml(payload, compact, ink, muted, accentInk, tint, border)
        }

        fun buildReviewHtml(
            item: ReminderQuestion,
            compact: Boolean,
            ink: Int,
            muted: Int,
            accentInk: Int,
            tint: Int,
            border: Int,
        ): String {
            val payload = JSONObject().apply {
                put("mode", "review")
                put("compact", compact)
                put("answerLetter", ('A' + item.answer).toString())
                put("answerText", item.options[item.answer])
                put("body", item.body)
            }
            return buildHtml(payload, compact, ink, muted, accentInk, tint, border)
        }

        private fun buildHtml(
            payload: JSONObject,
            compact: Boolean,
            ink: Int,
            muted: Int,
            accentInk: Int,
            tint: Int,
            border: Int,
        ): String {
            val bodySize = if (compact) 13.5f else 15.5f
            val optSize = if (compact) 13f else 14f
            val json = safeScriptJson(payload.toString())
            return """
<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no">
<link rel="stylesheet" href="katex.min.css">
<style>
  :root {
    --ink: ${hex(ink)};
    --muted: ${hex(muted)};
    --accent-ink: ${hex(accentInk)};
    --tint: ${hex(tint)};
    --border: ${hex(border)};
  }
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html, body {
    margin: 0; padding: 0; background: transparent; color: var(--ink);
    font-family: serif; font-size: ${bodySize}px; line-height: 1.55;
    overflow-x: hidden; user-select: none; -webkit-user-select: none;
  }
  #root { padding: 2px 0 4px; }
  .layout-wide { display: grid; grid-template-columns: minmax(0, 1.25fr) minmax(0, 1fr); gap: 12px; align-items: start; }
  .prompt { margin-bottom: 8px; overflow-wrap: anywhere; }
  .layout-wide .prompt { margin-bottom: 0; }
  .prompt p, .opt-body p, .answer-body p { margin: 0 0 5px; }
  .prompt p:last-child, .opt-body p:last-child, .answer-body p:last-child { margin-bottom: 0; }
  pre.code-block {
    margin: 6px 0; padding: 7px 9px; border: 1px solid var(--border); border-radius: 7px;
    background: var(--tint); font-family: monospace; font-size: ${if (compact) 12 else 13}px;
    line-height: 1.45; overflow-x: auto; white-space: pre;
  }
  .options { display: flex; flex-direction: column; gap: 6px; }
  .opt {
    display: flex; align-items: center; gap: 8px; width: 100%; min-height: 44px;
    padding: 6px 10px; border: 1px solid var(--border); border-radius: 7px;
    background: var(--tint); color: var(--ink); font: inherit; font-size: ${optSize}px;
    text-align: left; cursor: pointer; transition: transform .08s ease, background-color .08s ease;
  }
  .opt:active { transform: scale(.985); filter: brightness(.95); }
  .opt-letter {
    flex: 0 0 18px; font-size: 11px; font-weight: 700; letter-spacing: .06em;
    color: var(--accent-ink);
  }
  .opt-body { flex: 1; min-width: 0; overflow-wrap: anywhere; }
  .review-answer {
    padding: 8px 10px; border: 1px solid var(--border); border-radius: 7px;
    background: var(--tint); margin-bottom: 10px;
  }
  .tag {
    font-size: 11px; font-weight: 700; letter-spacing: .09em; color: var(--accent-ink);
    margin-bottom: 4px;
  }
  .katex { font-size: 1.05em; }
  .katex-display {
    margin: 6px 0; padding: 6px 8px; border: 1px solid var(--border); border-radius: 7px;
    background: var(--tint); overflow-x: auto; overflow-y: hidden; max-width: 100%;
  }
</style>
</head>
<body>
<div id="root"></div>
<script src="katex.min.js"></script>
<script src="auto-render.min.js"></script>
<script>
(function() {
  var data = $json;
  var root = document.getElementById('root');

  function appendRichText(container, text) {
    var lines = String(text || '').split(/\r?\n/);
    var i = 0;
    var paragraphLines = [];
    function flushParagraph() {
      if (!paragraphLines.length) return;
      var p = document.createElement('p');
      for (var k = 0; k < paragraphLines.length; k++) {
        if (k > 0) p.appendChild(document.createElement('br'));
        p.appendChild(document.createTextNode(paragraphLines[k]));
      }
      container.appendChild(p);
      paragraphLines = [];
    }
    while (i < lines.length) {
      var trimmed = lines[i].trim();
      if (trimmed.indexOf('```') === 0) {
        flushParagraph();
        i++;
        var codeLines = [];
        while (i < lines.length && lines[i].trim().indexOf('```') !== 0) {
          codeLines.push(lines[i++]);
        }
        if (i < lines.length) i++;
        var pre = document.createElement('pre');
        pre.className = 'code-block';
        pre.textContent = codeLines.join('\n');
        container.appendChild(pre);
      } else if (trimmed === '$$') {
        flushParagraph();
        i++;
        var mathLines = [];
        while (i < lines.length && lines[i].trim() !== '$$') {
          mathLines.push(lines[i++]);
        }
        if (i < lines.length) i++;
        var div = document.createElement('div');
        div.textContent = '$$\n' + mathLines.join('\n') + '\n$$';
        container.appendChild(div);
      } else if (trimmed === '') {
        flushParagraph();
        i++;
      } else {
        paragraphLines.push(lines[i++]);
      }
    }
    flushParagraph();
  }

  if (data.mode === 'quiz') {
    var wrap = document.createElement('div');
    if (data.wide) wrap.className = 'layout-wide';
    var prompt = document.createElement('div');
    prompt.className = 'prompt';
    appendRichText(prompt, data.body);
    var opts = document.createElement('div');
    opts.className = 'options';
    (data.options || []).forEach(function(optText, idx) {
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'opt';
      var letter = document.createElement('span');
      letter.className = 'opt-letter';
      letter.textContent = String.fromCharCode(65 + idx);
      var body = document.createElement('span');
      body.className = 'opt-body';
      appendRichText(body, optText);
      btn.appendChild(letter);
      btn.appendChild(body);
      btn.addEventListener('click', function() {
        if (window.ReminderBridge && window.ReminderBridge.choose) {
          window.ReminderBridge.choose(idx);
        }
      });
      opts.appendChild(btn);
    });
    wrap.appendChild(prompt);
    wrap.appendChild(opts);
    root.appendChild(wrap);
  } else if (data.mode === 'review') {
    var box = document.createElement('div');
    box.className = 'review-answer';
    var tag = document.createElement('div');
    tag.className = 'tag';
    tag.textContent = '正确答案 · ' + (data.answerLetter || '');
    var ansBody = document.createElement('div');
    ansBody.className = 'answer-body';
    appendRichText(ansBody, data.answerText);
    box.appendChild(tag);
    box.appendChild(ansBody);
    root.appendChild(box);
    var qTag = document.createElement('div');
    qTag.className = 'tag';
    qTag.textContent = '本题';
    root.appendChild(qTag);
    var qBody = document.createElement('div');
    qBody.className = 'prompt';
    appendRichText(qBody, data.body);
    root.appendChild(qBody);
  }

  if (typeof window.renderMathInElement === 'function') {
    try {
      window.renderMathInElement(root, {
        delimiters: [
          { left: '$$', right: '$$', display: true },
          { left: '\\[', right: '\\]', display: true },
          { left: '$', right: '$', display: false },
          { left: '\\(', right: '\\)', display: false }
        ],
        throwOnError: false,
        strict: 'ignore',
        trust: false
      });
    } catch (e) {}
  }

  function reportHeight() {
    var h = Math.ceil(root.getBoundingClientRect().height);
    if (h > 0 && window.ReminderBridge && window.ReminderBridge.resize) {
      window.ReminderBridge.resize(h);
    }
  }
  reportHeight();
  requestAnimationFrame(reportHeight);
  if (document.fonts && document.fonts.ready) {
    document.fonts.ready.then(reportHeight);
  }
  if (typeof ResizeObserver === 'function') {
    new ResizeObserver(reportHeight).observe(root);
  }
})();
</script>
</body>
</html>
            """.trimIndent()
        }
    }
}
