package app.agentpark.mobile;

import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.view.Gravity;
import android.view.ViewGroup;
import android.view.Window;
import android.webkit.PermissionRequest;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebView;
import android.widget.Toast;
import java.util.ArrayList;
import java.util.List;

/** Owns consent and lifecycle of camera/microphone and Storage Access Framework callbacks. */
final class WebCapabilities extends WebChromeClient {
    static final int MEDIA_REQUEST = 40;
    static final int FILE_REQUEST = 41;
    private final MainActivity activity;
    private PermissionRequest pendingPermission;
    private ValueCallback<Uri[]> pendingFiles;
    private String fileOrigin;
    private AlertDialog consentDialog;

    WebCapabilities(MainActivity activity) { this.activity = activity; }

    @Override public void onProgressChanged(WebView view, int progress) {
        activity.setLoadProgress(progress);
    }

    @Override public void onPermissionRequest(PermissionRequest request) {
        cancelMedia();
        if (!activity.isTrusted(request.getOrigin().toString())) {
            request.deny();
            return;
        }
        String[] resources = request.getResources();
        for (String resource : resources) {
            if (!PermissionRequest.RESOURCE_AUDIO_CAPTURE.equals(resource)
                    && !PermissionRequest.RESOURCE_VIDEO_CAPTURE.equals(resource)) {
                request.deny();
                return;
            }
        }
        pendingPermission = request;
        boolean cameraOnly = resources.length == 1 && PermissionRequest.RESOURCE_VIDEO_CAPTURE.equals(resources[0]);
        consentDialog = new AlertDialog.Builder(activity)
                .setTitle(cameraOnly ? "允许使用摄像头？" : "允许使用麦克风 / 摄像头？")
                .setMessage(cameraOnly ? request.getOrigin() + " 请求使用摄像头。"
                        : request.getOrigin() + " 请求音视频权限。仅在你需要语音或视频时允许。")
                .setPositiveButton("允许", (dialog, which) -> requestAndroidPermissions())
                .setNegativeButton("拒绝", (dialog, which) -> cancelMedia())
                .setOnCancelListener(dialog -> cancelMedia()).create();
        Window window = consentDialog.getWindow();
        if (cameraOnly && window != null) window.setGravity(Gravity.BOTTOM);
        consentDialog.show();
        if (cameraOnly && window != null) window.setLayout(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
    }

    private void requestAndroidPermissions() {
        if (pendingPermission == null) return;
        List<String> missing = new ArrayList<>();
        for (String resource : pendingPermission.getResources()) {
            String permission = androidPermission(resource);
            if (activity.checkSelfPermission(permission) != PackageManager.PERMISSION_GRANTED) {
                missing.add(permission);
            }
        }
        if (missing.isEmpty()) finishMedia();
        else activity.requestPermissions(missing.toArray(new String[0]), MEDIA_REQUEST);
    }

    void finishMedia() {
        if (pendingPermission == null) return;
        PermissionRequest request = pendingPermission;
        pendingPermission = null;
        if (!activity.isTrusted(request.getOrigin().toString())) {
            request.deny();
            return;
        }
        for (String resource : request.getResources()) {
            if (activity.checkSelfPermission(androidPermission(resource)) != PackageManager.PERMISSION_GRANTED) {
                request.deny();
                return;
            }
        }
        request.grant(request.getResources());
    }

    private static String androidPermission(String resource) {
        if (PermissionRequest.RESOURCE_AUDIO_CAPTURE.equals(resource)) return Manifest.permission.RECORD_AUDIO;
        if (PermissionRequest.RESOURCE_VIDEO_CAPTURE.equals(resource)) return Manifest.permission.CAMERA;
        throw new IllegalArgumentException("Unsupported web permission: " + resource);
    }

    @Override public void onPermissionRequestCanceled(PermissionRequest request) {
        if (request == pendingPermission) {
            pendingPermission = null;
            if (consentDialog != null) consentDialog.dismiss();
        }
    }

    @Override public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback,
                                                FileChooserParams params) {
        cancelFiles();
        if (!activity.isTrusted(view.getUrl())) {
            callback.onReceiveValue(null);
            return true;
        }
        pendingFiles = callback;
        fileOrigin = view.getUrl();
        Intent intent = new Intent(Intent.ACTION_OPEN_DOCUMENT);
        intent.addCategory(Intent.CATEGORY_OPENABLE);
        intent.setType("*/*");
        List<String> types = new ArrayList<>();
        for (String type : params.getAcceptTypes()) {
            if (type.contains("/")) types.add(type);
        }
        if (!types.isEmpty()) intent.putExtra(Intent.EXTRA_MIME_TYPES, types.toArray(new String[0]));
        intent.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, params.getMode() == FileChooserParams.MODE_OPEN_MULTIPLE);
        try {
            activity.startActivityForResult(intent, FILE_REQUEST);
        } catch (ActivityNotFoundException error) {
            cancelFiles();
            Toast.makeText(activity, "没有可用的系统文件选择器", Toast.LENGTH_LONG).show();
        }
        return true;
    }

    void finishFiles(int resultCode, Intent data) {
        if (pendingFiles == null) return;
        ValueCallback<Uri[]> callback = pendingFiles;
        pendingFiles = null;
        if (resultCode != Activity.RESULT_OK || data == null || !activity.isTrusted(fileOrigin)) {
            callback.onReceiveValue(null);
            return;
        }
        List<Uri> uris = new ArrayList<>();
        if (data.getClipData() != null) {
            for (int i = 0; i < data.getClipData().getItemCount(); i++) {
                uris.add(data.getClipData().getItemAt(i).getUri());
            }
        } else if (data.getData() != null) uris.add(data.getData());
        // Do not allow a file provider result to expose arbitrary private file:// paths.
        for (Uri uri : uris) {
            if (uri == null || !"content".equals(uri.getScheme())
                    || activity.checkUriPermission(uri, android.os.Process.myPid(),
                    android.os.Process.myUid(), Intent.FLAG_GRANT_READ_URI_PERMISSION)
                    != PackageManager.PERMISSION_GRANTED) {
                callback.onReceiveValue(null);
                Toast.makeText(activity, "文件没有可授予的读取权限", Toast.LENGTH_LONG).show();
                return;
            }
        }
        callback.onReceiveValue(uris.isEmpty() ? null : uris.toArray(new Uri[0]));
    }

    private void cancelMedia() {
        if (pendingPermission != null) {
            pendingPermission.deny();
            pendingPermission = null;
        }
        if (consentDialog != null) {
            consentDialog.dismiss();
            consentDialog = null;
        }
    }

    private void cancelFiles() {
        if (pendingFiles != null) {
            pendingFiles.onReceiveValue(null);
            pendingFiles = null;
        }
    }

    void cancelPending() { cancelMedia(); cancelFiles(); }
}
