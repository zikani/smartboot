import { execFileSync, spawn } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";

const SCREEN_GEOMETRY = "1024x768x24";
const DEFAULT_VNC_PORT = process.env.VNC_PORT ? Number(process.env.VNC_PORT) : 0;
const WEB_PORT = Number(process.env.DEFAULT_APP_PORT || "3000");

const LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "::1", "[::1]"]);

const children = [];
let shuttingDown = false;
let bootstrapServer = null;
let authProxyServer = null;
let runtimeDir = null;

export function isLoopbackHost(host) {
  if (!host) return false;
  const normalized = String(host).trim().toLowerCase();
  return LOOPBACK_HOSTS.has(normalized);
}

export function validateBindConfiguration({
  host = process.env.SMARTBOOT_PREVIEW_HOST || "127.0.0.1",
  allowExternal = process.env.SMARTBOOT_PREVIEW_ALLOW_EXTERNAL === "1",
  authToken = process.env.SMARTBOOT_PREVIEW_TOKEN || "",
  vncPassword = process.env.SMARTBOOT_VNC_PASSWORD || "",
} = {}) {
  const cleanHost = String(host || "127.0.0.1").trim();
  const cleanToken = String(authToken || "").trim();
  const cleanVncPw = String(vncPassword || "").trim();

  if (!isLoopbackHost(cleanHost)) {
    if (!allowExternal) {
      throw new Error(
        `Refusing unauthenticated non-loopback bind on '${cleanHost}'. ` +
          "Preview server is loopback-only (127.0.0.1) by default; set SMARTBOOT_PREVIEW_ALLOW_EXTERNAL=1 " +
          "and provide strong authentication to opt in."
      );
    }
    const secret = cleanToken || cleanVncPw;
    if (secret.length < 12) {
      throw new Error(
        `Refusing non-loopback bind on '${cleanHost}' without strong authentication. ` +
          "Set SMARTBOOT_PREVIEW_TOKEN or SMARTBOOT_VNC_PASSWORD (at least 12 characters)."
      );
    }
  }

  return {
    host: cleanHost,
    isLoopback: isLoopbackHost(cleanHost),
    allowExternal: Boolean(allowExternal),
    authToken: cleanToken || cleanVncPw,
    vncPassword: cleanVncPw || (!isLoopbackHost(cleanHost) ? cleanToken : ""),
  };
}

export function parseX11LockPid(content) {
  if (typeof content !== "string") return null;
  const trimmed = content.trim();
  if (!/^\d{1,10}$/.test(trimmed)) return null;
  const pid = Number.parseInt(trimmed, 10);
  if (!Number.isSafeInteger(pid) || pid <= 0 || pid > 4194304) return null;
  return pid;
}

export function isPidAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (err) {
    if (err && err.code === "ESRCH") return false;
    // EPERM or other transient code indicates a live process we may not own
    return true;
  }
}

export function cleanupStaleXLock(
  displayNum,
  { tmpDir = "/tmp", isAliveFn = isPidAlive } = {}
) {
  const numStr = String(displayNum).replace(/^:/, "");
  const lockFile = path.join(tmpDir, `.X${numStr}-lock`);
  const socketFile = path.join(tmpDir, ".X11-unix", `X${numStr}`);

  const lockExists = fs.existsSync(lockFile);
  const socketExists = fs.existsSync(socketFile);

  if (lockExists) {
    let raw = "";
    try {
      raw = fs.readFileSync(lockFile, "utf8");
    } catch {
      return { cleaned: false, inUse: true, reason: "unreadable-lock", pid: null };
    }
    const pid = parseX11LockPid(raw);
    if (pid !== null && isAliveFn(pid)) {
      return { cleaned: false, inUse: true, reason: "live-pid", pid };
    }
    // Confirmed dead PID or malformed/empty lock file: safe to clean
    for (const target of [lockFile, socketFile]) {
      try {
        if (fs.existsSync(target)) fs.unlinkSync(target);
      } catch {
        return { cleaned: false, inUse: true, reason: "unlink-failed", pid };
      }
    }
    return {
      cleaned: true,
      inUse: false,
      reason: pid === null ? "malformed-lock" : "stale-pid",
      pid,
    };
  }

  if (socketExists) {
    // Do not blindly remove a live Unix socket when no lock file is present to prove ownership
    return { cleaned: false, inUse: true, reason: "orphan-socket", pid: null };
  }

  return { cleaned: false, inUse: false, reason: "free", pid: null };
}

