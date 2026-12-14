package app.agentpark.mobile;

import android.app.AlertDialog;
import android.app.DownloadManager;
import android.content.Intent;
import android.content.SharedPreferences;
import android.database.Cursor;
import android.net.Uri;
import android.os.Handler;
import android.os.Looper;
import android.provider.Settings;
import java.io.InputStream;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/** DownloadManager owns HTTPS transfers and keeps them alive while the Activity is away. */
final class AndroidUpdates {
    private static final String ID = "downloadId", RELEASE = "release", HANDED_OFF = "installerDownloadId";
    private static final String AVAILABLE_VERSION = "availableVersionCode";
    private static final String CHANNEL = "signerSha256";
    private static final String INSTALLED_VERSION = "installedVersionCode";
    private static final String STATUS = "status";
    private final MainActivity activity;
    private final DownloadManager downloads;
    private final SharedPreferences state;
    private final AndroidUpdateDialog dialog;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private AndroidUpdateChannel channel;
    private boolean active, started, reading, inProgress;
    private int percent = -1;
    private AndroidRelease offeredRelease;
    private String offeredManifest;
    private long verifiedId = -1;
    private Uri verifiedUri;
    private final Runnable poll = this::inspect;

    AndroidUpdates(MainActivity activity) {
        this.activity = activity;
        downloads = activity.getSystemService(DownloadManager.class);
        state = activity.getSharedPreferences("android-updates", 0);
        dialog = new AndroidUpdateDialog(activity);
    }

    String status() { return state.getString(STATUS, ""); }

    boolean hasUpdate() { return state.getInt(AVAILABLE_VERSION, 0) > BuildConfig.VERSION_CODE; }

    void resume() {
        active = true;
        try {
            prepareChannel();
        } catch (Exception error) {
            fail(error);
            return;
        }
        if (state.contains(ID)) {
            started = true;
            inspect();
        } else if (!started) check(false);
    }

    void pause() { active = false; main.removeCallbacks(poll); }
    void close() { pause(); dialog.dismiss(); worker.shutdown(); }

    void check(boolean manual) {
        started = true;
        if (manual) dialog.show();
        try {
            prepareChannel();
        } catch (Exception error) {
            fail(error);
            return;
        }
        if (state.contains(ID)) {
            paint();
            inspect();
            return;
        }
        offeredRelease = null;
        offeredManifest = null;
        enqueue(channel.manifestUrl(), null);
    }

    private void prepareChannel() throws Exception {
        if (channel != null) return;
        AndroidUpdateChannel installed = AndroidRelease.installedChannel(activity);
        if (!installed.fingerprint.equals(state.getString(CHANNEL, ""))
                || state.getInt(INSTALLED_VERSION, -1) != BuildConfig.VERSION_CODE) {
            long download = state.getLong(ID, -1);
            long handedOff = state.getLong(HANDED_OFF, -1);
            if (download != -1) downloads.remove(download);
            if (handedOff != -1) downloads.remove(handedOff);
            state.edit().clear().putString(CHANNEL, installed.fingerprint)
                    .putInt(INSTALLED_VERSION, BuildConfig.VERSION_CODE).apply();
        }
        channel = installed;
    }

    private void enqueue(String url, String release) {
        try {
            DownloadManager.Request request = new DownloadManager.Request(Uri.parse(url))
                    .setTitle(release == null ? "AgentPark 版本检查" : "AgentPark 客户端更新")
                    .setNotificationVisibility(release == null ? DownloadManager.Request.VISIBILITY_VISIBLE
                            : DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED)
                    .addRequestHeader("Cache-Control", "no-cache");
            long id = downloads.enqueue(request);
            state.edit().putLong(ID, id).putString(RELEASE, release).apply();
            setStatus(release == null ? "正在检查更新…" : "正在下载更新…", true, -1);
            inspect();
        } catch (RuntimeException error) { fail(error); }
    }

