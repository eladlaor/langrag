// langrag-mcp-proxy (Cloudflare Worker)
//
// Route:    mcp.langrag.ai/*
// Upstream: the Cloud Run MCP service (*.run.app), from the plain-text Worker variable
//           UPSTREAM_ORIGIN (e.g. "https://<service>.<region>.run.app"), set at deploy time.
// Headers set on every proxied request (any client-sent copies are stripped first):
//   X-LangRAG-Origin-Auth  the shared origin secret; the server 403s /mcp without it
//                          (server env RAG_MCP_ORIGIN_SECRET must hold the same value).
//   X-LangRAG-Client-IP    the visitor's CF-Connecting-IP, which does not survive to a
//                          non-Cloudflare origin; the server keys its keyless per-IP
//                          quota on it only when the origin secret matches.
// ORIGIN_SECRET is a Worker secret binding (wrangler secret / API), never stored here.

const ORIGIN_AUTH_HEADER = "X-LangRAG-Origin-Auth";
const CLIENT_IP_HEADER = "X-LangRAG-Client-IP";

// Hop-by-hop headers must not be forwarded; host is derived from the new URL.
// The two LangRAG headers are stripped so a client cannot spoof them.
const DROP_HEADERS = [
  "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
  "te", "trailer", "transfer-encoding", "upgrade", "host",
  ORIGIN_AUTH_HEADER.toLowerCase(), CLIENT_IP_HEADER.toLowerCase(),
];

export default {
  async fetch(request, env) {
    if (!env.ORIGIN_SECRET) {
      return new Response("proxy misconfigured: ORIGIN_SECRET missing", { status: 500 });
    }
    if (!env.UPSTREAM_ORIGIN) {
      return new Response("proxy misconfigured: UPSTREAM_ORIGIN missing", { status: 500 });
    }

    const incoming = new URL(request.url);
    const target = new URL(incoming.pathname + incoming.search, env.UPSTREAM_ORIGIN);

    const headers = new Headers(request.headers);
    for (const name of DROP_HEADERS) headers.delete(name);
    headers.set(ORIGIN_AUTH_HEADER, env.ORIGIN_SECRET);
    // CF-Connecting-IP is not guaranteed to survive the subrequest; pass it explicitly.
    const clientIp = request.headers.get("CF-Connecting-IP");
    if (clientIp) headers.set(CLIENT_IP_HEADER, clientIp);

    const hasBody = request.method !== "GET" && request.method !== "HEAD";

    // Response body is returned as a stream, so SSE passes through unbuffered.
    return fetch(target, {
      method: request.method,
      headers,
      body: hasBody ? request.body : null,
      redirect: "manual",
      cache: "no-store",
    });
  },
};
