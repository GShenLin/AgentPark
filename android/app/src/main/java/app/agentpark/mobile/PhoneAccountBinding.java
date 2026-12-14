package app.agentpark.mobile;

import android.net.Uri;
import android.webkit.WebMessage;
import android.webkit.WebMessagePort;
import android.webkit.WebView;
import app.agentpark.mobile.runtime.AgentParkRuntimeService;
import app.agentpark.mobile.runtime.RuntimeState;
import com.chaquo.python.Python;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/** Hand the personal account portal a single-use proof from this installation. */
final class PhoneAccountBinding {
    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private WebMessagePort receiver;
    private String waitingPage;

    void connect(MainActivity activity, WebView view, String url) {
        disconnect();
        Uri page = Uri.parse(url);
        if (activity.isLocalMode() || !activity.isTrusted(url) || !"/".equals(page.getPath())
                || (page.getPort() != -1 && page.getPort() != 443)) return;
        RuntimeState state = AgentParkRuntimeService.currentState();
        if (!state.isRunning() && state.phase != RuntimeState.Phase.ERROR) {
            waitingPage = url;
            return;
        }
        String server = BundledPortal.isBundledOrigin(url)
                ? Uri.parse(EndpointPolicy.DEFAULT_URL).getHost() : page.getHost();
        WebMessagePort[] ports = view.createWebMessageChannel();
        receiver = ports[0];
        receiver.setWebMessageCallback(new WebMessagePort.WebMessageCallback() {
            private boolean working;

            @Override public void onMessage(WebMessagePort port, WebMessage request) {
                if (working || port != receiver || !"bind".equals(request.getData())
                        || !activity.isTrusted(url) || !"/".equals(Uri.parse(view.getUrl()).getPath())) return;
                working = true;
                worker.execute(() -> {
                    String result;
                    try {
                        if (!Python.isStarted()) throw new IllegalStateException("手机节点尚未就绪。");
                        result = Python.getInstance().getModule("src.android_runtime")
                                .callAttr("phone_binding_code", server).toString();
                    } catch (RuntimeException failure) {
                        result = "error:" + failure.getMessage();
                    }
                    String reply = result;
                    activity.runOnUiThread(() -> {
                        working = false;
                        if (port == receiver && activity.isTrusted(url) && "/".equals(Uri.parse(view.getUrl()).getPath()))
                            port.postMessage(new WebMessage(reply));
                    });
                });
            }
        });
        view.postWebMessage(new WebMessage("agentpark:phone-account-binding", new WebMessagePort[]{ports[1]}),
                Uri.parse(activity.remoteEndpoint()));
    }

    void disconnect() {
        waitingPage = null;
        if (receiver != null) receiver.close();
        receiver = null;
    }

    void onRuntimeStateChanged(MainActivity activity, WebView view, RuntimeState state) {
        if (waitingPage != null && (state.isRunning() || state.phase == RuntimeState.Phase.ERROR))
            connect(activity, view, waitingPage);
    }

    void close() {
        disconnect();
        worker.shutdownNow();
    }
}
