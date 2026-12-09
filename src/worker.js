import { Container } from "@cloudflare/containers";
import { DurableObject } from "cloudflare:workers";
import { guardAnalysis } from "./size-guard.mjs";
import { VisitorAnalytics } from "./visitor-store.mjs";
import { dashboardHtml } from "./analytics-dashboard.mjs";
import world from "./analytics-world.json";
import { BatchPassStore as BatchPassHandler, activeBatchOrder, batchRecoveryCode, batchWebhook, passStatus, redeemBatchPass, signedBatchTier, startBatchCheckout } from "./batch-pass.mjs";
import { TranscriptAccountStore as TranscriptAccountHandler, developerCheckout, developerKey, developerPortal, developerRecovery, developerRedeem, developerStatus, developerWebhook, paidTranscript } from "./transcript-api.mjs";
import { developerDashboardHtml } from "./developer-dashboard.mjs";

export { VisitorAnalytics };

export class BatchPassStore extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.handler = new BatchPassHandler(ctx);
  }

  fetch(request) { return this.handler.fetch(request); }
  alarm() { return this.handler.alarm(); }
}

export class TranscriptAccountStore extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.handler = new TranscriptAccountHandler(ctx);
  }

  fetch(request) { return this.handler.fetch(request); }
  alarm() { return this.handler.alarm(); }
}

function dashboardAuthorized(request, env) {
  if (!env.DASHBOARD_PASSWORD) return false;
  const header = request.headers.get("Authorization") || "";
  if (!header.startsWith("Basic ") || header.length > 500) return false;
  try {
    const decoded = atob(header.slice(6));
    const expected = `admin:${env.DASHBOARD_PASSWORD}`;
    if (decoded.length !== expected.length) return false;
    let diff = 0;
    for (let i = 0; i < decoded.length; i++) diff |= decoded.charCodeAt(i) ^ expected.charCodeAt(i);
    return diff === 0;
  } catch { return false; }
}

// Google Analytics needs prior consent here: the UK, the 27 EU member states and
// the rest of the EEA. An unknown location is treated as needing consent.
const CONSENT_COUNTRIES = new Set([
  "AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR", "DE", "GR", "HU", "IE",
  "IT", "LV", "LT", "LU", "MT", "NL", "PL", "PT", "RO", "SK", "SI", "ES", "SE",
  "IS", "LI", "NO", "GB",
]);

function consentRequired(country) {
  return !/^[A-Z]{2}$/.test(country || "") || country === "XX" || country === "T1" || CONSENT_COUNTRIES.has(country);
}

function privateHeaders(extra = {}) {
  return { "Cache-Control": "private, no-store", "X-Robots-Tag": "noindex, nofollow", ...extra };
}

function dashboardChallenge() {
  return new Response("Sign in to view SaveFromNet analytics.", {
    status: 401,
    headers: privateHeaders({ "WWW-Authenticate": 'Basic realm="SaveFromNet analytics", charset="UTF-8"' }),
  });
}

