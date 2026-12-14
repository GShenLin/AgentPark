package app.agentpark.mobile;

import android.content.Context;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.content.pm.Signature;
import android.content.pm.SigningInfo;
import android.os.Build;
import org.json.JSONException;
import org.json.JSONObject;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.Locale;

final class AndroidRelease {
    private final AndroidUpdateChannel channel;
    final int code;
    final String name;
    final String sha256;
    final long size;

    AndroidRelease(String json, AndroidUpdateChannel channel) throws JSONException, AndroidUpdateFailure {
        this.channel = channel;
        JSONObject data = new JSONObject(json);
        Object version = data.get("versionCode"), bytes = data.get("size");
        if (!(version instanceof Integer) || !(bytes instanceof Integer || bytes instanceof Long)
                || !BuildConfig.APPLICATION_ID.equals(data.get("applicationId"))
                || !(data.get("versionName") instanceof String) || !(data.get("sha256") instanceof String)) {
            throw new AndroidUpdateFailure("更新清单字段无效，请稍后重试。");
        }
        code = (Integer) version;
        name = data.getString("versionName");
        sha256 = data.getString("sha256");
        size = ((Number) bytes).longValue();
        if (code < 1 || size < 1 || !AndroidUpdateChannel.validVersionName(name) || !sha256.matches("[a-f0-9]{64}")) {
            throw new AndroidUpdateFailure("更新清单版本或校验值无效，请稍后重试。");
        }
        if (!channel.fingerprint.equals(data.get("signerSha256"))) {
            throw new AndroidUpdateFailure("更新清单与当前安装的 App 签名不一致，请通过原下载渠道更新。");
        }
    }

    String url() { return channel.apkUrl(name); }

    static AndroidUpdateChannel installedChannel(Context context) throws Exception {
        return signingChannel(context.getPackageManager().getPackageInfo(context.getPackageName(), signatureFlags()));
    }

    @SuppressWarnings("deprecation") // GET_SIGNATURES is required on API 26 and 27.
    private static int signatureFlags() {
        return Build.VERSION.SDK_INT >= 28 ? PackageManager.GET_SIGNING_CERTIFICATES : PackageManager.GET_SIGNATURES;
    }

    @SuppressWarnings("deprecation")
    private static AndroidUpdateChannel signingChannel(PackageInfo info) throws Exception {
        Signature[] signatures;
        if (Build.VERSION.SDK_INT >= 28) {
            SigningInfo signing = info.signingInfo;
            signatures = signing == null || signing.hasMultipleSigners() ? null : signing.getSigningCertificateHistory();
        } else {
            signatures = info.signatures != null && info.signatures.length == 1 ? info.signatures : null;
        }
        if (signatures == null || signatures.length == 0) {
            throw new AndroidUpdateFailure("无法确认安装包的签名证书。");
        }
        return new AndroidUpdateChannel(signatures[signatures.length - 1].toByteArray());
    }

    static String readManifest(InputStream input) throws IOException {
        ByteArrayOutputStream output = new ByteArrayOutputStream();
        byte[] buffer = new byte[1024];
        int count;
        while ((count = input.read(buffer)) != -1) {
            if (output.size() + count > 16384) throw new AndroidUpdateFailure("更新清单过大，请稍后重试。");
            output.write(buffer, 0, count);
        }
        return output.toString(StandardCharsets.UTF_8.name());
    }

    @SuppressWarnings("deprecation") // versionCode supports API 26 and 27.
    void verify(Context context, InputStream input) throws Exception {
        File file = File.createTempFile("agentpark-update-", ".apk", context.getCacheDir());
        try {
            MessageDigest digest = MessageDigest.getInstance("SHA-256");
            try (FileOutputStream out = new FileOutputStream(file)) {
                byte[] buffer = new byte[65536];
                long total = 0;
                int count;
                while ((count = input.read(buffer)) != -1) {
                    total += count;
                    if (total > size) throw new AndroidUpdateFailure("安装包大小与更新清单不符，请重新下载。");
                    digest.update(buffer, 0, count);
                    out.write(buffer, 0, count);
                }
                if (total != size) throw new AndroidUpdateFailure("安装包下载不完整，请重新下载。");
            }
            StringBuilder hash = new StringBuilder();
            for (byte b : digest.digest()) hash.append(String.format(Locale.ROOT, "%02x", b));
            if (!sha256.contentEquals(hash)) throw new AndroidUpdateFailure("安装包校验失败，请重新下载。");
            PackageInfo apk = context.getPackageManager().getPackageArchiveInfo(file.getPath(), signatureFlags());
            if (apk == null) throw new AndroidUpdateFailure("无法读取下载的安装包，请重新下载。");
            if (!context.getPackageName().equals(apk.packageName)) throw new AndroidUpdateFailure("下载的安装包包名不匹配，请通过原下载渠道更新。");
            if (!name.equals(apk.versionName)
                    || (Build.VERSION.SDK_INT >= 28 ? apk.getLongVersionCode() : apk.versionCode) != code
                    || code <= BuildConfig.VERSION_CODE) {
                throw new AndroidUpdateFailure("安装包的版本不匹配，请重新检查更新。");
            }
            if (!channel.fingerprint.equals(signingChannel(apk).fingerprint)) {
                throw new AndroidUpdateFailure("安装包与当前 App 签名不一致，请通过原下载渠道更新。");
            }
        } finally {
            if (!file.delete()) android.util.Log.w("AgentPark", "Could not remove temporary APK verification copy");
        }
    }
}
