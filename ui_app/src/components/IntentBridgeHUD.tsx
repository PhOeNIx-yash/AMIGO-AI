import React, { useRef, useEffect, useState, useMemo } from "react";
import { motion, AnimatePresence } from "motion/react";
import { HugeiconsIcon } from "@hugeicons/react";
import {
  AiBrain01Icon,
  AiSparklesIcon,
  SparklesIcon,
  FlashIcon,
  Search01Icon,
  YoutubeIcon,
  SpotifyIcon,
  VolumeHighIcon,
  Sun01Icon,
  Camera01Icon,
  Folder01Icon,
  Mail01Icon,
  Calculator01Icon,
  SlidersHorizontalIcon,
  Rocket01Icon,
  Clock01Icon,
  Timer01Icon,
  CloudIcon,
  CheckmarkCircle02Icon,
  AlertCircleIcon,
  Cancel01Icon,
  ArrowRight01Icon,
} from "@hugeicons/core-free-icons";
import { ColorTheme } from "../types";
import { COLOR_THEMES } from "../data/presets";

export const NON_ACTION_INTENTS = new Set([
  "chat",
  "error",
  "clarification",
  "greeting",
  "chitchat",
  "conversation",
  "none",
  "unknown",
]);

export function isActionIntent(_text: string, intent?: string): boolean {
  if (intent !== undefined && intent !== null && intent.trim() !== "") {
    return !NON_ACTION_INTENTS.has(intent.toLowerCase().trim());
  }
  return false;
}

type ExecutionPhase = "running" | "success" | "warning" | "error" | "offline";

const AUTO_DISMISS_MS = 6500;
const MAX_CHIP_CHARS = 32;

const SENSITIVE_KEY_PATTERN =
  /(?:key|token|auth|secret|pass|cred|bearer|hash|salt|jwt|session|cookie|private)/i;

const INTERNAL_META_KEYS = new Set([
  "label",
  "detail",
  "tool",
  "intent",
  "status",
  "confirmed",
  "card_type",
  "request_id",
  "duration_ms",
  "original_prompt",
  "requires_confirmation",
  "requires_clarification",
  "silent",
  "skip_naturalize",
]);

/** Tokenize snake_case, kebab-case, dot.case, and camelCase identifiers into lowercase terms. */
function tokenizeIdentifier(raw: string): string[] {
  if (!raw) return [];
  return raw
    .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
    .split(/[^a-zA-Z0-9]+/)
    .map((t) => t.trim().toLowerCase())
    .filter(Boolean);
}

/** Format any raw tool/intent identifier into a clean display label. */
function formatIdentifier(raw: string): string {
  const tokens = tokenizeIdentifier(raw);
  if (tokens.length === 0) return "Action";
  return tokens
    .map((tok) => (tok.length <= 2 ? tok.toUpperCase() : tok[0].toUpperCase() + tok.slice(1)))
    .join(" ");
}

/** Shorten URLs, filesystem paths, and long strings into scannable chip text. */
function formatDisplayValue(raw: string, maxLen = MAX_CHIP_CHARS): string {
  let clean = raw.replace(/\s+/g, " ").trim();
  if (!clean) return "";

  if (/^https?:\/\//i.test(clean)) {
    try {
      const parsed = new URL(clean);
      const host = parsed.hostname.replace(/^www\./i, "");
      const pathPart = parsed.pathname && parsed.pathname !== "/" ? parsed.pathname : "";
      clean = `${host}${pathPart}`;
    } catch {
      // Keep raw string if URL parsing fails
    }
  } else if (/^(?:[a-zA-Z]:[\\/]|\/)[^\n]+/.test(clean)) {
    const parts = clean.split(/[\\/]/).filter(Boolean);
    if (parts.length > 0) {
      clean = parts[parts.length - 1];
    }
  }

  return clean.length > maxLen ? `${clean.slice(0, maxLen - 1).trimEnd()}…` : clean;
}

/**
 * Dynamically extracts the highest-signal user-facing parameter snippet from an arbitrary
 * params object without relying on a hardcoded list of tool parameter names.
 */
