package app.agentpark.mobile.runtime;

import android.util.Base64;
import java.io.BufferedReader;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.Proxy;
import java.net.SocketTimeoutException;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.KeyStore;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.security.cert.Certificate;
import java.security.cert.CertificateException;
import java.security.cert.CertificateFactory;
import java.security.cert.X509Certificate;
import java.util.Collection;
import java.util.Iterator;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import javax.net.ssl.HttpsURLConnection;
import javax.net.ssl.SSLContext;
import javax.net.ssl.TrustManager;
import javax.net.ssl.TrustManagerFactory;
import javax.net.ssl.X509TrustManager;
import org.json.JSONObject;

/** Native Android HTTP/HTTPS + SSE transport bridge registered into Python's CurlHttpTransport. */
public final class AndroidHttpBridge {
    private final ConcurrentHashMap<String, HttpURLConnection> activeRequests = new ConcurrentHashMap<>();

    public static final class HttpResult {
        public final int statusCode;
        public final String headersJson;
        public final byte[] bodyBytes;
        public final String errorKind;
        public final String errorMessage;
        public final boolean outputFileWritten;

        HttpResult(int statusCode, String headersJson, byte[] bodyBytes,
                   String errorKind, String errorMessage, boolean outputFileWritten) {
            this.statusCode = statusCode;
            this.headersJson = headersJson;
            this.bodyBytes = bodyBytes;
            this.errorKind = errorKind;
            this.errorMessage = errorMessage;
            this.outputFileWritten = outputFileWritten;
        }

        static HttpResult error(String kind, String message) {
            return new HttpResult(0, "{}", new byte[0], kind, message == null ? "" : message, false);
        }
    }

    public static final class StreamHandle {
        private final HttpURLConnection connection;
        private final BufferedReader reader;
        private final int status;
        private volatile String lastErrorKind;
        private volatile String lastErrorMessage;
        private volatile boolean closed;

        StreamHandle(HttpURLConnection connection, BufferedReader reader, int status,
                     String errorKind, String errorMessage) {
            this.connection = connection;
            this.reader = reader;
            this.status = status;
            this.lastErrorKind = errorKind == null ? "" : errorKind;
            this.lastErrorMessage = errorMessage == null ? "" : errorMessage;
        }

        public int statusCode() { return status; }

        public String errorKind() { return lastErrorKind; }

        public String errorMessage() { return lastErrorMessage; }

        public String readLine(int timeoutMs) {
            if (closed || reader == null) return null;
            lastErrorKind = "";
            lastErrorMessage = "";
            try {
                connection.setReadTimeout(Math.max(50, timeoutMs));
                return reader.readLine();
            } catch (SocketTimeoutException timeout) {
                lastErrorKind = "read_timeout";
                lastErrorMessage = timeout.getMessage() == null ? "stream read timeout" : timeout.getMessage();
                return null;
            } catch (IOException io) {
                if (closed) {
                    lastErrorKind = "cancelled";
                    lastErrorMessage = "stream cancelled";
                } else {
                    lastErrorKind = "transport";
                    lastErrorMessage = io.getMessage() == null ? io.toString() : io.getMessage();
                }
                return null;
            }
        }

        public void close() {
            closed = true;
            try { if (reader != null) reader.close(); } catch (IOException ignored) {}
            if (connection != null) connection.disconnect();
        }
    }

    public void cancelRequest(String requestId) {
        if (requestId == null) return;
        HttpURLConnection conn = activeRequests.remove(requestId);
        if (conn != null) conn.disconnect();
    }

