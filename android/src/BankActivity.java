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
import android.speech.RecognitionListener;
import android.speech.RecognizerIntent;
import android.speech.SpeechRecognizer;
import android.speech.tts.TextToSpeech;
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
import java.util.Locale;
import java.util.Map;
import org.json.JSONObject;

public final class BankActivity extends Activity {
    private static final String DEFAULT_ORIGIN = "http://10.0.2.2:3000";
    private static final String SHELL = "/mobile/";
    private static final String SETTINGS = "/mobile/settings";
    private static final int MIC_REQUEST = 41;
    private static final String CSP = "default-src 'self'; connect-src 'self'; object-src 'none'; "
            + "base-uri 'none'; frame-ancestors 'none'; form-action 'self'";
    private AssetManager assets;
    private WebView web;
    private LinearLayout root;
    private View settingsView;
    private volatile String origin;
    private boolean clearHistory;
    private SpeechRecognizer speech;
    private TextToSpeech tts;
    private boolean ttsReady;
    private String pendingSpeech;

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
        speech = SpeechRecognizer.createSpeechRecognizer(this);
        speech.setRecognitionListener(new VoiceListener());
        tts = new TextToSpeech(this, status -> {
            if (status != TextToSpeech.SUCCESS) return;
            int language = tts.setLanguage(new Locale("ru", "RU"));
            ttsReady = language != TextToSpeech.LANG_MISSING_DATA
                    && language != TextToSpeech.LANG_NOT_SUPPORTED;
            if (ttsReady && pendingSpeech != null) {
                tts.speak(pendingSpeech, TextToSpeech.QUEUE_FLUSH, null, "assistant-reply");
                pendingSpeech = null;
            }
        });
        web.loadUrl(origin + SHELL);
    }

    private final class VoiceBridge {
        @JavascriptInterface public boolean available() {
            return SpeechRecognizer.isRecognitionAvailable(BankActivity.this);
        }

        @JavascriptInterface public void start() {
            runOnUiThread(BankActivity.this::startVoice);
        }

        @JavascriptInterface public void stop() {
            runOnUiThread(BankActivity.this::stopVoice);
        }

        @JavascriptInterface public void speak(String text) {
            runOnUiThread(() -> speakText(text));
        }

        @JavascriptInterface public void stopSpeaking() {
            runOnUiThread(() -> {
                if (tts != null) tts.stop();
            });
        }
    }

    private final class VoiceListener implements RecognitionListener {
        @Override public void onReadyForSpeech(Bundle params) {
            emitVoice("start", null);
        }

        @Override public void onBeginningOfSpeech() {}

        @Override public void onRmsChanged(float rms) {}

        @Override public void onBufferReceived(byte[] buffer) {}

        @Override public void onEndOfSpeech() {}

        @Override public void onError(int error) {
            emitVoice("error", voiceErrorCode(error));
        }

        @Override public void onResults(Bundle results) {
            emitVoice("result", bestMatch(results));
        }

        @Override public void onPartialResults(Bundle partialResults) {
            String text = bestMatch(partialResults);
            if (text != null) emitVoice("partial", text);
        }

        @Override public void onEvent(int eventType, Bundle params) {}
    }

    private static String bestMatch(Bundle results) {
        ArrayList<String> matches = results == null ? null
                : results.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION);
        return matches == null || matches.isEmpty() ? "" : matches.get(0);
    }

    private static String voiceErrorCode(int error) {
        switch (error) {
            case SpeechRecognizer.ERROR_AUDIO: return "audio-capture";
            case SpeechRecognizer.ERROR_INSUFFICIENT_PERMISSIONS: return "not-allowed";
            case SpeechRecognizer.ERROR_NETWORK:
            case SpeechRecognizer.ERROR_NETWORK_TIMEOUT:
            case SpeechRecognizer.ERROR_SERVER: return "network";
            case SpeechRecognizer.ERROR_NO_MATCH:
            case SpeechRecognizer.ERROR_SPEECH_TIMEOUT: return "no-speech";
            case SpeechRecognizer.ERROR_RECOGNIZER_BUSY:
            case SpeechRecognizer.ERROR_CLIENT: return "busy";
            default: return "unavailable";
        }
    }

    private void emitVoice(String type, String value) {
        try {
            JSONObject event = new JSONObject();
            event.put("type", type);
            if ("error".equals(type)) event.put("code", value == null ? "unavailable" : value);
            else if (value != null) event.put("text", value);
            final String script = "window.formaVoiceEvent && window.formaVoiceEvent(" + event + ");";
            runOnUiThread(() -> web.evaluateJavascript(script, null));
        } catch (Exception ignored) {
            // A failed voice event must not stop the WebView.
        }
    }

    private void startVoice() {
        if (!SpeechRecognizer.isRecognitionAvailable(this)) {
            emitVoice("error", "unavailable");
            return;
        }
        if (checkSelfPermission(android.Manifest.permission.RECORD_AUDIO)
                != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{android.Manifest.permission.RECORD_AUDIO}, MIC_REQUEST);
            return;
        }
        if (speech == null) {
            speech = SpeechRecognizer.createSpeechRecognizer(this);
            speech.setRecognitionListener(new VoiceListener());
        }
        Intent intent = new Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH);
        intent.putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM);
        intent.putExtra(RecognizerIntent.EXTRA_LANGUAGE, "ru-RU");
        intent.putExtra(RecognizerIntent.EXTRA_LANGUAGE_PREFERENCE, "ru-RU");
        intent.putExtra(RecognizerIntent.EXTRA_PARTIAL_RESULTS, true);
        intent.putExtra(RecognizerIntent.EXTRA_MAX_RESULTS, 1);
        try {
            speech.startListening(intent);
        } catch (RuntimeException error) {
            emitVoice("error", "busy");
        }
    }

    private void stopVoice() {
        if (speech == null) return;
        try {
            speech.stopListening();
        } catch (RuntimeException ignored) {
            // The recognizer may already be idle.
        }
    }

    private void speakText(String text) {
        if (text == null || text.trim().isEmpty()) return;
        if (!ttsReady || tts == null) {
            pendingSpeech = text;
            return;
        }
        tts.speak(text.trim(), TextToSpeech.QUEUE_FLUSH, null, "assistant-reply");
    }

    @Override public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] results) {
        super.onRequestPermissionsResult(requestCode, permissions, results);
        if (requestCode != MIC_REQUEST) return;
        if (results.length > 0 && results[0] == PackageManager.PERMISSION_GRANTED) startVoice();
        else emitVoice("error", "not-allowed");
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }

    private void configure() {
        if (settingsView != null) return;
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
        if (speech != null) {
            speech.destroy();
            speech = null;
        }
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
