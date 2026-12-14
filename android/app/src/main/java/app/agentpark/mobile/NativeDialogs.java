package app.agentpark.mobile;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.net.Uri;
import android.text.InputType;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.widget.Toast;
import java.net.URI;

/** Native Android dialogs for server configuration, board links, and external URL confirmation. */
final class NativeDialogs {
    interface RemoteConnectHandler {
        void connect(String serverBase, String destination);
    }

    private NativeDialogs() {}

    static void showBoardLink(Activity activity, String initialValue, RemoteConnectHandler onConnect) {
        EditText address = new EditText(activity);
        address.setSingleLine(true);
        address.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        address.setText(initialValue);
        AlertDialog dialog = new AlertDialog.Builder(activity)
                .setTitle("打开电脑工作台链接")
                .setMessage("粘贴电脑端「连接手机」生成的链接，直接打开那台电脑。")
                .setView(address)
                .setNegativeButton("取消", null)
                .setPositiveButton("打开", null)
                .create();
        dialog.setOnShowListener(ignored -> dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(v -> {
            try {
                URI board = EndpointPolicy.boardLink(address.getText().toString());
                dialog.dismiss();
                onConnect.connect(board.resolve("/").toASCIIString(), board.toASCIIString());
            } catch (IllegalArgumentException invalid) {
                address.setError(invalid.getMessage());
            }
        }));
        dialog.show();
    }

    static void showServerSettings(Activity activity, String currentRemoteServer, String updateStatus,
                                   int padHorizontal, int padTop, RemoteConnectHandler onConnect) {
        LinearLayout content = new LinearLayout(activity);
        content.setOrientation(LinearLayout.VERTICAL);
        content.setPadding(padHorizontal, padTop, padHorizontal, 0);
        TextView explanation = new TextView(activity);
        explanation.setText(activity.getString(R.string.server_explanation, BuildConfig.VERSION_NAME, updateStatus));
        content.addView(explanation);
        EditText address = new EditText(activity);
        address.setSingleLine(true);
        address.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        address.setText(currentRemoteServer);
        content.addView(address);
        AlertDialog dialog = new AlertDialog.Builder(activity)
                .setTitle("AgentPark 服务器")
                .setView(content)
                .setNegativeButton("取消", null)
                .setNeutralButton("默认地址", null)
                .setPositiveButton("连接远程设备中心", null)
                .create();
        dialog.setOnShowListener(ignored -> {
            dialog.getButton(AlertDialog.BUTTON_NEUTRAL).setOnClickListener(v -> address.setText(EndpointPolicy.DEFAULT_URL));
            dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(v -> {
                try {
                    String next = EndpointPolicy.normalize(address.getText().toString());
                    dialog.dismiss();
                    onConnect.connect(next, next + "?devices=1");
                } catch (IllegalArgumentException invalid) {
                    address.setError(invalid.getMessage());
                }
            });
        });
        dialog.show();
    }

    static void confirmExternal(Activity activity, String url) {
        if (!EndpointPolicy.externalHttps(url)) {
            Toast.makeText(activity, "仅支持 HTTPS 外部链接；本地/blob 下载暂不支持", Toast.LENGTH_LONG).show();
            return;
        }
        new AlertDialog.Builder(activity)
                .setTitle("在系统浏览器打开？")
                .setMessage(url + "\n外部浏览器不会继承 App 登录状态。")
                .setNegativeButton("取消", null)
                .setPositiveButton("打开", (dialog, which) -> {
                    try {
                        activity.startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(url)));
                    } catch (ActivityNotFoundException missing) {
                        Toast.makeText(activity, "未找到可打开此链接的浏览器", Toast.LENGTH_LONG).show();
                    }
                })
                .show();
    }
}
