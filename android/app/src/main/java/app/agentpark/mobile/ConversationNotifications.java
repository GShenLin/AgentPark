package app.agentpark.mobile;

import android.Manifest;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Build;
import android.provider.Settings;
import android.webkit.WebMessage;
import android.webkit.WebMessagePort;
import android.webkit.WebView;
import org.json.JSONException;
import org.json.JSONObject;

/** The page can report conversation state only over a port delivered to the selected Board origin. */
final class ConversationNotifications {
    private static final String CHANNEL = "messages";
    private static final String OPEN = "app.agentpark.mobile.OPEN_CONVERSATION";
    static final String ROOM_NOTIFICATION_TITLE = "AgentPark-NewMessage";
    private final MainActivity activity;
    private final NotificationManager manager;
    private WebMessagePort receiver;

    ConversationNotifications(MainActivity activity) {
        this.activity = activity;
        manager = activity.getSystemService(NotificationManager.class);
        NotificationChannel channel = new NotificationChannel(CHANNEL, "聊天消息", NotificationManager.IMPORTANCE_DEFAULT);
        channel.setShowBadge(true);
        channel.setLockscreenVisibility(Notification.VISIBILITY_PRIVATE);
        manager.createNotificationChannel(channel);
    }

    void settings() {
        if (Build.VERSION.SDK_INT >= 33 && activity.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS)
                != PackageManager.PERMISSION_GRANTED && (!activity.getPreferences(0).getBoolean("askedNotifications", false)
                || activity.shouldShowRequestPermissionRationale(Manifest.permission.POST_NOTIFICATIONS))) {
            activity.getPreferences(0).edit().putBoolean("askedNotifications", true).apply();
            activity.requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS}, 307);
        } else {
            activity.startActivity(new Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS)
                    .putExtra(Settings.EXTRA_APP_PACKAGE, activity.getPackageName()));
        }
    }

    void clear() {
        for (android.service.notification.StatusBarNotification item : manager.getActiveNotifications()) {
            if (CHANNEL.equals(item.getNotification().getChannelId())) manager.cancel(item.getTag(), item.getId());
        }
    }

    void disconnect() {
        if (receiver != null) receiver.close();
        receiver = null;
    }

    void connect(WebView view, String url) {
        disconnect();
        Uri page = Uri.parse(url);
        String path = page.getPath();
        if (path == null || !activity.isTrusted(url)) return;
        boolean remoteBoard = !activity.isLocalMode() && path.matches("/board/[0-9a-f]{64}");
        boolean localWorkspace = activity.isLocalMode() && "/".equals(path);
        boolean workspace = remoteBoard || localWorkspace;
        if (!workspace && !"/".equals(path)) return;
        Uri board = page.buildUpon().clearQuery().fragment(null).build();
        WebMessagePort[] ports = view.createWebMessageChannel();
        receiver = ports[0];
        receiver.setWebMessageCallback(new WebMessagePort.WebMessageCallback() {
            @Override public void onMessage(WebMessagePort source, WebMessage message) {
                String currentUrl = view.getUrl();
                if (source != receiver || currentUrl == null || !activity.isTrusted(currentUrl)
                        || !path.equals(Uri.parse(currentUrl).getPath())) return;
                try {
                    JSONObject event = new JSONObject(message.getData());
                    if ("signedOut".equals(event.getString("kind"))) clear();
                    else if (workspace) apply(board, event);
                } catch (JSONException | IllegalArgumentException error) {
                    android.util.Log.w("AgentPark", "Invalid conversation notification", error);
                }
            }
        });
        view.postWebMessage(new WebMessage("agentpark:conversation-notifications", new WebMessagePort[]{ports[1]}),
                Uri.parse(activity.endpoint()));
    }

    private void apply(Uri board, JSONObject event) throws JSONException {
        Uri.Builder link = board.buildUpon();
        String kind = event.getString("kind");
        if ("session".equals(kind)) {
            for (String key : new String[]{"graph", "node", "session"})
                link.appendQueryParameter("mobile_" + key, required(event, key));
        } else if ("room".equals(kind)) {
            link.appendQueryParameter("mobile_room", required(event, "room"));
        } else throw new IllegalArgumentException("Unknown notification kind");
        Uri destination = link.build();
        String tag = destination.toString();
        int unread = event.getInt("unread");
        if (unread < 0) throw new IllegalArgumentException("Negative unread count");
        if (unread == 0) { manager.cancel(tag, 1); return; }
        if (!manager.areNotificationsEnabled() || (Build.VERSION.SDK_INT >= 33
                && activity.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED)) return;
        Intent intent = new Intent(activity, MainActivity.class).setAction(OPEN).setData(destination)
                .addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP | Intent.FLAG_ACTIVITY_SINGLE_TOP);
        PendingIntent open = PendingIntent.getActivity(activity, 0, intent, PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
        String title = "session".equals(kind) ? required(event, "title") : ROOM_NOTIFICATION_TITLE;
        String text = "session".equals(kind) ? "有新的 Agent 回复" : "有 " + unread + " 条未读消息";
        manager.notify(tag, 1, new Notification.Builder(activity, CHANNEL)
                .setSmallIcon(R.drawable.ic_chat_notification).setContentTitle(title).setContentText(text)
                .setCategory(Notification.CATEGORY_MESSAGE).setVisibility(Notification.VISIBILITY_PRIVATE)
                .setNumber(unread).setAutoCancel(true).setContentIntent(open).build());
    }

    private static String required(JSONObject data, String key) throws JSONException {
        String value = data.getString(key);
        if (value.isEmpty()) throw new IllegalArgumentException("Missing " + key);
        return value;
    }

    String destination(Intent intent) {
        if (!OPEN.equals(intent.getAction()) || intent.getData() == null) return null;
        Uri url = intent.getData();
        String encodedPath = url.getEncodedPath();
        if (encodedPath == null || url.getFragment() != null) return null;
        boolean remoteBoard = EndpointPolicy.sameOrigin(activity.remoteEndpoint(), url.toString())
                && encodedPath.matches("/board/[0-9a-f]{64}");
        boolean localBoard = activity.isLocalMode()
                && EndpointPolicy.sameOrigin(activity.endpoint(), url.toString())
                && "/".equals(encodedPath);
        if (!remoteBoard && !localBoard) return null;
        java.util.Set<String> keys = url.getQueryParameterNames();
        if (!(keys.equals(java.util.Collections.singleton("mobile_room"))
                || keys.equals(new java.util.HashSet<>(java.util.Arrays.asList("mobile_graph", "mobile_node", "mobile_session"))))) return null;
        for (String key : keys) if (url.getQueryParameters(key).size() != 1 || url.getQueryParameter(key).isEmpty()) return null;
        return url.toString();
    }
}
