package app.agentpark.mobile;

public final class EndpointPolicyTest {
    private static int checks;

    public static void main(String[] args) {
        check("https://example.com/".equals(EndpointPolicy.normalize(" HTTPS://EXAMPLE.COM:443 ")));
        check("https://example.com:8766/".equals(EndpointPolicy.normalize("https://example.com:8766")));
        check("https://[::1]/".equals(EndpointPolicy.normalize("https://[::1]")));
        for (String invalid : new String[]{null, "", "http://example.com", "http://127.0.0.1:8766",
                "javascript:alert(1)", "file:///etc/passwd", "https://user:pass@example.com",
                "https://example.com/path", "https://example.com?token=secret", "https://example.com#x",
                "https://example.com:0", "https://example.com:65536", "https://example.com\\@evil.example"}) {
            boolean rejected = false;
            try { EndpointPolicy.normalize(invalid); }
            catch (IllegalArgumentException expected) { rejected = true; }
            check(rejected);
        }
        check(EndpointPolicy.sameOrigin("https://example.com/", "https://EXAMPLE.COM:443/chat?a=1"));
        // Without a selected remote server, no HTTPS portal matches the app's remote origin.
        check(!EndpointPolicy.sameOrigin(null, "https://example.com/?devices=1"));
        String remote = EndpointPolicy.normalize("https://devices.example:8443");
        check(EndpointPolicy.sameOrigin(remote, "https://devices.example:8443/?auth=switch"));
        check(!EndpointPolicy.sameOrigin(remote, "https://devices.example/?auth=switch"));
        for (String other : new String[]{null, "https://example.com.evil.example/", "http://example.com/",
                "https://example.com:8766/", "https://user@example.com/", "javascript:alert(1)",
                "https://evil.example/", "file:///tmp/x"}) {
            check(!EndpointPolicy.sameOrigin("https://example.com/", other));
        }
        // Local embedded loopback policy
        String local = EndpointPolicy.localLoopback(8766);
        check("http://127.0.0.1:8766/".equals(local));
        check(EndpointPolicy.isLocalLoopback(local));
        check(EndpointPolicy.isLocalLoopback("http://127.0.0.1:8766/api/status?x=1"));
        check(EndpointPolicy.sameOrigin(local, "http://127.0.0.1:8766/board"));
        check(!EndpointPolicy.sameOrigin(local, "http://127.0.0.1:8767/"));
        check(!EndpointPolicy.sameOrigin(local, "http://localhost:8766/"));
        check(!EndpointPolicy.sameOrigin(local, "http://user@127.0.0.1:8766/"));
        check(!EndpointPolicy.sameOrigin(local, "https://127.0.0.1:8766/"));
        check(!EndpointPolicy.sameOrigin("http://example.com:8766/", "http://example.com:8766/"));
        check(!EndpointPolicy.isLocalLoopback("http://127.0.0.1/"));
        check(!EndpointPolicy.isLocalLoopback("http://192.168.1.10:8766/"));
        for (int badPort : new int[]{0, -1, 65536}) {
            boolean rejected = false;
            try { EndpointPolicy.localLoopback(badPort); }
            catch (IllegalArgumentException expected) { rejected = true; }
            check(rejected);
        }

        check(EndpointPolicy.externalHttps("https://other.example/file"));
        check(!EndpointPolicy.externalHttps("intent://other"));
        check(!EndpointPolicy.externalHttps("https://user@other.example"));
        String board = "/board/" + "a".repeat(64);
        java.net.URI sharedBoard = EndpointPolicy.boardLink(" HTTPS://EXAMPLE.COM:443" + board + " ");
        check(sharedBoard.toString().equals("https://example.com" + board));
        check(!EndpointPolicy.sameOrigin(null, sharedBoard.toASCIIString()));
        check(EndpointPolicy.sameOrigin(sharedBoard.resolve("/").toASCIIString(), sharedBoard.toASCIIString()));
        for (String invalid : new String[]{"http://example.com" + board, "https://user@example.com" + board,
                "https://example.com" + board + "?token=secret", "https://example.com" + board + "#x",
                "https://example.com/board/test", "https://example.com/%62oard/" + "a".repeat(64)}) {
            boolean rejected = false;
            try { EndpointPolicy.boardLink(invalid); }
            catch (IllegalArgumentException expected) { rejected = true; }
            check(rejected);
        }
        System.out.println("EndpointPolicy: " + checks + " checks passed");
    }

    private static void check(boolean condition) {
        checks++;
        if (!condition) throw new AssertionError("Policy check failed: " + checks);
    }
}
