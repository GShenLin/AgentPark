package app.agentpark.mobile;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Context;
import android.widget.Toast;
import app.agentpark.mobile.runtime.AgentParkRuntimeService;
import app.agentpark.mobile.runtime.RuntimeState;

/** Native status & control dialog for the phone's standalone embedded AgentPark node. */
final class RuntimeStatusDialog {
    private RuntimeStatusDialog() {}

    static void show(Activity activity, RuntimeState state, Runnable openLocalWorkspace) {
        StringBuilder details = new StringBuilder();
        details.append("运行状态：").append(phaseText(state.phase)).append('\n');
        if (!state.deviceName.isEmpty()) {
            details.append("设备名称：").append(state.deviceName).append('\n');
        }
        if (state.port > 0) {
            details.append("本机地址：").append(state.baseUrl).append('\n');
        }
        if (!state.peerId.isEmpty()) {
            details.append("设备标识：").append(state.peerId).append('\n');
        }
        details.append("设备中心：").append(state.coordinatorConnected ? "已连接" : "未连接")
                .append("（").append(state.enrollmentState).append("）");
        if (!state.error.isEmpty()) {
            details.append("\n\n错误：").append(state.error);
        }

        AlertDialog.Builder builder = new AlertDialog.Builder(activity)
                .setTitle("手机独立节点状态")
                .setMessage(details.toString())
                .setPositiveButton("重启本机节点", (dialog, which) -> {
                    AgentParkRuntimeService.requestRestart(activity);
                    Toast.makeText(activity, "正在重启本机 AgentPark 节点…", Toast.LENGTH_SHORT).show();
                })
                .setNegativeButton("关闭", null);

        if (!state.peerId.isEmpty()) {
            builder.setNeutralButton("复制设备标识", (dialog, which) -> {
                ClipboardManager clipboard = (ClipboardManager) activity.getSystemService(Context.CLIPBOARD_SERVICE);
                if (clipboard != null) {
                    clipboard.setPrimaryClip(ClipData.newPlainText("AgentPark Peer ID", state.peerId));
                    Toast.makeText(activity, "已复制本机设备标识", Toast.LENGTH_SHORT).show();
                }
            });
        } else if (state.isRunning() && openLocalWorkspace != null) {
            builder.setNeutralButton("进入本机工作台", (dialog, which) -> openLocalWorkspace.run());
        }
        builder.show();
    }

    private static String phaseText(RuntimeState.Phase phase) {
        return switch (phase) {
            case STARTING -> "正在启动";
            case RUNNING -> "运行中（后台保活已开启）";
            case ERROR -> "启动失败";
            case STOPPED -> "已停止";
        };
    }
}
