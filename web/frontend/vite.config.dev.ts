import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Dev-only Vite config (used by the web-dev service in docker-compose.dev.yml
// via `vite --config vite.config.dev.ts`). Mirrors the production nginx
// proxying in web/frontend/nginx.conf, but targets the dev api and the shared
// compose-network services.
//
// Host headers are forwarded unchanged, so API requests arrive at api-dev with
// Host: localhost:5173 — "localhost" is already in the API's allowed hosts.
export default defineConfig({
  plugins: [react()],
  server: {
    host: true,
    port: 5173,
    // The dev stack is also reachable through a cloudflared quick tunnel
    // (autotok-web-tunnel); its hostname changes on every restart.
    allowedHosts: [".trycloudflare.com"],
    // Login events are SSE; http-proxy streams them without buffering.
    proxy: {
      "/api": "http://api-dev:8000",
      "/_vnc_auth": "http://api-dev:8000",
      // nginx strips the /novnc prefix (location /novnc/ -> :6080/).
      "/novnc": {
        target: "http://novnc:6080",
        rewrite: (path) => path.replace(/^\/novnc/, ""),
        ws: true,
      },
      "/websockify": { target: "http://novnc:6080", ws: true },
      // Same rewrite nginx applies: /vpn-browser/<account>/<session>/<path>
      // becomes /proxy/<account>/<path> on vpn-manager.
      "/vpn-browser": {
        target: "http://vpn-manager:7901",
        rewrite: (path) => path.replace(/^\/vpn-browser\/(\d+)\/[a-f0-9]+/, "/proxy/$1"),
        ws: true,
      },
    },
  },
});
