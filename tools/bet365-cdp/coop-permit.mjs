import {Socket} from 'node:net';

const OK = Buffer.from('ok\n');
const TIMEOUT_MS = 150;
// sun_path vrátane ukončovacej nuly: dlhšia cesta sa nesmie skrátiť na iný socket.
const PATH_BYTES = process.platform === 'linux' ? 108 : 104;

// Jedno spojenie na požiadavku. Limit zahŕňa pripojenie, celú odpoveď aj EOF.
export function coopPermit(path, site) {
  if (typeof path !== 'string' || !path.startsWith('/') || path.includes('\0') ||
      Buffer.byteLength(path) >= PATH_BYTES) return false;
  if (typeof site !== 'string' || !/^[a-z][a-z0-9_]{0,31}$/.test(site)) return false;

  const deadline = performance.now() + TIMEOUT_MS;
  return new Promise(resolve => {
    const socket = new Socket();
    const timer = setTimeout(() => finish(false), TIMEOUT_MS);
    let received = 0, finished = false;
    function finish(granted) {
      if (finished) return;
      finished = true;
      clearTimeout(timer);
      socket.destroy();
      resolve(granted);
    }
    socket.once('error', () => finish(false));
    socket.once('close', () => finish(false));
    socket.on('data', chunk => {
      if (!chunk.equals(OK.subarray(received, received + chunk.length))) return finish(false);
      received += chunk.length;
    });
    socket.once('end', () => finish(received === OK.length && performance.now() < deadline));
    try {
      socket.connect({path});
      socket.write(`permit ${site}\n`);
    } catch {
      finish(false);
    }
  });
}