    private void inspect() {
        main.removeCallbacks(poll);
        long id = state.getLong(ID, -1);
        if (!active || reading || id == -1 || id == verifiedId) return;
        try (Cursor row = downloads.query(new DownloadManager.Query().setFilterById(id))) {
            if (row == null || !row.moveToFirst()) throw new AndroidUpdateFailure("系统下载任务已移除，请重新下载。");
            int status = row.getInt(row.getColumnIndexOrThrow(DownloadManager.COLUMN_STATUS));
            String release = state.getString(RELEASE, null);
            if (status == DownloadManager.STATUS_FAILED) {
                int reason = row.getInt(row.getColumnIndexOrThrow(DownloadManager.COLUMN_REASON));
                if (reason == 404 && !state.contains(RELEASE)) {
                    discard();
                    state.edit().remove(AVAILABLE_VERSION).apply();
                    activity.publishAppUpdateAvailability();
                    report("当前签名的更新渠道尚未发布版本清单");
                    return;
                }
                String message = switch (reason) {
                    case DownloadManager.ERROR_INSUFFICIENT_SPACE -> "手机存储空间不足，请清理空间后重试。";
                    case DownloadManager.ERROR_DEVICE_NOT_FOUND, DownloadManager.ERROR_FILE_ERROR -> "无法写入下载文件，请检查手机存储后重试。";
                    case DownloadManager.ERROR_CANNOT_RESUME -> "下载已中断，请重新下载。";
                    default -> "系统下载失败，请检查网络后重试。";
                };
                throw new AndroidUpdateFailure(message + "（错误码 " + reason + "）");
            }
            if (status != DownloadManager.STATUS_SUCCESSFUL) {
                showDownloadProgress(row, status, release != null);
                main.postDelayed(poll, 1500);
                return;
            }
            Uri uri = downloads.getUriForDownloadedFile(id);
            if (uri == null) throw new AndroidUpdateFailure("找不到已下载的更新文件，请重新下载。");
            reading = true;
            if (release != null) setStatus("下载完成，正在校验安装包…", true, -1);
            worker.execute(() -> read(id, uri, release));
        } catch (Exception error) { fail(error); }
    }

    private void showDownloadProgress(Cursor row, int status, boolean apk) {
        if (status == DownloadManager.STATUS_PAUSED) {
            int reason = row.getInt(row.getColumnIndexOrThrow(DownloadManager.COLUMN_REASON));
            String message = switch (reason) {
                case DownloadManager.PAUSED_WAITING_FOR_NETWORK -> "等待网络连接…";
                case DownloadManager.PAUSED_QUEUED_FOR_WIFI -> "等待 Wi-Fi…";
                case DownloadManager.PAUSED_WAITING_TO_RETRY -> "网络中断，等待重试…";
                default -> "系统下载已暂停，等待继续…";
            };
            setStatus(message, true, -1);
        } else if (!apk) setStatus("正在检查更新…", true, -1);
        else {
            long done = row.getLong(row.getColumnIndexOrThrow(DownloadManager.COLUMN_BYTES_DOWNLOADED_SO_FAR));
            long total = row.getLong(row.getColumnIndexOrThrow(DownloadManager.COLUMN_TOTAL_SIZE_BYTES));
            int progress = total <= 0 ? -1 : Math.max(0, Math.min(99, (int) (100.0 * done / total)));
            String label = progress < 0
                    ? "正在下载更新…"
                    : String.format(java.util.Locale.US, "正在下载更新 · %d%% (%.1f / %.1f MB)",
                            progress, done / (1024.0 * 1024.0), total / (1024.0 * 1024.0));
            setStatus(label, true, progress);
        }
    }