export function allocateDisplay({
  start = 99,
  end = 199,
  tmpDir = "/tmp",
  isAliveFn = isPidAlive,
} = {}) {
  for (let n = start; n <= end; n += 1) {
    const status = cleanupStaleXLock(n, { tmpDir, isAliveFn });
    if (!status.inUse) {
      return `:${n}`;
    }
  }
  throw new Error(`No free X11 display found in range :${start}..:${end}`);
}

export function timingSafeTokenEqual(provided, expected) {
  if (!provided || !expected) return false;
  const a = Buffer.from(String(provided), "utf8");
  const b = Buffer.from(String(expected), "utf8");
  if (a.length !== b.length) return false;
  return crypto.timingSafeEqual(a, b);
}

export function isAuthorizedRequest(req, expectedToken) {
  if (!expectedToken) return false;
  const authHeader = String(req.headers?.authorization || "");
  if (authHeader.toLowerCase().startsWith("bearer ")) {
    const token = authHeader.slice(7).trim();
    if (timingSafeTokenEqual(token, expectedToken)) return true;
  }
  try {
    const parsed = new URL(req.url || "/", "http://127.0.0.1");
    const qToken = parsed.searchParams.get("token");
    if (qToken && timingSafeTokenEqual(qToken, expectedToken)) return true;
  } catch {
    // ignore malformed URL
  }
  return false;
}

const USER_RUNTIME_BASE = path.join(os.homedir(), ".cache", "smartboot-preview");
const USER_ROOTFS = path.join(USER_RUNTIME_BASE, "rootfs");
const SYSTEM_NOVNC_DIR = "/usr/share/novnc";
const USER_NOVNC_DIR = path.join(USER_ROOTFS, "usr", "share", "novnc");

const REQUIRED_APT_PACKAGES = [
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
  "xkb-data",
  "x11-xkb-utils",
  "libfontconfig1",
  "libfreetype6",
];

function buildUserspaceEnv(rootfs = USER_ROOTFS) {
  if (!fs.existsSync(rootfs)) return { ...process.env };
  const binDirs = [path.join(rootfs, "usr", "bin"), path.join(rootfs, "bin")].filter((d) =>
    fs.existsSync(d)
  );
  const libDirs = [
    path.join(rootfs, "usr", "lib", "x86_64-linux-gnu"),
    path.join(rootfs, "lib", "x86_64-linux-gnu"),
    path.join(rootfs, "usr", "lib"),
  ].filter((d) => fs.existsSync(d));
  const pyDirs = [
    path.join(rootfs, "usr", "lib", "python3", "dist-packages"),
    path.join(rootfs, "usr", "lib", "python3.11", "dist-packages"),
  ].filter((d) => fs.existsSync(d));

  const env = { ...process.env };
  if (binDirs.length) {
    env.PATH = [...binDirs, process.env.PATH || ""].filter(Boolean).join(path.delimiter);
  }
  if (libDirs.length) {
    env.LD_LIBRARY_PATH = [...libDirs, process.env.LD_LIBRARY_PATH || ""]
      .filter(Boolean)
      .join(path.delimiter);
  }
  if (pyDirs.length) {
    env.PYTHONPATH = [...pyDirs, process.env.PYTHONPATH || ""].filter(Boolean).join(path.delimiter);
  }
  const qtPlugins = path.join(rootfs, "usr", "lib", "x86_64-linux-gnu", "qt6", "plugins");
  if (fs.existsSync(qtPlugins)) env.QT_PLUGIN_PATH = qtPlugins;
  const qtQml = path.join(rootfs, "usr", "lib", "x86_64-linux-gnu", "qt6", "qml");
  if (fs.existsSync(qtQml)) env.QML2_IMPORT_PATH = qtQml;
  const xkbDir = path.join(rootfs, "usr", "share", "X11", "xkb");
  if (fs.existsSync(xkbDir)) env.XKB_CONFIG_ROOT = xkbDir;
  const driDir = path.join(rootfs, "usr", "lib", "x86_64-linux-gnu", "dri");
  if (fs.existsSync(driDir)) env.LIBGL_DRIVERS_PATH = driDir;
  env.XDG_DATA_DIRS = [path.join(rootfs, "usr", "share"), process.env.XDG_DATA_DIRS || "/usr/share"]
    .filter(Boolean)
    .join(path.delimiter);
  env.XDG_CONFIG_DIRS = [path.join(rootfs, "etc", "xdg"), process.env.XDG_CONFIG_DIRS || "/etc/xdg"]
    .filter(Boolean)
    .join(path.delimiter);
  const rootfsFontConf = path.join(rootfs, "etc", "fonts", "fonts.conf");
  if (!fs.existsSync("/etc/fonts/fonts.conf") && fs.existsSync(rootfsFontConf)) {
    env.FONTCONFIG_FILE = rootfsFontConf;
    env.FONTCONFIG_PATH = path.join(rootfs, "etc", "fonts");
  }
  return env;
}

