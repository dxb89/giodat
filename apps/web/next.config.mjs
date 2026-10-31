import path from "node:path";
import { fileURLToPath } from "node:url";

// Browsers upload straight to object storage and download from the separate
// download origin, so both must be allowed in the CSP.
const storage = process.env.STORAGE_ORIGIN ?? "http://localhost:8333";
const downloads = process.env.DOWNLOAD_ORIGIN ?? "http://localhost:8334";

const csp = [
  "default-src 'self'",
  "script-src 'self' 'unsafe-inline'", // Next.js inline bootstrap; use nonces for a stricter policy
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data:",
  `connect-src 'self' ${storage}`,
  "worker-src 'self' blob:",
  `form-action 'self' ${storage}`,
  `frame-src ${downloads}`,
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
  output: "standalone",
  outputFileTracingRoot: path.join(path.dirname(fileURLToPath(import.meta.url)), "../../"),
  transpilePackages: ["@searchsvc/shared"],
  poweredByHeader: false,
  reactStrictMode: true,
  async headers() {
    return [{ source: "/:path*", headers: securityHeaders }];
  },
};

export default nextConfig;
