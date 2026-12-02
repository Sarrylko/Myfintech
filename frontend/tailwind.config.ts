import type { Config } from "tailwindcss";

/*
 * MyFintech design system — "Security print"
 *
 * The palette borrows from printed money: banknote paper, intaglio ink,
 * portrait blue, note green and cinnabar. Tailwind's stock scales are
 * remapped onto it so the ~35k lines of page code that use gray/blue/red
 * utilities pick up the system without being rewritten.
 */

// Paper → ink. Cool green-grey neutrals, luminance-matched to Tailwind's gray.
const ink = {
  50: "#F5F7F3",
  100: "#ECEFE9",
  200: "#DCE1D9",
  300: "#C3CAC0",
  400: "#959E93",
  500: "#636D64",
  600: "#4F5A52",
  700: "#3C463F",
  800: "#28312C",
  900: "#1A2220",
  950: "#101614",
};

// Portrait blue — actions, links, selection.
const portrait = {
  50: "#EEF2FA",
  100: "#DCE4F4",
  200: "#B9C8E8",
  300: "#8CA3D6",
  400: "#5E7DC0",
  500: "#3E5FA8",
  600: "#2D4A8E",
  700: "#243C75",
  800: "#1D305D",
  900: "#172647",
  950: "#0F1830",
};

// Note green — gains, income, money in.
const note = {
  50: "#EDF6F0",
  100: "#D3EADB",
  200: "#A8D4B8",
  300: "#73B78E",
  400: "#469968",
  500: "#2B7D4F",
  600: "#21673F",
  700: "#1C5334",
  800: "#18432B",
  900: "#133523",
  950: "#0A1F14",
};

// Cinnabar — debt, losses, money out, errors.
const cinnabar = {
  50: "#FBEFEE",
  100: "#F6DAD7",
  200: "#ECB4AE",
  300: "#DE877E",
  400: "#CC5F55",
  500: "#B5443A",
  600: "#9A3530",
  700: "#7E2B28",
  800: "#652422",
  900: "#4F1D1C",
  950: "#2E0F0E",
};

const config: Config = {
  content: ["./src/**/*.{js,ts,jsx,tsx,mdx}"],
  darkMode: "class",
  theme: {
    extend: {
      fontFamily: {
        sans: ["var(--font-archivo)", "ui-sans-serif", "system-ui", "sans-serif"],
      },
      colors: {
        gray: ink,
        slate: ink,
        zinc: ink,
        neutral: ink,
        blue: portrait,
        indigo: portrait,
        primary: portrait,
        green: note,
        emerald: note,
        finance: note,
        red: cinnabar,
        rose: cinnabar,

        // ── Semantic surface tokens ──
        page: "var(--bg-page)",
        card: "var(--bg-card)",
        elevated: "var(--bg-elevated)",
        subtle: "var(--bg-subtle)",
        muted: "var(--bg-muted)",

        // ── Sidebar ──
        sidebar: {
          DEFAULT: "var(--sidebar-bg)",
          border: "var(--sidebar-border)",
          text: "var(--sidebar-text)",
          "text-hover": "var(--sidebar-text-hover)",
          active: "var(--sidebar-active-bg)",
          "active-text": "var(--sidebar-active-text)",
          indicator: "var(--sidebar-active-indicator)",
          label: "var(--sidebar-section-label)",
          "footer-border": "var(--sidebar-footer-border)",
        },

        border: {
          DEFAULT: "var(--border)",
          subtle: "var(--border-subtle)",
          strong: "var(--border-strong)",
        },

        content: {
          primary: "var(--text-primary)",
          secondary: "var(--text-secondary)",
          muted: "var(--text-muted)",
          disabled: "var(--text-disabled)",
        },

        gain: "var(--gain)",
        loss: "var(--loss)",
        action: "var(--action)",
      },

      boxShadow: {
        xs: "var(--shadow-xs)",
        sm: "var(--shadow-sm)",
        card: "var(--shadow-sm)",
        DEFAULT: "var(--shadow-sm)",
        md: "var(--shadow-md)",
        lg: "var(--shadow-lg)",
        xl: "var(--shadow-lg)",
        "2xl": "var(--shadow-lg)",
      },

      borderRadius: {
        panel: "14px",
      },
    },
  },
  plugins: [],
};
export default config;
