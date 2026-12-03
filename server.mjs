import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";

const DISPLAY = ":99";
const SCREEN_GEOMETRY = "1024x768x24";
const VNC_PORT = "5900";
const WEB_PORT = process.env.PORT || "3000";

const children = [];
let shuttingDown = false;

function cleanupStaleXLock() {
  const lockFile = `/tmp/.X${DISPLAY.slice(1)}-lock`;
  const socketFile = `/tmp/.X11-unix/X${DISPLAY.slice(1)}`;
  for (const f of [lockFile, socketFile]) {
    try {
      if (fs.existsSync(f)) fs.unlinkSync(f);
    } catch {
      // ignore
    }
  }
}

function startProcess(cmd, args, extraEnv = {}, respawnDelayMs = 0) {
  const proc = spawn(cmd, args, {
    env: { ...process.env, ...extraEnv },
    stdio: ["ignore", "pipe", "pipe"],
  });

  proc.stdout.on("data", (chunk) => {
    const text = chunk.toString().trim();
    if (text) console.log(`[${path.basename(cmd)}] ${text}`);
  });

  proc.stderr.on("data", (chunk) => {
    const text = chunk.toString().trim();
    if (text) console.error(`[${path.basename(cmd)}] ${text}`);
  });

  proc.on("exit", (code, signal) => {
    if (shuttingDown) return;
    console.log(`[${path.basename(cmd)}] exited (code=${code}, signal=${signal})`);
    if (respawnDelayMs > 0) {
      setTimeout(() => {
        if (!shuttingDown) startProcess(cmd, args, extraEnv, respawnDelayMs);
      }, respawnDelayMs);
    }
  });

  children.push(proc);
  return proc;
}

function shutdown() {
  if (shuttingDown) return;
  shuttingDown = true;
  for (const proc of children) {
    try {
      proc.kill("SIGTERM");
    } catch {
      // ignore
    }
  }
  setTimeout(() => process.exit(0), 500);
}

process.on("SIGINT", shutdown);
process.on("SIGTERM", shutdown);

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function main() {
  cleanupStaleXLock();

  console.log(`Starting Xvfb on ${DISPLAY} (${SCREEN_GEOMETRY})...`);
  startProcess("Xvfb", [DISPLAY, "-screen", "0", SCREEN_GEOMETRY, "-nolisten", "tcp", "-ac"]);
  await sleep(600);

  const guiEnv = {
    DISPLAY,
    QT_X11_NO_MITSHM: "1",
    XDG_RUNTIME_DIR: "/tmp/runtime-root",
  };
  try {
    fs.mkdirSync("/tmp/runtime-root", { recursive: true, mode: 0o700 });
  } catch {
    // ignore
  }

  console.log("Starting Openbox window manager...");
  startProcess("openbox", [], guiEnv);
  await sleep(400);

  console.log(`Starting x11vnc on port ${VNC_PORT}...`);
  startProcess("x11vnc", [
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
  ]);
  await sleep(400);

  console.log("Launching SmartBoot PyQt6 application...");
  startProcess("python3", ["main.py"], guiEnv, 2000);

  console.log(`Starting noVNC/websockify on 0.0.0.0:${WEB_PORT} -> 127.0.0.1:${VNC_PORT}...`);
  startProcess("websockify", [
    "--web=/usr/share/novnc",
    `0.0.0.0:${WEB_PORT}`,
    `127.0.0.1:${VNC_PORT}`,
  ]);
}

main().catch((err) => {
  console.error("Failed to start SmartBoot display server:", err);
  process.exit(1);
});
