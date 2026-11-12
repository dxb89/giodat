import path from "node:path";
import { fileURLToPath } from "node:url";

// The user app's policy minus what the consoles never do (uploads to storage, downloads, workers): the consoles are
// the privileged UI, so an injected script must find nowhere to load from or send to (audit 2026-11-11, finding 5)
const csp = [
  "default-src 'self'",
  "script-src 'self' 'unsafe-inline'", // Next.js inline bootstrap; use nonces for a stricter policy
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data:",
  "connect-src 'self'",
  "form-action 'self'",
  "frame-ancestors 'none'",
  "base-uri 'self'",
  "object-src 'none'",
].join("; ");

const securityHeaders = [
  { key: "X-Frame-Options", value: "DENY" },
  { key: "X-Content-Type-Options", value: "nosniff" },
  { key: "Referrer-Policy", value: "no-referrer" },
  { key: "Permissions-Policy", value: "camera=(), microphone=(), geolocation=()" },
  // dev server needs eval for fast refresh, so only enforce CSP in production
  ...(process.env.NODE_ENV === "production" ? [{ key: "Content-Security-Policy", value: csp }] : []),
];

/** @type {import('next').NextConfig} */

const nextConfig = {
  output: "standalone", // small Docker image (see Dockerfile)
  // monorepo: trace files from the repo root and compile the shared TS package
  outputFileTracingRoot: path.join(path.dirname(fileURLToPath(import.meta.url)), "../../"),
  transpilePackages: ["@giodat/shared"],
  poweredByHeader: false,
  reactStrictMode: true,
  async headers() {
    return [{ source: "/:path*", headers: securityHeaders }];
  },
};

export default nextConfig;
