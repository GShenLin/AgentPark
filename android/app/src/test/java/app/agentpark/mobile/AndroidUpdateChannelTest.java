package app.agentpark.mobile;

import java.nio.charset.StandardCharsets;

public final class AndroidUpdateChannelTest {
    public static void main(String[] args) throws Exception {
        AndroidUpdateChannel installed = new AndroidUpdateChannel("abc".getBytes(StandardCharsets.UTF_8));
        AndroidUpdateChannel other = new AndroidUpdateChannel("def".getBytes(StandardCharsets.UTF_8));
        String path = "https://www.agentpark.ren/agentpark/android/signers/"
                + "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad/";
        check(installed.manifestUrl().equals(path + "latest.json"));
        check(installed.apkUrl("0.3.8").equals(path + "AgentPark-0.3.8-debug.apk"));
        check(!installed.manifestUrl().equals(other.manifestUrl()));
        check(!installed.apkUrl("0.3.8").equals(other.apkUrl("0.3.8")));
        for (String invalid : new String[]{"../0.3.8", "0.3.8?key=other", "0.3.8/", "0.3.8\n"}) {
            boolean rejected = false;
            try { installed.apkUrl(invalid); }
            catch (IllegalArgumentException expected) { rejected = true; }
            check(rejected);
        }
        System.out.println("AndroidUpdateChannel: 8 checks passed");
    }

    private static void check(boolean condition) {
        if (!condition) throw new AssertionError("Android update channel check failed");
    }
}
