/**
 * Remote console — serves the full Roboot console UI adapted for relay mode.
 *
 * Changes from local console.html:
 * - WebSocket connects to relay instead of local server
 * - Sends {type:"client_hello"} on connect, {type:"chat",content:...} for messages
 * - Sidebar sessions disabled (no local iTerm2 access)
 * - TTS: daemon-side Edge TTS over encrypted WS (tts_request/tts_audio);
 *   speechSynthesis is the fallback when the daemon is unreachable
 * - Network panel disabled (no local /api/network-info)
 * - PWA service worker removed
 */

export function renderPairPage(sessionId: string, host: string, wsProtocol: string, token: string): string {
  const wsUrl = `${wsProtocol}://${host}/ws/client/${sessionId}?token=${encodeURIComponent(token)}`;

  // Full console.html with relay adaptations injected
  return CONSOLE_HTML.replace("__RELAY_WS_URL__", wsUrl);
}

const CONSOLE_HTML = `<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="theme-color" content="#e94560">
<title>Roboot Console</title>
<style>
* { margin: 0; padding: 0; box-sizing: border-box; }

:root {
  --bg: #0d1117;
  --surface: #161b22;
  --surface2: #1c2333;
  --border: rgba(255,255,255,0.06);
  --accent: #e94560;
  --green: #3fb950;
  --yellow: #d29922;
  --red: #f85149;
  --text: #e6edf3;
  --text-dim: #7d8590;
  --radius: 10px;
  --sidebar-w: 280px;
}

body {
  font-family: -apple-system, "PingFang SC", "SF Pro", system-ui, sans-serif;
  background: var(--bg);
  color: var(--text);
  height: 100vh;
  height: calc(var(--vh, 1vh) * 100);
  display: flex;
  overflow: hidden;
}

/* === SIDEBAR === */
.sidebar {
  width: var(--sidebar-w);
  background: var(--surface);
  border-right: 1px solid var(--border);
  display: flex; flex-direction: column; flex-shrink: 0;
}

.sidebar-header { padding: 16px; border-bottom: 1px solid var(--border); }

.sidebar-header h1 {
  font-size: 15px; font-weight: 600;
  display: flex; align-items: center; gap: 8px;
}

.sidebar-header h1 .logo {
  width: 24px; height: 24px; border-radius: 6px;
  background: linear-gradient(135deg, var(--accent), #533483);
  display: flex; align-items: center; justify-content: center;
  font-size: 13px; font-weight: 700;
}

.sidebar-header .count { font-size: 12px; color: var(--text-dim); margin-top: 4px; }

.session-list {
  flex: 1; overflow-y: auto; padding: 8px;
  -webkit-overflow-scrolling: touch;
}

.sidebar-footer { padding: 8px; border-top: 1px solid var(--border); }

.chat-tab {
  padding: 10px 12px; border-radius: 8px;
  cursor: pointer; font-size: 13px; font-weight: 500;
  display: flex; align-items: center; gap: 8px;
}
.chat-tab:hover { background: rgba(255,255,255,0.04); }
.chat-tab.active { background: rgba(233,69,96,0.12); color: var(--accent); }

.chat-tab .icon {
  width: 20px; height: 20px; border-radius: 5px;
  background: var(--accent);
  display: flex; align-items: center; justify-content: center;
  font-size: 11px; color: white;
}

/* === MAIN === */
.main { flex: 1; display: flex; flex-direction: column; min-width: 0; }

.panel { display: none; flex: 1; flex-direction: column; overflow: hidden; }
.panel.visible { display: flex; }

.panel-header {
  padding: 12px 20px; border-bottom: 1px solid var(--border);
  display: flex; align-items: center; gap: 12px;
  background: var(--surface); flex-shrink: 0;
}
.panel-header .title { flex: 1; }
.panel-header .title h2 { font-size: 14px; font-weight: 600; }
.panel-header .title .meta { font-size: 11px; color: var(--text-dim); margin-top: 2px; }

.panel-header button {
  padding: 5px 12px; border: none; border-radius: 6px;
  font-size: 12px; cursor: pointer; font-family: inherit;
  background: var(--surface2); color: var(--text);
}
.panel-header button:hover { background: rgba(255,255,255,0.1); }
.panel-header button.on { background: var(--accent); color: white; }

/* Chat */
.chat-messages {
  flex: 1; overflow-y: auto; padding: 16px 20px;
  display: flex; flex-direction: column; gap: 10px;
  -webkit-overflow-scrolling: touch;
}
.chat-messages::-webkit-scrollbar { width: 4px; }
.chat-messages::-webkit-scrollbar-thumb { background: rgba(255,255,255,0.08); border-radius: 2px; }

.chat-msg {
  max-width: 80%; padding: 9px 13px;
  border-radius: var(--radius); font-size: 13.5px;
  line-height: 1.55; word-break: break-word;
  animation: fadeUp 0.15s ease;
}
@keyframes fadeUp { from{opacity:0;transform:translateY(6px)} to{opacity:1;transform:translateY(0)} }

.chat-msg.user { align-self: flex-end; background: #1f3a5f; border-bottom-right-radius: 4px; }
.chat-msg.bot { align-self: flex-start; background: var(--surface2); border-bottom-left-radius: 4px; }

.chat-msg.thinking {
  align-self: flex-start; color: var(--text-dim);
  background: transparent; font-size: 12px; padding: 6px 0;
}
.chat-msg.thinking::after { content:""; animation: dots 1.2s steps(4) infinite; }
@keyframes dots { 0%{content:""} 25%{content:"."} 50%{content:".."} 75%{content:"..."} }

.chat-msg pre {
  background: rgba(0,0,0,0.3); padding: 6px 8px; border-radius: 6px;
  margin-top: 5px; overflow-x: auto; font-size: 12px;
  font-family: "SF Mono", "Menlo", monospace;
}
.chat-msg code {
  background: rgba(0,0,0,0.2); padding: 1px 4px; border-radius: 3px;
  font-size: 12px; font-family: "SF Mono", "Menlo", monospace;
}

.tools-badge {
  font-size: 10px; color: var(--accent);
  background: rgba(233,69,96,0.1);
  padding: 2px 7px; border-radius: 8px;
  margin-top: 5px; display: inline-block;
}

.toast {
  position: fixed; top: 16px; right: 16px;
  background: var(--green); color: white;
  padding: 8px 16px; border-radius: 8px;
  font-size: 12px; opacity: 0; transition: opacity 0.25s; z-index: 50;
}
.toast.show { opacity: 1; }

/* Proactive notifications (type:"notify" frames). Mobile-first: pinned to
   bottom, stacked upward, shorter auto-dismiss than desktop. */
.notify-stack {
  position: fixed; left: 12px; right: 12px;
  bottom: calc(16px + env(safe-area-inset-bottom));
  display: flex; flex-direction: column-reverse; gap: 8px;
  z-index: 70;
  pointer-events: none;
}
.notify-toast {
  pointer-events: auto;
  background: var(--surface);
  border: 1px solid var(--border);
  border-left: 3px solid var(--accent);
  color: var(--text);
  padding: 10px 14px; border-radius: 10px;
  font-size: 14px; line-height: 1.4;
  box-shadow: 0 6px 20px rgba(0,0,0,0.5);
  cursor: pointer;
  animation: notifySlideUp 0.22s ease;
  word-break: break-word;
}
.notify-toast.closing { animation: notifySlideDown 0.18s ease forwards; }
@keyframes notifySlideUp {
  from { opacity: 0; transform: translateY(18px); }
  to { opacity: 1; transform: translateY(0); }
}
@keyframes notifySlideDown {
  from { opacity: 1; transform: translateY(0); }
  to { opacity: 0; transform: translateY(18px); }
}

/* Notification history pane */
.notify-drawer {
  position: fixed; top: 0; right: -360px;
  width: 340px; max-width: 92vw;
  height: 100vh; height: calc(var(--vh, 1vh) * 100);
  background: var(--surface);
  border-left: 1px solid var(--border);
  z-index: 120;
  transition: right 0.25s ease;
  display: flex; flex-direction: column;
}
.notify-drawer.open { right: 0; }
.notify-drawer-header {
  padding: 14px 16px; border-bottom: 1px solid var(--border);
  display: flex; align-items: center; gap: 10px; flex-shrink: 0;
}
.notify-drawer-header h3 { font-size: 14px; font-weight: 600; flex: 1; }
.notify-drawer-header button {
  background: transparent; border: none; color: var(--text-dim);
  font-size: 16px; cursor: pointer; padding: 4px 8px; border-radius: 6px;
}
.notify-drawer-header button:hover { background: rgba(255,255,255,0.06); color: var(--text); }
.notify-drawer-list { flex: 1; overflow-y: auto; padding: 8px; -webkit-overflow-scrolling: touch; }
.notify-drawer-item {
  padding: 10px 12px; margin-bottom: 6px;
  background: var(--surface2); border-radius: 8px;
  font-size: 13px; line-height: 1.4;
  border-left: 3px solid var(--accent);
  word-break: break-word;
}
.notify-drawer-item .ts { font-size: 11px; color: var(--text-dim); margin-top: 4px; }
.notify-drawer-empty { padding: 24px; text-align: center; color: var(--text-dim); font-size: 13px; }
.notify-drawer-backdrop {
  display: none; position: fixed; top: 0; left: 0;
  width: 100%; height: 100%;
  background: rgba(0,0,0,0.4); z-index: 119;
}
.notify-drawer-backdrop.open { display: block; }

/* Bell button pinned above input (floating, small). Tapping opens history. */
.notify-bell {
  position: fixed; right: 12px;
  bottom: calc(72px + env(safe-area-inset-bottom));
  width: 40px; height: 40px; border-radius: 50%;
  background: var(--surface2); border: 1px solid var(--border);
  color: var(--text); font-size: 18px; cursor: pointer;
  display: none; align-items: center; justify-content: center;
  z-index: 55; box-shadow: 0 4px 12px rgba(0,0,0,0.4);
  padding: 0;
}
.notify-bell.has-items { display: flex; }
.notify-bell .badge {
  position: absolute; top: -4px; right: -4px;
  background: var(--accent); color: white;
  font-size: 10px; font-weight: 600;
  padding: 2px 6px; border-radius: 10px;
  min-width: 18px; text-align: center;
}
.notify-bell .badge.hidden { display: none; }

/* Soul-review modal: agent is asking permission to write to soul.md.
   Blocking — no backdrop-click dismissal. Centered on desktop; bottom
   sheet on narrow viewports. */
.soul-review-backdrop {
  display: none;
  position: fixed; top: 0; left: 0;
  width: 100%; height: 100%;
  background: rgba(0,0,0,0.6);
  z-index: 200;
  align-items: center; justify-content: center;
  padding: 20px;
}
.soul-review-backdrop.open { display: flex; }
.soul-review-modal {
  width: 100%; max-width: 560px;
  max-height: 86vh;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 12px;
  box-shadow: 0 12px 40px rgba(0,0,0,0.6);
  display: flex; flex-direction: column;
  animation: soulReviewIn 0.2s ease;
}
@keyframes soulReviewIn {
  from { opacity: 0; transform: translateY(14px) scale(0.98); }
  to { opacity: 1; transform: translateY(0) scale(1); }
}
.soul-review-header {
  padding: 14px 18px;
  border-bottom: 1px solid var(--border);
  display: flex; align-items: center; gap: 10px;
  flex-shrink: 0;
}
.soul-review-header .title { font-size: 14px; font-weight: 600; flex: 1; }
.soul-review-header .origin {
  font-size: 11px; color: var(--text-dim);
  font-family: "SF Mono","Menlo",monospace;
}
.soul-review-diff {
  flex: 1; overflow: auto;
  padding: 12px 16px;
  background: var(--bg);
  font-family: "SF Mono","Menlo",monospace;
  font-size: 12px; line-height: 1.5;
  white-space: pre; word-break: normal;
  color: var(--text);
  -webkit-overflow-scrolling: touch;
}
.soul-review-diff .diff-add { color: var(--green); }
.soul-review-diff .diff-del { color: var(--red); }
.soul-review-diff .diff-hdr { color: var(--text-dim); }
.soul-review-timer { padding: 8px 18px 0 18px; flex-shrink: 0; }
.soul-review-timer-bar {
  height: 3px; background: var(--surface2); border-radius: 2px; overflow: hidden;
}
.soul-review-timer-fill {
  height: 100%; background: var(--accent); width: 100%;
  transition: width 1s linear;
}
.soul-review-timer-label {
  font-size: 11px; color: var(--text-dim);
  margin-top: 4px; text-align: right;
}
.soul-review-actions {
  padding: 12px 18px 16px 18px;
  display: flex; gap: 10px; justify-content: flex-end;
  flex-shrink: 0;
}
.soul-review-actions button {
  padding: 8px 18px; border: none; border-radius: 8px;
  font-size: 13px; font-weight: 600; cursor: pointer; font-family: inherit;
}
.soul-review-actions button:disabled { opacity: 0.4; cursor: default; }
.soul-review-allow { background: var(--accent); color: white; }
.soul-review-deny { background: var(--surface2); color: var(--text); }
.soul-review-allow:hover:not(:disabled) { opacity: 0.9; }
.soul-review-deny:hover:not(:disabled) { background: rgba(255,255,255,0.08); }

/* Tool-approval modal: agent is asking permission to run a gated tool
   call (today: shell with a danger pattern). Same blocking shape as
   soul-review; allow button is red — friction for dangerous actions. */
.tool-approval-backdrop {
  display: none;
  position: fixed; top: 0; left: 0;
  width: 100%; height: 100%;
  background: rgba(0,0,0,0.6);
  z-index: 200;
  align-items: center; justify-content: center;
  padding: 20px;
}
.tool-approval-backdrop.open { display: flex; }
.tool-approval-modal {
  width: 100%; max-width: 560px;
  max-height: 86vh;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 12px;
  box-shadow: 0 12px 40px rgba(0,0,0,0.6);
  display: flex; flex-direction: column;
  animation: soulReviewIn 0.2s ease;
}
.tool-approval-header {
  padding: 14px 18px;
  border-bottom: 1px solid var(--border);
  display: flex; align-items: center; gap: 10px;
  flex-shrink: 0;
}
.tool-approval-header .title { font-size: 14px; font-weight: 600; flex: 1; }
.tool-approval-header .origin {
  font-size: 11px; color: var(--text-dim);
  font-family: "SF Mono","Menlo",monospace;
}
.tool-approval-danger {
  padding: 10px 18px;
  background: rgba(255, 80, 80, 0.12);
  border-bottom: 1px solid rgba(255, 80, 80, 0.3);
  color: var(--red);
  font-size: 12px; font-weight: 600;
  flex-shrink: 0;
  display: none;
}
.tool-approval-danger.show { display: block; }
.tool-approval-cmd {
  flex: 1; overflow: auto;
  padding: 14px 18px;
  background: var(--bg);
  font-family: "SF Mono","Menlo",monospace;
  font-size: 12.5px; line-height: 1.5;
  white-space: pre-wrap; word-break: break-all;
  color: var(--text);
  -webkit-overflow-scrolling: touch;
}
.tool-approval-timer { padding: 8px 18px 0 18px; flex-shrink: 0; }
.tool-approval-timer-bar {
  height: 3px; background: var(--surface2); border-radius: 2px; overflow: hidden;
}
.tool-approval-timer-fill {
  height: 100%; background: var(--accent); width: 100%;
  transition: width 1s linear;
}
.tool-approval-timer-label {
  font-size: 11px; color: var(--text-dim);
  margin-top: 4px; text-align: right;
}
.tool-approval-actions {
  padding: 12px 18px 16px 18px;
  display: flex; gap: 10px; justify-content: flex-end;
  flex-shrink: 0;
}
.tool-approval-actions button {
  padding: 8px 18px; border: none; border-radius: 8px;
  font-size: 13px; font-weight: 600; cursor: pointer; font-family: inherit;
}
.tool-approval-actions button:disabled { opacity: 0.4; cursor: default; }
.tool-approval-allow { background: var(--red); color: white; }
.tool-approval-deny { background: var(--surface2); color: var(--text); }
.tool-approval-allow:hover:not(:disabled) { opacity: 0.9; }
.tool-approval-deny:hover:not(:disabled) { background: rgba(255,255,255,0.08); }

@media (max-width: 560px) {
  /* Bottom sheet on narrow screens — swipe-friendly, full-width. */
  .soul-review-backdrop,
  .tool-approval-backdrop { padding: 0; align-items: flex-end; }
  .soul-review-modal,
  .tool-approval-modal {
    max-width: 100%; max-height: 90vh;
    border-radius: 16px 16px 0 0;
    padding-bottom: env(safe-area-inset-bottom);
  }
}

/* Input bar */
.input-bar {
  padding: 10px 14px; border-top: 1px solid var(--border);
  display: flex; gap: 8px; align-items: flex-end;
  background: var(--surface); flex-shrink: 0;
}

.input-bar textarea {
  flex: 1; background: var(--bg);
  border: 1px solid var(--border); border-radius: 8px;
  padding: 8px 12px; color: var(--text); font-size: 13px;
  resize: none; outline: none; max-height: 100px; line-height: 1.4;
}
.input-bar textarea:focus { border-color: var(--accent); }
.input-bar textarea::placeholder { color: var(--text-dim); }

.input-bar button {
  width: 34px; height: 34px; border: none; border-radius: 8px;
  background: var(--accent); color: white; font-size: 15px;
  cursor: pointer; flex-shrink: 0;
}
.input-bar button:disabled { opacity: 0.3; cursor: default; }

/* Session list items */
.session-item {
  padding: 10px 12px; border-radius: 8px;
  cursor: pointer; margin-bottom: 2px;
  transition: background 0.12s;
  display: flex; align-items: center; gap: 8px;
}
.session-item:hover { background: rgba(255,255,255,0.04); }
.session-item.active { background: rgba(233,69,96,0.12); }
.session-item .dot {
  width: 6px; height: 6px; border-radius: 50%;
  background: var(--green); flex-shrink: 0;
}
.session-item .dot.waiting { background: var(--yellow); animation: pulse 1.5s ease infinite; }
@keyframes pulse { 0%,100% { opacity: 1; } 50% { opacity: 0.35; } }
.session-item .label { font-size: 13px; font-weight: 500; flex: 1; }

/* Confirm bar — shown when Claude Code is waiting for approval */
.confirm-bar {
  display: none;
  padding: 10px 14px;
  border-top: 1px solid var(--border);
  background: rgba(210,153,34,0.08);
  align-items: center; gap: 10px; flex-shrink: 0;
}
.confirm-bar.visible { display: flex; }
.confirm-bar .prompt {
  flex: 1; font-size: 12.5px; color: var(--yellow);
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  font-family: "SF Mono","Menlo",monospace;
}
.confirm-bar button {
  padding: 6px 14px; border: none; border-radius: 6px;
  font-size: 12.5px; cursor: pointer; font-family: inherit; font-weight: 600;
}
.btn-allow { background: var(--green); color: #000; }
.btn-deny { background: var(--red); color: white; }
.btn-allow:hover { opacity: 0.9; }
.btn-deny:hover { opacity: 0.9; }

/* Terminal */
.terminal {
  flex: 1; overflow-y: auto; padding: 14px 18px;
  font-family: "SF Mono", "Menlo", monospace;
  font-size: 12.5px; line-height: 1.55;
  white-space: pre-wrap; word-break: break-all;
  color: #adbac7; background: var(--bg);
  -webkit-overflow-scrolling: touch;
}

/* Connection status bar */
.conn-status {
  padding: 4px 20px; font-size: 11px; text-align: center;
  background: rgba(248,81,73,0.15); color: var(--red);
  display: none;
}
.conn-status.show { display: block; }
.conn-status.online { background: rgba(63,185,80,0.1); color: var(--green); }

/* === MOBILE RESPONSIVE === */
@media (max-width: 768px) {
  :root { --sidebar-w: 0px; }
  body { flex-direction: column; }

  .sidebar {
    position: fixed; top: 0; left: -280px; width: 280px;
    height: 100vh; height: calc(var(--vh, 1vh) * 100);
    z-index: 100; transition: left 0.3s ease;
    box-shadow: 2px 0 12px rgba(0,0,0,0.5);
  }
  .sidebar.open { left: 0; }

  .main {
    width: 100%;
    height: 100vh; height: calc(var(--vh, 1vh) * 100);
  }

  .mobile-header {
    display: flex !important;
    padding: 12px 16px;
    background: var(--surface);
    border-bottom: 1px solid var(--border);
    align-items: center; gap: 12px;
  }

  .menu-toggle {
    width: 36px; height: 36px; border: none;
    background: var(--surface2); color: var(--text);
    border-radius: 8px; font-size: 18px; cursor: pointer;
    display: flex; align-items: center; justify-content: center;
  }

  .mobile-header .title { flex: 1; font-size: 15px; font-weight: 600; }

  .panel-header { display: none; }

  .chat-messages { padding: 12px; padding-bottom: 80px !important; }

  .input-bar {
    padding: 8px 12px;
    padding-bottom: calc(8px + env(safe-area-inset-bottom) + 60px);
    position: relative; z-index: 10;
  }

  .input-bar textarea { font-size: 16px !important; }

  .chat-msg { max-width: 90%; font-size: 14px; }

  .sidebar-backdrop {
    display: none; position: fixed; top: 0; left: 0;
    width: 100%; height: 100%;
    background: rgba(0,0,0,0.5); z-index: 99;
  }
  .sidebar-backdrop.open { display: block; }
}

@media (min-width: 769px) {
  .mobile-header { display: none; }
  .sidebar-backdrop { display: none !important; }
}
</style>
</head>
<body>

<div class="sidebar-backdrop" id="sidebar-backdrop" onclick="closeSidebar()"></div>

<div class="sidebar" id="sidebar">
  <div class="sidebar-header">
    <h1><span class="logo">R</span> Roboot</h1>
    <div class="count" id="session-count"></div>
  </div>
  <div class="session-list" id="session-list"></div>
  <div class="sidebar-footer">
    <div class="chat-tab active" id="chat-tab" onclick="showChat()">
      <span class="icon">AI</span> Roboot Chat
    </div>
  </div>
</div>

<div class="main">
  <div class="mobile-header">
    <button class="menu-toggle" onclick="toggleSidebar()">&#9776;</button>
    <div class="title" id="mobile-title">Roboot</div>
  </div>

  <div class="conn-status" id="conn-status">Connecting...</div>

  <div class="panel" id="panel-session">
    <div class="panel-header">
      <div class="title">
        <h2 id="sv-title"></h2>
        <div class="meta" id="sv-meta"></div>
      </div>
      <button id="auto-btn" onclick="toggleAuto()">Auto Refresh</button>
    </div>
    <div class="terminal" id="terminal"></div>
    <div class="confirm-bar" id="confirm-bar">
      <span class="prompt" id="confirm-prompt">Waiting for confirmation...</span>
      <button class="btn-allow" onclick="quickSend('y')">Allow</button>
      <button class="btn-deny" onclick="quickSend('n')">Deny</button>
    </div>
    <div class="input-bar">
      <textarea id="txt-session" rows="1" placeholder="Send to this session..." style="font-family:'SF Mono','Menlo',monospace;"></textarea>
      <button onclick="sendToSession()">&#8593;</button>
    </div>
  </div>

  <div class="panel visible" id="panel-chat">
    <div class="panel-header">
      <div class="title">
        <h2 id="chat-title">Roboot</h2>
        <div class="meta" id="chat-meta">Remote via relay</div>
      </div>
      <button id="jarvis-btn" onclick="toggleJarvis()" style="padding:5px 14px;border:none;border-radius:6px;font-size:12px;cursor:pointer;font-family:inherit;background:var(--surface2);color:var(--text);">JARVIS</button>
    </div>
    <div id="jarvis-orb" style="display:none;flex-shrink:0;padding:20px 0;text-align:center;">
      <div id="orb" style="width:80px;height:80px;border-radius:50%;margin:0 auto;background:radial-gradient(circle,rgba(233,69,96,0.6),rgba(83,52,131,0.3));box-shadow:0 0 40px rgba(233,69,96,0.3);transition:all 0.3s;"></div>
      <div id="jarvis-status" style="margin-top:10px;font-size:13px;color:var(--text-dim);"></div>
    </div>
    <div class="chat-messages" id="chat-messages"></div>
    <div class="input-bar">
      <button id="mic-btn" onclick="toggleMic()" title="Voice input" style="width:34px;height:34px;border:none;border-radius:8px;background:var(--surface2);color:var(--text-dim);font-size:16px;cursor:pointer;flex-shrink:0;">&#127908;</button>
      <textarea id="txt-chat" rows="1" placeholder="Say something..."></textarea>
      <button id="chat-send-btn" onclick="chatSend()">&#8593;</button>
    </div>
  </div>
</div>

<div class="toast" id="toast"></div>

<!-- Proactive notifications (type:"notify" frames, post-decrypt) -->
<div class="notify-stack" id="notify-stack"></div>
<button class="notify-bell" id="notify-bell" onclick="openNotifyDrawer()" title="Notifications">
  &#128276;<span class="badge hidden" id="notify-badge">0</span>
</button>
<!-- Soul-review modal (soul.md write confirmation). No onclick on backdrop. -->
<div class="soul-review-backdrop" id="soul-review-backdrop">
  <div class="soul-review-modal" role="dialog" aria-modal="true" aria-labelledby="soul-review-title">
    <div class="soul-review-header">
      <div class="title" id="soul-review-title">Soul 修改确认</div>
      <div class="origin" id="soul-review-origin"></div>
    </div>
    <div class="soul-review-diff" id="soul-review-diff"></div>
    <div class="soul-review-timer">
      <div class="soul-review-timer-bar"><div class="soul-review-timer-fill" id="soul-review-timer-fill"></div></div>
      <div class="soul-review-timer-label" id="soul-review-timer-label">30s</div>
    </div>
    <div class="soul-review-actions">
      <button class="soul-review-deny" id="soul-review-deny" onclick="soulReviewDecide(false)">拒绝</button>
      <button class="soul-review-allow" id="soul-review-allow" onclick="soulReviewDecide(true)">允许</button>
    </div>
  </div>
</div>

<!-- Tool-approval modal — same blocking shape as soul-review, but the
     allow button is red; we don't want dangerous actions to feel default. -->
<div class="tool-approval-backdrop" id="tool-approval-backdrop">
  <div class="tool-approval-modal" role="dialog" aria-modal="true" aria-labelledby="tool-approval-title">
    <div class="tool-approval-header">
      <div class="title" id="tool-approval-title">工具调用确认</div>
      <div class="origin" id="tool-approval-origin"></div>
    </div>
    <div class="tool-approval-danger" id="tool-approval-danger"></div>
    <div class="tool-approval-cmd" id="tool-approval-cmd"></div>
    <div class="tool-approval-timer">
      <div class="tool-approval-timer-bar"><div class="tool-approval-timer-fill" id="tool-approval-timer-fill"></div></div>
      <div class="tool-approval-timer-label" id="tool-approval-timer-label">30s</div>
    </div>
    <div class="tool-approval-actions">
      <button class="tool-approval-deny" id="tool-approval-deny" onclick="toolApprovalDecide(false)">拒绝</button>
      <button class="tool-approval-allow" id="tool-approval-allow" onclick="toolApprovalDecide(true)">允许</button>
    </div>
  </div>
</div>

<div class="notify-drawer-backdrop" id="notify-drawer-backdrop" onclick="closeNotifyDrawer()"></div>
<div class="notify-drawer" id="notify-drawer">
  <div class="notify-drawer-header">
    <h3>&#128276; 通知</h3>
    <button onclick="clearNotifyHistory()" title="Clear">清空</button>
    <button onclick="closeNotifyDrawer()" title="Close">&#10005;</button>
  </div>
  <div class="notify-drawer-list" id="notify-drawer-list">
    <div class="notify-drawer-empty">暂无通知</div>
  </div>
</div>

<script>
var RELAY_WS_URL = "__RELAY_WS_URL__";
// Strip ?token= from the visible URL bar immediately (preserve #fp= fragment)
// so the pairing secret doesn't linger in browser history or screenshots.
try {
  if (window.location.search && window.location.search.indexOf('token=') !== -1) {
    window.history.replaceState(null, '', window.location.pathname + window.location.hash);
  }
} catch (_) {}
var ws = null;
var thinkingEl = null;
var streamBubble = null;
var streamText = '';
var streamSpokenFired = false;
var renderTimer = null;
var connected = false;
var reconnectDelay = 1000;
var sessions = [];
var currentId = null;
// autoOn = user intent (stays true even when we pause the timer because the
// tab is hidden); autoTimer = actual setInterval handle, nulled when paused.
var autoOn = false;
var autoTimer = null;
// True once the user has opened the sidebar (or we're on desktop where it's
// always visible). Persists across reconnects so the daemon re-subscribes.
var sessionsWanted = false;
// Per-session incremental cursor. undefined => need full initial fetch.
var lastLineBySession = {};
// Pattern matches Claude Code waiting-for-approval prompts. Scanned over
// the last ~10 lines of terminal output each refresh; when a pattern hits,
// the confirm bar appears with Allow/Deny buttons that send y/n.
var CONFIRM_PATTERNS = [
  /Do you want to proceed/i, /\\[Y\\/n\\]/, /\\[y\\/N\\]/, /\\(y\\/n\\)/i,
  /Allow|Deny/, /allow this/i, /approve this/i,
  /Press Enter to continue/i, /Do you want to/i, /Shall I/i,
  /要继续吗/, /是否允许/, /确认/,
];
var ANSI_RE = /\\x1b\\[[0-9;?]*[ -\\/]*[@-~]|\\x1b\\].*?(?:\\x07|\\x1b\\\\)/g;
function stripAnsi(s) { return s.replace(ANSI_RE, ''); }
// True between chatSend() and the next done/response/error frame. Tracked
// explicitly (not inferred from streamBubble) because streamBubble is null
// before the first delta arrives, so "in-flight but nothing rendered yet"
// would otherwise look idle.
var chatPending = false;
function updateSendBtn() {
  var b = document.getElementById('chat-send-btn');
  if (!b) return;
  b.disabled = _revoked || chatPending || !ws || ws.readyState !== 1;
}
// Heartbeat: send ping every 30s; if no pong within 60s close + reconnect.
var HEARTBEAT_INTERVAL_MS = 30000;
var HEARTBEAT_TIMEOUT_MS = 60000;
var _hbPingTimer = null;
var _hbWatchdog = null;
var _lastPongAt = 0;
// Revoked flag -- when set, suppress auto-reconnect and show final screen.
var _revoked = false;

// === E2EE state ===
// Each WebSocket connection gets a fresh ECDH keypair + derived AES-GCM key.
// All app messages are wrapped in {type:"encrypted",iv,ct}; the handshake
// itself travels in the clear so the Cloudflare relay can still route it.
// client_id is derived from the client's own ephemeral pubkey, so a
// token-holder cannot impersonate another client's routing slot.
var CLIENT_ID = null;      // set in startHandshake after keypair is generated
var e2eeKey = null;        // CryptoKey for AES-GCM (after handshake)
var e2eeReady = false;     // true once both pubkeys have been exchanged
var e2eeKeypair = null;    // our ephemeral ECDH keypair for this WS
var preHandshakeQueue = []; // outbound app messages buffered until handshake done
var DEBUG_E2EE = false;    // flip to true in devtools to log (meta only, no plaintext)

function _b64FromBytes(bytes) {
  var s = '';
  for (var i = 0; i < bytes.length; i++) s += String.fromCharCode(bytes[i]);
  return btoa(s);
}
function _bytesFromB64(b64) {
  var s = atob(b64);
  var out = new Uint8Array(s.length);
  for (var i = 0; i < s.length; i++) out[i] = s.charCodeAt(i);
  return out;
}
function _hex(bytes) {
  var out = '';
  for (var i = 0; i < bytes.length; i++) {
    var h = bytes[i].toString(16);
    out += h.length === 1 ? '0' + h : h;
  }
  return out;
}
// RFC 4648 base32 of a Uint8Array, no padding. Matches Python's
// base64.b32encode(...).rstrip('=') output byte-for-byte.
function _base32(bytes) {
  var A = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567';
  var bits = 0, value = 0, out = '';
  for (var i = 0; i < bytes.length; i++) {
    value = (value << 8) | bytes[i];
    bits += 8;
    while (bits >= 5) {
      out += A[(value >>> (bits - 5)) & 31];
      bits -= 5;
    }
  }
  if (bits > 0) out += A[(value << (5 - bits)) & 31];
  return out;
}
async function _sha256(bytes) {
  return new Uint8Array(await crypto.subtle.digest('SHA-256', bytes));
}
// Read the daemon identity fingerprint from the URL fragment. Fragments are
// never sent to the server by any browser, so this value cannot be spoofed
// by a compromised relay — only by someone who controls the user's initial
// link delivery (e.g. swaps the QR code physically).
function _urlFingerprint() {
  var m = (location.hash || '').match(/(?:^#|[#&])fp=([A-Za-z0-9]+)/);
  return m ? m[1].toLowerCase() : '';
}

function resetE2EE() {
  e2eeKey = null;
  e2eeReady = false;
  e2eeKeypair = null;
  preHandshakeQueue = [];
}

async function startHandshake() {
  // Generate an ephemeral P-256 keypair, ship the raw pubkey to the daemon.
  // deriveBits is needed so we can feed the ECDH output through HKDF
  // below — WebCrypto can't chain ECDH -> HKDF in a single deriveKey call.
  e2eeKeypair = await crypto.subtle.generateKey(
    { name: 'ECDH', namedCurve: 'P-256' }, false, ['deriveBits']
  );
  var rawPub = new Uint8Array(
    await crypto.subtle.exportKey('raw', e2eeKeypair.publicKey)
  );
  // client_id = SHA256(client_ephemeral_pub)[:16] in hex. Deterministic +
  // cryptographically bound to the key, so a token-holder can't claim
  // someone else's client_id without finding a pubkey collision.
  var pubHash = await _sha256(rawPub);
  CLIENT_ID = _hex(pubHash.slice(0, 16));
  ws.send(JSON.stringify({
    type: 'e2ee_handshake',
    client_id: CLIENT_ID,
    pubkey: _b64FromBytes(rawPub)
  }));
  if (DEBUG_E2EE) console.log('[e2ee] handshake sent', CLIENT_ID);
}

async function completeHandshake(frame) {
  // Step 0: verify daemon identity before trusting anything else.
  // The daemon's ephemeral ECDH pubkey is signed by its long-term ed25519
  // key. The fingerprint of that long-term key was delivered out-of-band
  // in the URL fragment (which never touches the relay).
  if (!frame.id_pubkey || !frame.sig) {
    throw new Error('handshake reply missing identity/signature — daemon needs upgrade?');
  }
  var expectedFp = _urlFingerprint();
  if (!expectedFp) {
    throw new Error('pairing URL missing #fp=... fragment — rescan QR');
  }
  var idPubBytes = _bytesFromB64(frame.id_pubkey);
  if (idPubBytes.length !== 32) throw new Error('bad id_pubkey length');
  var idHash = await _sha256(idPubBytes);
  var actualFp = _base32(idHash.slice(0, 16)).toLowerCase();
  if (actualFp !== expectedFp) {
    throw new Error('identity fingerprint mismatch (expected ' + expectedFp + ', got ' + actualFp + ') — possible MITM');
  }

  var daemonPubBytes = _bytesFromB64(frame.pubkey);
  var clientPubBytes = new Uint8Array(
    await crypto.subtle.exportKey('raw', e2eeKeypair.publicKey)
  );
  // Signature domain: daemon_pub ‖ client_pub ‖ client_id (ASCII bytes).
  // All three pieces are fixed-length so concat is unambiguous.
  var clientIdBytes = new TextEncoder().encode(CLIENT_ID);
  var sigInput = new Uint8Array(daemonPubBytes.length + clientPubBytes.length + clientIdBytes.length);
  sigInput.set(daemonPubBytes, 0);
  sigInput.set(clientPubBytes, daemonPubBytes.length);
  sigInput.set(clientIdBytes, daemonPubBytes.length + clientPubBytes.length);
  var sigBytes = _bytesFromB64(frame.sig);
  var idKey;
  try {
    idKey = await crypto.subtle.importKey('raw', idPubBytes, { name: 'Ed25519' }, false, ['verify']);
  } catch (e) {
    throw new Error('this browser lacks WebCrypto Ed25519 support — upgrade (Chrome 113+, Safari 17+, Firefox 129+)');
  }
  var sigOk = await crypto.subtle.verify({ name: 'Ed25519' }, idKey, sigBytes, sigInput);
  if (!sigOk) throw new Error('handshake signature invalid — possible MITM');

  // Step 1: ECDH -> 256-bit shared secret (raw bits). Only runs after the
  // daemon identity has been proven.
  var daemonPub = await crypto.subtle.importKey(
    'raw', daemonPubBytes,
    { name: 'ECDH', namedCurve: 'P-256' }, false, []
  );
  // Step 1: ECDH -> 256-bit shared secret (raw bits)
  var sharedBits = await crypto.subtle.deriveBits(
    { name: 'ECDH', public: daemonPub },
    e2eeKeypair.privateKey,
    256
  );
  // Step 2: import as HKDF key material
  var hkdfKey = await crypto.subtle.importKey(
    'raw', sharedBits, { name: 'HKDF' }, false, ['deriveKey']
  );
  // Step 3: HKDF-SHA256 -> AES-GCM key (same info string as the Python side)
  e2eeKey = await crypto.subtle.deriveKey(
    {
      name: 'HKDF',
      hash: 'SHA-256',
      salt: new Uint8Array(0),
      info: new TextEncoder().encode('roboot-relay-e2ee-v1')
    },
    hkdfKey,
    { name: 'AES-GCM', length: 256 },
    false, ['encrypt', 'decrypt']
  );
  e2eeReady = true;
  if (DEBUG_E2EE) console.log('[e2ee] handshake complete');
  // Flush any app messages queued before the key was ready
  var q = preHandshakeQueue; preHandshakeQueue = [];
  for (var i = 0; i < q.length; i++) { secureSend(q[i]); }
}

async function secureSend(payload) {
  // Encrypt + ship a JSON app message. Silently queues if the handshake
  // hasn't finished yet so UI code never has to think about timing.
  if (!ws || ws.readyState !== 1) return;
  if (!e2eeReady) { preHandshakeQueue.push(payload); return; }
  var iv = new Uint8Array(12);
  crypto.getRandomValues(iv);
  var plaintext = new TextEncoder().encode(JSON.stringify(payload));
  var ctBuf = await crypto.subtle.encrypt(
    { name: 'AES-GCM', iv: iv }, e2eeKey, plaintext
  );
  ws.send(JSON.stringify({
    type: 'encrypted',
    client_id: CLIENT_ID,
    iv: _b64FromBytes(iv),
    ct: _b64FromBytes(new Uint8Array(ctBuf))
  }));
  if (DEBUG_E2EE) console.log('[e2ee] sent', payload.type, 'ct=' + ctBuf.byteLength + 'B');
}

async function secureDecrypt(envelope) {
  if (!e2eeReady) throw new Error('no key');
  var iv = _bytesFromB64(envelope.iv);
  var ct = _bytesFromB64(envelope.ct);
  var ptBuf = await crypto.subtle.decrypt(
    { name: 'AES-GCM', iv: iv }, e2eeKey, ct
  );
  return JSON.parse(new TextDecoder().decode(ptBuf));
}

// === Mobile Sidebar ===
function toggleSidebar() {
  var sb = document.getElementById('sidebar');
  var opening = !sb.classList.contains('open');
  sb.classList.toggle('open');
  document.getElementById('sidebar-backdrop').classList.toggle('open');
  // First open on mobile: subscribe to sessions now that the user actually
  // wants to see the list. Subsequent reconnects re-fetch automatically.
  if (opening && !sessionsWanted) {
    sessionsWanted = true;
    loadSessions();
  }
}
function closeSidebar() {
  document.getElementById('sidebar').classList.remove('open');
  document.getElementById('sidebar-backdrop').classList.remove('open');
}

// === Connection Status ===
function setConnStatus(text, online) {
  var el = document.getElementById('conn-status');
  el.textContent = text;
  el.className = 'conn-status show' + (online ? ' online' : '');
  if (online) {
    setTimeout(function() { el.classList.remove('show'); }, 2000);
  }
}

// === Markdown (XSS-safe: escape raw HTML before applying formatting) ===
function escapeHtml(s) {
  return String(s || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function renderMD(t) {
  t = escapeHtml(t);
  t = t.replace(/\`\`\`(\\w*)\\n([\\s\\S]*?)\`\`\`/g, '<pre><code>$2</code></pre>');
  t = t.replace(/\`([^\`]+)\`/g, '<code>$1</code>');
  t = t.replace(/\\*\\*(.+?)\\*\\*/g, '<strong>$1</strong>');
  t = t.replace(/!\\[([^\\]]*)\\]\\(([^)]+)\\)/g, function(_m, alt, rawSrc) {
    var src = rawSrc.replace(/&amp;/g, '&').trim();
    if (!/^(\\/static\\/|\\/api\\/|https?:\\/\\/)/i.test(src)) {
      return '[' + alt + ']';
    }
    return '<img src="' + escapeHtml(src) + '" alt="' + alt + '" style="max-width:100%;border-radius:8px;margin:8px 0;">';
  });
  t = t.replace(/\\n/g, '<br>');
  return t;
}

function addChatMsg(role, text, tools) {
  var el = document.createElement('div');
  el.className = 'chat-msg ' + role;
  el.innerHTML = renderMD(text || '');
  if (tools && tools > 0) {
    var b = document.createElement('div');
    b.className = 'tools-badge';
    b.textContent = tools + ' tool call' + (tools > 1 ? 's' : '');
    el.appendChild(b);
  }
  var box = document.getElementById('chat-messages');
  box.appendChild(el);
  box.scrollTop = box.scrollHeight;
}

function addThinking() {
  if (thinkingEl) return;
  thinkingEl = document.createElement('div');
  thinkingEl.className = 'chat-msg thinking';
  thinkingEl.textContent = 'Thinking';
  var box = document.getElementById('chat-messages');
  box.appendChild(thinkingEl);
  box.scrollTop = box.scrollHeight;
}

function removeThinking() {
  if (thinkingEl) { thinkingEl.remove(); thinkingEl = null; }
}

function flushRender() {
  if (streamBubble && streamText) {
    streamBubble.innerHTML = renderMD(streamText);
    var box = document.getElementById('chat-messages');
    box.scrollTop = box.scrollHeight;
  }
  renderTimer = null;
}

function scheduleRender() {
  if (!renderTimer) {
    renderTimer = setTimeout(flushRender, 80);
  }
}

// === WebSocket ===
function connectWS() {
  setConnStatus('Connecting...', false);
  resetE2EE();

  try {
    ws = new WebSocket(RELAY_WS_URL);
  } catch(e) {
    setConnStatus('Connection failed: ' + e.message, false);
    return;
  }

  ws.onopen = async function() {
    connected = true;
    reconnectDelay = 1000;
    setConnStatus('Securing...', false);
    // Queue the app-level hello/session-load until the key is derived.
    var helloPayload = { type: 'client_hello' };
    try {
      var prevHid = sessionStorage.getItem('roboot_relay_history_id');
      if (prevHid) helloPayload.resume_session_id = prevHid;
    } catch (_) {}
    secureSend(helloPayload);
    // Lazy session list: only fetch if the sidebar is actually visible
    // (desktop always, mobile only after toggleSidebar has opened it once).
    // sessionsWanted persists across reconnects so the daemon re-subscribes.
    if (sessionsWanted || window.innerWidth > 768) {
      sessionsWanted = true;
      setTimeout(loadSessions, 500);
    }
    startHeartbeat();
    try {
      await startHandshake();
    } catch (err) {
      setConnStatus('Encryption setup failed: ' + err.message, false);
      try { ws.close(4001, 'e2ee_init_failed'); } catch(_) {}
    }
  };

  ws.onmessage = async function(e) {
    var frame;
    try { frame = JSON.parse(e.data); } catch (_) { return; }

    // Handshake reply: derive the shared key. App messages are queued
    // by secureSend() until this completes.
    if (frame.type === 'e2ee_handshake') {
      try {
        await completeHandshake(frame);
        setConnStatus('Connected', true);
        updateSendBtn();
      } catch (err) {
        // Hard-fail the connection: we do NOT proceed without a verified
        // daemon identity. The user should rescan the QR; a compromised
        // relay would keep failing here on every attempt.
        setConnStatus('Handshake rejected: ' + err.message, false);
        try { ws.close(4003, 'handshake_rejected'); } catch(_) {}
      }
      return;
    }

    // Unencrypted error frames from the relay/daemon (e.g. handshake_failed).
    // Treat as ours if client_id matches — or if we haven't computed ours
    // yet (the error may be about our in-flight handshake).
    if (frame.type === 'error' && !frame.ct) {
      if (!frame.client_id || !CLIENT_ID || frame.client_id === CLIENT_ID) {
        addChatMsg('bot', 'Error: ' + (frame.content || 'unknown'));
      }
      return;
    }

    // Heartbeat pong — sent by relay (plaintext, outside encryption envelope).
    if (frame.type === 'pong') {
      _lastPongAt = Date.now();
      return;
    }

    // Revoke notice — sent by relay DO (plaintext). Show lock screen and stop.
    if (frame.type === 'revoked') {
      _revoked = true;
      stopHeartbeat();
      showRevokedScreen(frame.reason || 'daemon_revoked');
      try { ws.close(); } catch(_e) {}
      return;
    }

    // Everything else MUST be encrypted.
    if (frame.type !== 'encrypted') {
      if (DEBUG_E2EE) console.warn('[e2ee] dropping unencrypted frame', frame.type);
      return;
    }
    // The relay broadcasts daemon frames to every client; skip envelopes
    // addressed to a different client rather than wasting work on decrypt.
    if (frame.client_id && frame.client_id !== CLIENT_ID) return;

    var data;
    try {
      data = await secureDecrypt(frame);
    } catch (err) {
      if (DEBUG_E2EE) console.warn('[e2ee] decrypt failed', err);
      return;
    }

    if (data.type === 'thinking') {
      removeThinking();
      addThinking();
      if (jarvisMode) setJarvisState('thinking');

    } else if (data.type === 'delta') {
      removeThinking();
      streamText += data.text;
      if (!streamBubble) {
        streamBubble = document.createElement('div');
        streamBubble.className = 'chat-msg bot';
        document.getElementById('chat-messages').appendChild(streamBubble);
      }
      scheduleRender();
      // Incremental streaming TTS: fire as soon as the first '> ...' spoken
      // line closes instead of waiting for the entire 'done' frame.
      if (jarvisMode && !streamSpokenFired) {
        var sm = streamText.match(/^> ([^\\n]+)\\n/m);
        if (sm && sm[1] && sm[1].trim()) {
          streamSpokenFired = true;
          queueSpeak('> ' + sm[1].trim());
        }
      }

    } else if (data.type === 'tool_start') {
      removeThinking();
      if (!streamBubble) {
        streamBubble = document.createElement('div');
        streamBubble.className = 'chat-msg bot';
        document.getElementById('chat-messages').appendChild(streamBubble);
      }
      streamText += '\\n\\ud83d\\udd27 ' + (data.name || 'tool') + '...\\n';
      streamBubble.innerHTML = renderMD(streamText);

    } else if (data.type === 'tool_end') {
      // continue

    } else if (data.type === 'done') {
      // Flip first — if any of the rendering below throws, we still want
      // the send button back to usable.
      chatPending = false;
      updateSendBtn();
      removeThinking();
      if (renderTimer) { clearTimeout(renderTimer); renderTimer = null; }
      var finalText = data.content || streamText;
      if (streamBubble) {
        streamBubble.innerHTML = renderMD(finalText);
        if (data.tools_used > 0) {
          var b = document.createElement('div');
          b.className = 'tools-badge';
          b.textContent = data.tools_used + ' tool call' + (data.tools_used > 1 ? 's' : '');
          streamBubble.appendChild(b);
        }
        document.getElementById('chat-messages').scrollTop = 999999;
      } else if (finalText) {
        addChatMsg('bot', finalText, data.tools_used);
      }
      // JARVIS: speak on done ONLY if incremental streaming TTS didn't already fire
      if (jarvisMode && !streamSpokenFired && finalText) {
        queueSpeak(finalText);
      }
      if (sessionsWanted && data.sessions && data.sessions.length > 0) {
        sessions = data.sessions;
        renderSessionList();
      }
      streamBubble = null;
      streamText = '';
      streamSpokenFired = false;

    } else if (data.type === 'response') {
      if (data.history_session_id) {
        try { sessionStorage.setItem('roboot_relay_history_id', data.history_session_id); } catch (_) {}
      }
      if (data.kind !== 'briefing') {
        chatPending = false;
        updateSendBtn();
        removeThinking();
      }
      addChatMsg('bot', data.content, data.tools_used);
      if (jarvisMode && data.kind === 'briefing' && data.content) {
        queueSpeak(data.content);
      }

    } else if (data.type === 'error') {
      chatPending = false;
      updateSendBtn();
      removeThinking();
      addChatMsg('bot', 'Error: ' + data.content);

    } else if (data.type === 'sessions_list') {
      sessions = data.sessions || [];
      renderSessionList();

    } else if (data.type === 'session_content') {
      if (data.session_id === currentId) {
        var term = document.getElementById('terminal');
        var content = data.content || '';
        var lastLine = (typeof data.last_line === 'number') ? data.last_line : -1;
        var droppedPrefix = !!data.dropped_prefix;
        // iTerm2 scrollback rolled past our cursor — drop state, full refetch next tick.
        if (droppedPrefix) {
          delete lastLineBySession[currentId];
          term.textContent = '';
          refreshSession();
          return;
        }
        // Preserve scroll if the user is reading history; only pin to bottom
        // when they were already near it (within 40px).
        var nearBottom = (term.scrollHeight - term.scrollTop - term.clientHeight) < 40;
        var wasInitial = (lastLineBySession[currentId] === undefined);
        if (wasInitial) {
          // Initial fetch: replace.
          term.textContent = content || '(empty)';
        } else if (content) {
          // Incremental: append only non-empty delta. read_session_incremental
          // returns newline-terminated chunks so concatenation is safe.
          if (term.textContent === '(empty)') term.textContent = '';
          term.textContent += content;
        }
        if (lastLine >= 0) lastLineBySession[currentId] = lastLine;
        if (nearBottom) term.scrollTop = term.scrollHeight;
        // Check for waiting-for-approval prompts. Skip empty deltas so the
        // bar doesn't flicker away while a prompt is still on screen.
        if (wasInitial || content.length > 0) {
          checkForConfirmation(stripAnsi(content));
        }
      }

    } else if (data.type === 'session_sent') {
      if (data.ok) showToast('Sent');
      else showToast('Failed: ' + (data.error || ''));

    } else if (data.type === 'notify') {
      // Proactive daemon notification (session-waiting, self-upgrade, etc.)
      // Arrives inside the encrypted envelope; this branch runs after decrypt.
      handleNotify(data);
    } else if (data.type === 'tts_audio') {
      // Edge-TTS MP3 reply for a prior tts_request. Decoded and played via
      // HTMLAudioElement; falls back to speechSynthesis if it didn't make it.
      handleTtsAudio(data);
    } else if (data.type === 'soul_review') {
      // Daemon wants permission to write soul.md — queue + show modal.
      handleSoulReview(data);
    } else if (data.type === 'tool_approval') {
      // Daemon wants permission to run a gated tool call (today: shell
      // with a danger pattern). Queue + show modal.
      handleToolApproval(data);
    } else if (data.type === 'sessions_changed') {
      // iTerm2 window/tab opened or closed — re-issue get_sessions so the
      // panel matches reality. loadSessions() is already a no-op when the
      // socket is not open, so this is safe pre-handshake.
      loadSessions();
    }
  };

  ws.onclose = function() {
    connected = false;
    ws = null;
    stopHeartbeat();
    resetE2EE();
    // No response is coming if the socket just dropped — clear the pending
    // flag so the button is usable immediately after reconnect+handshake
    // instead of waiting for a never-arriving done.
    chatPending = false;
    updateSendBtn();
    if (_revoked) {
      setConnStatus('Access revoked', false);
      return;
    }
    setConnStatus('Disconnected. Reconnecting...', false);
    if (reconnectDelay <= 30000) {
      setTimeout(function() {
        reconnectDelay = Math.min(reconnectDelay * 2, 30000);
        connectWS();
      }, reconnectDelay);
    }
  };

  ws.onerror = function() {};
}

// === Heartbeat ===
function startHeartbeat() {
  stopHeartbeat();
  _lastPongAt = Date.now();
  _hbPingTimer = setInterval(function() {
    if (!ws || ws.readyState !== 1) return;
    try {
      ws.send(JSON.stringify({ type: 'ping', ts: Date.now() }));
    } catch (_e) {}
  }, HEARTBEAT_INTERVAL_MS);
  _hbWatchdog = setInterval(function() {
    if (!ws || ws.readyState !== 1) return;
    if (Date.now() - _lastPongAt > HEARTBEAT_TIMEOUT_MS) {
      // Zombie connection -- close; onclose will trigger reconnect.
      try { ws.close(); } catch (_e) {}
    }
  }, 5000);
}

function stopHeartbeat() {
  if (_hbPingTimer) { clearInterval(_hbPingTimer); _hbPingTimer = null; }
  if (_hbWatchdog) { clearInterval(_hbWatchdog); _hbWatchdog = null; }
}

// === Revoked screen (XSS-safe: untrusted relay 'reason' rendered via escapeHtml) ===
function showRevokedScreen(reason) {
  var body = document.body;
  body.innerHTML = ''
    + '<div style="display:flex;flex-direction:column;align-items:center;justify-content:center;'
    + 'height:100vh;padding:24px;text-align:center;background:var(--bg);color:var(--text);font-family:-apple-system,\\"PingFang SC\\",system-ui,sans-serif;">'
    + '<div style="width:72px;height:72px;border-radius:50%;background:rgba(248,81,73,0.15);'
    + 'display:flex;align-items:center;justify-content:center;font-size:36px;margin-bottom:20px;">\\ud83d\\udd12</div>'
    + '<h1 style="font-size:20px;font-weight:600;margin-bottom:10px;">访问已撤销</h1>'
    + '<p style="color:var(--text-dim);font-size:14px;max-width:320px;line-height:1.5;">'
    + '主机已撤销此配对链接。请向机主获取新的配对二维码。</p>'
    + '<p style="color:var(--text-dim);font-size:11px;margin-top:20px;">reason: ' + escapeHtml(reason) + '</p>'
    + '</div>';
}

function chatSend() {
  var inp = document.getElementById('txt-chat');
  var text = inp.value.trim();
  if (!text || !ws || ws.readyState !== 1) return;
  addChatMsg('user', text);
  streamSpokenFired = false;
  secureSend({ type: 'chat', content: text });
  inp.value = ''; inp.style.height = 'auto';
  chatPending = true;
  updateSendBtn();
}

// === Toast ===
function showToast(msg) {
  var t = document.getElementById('toast');
  t.textContent = msg;
  t.classList.add('show');
  setTimeout(function() { t.classList.remove('show'); }, 2000);
}

// === Textarea auto-resize + Enter to send ===
function setupTextarea(id, onSubmit) {
  var el = document.getElementById(id);
  el.addEventListener('input', function() {
    el.style.height = 'auto';
    el.style.height = Math.min(el.scrollHeight, 100) + 'px';
  });
  el.addEventListener('keydown', function(e) {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      onSubmit();
    }
  });
  el.addEventListener('focus', function() {
    setTimeout(function() {
      el.scrollIntoView({ behavior: 'smooth', block: 'end' });
    }, 300);
  });
}

setupTextarea('txt-chat', chatSend);
setupTextarea('txt-session', sendToSession);

// === Viewport height fix (mobile) ===
function updateViewportHeight() {
  var vh = (window.visualViewport ? window.visualViewport.height : window.innerHeight) * 0.01;
  document.documentElement.style.setProperty('--vh', vh + 'px');
}
updateViewportHeight();
window.addEventListener('resize', updateViewportHeight);
window.addEventListener('orientationchange', updateViewportHeight);
if (window.visualViewport) {
  window.visualViewport.addEventListener('resize', updateViewportHeight);
}

// === Sessions ===
function showPanel(name) {
  document.querySelectorAll('.panel').forEach(function(p) { p.classList.remove('visible'); });
  document.getElementById('panel-' + name).classList.add('visible');
}

function showChat() {
  autoOn = false;
  stopAutoTimer();
  currentId = null;
  renderSessionList();
  document.getElementById('chat-tab').classList.add('active');
  showPanel('chat');
  // Safety: if some earlier turn left the flag on but no frame is coming
  // (e.g. the rendering code threw before this fix shipped), clear it
  // when the user returns to the chat tab.
  updateSendBtn();
  closeSidebar();
}

function startAutoTimer() {
  if (autoTimer || !autoOn || !currentId || document.hidden) return;
  autoTimer = setInterval(refreshSession, 3000);
}
function stopAutoTimer() {
  if (autoTimer) { clearInterval(autoTimer); autoTimer = null; }
}

function loadSessions() {
  if (ws && ws.readyState === 1) {
    secureSend({ type: 'get_sessions' });
  }
}

function renderSessionList() {
  var el = document.getElementById('session-list');
  el.textContent = '';
  sessions.forEach(function(s) {
    var active = currentId === s.id;
    var label = s.project || s.name || String(s.id || '').substring(0, 8);
    var item = document.createElement('div');
    item.className = 'session-item' + (active ? ' active' : '');
    item.addEventListener('click', function() { selectSession(s.id); });
    var dot = document.createElement('span');
    dot.className = 'dot';
    dot.id = 'dot-' + String(s.id || '').replace(/[^a-zA-Z0-9]/g, '');
    var lbl = document.createElement('span');
    lbl.className = 'label';
    lbl.textContent = label;
    item.appendChild(dot);
    item.appendChild(lbl);
    el.appendChild(item);
  });
  document.getElementById('session-count').textContent = sessions.length + ' sessions';
}

function selectSession(id) {
  stopAutoTimer();
  currentId = id;
  var s = sessions.find(function(x) { return x.id === id; });
  renderSessionList();
  document.getElementById('chat-tab').classList.remove('active');
  showPanel('session');
  document.getElementById('sv-title').textContent = s ? (s.project || s.name) : id;
  document.getElementById('sv-meta').textContent = s ? s.name : '';
  // Reset incremental cursor + clear terminal so first fetch is a full tail.
  delete lastLineBySession[id];
  document.getElementById('terminal').textContent = 'Loading...';
  document.getElementById('confirm-bar').classList.remove('visible');
  refreshSession();
  autoOn = true;
  startAutoTimer();
  document.getElementById('auto-btn').textContent = 'Auto \\u2713';
  closeSidebar();
}

function refreshSession() {
  if (!currentId || !ws || ws.readyState !== 1) return;
  var cursor = lastLineBySession[currentId];
  if (cursor === undefined) {
    secureSend({ type: 'read_session', session_id: currentId });
  } else {
    secureSend({ type: 'read_session', session_id: currentId, after_line: cursor });
  }
}

function toggleAuto() {
  var btn = document.getElementById('auto-btn');
  if (autoOn) {
    autoOn = false;
    stopAutoTimer();
    btn.textContent = 'Auto Refresh';
  } else {
    autoOn = true;
    refreshSession();
    startAutoTimer();
    btn.textContent = 'Auto \\u2713';
  }
}

// Pause polling when the tab/page is hidden (backgrounded, locked, switched
// away). On return, immediately refresh once then resume the timer.
document.addEventListener('visibilitychange', function() {
  if (document.hidden) {
    stopAutoTimer();
  } else if (autoOn && currentId) {
    refreshSession();
    startAutoTimer();
  }
});

function sendToSession() {
  var inp = document.getElementById('txt-session');
  var text = inp.value.trim();
  if (!text || !currentId || !ws || ws.readyState !== 1) return;
  inp.value = ''; inp.style.height = 'auto';
  secureSend({ type: 'send_session', session_id: currentId, text: text });
  showToast('Sent');
  setTimeout(refreshSession, 1500);
}

function checkForConfirmation(content) {
  var lines = content.split('\\n');
  var tail = lines.slice(-10).join('\\n');
  var bar = document.getElementById('confirm-bar');
  var promptEl = document.getElementById('confirm-prompt');
  var found = false;
  for (var i = 0; i < CONFIRM_PATTERNS.length; i++) {
    if (CONFIRM_PATTERNS[i].test(tail)) {
      found = true;
      for (var j = lines.length - 1; j >= Math.max(0, lines.length - 10); j--) {
        if (CONFIRM_PATTERNS[i].test(lines[j])) { promptEl.textContent = lines[j].trim(); break; }
      }
      break;
    }
  }
  bar.classList.toggle('visible', found);
  var dotId = currentId ? currentId.replace(/[^a-zA-Z0-9]/g,'') : '';
  var dot = document.getElementById('dot-' + dotId);
  if (dot) dot.classList.toggle('waiting', found);
}

function quickSend(text) {
  if (!currentId || !ws || ws.readyState !== 1) return;
  secureSend({ type: 'send_session', session_id: currentId, text: text });
  showToast(text === 'y' ? 'Allowed' : 'Denied');
  document.getElementById('confirm-bar').classList.remove('visible');
  setTimeout(refreshSession, 1500);
}

// === Voice Input (Web Speech API) ===
var micActive = false;
var recognition = null;
var jarvisMode = false;
var isSpeaking = false;
var speakQueue = [];

// Daemon-side Edge TTS path (matches local console voice). queueSpeak() first
// tries to fetch MP3 from the daemon over the encrypted WS; speechSynthesis is
// the fallback used only if the daemon errors or doesn't respond within
// TTS_FALLBACK_MS. audioQueue holds ObjectURLs to sequential MP3 clips.
var TTS_FALLBACK_MS = 4000;
var ttsReqCounter = 0;
var ttsPendingFallback = {}; // req_id -> {timer, spoken}
var audioQueue = [];
var audioPlaying = false;
var currentAudio = null;

function toggleMic() {
  if (!window.isSecureContext && window.location.hostname !== 'localhost') {
    showToast('Voice requires HTTPS');
    return;
  }
  if (!('webkitSpeechRecognition' in window) && !('SpeechRecognition' in window)) {
    showToast('Browser does not support speech recognition, use Chrome');
    return;
  }
  if (micActive) { stopMic(); return; }
  startListening(false);
}

function startListening(isJarvis) {
  var SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SpeechRecognition) return;
  if (micActive) return;

  recognition = new SpeechRecognition();
  recognition.lang = 'zh-CN';
  recognition.continuous = false;
  recognition.interimResults = true;

  var btn = document.getElementById('mic-btn');
  var inp = document.getElementById('txt-chat');
  var gotResult = false;

  recognition.onstart = function() {
    micActive = true;
    gotResult = false;
    btn.style.background = 'var(--accent)';
    btn.style.color = 'white';
    if (isJarvis) setJarvisState('listening');
    else inp.placeholder = 'Listening...';
  };

  recognition.onresult = function(e) {
    var transcript = '';
    for (var i = e.resultIndex; i < e.results.length; i++) {
      transcript += e.results[i][0].transcript;
    }
    inp.value = transcript;
    if (e.results[e.results.length - 1].isFinal) {
      gotResult = true;
      micActive = false;
      btn.style.background = 'var(--surface2)';
      btn.style.color = 'var(--text-dim)';
      recognition = null;
      if (transcript.trim()) chatSend();
    }
  };

  recognition.onerror = function(e) {
    micActive = false;
    btn.style.background = 'var(--surface2)';
    btn.style.color = 'var(--text-dim)';
    recognition = null;
    if (e.error !== 'no-speech' && e.error !== 'aborted') {
      showToast('Voice: ' + e.error);
    }
    if (jarvisMode) {
      setTimeout(function() { if (jarvisMode) startListening(true); }, 800);
    }
  };

  recognition.onend = function() {
    micActive = false;
    btn.style.background = 'var(--surface2)';
    btn.style.color = 'var(--text-dim)';
    inp.placeholder = 'Say something...';
    recognition = null;
    if (jarvisMode && !gotResult) {
      setTimeout(function() { if (jarvisMode) startListening(true); }, 300);
    }
  };

  try { recognition.start(); } catch(e) {
    micActive = false;
    if (jarvisMode) {
      setTimeout(function() { if (jarvisMode) startListening(true); }, 1000);
    }
  }
}

function stopMic() {
  micActive = false;
  document.getElementById('mic-btn').style.background = 'var(--surface2)';
  document.getElementById('mic-btn').style.color = 'var(--text-dim)';
  document.getElementById('txt-chat').placeholder = 'Say something...';
  if (recognition) { try { recognition.stop(); } catch(e) {} recognition = null; }
}

// === JARVIS Mode ===
function toggleJarvis() {
  if (!jarvisMode && !window.isSecureContext && window.location.hostname !== 'localhost') {
    showToast('JARVIS requires HTTPS');
    return;
  }
  jarvisMode = !jarvisMode;
  var btn = document.getElementById('jarvis-btn');
  var orb = document.getElementById('jarvis-orb');

  if (jarvisMode) {
    btn.style.background = 'var(--accent)';
    btn.style.color = 'white';
    btn.textContent = 'Exit JARVIS';
    orb.style.display = 'block';
    setJarvisState('listening');
    startListening(true);
  } else {
    btn.style.background = 'var(--surface2)';
    btn.style.color = 'var(--text)';
    btn.textContent = 'JARVIS';
    orb.style.display = 'none';
    stopMic();
    stopSpeaking();
  }
}

function setJarvisState(state) {
  var orbEl = document.getElementById('orb');
  var statusEl = document.getElementById('jarvis-status');
  if (state === 'listening') {
    orbEl.style.background = 'radial-gradient(circle,rgba(63,185,80,0.6),rgba(63,185,80,0.15))';
    orbEl.style.boxShadow = '0 0 40px rgba(63,185,80,0.3)';
    statusEl.textContent = 'Listening...';
  } else if (state === 'thinking') {
    orbEl.style.background = 'radial-gradient(circle,rgba(233,69,96,0.7),rgba(83,52,131,0.3))';
    orbEl.style.boxShadow = '0 0 50px rgba(233,69,96,0.4)';
    statusEl.textContent = 'Thinking...';
  } else if (state === 'speaking') {
    orbEl.style.background = 'radial-gradient(circle,rgba(56,132,244,0.7),rgba(83,52,131,0.3))';
    orbEl.style.boxShadow = '0 0 50px rgba(56,132,244,0.4)';
    statusEl.textContent = 'Speaking...';
  }
}

// === TTS: daemon-side Edge TTS (preferred) + speechSynthesis fallback ===
//
// queueSpeak() tries the daemon's Edge TTS (matches local console voice) over
// the encrypted WS and only falls back to browser speechSynthesis if the
// daemon errors or is silent past TTS_FALLBACK_MS. Daemon path is serialized
// through audioQueue; fallback path uses speakQueue. Only one path emits
// JARVIS state transitions per utterance so they don't race.

function extractSpoken(text) {
  // Mirrors text_utils.extract_spoken_text: "> "-prefixed lines first, then
  // strip markdown syntax + truncate as a fallback for un-annotated replies.
  var lines = text.split('\\n');
  var spoken = '';
  for (var i = 0; i < lines.length; i++) {
    if (lines[i].indexOf('> ') === 0) {
      spoken += lines[i].substring(2) + ' ';
    }
  }
  if (!spoken) {
    spoken = text.replace(/[#*\`\\[\\]()]/g, '').substring(0, 200);
  }
  return spoken.trim();
}

function queueSpeak(rawText) {
  if (!rawText) return;
  var spoken = extractSpoken(rawText);
  if (!spoken) return;

  // If connected + handshake done, ask the daemon to synthesize. We pass raw
  // text so the daemon's extract_spoken_text (authoritative) runs there.
  if (ws && ws.readyState === 1 && e2eeReady) {
    var reqId = ++ttsReqCounter;
    ttsPendingFallback[reqId] = {
      spoken: spoken,
      timer: setTimeout(function() {
        if (ttsPendingFallback[reqId]) {
          delete ttsPendingFallback[reqId];
          speakLocalFallback(spoken);
        }
      }, TTS_FALLBACK_MS),
    };
    secureSend({ type: 'tts_request', req_id: reqId, text: rawText });
    return;
  }
  // No connection / no key — speak locally immediately so JARVIS stays alive.
  speakLocalFallback(spoken);
}

function handleTtsAudio(data) {
  var reqId = data.req_id;
  var pending = ttsPendingFallback[reqId];
  if (!pending) {
    // Fallback timer already fired and spoke via speechSynthesis — discard late
    // server audio to avoid overlapping dual voices.
    return;
  }
  clearTimeout(pending.timer);
  delete ttsPendingFallback[reqId];
  if (data.error || !data.mp3_b64) {
    speakLocalFallback(pending.spoken);
    return;
  }
  try {
    var bin = atob(data.mp3_b64);
    var bytes = new Uint8Array(bin.length);
    for (var i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    var blob = new Blob([bytes], { type: 'audio/mpeg' });
    var url = URL.createObjectURL(blob);
    audioQueue.push(url);
    if (!audioPlaying) drainAudioQueue();
  } catch (_e) {
    if (pending) speakLocalFallback(pending.spoken);
  }
}

function drainAudioQueue() {
  if (audioQueue.length === 0) {
    audioPlaying = false;
    if (jarvisMode) {
      setTimeout(function() { if (jarvisMode && !micActive) startListening(true); }, 300);
    }
    return;
  }
  audioPlaying = true;
  if (jarvisMode) setJarvisState('speaking');
  var url = audioQueue.shift();
  var a = new Audio(url);
  currentAudio = a;
  var cleanup = function() {
    URL.revokeObjectURL(url);
    currentAudio = null;
    drainAudioQueue();
  };
  a.onended = cleanup;
  a.onerror = cleanup;
  var p = a.play();
  if (p && p.catch) { p.catch(cleanup); }
}

function speakLocalFallback(spoken) {
  speakQueue.push(spoken);
  if (!isSpeaking) drainSpeakQueue();
}

function drainSpeakQueue() {
  if (speakQueue.length === 0) {
    isSpeaking = false;
    if (jarvisMode) {
      setTimeout(function() { if (jarvisMode && !micActive) startListening(true); }, 300);
    }
    return;
  }
  isSpeaking = true;
  if (jarvisMode) setJarvisState('speaking');
  var text = speakQueue.shift();

  var utterance = new SpeechSynthesisUtterance(text);
  utterance.lang = 'zh-CN';
  utterance.rate = 1.1;
  utterance.onend = function() { drainSpeakQueue(); };
  utterance.onerror = function() { drainSpeakQueue(); };
  speechSynthesis.speak(utterance);
}

function stopSpeaking() {
  // Daemon-path cleanup
  audioQueue.forEach(function(u) { URL.revokeObjectURL(u); });
  audioQueue = [];
  audioPlaying = false;
  if (currentAudio) { try { currentAudio.pause(); } catch (_e) {} currentAudio = null; }
  Object.keys(ttsPendingFallback).forEach(function(k) {
    clearTimeout(ttsPendingFallback[k].timer);
    delete ttsPendingFallback[k];
  });
  // Fallback-path cleanup
  speakQueue = [];
  isSpeaking = false;
  speechSynthesis.cancel();
}

// === Proactive Notifications (type:"notify" frames, post-decrypt) ===
// Ring buffer of the last NOTIFY_HISTORY_MAX items surfaced via a floating
// bell + slide-out pane. Shorter auto-dismiss on mobile, haptic pulse if
// the platform advertises vibration.
var NOTIFY_HISTORY_MAX = 10;
var NOTIFY_AUTO_DISMISS_MS = 4000;
var notifyHistory = [];
var notifyUnread = 0;

function handleNotify(data) {
  var text = (data && data.text) ? String(data.text) : '';
  if (!text) return;
  var entry = { text: text, ts: Date.now() };
  notifyHistory.unshift(entry);
  if (notifyHistory.length > NOTIFY_HISTORY_MAX) {
    notifyHistory.length = NOTIFY_HISTORY_MAX;
  }
  try {
    if (navigator && typeof navigator.vibrate === 'function') {
      navigator.vibrate(50);
    }
  } catch (_e) {}
  var drawer = document.getElementById('notify-drawer');
  if (drawer && drawer.classList.contains('open')) {
    renderNotifyHistory();
  } else {
    notifyUnread++;
    updateNotifyBadge();
  }
  showNotifyToast(entry);
}

function showNotifyToast(entry) {
  var stack = document.getElementById('notify-stack');
  if (!stack) return;
  var el = document.createElement('div');
  el.className = 'notify-toast';
  el.textContent = entry.text;
  var dismissed = false;
  var dismiss = function() {
    if (dismissed) return;
    dismissed = true;
    el.classList.add('closing');
    setTimeout(function() { if (el.parentNode) el.parentNode.removeChild(el); }, 220);
  };
  el.addEventListener('click', dismiss);
  stack.appendChild(el);
  setTimeout(dismiss, NOTIFY_AUTO_DISMISS_MS);
}

function renderNotifyHistory() {
  var list = document.getElementById('notify-drawer-list');
  if (!list) return;
  if (notifyHistory.length === 0) {
    list.innerHTML = '<div class="notify-drawer-empty">暂无通知</div>';
    return;
  }
  // Build DOM-side to avoid HTML-injection from daemon-supplied text.
  list.innerHTML = '';
  for (var i = 0; i < notifyHistory.length; i++) {
    var n = notifyHistory[i];
    var d = new Date(n.ts);
    var hh = String(d.getHours()); if (hh.length < 2) hh = '0' + hh;
    var mm = String(d.getMinutes()); if (mm.length < 2) mm = '0' + mm;
    var ss = String(d.getSeconds()); if (ss.length < 2) ss = '0' + ss;
    var item = document.createElement('div');
    item.className = 'notify-drawer-item';
    var body = document.createElement('div');
    body.textContent = n.text;
    var ts = document.createElement('div');
    ts.className = 'ts';
    ts.textContent = hh + ':' + mm + ':' + ss;
    item.appendChild(body);
    item.appendChild(ts);
    list.appendChild(item);
  }
}

function updateNotifyBadge() {
  var bell = document.getElementById('notify-bell');
  var badge = document.getElementById('notify-badge');
  if (!bell || !badge) return;
  // Show the bell once we've received at least one notification ever.
  if (notifyHistory.length > 0) bell.classList.add('has-items');
  if (notifyUnread > 0) {
    badge.textContent = notifyUnread > 99 ? '99+' : String(notifyUnread);
    badge.classList.remove('hidden');
  } else {
    badge.classList.add('hidden');
  }
}

function openNotifyDrawer() {
  notifyUnread = 0;
  updateNotifyBadge();
  renderNotifyHistory();
  document.getElementById('notify-drawer').classList.add('open');
  document.getElementById('notify-drawer-backdrop').classList.add('open');
}

function closeNotifyDrawer() {
  document.getElementById('notify-drawer').classList.remove('open');
  document.getElementById('notify-drawer-backdrop').classList.remove('open');
}

function clearNotifyHistory() {
  notifyHistory = [];
  notifyUnread = 0;
  var bell = document.getElementById('notify-bell');
  if (bell) bell.classList.remove('has-items');
  updateNotifyBadge();
  renderNotifyHistory();
}

// === Soul-review modal ===
// Daemon sends {type:"soul_review", req_id, origin, diff, timeout_s} when
// it wants approval to write soul.md. User approves/rejects via buttons;
// silence means no send (daemon owns its own timeout).
var SOUL_ORIGIN_LABELS = {
  'update_self': 'agent 想修改自己',
  'remember_user': 'agent 想记住关于你的事',
  'add_note': 'agent 想写笔记',
  'self_feedback': 'agent 想记录自我反馈'
};
var soulReviewQueue = [];
var currentSoulReview = null;
var soulReviewTimer = null;

function handleSoulReview(data) {
  if (!data || !data.req_id) return;
  // Queue a second review instead of clobbering the current one.
  soulReviewQueue.push(data);
  if (!currentSoulReview) showNextSoulReview();
}

function showNextSoulReview() {
  if (currentSoulReview) return;
  var next = soulReviewQueue.shift();
  if (!next) return;
  currentSoulReview = next;
  var originLabel = SOUL_ORIGIN_LABELS[next.origin] || ('agent 想修改 soul.md (' + (next.origin || '?') + ')');
  document.getElementById('soul-review-title').textContent = originLabel;
  document.getElementById('soul-review-origin').textContent = next.origin || '';
  renderSoulReviewDiff(next.diff || '');
  document.getElementById('soul-review-allow').disabled = false;
  document.getElementById('soul-review-deny').disabled = false;
  document.getElementById('soul-review-backdrop').classList.add('open');
  startSoulReviewTimer(typeof next.timeout_s === 'number' ? next.timeout_s : 30);
}

function renderSoulReviewDiff(diffText) {
  var box = document.getElementById('soul-review-diff');
  box.textContent = '';
  var lines = String(diffText).split('\\n');
  for (var i = 0; i < lines.length; i++) {
    var line = lines[i];
    var span = document.createElement('span');
    if (line.indexOf('+++') === 0 || line.indexOf('---') === 0 || line.indexOf('@@') === 0) {
      span.className = 'diff-hdr';
    } else if (line.charAt(0) === '+') {
      span.className = 'diff-add';
    } else if (line.charAt(0) === '-') {
      span.className = 'diff-del';
    }
    span.textContent = line + (i < lines.length - 1 ? '\\n' : '');
    box.appendChild(span);
  }
}

function startSoulReviewTimer(totalSec) {
  stopSoulReviewTimer();
  var remaining = Math.max(1, Math.floor(totalSec));
  var total = remaining;
  var fill = document.getElementById('soul-review-timer-fill');
  var label = document.getElementById('soul-review-timer-label');
  fill.style.transition = 'none';
  fill.style.width = '100%';
  label.textContent = remaining + 's';
  // Force reflow so the next transition animates from 100%.
  void fill.offsetWidth;
  fill.style.transition = 'width 1s linear';
  soulReviewTimer = setInterval(function() {
    remaining -= 1;
    label.textContent = Math.max(0, remaining) + 's';
    fill.style.width = (Math.max(0, remaining) / total * 100) + '%';
    if (remaining <= 0) {
      // Silent dismissal on timeout — daemon handles its own timeout path.
      stopSoulReviewTimer();
      closeSoulReview();
    }
  }, 1000);
}

function stopSoulReviewTimer() {
  if (soulReviewTimer) { clearInterval(soulReviewTimer); soulReviewTimer = null; }
}

function closeSoulReview() {
  stopSoulReviewTimer();
  document.getElementById('soul-review-backdrop').classList.remove('open');
  currentSoulReview = null;
  // Drain queued reviews on the next tick so the exit can finish.
  if (soulReviewQueue.length > 0) setTimeout(showNextSoulReview, 200);
}

function soulReviewDecide(approved) {
  if (!currentSoulReview) return;
  // Disable immediately so a double-click can't send twice.
  document.getElementById('soul-review-allow').disabled = true;
  document.getElementById('soul-review-deny').disabled = true;
  var reqId = currentSoulReview.req_id;
  secureSend({ type: 'soul_review_decision', req_id: reqId, approved: !!approved });
  closeSoulReview();
}

// Daemon sends {type:"tool_approval", req_id, tool, args_summary,
// danger_reason, origin, issued_at, timeout_s} when ROBOOT_TOOL_APPROVAL=
// confirm and a gated tool call (today: shell) hits a danger pattern.
// User approves/rejects; silence = no send (daemon owns the timeout).
var toolApprovalQueue = [];
var currentToolApproval = null;
var toolApprovalTimer = null;

function handleToolApproval(data) {
  if (!data || !data.req_id) return;
  toolApprovalQueue.push(data);
  if (!currentToolApproval) showNextToolApproval();
}

function showNextToolApproval() {
  if (currentToolApproval) return;
  var next = toolApprovalQueue.shift();
  if (!next) return;
  currentToolApproval = next;

  var title = next.danger_reason ? '危险命令确认' : '工具调用确认';
  document.getElementById('tool-approval-title').textContent = title;
  document.getElementById('tool-approval-origin').textContent =
    (next.tool || '?') + ' · ' + (next.origin || 'remote');

  var dangerEl = document.getElementById('tool-approval-danger');
  if (next.danger_reason) {
    dangerEl.textContent = '⚠️ ' + next.danger_reason;
    dangerEl.classList.add('show');
  } else {
    dangerEl.textContent = '';
    dangerEl.classList.remove('show');
  }

  document.getElementById('tool-approval-cmd').textContent = next.args_summary || '';
  document.getElementById('tool-approval-allow').disabled = false;
  document.getElementById('tool-approval-deny').disabled = false;
  document.getElementById('tool-approval-backdrop').classList.add('open');

  // issued_at lets the local countdown account for WS hop latency so a
  // 30s daemon timeout doesn't render as 30s on a phone that took 2s
  // to receive the frame. Clock skew defenses: clamp negatives to 0.
  var totalTimeout = typeof next.timeout_s === 'number' ? next.timeout_s : 30;
  var elapsed = 0;
  if (typeof next.issued_at === 'number' && next.issued_at > 0) {
    elapsed = (Date.now() / 1000) - next.issued_at;
    if (elapsed < 0) elapsed = 0;
  }
  startToolApprovalTimer(Math.max(1, totalTimeout - elapsed));
}

function startToolApprovalTimer(totalSec) {
  stopToolApprovalTimer();
  var remaining = Math.max(1, Math.floor(totalSec));
  var total = remaining;
  var fill = document.getElementById('tool-approval-timer-fill');
  var label = document.getElementById('tool-approval-timer-label');
  fill.style.transition = 'none';
  fill.style.width = '100%';
  label.textContent = remaining + 's';
  void fill.offsetWidth;
  fill.style.transition = 'width 1s linear';
  toolApprovalTimer = setInterval(function() {
    remaining -= 1;
    label.textContent = Math.max(0, remaining) + 's';
    fill.style.width = (Math.max(0, remaining) / total * 100) + '%';
    if (remaining <= 0) {
      stopToolApprovalTimer();
      closeToolApproval();
    }
  }, 1000);
}

function stopToolApprovalTimer() {
  if (toolApprovalTimer) { clearInterval(toolApprovalTimer); toolApprovalTimer = null; }
}

function closeToolApproval() {
  stopToolApprovalTimer();
  document.getElementById('tool-approval-backdrop').classList.remove('open');
  currentToolApproval = null;
  if (toolApprovalQueue.length > 0) setTimeout(showNextToolApproval, 200);
}

function toolApprovalDecide(approved) {
  if (!currentToolApproval) return;
  document.getElementById('tool-approval-allow').disabled = true;
  document.getElementById('tool-approval-deny').disabled = true;
  var reqId = currentToolApproval.req_id;
  secureSend({ type: 'tool_approval_decision', req_id: reqId, approved: !!approved });
  closeToolApproval();
}

// === Start ===
connectWS();
document.getElementById('txt-chat').focus();
</script>
</body>
</html>`;
