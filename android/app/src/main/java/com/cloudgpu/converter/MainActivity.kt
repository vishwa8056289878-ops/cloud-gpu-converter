package com.cloudgpu.converter

import android.Manifest
import android.annotation.SuppressLint
import android.app.AlertDialog
import android.app.DownloadManager
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.text.InputType
import android.view.Gravity
import android.view.ViewGroup
import android.view.WindowManager
import android.webkit.CookieManager
import android.webkit.URLUtil
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat

class MainActivity : AppCompatActivity() {

    private lateinit var webView: WebView
    private var filePathCallback: ValueCallback<Array<Uri>>? = null

    private val FILE_CHOOSER_REQ = 1001
    private val PERMISSION_REQ = 1002
    private val PREFS_NAME = "cuda_forge_prefs"
    private val KEY_SERVER_URL = "server_url"
    private val KEY_KEEP_AWAKE = "keep_awake"

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        requestMediaPermissions()

        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(Color.parseColor("#090d16"))
            layoutParams = ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT
            )
        }

        // Native top toolbar
        val topBar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(28, 22, 20, 22)
            setBackgroundColor(Color.parseColor("#0f172a"))
        }

        val titleView = TextView(this).apply {
            text = "CUDA Forge GPU"
            setTextColor(Color.parseColor("#38bdf8"))
            textSize = 18f
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
        }

        val reloadBtn = Button(this).apply {
            text = "Reload"
            setTextColor(Color.WHITE)
            setBackgroundColor(Color.parseColor("#1e293b"))
            textSize = 12f
            setOnClickListener { webView.reload() }
        }

        val settingsBtn = Button(this).apply {
            text = "Settings"
            setTextColor(Color.parseColor("#090d16"))
            setBackgroundColor(Color.parseColor("#38bdf8"))
            textSize = 12f
            val lp = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            )
            lp.marginStart = 14
            layoutParams = lp
            setOnClickListener { showSettingsDialog() }
        }

        topBar.addView(titleView)
        topBar.addView(reloadBtn)
        topBar.addView(settingsBtn)

        webView = WebView(this).apply {
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                0,
                1f
            )
            setBackgroundColor(Color.parseColor("#090d16"))
        }

        root.addView(topBar)
        root.addView(webView)
        setContentView(root)

        configureWebView()
        applyKeepAwake()

        val savedUrl = getSavedUrl()
        if (savedUrl.isBlank()) {
            showSettingsDialog(firstLaunch = true)
        } else {
            loadServerUrl(savedUrl)
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun configureWebView() {
        val ws = webView.settings
        ws.javaScriptEnabled = true
        ws.domStorageEnabled = true
        ws.allowFileAccess = true
        ws.allowContentAccess = true
        ws.mixedContentMode = WebSettings.MIXED_CONTENT_ALWAYS_ALLOW
        ws.cacheMode = WebSettings.LOAD_NO_CACHE

        webView.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView?, request: WebResourceRequest?): Boolean {
                return false
            }

            override fun onPageFinished(view: WebView?, url: String?) {
                super.onPageFinished(view, url)
                val base = getSavedUrl().trimEnd('/')
                if (base.isNotBlank()) {
                    view?.evaluateJavascript(
                        "try{localStorage.setItem('gpu_api_base', '${base.replace("'", "")}');}catch(e){}",
                        null
                    )
                }
            }
        }

        webView.webChromeClient = object : WebChromeClient() {
            override fun onShowFileChooser(
                webView: WebView?,
                filePathCallback: ValueCallback<Array<Uri>>?,
                fileChooserParams: FileChooserParams?
            ): Boolean {
                this@MainActivity.filePathCallback?.onReceiveValue(null)
                this@MainActivity.filePathCallback = filePathCallback

                val intent = Intent(Intent.ACTION_OPEN_DOCUMENT).apply {
                    addCategory(Intent.CATEGORY_OPENABLE)
                    type = "video/*"
                    addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_PERSISTABLE_URI_PERMISSION)
                }
                return try {
                    startActivityForResult(Intent.createChooser(intent, "Select Video"), FILE_CHOOSER_REQ)
                    true
                } catch (e: Exception) {
                    this@MainActivity.filePathCallback = null
                    Toast.makeText(this@MainActivity, "Cannot open file picker", Toast.LENGTH_SHORT).show()
                    false
                }
            }
        }

        webView.setDownloadListener { url, userAgent, contentDisposition, mimeType, _ ->
            try {
                val request = DownloadManager.Request(Uri.parse(url))
                val cookies = CookieManager.getInstance().getCookie(url)
                if (!cookies.isNullOrEmpty()) request.addRequestHeader("Cookie", cookies)
                request.addRequestHeader("User-Agent", userAgent)
                request.addRequestHeader("X-Pinggy-No-Screen", "1")

                val filename = URLUtil.guessFileName(url, contentDisposition, mimeType ?: "video/mp4")
                request.setTitle(filename)
                request.setDescription("Downloading GPU converted video")
                request.setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED)
                request.setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, filename)

                val dm = getSystemService(Context.DOWNLOAD_SERVICE) as DownloadManager
                dm.enqueue(request)
                Toast.makeText(this, "Downloading $filename to Downloads...", Toast.LENGTH_LONG).show()
            } catch (e: Exception) {
                Toast.makeText(this, "Download failed: ${e.message}", Toast.LENGTH_LONG).show()
            }
        }
    }

    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        if (requestCode == FILE_CHOOSER_REQ) {
            var results: Array<Uri>? = null
            if (resultCode == RESULT_OK && data != null) {
                val uri = data.data
                if (uri != null) {
                    try {
                        contentResolver.takePersistableUriPermission(
                            uri,
                            Intent.FLAG_GRANT_READ_URI_PERMISSION
                        )
                    } catch (_: Exception) {}
                    results = arrayOf(uri)
                }
            }
            filePathCallback?.onReceiveValue(results)
            filePathCallback = null
        }
    }

    private fun requestMediaPermissions() {
        val perms = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            arrayOf(Manifest.permission.READ_MEDIA_VIDEO)
        } else {
            arrayOf(Manifest.permission.READ_EXTERNAL_STORAGE)
        }
        val missing = perms.filter {
            ContextCompat.checkSelfPermission(this, it) != PackageManager.PERMISSION_GRANTED
        }
        if (missing.isNotEmpty()) {
            ActivityCompat.requestPermissions(this, missing.toTypedArray(), PERMISSION_REQ)
        }
    }

    private fun getSavedUrl(): String {
        return getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            .getString(KEY_SERVER_URL, "") ?: ""
    }

    private fun applyKeepAwake() {
        val keep = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            .getBoolean(KEY_KEEP_AWAKE, true)
        if (keep) {
            window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        } else {
            window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        }
    }

    private fun loadServerUrl(rawUrl: String) {
        var url = rawUrl.trim().trimEnd('/')
        if (!url.startsWith("http://") && !url.startsWith("https://")) {
            url = "http://$url"
        }
        webView.clearCache(true)
        val headers = mapOf("X-Pinggy-No-Screen" to "1")
        webView.loadUrl(url, headers)
    }

    private fun showSettingsDialog(firstLaunch: Boolean = false) {
        val layout = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(48, 32, 48, 16)
        }

        val hintLabel = TextView(this).apply {
            text = "Paste your Colab Bore or Pinggy URL:\nExample: http://bore.pub:12345"
            textSize = 13f
        }

        val urlInput = EditText(this).apply {
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            hint = "http://bore.pub:XXXXX"
            setText(getSavedUrl())
        }

        val awakeBox = CheckBox(this).apply {
            text = "Keep screen awake during upload/encode"
            isChecked = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
                .getBoolean(KEY_KEEP_AWAKE, true)
        }

        layout.addView(hintLabel)
        layout.addView(urlInput)
        layout.addView(awakeBox)

        AlertDialog.Builder(this)
            .setTitle(if (firstLaunch) "Connect to Colab GPU Server" else "Server Settings")
            .setView(layout)
            .setCancelable(!firstLaunch)
            .setPositiveButton("Save & Connect") { _, _ ->
                val entered = urlInput.text.toString().trim().trimEnd('/')
                if (entered.isNotBlank()) {
                    getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE).edit()
                        .putString(KEY_SERVER_URL, entered)
                        .putBoolean(KEY_KEEP_AWAKE, awakeBox.isChecked)
                        .apply()
                    applyKeepAwake()
                    loadServerUrl(entered)
                }
            }
            .apply {
                if (!firstLaunch) setNegativeButton("Cancel", null)
            }
            .show()
    }

    override fun onBackPressed() {
        if (webView.canGoBack()) {
            webView.goBack()
        } else {
            super.onBackPressed()
        }
    }
}
