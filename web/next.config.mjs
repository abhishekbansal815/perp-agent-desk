// The browser only ever talks to this Next.js server; /api/* is proxied to the Python API.
// Same origin => the session cookie just works, and no secret ever reaches the browser.
const API_URL = process.env.API_URL || "http://localhost:8000";

/** @type {import('next').NextConfig} */
const nextConfig = {
  output: "standalone",
  // gzip buffers Server-Sent Events from the proxied API, so the live run view stayed empty. Off.
  compress: false,
  async rewrites() {
    return [{ source: "/api/:path*", destination: `${API_URL}/api/:path*` }];
  },
};
export default nextConfig;
