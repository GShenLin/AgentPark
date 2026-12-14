package app.agentpark.mobile.runtime;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.os.Build;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.util.Log;
import app.agentpark.mobile.MainActivity;
import app.agentpark.mobile.R;
import com.chaquo.python.PyObject;
import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;
import java.io.File;
import java.util.concurrent.CopyOnWriteArraySet;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * Foreground service hosting the standalone AgentPark Python backend on Android.
 * Keeps local Agents, Device Chat, and P2P peer connections alive while backgrounded.
 */
public final class AgentParkRuntimeService extends Service {
    public interface StateListener {
        void onRuntimeStateChanged(RuntimeState state);
    }

    private static final String TAG = "AgentParkRuntime";
    private static final String CHANNEL_ID = "agentpark_runtime";
    private static final int NOTIFICATION_ID = 4101;
    private static final String ACTION_START = "app.agentpark.mobile.action.RUNTIME_START";
    private static final String ACTION_RESTART = "app.agentpark.mobile.action.RUNTIME_RESTART";
    private static final String ACTION_STOP = "app.agentpark.mobile.action.RUNTIME_STOP";
    private static final int DEFAULT_PORT = 8766;

    private static final Handler MAIN = new Handler(Looper.getMainLooper());
    private static final CopyOnWriteArraySet<StateListener> LISTENERS = new CopyOnWriteArraySet<>();
    private static volatile RuntimeState currentState = RuntimeState.stopped();

    private final ExecutorService executor = Executors.newSingleThreadExecutor(r -> {
        Thread t = new Thread(r, "agentpark-runtime-host");
        t.setDaemon(true);
        return t;
    });
    private AndroidHttpBridge httpBridge;
    private AndroidRtcBridge rtcBridge;

    public static RuntimeState currentState() {
        return currentState;
    }

    public static void addListener(StateListener listener) {
        LISTENERS.add(listener);
        RuntimeState snapshot = currentState;
        MAIN.post(() -> listener.onRuntimeStateChanged(snapshot));
    }

    public static void removeListener(StateListener listener) {
        LISTENERS.remove(listener);
    }

    public static void ensureStarted(Context context) {
        dispatchAction(context, ACTION_START);
    }

    public static void requestRestart(Context context) {
        dispatchAction(context, ACTION_RESTART);
    }

    public static void requestStop(Context context) {
        Intent intent = new Intent(context.getApplicationContext(), AgentParkRuntimeService.class);
        intent.setAction(ACTION_STOP);
        context.getApplicationContext().startService(intent);
    }

    private static void dispatchAction(Context context, String action) {
        Context app = context.getApplicationContext();
        Intent intent = new Intent(app, AgentParkRuntimeService.class);
        intent.setAction(action);
        app.startForegroundService(intent);
    }

    @Override public void onCreate() {
        super.onCreate();
        ensureNotificationChannel();
    }

    @Override public int onStartCommand(Intent intent, int flags, int startId) {
        String action = intent == null ? ACTION_START : intent.getAction();
        if (ACTION_STOP.equals(action)) {
            executor.execute(this::stopRuntimeAndSelf);
            return START_NOT_STICKY;
        }
        promoteForeground(getString(R.string.runtime_notification_starting));
        if (ACTION_RESTART.equals(action)) {
            executor.execute(() -> {
                stopPythonRuntimeOnly();
                startPythonRuntime();
            });
        } else {
            executor.execute(this::startPythonRuntime);
        }
        return START_STICKY;
    }

    @Override public IBinder onBind(Intent intent) {
        return null;
    }

    @Override public void onDestroy() {
        executor.execute(() -> {
            stopPythonRuntimeOnly();
            if (rtcBridge != null) {
                rtcBridge.dispose();
                rtcBridge = null;
            }
        });
        executor.shutdown();
        publishState(RuntimeState.stopped());
        super.onDestroy();
    }

