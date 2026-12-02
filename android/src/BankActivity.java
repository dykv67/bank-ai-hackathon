package by.vadarod.demobank;

import android.app.Activity;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.res.AssetManager;
import android.graphics.Color;
import android.net.Uri;
import android.net.http.SslError;
import android.os.Bundle;
import android.os.Build;
import android.graphics.Bitmap;
import android.speech.RecognitionListener;
import android.speech.RecognizerIntent;
import android.speech.SpeechRecognizer;
import android.speech.tts.TextToSpeech;
import android.speech.tts.Voice;
import android.text.InputType;
import android.view.Gravity;
import android.view.View;
import android.webkit.CookieManager;
import android.webkit.JavascriptInterface;
import android.webkit.SslErrorHandler;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.TextView;
import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.net.URI;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.Set;
import java.util.Map;
import org.json.JSONObject;

public final class BankActivity extends Activity {
    private static final String DEFAULT_ORIGIN = "http://10.0.2.2:3000";
    private static final String SHELL = "/mobile/";
    private static final String SETTINGS = "/mobile/settings";
    private static final int MIC_REQUEST = 41;
    private static final String CSP = "default-src 'self'; connect-src 'self'; object-src 'none'; "
            + "base-uri 'none'; frame-ancestors 'none'; frame-src 'none'; child-src 'none'; form-action 'self'";
    private AssetManager assets;
    private WebView web;
    private LinearLayout root;
    private View settingsView;
    private volatile String origin;
    private boolean clearHistory;
    private SpeechRecognizer speech;
    private TextToSpeech tts;
    private volatile boolean ttsReady;
    private boolean foreground;
    private boolean permissionInFlight;
    private String activeMic;
    private Voice localVoice;

    static String localOrigin(String value) {
        URI uri = URI.create(value.trim());
        String scheme = uri.getScheme();
        String host = uri.getHost();
        if (host == null || uri.getRawUserInfo() != null || uri.getRawQuery() != null ||
            uri.getRawFragment() != null || !(uri.getRawPath().isEmpty() || "/".equals(uri.getRawPath())) ||
            !("http".equals(scheme) || "https".equals(scheme)) || uri.getPort() == 0 || uri.getPort() > 65535) {
            throw new IllegalArgumentException();
        }
        if (!"localhost".equals(host) && !"[::1]".equals(host)) {
            String[] octets = host.split("\\.", -1);
            if (octets.length != 4) throw new IllegalArgumentException();
            int[] address = new int[4];
            for (int i = 0; i < 4; i++) {
                if (!octets[i].matches("0|[1-9][0-9]{0,2}")) throw new IllegalArgumentException();
                address[i] = Integer.parseInt(octets[i]);
                if (address[i] > 255) throw new IllegalArgumentException();
            }
            if (!(address[0] == 127 || address[0] == 10 ||
                  (address[0] == 172 && address[1] >= 16 && address[1] <= 31) ||
                  (address[0] == 192 && address[1] == 168))) throw new IllegalArgumentException();
        }
        int port = uri.getPort();
        boolean defaultPort = ("http".equals(scheme) && port == 80) || ("https".equals(scheme) && port == 443);
        return scheme + "://" + host + (port == -1 || defaultPort ? "" : ":" + port);
    }

    private boolean sameOrigin(Uri uri) {
        return origin.equals(uri.getScheme() + "://" + uri.getEncodedAuthority());
    }

    static String bundledAsset(String path, String method, boolean hasQuery) {
        if (hasQuery || !"GET".equals(method)) return null;
        if (SHELL.equals(path)) return "index.html";
        if (path.matches("/static/(?:chat\\.js|styles\\.css|icons/[a-z]+\\.png)")) {
            return path.substring("/static/".length());
        }
        return null;
    }

    static boolean backendRoute(String path, String method, boolean hasQuery) {
        if ("/api/operations".equals(path)) return "GET".equals(method);
        if (hasQuery) return false;
        if ("/api/workspace".equals(path)) return "GET".equals(method);
        return "POST".equals(method) && ("/api/chat".equals(path) || "/api/context".equals(path)
                || "/api/payment-status".equals(path));
    }

