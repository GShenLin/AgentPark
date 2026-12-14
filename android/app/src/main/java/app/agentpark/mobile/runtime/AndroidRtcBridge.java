package app.agentpark.mobile.runtime;

import android.content.Context;
import com.chaquo.python.PyObject;
import java.net.InetAddress;
import java.net.NetworkInterface;
import java.nio.ByteBuffer;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Enumeration;
import java.util.List;
import java.util.Locale;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicReference;
import org.json.JSONArray;
import org.json.JSONObject;
import org.webrtc.DataChannel;
import org.webrtc.IceCandidate;
import org.webrtc.MediaConstraints;
import org.webrtc.MediaStream;
import org.webrtc.PeerConnection;
import org.webrtc.PeerConnectionFactory;
import org.webrtc.RtpReceiver;
import org.webrtc.SdpObserver;
import org.webrtc.SessionDescription;

/** Native Google WebRTC DataChannel bridge for Python's peer_network RtcBackend on Android. */
public final class AndroidRtcBridge {
    private static volatile boolean factoryInitialized;
    private final PeerConnectionFactory factory;

    public AndroidRtcBridge(Context context) {
        synchronized (AndroidRtcBridge.class) {
            if (!factoryInitialized) {
                PeerConnectionFactory.initialize(
                        PeerConnectionFactory.InitializationOptions.builder(context.getApplicationContext())
                                .setEnableInternalTracer(false)
                                .createInitializationOptions());
                factoryInitialized = true;
            }
        }
        PeerConnectionFactory.Options options = new PeerConnectionFactory.Options();
        this.factory = PeerConnectionFactory.builder()
                .setOptions(options)
                .createPeerConnectionFactory();
    }

    public boolean isAvailable() {
        return factory != null;
    }

    public String localAddressesJson() {
        JSONArray array = new JSONArray();
        try {
            Enumeration<NetworkInterface> ifaces = NetworkInterface.getNetworkInterfaces();
            while (ifaces != null && ifaces.hasMoreElements()) {
                NetworkInterface iface = ifaces.nextElement();
                if (!iface.isUp() || iface.isLoopback()) continue;
                Enumeration<InetAddress> addrs = iface.getInetAddresses();
                while (addrs.hasMoreElements()) {
                    InetAddress addr = addrs.nextElement();
                    if (addr.isLoopbackAddress() || addr.isLinkLocalAddress()) continue;
                    String host = addr.getHostAddress();
                    if (host != null) {
                        int scope = host.indexOf('%');
                        array.put(scope >= 0 ? host.substring(0, scope) : host);
                    }
                }
            }
        } catch (Exception ignored) {}
        return array.toString();
    }

    public PeerHandle createPeerConnection(String iceServersJson) throws Exception {
        List<PeerConnection.IceServer> servers = new ArrayList<>();
        JSONArray parsed = new JSONArray(iceServersJson == null || iceServersJson.isEmpty() ? "[]" : iceServersJson);
        for (int i = 0; i < parsed.length(); i++) {
            JSONObject item = parsed.getJSONObject(i);
            String urls = item.optString("urls", "");
            if (urls.isEmpty()) continue;
            PeerConnection.IceServer.Builder builder = PeerConnection.IceServer.builder(urls);
            String user = item.optString("username", "");
            String cred = item.optString("credential", "");
            if (!user.isEmpty()) builder.setUsername(user);
            if (!cred.isEmpty()) builder.setPassword(cred);
            servers.add(builder.createIceServer());
        }
        PeerConnection.RTCConfiguration config = new PeerConnection.RTCConfiguration(servers);
        config.sdpSemantics = PeerConnection.SdpSemantics.UNIFIED_PLAN;
        config.continualGatheringPolicy = PeerConnection.ContinualGatheringPolicy.GATHER_ONCE;
        return new PeerHandle(factory, config);
    }

    public void dispose() {
        if (factory != null) {
            factory.dispose();
        }
    }

    public static final class ChannelHandle {
        private final DataChannel channel;
        private final boolean ordered;
        private volatile PyObject listener;

        ChannelHandle(DataChannel channel, boolean ordered) {
            this.channel = channel;
            this.ordered = ordered;
            this.channel.registerObserver(new DataChannel.Observer() {
                @Override public void onBufferedAmountChange(long previousAmount) {}
                @Override public void onStateChange() {
                    PyObject target = listener;
                    if (target != null) {
                        target.callAttr("onStateChange", mapChannelState(channel.state()));
                    }
                }
                @Override public void onMessage(DataChannel.Buffer buffer) {
                    PyObject target = listener;
                    if (target == null || buffer == null || buffer.data == null) return;
                    ByteBuffer src = buffer.data;
                    byte[] copy = new byte[src.remaining()];
                    src.get(copy);
                    target.callAttr("onBinaryMessage", copy);
                }
            });
        }

