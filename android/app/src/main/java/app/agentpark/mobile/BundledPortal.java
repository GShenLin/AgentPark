package app.agentpark.mobile;

import android.content.res.AssetManager;
import android.webkit.MimeTypeMap;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.util.Collections;
import java.util.Locale;

/** Serve the APK's static portal under its real origin so cookies, signaling and Board RPC still work. */
final class BundledPortal {
    private static final String ASSET_PREFIX = "webui/";
    private static final String PORTAL_META = "<meta name=\"agentpark-portal\" content=\"1\">";
    private final AssetManager assets;

    BundledPortal(AssetManager assets) { this.assets = assets; }

    static boolean isBundledOrigin(String url) {
        return EndpointPolicy.sameOrigin(EndpointPolicy.DEFAULT_URL, url)
                || EndpointPolicy.sameOrigin("https://www.agentpark.ren/", url);
    }

    WebResourceResponse intercept(String server, WebResourceRequest request) {
        String url = request.getUrl().toString();
        if (!"GET".equals(request.getMethod()) || !EndpointPolicy.sameOrigin(server, url)
                || !isBundledOrigin(url)) return null;
        String path = request.getUrl().getEncodedPath();
        if (path == null) return null;
        String file;
        boolean portalHtml = false;
        if (request.isForMainFrame() && (path.equals("/") || path.matches("/board/[a-f0-9]{64}"))) {
            file = "index.html";
            portalHtml = true;
        } else if (path.equals("/portal-sw.js") || path.matches("/(?:assets|licenses)/[a-zA-Z0-9_./-]+")) {
            if (path.contains("/../") || path.contains("/./")) return null;
            file = path.substring(1);
        } else return null;
        try {
            InputStream stream = portalHtml
                    ? portalHtmlStream(assets.open(ASSET_PREFIX + file))
                    : assets.open(ASSET_PREFIX + file);
            return new WebResourceResponse(mime(file), portalHtml ? "UTF-8" : null, 200, "OK",
                    Collections.singletonMap("Cache-Control", "no-store"), stream);
        } catch (IOException missing) {
            return new WebResourceResponse("text/plain", "UTF-8", 404, "Bundled asset missing",
                    Collections.emptyMap(), null);
        }
    }

    private static InputStream portalHtmlStream(InputStream source) throws IOException {
        try (InputStream in = source; ByteArrayOutputStream out = new ByteArrayOutputStream()) {
            byte[] buffer = new byte[4096];
            int read;
            while ((read = in.read(buffer)) != -1) {
                out.write(buffer, 0, read);
            }
            String html = new String(out.toByteArray(), StandardCharsets.UTF_8);
            if (!html.contains("name=\"agentpark-portal\"")) {
                html = html.replaceFirst("<head>", "<head>" + PORTAL_META);
            }
            return new ByteArrayInputStream(html.getBytes(StandardCharsets.UTF_8));
        }
    }

    private static String mime(String file) {
        String extension = file.substring(file.lastIndexOf('.') + 1).toLowerCase(Locale.ROOT);
        switch (extension) {
            case "js": return "application/javascript";
            case "wasm": return "application/wasm";
            case "tflite": return "application/octet-stream";
            default:
                String type = MimeTypeMap.getSingleton().getMimeTypeFromExtension(extension);
                return type == null ? "application/octet-stream" : type;
        }
    }
}