function extractBestParam(
  params?: Record<string, any>,
  prompt?: string,
  resolvedLabel?: string
): { value: string; extraCount: number } {
  if (!params || typeof params !== "object") {
    return { value: "", extraCount: 0 };
  }

  const labelNorm = (resolvedLabel || "").toLowerCase().trim();
  const promptNorm = (prompt || "").toLowerCase().trim();

  // Prefer backend-provided detail if it adds information beyond the label itself
  if (typeof params.detail === "string" && params.detail.trim()) {
    const formatted = formatDisplayValue(params.detail);
    if (formatted && formatted.toLowerCase() !== labelNorm) {
      return { value: formatted, extraCount: 0 };
    }
  }

  const candidates: Array<{ value: string; score: number }> = [];

  for (const [key, rawVal] of Object.entries(params)) {
    const keyLow = key.toLowerCase();
    if (key.startsWith("_") || INTERNAL_META_KEYS.has(keyLow) || SENSITIVE_KEY_PATTERN.test(keyLow)) {
      continue;
    }

    let strVal = "";
    if (typeof rawVal === "string") {
      strVal = rawVal.trim();
    } else if (typeof rawVal === "number" && Number.isFinite(rawVal)) {
      strVal = String(rawVal);
    }

    if (!strVal) continue;
    // Skip raw serialized JSON blobs or UUID-like IDs
    if ((strVal.startsWith("{") && strVal.endsWith("}")) || /^[0-9a-f-]{24,}$/i.test(strVal)) {
      continue;
    }

    const formatted = formatDisplayValue(strVal);
    if (!formatted || formatted.toLowerCase() === labelNorm) continue;

    // Score by information density: concise, human-readable strings rank highest
    let score = 1.0;
    if (typeof rawVal === "string") score += 0.4;
    if (formatted.length >= 2 && formatted.length <= 28) score += 0.35;
    if (/^https?:\/\//i.test(strVal)) score -= 0.15;
    if (promptNorm && formatted.toLowerCase() === promptNorm) score -= 0.25;

    candidates.push({ value: formatted, score });
  }

  if (candidates.length === 0) {
    return { value: "", extraCount: 0 };
  }

  candidates.sort((a, b) => b.score - a.score);
  return {
    value: candidates[0].value,
    extraCount: Math.max(0, candidates.length - 1),
  };
}

/**
 * Purely visual glyph matcher: scores tokenized intent/param words against imported icon
 * primitives so any new tool gets a fitting glyph with zero per-tool logic.
 */
const ICON_PRIMITIVES: ReadonlyArray<{ icon: any; stems: readonly string[] }> = [
  { icon: Folder01Icon, stems: ["file", "folder", "dir", "doc", "pdf", "path", "explore", "save", "read"] },
  { icon: YoutubeIcon, stems: ["youtube", "yt", "video", "watch", "stream"] },
  { icon: SpotifyIcon, stems: ["spotify", "music", "song", "track", "playlist", "podcast"] },
  { icon: Search01Icon, stems: ["search", "web", "google", "lookup", "browse", "query", "find", "news"] },
  { icon: Camera01Icon, stems: ["screen", "vision", "capture", "screenshot", "camera", "image", "ocr"] },
  { icon: CloudIcon, stems: ["weather", "forecast", "climate", "temp", "rain", "wind"] },
  { icon: VolumeHighIcon, stems: ["volume", "audio", "sound", "mute", "speaker", "mic"] },
  { icon: Sun01Icon, stems: ["bright", "display", "monitor", "theme", "light", "dark"] },
  { icon: Timer01Icon, stems: ["timer", "countdown", "pomodoro"] },
  { icon: Clock01Icon, stems: ["clock", "alarm", "remind", "schedule", "calendar", "time", "stopwatch"] },
  { icon: Mail01Icon, stems: ["mail", "email", "inbox", "message", "send", "contact", "whatsapp"] },
  { icon: Calculator01Icon, stems: ["calc", "math", "compute", "convert", "stock", "price", "quote"] },
  { icon: SlidersHorizontalIcon, stems: ["setting", "config", "pref", "system", "toggle", "wifi", "bluetooth"] },
  { icon: Rocket01Icon, stems: ["open", "launch", "start", "run", "app", "execute", "window"] },
];

function selectSemanticIcon(intent?: string, params?: Record<string, any>) {
  const tokens = new Set<string>([
    ...tokenizeIdentifier(intent || ""),
    ...tokenizeIdentifier(typeof params?.label === "string" ? params.label : ""),
    ...tokenizeIdentifier(typeof params?.card_type === "string" ? params.card_type : ""),
  ]);

  let bestIcon = AiBrain01Icon;
  let bestScore = 0;

  for (const prim of ICON_PRIMITIVES) {
    let score = 0;
    for (const tok of tokens) {
      for (const stem of prim.stems) {
        if (tok === stem) {
          score += 3;
        } else if (tok.startsWith(stem) || stem.startsWith(tok)) {
          if (Math.min(tok.length, stem.length) >= 3) score += 1.5;
        }
      }
    }
    if (score > bestScore) {
      bestScore = score;
      bestIcon = prim.icon;
    }
  }

  return bestScore > 0 ? bestIcon : FlashIcon;
}

/** Generate a deterministic, high-legibility HSL accent from any intent string. */
function deriveProceduralAccent(intent: string, isDark: boolean): { accent: string; glow: string } {
  let hash = 2166136261;
  for (let i = 0; i < intent.length; i++) {
    hash ^= intent.charCodeAt(i);
    hash = Math.imul(hash, 16777619);
  }
  const hue = Math.abs(hash) % 360;
  const sat = isDark ? 82 : 72;
  const light = isDark ? 64 : 46;
  return {
    accent: `hsl(${hue}, ${sat}%, ${light}%)`,
    glow: `hsla(${hue}, ${sat}%, ${light}%, ${isDark ? 0.36 : 0.24})`,
  };
}

function resolveExecutionPhase(
  isCompleted: boolean,
  status?: string,
  statusText?: string
): ExecutionPhase {
  const raw = (status || "").toLowerCase().trim();
  const text = (statusText || "").toLowerCase().trim();

  if (raw === "offline" || text.includes("offline")) return "offline";
  if (raw === "failed" || raw === "error" || raw === "blocked") return "error";
  if (raw === "requires_confirmation" || raw === "requires_clarification" || raw === "stopped") {
    return "warning";
  }
  if (raw === "completed" || raw === "success" || raw === "ok") return "success";

  if (!isCompleted) return "running";
  if (text.includes("error") || text.includes("fail")) return "error";
  return "success";
}

function formatDuration(ms: number): string {
  if (ms < 1000) return `${Math.max(10, Math.round(ms))}ms`;
  return `${(ms / 1000).toFixed(1)}s`;
}

export interface IntentBridgeHUDProps {
  intent?: string;
  params?: Record<string, any>;
  prompt?: string;
  isDark: boolean;
  colorTheme?: ColorTheme;
  statusText?: string;
  isCompleted?: boolean;
  status?: string;
  historyCount?: number;
  onDismiss?: () => void;
}

/**
 * IntentBridgeHUD
 * Data-driven, zero-hardcode agentic execution capsule for Amigo.
 * Automatically adapts its label, parameters, icon, accent palette, and telemetry
 * to any tool registered in the backend.
 */
export const IntentBridgeHUD: React.FC<IntentBridgeHUDProps> = ({
  intent,
  params,
  prompt,
  isDark,
  colorTheme = "violet",
  statusText,
  isCompleted = false,
  status,
  onDismiss,
}) => {
  const theme = COLOR_THEMES[colorTheme] || COLOR_THEMES.violet;
  const phase = resolveExecutionPhase(isCompleted, status, statusText);

  // Derive label & parameter chip dynamically from backend metadata and params
  const resolvedLabel = useMemo(() => {
    if (typeof params?.label === "string" && params.label.trim()) {
      return params.label.trim();
    }
    return formatIdentifier(intent || "action");
  }, [intent, params?.label]);

  const { value: paramSnippet, extraCount } = useMemo(
    () => extractBestParam(params, prompt, resolvedLabel),
    [params, prompt, resolvedLabel]
  );

  const targetIcon = useMemo(() => selectSemanticIcon(intent, params), [intent, params]);

  const procedural = useMemo(
    () => (intent ? deriveProceduralAccent(intent.toLowerCase().trim(), isDark) : null),
    [intent, isDark]
  );

  const phasePalette = useMemo(() => {
    if (phase === "success") {
      return {
        accent: "#10b981",
        glow: "rgba(16, 185, 129, 0.32)",
        ring: "rgba(16, 185, 129, 0.45)",
      };
    }
    if (phase === "error") {
      return {
        accent: "#f43f5e",
        glow: "rgba(244, 63, 94, 0.30)",
        ring: "rgba(244, 63, 94, 0.45)",
      };
    }
    if (phase === "warning") {
      return {
        accent: "#f59e0b",
        glow: "rgba(245, 158, 11, 0.30)",
        ring: "rgba(245, 158, 11, 0.45)",
      };
    }
    if (phase === "offline") {
      return {
        accent: "#94a3b8",
        glow: "rgba(148, 163, 184, 0.22)",
        ring: "rgba(148, 163, 184, 0.35)",
      };
    }
    return {
      accent: procedural?.accent || theme.primary,
      glow: procedural?.glow || theme.glow,
      ring: `${theme.primary}66`,
    };
  }, [phase, procedural, theme.primary, theme.glow]);

  // Live elapsed timer while running, settling to backend duration_ms if present
  const startedAtRef = useRef<number>(performance.now());
  const [elapsedMs, setElapsedMs] = useState<number>(0);

  useEffect(() => {
    startedAtRef.current = performance.now();
    setElapsedMs(0);
  }, [intent, prompt]);

  useEffect(() => {
    if (isCompleted) {
      if (typeof params?.duration_ms === "number" && params.duration_ms > 0) {
        setElapsedMs(params.duration_ms);
      } else {
        setElapsedMs(performance.now() - startedAtRef.current);
      }
      return;
    }
    const id = window.setInterval(() => {
      setElapsedMs(performance.now() - startedAtRef.current);
    }, 100);
    return () => window.clearInterval(id);
  }, [isCompleted, params?.duration_ms]);

  // Hover-pausing auto-dismiss with synchronized hairline countdown
  const [isHovered, setIsHovered] = useState(false);
  const [countdownFraction, setCountdownFraction] = useState(1);
  const remainingMsRef = useRef(AUTO_DISMISS_MS);
  const onDismissRef = useRef(onDismiss);

  useEffect(() => {
    onDismissRef.current = onDismiss;
  }, [onDismiss]);

  useEffect(() => {
    if (!isCompleted) {
      remainingMsRef.current = AUTO_DISMISS_MS;
      setCountdownFraction(1);
      return;
    }
    if (isHovered || !onDismissRef.current) return;

    const resumeTime = performance.now();
    const waitMs = Math.max(50, remainingMsRef.current);
    setCountdownFraction(waitMs / AUTO_DISMISS_MS);

    const timer = window.setTimeout(() => {
      remainingMsRef.current = 0;
      onDismissRef.current?.();
    }, waitMs);

    return () => {
      window.clearTimeout(timer);
      const spent = performance.now() - resumeTime;
      remainingMsRef.current = Math.max(0, remainingMsRef.current - spent);
      setCountdownFraction(remainingMsRef.current / AUTO_DISMISS_MS);
    };
  }, [isCompleted, isHovered]);

  const telemetryLine = useMemo(() => {
    if (statusText && statusText.trim()) return statusText.trim();
    if (phase === "success") return "Completed";
    if (phase === "error") return "Execution failed";
    if (phase === "warning") return "Needs attention";
    if (phase === "offline") return "Offline";
    return "Running…";
  }, [statusText, phase]);

  const conduitColor = phase === "running" ? theme.primary : phasePalette.accent;

  return (
    <motion.div
      layout
      initial={{ opacity: 0, y: 14, scale: 0.94 }}
      animate={{ opacity: 1, y: 0, scale: 1 }}
      exit={{ opacity: 0, y: 8, scale: 0.95 }}
      transition={{ type: "spring", stiffness: 420, damping: 30 }}
      whileHover={{ scale: 1.015 }}
      onMouseEnter={() => setIsHovered(true)}
      onMouseLeave={() => setIsHovered(false)}
      className="relative pointer-events-auto select-none will-change-transform"
    >
      {/* Ambient radial halo */}
      <div
        aria-hidden="true"
        className="absolute -inset-3 rounded-full pointer-events-none transition-all duration-500"
        style={{
          opacity: phase === "running" ? 0.55 : 0.35,
          background: `radial-gradient(ellipse at center, ${phasePalette.glow} 0%, transparent 70%)`,
        }}
      />

      {/* Main Frosted Glass Capsule */}
      <div
        className={`relative overflow-hidden flex items-center gap-2.5 sm:gap-3 px-3 py-2 sm:px-4 sm:py-2.5 rounded-full border backdrop-blur-xl shadow-2xl transition-colors duration-300 ${
          isDark
            ? "bg-[#090b12]/88 border-white/[0.11] text-slate-100 shadow-black/70"
            : "bg-white/92 border-slate-200/90 text-slate-800 shadow-slate-300/50"
        }`}
      >
        {/* Top specular highlight */}
        <div
          aria-hidden="true"
          className="absolute inset-x-7 top-0 h-px pointer-events-none"
          style={{
            background: isDark
              ? "linear-gradient(90deg, transparent, rgba(255,255,255,0.28), transparent)"
              : "linear-gradient(90deg, transparent, rgba(255,255,255,0.9), transparent)",
          }}
        />

        {/* Subtle traveling sheen while running */}
        {phase === "running" && (
          <motion.div
            aria-hidden="true"
            initial={{ x: "-100%" }}
            animate={{ x: "200%" }}
            transition={{ repeat: Infinity, duration: 2.4, ease: "linear" }}
            className="pointer-events-none absolute inset-y-0 w-1/2 opacity-20"
            style={{
              background: `linear-gradient(90deg, transparent, ${theme.primary}55, transparent)`,
            }}
          />
        )}

        {/* 1. Amigo Neural Core Node */}
        <div className="relative flex items-center justify-center shrink-0">
          <motion.div
            animate={
              phase === "running"
                ? { scale: [1, 1.24, 1], opacity: [0.45, 0.85, 0.45] }
                : { scale: 1, opacity: 0.35 }
            }
            transition={{
              repeat: phase === "running" ? Infinity : 0,
              duration: 2,
              ease: "easeInOut",
            }}
            className="absolute -inset-1 rounded-full blur-sm pointer-events-none"
            style={{ background: phase === "running" ? theme.primary : phasePalette.accent }}
          />
          <div
            className="relative w-8 h-8 rounded-full flex items-center justify-center shadow-md ring-1 ring-white/25"
            style={{ background: theme.gradient }}
          >
            <HugeiconsIcon
              icon={phase === "running" ? AiSparklesIcon : SparklesIcon}
              size={15}
              strokeWidth={1.85}
              className="text-white drop-shadow"
            />
          </div>
        </div>

        {/* 2. Optical Energy Conduit */}
        <div
          aria-hidden="true"
          className="relative flex items-center justify-center w-9 sm:w-12 h-5 shrink-0"
        >
          {/* Base rail */}
          <div
            className={`relative w-full h-[2.5px] rounded-full overflow-hidden ${
              isDark ? "bg-white/12" : "bg-slate-900/10"
            }`}
          >
            {phase === "running" ? (
              <motion.div
                initial={{ x: "-100%" }}
                animate={{ x: "180%" }}
                transition={{ repeat: Infinity, duration: 1.15, ease: "easeInOut" }}
                className="h-full w-3/5 rounded-full"
                style={{
                  background: `linear-gradient(90deg, transparent, ${conduitColor}, transparent)`,
                }}
              />
            ) : (
              <motion.div
                initial={{ scaleX: 0 }}
                animate={{ scaleX: 1 }}
                transition={{ duration: 0.35, ease: "easeOut" }}
                className="h-full w-full origin-left rounded-full opacity-55"
                style={{ backgroundColor: conduitColor }}
              />
            )}
          </div>

          {/* Center directional node */}
          <motion.div
            animate={
              phase === "running"
                ? { x: [-2.5, 2.5, -2.5], opacity: [0.65, 1, 0.65] }
                : { x: 0, opacity: 0.7 }
            }
            transition={{
              repeat: phase === "running" ? Infinity : 0,
              duration: 1.15,
              ease: "easeInOut",
            }}
            className={`absolute flex items-center justify-center p-0.5 rounded-full shadow-sm ring-1 ${
              isDark
                ? "bg-[#0d101a] ring-white/10"
                : "bg-white ring-slate-200"
            }`}
          >
            <HugeiconsIcon
              icon={ArrowRight01Icon}
              size={10}
              strokeWidth={2.5}
              style={{ color: conduitColor }}
            />
          </motion.div>
        </div>

        {/* 3. Dynamic Target Module Badge */}
        <div className="relative flex items-center justify-center shrink-0">
          <div
            className={`relative w-8 h-8 rounded-full flex items-center justify-center border transition-all duration-300 ${
              isDark ? "bg-white/[0.04]" : "bg-slate-50"
            }`}
            style={{
              borderColor: phasePalette.ring,
              boxShadow: `0 0 14px ${phasePalette.glow}`,
            }}
          >
            <HugeiconsIcon
              icon={targetIcon}
              size={16}
              strokeWidth={1.8}
              style={{ color: phasePalette.accent }}
            />
          </div>
        </div>

        {/* 4. Dynamic Context & Live Telemetry */}
        <div className="flex flex-col min-w-0 pr-0.5 max-w-[160px] sm:max-w-[260px]">
          {/* Top row: Label + Dynamic Parameter Chip */}
          <div className="flex items-center gap-1.5 min-w-0">
            <span
              className={`text-[11.5px] font-semibold tracking-tight truncate ${
                isDark ? "text-white" : "text-slate-900"
              }`}
            >
              {resolvedLabel}
            </span>

            {paramSnippet && (
              <span
                title={paramSnippet}
                className={`text-[10px] font-medium px-1.5 py-0.5 rounded-full border truncate max-w-[110px] sm:max-w-[140px] hidden sm:inline-block leading-none ${
                  isDark
                    ? "bg-white/[0.06] border-white/[0.1] text-slate-300"
                    : "bg-slate-100 border-slate-200/90 text-slate-600"
                }`}
              >
                {paramSnippet}
                {extraCount > 0 ? ` +${extraCount}` : ""}
              </span>
            )}
          </div>

          {/* Bottom row: Phase Icon + Telemetry + Elapsed Time */}
          <div className="flex items-center gap-1.5 mt-0.5 min-w-0">
            <AnimatePresence mode="wait" initial={false}>
              <motion.span
                key={phase}
                initial={{ scale: 0.7, opacity: 0 }}
                animate={{ scale: 1, opacity: 1 }}
                exit={{ scale: 0.7, opacity: 0 }}
                transition={{ duration: 0.16 }}
                className="flex items-center justify-center shrink-0"
              >
                {phase === "success" ? (
                  <HugeiconsIcon
                    icon={CheckmarkCircle02Icon}
                    size={11}
                    strokeWidth={2.3}
                    className="text-emerald-400"
                  />
                ) : phase === "error" ? (
                  <HugeiconsIcon
                    icon={AlertCircleIcon}
                    size={11}
                    strokeWidth={2.3}
                    className="text-rose-400"
                  />
                ) : phase === "warning" ? (
                  <HugeiconsIcon
                    icon={AlertCircleIcon}
                    size={11}
                    strokeWidth={2.3}
                    className="text-amber-400"
                  />
                ) : phase === "offline" ? (
                  <span className="w-1.5 h-1.5 rounded-full bg-slate-400" />
                ) : (
                  <span className="relative flex h-2 w-2">
                    <span
                      className="animate-ping absolute inline-flex h-full w-full rounded-full opacity-75"
                      style={{ backgroundColor: phasePalette.accent }}
                    />
                    <span
                      className="relative inline-flex rounded-full h-2 w-2"
                      style={{ backgroundColor: phasePalette.accent }}
                    />
                  </span>
                )}
              </motion.span>
            </AnimatePresence>

            <AnimatePresence mode="wait" initial={false}>
              <motion.span
                key={telemetryLine}
                initial={{ opacity: 0, y: 3 }}
                animate={{ opacity: 1, y: 0 }}
                exit={{ opacity: 0, y: -3 }}
                transition={{ duration: 0.16 }}
                className={`text-[10.5px] font-medium truncate ${
                  isDark ? "text-slate-300/85" : "text-slate-600"
                }`}
              >
                {telemetryLine}
              </motion.span>
            </AnimatePresence>

            {elapsedMs > 0 && (
              <span
                className={`text-[9.5px] font-mono tabular-nums shrink-0 ${
                  isDark ? "text-slate-500" : "text-slate-400"
                }`}
              >
                {formatDuration(elapsedMs)}
              </span>
            )}
          </div>
        </div>

        {/* 5. Dismiss Button */}
        {onDismiss && (
          <button
            type="button"
            onClick={onDismiss}
            aria-label="Dismiss action notification"
            className={`p-1 rounded-full transition-colors shrink-0 ${
              isDark
                ? "text-slate-400 hover:text-white hover:bg-white/10"
                : "text-slate-500 hover:text-slate-800 hover:bg-slate-200/80"
            }`}
          >
            <HugeiconsIcon icon={Cancel01Icon} size={13} strokeWidth={2.1} />
          </button>
        )}

        {/* Auto-dismiss progress hairline (pauses smoothly on hover) */}
        {isCompleted && onDismiss && (
          <motion.div
            key={isHovered ? "paused" : "counting"}
            aria-hidden="true"
            initial={{ scaleX: countdownFraction }}
            animate={{ scaleX: isHovered ? countdownFraction : 0 }}
            transition={{
              duration: isHovered ? 0 : Math.max(0.05, remainingMsRef.current / 1000),
              ease: "linear",
            }}
            className="absolute bottom-0 inset-x-4 h-[1.5px] origin-left rounded-full opacity-60 pointer-events-none"
            style={{ backgroundColor: phasePalette.accent }}
          />
        )}
      </div>
    </motion.div>
  );
};

export default IntentBridgeHUD;