    private void startPythonRuntime() {
        if (currentState.isRunning()) {
            refreshStatusFromPython();
            return;
        }
        String deviceName = defaultDeviceName();
        publishState(RuntimeState.starting(deviceName));
        updateNotification(getString(R.string.runtime_notification_starting));
        try {
            File resourceDir = RuntimeAssetExtractor.ensureExtracted(this);
            File workspaceDir = new File(getFilesDir(), "workspace");
            if (!workspaceDir.exists() && !workspaceDir.mkdirs()) {
                throw new IllegalStateException("无法创建工作区目录：" + workspaceDir.getAbsolutePath());
            }
            if (!Python.isStarted()) {
                Python.start(new AndroidPlatform(getApplicationContext()));
            }
            if (httpBridge == null) {
                httpBridge = new AndroidHttpBridge();
            }
            if (rtcBridge == null) {
                rtcBridge = new AndroidRtcBridge(getApplicationContext());
            }
            Python py = Python.getInstance();
            PyObject module = py.getModule("src.android_runtime");
            Runnable restartHook = () -> requestRestart(getApplicationContext());
            String statusJson = module.callAttr(
                    "start_runtime",
                    workspaceDir.getAbsolutePath(),
                    resourceDir.getAbsolutePath(),
                    deviceName,
                    DEFAULT_PORT,
                    httpBridge,
                    rtcBridge,
                    restartHook
            ).toString();
            RuntimeState next = RuntimeState.fromJson(statusJson);
            publishState(next);
            if (next.isRunning()) {
                updateNotification(getString(R.string.runtime_notification_running, next.port));
            } else {
                updateNotification(getString(R.string.runtime_notification_error));
            }
        } catch (Throwable error) {
            Log.e(TAG, "Failed to start embedded Android AgentPark runtime", error);
            String message = error.getMessage() == null ? error.toString() : error.getMessage();
            publishState(RuntimeState.failed(message));
            updateNotification(getString(R.string.runtime_notification_error));
        }
    }

    private void refreshStatusFromPython() {
        try {
            if (!Python.isStarted()) return;
            String json = Python.getInstance().getModule("src.android_runtime")
                    .callAttr("runtime_status").toString();
            RuntimeState next = RuntimeState.fromJson(json);
            publishState(next);
            if (next.isRunning()) {
                updateNotification(getString(R.string.runtime_notification_running, next.port));
            }
        } catch (Throwable ignored) {}
    }

    private void stopPythonRuntimeOnly() {
        try {
            if (Python.isStarted()) {
                Python.getInstance().getModule("src.android_runtime").callAttr("stop_runtime");
            }
        } catch (Throwable error) {
            Log.w(TAG, "Error stopping embedded runtime", error);
        }
        publishState(RuntimeState.stopped());
    }

    private void stopRuntimeAndSelf() {
        stopPythonRuntimeOnly();
        stopForeground(STOP_FOREGROUND_REMOVE);
        stopSelf();
    }

    private void promoteForeground(String text) {
        Notification notification = buildNotification(text);
        if (Build.VERSION.SDK_INT >= 29) {
            startForeground(NOTIFICATION_ID, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC);
        } else {
            startForeground(NOTIFICATION_ID, notification);
        }
    }

    private void updateNotification(String text) {
        NotificationManager manager = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        if (manager != null) {
            manager.notify(NOTIFICATION_ID, buildNotification(text));
        }
    }

    private Notification buildNotification(String contentText) {
        Intent openIntent = new Intent(this, MainActivity.class);
        openIntent.addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        PendingIntent openPending = PendingIntent.getActivity(
                this, 0, openIntent, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);

        Intent stopIntent = new Intent(this, AgentParkRuntimeService.class);
        stopIntent.setAction(ACTION_STOP);
        PendingIntent stopPending = PendingIntent.getService(
                this, 1, stopIntent, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);

        return new Notification.Builder(this, CHANNEL_ID)
                .setSmallIcon(R.drawable.agentpark_brand)
                .setContentTitle(getString(R.string.app_name))
                .setContentText(contentText)
                .setOngoing(true)
                .setContentIntent(openPending)
                .addAction(new Notification.Action.Builder(null, "停止后台节点", stopPending).build())
                .build();
    }

    private void ensureNotificationChannel() {
        NotificationManager manager = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        if (manager == null) return;
        NotificationChannel channel = new NotificationChannel(
                CHANNEL_ID,
                getString(R.string.runtime_notification_channel),
                NotificationManager.IMPORTANCE_LOW);
        channel.setShowBadge(false);
        manager.createNotificationChannel(channel);
    }

    private static String defaultDeviceName() {
        String manufacturer = Build.MANUFACTURER == null ? "" : Build.MANUFACTURER.trim();
        String model = Build.MODEL == null ? "" : Build.MODEL.trim();
        if (model.isEmpty()) return "Android AgentPark";
        if (!manufacturer.isEmpty() && !model.toLowerCase(java.util.Locale.ROOT)
                .startsWith(manufacturer.toLowerCase(java.util.Locale.ROOT))) {
            return (manufacturer + " " + model).trim();
        }
        return model;
    }

    private static void publishState(RuntimeState state) {
        currentState = state;
        for (StateListener listener : LISTENERS) {
            MAIN.post(() -> listener.onRuntimeStateChanged(state));
        }
    }
}
