/// Initialization scripts injected into WebView2 before page scripts run.
/// They preserve the exact window.* contracts expected by WebUI and screen-annotations.

pub fn workspace_bridge_script() -> String {
    r#"
(function() {
  if (window.agentParkWorkspaceWindow) return;
  const invoke = (cmd, args) => window.__TAURI_INTERNALS__.invoke(cmd, args || {});
  let restartState = 'idle';
  let restartListener = null;
  let pendingNode = null;
  let nodeListener = null;

  Object.defineProperty(window, '__apWorkspaceHooks', {
    value: Object.freeze({
      emitRestart(state) {
        restartState = state;
        if (restartListener) restartListener(state);
      },
      emitNode(target) {
        if (nodeListener) nodeListener(target);
        else pendingNode = target;
      },
    }),
    configurable: false,
    enumerable: false,
    writable: false,
  });

  Object.defineProperty(window, 'agentParkWorkspaceWindow', {
    value: Object.freeze({
      close: () => { void invoke('workspace_close'); },
      setCaptionTone: (tone) => { void invoke('workspace_set_caption_tone', { tone }); },
      onRestartChanged(listener) {
        restartListener = listener;
        listener(restartState);
        return () => { if (restartListener === listener) restartListener = null; };
      },
      onNodeRequested(listener) {
        nodeListener = listener;
        if (pendingNode) {
          const target = pendingNode;
          pendingNode = null;
          listener(target);
        }
        return () => { if (nodeListener === listener) nodeListener = null; };
      },
    }),
    configurable: false,
    enumerable: true,
    writable: false,
  });
})();
"#
    .to_string()
}

pub fn node_window_bridge_script(target_json: &str, is_interaction: bool) -> String {
    format!(
        r#"
(function() {{
  if (window.agentParkNodeWindow) return;
  const invoke = (cmd, args) => window.__TAURI_INTERNALS__.invoke(cmd, args || {{}});
  const initialTarget = Object.freeze({target_json});
  let requestedSessionId = initialTarget.sessionId || null;
  const sessionListeners = new Set();
  const visibilityListeners = new Set();

  Object.defineProperty(window, '__apNodeHooks', {{
    value: Object.freeze({{
      emitSession(sessionId) {{
        requestedSessionId = sessionId;
        for (const listener of sessionListeners) listener(sessionId);
      }},
      emitVisibility(visible) {{
        for (const listener of visibilityListeners) listener(Boolean(visible));
      }},
    }}),
    configurable: false,
    enumerable: false,
    writable: false,
  }});

  Object.defineProperty(window, 'agentParkNodeWindow', {{
    value: Object.freeze({{
      target: initialTarget,
      onSessionRequested(listener) {{
        sessionListeners.add(listener);
        if (requestedSessionId) listener(requestedSessionId);
        return () => {{ sessionListeners.delete(listener); }};
      }},
      onVisibilityChanged(listener) {{
        let subscribed = true;
        let receivedUpdate = false;
        const wrapped = (visible) => {{
          receivedUpdate = true;
          if (subscribed) listener(visible);
        }};
        visibilityListeners.add(wrapped);
        invoke('node_window_visibility').then((visible) => {{
          if (subscribed && !receivedUpdate) listener(Boolean(visible));
        }}).catch((error) => {{
          if (subscribed) console.error('Unable to read the node window visibility:', error);
        }});
        return () => {{
          subscribed = false;
          visibilityListeners.delete(wrapped);
        }};
      }},
      ready: () => {{ void invoke('node_window_ready'); }},
      fail: (message) => {{ void invoke('node_window_fail', {{ message: String(message) }}); }},
      setMode: (mode, width, height, noteHeight) =>
        invoke('node_window_set_mode', {{
          mode,
          width,
          height,
          noteHeight: noteHeight === undefined ? null : noteHeight,
        }}),
      retarget: (nodeId) => invoke('node_window_retarget', {{ nodeId }}),
      toggleFullScreen: () => invoke('node_window_toggle_full_screen'),
      beginDrag: () => {{ void invoke('node_window_drag_start'); }},
      moveDrag: () => {{ void invoke('node_window_drag_move'); }},
      endDrag: () => {{ void invoke('node_window_drag_end'); }},
      beginResize: (edge) => {{ void invoke('node_window_resize_start', {{ edge }}); }},
      moveResize: () => {{ void invoke('node_window_resize_move'); }},
      endResize: () => {{ void invoke('node_window_resize_end'); }},
      minimize: () => {{ void invoke('node_window_minimize'); }},
      getAlwaysOnTop: () => invoke('node_window_get_always_on_top'),
      setAlwaysOnTop: (enabled) => invoke('node_window_set_always_on_top', {{ enabled }}),
      openInBrowser: () => invoke('node_window_open_in_browser'),
      openInWorkspace: (sessionId) =>
        invoke('node_window_open_in_workspace', {{ sessionId: sessionId === undefined ? null : sessionId }}),
      copyText: (text) => invoke('node_window_copy_text', {{ text }}),
      close: () => {{ void invoke('node_window_close'); }},
    }}),
    configurable: false,
    enumerable: true,
    writable: false,
  }});

  if (!{is_interaction}) {{
    window.addEventListener('keydown', (event) => {{
      if (event.key !== 'Escape' || event.repeat || event.defaultPrevented) return;
      if (document.querySelector('[role="dialog"][aria-modal="true"]')) return;
      event.preventDefault();
      void invoke('node_window_close');
    }});
  }}
}})();
"#
    )
}

pub fn annotation_bridge_script() -> String {
    r#"
(function() {
  if (window.annotations) return;
  const invoke = (cmd, args) => window.__TAURI_INTERNALS__.invoke(cmd, args || {});
  let listener = null;
  let pending = null;

  Object.defineProperty(window, '__apAnnotationReceive', {
    value: (payload) => {
      if (listener) listener(payload);
      else pending = payload;
    },
    configurable: false,
    enumerable: false,
    writable: false,
  });

  Object.defineProperty(window, 'annotations', {
    value: Object.freeze({
      receive(callback) {
        listener = callback;
        if (pending) {
          const value = pending;
          pending = null;
          callback(value);
        }
      },
      painted(id, error) {
        return invoke('annotation_painted', { id, error: error || null });
      },
    }),
    configurable: false,
    enumerable: true,
    writable: false,
  });
})();
"#
    .to_string()
}

pub fn hud_bridge_script() -> String {
    r#"
(function() {
  if (window.desktopHud) return;
  const invoke = (cmd, args) => window.__TAURI_INTERNALS__.invoke(cmd, args || {});
  let listener = null;
  let pending = null;

  Object.defineProperty(window, '__apHudUpdate', {
    value: (payload) => {
      if (listener) listener(payload);
      else pending = payload;
    },
    configurable: false,
    enumerable: false,
    writable: false,
  });

  Object.defineProperty(window, 'desktopHud', {
    value: Object.freeze({
      onUpdate(callback) {
        listener = callback;
        if (pending) {
          const value = pending;
          pending = null;
          callback(value);
        }
      },
      pause() { return invoke('hud_pause'); },
      stop() { return invoke('hud_stop'); },
    }),
    configurable: false,
    enumerable: true,
    writable: false,
  });
})();
"#
    .to_string()
}
