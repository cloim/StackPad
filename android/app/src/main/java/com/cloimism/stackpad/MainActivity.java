package com.cloimism.stackpad;

import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.os.Bundle;
import android.webkit.WebResourceRequest;
import android.webkit.WebView;
import android.widget.Toast;
import com.cloimism.stackpad.alerts.AlertBridgePlugin;
import com.cloimism.stackpad.widget.WidgetBridgePlugin;
import com.cloimism.stackpad.widget.WidgetStore;
import com.getcapacitor.BridgeActivity;
import com.getcapacitor.BridgeWebViewClient;
import com.getcapacitor.CapConfig;
import com.getcapacitor.WebViewListener;
import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.regex.Pattern;
import org.json.JSONObject;

public class MainActivity extends BridgeActivity {
    /** Shown from the APK when the paired PC cannot be reached. */
    public static final String OFFLINE_PAGE = "offline.html";
    public static final String ACTION_OPEN_PAD = "com.cloimism.stackpad.OPEN_PAD";
    public static final String EXTRA_ALERT_SECRET = "alert_secret";
    private boolean pageLoaded;
    private String pendingScript;
    private static final Pattern PAD_ID_PATTERN = Pattern.compile("^[A-Za-z0-9_-]{1,64}$");

    @Override
    public void onCreate(Bundle savedInstanceState) {
        registerPlugin(WidgetBridgePlugin.class);
        registerPlugin(AlertBridgePlugin.class);
        // A paired phone opens the screen straight from the PC engine, so the screen always matches the PC version.
        // Without a paired PC the screen bundled in the APK opens and shows pairing.
        String server = new WidgetStore(this).server();
        if (server != null) config = remoteConfig(server);
        super.onCreate(savedInstanceState);
        if (bridge != null) {
            URI appUrl = URI.create(bridge.getAppUrl());
            bridge.setWebViewClient(new BridgeWebViewClient(bridge) {
                @Override
                public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                    if (request.isForMainFrame() && usesDifferentWebPort(appUrl, request.getUrl().toString())) {
                        Intent browser = new Intent(Intent.ACTION_VIEW, request.getUrl());
                        browser.addCategory(Intent.CATEGORY_BROWSABLE);
                        try {
                            startActivity(browser);
                        } catch (ActivityNotFoundException e) {
                            Toast.makeText(MainActivity.this, R.string.browser_unavailable, Toast.LENGTH_SHORT).show();
                        }
                        return true;
                    }
                    return super.shouldOverrideUrlLoading(view, request);
                }
            });
        }
        if (bridge != null) {
            // A script sent before the page has loaded is lost, so a tap that starts the app waits for it.
            bridge.addWebViewListener(new WebViewListener() {
                @Override
                public void onPageLoaded(WebView webView) {
                    pageLoaded = true;
                    if (pendingScript != null) webView.evaluateJavascript(pendingScript, null);
                    pendingScript = null;
                }
            });
        }
        handleIntent(getIntent());
    }

    // Capacitor checks the scheme and host but does not distinguish ports on the same host.
    static boolean usesDifferentWebPort(URI appUrl, String target) {
        URI destination;
        try {
            destination = URI.create(target);
        } catch (IllegalArgumentException e) {
            return false;
        }
        String scheme = appUrl.getScheme();
        if (!("https".equalsIgnoreCase(scheme) || "http".equalsIgnoreCase(scheme))
                || !scheme.equalsIgnoreCase(destination.getScheme())
                || appUrl.getHost() == null
                || !appUrl.getHost().equalsIgnoreCase(destination.getHost())) {
            return false;
        }
        int defaultPort = "https".equalsIgnoreCase(scheme) ? 443 : 80;
        int appPort = appUrl.getPort() == -1 ? defaultPort : appUrl.getPort();
        int targetPort = destination.getPort() == -1 ? defaultPort : destination.getPort();
        return appPort != targetPort;
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        handleIntent(intent);
    }

    /** Keeps the settings from capacitor.config.json and only points the bridge at the paired PC. */
    private CapConfig remoteConfig(String server) {
        try (InputStream input = getAssets().open("capacitor.config.json")) {
            ByteArrayOutputStream output = new ByteArrayOutputStream();
            byte[] buffer = new byte[8192];
            for (int read; (read = input.read(buffer)) != -1; ) output.write(buffer, 0, read);
            JSONObject json = new JSONObject(output.toString(StandardCharsets.UTF_8.name()));
            CapConfig.Builder builder = new CapConfig.Builder(this).setServerUrl(server).setErrorPath(OFFLINE_PAGE);
            JSONObject plugins = json.optJSONObject("plugins");
            if (plugins != null) builder.setPluginsConfiguration(plugins);
            String background = json.optString("backgroundColor", "");
            if (!background.isEmpty()) builder.setBackgroundColor(background);
            return builder.create();
        } catch (Exception error) {
            return null;
        }
    }

    /** Escapes a string as a double-quoted JS/JSON literal without depending on Android's org.json stub. */
    private static String quoteJsString(String value) {
        StringBuilder out = new StringBuilder(value.length() + 2);
        out.append('"');
        for (int i = 0; i < value.length(); i++) {
            char c = value.charAt(i);
            if (c == '\\' || c == '"') {
                out.append('\\').append(c);
            } else if (c < 0x20 || c > 0x7e) {
                out.append(String.format("\\u%04x", (int) c));
            } else {
                out.append(c);
            }
        }
        out.append('"');
        return out.toString();
    }

    /** Returns a safe JS dispatch snippet only for valid pad IDs, or null if invalid. */
    public static String buildSelectPadScript(String padId) {
        if (padId == null || !PAD_ID_PATTERN.matcher(padId).matches()) {
            return null;
        }
        String id = quoteJsString(padId);
        // The value waits for a screen that is still starting; a running screen takes the event and clears the value.
        return "window.stackpadAlertPad = " + id + "; window.dispatchEvent(new CustomEvent('select-pad', { detail: " + id + " }));";
    }

    private void handleIntent(Intent intent) {
        if (intent == null || !ACTION_OPEN_PAD.equals(intent.getAction())) return;
        String providedSecret = intent.getStringExtra(EXTRA_ALERT_SECRET);
        String expectedSecret = new WidgetStore(this).alertSecret();
        if (providedSecret == null || !MessageDigest.isEqual(
                providedSecret.getBytes(StandardCharsets.UTF_8),
                expectedSecret.getBytes(StandardCharsets.UTF_8))) {
            return;
        }
        String script = buildSelectPadScript(intent.getStringExtra("pad_id"));
        // Handle each tap once; recreating the activity delivers the same intent again.
        intent.removeExtra("pad_id");
        if (script == null || getBridge() == null || getBridge().getWebView() == null) return;
        if (pageLoaded) {
            getBridge().getWebView().post(() -> getBridge().getWebView().evaluateJavascript(script, null));
        } else {
            pendingScript = script;
        }
    }
}
