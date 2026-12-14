package app.agentpark.mobile;

import android.graphics.Bitmap;
import android.net.http.SslError;
import android.webkit.SslErrorHandler;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebView;
import android.webkit.WebViewClient;

/** Navigation stays on either the active local loopback node or the chosen HTTPS portal; TLS errors fail closed. */
final class BoardWebViewClient extends WebViewClient {
    private final MainActivity activity;

    BoardWebViewClient(MainActivity activity) { this.activity = activity; }

    @Override public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
        return activity.bundledResponse(request);
    }

    @Override public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
        String url = request.getUrl().toString();
        if (activity.handleAppAction(request)) return true;
        if (EndpointPolicy.sameOrigin(activity.endpoint(), url)) return false;
        if (request.isForMainFrame() && EndpointPolicy.sameOrigin(activity.remoteEndpoint(), url)) {
            activity.openRemoteUrl(url);
            return true;
        }
        if (request.isForMainFrame()) activity.confirmExternal(url);
        return true;
    }

    @Override public void onPageStarted(WebView view, String url, Bitmap favicon) {
        activity.cancelPendingCapabilities();
        if (!EndpointPolicy.sameOrigin(activity.endpoint(), url)) {
            view.stopLoading();
            activity.showError("已阻止离开当前工作台源的页面跳转。请在菜单中切换本机或服务器地址。");
        }
    }

    @Override public void onReceivedSslError(WebView view, SslErrorHandler handler, SslError error) {
        handler.cancel();
        activity.showError("TLS 证书验证失败（" + error.getPrimaryError()
                + "）。请检查服务器证书及手机日期。");
    }

    @Override public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
        if (request.isForMainFrame()) {
            int code = error.getErrorCode();
            android.util.Log.w("AgentPark", "WebView " + code + ": " + error.getDescription());
            String description = switch (code) {
                case ERROR_HOST_LOOKUP -> "找不到服务器，请检查服务器地址和网络。";
                case ERROR_CONNECT, ERROR_IO -> activity.isLocalMode()
                        ? "本机 AgentPark 节点尚未就绪或已重启，请稍后刷新。"
                        : "无法连接服务器，请检查网络后重试。";
                case ERROR_TIMEOUT -> "服务器响应超时，请稍后重试。";
                case ERROR_FAILED_SSL_HANDSHAKE -> "安全连接失败，请检查服务器证书及手机日期。";
                case ERROR_BAD_URL, ERROR_UNSUPPORTED_SCHEME -> "服务器地址无效，请检查地址格式。";
                case ERROR_REDIRECT_LOOP -> "服务器重复跳转，请检查服务器设置。";
                default -> "页面加载失败，请稍后重试。";
            };
            activity.showError(description + "（错误码 " + code + "）");
        }
    }

    @Override public void onReceivedHttpError(WebView view, WebResourceRequest request,
                                               WebResourceResponse response) {
        if (!request.isForMainFrame()) return;
        int status = response.getStatusCode();
        String description = switch (status) {
            case 401 -> "登录已失效，请重新登录。";
            case 403 -> "当前账号没有权限打开此页面。";
            case 404 -> "找不到这个页面，请检查服务器地址。";
            case 429 -> "访问过于频繁，请稍后重试。";
            default -> status >= 500 ? "服务器暂时无法处理请求，请稍后重试。" : "服务器拒绝了页面请求，请重新打开。";
        };
        activity.showError(description + "（HTTP " + status + "）");
    }

    @Override public void onPageFinished(WebView view, String url) {
        android.webkit.CookieManager.getInstance().flush();
        activity.onPortalLoaded(url);
    }
}
