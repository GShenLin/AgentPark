package app.agentpark.mobile;

import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;

/** An APK signing certificate identifies one independent Android update feed. */
final class AndroidUpdateChannel {
    private static final String SOURCE = "https://www.agentpark.ren/agentpark/android/signers/";
    private static final char[] HEX = "0123456789abcdef".toCharArray();

    final String fingerprint;

    AndroidUpdateChannel(byte[] certificate) throws NoSuchAlgorithmException {
        byte[] digest = MessageDigest.getInstance("SHA-256").digest(certificate);
        char[] hex = new char[digest.length * 2];
        for (int i = 0; i < digest.length; i++) {
            hex[i * 2] = HEX[(digest[i] & 0xff) >>> 4];
            hex[i * 2 + 1] = HEX[digest[i] & 0xf];
        }
        fingerprint = new String(hex);
    }

    String manifestUrl() { return SOURCE + fingerprint + "/latest.json"; }

    String apkUrl(String name) {
        if (!validVersionName(name)) throw new IllegalArgumentException("无效的 Android 版本号");
        return SOURCE + fingerprint + "/AgentPark-" + name + "-debug.apk";
    }

    static boolean validVersionName(String name) {
        return name.matches("[0-9]+(?:\\.[0-9]+){2}");
    }
}
