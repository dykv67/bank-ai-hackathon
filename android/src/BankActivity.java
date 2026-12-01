package by.vadarod.demobank;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.Context;
import android.net.Uri;
import android.os.Bundle;
import android.view.View;
import android.webkit.*;
import android.widget.*;
import java.net.URI;

public final class BankActivity extends Activity {
    private WebView web;
    private LinearLayout offline;
    private String origin;

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        origin = getPreferences(Context.MODE_PRIVATE).getString("server", "http://10.0.2.2:3000");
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
        web.getSettings().setCacheMode(WebSettings.LOAD_NO_CACHE);
        web.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView w, WebResourceRequest req) {
                Uri uri = req.getUrl();
                return !origin.equals(uri.getScheme() + "://" + uri.getEncodedAuthority());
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
                URI uri = URI.create(input.getText().toString().trim());
                if (uri.getHost() == null || uri.getUserInfo() != null || uri.getQuery() != null ||
                    uri.getFragment() != null || !(uri.getPath().isEmpty() || "/".equals(uri.getPath())) ||
                    !("http".equals(uri.getScheme()) || "https".equals(uri.getScheme()))) throw new IllegalArgumentException();
                origin = uri.getScheme() + "://" + uri.getRawAuthority();
                getPreferences(Context.MODE_PRIVATE).edit().putString("server", origin).apply();
                dialog.dismiss();
                openHome();
            } catch (IllegalArgumentException ex) {
                input.setError("Введите адрес вида http://192.168.1.10:3000");
            }
        });
    }

    @Override public void onBackPressed() {
        if (web.canGoBack() && web.getVisibility() == View.VISIBLE) web.goBack();
        else super.onBackPressed();
    }
}