function commandExists(cmd, env = process.env) {
  try {
    execFileSync("which", [cmd], { env, stdio: "ignore" });
    return true;
  } catch {
    return false;
  }
}

function pyqt6Available(env = process.env) {
  try {
    execFileSync("python3", ["-c", "import PyQt6.QtWidgets, PyQt6.QtSvg"], { env, stdio: "ignore" });
    return true;
  } catch {
    return false;
  }
}

function patchUserspaceXvfb(rootfs = USER_ROOTFS) {
  const xvfbPath = path.join(rootfs, "usr", "bin", "Xvfb");
  if (!fs.existsSync(xvfbPath)) return;
  const buf = fs.readFileSync(xvfbPath);
  let changed = false;

  // In Xorg's ddxLoad.c, XkbBinDirectory ("/usr/bin") and XKM_OUTPUT_DIR ("/var/lib/xkb/")
  // are compiled-in paths with no CLI override. Redirect only in our private userspace copy
  // so xkbcomp resolves via PATH and compiled .xkm files write to /tmp/.
  const binMarker = Buffer.from("/usr/bin\0/usr/share/X11/", "ascii");
  const binIdx = buf.indexOf(binMarker);
  if (binIdx !== -1) {
    buf.fill(0, binIdx, binIdx + 8);
    changed = true;
  }

  const varMarker = Buffer.from("/var/lib/xkb/\0", "ascii");
  const varIdx = buf.indexOf(varMarker);
  if (varIdx !== -1) {
    const repl = Buffer.alloc(varMarker.length, 0);
    repl.write("/tmp/", 0, "ascii");
    repl.copy(buf, varIdx);
    changed = true;
  }

  if (changed) {
    const mode = fs.statSync(xvfbPath).mode;
    fs.writeFileSync(xvfbPath, buf);
    fs.chmodSync(xvfbPath, mode);
  }
}

function detectRuntimeState() {
  const neededCmds = ["Xvfb", "openbox", "x11vnc", "websockify"];
  const sysOk =
    neededCmds.every((c) => commandExists(c, process.env)) &&
    fs.existsSync(SYSTEM_NOVNC_DIR) &&
    pyqt6Available(process.env);
  if (sysOk) {
    return {
      ready: true,
      mode: "system",
      env: { ...process.env },
      novncDir: SYSTEM_NOVNC_DIR,
      xkbDir: null,
      openboxConfig: null,
    };
  }

  const userEnv = buildUserspaceEnv(USER_ROOTFS);
  const userOk =
    neededCmds.every((c) => commandExists(c, userEnv)) &&
    fs.existsSync(USER_NOVNC_DIR) &&
    pyqt6Available(userEnv);
  if (userOk) {
    patchUserspaceXvfb(USER_ROOTFS);
    const userXkbDir = path.join(USER_ROOTFS, "usr", "share", "X11", "xkb");
    const xkbDir = fs.existsSync(userXkbDir)
      ? userXkbDir
      : fs.existsSync("/usr/share/X11/xkb")
        ? "/usr/share/X11/xkb"
        : null;
    const openboxConfig = path.join(USER_ROOTFS, "etc", "xdg", "openbox", "rc.xml");
    return {
      ready: true,
      mode: "userspace",
      env: userEnv,
      novncDir: USER_NOVNC_DIR,
      xkbDir,
      openboxConfig: fs.existsSync(openboxConfig) ? openboxConfig : null,
    };
  }

  return { ready: false, mode: "missing", env: { ...process.env }, novncDir: SYSTEM_NOVNC_DIR };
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

async function findFreeLoopbackPort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on("error", reject);
    srv.listen(0, "127.0.0.1", () => {
      const addr = srv.address();
      const port = typeof addr === "object" && addr ? addr.port : 5900;
      srv.close((closeErr) => {
        if (closeErr) reject(closeErr);
        else resolve(port);
      });
    });
  });
}

