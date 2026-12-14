package app.agentpark.mobile;

import android.Manifest;
import android.app.Activity;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.view.View;
import android.webkit.CookieManager;
import android.webkit.WebBackForwardList;
import android.webkit.WebResourceRequest;
import android.webkit.WebView;
import android.widget.ProgressBar;
import android.widget.TextView;
import android.widget.Toast;
import android.window.OnBackInvokedCallback;
import android.window.OnBackInvokedDispatcher;
import app.agentpark.mobile.runtime.AgentParkRuntimeService;
import app.agentpark.mobile.runtime.RuntimeState;
import java.util.Objects;
import org.json.JSONObject;

/**
 * Dual-mode Android host: runs a standalone embedded AgentPark node locally in a Foreground Service
 * while preserving seamless switching to remote computers through the cloud device portal.
 */
public final class MainActivity extends Activity implements AgentParkRuntimeService.StateListener {
    private static final int NOTIFICATION_PERMISSION_REQUEST = 42;
    private static final String PREF_SERVER = "server";
    private static final String PREF_MODE = "workspace_mode";
    private static final String MODE_LOCAL = "local";
    private static final String MODE_REMOTE = "remote";
    private static final String STATE_ENDPOINT = "active_endpoint";
    private static final String DEVICES_QUERY = "?devices=1";

