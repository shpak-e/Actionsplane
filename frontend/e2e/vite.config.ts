import { defineConfig } from "vite";

// Preview server for the browser tests. It has no proxy on purpose: the main vite.config.ts forwards
// /api to localhost:8000, which may be a live stack connected to real repositories.
export default defineConfig({ preview: { proxy: {} } });