    private WebResourceResponse intercept(WebResourceRequest request) {
        Uri uri = request.getUrl();
        if (!sameOrigin(uri)) return denied();
        String path = uri.getEncodedPath();
        String method = request.getMethod();
        boolean hasQuery = uri.getEncodedQuery() != null;
        if (path == null) return denied();
        String asset = bundledAsset(path, method, hasQuery);
        if (asset != null) {
            String type = asset.endsWith(".html") ? "text/html" : asset.endsWith(".css") ? "text/css"
                    : asset.endsWith(".js") ? "application/javascript" : "image/png";
            try {
                Map<String, String> headers = new HashMap<>();
                headers.put("Content-Security-Policy", CSP);
                headers.put("Cache-Control", "no-store");
                headers.put("X-Content-Type-Options", "nosniff");
                headers.put("Referrer-Policy", "no-referrer");
                headers.put("X-Frame-Options", "DENY");
                headers.put("Permissions-Policy", "camera=(), microphone=(), geolocation=()");
                return new WebResourceResponse(type, type.equals("image/png") ? null : "UTF-8",
                        200, "OK", headers, assets.open(asset));
            } catch (IOException error) {
                return denied();
            }
        }
        if (!request.isForMainFrame() && backendRoute(path, method, hasQuery)) return null;
        return denied();
    }

