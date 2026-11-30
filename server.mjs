import { spawn, execFileSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";

const DISPLAY = process.env.DISPLAY || ":99";
const VNC_PORT = process.env.VNC_PORT || "5900";
const WEB_PORT = process.env.PORT || "3000";
const NOVNC_DIR = "/usr/share/novnc";
const RUNTIME_DIR = "/tmp/runtime-root";

fs.mkdirSync(RUNTIME_DIR, { recursive: true, mode: 0o700 });

// Ensure noVNC root path auto-connects to the SmartBoot desktop
const indexHtmlPath = path.join(NOVNC_DIR, "index.html");
const indexHtml = `<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta http-equiv="refresh" content="0; url=vnc.html?autoconnect=true&resize=scale&reconnect=true&reconnect_delay=1500" />
  <title>SmartBoot — VNC Display</title>
</head>
<body style="margin:0;background:#1e1e2e;color:#cdd6f4;font-family:sans-serif;display:flex;align-items:center;justify-content:center;height:100vh;">
  <p>Connecting to SmartBoot display…</p>
  <script>
    window.location.replace("vnc.html?autoconnect=true&resize=scale&reconnect=true&reconnect_delay=1500");
  </script>
</body>
</html>
`;
try {
  fs.writeFileSync(indexHtmlPath, indexHtml, "utf8");
} catch (err) {
  console.warn("Could not write noVNC index.html:", err.message);
}

// Clean up stale X lock files if display is not active
const displayNum = DISPLAY.replace(/^:/, "").split(".")[0] || "99";
for (const lockFile of [`/tmp/.X${displayNum}-lock`, `/tmp/.X11-unix/X${displayNum}`]) {
  try {
    if (fs.existsSync(lockFile)) {
      fs.unlinkSync(lockFile);
    }
  } catch {
    // ignore
  }
}

const env = {
  ...process.env,
  DISPLAY,
  XDG_RUNTIME_DIR: RUNTIME_DIR,
  QT_X11_NO_MITSHM: "1",
};

const children = [];
let shuttingDown = false;

function launch(cmd, args, label, opts = {}) {
  const proc = spawn(cmd, args, {
    env,
    stdio: ["ignore", "pipe", "pipe"],
    ...opts,
  });
  children.push(proc);
  proc.stdout?.on("data", (d) => process.stdout.write(`[${label}] ${d}`));
  proc.stderr?.on("data", (d) => process.stderr.write(`[${label}] ${d}`));
  proc.on("exit", (code, signal) => {
    console.log(`[${label}] exited (code=${code}, signal=${signal})`);
  });
  return proc;
}

function shutdown(signal = "SIGTERM") {
  if (shuttingDown) return;
  shuttingDown = true;
  console.log(`Shutting down (${signal})...`);
  for (const proc of children) {
    try {
      proc.kill("SIGTERM");
    } catch {
      // ignore
    }
  }
  setTimeout(() => process.exit(0), 500);
}

process.on("SIGINT", () => shutdown("SIGINT"));
process.on("SIGTERM", () => shutdown("SIGTERM"));

function waitForDisplay(retries = 40) {
  for (let i = 0; i < retries; i++) {
    try {
      execFileSync("xdpyinfo", ["-display", DISPLAY], { env, stdio: "ignore" });
      return;
    } catch {
      Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 150);
    }
  }
  throw new Error(`X display ${DISPLAY} did not become ready in time`);
}

// 1. Start Xvfb virtual framebuffer
launch("Xvfb", [DISPLAY, "-screen", "0", "1024x840x24", "-nolisten", "tcp", "-ac"], "xvfb");
waitForDisplay();

// 2. Start Openbox window manager
launch("openbox", [], "openbox");

// 3. Start x11vnc VNC server
launch(
  "x11vnc",
  [
    "-display",
    DISPLAY,
    "-forever",
    "-shared",
    "-nopw",
    "-rfbport",
    VNC_PORT,
    "-listen",
    "127.0.0.1",
    "-noxdamage",
    "-quiet",
  ],
  "x11vnc"
);

// 4. Start SmartBoot PyQt6 application (auto-relaunch if closed)
function startSmartBoot() {
  if (shuttingDown) return;
  const appProc = launch("python3", ["main.py"], "smartboot");
  appProc.on("exit", () => {
    if (!shuttingDown) {
      setTimeout(startSmartBoot, 1000);
    }
  });
}
startSmartBoot();

// 5. Start websockify + noVNC on port 3000
const wsProc = launch(
  "websockify",
  [`--web=${NOVNC_DIR}`, `0.0.0.0:${WEB_PORT}`, `127.0.0.1:${VNC_PORT}`],
  "novnc"
);
wsProc.on("exit", (code) => {
  if (!shuttingDown) {
    process.exit(code ?? 1);
  }
});