function detectDebianCodename() {
  try {
    const osRelease = fs.readFileSync("/etc/os-release", "utf8");
    const match = osRelease.match(/^VERSION_CODENAME=["']?([a-z0-9-]+)["']?$/m);
    if (match) return match[1];
  } catch {
    // default below
  }
  return "bookworm";
}

async function installUserspaceDependencies() {
  const aptDir = path.join(USER_RUNTIME_BASE, "apt");
  const stateDir = path.join(aptDir, "state");
  const listsDir = path.join(stateDir, "lists", "partial");
  const cacheDir = path.join(aptDir, "cache");
  const archivesDir = path.join(cacheDir, "archives");
  const etcDir = path.join(aptDir, "etc");
  const sourcesFile = path.join(aptDir, "sources.list");

  fs.mkdirSync(listsDir, { recursive: true });
  fs.mkdirSync(path.join(archivesDir, "partial"), { recursive: true });
  fs.mkdirSync(path.join(etcDir, "preferences.d"), { recursive: true });
  fs.mkdirSync(path.join(etcDir, "apt.conf.d"), { recursive: true });
  fs.mkdirSync(USER_ROOTFS, { recursive: true });

  const statusDst = path.join(stateDir, "status");
  fs.copyFileSync("/var/lib/dpkg/status", statusDst);

  const codename = detectDebianCodename();
  const sourcesContent = [
    `deb http://deb.debian.org/debian ${codename} main`,
    `deb http://deb.debian.org/debian ${codename}-updates main`,
    `deb http://deb.debian.org/debian-security ${codename}-security main`,
    "",
  ].join("\n");
  fs.writeFileSync(sourcesFile, sourcesContent, "utf8");

  const currentUser = os.userInfo().username;
  const aptOpts = [
    "-o",
    `Dir::State=${stateDir}`,
    "-o",
    `Dir::State::status=${statusDst}`,
    "-o",
    `Dir::Cache=${cacheDir}`,
    "-o",
    `Dir::Etc::sourcelist=${sourcesFile}`,
    "-o",
    "Dir::Etc::sourceparts=-",
    "-o",
    `Dir::Etc::preferencesparts=${path.join(etcDir, "preferences.d")}`,
    "-o",
    `Dir::Etc::parts=${path.join(etcDir, "apt.conf.d")}`,
    "-o",
    `APT::Sandbox::User=${currentUser}`,
    "-o",
    "Debug::NoLocking=1",
  ];

  console.log(`Installing preview dependencies into userspace cache (${USER_ROOTFS})...`);
  await runCommand("apt-get", [...aptOpts, "update", "-qq"]);
  await runCommand("apt-get", [
    ...aptOpts,
    "-y",
    "-qq",
    "-d",
    "--no-install-recommends",
    "install",
    ...REQUIRED_APT_PACKAGES,
  ]);

  const debs = fs
    .readdirSync(archivesDir)
    .filter((name) => name.endsWith(".deb"))
    .sort();
  console.log(`Extracting ${debs.length} Debian packages into userspace runtime...`);
  for (const deb of debs) {
    await runCommand("dpkg-deb", ["-x", path.join(archivesDir, deb), USER_ROOTFS]);
  }
  patchUserspaceXvfb(USER_ROOTFS);
  fs.rmSync(aptDir, { recursive: true, force: true });
}

async function ensureSystemDependencies(bindConfig) {
  let state = detectRuntimeState();
  if (state.ready) return state;

  console.log(
    `Missing runtime dependencies detected; starting temporary ${bindConfig.host}:${WEB_PORT} bootstrap page...`
  );
  bootstrapServer = http.createServer((req, res) => {
    if (!bindConfig.isLoopback && !isAuthorizedRequest(req, bindConfig.authToken)) {
      res.writeHead(401, { "Content-Type": "text/plain; charset=utf-8" });
      res.end("Unauthorized");
      return;
    }
    res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
    res.end(
      "<!doctype html><html><head><meta http-equiv='refresh' content='3'><title>SmartBoot</title></head>" +
        "<body style='font-family:sans-serif;padding:2rem;background:#1e222a;color:#e5e7eb'>" +
        "<h2>Starting SmartBoot Display Environment...</h2>" +
        "<p>Installing Xvfb / Openbox / noVNC / PyQt6 runtime packages. Page refreshes automatically.</p>" +
        "</body></html>"
    );
  });
  await new Promise((resolve) => bootstrapServer.listen(WEB_PORT, bindConfig.host, resolve));

  const isRoot = typeof process.getuid === "function" && process.getuid() === 0;
  if (isRoot) {
    const aptEnv = { ...process.env, DEBIAN_FRONTEND: "noninteractive" };
    await runCommand("apt-get", ["update", "-qq"], aptEnv);
    await runCommand(
      "apt-get",
      ["install", "-y", "-qq", "--no-install-recommends", ...REQUIRED_APT_PACKAGES],
      aptEnv
    );
  } else {
    await installUserspaceDependencies();
  }

  await new Promise((resolve) => bootstrapServer.close(resolve));
  bootstrapServer = null;

  state = detectRuntimeState();
  if (!state.ready) {
    throw new Error("Preview runtime dependencies are still missing after installation.");
  }
  return state;
}

function ensureNoVncIndex(novncDir = SYSTEM_NOVNC_DIR) {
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

function startAuthenticatedProxy(listenHost, listenPort, upstreamPort, authToken) {
  const server = http.createServer((req, res) => {
    if (!isAuthorizedRequest(req, authToken)) {
      res.writeHead(401, {
        "Content-Type": "text/plain; charset=utf-8",
        "WWW-Authenticate": 'Bearer realm="SmartBoot Preview"',
      });
      res.end("Unauthorized: valid preview token required.");
      return;
    }
    const proxyReq = http.request(
      {
        host: "127.0.0.1",
        port: upstreamPort,
        method: req.method,
        path: req.url,
        headers: req.headers,
      },
      (proxyRes) => {
        res.writeHead(proxyRes.statusCode || 502, proxyRes.headers);
        proxyRes.pipe(res);
      }
    );
    proxyReq.on("error", () => {
      res.writeHead(502, { "Content-Type": "text/plain; charset=utf-8" });
      res.end("Upstream preview unavailable.");
    });
    req.pipe(proxyReq);
  });

  server.on("upgrade", (req, clientSocket, head) => {
    if (!isAuthorizedRequest(req, authToken)) {
      clientSocket.write(
        "HTTP/1.1 401 Unauthorized\r\nConnection: close\r\nContent-Type: text/plain\r\n\r\nUnauthorized\r\n"
      );
      clientSocket.destroy();
      return;
    }
    const upstream = net.connect(upstreamPort, "127.0.0.1", () => {
      let reqLines = `${req.method} ${req.url} HTTP/${req.httpVersion}\r\n`;
      for (const [k, v] of Object.entries(req.headers)) {
        if (v !== undefined) {
          reqLines += `${k}: ${Array.isArray(v) ? v.join(", ") : v}\r\n`;
        }
      }
      reqLines += "\r\n";
      upstream.write(reqLines);
      if (head && head.length) upstream.write(head);
      upstream.pipe(clientSocket);
      clientSocket.pipe(upstream);
    });
    upstream.on("error", () => clientSocket.destroy());
    clientSocket.on("error", () => upstream.destroy());
  });

  return new Promise((resolve, reject) => {
    server.on("error", reject);
    server.listen(listenPort, listenHost, () => resolve(server));
  });
}

export function shutdown() {
  if (shuttingDown) return;
  shuttingDown = true;
  if (bootstrapServer) {
    try {
      bootstrapServer.close();
    } catch {
      // ignore
    }
  }
  if (authProxyServer) {
    try {
      authProxyServer.close();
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
  if (runtimeDir) {
    try {
      fs.rmSync(runtimeDir, { recursive: true, force: true });
    } catch {
      // ignore
    }
  }
  setTimeout(() => process.exit(0), 500);
}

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
  const bindConfig = validateBindConfiguration();
  process.on("SIGINT", shutdown);
  process.on("SIGTERM", shutdown);

  const runtime = await ensureSystemDependencies(bindConfig);
  const runtimeEnv = runtime.env;
  ensureNoVncIndex(runtime.novncDir);

  const display = allocateDisplay({ start: 99, end: 199 });
  runtimeDir = fs.mkdtempSync(path.join(os.tmpdir(), "smartboot-runtime-"));
  fs.chmodSync(runtimeDir, 0o700);

  const vncPort = DEFAULT_VNC_PORT || (await findFreeLoopbackPort());

  const xvfbArgs = [display, "-screen", "0", SCREEN_GEOMETRY, "-nolisten", "tcp", "-ac"];
  if (runtime.xkbDir) {
    xvfbArgs.push("-xkbdir", runtime.xkbDir);
  }
  console.log(`Starting Xvfb on ${display} (${SCREEN_GEOMETRY}, mode=${runtime.mode})...`);
  startProcess("Xvfb", xvfbArgs, runtimeEnv, 2000);
  const xReady = await waitForFile(`/tmp/.X11-unix/X${display.slice(1)}`, 5000);
  if (!xReady) {
    throw new Error(`Xvfb failed to create display socket for ${display}`);
  }

  const guiEnv = {
    ...runtimeEnv,
    DISPLAY: display,
    QT_X11_NO_MITSHM: "1",
    XDG_RUNTIME_DIR: runtimeDir,
  };

  const openboxArgs = runtime.openboxConfig ? ["--config-file", runtime.openboxConfig] : [];
  console.log("Starting Openbox window manager...");
  startProcess("openbox", openboxArgs, guiEnv, 2000);
  await sleep(300);

  const x11vncArgs = [
    "-display",
    display,
    "-forever",
    "-shared",
    "-rfbport",
    String(vncPort),
    "-listen",
    "127.0.0.1",
    "-noxdamage",
    "-quiet",
  ];
  if (bindConfig.vncPassword) {
    const pwFile = path.join(runtimeDir, "vnc.pass");
    execFileSync("x11vnc", ["-storepasswd", bindConfig.vncPassword, pwFile], {
      env: runtimeEnv,
      stdio: "ignore",
    });
    fs.chmodSync(pwFile, 0o600);
    x11vncArgs.push("-rfbauth", pwFile);
  } else {
    x11vncArgs.push("-nopw");
  }

  console.log(`Starting x11vnc on 127.0.0.1:${vncPort}...`);
  startProcess("x11vnc", x11vncArgs, guiEnv, 2000);
  const vncReady = await waitForPort("127.0.0.1", vncPort, 5000);
  if (!vncReady) {
    throw new Error(`x11vnc failed to listen on 127.0.0.1:${vncPort}`);
  }

  console.log("Launching SmartBoot PyQt6 application...");
  startProcess("python3", ["main.py"], guiEnv, 2000);

  if (bindConfig.isLoopback) {
    console.log(`Starting noVNC/websockify on ${bindConfig.host}:${WEB_PORT} -> 127.0.0.1:${vncPort}...`);
    startProcess(
      "websockify",
      [
        `--web=${runtime.novncDir}`,
        `${bindConfig.host}:${WEB_PORT}`,
        `127.0.0.1:${vncPort}`,
      ],
      runtimeEnv,
      2000
    );
  } else {
    const internalWsPort = await findFreeLoopbackPort();
    console.log(`Starting loopback websockify on 127.0.0.1:${internalWsPort} -> 127.0.0.1:${vncPort}...`);
    startProcess(
      "websockify",
      [
        `--web=${runtime.novncDir}`,
        `127.0.0.1:${internalWsPort}`,
        `127.0.0.1:${vncPort}`,
      ],
      runtimeEnv,
      2000
    );
    await waitForPort("127.0.0.1", internalWsPort, 5000);
    authProxyServer = await startAuthenticatedProxy(
      bindConfig.host,
      WEB_PORT,
      internalWsPort,
      bindConfig.authToken
    );
    console.log(`Authenticated preview proxy listening on ${bindConfig.host}:${WEB_PORT}`);
  }
}

const isMainModule =
  Boolean(process.argv[1]) &&
  import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href;

if (isMainModule) {
  main().catch((err) => {
    console.error("Failed to start SmartBoot display server:", err);
    process.exit(1);
  });
}