    private static WebResourceResponse denied() {
        return new WebResourceResponse("text/plain", "UTF-8", 403, "Forbidden", new HashMap<>(),
                new ByteArrayInputStream(new byte[0]));
    }

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        assets = getAssets();
        try {
            origin = localOrigin(getPreferences(Context.MODE_PRIVATE).getString("server", DEFAULT_ORIGIN));
        } catch (IllegalArgumentException ex) {
            origin = DEFAULT_ORIGIN;
        }
        root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setBackgroundColor(Color.rgb(245, 246, 239));
        web = new WebView(this);
        web.setBackgroundColor(Color.rgb(245, 246, 239));
        WebSettings settings = web.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(false);
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        settings.setGeolocationEnabled(false);
        settings.setCacheMode(WebSettings.LOAD_NO_CACHE);
        CookieManager.getInstance().setAcceptThirdPartyCookies(web, false);
        web.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView w, WebResourceRequest request) {
                Uri uri = request.getUrl();
                if (!request.isForMainFrame() || !sameOrigin(uri) || uri.getEncodedQuery() != null) return true;
                if (SETTINGS.equals(uri.getEncodedPath())) {
                    configure();
                    return true;
                }
                return !SHELL.equals(uri.getEncodedPath());
            }
            @Override public WebResourceResponse shouldInterceptRequest(WebView w, WebResourceRequest request) {
                return intercept(request);
            }
            @Override public void onReceivedSslError(WebView w, SslErrorHandler handler, SslError error) {
                handler.cancel();
            }
            @Override public void onPageStarted(WebView w, String url, Bitmap favicon) {
                cancelVoice(false);
                stopSpeechOutput();
            }
            @Override public void onPageFinished(WebView w, String url) {
                if (clearHistory && url.equals(origin + SHELL)) {
                    clearHistory = false;
                    w.clearHistory();
                }
            }
        });
        root.addView(web, new LinearLayout.LayoutParams(-1, 0, 1));
        setContentView(root);
        web.addJavascriptInterface(new VoiceBridge(), "FormaVoice");
        // Only installed embedded Russian voices; no network fallback.
        tts = new TextToSpeech(this, status -> web.post(() -> {
            if (status != TextToSpeech.SUCCESS || tts == null || isDestroyed()) return;
            try {
                Set<Voice> voices = tts.getVoices();
                if (voices == null) return;
                for (Voice voice : voices) {
                    if ("ru".equals(voice.getLocale().getLanguage()) && !voice.isNetworkConnectionRequired()
                            && (voice.getFeatures() == null ||
                                !voice.getFeatures().contains(TextToSpeech.Engine.KEY_FEATURE_NOT_INSTALLED))
                            && tts.setVoice(voice) == TextToSpeech.SUCCESS) {
                        localVoice = voice;
                        ttsReady = true;
                        break;
                    }
                }
            } catch (RuntimeException ignored) {
                ttsReady = false;
            }
            emitVoice("support", null, null);
        }));
        web.loadUrl(origin + SHELL);
    }

    private boolean voiceAllowed() {
        if (!foreground || settingsView != null || web == null || isFinishing() || isDestroyed()) return false;
        String url = web.getUrl();
        if (url == null) return false;
        Uri uri = Uri.parse(url);
        return sameOrigin(uri) && SHELL.equals(uri.getEncodedPath()) && uri.getEncodedQuery() == null;
    }

    private boolean localRecognitionAvailable() {
        return Build.VERSION.SDK_INT >= 31 && SpeechRecognizer.isOnDeviceRecognitionAvailable(this);
    }

    private final class VoiceBridge {
        @JavascriptInterface public boolean available() {
            try { return localRecognitionAvailable(); }
            catch (RuntimeException error) { return false; }
        }

        @JavascriptInterface public boolean canSpeak() { return ttsReady; }

        @JavascriptInterface public void start(String id) {
            if (id == null || !id.matches("[0-9]{1,10}")) return;
            runOnUiThread(() -> startVoice(id));
        }

        @JavascriptInterface public void stop(String id) {
            runOnUiThread(() -> {
                if (id != null && id.equals(activeMic)) cancelVoice(false);
            });
        }

        @JavascriptInterface public void speak(String text) {
            runOnUiThread(() -> speakText(text));
        }

        @JavascriptInterface public void stopSpeaking() {
            runOnUiThread(BankActivity.this::stopSpeechOutput);
        }
    }

    private final class VoiceListener implements RecognitionListener {
        private final String id;
        VoiceListener(String id) { this.id = id; }
        private boolean current() { return id.equals(activeMic) && voiceAllowed(); }
        @Override public void onReadyForSpeech(Bundle params) {
            if (current()) emitVoice("start", id, null);
        }
        @Override public void onBeginningOfSpeech() {}
        @Override public void onRmsChanged(float rms) {}
        @Override public void onBufferReceived(byte[] buffer) {}
        @Override public void onEndOfSpeech() {}
        @Override public void onError(int error) {
            if (!current()) return;
            cancelVoice(false);
            emitVoice("error", id, voiceErrorCode(error));
        }
        @Override public void onResults(Bundle results) {
            if (!current()) return;
            String value = bestMatch(results);
            cancelVoice(false);
            emitVoice("result", id, value);
        }
        @Override public void onPartialResults(Bundle partialResults) {
            if (current()) emitVoice("partial", id, bestMatch(partialResults));
        }
        @Override public void onEvent(int eventType, Bundle params) {}
    }

    private static String bestMatch(Bundle results) {
        ArrayList<String> matches = results == null ? null
                : results.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION);
        if (matches == null || matches.isEmpty() || matches.get(0) == null) return "";
        String value = matches.get(0);
        return value.substring(0, Math.min(value.length(), 1000));
    }

    private static String voiceErrorCode(int error) {
        switch (error) {
            case SpeechRecognizer.ERROR_AUDIO: return "audio-capture";
            case SpeechRecognizer.ERROR_INSUFFICIENT_PERMISSIONS: return "not-allowed";
            case SpeechRecognizer.ERROR_NO_MATCH:
            case SpeechRecognizer.ERROR_SPEECH_TIMEOUT: return "no-speech";
            case SpeechRecognizer.ERROR_RECOGNIZER_BUSY:
            case SpeechRecognizer.ERROR_CLIENT: return "busy";
            default: return "unavailable";
        }
    }

    private void emitVoice(String type, String id, String value) {
        if (!voiceAllowed()) return;
        try {
            JSONObject event = new JSONObject();
            event.put("type", type);
            if (id != null) event.put("id", id);
            if ("error".equals(type)) event.put("code", value == null ? "unavailable" : value);
            else if (value != null) event.put("text", value);
            String json = event.toString().replace("\u2028", "\\u2028").replace("\u2029", "\\u2029");
            web.evaluateJavascript("window.formaVoiceEvent && window.formaVoiceEvent(" + json + ");", null);
        } catch (Exception ignored) {
            // Voice failure cannot issue a banking operation.
        }
    }

    private void startVoice(String id) {
        if (!voiceAllowed()) return;
        try {
            if (!localRecognitionAvailable()) {
                emitVoice("error", id, "unavailable");
                return;
            }
            if (activeMic != null || permissionInFlight) {
                emitVoice("error", id, "busy");
                return;
            }
            if (checkSelfPermission(android.Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
                emitVoice("error", id, "not-allowed");
                permissionInFlight = true;
                requestPermissions(new String[]{android.Manifest.permission.RECORD_AUDIO}, MIC_REQUEST);
                return;
            }
            activeMic = id;
            speech = SpeechRecognizer.createOnDeviceSpeechRecognizer(this);
            speech.setRecognitionListener(new VoiceListener(id));
            Intent intent = new Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH);
            intent.putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM);
            intent.putExtra(RecognizerIntent.EXTRA_LANGUAGE, "ru-RU");
            intent.putExtra(RecognizerIntent.EXTRA_PREFER_OFFLINE, true);
            intent.putExtra(RecognizerIntent.EXTRA_PARTIAL_RESULTS, true);
            intent.putExtra(RecognizerIntent.EXTRA_MAX_RESULTS, 1);
            speech.startListening(intent);
        } catch (RuntimeException error) {
            permissionInFlight = false;
            cancelVoice(false);
            emitVoice("error", id, "unavailable");
        }
    }

    private void cancelVoice(boolean notify) {
        String id = activeMic;
        activeMic = null;
        SpeechRecognizer previous = speech;
        speech = null;
        if (previous != null) {
            try { previous.cancel(); } catch (RuntimeException ignored) {}
            try { previous.destroy(); } catch (RuntimeException ignored) {}
        }
        if (notify && id != null) emitVoice("error", id, "cancelled");
    }

    private void stopSpeechOutput() {
        if (tts != null) {
            try { tts.stop(); } catch (RuntimeException ignored) {}
        }
    }

    private void speakText(String text) {
        if (!voiceAllowed() || activeMic != null || permissionInFlight || !ttsReady ||
                tts == null || localVoice == null || text == null || text.length() > 1500 || text.trim().isEmpty()) return;
        try {
            Voice current = tts.getVoice();
            if (current == null || !current.equals(localVoice) || current.isNetworkConnectionRequired()) return;
            tts.speak(text.trim(), TextToSpeech.QUEUE_FLUSH, null, "assistant-reply");
        } catch (RuntimeException ignored) {}
    }

    @Override public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] results) {
        super.onRequestPermissionsResult(requestCode, permissions, results);
        if (requestCode != MIC_REQUEST) return;
        permissionInFlight = false;
        // A new explicit tap is required after permission. Never auto-start recording.
        emitVoice("support", null, null);
    }

    @Override protected void onResume() {
        super.onResume();
        foreground = true;
        emitVoice("support", null, null);
    }

    @Override protected void onPause() {
        cancelVoice(true);
        stopSpeechOutput();
        foreground = false;
        super.onPause();
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }

    private void configure() {
        if (settingsView != null) return;
        cancelVoice(true);
        stopSpeechOutput();
        LinearLayout form = new LinearLayout(this);
        form.setOrientation(LinearLayout.VERTICAL);
        form.setGravity(Gravity.TOP);
        form.setPadding(dp(20), dp(12), dp(20), dp(16));
        form.setBackgroundColor(Color.rgb(245, 246, 239));
        Button back = new Button(this);
        back.setText("Назад");
        back.setOnClickListener(v -> closeSettings());
        form.addView(back, -2, -2);
        TextView title = new TextView(this);
        title.setText("Настройки подключения");
        title.setTextColor(Color.rgb(23, 36, 30));
        title.setTextSize(25);
        title.setPadding(0, dp(18), 0, dp(12));
        form.addView(title);
        TextView hint = new TextView(this);
        hint.setText("Укажите локальный адрес сервера приложения.");
        hint.setTextColor(Color.rgb(60, 83, 68));
        form.addView(hint);
        EditText input = new EditText(this);
        input.setSingleLine();
        input.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        input.setText(origin);
        input.setContentDescription("Адрес сервера");
        form.addView(input, -1, -2);
        Button save = new Button(this);
        save.setText("Подключиться");
        save.setOnClickListener(v -> {
            try {
                String selected = localOrigin(input.getText().toString());
                boolean changed = !origin.equals(selected);
                origin = selected;
                getPreferences(Context.MODE_PRIVATE).edit().putString("server", origin).apply();
                closeSettings();
                if (changed) {
                    web.stopLoading();
                    clearHistory = true;
                    web.loadUrl(origin + SHELL);
                }
            } catch (IllegalArgumentException ex) {
                input.setError("Укажите локальный IP-адрес, например http://192.168.1.10:3000");
            }
        });
        form.addView(save, -1, -2);
        settingsView = form;
        web.setVisibility(View.GONE);
        root.addView(form, new LinearLayout.LayoutParams(-1, 0, 1));
    }

    private void closeSettings() {
        root.removeView(settingsView);
        settingsView = null;
        web.setVisibility(View.VISIBLE);
    }

    @Override public void onDestroy() {
        cancelVoice(false);
        ttsReady = false;
        if (web != null) web.removeJavascriptInterface("FormaVoice");
        if (tts != null) {
            tts.stop();
            tts.shutdown();
            tts = null;
        }
        super.onDestroy();
    }

    @Override public void onBackPressed() {
        if (settingsView != null) {
            closeSettings();
            return;
        }
        web.evaluateJavascript("(function(){var sheet=document.querySelector('dialog[open]');"
                + "if(!sheet)return false;sheet.close();return true;})()", closed -> {
            if ("true".equals(closed) || isFinishing()) return;
            if (web.canGoBack()) web.goBack();
            else super.onBackPressed();
        });
    }
}
