import { execFileSync, spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import net from "node:net";
import path from "node:path";

const DISPLAY = ":99";
const SCREEN_GEOMETRY = "1024x768x24";
const VNC_PORT = Number(process.env.VNC_PORT || "5900");
const WEB_PORT = Number(process.env.DEFAULT_APP_PORT || "3000");

const children = [];
let shuttingDown = false;
let bootstrapServer = null;

function commandExists(cmd) {
  try {
    execFileSync("which", [cmd], { stdio: "ignore" });
    return true;
  } catch {
    return false;
  }
}

function pyqt6Available() {
  try {
    execFileSync("python3", ["-c", "import PyQt6.QtWidgets, PyQt6.QtSvg"], { stdio: "ignore" });
    return true;
  } catch {
    return false;
  }
}

function runCommand(cmd, args, env = process.env) {
  return new Promise((resolve, reject) => {
    const proc = spawn(cmd, args, { env, stdio: ["ignore", "pipe", "pipe"] });
    proc.stdout.on("data", (d) => {
      const s = d.toString().trim();
      if (s) console.log(`[${path.basename(cmd)}] ${s}`);
    });
    proc.stderr.on("data", (d) => {
      const s = d.toString().trim();
      if (s) console.error(`[${path.basename(cmd)}] ${s}`);
    });
    proc.on("error", reject);
    proc.on("exit", (code) => {
      if (code === 0) resolve();
      else reject(new Error(`${cmd} exited with code ${code}`));
    });
  });
}

async function ensureSystemDependencies() {
  const neededCmds = ["Xvfb", "openbox", "x11vnc", "websockify"];
  const missing =
    neededCmds.some((c) => !commandExists(c)) ||
    !fs.existsSync("/usr/share/novnc") ||
    !pyqt6Available();

  if (!missing) return;

  console.log("Missing runtime dependencies detected; starting temporary port 3000 bootstrap page...");
  bootstrapServer = http.createServer((_req, res) => {
    res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
    res.end(
      "<!doctype html><html><head><meta http-equiv='refresh' content='3'><title>SmartBoot</title></head>" +
        "<body style='font-family:sans-serif;padding:2rem;background:#1e222a;color:#e5e7eb'>" +
        "<h2>Starting SmartBoot Display Environment...</h2>" +
        "<p>Installing Xvfb / Openbox / noVNC / PyQt6 runtime packages. Page refreshes automatically.</p>" +
        "</body></html>"
    );
  });
  await new Promise((resolve) => bootstrapServer.listen(WEB_PORT, "0.0.0.0", resolve));

  const aptEnv = { ...process.env, DEBIAN_FRONTEND: "noninteractive" };
  await runCommand("apt-get", ["update", "-qq"], aptEnv);
  await runCommand(
    "apt-get",
    [
      "install",
      "-y",
      "-qq",
      "--no-install-recommends",
      "xvfb",
      "openbox",
      "x11vnc",
      "websockify",
      "novnc",
      "python3-pyqt6",
      "python3-pyqt6.qtsvg",
      "libgl1",
      "libegl1",
      "libxkbcommon-x11-0",
      "libxcb-cursor0",
      "libdbus-1-3",
    ],
    aptEnv
  );

  await new Promise((resolve) => bootstrapServer.close(resolve));
  bootstrapServer = null;
}

function ensureNoVncIndex() {
  const novncDir = "/usr/share/novnc";
  const indexFile = path.join(novncDir, "index.html");
  const vncHtml = path.join(novncDir, "vnc.html");
  if (!fs.existsSync(indexFile) && fs.existsSync(vncHtml)) {
    try {
      fs.symlinkSync("vnc.html", indexFile);
    } catch {
      // ignore if read-only
    }
  }
}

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

  proc.on("error", (err) => {
    console.error(`[${path.basename(cmd)}] spawn error: ${err.message}`);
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
  if (bootstrapServer) {
    try {
      bootstrapServer.close();
    } catch {
      // ignore
    }
  }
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

async function waitForFile(filePath, timeoutMs = 5000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (fs.existsSync(filePath)) return true;
    await sleep(100);
  }
  return false;
}

async function waitForPort(host, port, timeoutMs = 5000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const ok = await new Promise((resolve) => {
      const sock = net.createConnection({ host, port });
      sock.once("connect", () => {
        sock.destroy();
        resolve(true);
      });
      sock.once("error", () => resolve(false));
    });
    if (ok) return true;
    await sleep(100);
  }
  return false;
}

async function main() {
  await ensureSystemDependencies();
  ensureNoVncIndex();
  cleanupStaleXLock();

  console.log(`Starting Xvfb on ${DISPLAY} (${SCREEN_GEOMETRY})...`);
  startProcess("Xvfb", [DISPLAY, "-screen", "0", SCREEN_GEOMETRY, "-nolisten", "tcp", "-ac"], {}, 2000);
  await waitForFile(`/tmp/.X11-unix/X${DISPLAY.slice(1)}`, 5000);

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
  startProcess("openbox", [], guiEnv, 2000);
  await sleep(300);

  console.log(`Starting x11vnc on port ${VNC_PORT}...`);
  startProcess(
    "x11vnc",
    [
      "-display",
      DISPLAY,
      "-forever",
      "-shared",
      "-nopw",
      "-rfbport",
      String(VNC_PORT),
      "-listen",
      "127.0.0.1",
      "-noxdamage",
      "-quiet",
    ],
    guiEnv,
    2000
  );
  await waitForPort("127.0.0.1", VNC_PORT, 5000);

  console.log("Launching SmartBoot PyQt6 application...");
  startProcess("python3", ["main.py"], guiEnv, 2000);

  console.log(`Starting noVNC/websockify on 0.0.0.0:${WEB_PORT} -> 127.0.0.1:${VNC_PORT}...`);
  startProcess(
    "websockify",
    [
      "--web=/usr/share/novnc",
      `0.0.0.0:${WEB_PORT}`,
      `127.0.0.1:${VNC_PORT}`,
    ],
    {},
    2000
  );
}

main().catch((err) => {
  console.error("Failed to start SmartBoot display server:", err);
  process.exit(1);
});