    public HttpResult executeRequest(String specJson, byte[] body) {
        String requestId = "";
        HttpURLConnection conn = null;
        try {
            JSONObject spec = new JSONObject(specJson);
            requestId = spec.optString("request_id", "");
            String urlStr = spec.getString("url");
            String method = spec.optString("method", "GET").toUpperCase(Locale.ROOT);
            int timeoutMs = Math.max(100, spec.optInt("timeout_ms", 60000));
            int connectTimeoutMs = Math.max(100, spec.optInt("connect_timeout_ms", 15000));
            boolean followRedirects = spec.optBoolean("follow_redirects", true);
            boolean trustEnv = spec.optBoolean("trust_env", true);
            int maxBytes = spec.optInt("max_response_bytes", -1);
            String caFile = spec.optString("ca_file", "");
            String pinnedSpki = spec.optString("pinned_spki_sha256", "");
            String outputFile = spec.optString("output_file", "");
            JSONObject headers = spec.optJSONObject("headers");

            conn = openConnection(urlStr, method, headers, connectTimeoutMs, timeoutMs,
                    followRedirects, trustEnv, caFile, pinnedSpki, body != null);
            if (!requestId.isEmpty()) activeRequests.put(requestId, conn);

            if (body != null) {
                conn.setFixedLengthStreamingMode(body.length);
                try (OutputStream out = conn.getOutputStream()) {
                    out.write(body);
                }
            }

            int status = conn.getResponseCode();
            String headersOut = serializeHeaders(conn.getHeaderFields());
            InputStream stream = status >= 400 ? conn.getErrorStream() : conn.getInputStream();

            if (!outputFile.isEmpty() && status == 200) {
                writeStreamToFile(stream, new File(outputFile), maxBytes);
                return new HttpResult(status, headersOut, new byte[0], "", "", true);
            }
            byte[] data = readStreamBytes(stream, maxBytes);
            return new HttpResult(status, headersOut, data, "", "", false);
        } catch (SocketTimeoutException timeout) {
            return HttpResult.error("timeout", timeout.getMessage());
        } catch (IOException io) {
            if (!requestId.isEmpty() && !activeRequests.containsKey(requestId) && conn != null) {
                return HttpResult.error("cancelled", "request cancelled");
            }
            return HttpResult.error("transport", io.getMessage() == null ? io.toString() : io.getMessage());
        } catch (Exception err) {
            return HttpResult.error("transport", err.getMessage() == null ? err.toString() : err.getMessage());
        } finally {
            if (!requestId.isEmpty()) activeRequests.remove(requestId);
            if (conn != null) conn.disconnect();
        }
    }

    public StreamHandle openPostStream(String specJson, byte[] payload) {
        HttpURLConnection conn = null;
        try {
            JSONObject spec = new JSONObject(specJson);
            String urlStr = spec.getString("url");
            int connectTimeoutMs = Math.max(100, spec.optInt("connect_timeout_ms", 15000));
            int readTimeoutMs = Math.max(100, spec.optInt("read_timeout_ms", 60000));
            boolean followRedirects = spec.optBoolean("follow_redirects", true);
            JSONObject headers = spec.optJSONObject("headers");

            conn = openConnection(urlStr, "POST", headers, connectTimeoutMs, readTimeoutMs,
                    followRedirects, true, "", "", payload != null);
            if (payload != null) {
                conn.setFixedLengthStreamingMode(payload.length);
                try (OutputStream out = conn.getOutputStream()) {
                    out.write(payload);
                }
            }
            int status = conn.getResponseCode();
            InputStream stream = status >= 400 ? conn.getErrorStream() : conn.getInputStream();
            BufferedReader reader = stream == null
                    ? null
                    : new BufferedReader(new InputStreamReader(stream, StandardCharsets.UTF_8));
            return new StreamHandle(conn, reader, status, "", "");
        } catch (SocketTimeoutException timeout) {
            if (conn != null) conn.disconnect();
            return new StreamHandle(null, null, 0, "timeout", timeout.getMessage());
        } catch (Exception err) {
            if (conn != null) conn.disconnect();
            return new StreamHandle(null, null, 0, "transport",
                    err.getMessage() == null ? err.toString() : err.getMessage());
        }
    }

    private static HttpURLConnection openConnection(
            String urlStr, String method, JSONObject headers, int connectTimeoutMs, int readTimeoutMs,
            boolean followRedirects, boolean trustEnv, String caFile, String pinnedSpki,
            boolean hasBody) throws Exception {
        URL url = new URL(urlStr);
        boolean loopback = isLoopback(url.getHost());
        HttpURLConnection conn = (HttpURLConnection) (
                (!trustEnv || loopback) ? url.openConnection(Proxy.NO_PROXY) : url.openConnection()
        );
        conn.setRequestMethod(method);
        conn.setConnectTimeout(connectTimeoutMs);
        conn.setReadTimeout(readTimeoutMs);
        conn.setInstanceFollowRedirects(followRedirects);
        conn.setUseCaches(false);
        conn.setDoInput(true);
        if (hasBody) conn.setDoOutput(true);

        if (conn instanceof HttpsURLConnection https) {
            configureTls(https, caFile, pinnedSpki);
        }
        if (headers != null) {
            Iterator<String> keys = headers.keys();
            while (keys.hasNext()) {
                String key = keys.next();
                conn.setRequestProperty(key, headers.optString(key, ""));
            }
        }
        return conn;
    }

