package com.cloimism.stackpad;

import android.content.Intent;
import android.os.Bundle;
import com.cloimism.stackpad.alerts.AlertBridgePlugin;
import com.cloimism.stackpad.widget.WidgetBridgePlugin;
import com.cloimism.stackpad.widget.WidgetStore;
import com.getcapacitor.BridgeActivity;
import com.getcapacitor.CapConfig;
import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.regex.Pattern;
import org.json.JSONObject;

public class MainActivity extends BridgeActivity {
    /** Shown from the APK when the paired PC cannot be reached. */
    public static final String OFFLINE_PAGE = "offline.html";
    public static final String ACTION_OPEN_PAD = "com.cloimism.stackpad.OPEN_PAD";
    public static final String EXTRA_ALERT_SECRET = "alert_secret";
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
        handleIntent(getIntent());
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
        return "window.dispatchEvent(new CustomEvent('select-pad', { detail: " + quoteJsString(padId) + " }));";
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
        if (script != null && getBridge() != null && getBridge().getWebView() != null) {
            getBridge().getWebView().post(() -> getBridge().getWebView().evaluateJavascript(script, null));
        }
    }
}