        public void setListener(PyObject listener) {
            this.listener = listener;
        }

        public String label() { return channel.label(); }

        public boolean ordered() { return ordered; }

        public String readyState() { return mapChannelState(channel.state()); }

        public long bufferedAmount() { return channel.bufferedAmount(); }

        public boolean sendBinary(byte[] payload) {
            if (payload == null) return false;
            return channel.send(new DataChannel.Buffer(ByteBuffer.wrap(payload), true));
        }

        public void close() {
            channel.unregisterObserver();
            channel.close();
        }
    }

    public static final class PeerHandle {
        private final PeerConnection pc;
        private volatile PyObject listener;
        private volatile CountDownLatch gatherLatch = new CountDownLatch(0);

        PeerHandle(PeerConnectionFactory factory, PeerConnection.RTCConfiguration config) {
            PeerConnection created = factory.createPeerConnection(config, new PeerConnection.Observer() {
                @Override public void onSignalingChange(PeerConnection.SignalingState state) {
                    notifyStates();
                }
                @Override public void onIceConnectionChange(PeerConnection.IceConnectionState state) {
                    notifyStates();
                }
                @Override public void onConnectionChange(PeerConnection.PeerConnectionState state) {
                    notifyStates();
                }
                @Override public void onIceConnectionReceivingChange(boolean receiving) {}
                @Override public void onIceGatheringChange(PeerConnection.IceGatheringState state) {
                    if (state == PeerConnection.IceGatheringState.COMPLETE) {
                        gatherLatch.countDown();
                    }
                }
                @Override public void onIceCandidate(IceCandidate candidate) {}
                @Override public void onIceCandidatesRemoved(IceCandidate[] candidates) {}
                @Override public void onAddStream(MediaStream stream) {}
                @Override public void onRemoveStream(MediaStream stream) {}
                @Override public void onDataChannel(DataChannel dataChannel) {
                    PyObject target = listener;
                    if (target != null) {
                        target.callAttr("onDataChannel", new ChannelHandle(dataChannel, true));
                    }
                }
                @Override public void onRenegotiationNeeded() {}
                @Override public void onAddTrack(RtpReceiver receiver, MediaStream[] mediaStreams) {}
            });
            if (created == null) {
                throw new IllegalStateException("Failed to create Android native PeerConnection");
            }
            this.pc = created;
        }

        public void setListener(PyObject listener) {
            this.listener = listener;
        }

        public ChannelHandle createDataChannel(String label, boolean ordered, boolean negotiated, int id) {
            DataChannel.Init init = new DataChannel.Init();
            init.ordered = ordered;
            init.negotiated = negotiated;
            if (negotiated && id >= 0) init.id = id;
            DataChannel dc = pc.createDataChannel(label, init);
            if (dc == null) {
                throw new IllegalStateException("Failed to create DataChannel: " + label);
            }
            return new ChannelHandle(dc, ordered);
        }

        public String createOfferBlocking(int timeoutMs) throws Exception {
            CountDownLatch latch = new CountDownLatch(1);
            AtomicReference<String> sdpOut = new AtomicReference<>();
            AtomicReference<String> errOut = new AtomicReference<>();
            pc.createOffer(new SimpleSdpObserver(latch, sdpOut, errOut), new MediaConstraints());
            awaitSdp(latch, errOut, timeoutMs, "createOffer");
            return sdpOut.get();
        }

        public String createAnswerBlocking(int timeoutMs) throws Exception {
            CountDownLatch latch = new CountDownLatch(1);
            AtomicReference<String> sdpOut = new AtomicReference<>();
            AtomicReference<String> errOut = new AtomicReference<>();
            pc.createAnswer(new SimpleSdpObserver(latch, sdpOut, errOut), new MediaConstraints());
            awaitSdp(latch, errOut, timeoutMs, "createAnswer");
            return sdpOut.get();
        }

        public String setLocalDescriptionAndGatherBlocking(String type, String sdp, int gatherTimeoutMs) throws Exception {
            gatherLatch = new CountDownLatch(1);
            CountDownLatch setLatch = new CountDownLatch(1);
            AtomicReference<String> errOut = new AtomicReference<>();
            pc.setLocalDescription(new SimpleSdpObserver(setLatch, null, errOut), toSessionDescription(type, sdp));
            awaitSdp(setLatch, errOut, 15000, "setLocalDescription");
            if (pc.iceGatheringState() != PeerConnection.IceGatheringState.COMPLETE) {
                gatherLatch.await(Math.max(500, gatherTimeoutMs), TimeUnit.MILLISECONDS);
            }
            SessionDescription current = pc.getLocalDescription();
            return current != null ? current.description : sdp;
        }

