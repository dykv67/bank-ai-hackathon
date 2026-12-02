package by.vadarod.demobank;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.Context;
import android.net.Uri;
import android.net.http.SslError;
import android.os.Bundle;
import android.view.View;
import android.webkit.*;
import android.widget.*;
import java.io.ByteArrayInputStream;
import java.net.URI;

public final class BankActivity extends Activity {
    private WebView web;
    private LinearLayout offline;
    private String origin;

    private static String localOrigin(String value) {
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

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        try {
            origin = localOrigin(getPreferences(Context.MODE_PRIVATE).getString("server", "http://10.0.2.2:3000"));
        } catch (IllegalArgumentException ex) {
            origin = "http://10.0.2.2:3000";
        }
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        Button settings = new Button(this);
        settings.setText("Настроить сервер");
        settings.setOnClickListener(v -> configure());
        root.addView(settings, -1, -2);
        offline = new LinearLayout(this);
        offline.setOrientation(LinearLayout.VERTICAL);
        TextView error = new TextView(this);
        error.setText("Демо · Симуляция\nСервер недоступен. Проверьте адрес и соединение.");
        offline.addView(error);
        Button retry = new Button(this);
        retry.setText("Повторить подключение");
        retry.setOnClickListener(v -> openHome());
        offline.addView(retry);
        root.addView(offline);
        web = new WebView(this);
        web.getSettings().setJavaScriptEnabled(true);
        web.getSettings().setAllowFileAccess(false);
        web.getSettings().setAllowContentAccess(false);
        web.getSettings().setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        web.getSettings().setGeolocationEnabled(false);
        CookieManager.getInstance().setAcceptThirdPartyCookies(web, false);
        web.getSettings().setCacheMode(WebSettings.LOAD_NO_CACHE);
        web.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView w, WebResourceRequest req) {
                return !sameOrigin(req.getUrl());
            }
            @Override public WebResourceResponse shouldInterceptRequest(WebView w, WebResourceRequest req) {
                if (sameOrigin(req.getUrl())) return null;
                return new WebResourceResponse("text/plain", "UTF-8", new ByteArrayInputStream(new byte[0]));
            }
            @Override public void onReceivedSslError(WebView w, SslErrorHandler handler, SslError error) {
                handler.cancel();
                disconnected();
            }
            @Override public void onReceivedError(WebView w, WebResourceRequest req, WebResourceError err) {
                if (req.isForMainFrame()) disconnected();
            }
            @Override public void onReceivedHttpError(WebView w, WebResourceRequest req, WebResourceResponse res) {
                if (req.isForMainFrame() && res.getStatusCode() >= 400) disconnected();
            }
        });
        root.addView(web, new LinearLayout.LayoutParams(-1, 0, 1));
        setContentView(root);
        openHome();
    }

    private void disconnected() {
        web.setVisibility(View.GONE);
        offline.setVisibility(View.VISIBLE);
    }

    private void openHome() {
        offline.setVisibility(View.GONE);
        web.setVisibility(View.VISIBLE);
        web.loadUrl(origin + "/");
    }

    private void configure() {
        EditText input = new EditText(this);
        input.setSingleLine();
        input.setInputType(android.text.InputType.TYPE_CLASS_TEXT | android.text.InputType.TYPE_TEXT_VARIATION_URI);
        input.setText(origin);
        AlertDialog dialog = new AlertDialog.Builder(this).setTitle("Адрес сервера приложения")
            .setView(input).setNegativeButton("Отмена", null).setPositiveButton("Подключиться", null).create();
        dialog.show();
        dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(v -> {
            try {
                origin = localOrigin(input.getText().toString());
                getPreferences(Context.MODE_PRIVATE).edit().putString("server", origin).apply();
                dialog.dismiss();
                openHome();
            } catch (IllegalArgumentException ex) {
                input.setError("Введите локальный IP-адрес, например http://192.168.1.10:3000");
            }
        });
    }

    @Override public void onBackPressed() {
        if (web.canGoBack() && web.getVisibility() == View.VISIBLE) web.goBack();
        else super.onBackPressed();
    }
}