    private void read(long id, Uri uri, String release) {
        try (InputStream input = activity.getContentResolver().openInputStream(uri)) {
            if (input == null) throw new AndroidUpdateFailure("无法读取下载文件，请重新下载。");
            String json = release == null ? AndroidRelease.readManifest(input) : release;
            AndroidRelease candidate;
            try {
                candidate = new AndroidRelease(json, channel);
            } catch (org.json.JSONException error) {
                throw new AndroidUpdateFailure("更新清单无法读取，请稍后重试。", error);
            }
            if (release != null) candidate.verify(activity, input);
            main.post(() -> {
                reading = false;
                if (!active || state.getLong(ID, -1) != id) return;
                try {
                    if (release == null) {
                        discard();
                        offer(candidate, json);
                    } else {
                        verifiedId = id;
                        verifiedUri = uri;
                        setStatus("已下载 " + candidate.name + "，可以安装。", false, -1);
                    }
                } catch (RuntimeException error) { fail(error); }
            });
        } catch (Exception error) {
            main.post(() -> {
                reading = false;
                if (active && state.getLong(ID, -1) == id) fail(error);
            });
        }
    }

    private void offer(AndroidRelease release, String json) {
        state.edit().putInt(AVAILABLE_VERSION, release.code).apply();
        activity.publishAppUpdateAvailability();
        if (release.code <= BuildConfig.VERSION_CODE) {
            report("当前已是最新版 " + BuildConfig.VERSION_NAME);
            return;
        }
        offeredRelease = release;
        offeredManifest = json;
        report("发现新版 " + release.name);
    }

    private void downloadOfferedRelease() {
        if (offeredRelease == null || state.contains(ID)) return;
        AndroidRelease release = offeredRelease;
        String manifest = offeredManifest;
        offeredRelease = null;
        offeredManifest = null;
        enqueue(release.url(), manifest);
    }

    private void install() {
        if (verifiedId == -1 || verifiedId != state.getLong(ID, -1) || verifiedUri == null) return;
        if (!activity.getPackageManager().canRequestPackageInstalls()) {
            new AlertDialog.Builder(activity).setTitle("允许 AgentPark 安装更新")
                    .setMessage("请在下一页开启安装权限，然后返回。")
                    .setNegativeButton("取消", null)
                    .setPositiveButton("打开设置", (d, w) -> {
                        try {
                            activity.startActivity(new Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                                    Uri.parse("package:" + activity.getPackageName())));
                        } catch (RuntimeException error) {
                            android.util.Log.w("AgentPark", "Cannot open install settings", error);
                            report("无法打开安装设置，请在手机设置中为 AgentPark 开启安装权限。");
                        }
                    }).show();
            return;
        }
        try {
            activity.startActivity(new Intent(Intent.ACTION_VIEW)
                    .setDataAndType(verifiedUri, "application/vnd.android.package-archive")
                    .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION));
            report("已打开系统安装器，取消后可以重新安装。");
        } catch (RuntimeException error) {
            android.util.Log.w("AgentPark", "Cannot open package installer", error);
            report("无法打开系统安装器，请检查安装权限后重试。");
        }
    }

    private void discard() {
        long id = state.getLong(ID, -1);
        state.edit().remove(ID).remove(RELEASE).apply();
        verifiedId = -1;
        verifiedUri = null;
        if (id != -1) downloads.remove(id);
    }

    private void fail(Exception error) {
        discard();
        android.util.Log.w("AgentPark", "Android update failed", error);
        report(error instanceof AndroidUpdateFailure ? error.getMessage() : "更新检查或下载失败，请稍后重试。");
    }

    private void report(String message) {
        setStatus(message, false, -1);
    }

    private void setStatus(String message, boolean loading, int progress) {
        inProgress = loading;
        percent = progress;
        if (!message.equals(status())) {
            state.edit().putString(STATUS, message).apply();
            activity.publishAppUpdateAvailability();
        }
        paint();
    }

    private void paint() {
        String label = "";
        Runnable action = null;
        if (verifiedId != -1) {
            label = "安装更新";
            action = this::install;
        } else if (offeredRelease != null) {
            label = "下载更新";
            action = this::downloadOfferedRelease;
        } else if (!state.contains(ID) && !inProgress) {
            label = "重新检查";
            action = () -> check(true);
        }
        dialog.render(status(), inProgress, percent, label, action);
    }
}
