package app.agentpark.mobile;

import android.app.Activity;
import android.graphics.Color;
import android.text.SpannableString;
import android.text.Spanned;
import android.text.style.ForegroundColorSpan;
import android.view.Gravity;
import android.view.View;
import android.webkit.CookieManager;
import android.webkit.ServiceWorkerClient;
import android.webkit.ServiceWorkerController;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.widget.Button;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.PopupMenu;
import android.widget.ProgressBar;
import android.widget.TextView;

/** Builds the native recovery toolbar, boot/error banners, progress bar, and WebView container. */
final class MainActivityViews {
    final View root;
    final View recoveryToolbar;
    final ProgressBar progress;
    final TextView bootBanner;
    final TextView error;
    final WebView web;

    MainActivityViews(Activity activity, View.OnClickListener onActionsClick) {
        LinearLayout container = new LinearLayout(activity);
        container.setOrientation(LinearLayout.VERTICAL);
        container.setBackgroundColor(Color.WHITE);

        LinearLayout toolbar = new LinearLayout(activity);
        toolbar.setPadding(dp(activity, 14), 0, dp(activity, 8), 0);
        toolbar.setGravity(Gravity.CENTER_VERTICAL);

        ImageView brand = new ImageView(activity);
        brand.setImageResource(R.drawable.agentpark_brand);
        toolbar.addView(brand, new LinearLayout.LayoutParams(dp(activity, 26), dp(activity, 26)));

        TextView title = new TextView(activity);
        title.setText(R.string.app_name);
        title.setGravity(Gravity.CENTER_VERTICAL);
        title.setPaddingRelative(dp(activity, 8), 0, 0, 0);
        title.setTextSize(16);
        title.setTextColor(Color.rgb(23, 23, 23));
        toolbar.addView(title, new LinearLayout.LayoutParams(0, dp(activity, 48), 1));

        Button more = new Button(activity, null, android.R.attr.borderlessButtonStyle);
        more.setText("⋮");
        more.setTextSize(21);
        more.setContentDescription("我的");
        more.setPadding(0, 0, 0, 0);
        more.setOnClickListener(onActionsClick);
        toolbar.addView(more, new LinearLayout.LayoutParams(dp(activity, 48), dp(activity, 48)));
        container.addView(toolbar);

        ProgressBar progressBar = new ProgressBar(activity, null, android.R.attr.progressBarStyleHorizontal);
        container.addView(progressBar, new LinearLayout.LayoutParams(-1, dp(activity, 3)));

        TextView boot = new TextView(activity);
        boot.setTextColor(Color.rgb(30, 41, 59));
        boot.setBackgroundColor(Color.rgb(241, 245, 249));
        boot.setPadding(dp(activity, 16), dp(activity, 18), dp(activity, 16), dp(activity, 18));
        boot.setTextSize(15);
        boot.setVisibility(View.GONE);
        container.addView(boot);

        TextView errorView = new TextView(activity);
        errorView.setTextColor(Color.rgb(153, 27, 27));
        errorView.setBackgroundColor(Color.rgb(254, 242, 242));
        errorView.setPadding(dp(activity, 16), dp(activity, 16), dp(activity, 16), dp(activity, 16));
        errorView.setVisibility(View.GONE);
        container.addView(errorView);

        WebView webView = new WebView(activity);
        container.addView(webView, new LinearLayout.LayoutParams(-1, 0, 1));

        this.root = container;
        this.recoveryToolbar = toolbar;
        this.progress = progressBar;
        this.bootBanner = boot;
        this.error = errorView;
        this.web = webView;
    }

    static int dp(Activity activity, int value) {
        return Math.round(value * activity.getResources().getDisplayMetrics().density);
    }

    static WebCapabilities configureWebView(MainActivity activity, WebView web) {
        WebSettings settings = web.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(true); // user-selected SAF attachments only
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        settings.setMediaPlaybackRequiresUserGesture(true);
        settings.setJavaScriptCanOpenWindowsAutomatically(false);
        settings.setSupportMultipleWindows(true);
        settings.setSafeBrowsingEnabled(true);
        settings.setUserAgentString(settings.getUserAgentString() + " AgentParkAndroid/" + BuildConfig.VERSION_NAME
                + " AgentParkNotifications/1 AgentParkPhoneBinding/1");
        CookieManager.getInstance().setAcceptCookie(true);
        CookieManager.getInstance().setAcceptThirdPartyCookies(web, false);
        WebView.setWebContentsDebuggingEnabled(BuildConfig.DEBUG);
        WebCapabilities capabilities = new WebCapabilities(activity);
        web.setWebChromeClient(capabilities);
        web.setWebViewClient(new BoardWebViewClient(activity));
        ServiceWorkerController.getInstance().setServiceWorkerClient(new ServiceWorkerClient() {
            @Override public WebResourceResponse shouldInterceptRequest(WebResourceRequest request) {
                return activity.bundledResponse(request);
            }
        });
        web.setDownloadListener((url, agent, disposition, mime, length) -> activity.confirmExternal(url));
        return capabilities;
    }

    static void showActionsMenu(
            Activity activity, View anchor, boolean hasUpdate,
            Runnable onLocal, Runnable onRemote, Runnable onRuntimeStatus,
            Runnable onBoardLink, Runnable onRefresh, Runnable onServer, Runnable onUpdate) {
        PopupMenu menu = new PopupMenu(activity, anchor, Gravity.END);
        menu.getMenu().add("本机工作台（手机独立节点）").setOnMenuItemClickListener(item -> { onLocal.run(); return true; });
        menu.getMenu().add("远程设备中心（连接电脑）").setOnMenuItemClickListener(item -> { onRemote.run(); return true; });
        menu.getMenu().add("手机节点状态 / 重启").setOnMenuItemClickListener(item -> { onRuntimeStatus.run(); return true; });
        menu.getMenu().add("打开电脑工作台链接").setOnMenuItemClickListener(item -> { onBoardLink.run(); return true; });
        menu.getMenu().add("刷新").setOnMenuItemClickListener(item -> { onRefresh.run(); return true; });
        menu.getMenu().add("服务器").setOnMenuItemClickListener(item -> { onServer.run(); return true; });
        menu.getMenu().add(versionMenuTitle(hasUpdate)).setOnMenuItemClickListener(item -> { onUpdate.run(); return true; });
        menu.show();
    }

    private static CharSequence versionMenuTitle(boolean hasUpdate) {
        String title = "当前版本 " + BuildConfig.VERSION_NAME;
        if (!hasUpdate) return title;
        SpannableString available = new SpannableString(title + "  ●");
        available.setSpan(new ForegroundColorSpan(Color.rgb(220, 38, 38)), available.length() - 1,
                available.length(), Spanned.SPAN_EXCLUSIVE_EXCLUSIVE);
        return available;
    }
}
