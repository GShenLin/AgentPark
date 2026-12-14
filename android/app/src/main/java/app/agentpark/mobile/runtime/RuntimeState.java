package app.agentpark.mobile.runtime;

import org.json.JSONObject;

/** Immutable lifecycle snapshot of the embedded standalone AgentPark Python backend. */
public final class RuntimeState {
    public enum Phase { STOPPED, STARTING, RUNNING, ERROR }

    public final Phase phase;
    public final int port;
    public final String baseUrl;
    public final String peerId;
    public final String deviceName;
    public final String enrollmentState;
    public final boolean coordinatorConnected;
    public final String error;

    public RuntimeState(Phase phase, int port, String baseUrl, String peerId, String deviceName,
                        String enrollmentState, boolean coordinatorConnected, String error) {
        this.phase = phase;
        this.port = port;
        this.baseUrl = baseUrl == null ? "" : baseUrl;
        this.peerId = peerId == null ? "" : peerId;
        this.deviceName = deviceName == null ? "" : deviceName;
        this.enrollmentState = enrollmentState == null ? "disconnected" : enrollmentState;
        this.coordinatorConnected = coordinatorConnected;
        this.error = error == null ? "" : error;
    }

    public static RuntimeState stopped() {
        return new RuntimeState(Phase.STOPPED, 0, "", "", "", "disconnected", false, "");
    }

    public static RuntimeState starting(String deviceName) {
        return new RuntimeState(Phase.STARTING, 0, "", "", deviceName, "disconnected", false, "");
    }

    public static RuntimeState failed(String message) {
        return new RuntimeState(Phase.ERROR, 0, "", "", "", "disconnected", false, message);
    }

    public static RuntimeState fromJson(String json) {
        try {
            JSONObject obj = new JSONObject(json);
            boolean running = obj.optBoolean("running", false);
            int port = obj.optInt("port", 0);
            String baseUrl = obj.optString("base_url", "");
            String peerId = obj.optString("peer_id", "");
            String deviceName = obj.optString("device_name", "");
            String enrollment = obj.optString("enrollment_state", "disconnected");
            boolean connected = obj.optBoolean("coordinator_connected", false);
            String error = obj.optString("error", "");
            Phase phase = running && port > 0
                    ? Phase.RUNNING
                    : (!error.isEmpty() ? Phase.ERROR : Phase.STOPPED);
            return new RuntimeState(phase, port, baseUrl, peerId, deviceName, enrollment, connected, error);
        } catch (Exception parseError) {
            return failed("运行状态解析失败：" + parseError.getMessage());
        }
    }

    public boolean isRunning() {
        return phase == Phase.RUNNING && port > 0 && !baseUrl.isEmpty();
    }
}
