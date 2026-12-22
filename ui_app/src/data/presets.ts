import { ContactItem } from "../types";

export interface ColorThemeDefinition {
  name: string;
  primary: string;
  secondary: string;
  accent: string;
  glow: string;
  gradient: string;
  btnGradient: string;
  bgDark: string;
  bgLight: string;
  borderDark: string;
  borderLight: string;
  accentText: string;
}

export const COLOR_THEMES: Record<string, ColorThemeDefinition> = {
  beams: {
    name: "Cyan",
    primary: "#0284c7",
    secondary: "#0ea5e9",
    accent: "#38bdf8",
    glow: "rgba(56, 189, 248, 0.24)",
    gradient: "linear-gradient(135deg, #0ea5e9 0%, #0284c7 100%)",
    btnGradient: "from-sky-500 to-sky-600 hover:from-sky-400 hover:to-sky-500",
    bgDark: "bg-[var(--surface-canvas)]",
    bgLight: "bg-[var(--surface-canvas)]",
    borderDark: "border-white/[0.07]",
    borderLight: "border-black/[0.08]",
    accentText: "text-sky-600 dark:text-sky-300",
  },
  cobalt: {
    name: "Cobalt",
    primary: "#2563eb",
    secondary: "#3b82f6",
    accent: "#60a5fa",
    glow: "rgba(59, 130, 246, 0.24)",
    gradient: "linear-gradient(135deg, #3b82f6 0%, #2563eb 100%)",
    btnGradient: "from-blue-500 to-blue-600 hover:from-blue-400 hover:to-blue-500",
    bgDark: "bg-[var(--surface-canvas)]",
    bgLight: "bg-[var(--surface-canvas)]",
    borderDark: "border-white/[0.07]",
    borderLight: "border-black/[0.08]",
    accentText: "text-blue-600 dark:text-blue-300",
  },
  emerald: {
    name: "Emerald",
    primary: "#059669",
    secondary: "#10b981",
    accent: "#34d399",
    glow: "rgba(16, 185, 129, 0.22)",
    gradient: "linear-gradient(135deg, #10b981 0%, #059669 100%)",
    btnGradient: "from-emerald-500 to-emerald-600 hover:from-emerald-400 hover:to-emerald-500",
    bgDark: "bg-[var(--surface-canvas)]",
    bgLight: "bg-[var(--surface-canvas)]",
    borderDark: "border-white/[0.07]",
    borderLight: "border-black/[0.08]",
    accentText: "text-emerald-600 dark:text-emerald-300",
  },
  sunset: {
    name: "Amber",
    primary: "#d97706",
    secondary: "#f59e0b",
    accent: "#fbbf24",
    glow: "rgba(245, 158, 11, 0.22)",
    gradient: "linear-gradient(135deg, #f59e0b 0%, #d97706 100%)",
    btnGradient: "from-amber-500 to-amber-600 hover:from-amber-400 hover:to-amber-500",
    bgDark: "bg-[var(--surface-canvas)]",
    bgLight: "bg-[var(--surface-canvas)]",
    borderDark: "border-white/[0.07]",
    borderLight: "border-black/[0.08]",
    accentText: "text-amber-600 dark:text-amber-300",
  },
  cyan: {
    name: "Teal",
    primary: "#0d9488",
    secondary: "#14b8a6",
    accent: "#2dd4bf",
    glow: "rgba(45, 212, 191, 0.22)",
    gradient: "linear-gradient(135deg, #14b8a6 0%, #0d9488 100%)",
    btnGradient: "from-teal-500 to-teal-600 hover:from-teal-400 hover:to-teal-500",
    bgDark: "bg-[var(--surface-canvas)]",
    bgLight: "bg-[var(--surface-canvas)]",
    borderDark: "border-white/[0.07]",
    borderLight: "border-black/[0.08]",
    accentText: "text-teal-600 dark:text-teal-300",
  },
  weather: {
    name: "Sky",
    primary: "#0369a1",
    secondary: "#0284c7",
    accent: "#7dd3fc",
    glow: "rgba(125, 211, 252, 0.22)",
    gradient: "linear-gradient(135deg, #38bdf8 0%, #0369a1 100%)",
    btnGradient: "from-sky-500 to-sky-700 hover:from-sky-400 hover:to-sky-600",
    bgDark: "bg-[var(--surface-canvas)]",
    bgLight: "bg-[var(--surface-canvas)]",
    borderDark: "border-white/[0.07]",
    borderLight: "border-black/[0.08]",
    accentText: "text-sky-600 dark:text-sky-200",
  },
  noir: {
    name: "OLED Black",
    primary: "#3f3f46",
    secondary: "#52525b",
    accent: "#e4e4e7",
    glow: "rgba(255, 255, 255, 0.14)",
    gradient: "linear-gradient(135deg, #52525b 0%, #27272a 100%)",
    btnGradient: "from-zinc-700 to-zinc-800 hover:from-zinc-600 hover:to-zinc-700",
    bgDark: "bg-[#000000]",
    bgLight: "bg-[#fafafa]",
    borderDark: "border-white/[0.09]",
    borderLight: "border-black/[0.08]",
    accentText: "text-zinc-900 dark:text-zinc-100",
  },
};

export interface GreetingPresetItem {
  id: string;
  text: string;
  category: "classic" | "amigo" | "creative" | "standby";
}

export const GREETING_PRESETS: GreetingPresetItem[] = [
  { id: "default", text: "What can I help you with?", category: "classic" },
  { id: "assist_today", text: "How can I assist you today?", category: "classic" },
  { id: "amigo_ready", text: "What's on your mind?", category: "amigo" },
  { id: "voice_standby", text: "Standing by for a command", category: "standby" },
  { id: "ask_anything", text: "Ask anything or tap to speak", category: "creative" },
  { id: "accomplish_great", text: "Ready to get started", category: "creative" },
  { id: "listening_cues", text: "Listening for your cue", category: "standby" },
  { id: "get_things_done", text: "Good day! What's next?", category: "amigo" },
  { id: "amigo_listening", text: "How can I help?", category: "amigo" },
  { id: "ready_whenever", text: "Ready whenever you are", category: "creative" },
];

