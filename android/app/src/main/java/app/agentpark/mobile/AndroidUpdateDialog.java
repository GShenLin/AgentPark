package app.agentpark.mobile;

import android.app.AlertDialog;
import android.view.View;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.ProgressBar;
import android.widget.TextView;

/** Shows the update task without owning or cancelling its download. */
final class AndroidUpdateDialog {
    private final MainActivity activity;
    private AlertDialog dialog;
    private TextView message;
    private ProgressBar indicator;

    AndroidUpdateDialog(MainActivity activity) { this.activity = activity; }

    void show() {
        if (dialog != null && dialog.isShowing()) return;
        float density = activity.getResources().getDisplayMetrics().density;
        int inset = Math.round(24 * density);
        LinearLayout content = new LinearLayout(activity);
        content.setOrientation(LinearLayout.VERTICAL);
        content.setPadding(inset, Math.round(12 * density), inset, 0);
        message = new TextView(activity);
        message.setTextSize(16);
        message.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        content.addView(message);
        indicator = new ProgressBar(activity, null, android.R.attr.progressBarStyleHorizontal);
        indicator.setMax(100);
        content.addView(indicator);
        dialog = new AlertDialog.Builder(activity).setTitle("AgentPark 更新 · " + BuildConfig.VERSION_NAME)
                .setView(content).setNegativeButton("关闭", null).setPositiveButton("继续", null).create();
        dialog.show();
    }

    void render(String text, boolean inProgress, int percent, String actionLabel, Runnable action) {
        if (dialog == null || !dialog.isShowing()) return;
        if (!text.contentEquals(message.getText())) message.setText(text);
        indicator.setVisibility(inProgress ? View.VISIBLE : View.GONE);
        indicator.setIndeterminate(percent < 0);
        if (percent >= 0) indicator.setProgress(percent);
        Button button = dialog.getButton(AlertDialog.BUTTON_POSITIVE);
        button.setVisibility(action == null ? View.GONE : View.VISIBLE);
        button.setText(actionLabel);
        button.setOnClickListener(action == null ? null : view -> action.run());
    }

    void dismiss() { if (dialog != null) dialog.dismiss(); }
}