    private WebView web;
    private WebCapabilities capabilities;
    private TextView error;
    private TextView bootBanner;
    private ProgressBar progress;
    private View recoveryToolbar;
    private volatile String remoteServer;
    private volatile String activeEndpoint;
    private volatile boolean localMode = true;
    private volatile RuntimeState runtimeState = RuntimeState.stopped();
    private boolean localPageLoaded;
    private boolean clearHistoryOnLoad;
    private AndroidUpdates updates;
    private ConversationNotifications notifications;
    private final PhoneAccountBinding phoneBinding = new PhoneAccountBinding();
    private OnBackInvokedCallback backCallback;
    private boolean dispatchingBack;

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        SharedPreferences preferences = getPreferences(MODE_PRIVATE);
        String savedServer = preferences.getString(PREF_SERVER, null);
        remoteServer = savedServer == null ? null : EndpointPolicy.normalize(savedServer);
        localMode = remoteServer == null || !MODE_REMOTE.equals(preferences.getString(PREF_MODE, MODE_LOCAL));
        runtimeState = AgentParkRuntimeService.currentState();
        if (!localMode) activeEndpoint = remoteServer;
        else if (runtimeState.isRunning()) activeEndpoint = EndpointPolicy.localLoopback(runtimeState.port);
        updates = new AndroidUpdates(this);
        notifications = new ConversationNotifications(this);
        buildLayout();
        configureWebView();
        requestNotificationPermissionIfNeeded();
        if (Build.VERSION.SDK_INT >= 33) {
            backCallback = this::returnToPreviousPage;
            getOnBackInvokedDispatcher().registerOnBackInvokedCallback(
                    OnBackInvokedDispatcher.PRIORITY_DEFAULT, backCallback);
        }
        AgentParkRuntimeService.addListener(this);
        AgentParkRuntimeService.ensureStarted(this);
        if (state == null) {
            String destination = notifications.destination(getIntent());
            if (destination != null) {
                openNotificationDestination(destination);
            } else if (!localMode) {
                openRemoteUrl(remoteServer);
            } else {
                showLocalBooting("正在启动手机本机 AgentPark 节点…");
            }
            if (destination == null) handleSharedLink(getIntent());
        } else if (localMode) {
            showLocalBooting("正在恢复手机本机 AgentPark 节点…");
        } else if (!remoteServer.equals(state.getString(STATE_ENDPOINT)) || web.restoreState(state) == null) {
            openRemoteUrl(remoteServer);
        }
    }

    private void openNotificationDestination(String destination) {
        if (EndpointPolicy.sameOrigin(remoteServer, destination)) {
            openRemoteUrl(destination);
            return;
        }
        capabilities.cancelPending();
        notifications.disconnect();
        web.stopLoading();
        boolean switched = !localMode;
        localMode = true;
        getPreferences(MODE_PRIVATE).edit().putString(PREF_MODE, MODE_LOCAL).apply();
        clearHistoryOnLoad |= switched;
        RuntimeState current = runtimeState;
        if (current.isRunning() && EndpointPolicy.sameOrigin(EndpointPolicy.localLoopback(current.port), destination)) {
            activeEndpoint = EndpointPolicy.localLoopback(current.port);
            localPageLoaded = true;
            bootBanner.setVisibility(View.GONE);
            resetError();
            web.loadUrl(destination);
        } else {
            openLocalWorkspace();
        }
    }

    private void requestNotificationPermissionIfNeeded() {
        if (Build.VERSION.SDK_INT >= 33
                && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS}, NOTIFICATION_PERMISSION_REQUEST);
        }
    }

    @Override public void onRuntimeStateChanged(RuntimeState state) {
        runtimeState = state;
        phoneBinding.onRuntimeStateChanged(this, web, state);
        if (!localMode) publishAppUpdateAvailability();
        if (state.isRunning()) {
            String localOrigin = EndpointPolicy.localLoopback(state.port);
            if (localMode) {
                boolean originChanged = !localOrigin.equals(activeEndpoint);
                activeEndpoint = localOrigin;
                if (!localPageLoaded || originChanged) {
                    localPageLoaded = true;
                    bootBanner.setVisibility(View.GONE);
                    resetError();
                    clearHistoryOnLoad |= originChanged;
                    web.loadUrl(localOrigin);
                }
            }
            return;
        }
        if (!localMode) return;
        activeEndpoint = null;
        localPageLoaded = false;
        if (state.phase == RuntimeState.Phase.STARTING) {
            showLocalBooting("正在启动手机本机 AgentPark 节点…");
        } else if (state.phase == RuntimeState.Phase.ERROR) {
            bootBanner.setVisibility(View.GONE);
            showError("本机节点启动失败：" + state.error);
        } else {
            showLocalBooting("本机节点已停止，正在重新启动…");
        }
    }

    @Override protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        String destination = notifications.destination(intent);
        if (destination != null) openNotificationDestination(destination);
        else handleSharedLink(intent);
    }

    private void handleSharedLink(Intent intent) {
        if (!Intent.ACTION_SEND.equals(intent.getAction()) || !"text/plain".equals(intent.getType())) return;
        try {
            showBoardLink(EndpointPolicy.boardLink(intent.getStringExtra(Intent.EXTRA_TEXT)).toASCIIString());
        } catch (IllegalArgumentException invalid) {
            Toast.makeText(this, invalid.getMessage(), Toast.LENGTH_LONG).show();
        }
    }

    private void buildLayout() {
        MainActivityViews views = new MainActivityViews(this, this::showActions);
        recoveryToolbar = views.recoveryToolbar;
        progress = views.progress;
        bootBanner = views.bootBanner;
        error = views.error;
        web = views.web;
        setContentView(views.root);
    }

    private void showActions(View anchor) {
        MainActivityViews.showActionsMenu(
                this, anchor, updates.hasUpdate(),
                this::openLocalWorkspace,
                () -> openRemotePortal(DEVICES_QUERY),
                () -> RuntimeStatusDialog.show(this, runtimeState, this::openLocalWorkspace),
                () -> showBoardLink(""),
                this::refreshCurrentPage,
                () -> showServerSettings(DEVICES_QUERY),
                () -> updates.check(true));
    }

    private void refreshCurrentPage() {
        resetError();
        if (localMode && !runtimeState.isRunning()) {
            AgentParkRuntimeService.ensureStarted(this);
            showLocalBooting("正在启动手机本机 AgentPark 节点…");
        } else {
            web.reload();
        }
    }

    private void configureWebView() {
        capabilities = MainActivityViews.configureWebView(this, web);
    }

    void openLocalWorkspace() {
        capabilities.cancelPending();
        notifications.disconnect();
        web.stopLoading();
        boolean switched = !localMode;
        localMode = true;
        getPreferences(MODE_PRIVATE).edit().putString(PREF_MODE, MODE_LOCAL).apply();
        clearHistoryOnLoad |= switched;
        RuntimeState current = runtimeState;
        if (current.isRunning()) {
            String localOrigin = EndpointPolicy.localLoopback(current.port);
            activeEndpoint = localOrigin;
            localPageLoaded = true;
            bootBanner.setVisibility(View.GONE);
            resetError();
            web.loadUrl(localOrigin);
        } else {
            activeEndpoint = null;
            localPageLoaded = false;
            AgentParkRuntimeService.ensureStarted(this);
            showLocalBooting("正在启动手机本机 AgentPark 节点…");
        }
    }

    void openRemoteUrl(String destination) {
        if (!EndpointPolicy.sameOrigin(remoteServer, destination)) {
            throw new IllegalArgumentException("地址不属于已配置的远程设备中心");
        }
        connectRemote(remoteServer, destination);
    }

    private void openRemotePortal(String query) {
        if (remoteServer == null) showServerSettings(query);
        else openRemoteUrl(remoteServer + query);
    }

    private void showLocalBooting(String message) {
        error.setVisibility(View.GONE);
        bootBanner.setText(message);
        bootBanner.setVisibility(View.VISIBLE);
        web.setVisibility(View.GONE);
        progress.setVisibility(View.VISIBLE);
        progress.setIndeterminate(true);
        recoveryToolbar.setVisibility(View.VISIBLE);
    }

    private void resetError() {
        error.setVisibility(View.GONE);
        bootBanner.setVisibility(View.GONE);
        progress.setIndeterminate(false);
        web.setVisibility(View.VISIBLE);
    }

    void showError(String message) {
        bootBanner.setVisibility(View.GONE);
        error.setText(getString(R.string.load_error, message));
        error.setVisibility(View.VISIBLE);
        web.setVisibility(View.GONE);
        progress.setIndeterminate(false);
        progress.setVisibility(View.INVISIBLE);
        recoveryToolbar.setVisibility(View.VISIBLE);
    }

    void onPortalLoaded(String url) {
        if (isTrusted(url)) {
            notifications.connect(web, url);
            phoneBinding.connect(this, web, url);
            publishAppUpdateAvailability();
            recoveryToolbar.setVisibility(localMode ? View.GONE : View.VISIBLE);
            if (clearHistoryOnLoad) {
                web.clearHistory();
                clearHistoryOnLoad = false;
            }
        }
    }

    void publishAppUpdateAvailability() {
        if (!isTrusted(web.getUrl())) return;
        String endpoint = activeEndpoint;
        String origin = JSONObject.quote(endpoint.substring(0, endpoint.length() - 1));
        String status = JSONObject.quote(updates.status());
        String mode = JSONObject.quote(localMode ? MODE_LOCAL : MODE_REMOTE);
        String localPeer = JSONObject.quote(runtimeState.peerId);
        // Publish status attributes without exposing any native action to page scripts.
        web.evaluateJavascript("if (location.origin === " + origin + " && document.documentElement) {"
                + "document.documentElement.toggleAttribute('data-agentpark-android-update', " + updates.hasUpdate() + ");"
                + "document.documentElement.setAttribute('data-agentpark-android-update-status', " + status + ");"
                + "document.documentElement.setAttribute('data-agentpark-android-mode', " + mode + ");"
                + "document.documentElement.setAttribute('data-agentpark-local-peer', " + localPeer + ");}", null);
    }

    boolean handleAppAction(WebResourceRequest request) {
        Uri url = request.getUrl();
        if (!request.isForMainFrame() || !request.hasGesture() || request.isRedirect()
                || !"GET".equals(request.getMethod()) || !isTrusted(url.toString())
                || url.getEncodedQuery() != null || url.getEncodedFragment() != null) return false;
        switch (url.getEncodedPath()) {
            case "/__agentpark_android__/local-workspace":
                openLocalWorkspace();
                return true;
            case "/__agentpark_android__/remote-portal":
                openRemotePortal(DEVICES_QUERY);
                return true;
            case "/__agentpark_android__/switch-account":
                openRemotePortal("?auth=switch");
                return true;
            case "/__agentpark_android__/runtime-status":
                RuntimeStatusDialog.show(this, runtimeState, this::openLocalWorkspace);
                return true;
            case "/__agentpark_android__/board-link":
                showBoardLink("");
                return true;
            case "/__agentpark_android__/server":
                showServerSettings(DEVICES_QUERY);
                return true;
            case "/__agentpark_android__/notifications":
                notifications.settings();
                return true;
            case "/__agentpark_android__/update":
                updates.check(true);
                return true;
            default:
                return false;
        }
    }

    void setLoadProgress(int value) {
        if (bootBanner.getVisibility() == View.VISIBLE) return;
        progress.setIndeterminate(false);
        progress.setProgress(value);
        progress.setVisibility(value < 100 && error.getVisibility() != View.VISIBLE ? View.VISIBLE : View.INVISIBLE);
    }

    String endpoint() { return activeEndpoint; }

    String remoteEndpoint() { return remoteServer; }

    boolean isLocalMode() { return localMode; }

    boolean isTrusted(String origin) {
        return error.getVisibility() != View.VISIBLE
                && EndpointPolicy.sameOrigin(activeEndpoint, origin)
                && EndpointPolicy.sameOrigin(activeEndpoint, web.getUrl());
    }

    void cancelPendingCapabilities() { capabilities.cancelPending(); notifications.disconnect(); phoneBinding.disconnect(); }

    private void connectRemote(String nextServer, String destination) {
        capabilities.cancelPending();
        notifications.disconnect();
        web.stopLoading();
        boolean serverChanged = !Objects.equals(remoteServer, nextServer);
        clearHistoryOnLoad |= localMode || serverChanged;
        if (serverChanged) notifications.clear();
        localMode = false;
        localPageLoaded = false;
        remoteServer = nextServer;
        activeEndpoint = nextServer;
        getPreferences(MODE_PRIVATE).edit()
                .putString(PREF_SERVER, remoteServer)
                .putString(PREF_MODE, MODE_REMOTE)
                .apply();
        resetError();
        web.loadUrl(destination);
    }

    private void showBoardLink(String initialValue) { NativeDialogs.showBoardLink(this, initialValue, this::connectRemote); }

    private void showServerSettings(String query) {
        NativeDialogs.showServerSettings(this, remoteServer, updates.status(),
                MainActivityViews.dp(this, 20), MainActivityViews.dp(this, 8),
                server -> connectRemote(server, server + query));
    }

    void confirmExternal(String url) { NativeDialogs.confirmExternal(this, url); }

    @Override public void onBackPressed() { returnToPreviousPage(); }

    private void returnToPreviousPage() {
        if (dispatchingBack || isFinishing() || isDestroyed()) return;
        String url = web.getUrl();
        if (!isTrusted(url)) return;
        dispatchingBack = true;
        web.evaluateJavascript("!window.dispatchEvent(new Event('agentpark:android-back', {cancelable:true}))", handled -> {
            dispatchingBack = false;
            if (isFinishing() || isDestroyed() || !url.equals(web.getUrl()) || "true".equals(handled)) return;
            WebBackForwardList history = web.copyBackForwardList();
            int previous = history.getCurrentIndex() - 1;
            if (previous >= 0 && EndpointPolicy.sameOrigin(activeEndpoint, history.getItemAtIndex(previous).getUrl())) {
                web.goBack();
            }
        });
    }

    @Override public void onRequestPermissionsResult(int code, String[] permissions, int[] results) {
        super.onRequestPermissionsResult(code, permissions, results);
        if (code == WebCapabilities.MEDIA_REQUEST) capabilities.finishMedia();
    }

    @Override protected void onActivityResult(int request, int result, Intent data) {
        super.onActivityResult(request, result, data);
        if (request == WebCapabilities.FILE_REQUEST) capabilities.finishFiles(result, data);
    }

    @Override protected void onSaveInstanceState(Bundle state) {
        state.putString(STATE_ENDPOINT, activeEndpoint);
        web.saveState(state);
        super.onSaveInstanceState(state);
    }

    @Override protected void onPause() {
        updates.pause();
        CookieManager.getInstance().flush();
        web.onPause();
        super.onPause();
    }

    @Override protected void onResume() { super.onResume(); web.onResume(); updates.resume(); }

    @Override protected void onDestroy() {
        AgentParkRuntimeService.removeListener(this);
        if (Build.VERSION.SDK_INT >= 33 && backCallback != null) {
            getOnBackInvokedDispatcher().unregisterOnBackInvokedCallback(backCallback);
        }
        notifications.disconnect();
        updates.close();
        phoneBinding.close();
        capabilities.cancelPending();
        web.stopLoading();
        ((android.view.ViewGroup) web.getParent()).removeView(web);
        web.destroy();
        super.onDestroy();
    }
}
