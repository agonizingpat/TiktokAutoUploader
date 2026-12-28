/** @type {import('tailwindcss').Config} */
// Dark, Multilogin-style theme. The slate scale is inverted so every existing
// page (written for a light UI) renders dark without per-page rewrites.
export default {
  content: ["./index.html", "./src/**/*.{ts,tsx}"],
  theme: {
    extend: {
      fontFamily: {
        sans: ['"Plus Jakarta Sans"', "ui-sans-serif", "system-ui", "sans-serif"],
        mono: ['"JetBrains Mono"', "ui-monospace", "monospace"],
      },
      colors: {
        canvas: "#0b0d12",
        panel: "#12151c",
        raised: "#191d26",
        slate: {
          50: "#181c24", 100: "#1e232d", 200: "#272d39", 300: "#363d4c", 400: "#5b6273",
          500: "#8a91a2", 600: "#a8aebc", 700: "#c4c9d4", 800: "#dde1e8", 900: "#eef0f5", 950: "#f8f9fb",
        },
        brand: {
          50: "#1f1838", 100: "#2a2050", 300: "#b9a6ff", 400: "#9d82ff",
          500: "#7d5cff", 600: "#6c47ff", 700: "#8a6bff", 900: "#ede9fe",
        },
      },
      boxShadow: { glow: "0 0 0 1px rgba(125,92,255,.35), 0 8px 30px -8px rgba(108,71,255,.45)" },
    },
  },
  plugins: [],
};