        public void setRemoteDescriptionBlocking(String type, String sdp, int timeoutMs) throws Exception {
            CountDownLatch latch = new CountDownLatch(1);
            AtomicReference<String> errOut = new AtomicReference<>();
            pc.setRemoteDescription(new SimpleSdpObserver(latch, null, errOut), toSessionDescription(type, sdp));
            awaitSdp(latch, errOut, timeoutMs, "setRemoteDescription");
        }

        public void addIceCandidate(String candidate, String sdpMid, int sdpMLineIndex) {
            if (candidate == null || candidate.isEmpty()) return;
            pc.addIceCandidate(new IceCandidate(sdpMid, sdpMLineIndex, candidate));
        }

        public String localDescriptionSdp() {
            SessionDescription desc = pc.getLocalDescription();
            return desc != null ? desc.description : "";
        }

        public String localDescriptionType() {
            SessionDescription desc = pc.getLocalDescription();
            return desc != null ? desc.type.canonicalForm() : "";
        }

        public String signalingState() {
            return mapSignalingState(pc.signalingState());
        }

        public void close() {
            listener = null;
            gatherLatch.countDown();
            pc.close();
            pc.dispose();
        }

        private void notifyStates() {
            PyObject target = listener;
            if (target == null) return;
            target.callAttr(
                    "onConnectionStateChange",
                    mapConnectionState(pc.connectionState()),
                    mapIceState(pc.iceConnectionState()),
                    mapSignalingState(pc.signalingState())
            );
        }
    }

    private static SessionDescription toSessionDescription(String type, String sdp) {
        SessionDescription.Type parsed = SessionDescription.Type.fromCanonicalForm(type.toLowerCase(Locale.ROOT));
        return new SessionDescription(parsed, sdp);
    }

    private static void awaitSdp(CountDownLatch latch, AtomicReference<String> errOut,
                                 int timeoutMs, String op) throws Exception {
        if (!latch.await(Math.max(1000, timeoutMs), TimeUnit.MILLISECONDS)) {
            throw new IllegalStateException("WebRTC " + op + " timed out");
        }
        String err = errOut.get();
        if (err != null && !err.isEmpty()) {
            throw new IllegalStateException("WebRTC " + op + " failed: " + err);
        }
    }

    private static final class SimpleSdpObserver implements SdpObserver {
        private final CountDownLatch latch;
        private final AtomicReference<String> sdpOut;
        private final AtomicReference<String> errOut;

        SimpleSdpObserver(CountDownLatch latch, AtomicReference<String> sdpOut, AtomicReference<String> errOut) {
            this.latch = latch;
            this.sdpOut = sdpOut;
            this.errOut = errOut;
        }

        @Override public void onCreateSuccess(SessionDescription sdp) {
            if (sdpOut != null && sdp != null) sdpOut.set(sdp.description);
            latch.countDown();
        }
        @Override public void onSetSuccess() { latch.countDown(); }
        @Override public void onCreateFailure(String error) { errOut.set(error); latch.countDown(); }
        @Override public void onSetFailure(String error) { errOut.set(error); latch.countDown(); }
    }

    private static String mapChannelState(DataChannel.State state) {
        if (state == null) return "closed";
        return switch (state) {
            case CONNECTING -> "connecting";
            case OPEN -> "open";
            case CLOSING -> "closing";
            case CLOSED -> "closed";
        };
    }

    private static String mapConnectionState(PeerConnection.PeerConnectionState state) {
        if (state == null) return "closed";
        return switch (state) {
            case NEW -> "new";
            case CONNECTING -> "connecting";
            case CONNECTED -> "connected";
            case DISCONNECTED -> "disconnected";
            case FAILED -> "failed";
            case CLOSED -> "closed";
        };
    }

    private static String mapIceState(PeerConnection.IceConnectionState state) {
        if (state == null) return "closed";
        return switch (state) {
            case NEW -> "new";
            case CHECKING -> "checking";
            case CONNECTED -> "connected";
            case COMPLETED -> "completed";
            case FAILED -> "failed";
            case DISCONNECTED -> "disconnected";
            case CLOSED -> "closed";
        };
    }

    private static String mapSignalingState(PeerConnection.SignalingState state) {
        if (state == null) return "closed";
        return switch (state) {
            case STABLE -> "stable";
            case HAVE_LOCAL_OFFER -> "have-local-offer";
            case HAVE_LOCAL_PRANSWER -> "have-local-pranswer";
            case HAVE_REMOTE_OFFER -> "have-remote-offer";
            case HAVE_REMOTE_PRANSWER -> "have-remote-pranswer";
            case CLOSED -> "closed";
        };
    }
}
