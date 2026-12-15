/**
 * Cloudflare Worker: Animerza Subber Secrets Vault
 *
 * يدعم طريقتين لتخزين المفاتيح على Cloudflare (أو الاتنين مع بعض):
 *   1) مباشرة جوه Worker Settings -> Variables and Secrets (أسهل طريقة للمبتدئين - مش محتاج KV حتى!)
 *   2) أو في KV Namespace مربوط باسم VAULT_KV (للحفظ والتعديل من الواجهة أو من vault_cli.py --push)
 *
 * المتغيرات المطلوبة في Cloudflare Worker (Settings -> Variables and Secrets):
 *   - VAULT_USER  (مثال: ismail)
 *   - VAULT_PASS  (كلمة سر قوية من اختيارك - علّم Secret)
 *
 * والمفاتيح اللي عايز الأداة تسحبها تلقائياً عند التشغيل (حط اللي بتستخدمه فقط):
 *   - DEEPSEEK_API_KEY
 *   - DOODSTREAM_API_KEY
 *   - MP4UPLOAD_API_KEY
 *   - UQLOAD_API_KEY
 *   - STREAMWISH_API_KEY
 *   - FILEMOON_API_KEY
 *   - PIXELDRAIN_API_KEY
 *   - GOFILE_API_TOKEN
 *   - DOOD_MIRROR     (اختياري - الافتراضي https://playmogo.com)
 *   - UQLOAD_DOMAIN   (اختياري - الافتراضي https://uqload.cx)
 */

const KV_ENTRY_NAME = "vault:keys";

const ALLOWED_KEYS = [
  "DEEPSEEK_API_KEY",
  "DOODSTREAM_API_KEY",
  "MP4UPLOAD_API_KEY",
  "UQLOAD_API_KEY",
  "STREAMWISH_API_KEY",
  "FILEMOON_API_KEY",
  "PIXELDRAIN_API_KEY",
  "GOFILE_API_TOKEN",
  "UPFILES_API_KEY",
  "UPLOADY_API_KEY",
  "USERSDRIVE_API_KEY",
  "UP4EVER_API_KEY",
  "TELEGRAM_BOT_TOKEN",
  "TELEGRAM_CHAT_ID",
  "DOOD_MIRROR",
  "UQLOAD_DOMAIN",
  "WP_SITE_URL",
  "R2_ACCOUNT_ID",
  "R2_ACCESS_KEY_ID",
  "R2_SECRET_ACCESS_KEY",
  "R2_BUCKET",
  "R2_PUBLIC_URL",
  "GEMINI_API_KEY",
  "WP_INGEST_KEY",
  "VAST_API_KEY",
  "NYAA_WATCHLIST_JSON",
  "AUTO_OLD_QUEUE_JSON",
];

const KV_GLOSSARY_INDEX = "vault:glossaries_index";
const KV_GLOSSARY_PREFIX = "vault:glossary:";

function normalizeSlug(slug) {
  return String(slug || "")
    .trim()
    .toLowerCase()
    .replace(/[^\w\-]+/g, "_")
    .replace(/^_+|_+$/g, "");
}

async function readGlossaryIndex(env) {
  if (!env.VAULT_KV) return [];
  try {
    const raw = await env.VAULT_KV.get(KV_GLOSSARY_INDEX);
    const parsed = raw ? JSON.parse(raw) : [];
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
}

function safeEqual(a, b) {
  const s1 = String(a || "");
  const s2 = String(b || "");
  const len = Math.max(s1.length, s2.length);
  let diff = s1.length ^ s2.length;
  for (let i = 0; i < len; i++) {
    diff |= (s1.charCodeAt(i) || 0) ^ (s2.charCodeAt(i) || 0);
  }
  return diff === 0;
}

function jsonResp(obj, status = 200) {
  return new Response(JSON.stringify(obj), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
    },
  });
}

function parseBasicAuth(request) {
  const auth = request.headers.get("Authorization") || "";
  if (!auth.startsWith("Basic ")) return null;
  try {
    const decoded = atob(auth.slice(6).trim());
    const idx = decoded.indexOf(":");
    if (idx < 0) return null;
    return {
      username: decoded.slice(0, idx),
      password: decoded.slice(idx + 1),
    };
  } catch {
    return null;
  }
}

async function readAllKeys(env) {
  const out = {};
  // 1) Read from Worker Environment Variables / Secrets
  for (const k of ALLOWED_KEYS) {
    const v = env[k];
    if (typeof v === "string" && v.trim()) {
      out[k] = v.trim();
    }
  }
  // 2) Overlay from KV if VAULT_KV binding is configured
  if (env.VAULT_KV) {
    const raw = await env.VAULT_KV.get(KV_ENTRY_NAME);
    if (raw) {
      try {
        const parsed = JSON.parse(raw);
        if (parsed && typeof parsed === "object") {
          for (const k of ALLOWED_KEYS) {
            const v = parsed[k];
            if (typeof v === "string" && v.trim()) {
              out[k] = v.trim();
            }
          }
        }
      } catch {
        // Ignore malformed KV JSON
      }
    }
  }
  return out;
}

