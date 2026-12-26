package com.prxvoidborn.mypcremote.agy;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.app.AlertDialog;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.ActivityInfo;
import android.graphics.Color;
import android.graphics.drawable.GradientDrawable;
import android.net.Uri;
import android.net.http.SslError;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.util.Base64;
import android.util.TypedValue;
import android.view.Display;
import android.view.Gravity;
import android.view.OrientationEventListener;
import android.view.View;
import android.view.WindowManager;
import android.webkit.CookieManager;
import android.webkit.JavascriptInterface;
import android.webkit.SslErrorHandler;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.TextView;

import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.URL;
import java.nio.charset.StandardCharsets;

import javax.net.ssl.HttpsURLConnection;

/**
 * MyPC Remote AGY — Native Android Controller
 * - Scans PC QR code via dedicated ScanActivity (ZXing, 100% offline)
 * - Auto-pairs over TLS-pinned HTTPS using the QR SHA-256 fingerprint & 6-char code
 * - Pins WebView SSL errors strictly to the scanned fingerprint (blocks mismatches!)
 * - Requests highest supported display refresh rate
 * - Never sets FLAG_SECURE (screenshots and scrcpy mirroring remain allowed)
 * - Native multi-file document picker & JS bridge for re-scanning anytime
 *
 * Developed by PRxVoidBorn.
 */
public class MainActivity extends Activity {
    private static final String PREFS = "mypc_agy_prefs";
    private static final int REQ_SCAN_QR = 1001;
    private static final int REQ_FILE_PICK = 1002;
    private static final int REQ_SAVE_DOC = 1003;

    private FrameLayout root;
    private LinearLayout launcherView;
    private TextView launcherStatus;
    private Button reconnectBtn;
    private WebView webView;
    private ValueCallback<Uri[]> fileCallback;
    private SharedPreferences prefs;

    // Sensor-wise orientation engine (works even when Android auto-rotate is OFF)
    private OrientationEventListener orientationListener;
    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private volatile boolean inFullscreen = false;
    private volatile boolean followSensorFullscreen = true;
    private volatile boolean syncPcRotation = true;
    private int pendingSensorAngle = -1;
    private int lastCommittedSensorAngle = -1;
    private int lastKnownTargetAngle = 0;
    private Runnable sensorCommitTask;
    private OutputStream activeSaveStream;
    private View customFullscreenView;
    private WebChromeClient.CustomViewCallback customViewCallback;

    @SuppressLint("SetJavaScriptEnabled")
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        prefs = getSharedPreferences(PREFS, MODE_PRIVATE);

