package com.cloudgpu.converter

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
import android.app.DownloadManager
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.view.Gravity
import android.view.WindowManager
import android.webkit.*
import android.widget.*
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat

class MainActivity : AppCompatActivity() {

    private lateinit var webView: WebView
    private var filePathCallback: ValueCallback<Array<Uri>>? = null
    private val prefs by lazy { getSharedPreferences("cuda_forge_prefs", Context.MODE_PRIVATE) }

    private val permLauncher = registerForActivityResult(
        ActivityResultContracts.RequestMultiplePermissions()
    ) { }

    private val filePickerLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) { result ->
        var uris: Array<Uri>? = null
        if (result.resultCode == Activity.RESULT_OK && result.data != null) {
            val data = result.data!!
            val singleUri = data.data
            if (singleUri != null) {
                try {
                    contentResolver.takePersistableUriPermission(
                        singleUri,
                        Intent.FLAG_GRANT_READ_URI_PERMISSION
                    )
                } catch (_: Exception) { }
                uris = arrayOf(singleUri)
            } else if (data.clipData != null && data.clipData!!.itemCount > 0) {
                val itemUri = data.clipData!!.getItemAt(0).uri
                uris = arrayOf(itemUri)
            } else {
                uris = WebChromeClient.FileChooserParams.parseResult(result.resultCode, data)
            }
        }
        filePathCallback?.onReceiveValue(uris)
        filePathCallback = null
    }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        requestMediaPermissions()
        window.statusBarColor = Color.parseColor("#0B0F19")
        if (prefs.getBoolean("keep_awake", true)) {
            window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        }

        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(Color.parseColor("#090D16"))
        }

        val topBar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            setBackgroundColor(Color.parseColor("#0F172A"))
            setPadding(36, 24, 24, 24)
            gravity = Gravity.CENTER_VERTICAL
        }

        val title = TextView(this).apply {
            text = "⚡ CUDA Forge"
            textSize = 18f
            setTextColor(Color.parseColor("#34D399"))
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
        }

        val refreshBtn = Button(this).apply {
            text = "↻"
            setTextColor(Color.WHITE)
            setBackgroundColor(Color.TRANSPARENT)
            setOnClickListener { webView.reload() }
        }

        val settingsBtn = Button(this).apply {
            text = "⚙ Settings"
            setTextColor(Color.parseColor("#38BDF8"))
            setBackgroundColor(Color.TRANSPARENT)
            setOnClickListener { showSettingsDialog() }
        }

        topBar.addView(title)
        topBar.addView(refreshBtn)
        topBar.addView(settingsBtn)

        webView = WebView(this).apply {
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f
            )
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            settings.allowFileAccess = true
            settings.allowContentAccess = true
            settings.mixedContentMode = WebSettings.MIXED_CONTENT_ALWAYS_ALLOW
            webViewClient = WebViewClient()

            webChromeClient = object : WebChromeClient() {
                override fun onShowFileChooser(
                    view: WebView?,
                    callback: ValueCallback<Array<Uri>>,
                    params: FileChooserParams
                ): Boolean {
                    filePathCallback?.onReceiveValue(null)
                    filePathCallback = callback

                    val intent = Intent(Intent.ACTION_OPEN_DOCUMENT).apply {
                        addCategory(Intent.CATEGORY_OPENABLE)
                        type = "*/*"
                        putExtra(
                            Intent.EXTRA_MIME_TYPES,
                            arrayOf("video/*", "application/x-matroska", "application/octet-stream")
                        )
                        addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                        addFlags(Intent.FLAG_GRANT_PERSISTABLE_URI_PERMISSION)
                    }
                    return try {
                        filePickerLauncher.launch(intent)
                        true
                    } catch (e: Exception) {
                        try {
                            filePickerLauncher.launch(params.createIntent())
                            true
                        } catch (_: Exception) {
                            filePathCallback = null
                            false
                        }
                    }
                }
            }

            setDownloadListener { url, userAgent, contentDisposition, mimeType, _ ->
                val request = DownloadManager.Request(Uri.parse(url)).apply {
                    setMimeType(mimeType)
                    addRequestHeader("User-Agent", userAgent)
                    addRequestHeader("X-Pinggy-No-Screen", "1")
                    val filename = URLUtil.guessFileName(url, contentDisposition, mimeType)
                    setTitle(filename)
                    setDescription("Downloading GPU converted video...")
                    setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED)
                    setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, filename)
                }
                val dm = getSystemService(Context.DOWNLOAD_SERVICE) as DownloadManager
                dm.enqueue(request)
                Toast.makeText(this@MainActivity, "Saving to Downloads...", Toast.LENGTH_LONG).show()
            }
        }

        root.addView(topBar)
        root.addView(webView)
        setContentView(root)

        val savedUrl = prefs.getString("server_url", "") ?: ""
        if (savedUrl.isEmpty()) {
            showWelcomeOrLoad()
        } else {
            webView.loadUrl(savedUrl)
        }
    }

    private fun requestMediaPermissions() {
        val needed = mutableListOf<String>()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.READ_MEDIA_VIDEO) != PackageManager.PERMISSION_GRANTED) {
                needed.add(Manifest.permission.READ_MEDIA_VIDEO)
            }
        } else {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.READ_EXTERNAL_STORAGE) != PackageManager.PERMISSION_GRANTED) {
                needed.add(Manifest.permission.READ_EXTERNAL_STORAGE)
            }
        }
        if (needed.isNotEmpty()) {
            permLauncher.launch(needed.toTypedArray())
        }
    }

    private fun showWelcomeOrLoad() {
        val html = """
            <html><body style="background:#090d16;color:#e2e8f0;font-family:sans-serif;padding:28px;text-align:center;">
            <h2 style="color:#34d399;">Welcome to CUDA Forge</h2>
            <p style="color:#94a3b8;font-size:14px;">Start Google Colab, copy your <b>bore.pub / pinggy / trycloudflare</b> link, and tap <b>⚙ Settings</b> at the top right to connect.</p>
            </body></html>
        """.trimIndent()
        webView.loadDataWithBaseURL(null, html, "text/html", "utf-8", null)
    }

    private fun showSettingsDialog() {
        val container = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(48, 32, 48, 16)
        }

        val urlInput = EditText(this).apply {
            hint = "http://bore.pub:12345 or https://..."
            setText(prefs.getString("server_url", ""))
        }

        val keepAwakeSwitch = Switch(this).apply {
            text = "Keep Screen Awake While Encoding"
            isChecked = prefs.getBoolean("keep_awake", true)
        }

        container.addView(TextView(this).apply { text = "Cloud GPU Server URL:" })
        container.addView(urlInput)
        container.addView(keepAwakeSwitch)

        AlertDialog.Builder(this)
            .setTitle("App Settings")
            .setView(container)
            .setPositiveButton("Save & Connect") { _, _ ->
                val url = urlInput.text.toString().trim().trimEnd('/')
                prefs.edit()
                    .putString("server_url", url)
                    .putBoolean("keep_awake", keepAwakeSwitch.isChecked)
                    .apply()
                if (keepAwakeSwitch.isChecked) {
                    window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
                } else {
                    window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
                }
                if (url.isNotEmpty()) {
                    webView.clearCache(true)
                    webView.loadUrl(url)
                } else {
                    showWelcomeOrLoad()
                }
            }
            .setNegativeButton("Cancel", null)
            .show()
    }
}