export default {
  async fetch(request, env) {
    if (!env.VAULT_USER || !env.VAULT_PASS) {
      return jsonResp(
        { ok: false, error: "Set VAULT_USER and VAULT_PASS in Cloudflare Worker variables." },
        500
      );
    }

    // Optional authenticated GET (Basic Auth or headers)
    if (request.method === "GET") {
      const basic = parseBasicAuth(request);
      const headerUser = request.headers.get("X-Vault-User") || "";
      const headerPass = request.headers.get("X-Vault-Pass") || "";
      const user = basic ? basic.username : headerUser;
      const pass = basic ? basic.password : headerPass;

      if (!user && !pass) {
        return jsonResp({
          ok: true,
          service: "animerza-vault",
          kv_bound: Boolean(env.VAULT_KV),
          hint: "Send POST JSON {action:'get', username, password} or Basic Auth GET.",
        });
      }
      if (!safeEqual(user, env.VAULT_USER) || !safeEqual(pass, env.VAULT_PASS)) {
        return jsonResp({ ok: false, error: "Invalid username or password." }, 401);
      }
      const keys = await readAllKeys(env);
      return jsonResp({ ok: true, keys });
    }

    if (request.method !== "POST") {
      return jsonResp({ ok: false, error: "Method not allowed." }, 405);
    }

    let body;
    try {
      body = await request.json();
    } catch {
      return jsonResp({ ok: false, error: "Invalid JSON body." }, 400);
    }

    const username = String(body.username || "").trim();
    const password = String(body.password || "");
    if (!safeEqual(username, env.VAULT_USER) || !safeEqual(password, env.VAULT_PASS)) {
      return jsonResp({ ok: false, error: "Invalid username or password." }, 401);
    }

    const action = String(body.action || "get").toLowerCase();
    if (action === "get") {
      const keys = await readAllKeys(env);
      return jsonResp({ ok: true, keys });
    }

    if (action === "set") {
      if (!env.VAULT_KV) {
        return jsonResp(
          { ok: false, error: "VAULT_KV binding is not set. Add keys in Worker Variables or bind VAULT_KV." },
          400
        );
      }
      const incoming = body.keys && typeof body.keys === "object" ? body.keys : {};
      const existing = await readAllKeys(env);
      const next = { ...existing };
      for (const k of ALLOWED_KEYS) {
        if (Object.prototype.hasOwnProperty.call(incoming, k)) {
          const val = String(incoming[k] || "").trim();
          if (val) {
            next[k] = val;
          } else {
            delete next[k];
          }
        }
      }
      await env.VAULT_KV.put(KV_ENTRY_NAME, JSON.stringify(next));
      return jsonResp({ ok: true, saved_count: Object.keys(next).length });
    }

    if (action === "glossaries_list") {
      const list = await readGlossaryIndex(env);
      return jsonResp({ ok: true, glossaries: list });
    }

    if (action === "glossary_get") {
      if (!env.VAULT_KV) {
        return jsonResp({ ok: true, glossary: null });
      }
      const slug = normalizeSlug(body.slug || body.series || "");
      if (!slug) {
        return jsonResp({ ok: false, error: "Missing glossary slug." }, 400);
      }
      try {
        const raw = await env.VAULT_KV.get(KV_GLOSSARY_PREFIX + slug);
        const glossary = raw ? JSON.parse(raw) : null;
        return jsonResp({ ok: true, slug, glossary });
      } catch {
        return jsonResp({ ok: true, slug, glossary: null });
      }
    }

    if (action === "glossary_set") {
      if (!env.VAULT_KV) {
        return jsonResp({ ok: false, error: "VAULT_KV binding is not set." }, 400);
      }
      const glossary = body.glossary && typeof body.glossary === "object" ? body.glossary : null;
      const series = String((glossary && glossary.series) || body.series || "").trim();
      const slug = normalizeSlug(body.slug || series);
      if (!slug || !glossary) {
        return jsonResp({ ok: false, error: "Invalid glossary payload." }, 400);
      }
      const updatedAt = Date.now();
      await env.VAULT_KV.put(KV_GLOSSARY_PREFIX + slug, JSON.stringify(glossary));
      const idx = await readGlossaryIndex(env);
      const nextIdx = [
        { slug, series: series || slug, updated_at: updatedAt },
        ...idx.filter((it) => it && it.slug !== slug),
      ].slice(0, 300);
      await env.VAULT_KV.put(KV_GLOSSARY_INDEX, JSON.stringify(nextIdx));
      return jsonResp({ ok: true, slug, series: series || slug, total: nextIdx.length });
    }

    return jsonResp({ ok: false, error: "Unknown action." }, 400);
  },
};
