package app.agentpark.mobile;

import java.net.URI;
import java.net.URISyntaxException;

/** Pure URL contract shared by local embedded runtime, remote portal navigation, and permission checks. */
public final class EndpointPolicy {
    public static final String DEFAULT_URL = "https://203.0.113.10/";

    private EndpointPolicy() {}

    public static String localLoopback(int port) {
        if (port < 1 || port > 65535) {
            throw new IllegalArgumentException("本机端口无效：" + port);
        }
        return "http://127.0.0.1:" + port + "/";
    }

    public static boolean isLocalLoopback(String candidate) {
        if (candidate == null) return false;
        try {
            URI uri = new URI(candidate);
            return "http".equalsIgnoreCase(uri.getScheme())
                    && "127.0.0.1".equals(uri.getHost())
                    && uri.getRawUserInfo() == null
                    && uri.getPort() >= 1
                    && uri.getPort() <= 65535;
        } catch (URISyntaxException error) {
            return false;
        }
    }

    public static URI boardLink(String value) {
        try {
            URI uri = new URI(value == null ? "" : value.trim());
            if (uri.getRawPath() == null || !uri.getRawPath().matches("/board/[a-f0-9]{64}")
                    || uri.getRawQuery() != null || uri.getRawFragment() != null || !externalHttps(uri.toString())) {
                throw new IllegalArgumentException("请粘贴电脑端「连接手机」生成的 HTTPS 工作台链接");
            }
            String base = normalize(new URI(uri.getScheme(), uri.getRawAuthority(), "/", null, null).toString());
            return URI.create(base).resolve(uri.getRawPath());
        } catch (URISyntaxException error) {
            throw new IllegalArgumentException("工作台链接格式无效", error);
        }
    }

    public static String normalize(String value) {
        if (value == null) throw new IllegalArgumentException("请输入 HTTPS 服务端地址");
        try {
            URI uri = new URI(value.trim());
            if (!"https".equalsIgnoreCase(uri.getScheme()) || uri.getHost() == null
                    || uri.getRawUserInfo() != null || uri.getRawQuery() != null
                    || uri.getRawFragment() != null || uri.getPort() == 0 || uri.getPort() > 65535) {
                throw new IllegalArgumentException("地址必须为 HTTPS，不包含账号、查询参数或片段");
            }
            String path = uri.getRawPath();
            if (path != null && !path.isEmpty() && !"/".equals(path)) {
                throw new IllegalArgumentException("请输入服务根地址，不包含页面路径");
            }
            return new URI("https", null, uri.getHost().toLowerCase(java.util.Locale.ROOT),
                    uri.getPort() == 443 ? -1 : uri.getPort(), "/", null, null).toASCIIString();
        } catch (URISyntaxException error) {
            throw new IllegalArgumentException("服务地址格式无效", error);
        }
    }

    public static boolean sameOrigin(String endpoint, String candidate) {
        if (endpoint == null || candidate == null) return false;
        try {
            URI base = new URI(endpoint);
            URI target = new URI(candidate);
            if (target.getRawUserInfo() != null || base.getHost() == null || target.getHost() == null) {
                return false;
            }
            if (isLocalLoopback(endpoint)) {
                return isLocalLoopback(candidate) && base.getPort() == target.getPort();
            }
            return "https".equalsIgnoreCase(base.getScheme())
                    && "https".equalsIgnoreCase(target.getScheme())
                    && base.getHost().equalsIgnoreCase(target.getHost())
                    && port(base) == port(target);
        } catch (URISyntaxException error) {
            return false;
        }
    }

    public static boolean externalHttps(String candidate) {
        try {
            URI uri = new URI(candidate);
            return "https".equalsIgnoreCase(uri.getScheme()) && uri.getHost() != null
                    && uri.getRawUserInfo() == null && uri.getPort() != 0 && uri.getPort() <= 65535;
        } catch (URISyntaxException | NullPointerException error) {
            return false;
        }
    }

    private static int port(URI uri) { return uri.getPort() == -1 ? 443 : uri.getPort(); }
}