    private static void configureTls(HttpsURLConnection https, String caFile, String pinnedSpki) throws Exception {
        if (pinnedSpki != null && !pinnedSpki.isEmpty()) {
            byte[] expected = Base64.decode(pinnedSpki, Base64.DEFAULT);
            X509TrustManager pinManager = new X509TrustManager() {
                @Override public void checkClientTrusted(X509Certificate[] chain, String authType) {}
                @Override public void checkServerTrusted(X509Certificate[] chain, String authType)
                        throws CertificateException {
                    if (chain == null || chain.length == 0) {
                        throw new CertificateException("Empty server certificate chain");
                    }
                    try {
                        byte[] spki = chain[0].getPublicKey().getEncoded();
                        byte[] digest = MessageDigest.getInstance("SHA-256").digest(spki);
                        if (!MessageDigest.isEqual(digest, expected)) {
                            throw new CertificateException("Server SPKI SHA-256 pin mismatch");
                        }
                    } catch (CertificateException ce) {
                        throw ce;
                    } catch (Exception ex) {
                        throw new CertificateException("SPKI verification failed", ex);
                    }
                }
                @Override public X509Certificate[] getAcceptedIssuers() { return new X509Certificate[0]; }
            };
            SSLContext ssl = SSLContext.getInstance("TLS");
            ssl.init(null, new TrustManager[]{pinManager}, new SecureRandom());
            https.setSSLSocketFactory(ssl.getSocketFactory());
            https.setHostnameVerifier((hostname, session) -> true);
            return;
        }
        if (caFile != null && !caFile.isEmpty()) {
            CertificateFactory cf = CertificateFactory.getInstance("X.509");
            KeyStore ks = KeyStore.getInstance(KeyStore.getDefaultType());
            ks.load(null, null);
            int idx = 0;
            try (InputStream in = new FileInputStream(caFile)) {
                Collection<? extends Certificate> certs = cf.generateCertificates(in);
                for (Certificate cert : certs) {
                    ks.setCertificateEntry("ca-" + (idx++), cert);
                }
            }
            TrustManagerFactory tmf = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm());
            tmf.init(ks);
            SSLContext ssl = SSLContext.getInstance("TLS");
            ssl.init(null, tmf.getTrustManagers(), new SecureRandom());
            https.setSSLSocketFactory(ssl.getSocketFactory());
        }
    }

    private static boolean isLoopback(String host) {
        if (host == null) return false;
        String lower = host.trim().toLowerCase(Locale.ROOT);
        return "localhost".equals(lower) || "::1".equals(lower) || lower.startsWith("127.");
    }

    private static String serializeHeaders(Map<String, List<String>> fields) {
        JSONObject out = new JSONObject();
        if (fields != null) {
            for (Map.Entry<String, List<String>> entry : fields.entrySet()) {
                if (entry.getKey() == null || entry.getValue() == null || entry.getValue().isEmpty()) continue;
                try {
                    out.put(entry.getKey().toLowerCase(Locale.ROOT), String.join(", ", entry.getValue()));
                } catch (Exception ignored) {}
            }
        }
        return out.toString();
    }

    private static byte[] readStreamBytes(InputStream stream, int maxBytes) throws IOException {
        if (stream == null) return new byte[0];
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        byte[] buf = new byte[16384];
        long total = 0;
        try (InputStream in = stream) {
            int read;
            while ((read = in.read(buf)) != -1) {
                total += read;
                if (maxBytes >= 0 && total > maxBytes) {
                    throw new IOException("HTTP response exceeds size limit");
                }
                out.write(buf, 0, read);
            }
        }
        return out.toByteArray();
    }

    private static void writeStreamToFile(InputStream stream, File target, int maxBytes) throws IOException {
        File parent = target.getParentFile();
        if (parent != null && !parent.exists() && !parent.mkdirs()) {
            throw new IOException("Cannot create output directory: " + parent.getAbsolutePath());
        }
        long total = 0;
        try (InputStream in = stream; FileOutputStream out = new FileOutputStream(target)) {
            if (in == null) return;
            byte[] buf = new byte[16384];
            int read;
            while ((read = in.read(buf)) != -1) {
                total += read;
                if (maxBytes >= 0 && total > maxBytes) {
                    throw new IOException("HTTP response exceeds size limit");
                }
                out.write(buf, 0, read);
            }
        }
    }
}
