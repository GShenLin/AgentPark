package app.agentpark.mobile.runtime;

import android.content.Context;
import android.content.pm.PackageManager;
import android.content.res.AssetManager;
import app.agentpark.mobile.BuildConfig;
import java.io.BufferedInputStream;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.util.zip.ZipEntry;
import java.util.zip.ZipInputStream;

/** Extracts versioned read-only runtime assets (WebUI dist, nodes, functions, skills, prompts, public CA) into app storage. */
final class RuntimeAssetExtractor {
    private static final String ARCHIVE_ASSET = "runtime-assets.zip";
    private static final String WEBUI_ASSET_ROOT = "webui";
    private static final String STAMP_FILE = ".extracted-version";

    private RuntimeAssetExtractor() {}

    static File ensureExtracted(Context context) throws IOException {
        File targetDir = new File(context.getFilesDir(), "runtime");
        File stamp = new File(targetDir, STAMP_FILE);
        String expectedStamp;
        try {
            long installed = context.getPackageManager().getPackageInfo(context.getPackageName(), 0).lastUpdateTime;
            expectedStamp = BuildConfig.VERSION_CODE + ":" + BuildConfig.VERSION_NAME + ":" + installed;
        } catch (PackageManager.NameNotFoundException missing) {
            throw new IOException("无法读取已安装的 AgentPark 版本。", missing);
        }
        if (stamp.isFile() && expectedStamp.equals(readSmallText(stamp))) {
            return targetDir;
        }
        File staging = new File(context.getFilesDir(), "runtime-staging");
        deleteTree(staging);
        if (!staging.mkdirs()) {
            throw new IOException("无法创建运行时资源目录：" + staging.getAbsolutePath());
        }
        String stagingRoot = staging.getCanonicalPath() + File.separator;
        AssetManager assets = context.getAssets();
        byte[] buffer = new byte[16384];
        try (ZipInputStream zip = new ZipInputStream(new BufferedInputStream(assets.open(ARCHIVE_ASSET)), StandardCharsets.UTF_8)) {
            ZipEntry entry;
            while ((entry = zip.getNextEntry()) != null) {
                String name = entry.getName();
                if (name == null || name.isEmpty()) {
                    zip.closeEntry();
                    continue;
                }
                File dest = new File(staging, name);
                String destCanonical = dest.getCanonicalPath();
                if (!destCanonical.startsWith(stagingRoot)) {
                    throw new IOException("非法资源路径：" + name);
                }
                if (entry.isDirectory()) {
                    if (!dest.exists() && !dest.mkdirs()) {
                        throw new IOException("无法创建目录：" + dest.getAbsolutePath());
                    }
                } else {
                    File parent = dest.getParentFile();
                    if (parent != null && !parent.exists() && !parent.mkdirs()) {
                        throw new IOException("无法创建目录：" + parent.getAbsolutePath());
                    }
                    try (FileOutputStream out = new FileOutputStream(dest)) {
                        int read;
                        while ((read = zip.read(buffer)) != -1) {
                            out.write(buffer, 0, read);
                        }
                    }
                }
                zip.closeEntry();
            }
        }
        copyAssetTree(assets, WEBUI_ASSET_ROOT, new File(staging, "webui/dist"), buffer);
        writeSmallText(new File(staging, STAMP_FILE), expectedStamp);
        File backup = new File(context.getFilesDir(), "runtime-old");
        deleteTree(backup);
        if (targetDir.exists() && !targetDir.renameTo(backup)) {
            deleteTree(targetDir);
        }
        if (!staging.renameTo(targetDir)) {
            throw new IOException("无法切换运行时资源目录");
        }
        deleteTree(backup);
        return targetDir;
    }

    private static void copyAssetTree(AssetManager assets, String assetPath, File dest, byte[] buffer) throws IOException {
        String[] children = assets.list(assetPath);
        if (children != null && children.length > 0) {
            if (!dest.exists() && !dest.mkdirs()) {
                throw new IOException("无法创建目录：" + dest.getAbsolutePath());
            }
            for (String child : children) {
                copyAssetTree(assets, assetPath + "/" + child, new File(dest, child), buffer);
            }
            return;
        }
        File parent = dest.getParentFile();
        if (parent != null && !parent.exists() && !parent.mkdirs()) {
            throw new IOException("无法创建目录：" + parent.getAbsolutePath());
        }
        try (InputStream in = assets.open(assetPath); FileOutputStream out = new FileOutputStream(dest)) {
            int read;
            while ((read = in.read(buffer)) != -1) {
                out.write(buffer, 0, read);
            }
        }
    }

    private static void deleteTree(File file) {
        if (!file.exists()) return;
        File[] children = file.listFiles();
        if (children != null) {
            for (File child : children) deleteTree(child);
        }
        //noinspection ResultOfMethodCallIgnored
        file.delete();
    }

    private static String readSmallText(File file) {
        try (InputStream in = new FileInputStream(file);
             ByteArrayOutputStream out = new ByteArrayOutputStream()) {
            byte[] buffer = new byte[4096];
            int read;
            while ((read = in.read(buffer)) != -1) {
                out.write(buffer, 0, read);
            }
            return new String(out.toByteArray(), StandardCharsets.UTF_8).trim();
        } catch (IOException ignored) {
            return "";
        }
    }

    private static void writeSmallText(File file, String value) throws IOException {
        try (FileOutputStream out = new FileOutputStream(file)) {
            out.write(value.getBytes(StandardCharsets.UTF_8));
        }
    }
}