        // Request highest supported refresh rate for smooth UI & stream.
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            Display display = getDisplay();
            if (display != null) {
                WindowManager.LayoutParams lp = getWindow().getAttributes();
                float maxHz = 60f;
                int bestModeId = display.getMode().getModeId();
                for (Display.Mode m : display.getSupportedModes()) {
                    if (m.getRefreshRate() > maxHz) {
                        maxHz = m.getRefreshRate();
                        bestModeId = m.getModeId();
                    }
                }
                lp.preferredDisplayModeId = bestModeId;
                getWindow().setAttributes(lp);
            }
        }

        root = new FrameLayout(this);
        root.setBackgroundColor(Color.BLACK);

        // Build WebView
        webView = new WebView(this);
        webView.setBackgroundColor(Color.BLACK);
        webView.setVisibility(View.GONE);
        WebSettings ws = webView.getSettings();
        ws.setJavaScriptEnabled(true);
        ws.setDomStorageEnabled(true);
        ws.setDatabaseEnabled(true);
        ws.setMediaPlaybackRequiresUserGesture(false);
        ws.setCacheMode(WebSettings.LOAD_DEFAULT);

        CookieManager.getInstance().setAcceptCookie(true);
        CookieManager.getInstance().setAcceptThirdPartyCookies(webView, false);

        webView.addJavascriptInterface(new NativeBridge(), "MyPCNative");
        webView.setWebViewClient(new PinnedWebViewClient());
        webView.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> cb, FileChooserParams params) {
                fileCallback = cb;
                try {
                    Intent intent = params.createIntent();
                    intent.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true);
                    startActivityForResult(intent, REQ_FILE_PICK);
                    return true;
                } catch (Exception e) {
                    fileCallback = null;
                    return false;
                }
            }

            @Override
            public void onShowCustomView(View view, CustomViewCallback callback) {
                if (customFullscreenView != null) {
                    callback.onCustomViewHidden();
                    return;
                }
                customFullscreenView = view;
                customViewCallback = callback;
                root.addView(view, new FrameLayout.LayoutParams(
                        FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT));
                webView.setVisibility(View.GONE);
                setImmersiveBars(true);
            }

            @Override
            public void onHideCustomView() {
                if (customFullscreenView == null) return;
                root.removeView(customFullscreenView);
                customFullscreenView = null;
                if (customViewCallback != null) {
                    customViewCallback.onCustomViewHidden();
                    customViewCallback = null;
                }
                webView.setVisibility(View.VISIBLE);
                setImmersiveBars(false);
            }
        });
        root.addView(webView, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT));

        // Build AMOLED + Green Launcher / Reconnect overlay
        launcherView = buildLauncherUi();
        root.addView(launcherView, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT));

        setContentView(root);
        initOrientationSensor();

        String savedOrigin = prefs.getString("origin", null);
        String savedPin = prefs.getString("tls_pin", null);
        String savedToken = prefs.getString("device_token", null);
        if (savedOrigin != null && savedPin != null && savedPin.length() == 64 && savedToken != null) {
            injectSessionCookie(savedOrigin, savedToken);
            openController(savedOrigin);
        } else {
            showLauncher("Ready to pair with your Windows PC.");
        }
    }

    private LinearLayout buildLauncherUi() {
        LinearLayout col = new LinearLayout(this);
        col.setOrientation(LinearLayout.VERTICAL);
        col.setGravity(Gravity.CENTER);
        col.setPadding(dp(28), dp(28), dp(28), dp(28));
        col.setBackgroundColor(Color.BLACK);

        TextView brand = new TextView(this);
        brand.setText("VoidLink");
        brand.setTextColor(Color.parseColor("#f4f7f5"));
        brand.setTextSize(TypedValue.COMPLEX_UNIT_SP, 28);
        brand.setGravity(Gravity.CENTER);
        col.addView(brand);

        TextView sub = new TextView(this);
        sub.setText("v0.4");
        sub.setTextColor(Color.parseColor("#22c55e"));
        sub.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        sub.setGravity(Gravity.CENTER);
        sub.setPadding(0, dp(4), 0, dp(22));
        col.addView(sub);

        launcherStatus = new TextView(this);
        launcherStatus.setText("Scan the QR code in the Windows app to pair.");
        launcherStatus.setTextColor(Color.parseColor("#b2bfb8"));
        launcherStatus.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        launcherStatus.setGravity(Gravity.CENTER);
        launcherStatus.setPadding(0, 0, 0, dp(26));
        col.addView(launcherStatus);

        Button scanBtn = makeButton("Scan PC QR Code", "#22c55e", "#052e16", "#22c55e");
        scanBtn.setOnClickListener(v -> openScanner());
        col.addView(scanBtn, buttonParams());

        reconnectBtn = makeButton("Reconnect Last PC", "#0a0c0e", "#f4f7f5", "#1f262b");
        reconnectBtn.setOnClickListener(v -> {
            String origin = prefs.getString("origin", null);
            String token = prefs.getString("device_token", null);
            if (origin != null && token != null) {
                injectSessionCookie(origin, token);
                openController(origin);
            }
        });
        col.addView(reconnectBtn, buttonParams());

        Button manualBtn = makeButton("Manual Address", "#0a0c0e", "#b2bfb8", "#1f262b");
        manualBtn.setOnClickListener(v -> showManualDialog());
        col.addView(manualBtn, buttonParams());

        return col;
    }

    private Button makeButton(String label, String bgHex, String fgHex, String strokeHex) {
        Button b = new Button(this);
        b.setText(label);
        b.setAllCaps(false);
        b.setTextColor(Color.parseColor(fgHex));
        b.setTextSize(TypedValue.COMPLEX_UNIT_SP, 15);
        GradientDrawable gd = new GradientDrawable();
        gd.setColor(Color.parseColor(bgHex));
        gd.setStroke(dp(1), Color.parseColor(strokeHex));
        gd.setCornerRadius(dp(6));
        b.setBackground(gd);
        return b;
    }

    private LinearLayout.LayoutParams buttonParams() {
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, dp(50));
        lp.bottomMargin = dp(12);
        return lp;
    }

    private int dp(int v) {
        return Math.round(TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, v, getResources().getDisplayMetrics()));
    }

    private void showLauncher(String message) {
        webView.setVisibility(View.GONE);
        launcherView.setVisibility(View.VISIBLE);
        launcherStatus.setText(message);
        boolean hasSaved = prefs.getString("origin", null) != null && prefs.getString("device_token", null) != null;
        reconnectBtn.setVisibility(hasSaved ? View.VISIBLE : View.GONE);
    }

    private void openController(String origin) {
        // Keep the AMOLED launcher/status visible until the page actually finishes loading — never show a blank screen!
        showLauncher("Connecting to " + origin + "…\nMake sure Start is clicked on Windows.");
        webView.loadUrl(origin);
    }

    private void openScanner() {
        startActivityForResult(new Intent(this, ScanActivity.class), REQ_SCAN_QR);
    }

    private void showManualDialog() {
        LinearLayout form = new LinearLayout(this);
        form.setOrientation(LinearLayout.VERTICAL);
        form.setPadding(dp(18), dp(10), dp(18), dp(4));

        final EditText urlIn = new EditText(this);
        urlIn.setHint("https://192.168.1.10:8444");
        urlIn.setText(prefs.getString("origin", "https://192.168.1.10:8444"));
        final EditText codeIn = new EditText(this);
        codeIn.setHint("6-char pairing code from PC");
        final EditText pinIn = new EditText(this);
        pinIn.setHint("TLS pin (optional — you'll confirm it next)");

        form.addView(urlIn);
        form.addView(codeIn);
        form.addView(pinIn);

        new AlertDialog.Builder(this)
                .setTitle("Manual Pairing")
                .setView(form)
                .setPositiveButton("Pair", (d, w) -> {
                    String origin = urlIn.getText().toString().trim().replaceAll("/+$", "");
                    String code = codeIn.getText().toString().trim().toUpperCase();
                    String pin = TlsPin.normalize(pinIn.getText().toString());
                    if (!origin.startsWith("https://") || code.isEmpty()) {
                        showLauncher("Enter the PC's https:// address and the 6-character code.");
                        return;
                    }
                    if (pin.length() == 64) {
                        prefs.edit().putString("tls_pin", pin).apply();
                        pairWithServer(origin, code, pin);
                    } else {
                        confirmAndPairManual(origin, code);
                    }
                })
                .setNegativeButton("Cancel", null)
                .show();
    }

    private void confirmAndPairManual(final String origin, final String code) {
        showLauncher("Checking PC certificate at " + origin + "…");
        new Thread(() -> {
            try {
                final String fpHex = TlsPin.fetchServerFingerprint(origin);
                final String displayFp = TlsPin.formatShort(fpHex);
                runOnUiThread(() -> new AlertDialog.Builder(MainActivity.this)
                        .setTitle("Verify PC Fingerprint")
                        .setMessage("Confirm this matches 'TLS SHA-256' on your Windows VoidLink window:\n\n" + displayFp)
                        .setPositiveButton("Trust & Pair", (d, w) -> {
                            prefs.edit().putString("tls_pin", fpHex).apply();
                            pairWithServer(origin, code, fpHex);
                        })
                        .setNegativeButton("Cancel", (d, w) -> showLauncher("Pairing cancelled."))
                        .show());
            } catch (Exception e) {
                final String msg = e.getMessage() != null ? e.getMessage() : e.getClass().getSimpleName();
                runOnUiThread(() -> showLauncher("Cannot reach " + origin + ": " + msg + "\nCheck same Wi-Fi & Windows Firewall for port 8444."));
            }
        }).start();
    }

    private void injectSessionCookie(String origin, String token) {
        CookieManager cm = CookieManager.getInstance();
        cm.setCookie(origin, "mypc_agy_device=" + token + "; Path=/; Secure; HttpOnly; SameSite=Strict");
        cm.flush();
    }

    private void pairWithServer(final String origin, final String code, final String pin) {
        showLauncher("Pairing securely with " + origin + "…");
        new Thread(() -> {
            HttpsURLConnection conn = null;
            try {
                URL url = new URL(origin + "/v2/pair");
                conn = (HttpsURLConnection) url.openConnection();
                TlsPin.applyToConnection(conn, pin);
                conn.setRequestMethod("POST");
                conn.setConnectTimeout(6000);
                conn.setReadTimeout(6000);
                conn.setDoOutput(true);
                conn.setRequestProperty("Origin", origin);
                conn.setRequestProperty("Content-Type", "application/json");

                JSONObject payload = new JSONObject();
                payload.put("code", code);
                payload.put("device_name", Build.MODEL != null ? Build.MODEL : "Android Phone");
                byte[] body = payload.toString().getBytes(StandardCharsets.UTF_8);
                try (OutputStream os = conn.getOutputStream()) {
                    os.write(body);
                }

                int status = conn.getResponseCode();
                BufferedReader br = new BufferedReader(new InputStreamReader(
                        status >= 400 ? conn.getErrorStream() : conn.getInputStream(), StandardCharsets.UTF_8));
                StringBuilder sb = new StringBuilder();
                String line;
                while ((line = br.readLine()) != null) sb.append(line);
                br.close();

                if (status != 200) {
                    String niceErr = sb.toString();
                    try {
                        JSONObject ej = new JSONObject(niceErr);
                        if (ej.has("error")) niceErr = ej.getString("error");
                    } catch (Exception ignored) {}
                    final String err = niceErr;
                    runOnUiThread(() -> showLauncher(err));
                    return;
                }

                JSONObject res = new JSONObject(sb.toString());
                final String token = res.getString("token");
                prefs.edit()
                        .putString("origin", origin)
                        .putString("tls_pin", TlsPin.normalize(pin))
                        .putString("device_token", token)
                        .apply();
                runOnUiThread(() -> {
                    injectSessionCookie(origin, token);
                    openController(origin);
                });
            } catch (Exception e) {
                final String msg = e.getMessage() != null ? e.getMessage() : e.getClass().getSimpleName();
                runOnUiThread(() -> showLauncher("Connection failed: " + msg + "\nCheck Wi-Fi & PC firewall for port 8444."));
            } finally {
                if (conn != null) conn.disconnect();
            }
        }).start();
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode == REQ_FILE_PICK && fileCallback != null) {
            Uri[] result = WebChromeClient.FileChooserParams.parseResult(resultCode, data);
            fileCallback.onReceiveValue(result);
            fileCallback = null;
            return;
        }
        if (requestCode == REQ_SAVE_DOC) {
            if (resultCode == RESULT_OK && data != null && data.getData() != null) {
                try {
                    if (activeSaveStream != null) activeSaveStream.close();
                    activeSaveStream = getContentResolver().openOutputStream(data.getData(), "w");
                    emitJs("window.__mypcNativeSaveReady && window.__mypcNativeSaveReady(true);");
                } catch (Exception e) {
                    emitJs("window.__mypcNativeSaveReady && window.__mypcNativeSaveReady(false);");
                }
            } else {
                emitJs("window.__mypcNativeSaveReady && window.__mypcNativeSaveReady(false);");
            }
            return;
        }
        if (requestCode == REQ_SCAN_QR && resultCode == RESULT_OK && data != null) {
            String origin = data.getStringExtra("origin");
            String code = data.getStringExtra("code");
            String pin = data.getStringExtra("pin");
            if (origin != null && code != null && pin != null) {
                // Save pin temporarily so WebViewClient matches only this PC immediately after pair.
                prefs.edit().putString("tls_pin", TlsPin.normalize(pin)).apply();
                pairWithServer(origin.replaceAll("/+$", ""), code, pin);
            }
        }
    }

    @SuppressWarnings("deprecation")
    private void setImmersiveBars(boolean hide) {
        View decor = getWindow().getDecorView();
        if (hide) {
            getWindow().addFlags(WindowManager.LayoutParams.FLAG_FULLSCREEN);
            decor.setSystemUiVisibility(
                    View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
                            | View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                            | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
                            | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
                            | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                            | View.SYSTEM_UI_FLAG_FULLSCREEN);
        } else {
            getWindow().clearFlags(WindowManager.LayoutParams.FLAG_FULLSCREEN);
            decor.setSystemUiVisibility(View.SYSTEM_UI_FLAG_VISIBLE);
        }
    }

    @Override
    public void onBackPressed() {
        if (customFullscreenView != null) {
            if (customViewCallback != null) customViewCallback.onCustomViewHidden();
            return;
        }
        if (webView.getVisibility() == View.VISIBLE && webView.canGoBack()) {
            webView.goBack();
        } else if (webView.getVisibility() == View.VISIBLE) {
            showLauncher("Disconnected from view. Tap Reconnect or scan a new QR.");
        } else {
            super.onBackPressed();
        }
    }

    private class PinnedWebViewClient extends WebViewClient {
        private boolean mainFrameFailed = false;

        @Override
        public void onPageStarted(WebView view, String url, android.graphics.Bitmap favicon) {
            mainFrameFailed = false;
        }

        @Override
        public void onPageFinished(WebView view, String url) {
            if (!mainFrameFailed && url != null && url.startsWith("https://")) {
                launcherView.setVisibility(View.GONE);
                webView.setVisibility(View.VISIBLE);
            }
        }

        @Override
        public void onReceivedSslError(WebView view, SslErrorHandler handler, SslError error) {
            String pinned = prefs.getString("tls_pin", "");
            if (TlsPin.matchesSslCertificate(error.getCertificate(), pinned)) {
                handler.proceed();
            } else {
                mainFrameFailed = true;
                handler.cancel();
                runOnUiThread(() -> showLauncher("TLS certificate mismatch! Verify PC identity and scan a fresh QR."));
            }
        }

        @Override
        public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
            if (request != null && request.isForMainFrame()) {
                mainFrameFailed = true;
                final String desc = error != null && error.getDescription() != null
                        ? error.getDescription().toString() : "Network error";
                runOnUiThread(() -> showLauncher("Cannot reach PC (" + desc + ").\nClick Start on Windows, then tap Reconnect."));
            }
        }
    }

    private void initOrientationSensor() {
        orientationListener = new OrientationEventListener(this) {
            @Override
            public void onOrientationChanged(int deg) {
                if (deg == ORIENTATION_UNKNOWN) return;
                // Portrait-natural quarter turns mapped to Windows DMDO orientations (works with system auto-rotate OFF):
                // q=0 upright portrait -> PC 1 (90° portrait)
                // q=1 tilted right     -> PC 2 (180° landscape flipped)
                // q=2 upside-down      -> PC 3 (270° portrait flipped)
                // q=3 tilted left      -> PC 0 (0° normal landscape)
                int q;
                if (deg >= 325 || deg <= 35) q = 0;
                else if (deg >= 55 && deg <= 125) q = 1;
                else if (deg >= 145 && deg <= 215) q = 2;
                else if (deg >= 235 && deg <= 305) q = 3;
                else return;

                final int targetAngle = new int[]{1, 2, 3, 0}[q];
                lastKnownTargetAngle = targetAngle;
                if (!syncPcRotation || !inFullscreen) return;
                if (targetAngle == pendingSensorAngle) return;
                pendingSensorAngle = targetAngle;
                if (sensorCommitTask != null) mainHandler.removeCallbacks(sensorCommitTask);
                sensorCommitTask = () -> {
                    if (targetAngle == lastCommittedSensorAngle || !syncPcRotation || !inFullscreen) return;
                    lastCommittedSensorAngle = targetAngle;
                    emitJs("window.__mypcOnSensorAngle && window.__mypcOnSensorAngle(" + targetAngle + ");");
                };
                // 450ms settle debounce prevents accidental flips when shifting grip
                mainHandler.postDelayed(sensorCommitTask, 450);
            }
        };
    }

    private void updateSensorListening() {
        if (orientationListener == null) return;
        // Listen whenever in fullscreen OR PC rotation sync is enabled (even if system auto-rotate is OFF)
        if ((inFullscreen || syncPcRotation) && orientationListener.canDetectOrientation()) {
            orientationListener.enable();
        } else {
            orientationListener.disable();
        }
    }

    private void emitJs(final String js) {
        runOnUiThread(() -> {
            if (webView != null) {
                webView.evaluateJavascript(js, null);
            }
        });
    }

    @Override
    protected void onResume() {
        super.onResume();
        updateSensorListening();
    }

    @Override
    protected void onPause() {
        if (orientationListener != null) orientationListener.disable();
        super.onPause();
    }

    @Override
    protected void onDestroy() {
        if (orientationListener != null) orientationListener.disable();
        if (activeSaveStream != null) {
            try { activeSaveStream.close(); } catch (Exception ignored) {}
            activeSaveStream = null;
        }
        super.onDestroy();
    }

    public class NativeBridge {
        @JavascriptInterface
        public void openQrScanner() {
            runOnUiThread(MainActivity.this::openScanner);
        }

        @JavascriptInterface
        public String getPinnedFingerprint() {
            return prefs.getString("tls_pin", "");
        }

        @JavascriptInterface
        public void setFullscreenState(final boolean active, final boolean followSensor, final boolean syncPc) {
            runOnUiThread(() -> {
                inFullscreen = active;
                followSensorFullscreen = followSensor;
                syncPcRotation = syncPc;
                pendingSensorAngle = -1;
                lastCommittedSensorAngle = -1;
                setImmersiveBars(active);
                // Hardware-smoothed native orientation control (works even with system auto-rotate OFF)
                setRequestedOrientation(!active
                        ? ActivityInfo.SCREEN_ORIENTATION_PORTRAIT
                        : (followSensor
                                ? ActivityInfo.SCREEN_ORIENTATION_FULL_SENSOR
                                : ActivityInfo.SCREEN_ORIENTATION_LOCKED));
                updateSensorListening();
                if (active && syncPc) {
                    // Immediately sync PC to the phone's current physical orientation upon entering fullscreen
                    final int initialAngle = lastKnownTargetAngle;
                    mainHandler.postDelayed(() -> {
                        if (inFullscreen && syncPcRotation) {
                            lastCommittedSensorAngle = initialAngle;
                            emitJs("window.__mypcOnSensorAngle && window.__mypcOnSensorAngle(" + initialAngle + ");");
                        }
                    }, 220);
                }
            });
        }

        @JavascriptInterface
        public void setPcRotationSync(final boolean enabled) {
            runOnUiThread(() -> {
                syncPcRotation = enabled;
                pendingSensorAngle = -1;
                lastCommittedSensorAngle = -1;
                updateSensorListening();
            });
        }

        @JavascriptInterface
        public void beginNativeSave(final String filename, final String mime) {
            runOnUiThread(() -> {
                Intent intent = new Intent(Intent.ACTION_CREATE_DOCUMENT);
                intent.addCategory(Intent.CATEGORY_OPENABLE);
                intent.setType((mime != null && !mime.isEmpty()) ? mime : "application/octet-stream");
                intent.putExtra(Intent.EXTRA_TITLE, filename != null ? filename : "download.bin");
                startActivityForResult(intent, REQ_SAVE_DOC);
            });
        }

        @JavascriptInterface
        public boolean writeNativeSaveChunk(final String base64Chunk) {
            if (activeSaveStream == null || base64Chunk == null) return false;
            try {
                byte[] bytes = Base64.decode(base64Chunk, Base64.DEFAULT);
                activeSaveStream.write(bytes);
                return true;
            } catch (Exception e) {
                return false;
            }
        }

        @JavascriptInterface
        public void finishNativeSave() {
            if (activeSaveStream != null) {
                try {
                    activeSaveStream.flush();
                    activeSaveStream.close();
                } catch (Exception ignored) {}
                activeSaveStream = null;
            }
        }
    }
}
