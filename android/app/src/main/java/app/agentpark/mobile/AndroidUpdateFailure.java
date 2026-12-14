package app.agentpark.mobile;

import java.io.IOException;

/** An update failure with a message written for the in-app status panel. */
final class AndroidUpdateFailure extends IOException {
    AndroidUpdateFailure(String message) { super(message); }
    AndroidUpdateFailure(String message, Throwable cause) { super(message, cause); }
}
