// Browser side of access_keys.py. Only the non-exportable device identity is persisted.
const browserAuth = (() => {
  "use strict";

  const secure = !!(window.isSecureContext && window.crypto?.subtle);
  const hex = bytes => Array.from(new Uint8Array(bytes), n => n.toString(16).padStart(2, "0")).join("");

  async function loadDevice() {
    // Generate outside the transaction. The read and first insert use a single
    // readwrite transaction, so concurrent tabs agree on the same key.
    const pair = await crypto.subtle.generateKey("Ed25519", false, ["sign", "verify"]);
    const candidate = {
      privateKey: pair.privateKey,
      publicKey: hex(await crypto.subtle.exportKey("raw", pair.publicKey)),
    };
    return new Promise((resolve, reject) => {
      const open = indexedDB.open("PureViewRemote", 1);
      open.onupgradeneeded = () => open.result.createObjectStore("keys");
      open.onerror = open.onblocked = () => reject();
      open.onsuccess = () => {
        const db = open.result;
        try {
          const tx = db.transaction("keys", "readwrite");
          const store = tx.objectStore("keys");
          const read = store.get("device");
          read.onsuccess = () => {
            if (!read.result) {
              try { store.add(candidate, "device"); }
              catch (_) { tx.abort(); } // Some browsers cannot clone CryptoKeys.
            }
          };
          tx.oncomplete = () => resolve(read.result || candidate);
          tx.onabort = () => reject();
        } catch (err) {
          reject(err);
        } finally {
          db.close();
        }
      };
    });
  }

  async function device() {
    if (!secure) return null;
    let timer;
    try {
      const identity = await Promise.race([
        loadDevice(),
        new Promise(resolve => { timer = setTimeout(() => resolve(null), 3000); }),
      ]);
      if (identity?.privateKey?.extractable === false && identity.privateKey.algorithm.name === "Ed25519"
          && /^[a-f0-9]{64}$/.test(identity.publicKey)) {
        return identity;
      }
    } catch (_) {
      // No durable WebCrypto key. Keep PIN/QR pairing with local confirmation.
    } finally {
      clearTimeout(timer);
    }
    return null;
  }

  function passwordBase(password) {
    if (!secure || !password) throw new Error("Secure context and password required");
    const bytes = new TextEncoder().encode(password);
    try {
      return crypto.subtle.importKey("raw", bytes, "PBKDF2", false, ["deriveBits"]);
    } finally {
      bytes.fill(0);
    }
  }

  async function passwordKey(base, deviceId) {
    const salt = new TextEncoder().encode("PureViewRemote/password/v1/" + deviceId);
    const seed = new Uint8Array(await crypto.subtle.deriveBits({
      name: "PBKDF2", hash: "SHA-256", iterations: 600000, salt,
    }, base, 256));
    // RFC 8410 PKCS #8 wrapper for a 32-byte Ed25519 private seed.
    const der = new Uint8Array(48);
    der.set([0x30, 0x2e, 2, 1, 0, 0x30, 5, 6, 3, 0x2b, 0x65, 0x70, 4, 0x22, 4, 0x20]);
    der.set(seed, 16);
    seed.fill(0);
    try {
      return await crypto.subtle.importKey("pkcs8", der, "Ed25519", false, ["sign"]);
    } finally {
      der.fill(0);
    }
  }

  async function sign(key, mode, { proof_mode, device_id, nonce }) {
    if (!key || mode !== proof_mode || !["device", "password"].includes(mode)
        || typeof device_id !== "string" || !/^[A-Z0-9]{4,32}$/.test(device_id)
        || typeof nonce !== "string" || !/^[0-9a-f]{64}$/.test(nonce)) {
      throw new Error("Invalid authentication challenge");
    }
    const message = new TextEncoder().encode(`PureViewRemote/v1|${mode}|${device_id}|${nonce}`);
    const privateKey = mode === "password" ? await passwordKey(key, device_id) : key;
    return hex(await crypto.subtle.sign("Ed25519", privateKey, message));
  }

  return { secure, device, passwordBase, sign };
})();