async function visitorHash(request, secret) {
  const day = new Date().toISOString().slice(0, 10);
  const ip = request.headers.get("CF-Connecting-IP") || "unknown";
  const agent = (request.headers.get("User-Agent") || "").slice(0, 256);
  const key = await crypto.subtle.importKey("raw", new TextEncoder().encode(secret),
    { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const bytes = await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(`${day}|${ip}|${agent}`));
  return [...new Uint8Array(bytes)].map(byte => byte.toString(16).padStart(2, "0")).join("");
}

function record(env, event, platform = "unknown", tool = "unknown", format = "", status = 0) {
  const clean = (value, pattern) => typeof value === "string" && pattern.test(value) ? value : "unknown";
  try {
    env.EVENTS?.writeDataPoint({
      blobs: [clean(event, /^[a-z_]{1,40}$/), clean(platform, /^(youtube|instagram|tiktok|facebook|pinterest|reddit|threads|dailymotion|unknown)$/),
        clean(tool, /^[a-z0-9-]{1,60}$/), clean(format, /^(mp3|mp4|m4a|webm|jpg|jpeg|png|gif|webp|heic|unknown|)$/), String(status)],
      doubles: [1],
      indexes: ["savefromnet"],
    });
  } catch (error) {
    console.error("Could not record aggregate event", error);
  }
}

async function smallJson(request) {
  if (Number(request.headers.get("content-length") || 0) > 4096) return {};
  const reader = request.clone().body?.getReader();
  if (!reader) return {};
  const chunks = [];
  let length = 0;
  try {
    while (length <= 4096) {
      const { done, value } = await reader.read();
      if (done) break;
      length += value.byteLength;
      if (length > 4096) return {};
      chunks.push(value);
    }
    const buffer = new Uint8Array(length);
    let offset = 0;
    for (const chunk of chunks) { buffer.set(chunk, offset); offset += chunk.byteLength; }
    const parsed = JSON.parse(new TextDecoder().decode(buffer));
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : {};
  } catch {
    return {};
  } finally {
    reader.cancel().catch(() => {});
  }
}

export class DownloaderContainer extends Container {
  defaultPort = 8080;
  sleepAfter = "5m";

  constructor(ctx, env) {
    super(ctx, env);
    const envVars = {};
    if (env.BATCH_TIER_SIGNING_KEY) envVars.BATCH_TIER_SIGNING_KEY = env.BATCH_TIER_SIGNING_KEY;
    // Residential proxy for YouTube requests only; see config.youtube_proxy_args.
    if (env.YOUTUBE_PROXY_URL) envVars.YOUTUBE_PROXY_URL = env.YOUTUBE_PROXY_URL;
    if (Object.keys(envVars).length) this.envVars = envVars;
  }

  async onActivityExpired() {
    try {
      const response = await this.containerFetch("http://localhost:8080/api/activity");
      if (response.ok && (await response.json()).active > 0) {
        this.renewActivityTimeout();
        return;
      }
    } catch (error) {
      console.error("Unable to check active downloads", error);
    }
    await this.stop();
  }
}

export default {
  async fetch(request, env) {
    const pathname = new URL(request.url).pathname;
    if (pathname === "/developers" || pathname === "/developers/") {
      if (request.method !== "GET") return new Response("Method not allowed", { status: 405 });
      return new Response(developerDashboardHtml, { headers: privateHeaders({ "Content-Type": "text/html; charset=utf-8", "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'self'; frame-ancestors 'none'" }) });
    }
    if (pathname === "/api/developer/status") return request.method === "GET" ? developerStatus(request, env) : new Response("Method not allowed", { status: 405 });
    if (pathname === "/api/developer/checkout") return request.method === "POST" ? developerCheckout(request, env) : new Response("Method not allowed", { status: 405 });
    if (pathname === "/api/developer/recovery") return request.method === "POST" ? developerRecovery(request, env) : new Response("Method not allowed", { status: 405 });
    if (pathname === "/api/developer/redeem") return request.method === "POST" ? developerRedeem(request, env) : new Response("Method not allowed", { status: 405 });
    if (pathname === "/api/developer/key") return request.method === "POST" ? developerKey(request, env) : new Response("Method not allowed", { status: 405 });
    if (pathname === "/api/developer/portal") return request.method === "POST" ? developerPortal(request, env) : new Response("Method not allowed", { status: 405 });
    if (pathname === "/api/developer/webhook") return request.method === "POST" ? developerWebhook(request, env) : new Response("Method not allowed", { status: 405 });
    if (pathname === "/api/v2/youtube/transcript") return paidTranscript(request, env);
    const transcriptApi = pathname === "/api/v1/youtube/transcript";
    if (transcriptApi) {
      const headers = { "Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow" };
      if (request.method !== "POST") return Response.json({ code: "method_not_allowed", error: "Use POST to request a YouTube transcript." },
        { status: 405, headers: { ...headers, Allow: "POST" } });
      if (!/^application\/json(?:\s*;|$)/i.test(request.headers.get("Content-Type") || "")) {
        return Response.json({ code: "unsupported_media_type", error: "Send a JSON request body." },
          { status: 415, headers });
      }
      if (Number(request.headers.get("Content-Length") || 0) > 4096) {
        return Response.json({ code: "request_too_large", error: "The request is too large." },
          { status: 413, headers });
      }
      const input = await smallJson(request);
      if (typeof input.url !== "string" || !input.url.trim() || input.url.length > 2048 ||
          (input.language !== undefined && (typeof input.language !== "string" || !/^[A-Za-z0-9-]{2,20}$/.test(input.language)))) {
        return Response.json({ code: "invalid_request", error: "Send a YouTube video URL and an optional caption language code." },
          { status: 400, headers });
      }
    }
    if (pathname === "/api/batch-pass/status") {
      if (request.method !== "GET") return new Response("Method not allowed", { status: 405 });
      return passStatus(request, env);
    }
    if (pathname === "/api/batch-pass/checkout") {
      if (request.method !== "POST") return new Response("Method not allowed", { status: 405 });
      return startBatchCheckout(request, env);
    }
    if (pathname === "/api/batch-pass/recovery") {
      if (request.method !== "POST") return new Response("Method not allowed", { status: 405 });
      return batchRecoveryCode(request, env);
    }
    if (pathname === "/api/batch-pass/redeem") {
      if (request.method !== "POST") return new Response("Method not allowed", { status: 405 });
      return redeemBatchPass(request, env);
    }
    if (pathname === "/api/batch-pass/webhook") {
      if (request.method !== "POST") return new Response("Method not allowed", { status: 405 });
      return batchWebhook(request, env);
    }
    if (pathname === "/analytics" || pathname === "/analytics/") {
      if (request.method !== "GET") return new Response("Method not allowed", { status: 405 });
      if (!dashboardAuthorized(request, env)) return dashboardChallenge();
      return new Response(dashboardHtml, {
        headers: privateHeaders({ "Content-Type": "text/html; charset=utf-8", "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; font-src 'self'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'" }),
      });
    }
    if (pathname === "/api/analytics" || pathname === "/api/analytics/world") {
      if (request.method !== "GET") return new Response("Method not allowed", { status: 405 });
      if (!dashboardAuthorized(request, env)) return dashboardChallenge();
      if (pathname.endsWith("/world")) return Response.json(world, { headers: privateHeaders() });
      const response = await env.VISITOR_ANALYTICS.getByName("global").fetch("https://analytics.internal/stats");
      const headers = new Headers(response.headers);
      for (const [key, value] of Object.entries(privateHeaders())) headers.set(key, value);
      return new Response(response.body, { status: response.status, headers });
    }
    if (pathname === "/api/consent-region") {
      if (request.method !== "GET") return new Response("Method not allowed", { status: 405 });
      return Response.json({ required: consentRequired(request.cf?.country) }, { headers: privateHeaders() });
    }
    if (pathname === "/api/visit") {
      if (request.method !== "POST") return new Response("Method not allowed", { status: 405 });
      const origin = request.headers.get("Origin");
      if (origin && origin !== new URL(request.url).origin) return new Response("Forbidden", { status: 403 });
      if (!env.VISITOR_HASH_KEY) return new Response("Analytics unavailable", { status: 503 });
      const ip = request.headers.get("CF-Connecting-IP") || "unknown";
      const { success } = await env.EVENT_LIMIT.limit({ key: `visit:${ip}` });
      if (!success) return new Response("Too many visits", { status: 429 });
      const body = await smallJson(request);
      if (!['page', 'heartbeat'].includes(body.kind)) return new Response("Invalid visit", { status: 400 });
      const country = /^[A-Z]{2}$/.test(request.cf?.country || "") ? request.cf.country : "XX";
      const visitor = await visitorHash(request, env.VISITOR_HASH_KEY);
      return env.VISITOR_ANALYTICS.getByName("global").fetch("https://analytics.internal/visit", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ visitor, country, kind: body.kind }),
      });
    }
    if (request.method === "POST" && ["/api/image/process", "/api/image/batch", "/api/media/process", "/api/thumbnail"].includes(pathname)) {
      const batch = pathname === "/api/image/batch";
      const media = pathname === "/api/media/process";
      const thumbnail = pathname === "/api/thumbnail";
      const origin = request.headers.get("Origin");
      if (origin && origin !== new URL(request.url).origin) return new Response("Forbidden", { status: 403 });
      const maxBytes = thumbnail ? 4096 : (batch ? 21 : media ? 17 : 9) * 1024 * 1024;
      if (Number(request.headers.get("content-length") || 0) > maxBytes) {
        return new Response(JSON.stringify({ error: thumbnail ? "Use one short YouTube URL." : media ? "Choose a media file under 16 MB." : batch ? "Choose up to five images totaling 20 MB." : "Choose an image under 8 MB." }),
          { status: 413, headers: { "Content-Type": "application/json" } });
      }
      const ip = request.headers.get("CF-Connecting-IP") || "unknown";
      const toolType = thumbnail ? "thumbnail" : media ? "media" : batch ? "image-batch" : "image";
      const { success } = await env.DOWNLOAD_LIMIT.limit({ key: `${toolType}:${ip}` });
      if (!success) {
        record(env, "rate_limited", "unknown", batch ? "batch-image-converter" : toolType, "", 429);
        return new Response(JSON.stringify({ error: "Too many processing requests. Please try again in a minute." }),
          { status: 429, headers: { "Content-Type": "application/json", "Retry-After": "60" } });
      }
    }
    if (request.method === "POST" && (pathname === "/api/translate" || pathname === "/api/weather/us")) {
      const origin = request.headers.get("Origin");
      if (origin && origin !== new URL(request.url).origin) return new Response("Forbidden", { status: 403 });
      if (Number(request.headers.get("content-length") || 0) > 4096) return Response.json({ error: "Use a shorter request." }, { status: 413 });
      const ip = request.headers.get("CF-Connecting-IP") || "unknown";
      const { success } = await env.ANALYZE_LIMIT.limit({ key: `${pathname}:${ip}` });
      if (!success) return Response.json({ error: "Too many requests. Please try again shortly." },
        { status: 429, headers: { "Retry-After": "60" } });
    }
    const body = request.method === "POST" && (pathname === "/api/analyze" || pathname === "/api/download" || pathname === "/api/event") ? await smallJson(request) : {};
    if (request.method === "POST" && (pathname === "/api/download" || pathname === "/api/analyze" || pathname === "/api/transcript" || transcriptApi || pathname === "/api/event")) {
      const ip = request.headers.get("CF-Connecting-IP") || "unknown";
      const limiter = pathname === "/api/download" ? env.DOWNLOAD_LIMIT :
        pathname === "/api/analyze" || pathname === "/api/transcript" || transcriptApi ? env.ANALYZE_LIMIT : env.EVENT_LIMIT;
      const { success } = await limiter.limit({ key: ip });
      if (!success) {
        record(env, "rate_limited", "unknown", "unknown", "", 429);
        return new Response(JSON.stringify({ error: "Too many requests. Please try again shortly." }), {
          status: 429,
          headers: { "Content-Type": "application/json", "Retry-After": "60" },
        });
      }
    }
    if (request.method === "GET" && pathname.startsWith("/api/file/")) {
      const ip = request.headers.get("CF-Connecting-IP") || "unknown";
      const { success } = await env.FILE_LIMIT.limit({ key: ip });
      if (!success) {
        record(env, "rate_limited", "unknown", "file", "", 429);
        return new Response(JSON.stringify({ error: "Too many file requests. Please try again shortly." }), {
          status: 429,
          headers: { "Content-Type": "application/json", "Retry-After": "60" },
        });
      }
    }
    if (pathname === "/api/analyze" && request.method === "POST") {
      record(env, "url_submitted", "unknown", "unknown");
    }
    if (pathname === "/api/event" && request.method === "POST" && ["tool_page_view", "download_failed"].includes(body.event)) {
      if (typeof body.tool !== "string" || !/^[a-z0-9-]{1,60}$/.test(body.tool) ||
          !["youtube", "instagram", "tiktok", "facebook", "pinterest", "reddit", "threads", "dailymotion", "unknown"].includes(body.platform)) {
        return new Response(JSON.stringify({ error: "Invalid event context." }),
          { status: 400, headers: { "Content-Type": "application/json" } });
      }
      record(env, body.event, body.platform, body.tool, body.format || "", 200);
      return new Response(JSON.stringify({ ok: true }),
        { status: 200, headers: { "Content-Type": "application/json", "Cache-Control": "no-store" } });
    }
    let upstream = request;
    if (transcriptApi) upstream = new Request(new URL("/api/transcript", request.url), request);
    if (pathname === "/api/image/batch" && request.method === "POST") {
      // The container accepts this header only from the Worker. Remove a
      // caller-supplied value before adding the verified entitlement.
      const headers = new Headers(request.headers);
      headers.delete("X-SFN-Batch-Tier");
      headers.delete("X-SFN-Batch-Time");
      headers.delete("X-SFN-Batch-Signature");
      const paidOrder = await activeBatchOrder(request, env);
      if (paidOrder) {
        const { success } = await env.DOWNLOAD_LIMIT.limit({ key: `image-batch-pass:${paidOrder}` });
        if (!success) return Response.json({ error: "Too many Batch Pro requests. Please try again in a minute." },
          { status: 429, headers: { "Cache-Control": "no-store", "Retry-After": "60" } });
        const proof = await signedBatchTier(env);
        headers.set("X-SFN-Batch-Tier", "pro");
        headers.set("X-SFN-Batch-Time", proof.timestamp);
        headers.set("X-SFN-Batch-Signature", proof.signature);
      }
      upstream = new Request(request, { headers });
    }
    const response = await env.DOWNLOADER.getByName("multi-primary").fetch(upstream);
    if ((pathname === "/api/transcript" || transcriptApi) && request.method === "POST") {
      record(env, response.ok ? "transcript_successful" : "transcript_failed", "youtube", "youtube-to-transcript", "", response.status);
    }
    if (["/api/image/process", "/api/image/batch", "/api/media/process", "/api/thumbnail"].includes(pathname) && request.method === "POST") {
      record(env, response.ok ? (pathname.endsWith("/batch") ? "batch_processed" : pathname === "/api/media/process" ? "media_processed" : pathname === "/api/thumbnail" ? "thumbnail_processed" : "image_processed") : "processing_failed",
        pathname === "/api/thumbnail" ? "youtube" : "unknown", pathname.endsWith("/batch") ? "batch-image-converter" : pathname === "/api/thumbnail" ? "youtube-thumbnail-downloader" : pathname === "/api/media/process" ? "media-upload" : "image", "", response.status);
    }
    if (pathname === "/api/analyze" && request.method === "POST") {
      if (response.ok) {
        try {
          const result = await response.clone().json();
          const safeResult = guardAnalysis(result);
          if (!safeResult.formats.length) {
            record(env, "analysis_failed", result.platform, result.tool, "", 422);
            const headers = new Headers(response.headers);
            headers.delete("Content-Length");
            return new Response(JSON.stringify({ code: "no_formats", error: "No available format fits the 512 MB download limit." }),
              { status: 422, headers });
          }
          record(env, "platform_detected", result.platform, result.tool, "", response.status);
          record(env, "analysis_successful", result.platform, result.tool, "", response.status);
          const headers = new Headers(response.headers);
          headers.delete("Content-Length");
          return new Response(JSON.stringify(safeResult), { status: response.status, headers });
        } catch { record(env, "analysis_failed", "unknown", "unknown", "", 500); }
      } else {
        record(env, "analysis_failed", "unknown", "unknown", "", response.status);
      }
    } else if (pathname === "/api/download" && request.method === "POST" && response.ok) {
      try {
        const result = await response.clone().json();
        record(env, "download_clicked", result.platform, result.tool, result.format, response.status);
        record(env, "download_started", result.platform, result.tool, result.format, response.status);
      } catch { /* The Flask response still reaches the browser. */ }
    } else if (pathname === "/api/event" && request.method === "POST" && response.ok) {
      if (["format_selected", "error_occurred"].includes(body.event)) {
        record(env, body.event, body.platform, body.tool, body.format || "", response.status);
      }
    } else if (request.method === "GET" && pathname.startsWith("/api/file/") && response.status === 200 && response.body) {
      const platform = response.headers.get("X-SFN-Platform") || "unknown";
      const tool = response.headers.get("X-SFN-Tool") || "unknown";
      const format = response.headers.get("X-SFN-Format") || "";
      const headers = new Headers(response.headers);
      headers.delete("X-SFN-Platform");
      headers.delete("X-SFN-Tool");
      headers.delete("X-SFN-Format");
      const stream = response.body.pipeThrough(new TransformStream({
        flush() { record(env, "download_completed", platform, tool, format, response.status); },
      }));
      return new Response(stream, { status: response.status, statusText: response.statusText, headers });
    }
    return response;
  },
};
