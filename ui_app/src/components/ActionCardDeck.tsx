import React, {
  useState,
  useEffect,
  useMemo,
  useRef,
  useCallback,
  useId,
} from "react";
import { motion, AnimatePresence, useReducedMotion } from "motion/react";
import {
  Sun,
  Cloud,
  CloudRain,
  CloudSnow,
  CloudLightning,
  CloudFog,
  Droplets,
  Wind,
  Thermometer,
  TrendingUp,
  TrendingDown,
  ExternalLink,
  Play,
  Pause,
  SkipBack,
  SkipForward,
  Volume2,
  VolumeX,
  Disc3,
  Timer as TimerIcon,
  RotateCcw,
  Bell,
  Check,
  ShieldAlert,
  Sparkles,
  Copy,
  Loader2,
  Link2,
  AlertCircle,
  Plus,
  Flag,
  ChevronDown,
  ChevronUp,
  RefreshCw,
  Eye,
  Gauge,
  Sunrise,
  Sunset,
  CheckCheck,
  ArrowUpRight,
} from "lucide-react";
import { ActionCardItem, ColorTheme } from "../types";
import { COLOR_THEMES } from "../data/presets";
import { runtimeConfig } from "../config/runtimeConfig";
import { sfx } from "../utils/audio";
import { fluidSpring, popSpring } from "../utils/motionConfig";

interface ActionCardDeckProps {
  cards: ActionCardItem[];
  colorTheme?: ColorTheme;
  isDark?: boolean;
  compact?: boolean;
  onExecuteAction?: (card: ActionCardItem) => Promise<void> | void;
}

/* -------------------------------------------------------------------------- */
/*  Shared Pure Utilities (Safe Parsing, Color Mixing, URL Sanitization)      */
/* -------------------------------------------------------------------------- */
function toFiniteNumber(val: unknown): number | null {
  if (val === null || val === undefined || val === "") return null;
  const n = Number(val);
  return Number.isFinite(n) ? n : null;
}

function withAlpha(color: string, alpha: number): string {
  const clamped = Math.max(0, Math.min(1, alpha));
  const trimmed = (color || "#38bdf8").trim();

  if (trimmed.startsWith("#")) {
    let hex = trimmed.slice(1);
    if (hex.length === 3) {
      hex = hex
        .split("")
        .map((c) => c + c)
        .join("");
    }
    if (hex.length >= 6) {
      const r = parseInt(hex.slice(0, 2), 16);
      const g = parseInt(hex.slice(2, 4), 16);
      const b = parseInt(hex.slice(4, 6), 16);
      if ([r, g, b].every(Number.isFinite)) {
        return `rgba(${r}, ${g}, ${b}, ${clamped})`;
      }
    }
  }
  return `color-mix(in srgb, ${trimmed} ${Math.round(clamped * 100)}%, transparent)`;
}

function sanitizeUrl(raw?: unknown): string | null {
  if (typeof raw !== "string" || !raw.trim()) return null;
  try {
    const parsed = new URL(raw.trim());
    if (["http:", "https:", "mailto:"].includes(parsed.protocol)) {
      return parsed.toString();
    }
    return null;
  } catch {
    return null;
  }
}

async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fall through to legacy fallback
  }
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(ta);
    return ok;
  } catch {
    return false;
  }
}

function formatDuration(totalSeconds: number): string {
  const safe = Math.max(0, Math.floor(totalSeconds));
  const hrs = Math.floor(safe / 3600);
  const mins = Math.floor((safe % 3600) / 60);
  const secs = safe % 60;
  if (hrs > 0) {
    return `${String(hrs).padStart(2, "0")}:${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
  }
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

function formatCurrencyValue(value: number, currencyCode?: string): string {
  const digits = Math.abs(value) < 1 && value !== 0 ? 4 : 2;
  const formatted = value.toLocaleString(undefined, {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
  if (!currencyCode) return formatted;
  try {
    return new Intl.NumberFormat(undefined, {
      style: "currency",
      currency: currencyCode,
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    }).format(value);
  } catch {
    return `${formatted} ${currencyCode}`;
  }
}

function usePageVisible(): boolean {
  const [visible, setVisible] = useState<boolean>(
    typeof document !== "undefined" ? !document.hidden : true
  );
  useEffect(() => {
    if (typeof document === "undefined") return;
    const onVisibility = () => setVisible(!document.hidden);
    document.addEventListener("visibilitychange", onVisibility);
    return () => document.removeEventListener("visibilitychange", onVisibility);
  }, []);
  return visible;
}

/* -------------------------------------------------------------------------- */
/*  Per-Card Error Boundary                                                   */
/* -------------------------------------------------------------------------- */
class CardErrorBoundary extends React.Component<
  { children: React.ReactNode; isDark: boolean },
  { hasError: boolean }
> {
  state = { hasError: false };

  static getDerivedStateFromError() {
    return { hasError: true };
  }

  render() {
    if (this.state.hasError) {
      return (
        <div
          className={`flex items-center gap-2.5 rounded-2xl border px-4 py-3 text-xs ${
            this.props.isDark
              ? "border-rose-500/25 bg-rose-950/35 text-rose-200"
              : "border-rose-200 bg-rose-50 text-rose-700"
          }`}
        >
          <AlertCircle className="h-4 w-4 shrink-0" />
          <span>Unable to display this card due to unexpected data.</span>
        </div>
      );
    }
    return this.props.children;
  }
}

/* -------------------------------------------------------------------------- */
/*  Shared Luminous Glassmorphic Card Shell (rAF Spotlight + Border Sheen)    */
/* -------------------------------------------------------------------------- */
interface FluidCardShellProps {
  isDark: boolean;
  compact?: boolean;
  accent: string;
  index?: number;
  backgroundOverride?: string;
  children: React.ReactNode;
}

const FluidCardShell: React.FC<FluidCardShellProps> = React.memo(
  ({ isDark, compact, accent, index = 0, backgroundOverride, children }) => {
    const cardRef = useRef<HTMLDivElement>(null);
    const rectRef = useRef<DOMRect | null>(null);
    const rafRef = useRef<number | null>(null);
    const prefersReducedMotion = useReducedMotion();
    const entranceDelay = prefersReducedMotion ? 0 : Math.min(index * 0.055, 0.22);

    useEffect(() => () => {
      if (rafRef.current !== null) cancelAnimationFrame(rafRef.current);
    }, []);

    const handlePointerMove = useCallback((event: React.PointerEvent<HTMLDivElement>) => {
      if (prefersReducedMotion || event.pointerType === "touch" || !cardRef.current) return;
      const element = cardRef.current;
      const { clientX, clientY } = event;
      if (rafRef.current !== null) return;
      rafRef.current = requestAnimationFrame(() => {
        rafRef.current = null;
        const rect = rectRef.current ?? element.getBoundingClientRect();
        rectRef.current = rect;
        element.style.setProperty("--pointer-x", `${clientX - rect.left}px`);
        element.style.setProperty("--pointer-y", `${clientY - rect.top}px`);
      });
    }, [prefersReducedMotion]);

    return (
      <motion.div
        ref={cardRef}
        onPointerEnter={() => {
          rectRef.current = cardRef.current?.getBoundingClientRect() ?? null;
        }}
        onPointerMove={handlePointerMove}
        onPointerLeave={() => { rectRef.current = null; }}
        layout
        initial={prefersReducedMotion ? { opacity: 0 } : { opacity: 0, y: 22, scale: 0.965, filter: "blur(8px)" }}
        animate={{ opacity: 1, y: 0, scale: 1, filter: "blur(0px)" }}
        exit={prefersReducedMotion ? { opacity: 0 } : { opacity: 0, y: -12, scale: 0.975, filter: "blur(5px)" }}
        whileHover={prefersReducedMotion ? undefined : { y: -3, scale: 1.006 }}
        transition={prefersReducedMotion ? { duration: 0.12 } : {
          ...fluidSpring,
          delay: entranceDelay,
          opacity: { duration: 0.3, delay: entranceDelay },
          filter: { duration: 0.32, delay: entranceDelay },
        }}
        style={{
          background: backgroundOverride ?? (isDark
            ? "linear-gradient(145deg, rgba(25,29,46,.96), rgba(10,12,22,.98) 68%)"
            : "linear-gradient(145deg, rgba(255,255,255,.99), rgba(244,247,252,.97))"),
          boxShadow: isDark
            ? `0 24px 70px -28px rgba(0,0,0,.88), 0 0 0 1px ${withAlpha(accent,.24)}, inset 0 1px 0 rgba(255,255,255,.12)`
            : `0 20px 54px -30px rgba(15,23,42,.32), 0 0 0 1px ${withAlpha(accent,.2)}, inset 0 1px 0 #fff`,
        }}
        className={`group relative isolate overflow-hidden rounded-[1.65rem] border backdrop-blur-2xl ${
          compact ? "p-3.5 sm:p-4" : "p-4 sm:p-5"
        } ${isDark ? "border-white/[.09] text-slate-100" : "border-slate-200/80 text-slate-900"}`}
      >
        {/* Animated ambient lighting, clipped to the card surface. */}
        <motion.div
          aria-hidden="true"
          className="pointer-events-none absolute -right-20 -top-24 h-64 w-64 rounded-full blur-3xl"
          style={{ background: `radial-gradient(circle, ${withAlpha(accent, isDark ? .28 : .18)}, transparent 68%)` }}
          animate={prefersReducedMotion ? { opacity: .65 } : { x: [0, -18, 0], y: [0, 16, 0], scale: [1, 1.16, 1], opacity: [.42, .78, .42] }}
          transition={{ duration: 9, repeat: prefersReducedMotion ? 0 : Infinity, ease: "easeInOut" }}
        />
        <div aria-hidden="true" className="pointer-events-none absolute inset-0 opacity-[.16]"
          style={{ backgroundImage: `linear-gradient(${withAlpha(accent,.13)} 1px, transparent 1px), linear-gradient(90deg, ${withAlpha(accent,.13)} 1px, transparent 1px)`, backgroundSize: "34px 34px", maskImage: "linear-gradient(135deg, black, transparent 72%)" }} />
        {!prefersReducedMotion && (
          <motion.div aria-hidden="true" className="pointer-events-none absolute -inset-[120%] opacity-0 group-hover:opacity-100"
            style={{ background: `conic-gradient(from 0deg, transparent 0 35%, ${withAlpha(accent,.12)} 45%, transparent 55% 100%)` }}
            animate={{ rotate: 360 }} transition={{ duration: 12, repeat: Infinity, ease: "linear" }} />
        )}
        <div aria-hidden="true" className="pointer-events-none absolute inset-x-8 top-0 h-px"
          style={{ background: `linear-gradient(90deg, transparent, ${withAlpha(accent,.95)}, transparent)` }} />
        {!prefersReducedMotion && (
          <div aria-hidden="true" className="pointer-events-none absolute inset-0 opacity-0 transition-opacity duration-300 group-hover:opacity-100"
            style={{ background: `radial-gradient(300px circle at var(--pointer-x,50%) var(--pointer-y,50%), ${withAlpha(accent, isDark ? 0.17 : 0.1)}, transparent 72%)` }} />
        )}
        <div className="relative z-10">{children}</div>
      </motion.div>
    );
  }
);
FluidCardShell.displayName = "FluidCardShell";

/* -------------------------------------------------------------------------- */
/*  1. Weather Card (Living Atmospheric Scene, Gauges & Expandable Details)   */
/* -------------------------------------------------------------------------- */
type WeatherKind =
  | "sunny"
  | "partly-cloudy"
  | "cloudy"
  | "rain"
  | "snow"
  | "thunderstorm"
  | "fog";

interface WeatherPalette {
  kind: WeatherKind;
  accent: string;
  surfaceDark: string;
  surfaceLight: string;
  orbColor: string;
  iconColorDark: string;
  iconColorLight: string;
  Icon: React.ComponentType<{ className?: string }>;
}

const WEATHER_PALETTES: Record<WeatherKind, WeatherPalette> = {
  sunny: {
    kind: "sunny",
    accent: "#f59e0b",
    surfaceDark:
      "linear-gradient(135deg, rgba(245, 158, 11, 0.28) 0%, rgba(234, 88, 12, 0.14) 40%, rgba(15, 23, 42, 0.92) 100%)",
    surfaceLight:
      "linear-gradient(135deg, rgba(254, 243, 199, 0.97) 0%, rgba(255, 237, 213, 0.90) 48%, rgba(255, 255, 255, 0.98) 100%)",
    orbColor: "rgba(251, 191, 36, 0.48)",
    iconColorDark: "#fbbf24",
    iconColorLight: "#d97706",
    Icon: Sun,
  },
  "partly-cloudy": {
    kind: "partly-cloudy",
    accent: "#38bdf8",
    surfaceDark:
      "linear-gradient(135deg, rgba(56, 189, 248, 0.25) 0%, rgba(251, 191, 36, 0.10) 42%, rgba(15, 23, 42, 0.92) 100%)",
    surfaceLight:
      "linear-gradient(135deg, rgba(224, 242, 254, 0.98) 0%, rgba(254, 249, 195, 0.55) 45%, rgba(255, 255, 255, 0.97) 100%)",
    orbColor: "rgba(56, 189, 248, 0.38)",
    iconColorDark: "#38bdf8",
    iconColorLight: "#0284c7",
    Icon: Cloud,
  },
  cloudy: {
    kind: "cloudy",
    accent: "#94a3b8",
    surfaceDark:
      "linear-gradient(135deg, rgba(100, 116, 139, 0.32) 0%, rgba(51, 65, 85, 0.22) 48%, rgba(15, 23, 42, 0.94) 100%)",
    surfaceLight:
      "linear-gradient(135deg, rgba(226, 232, 240, 0.97) 0%, rgba(241, 245, 249, 0.96) 100%)",
    orbColor: "rgba(148, 163, 184, 0.34)",
    iconColorDark: "#cbd5e1",
    iconColorLight: "#475569",
    Icon: Cloud,
  },
  rain: {
    kind: "rain",
    accent: "#38bdf8",
    surfaceDark:
      "linear-gradient(135deg, rgba(14, 165, 233, 0.30) 0%, rgba(30, 64, 175, 0.24) 46%, rgba(15, 23, 42, 0.95) 100%)",
    surfaceLight:
      "linear-gradient(135deg, rgba(224, 242, 254, 0.98) 0%, rgba(219, 234, 254, 0.94) 100%)",
    orbColor: "rgba(14, 165, 233, 0.42)",
    iconColorDark: "#38bdf8",
    iconColorLight: "#0369a1",
    Icon: CloudRain,
  },
  snow: {
    kind: "snow",
    accent: "#7dd3fc",
    surfaceDark:
      "linear-gradient(135deg, rgba(186, 230, 253, 0.26) 0%, rgba(99, 102, 241, 0.16) 48%, rgba(15, 23, 42, 0.94) 100%)",
    surfaceLight:
      "linear-gradient(135deg, rgba(240, 249, 255, 0.99) 0%, rgba(224, 242, 254, 0.95) 100%)",
    orbColor: "rgba(186, 230, 253, 0.42)",
    iconColorDark: "#bae6fd",
    iconColorLight: "#0284c7",
    Icon: CloudSnow,
  },
  thunderstorm: {
    kind: "thunderstorm",
    accent: "#a78bfa",
    surfaceDark:
      "linear-gradient(135deg, rgba(124, 58, 237, 0.34) 0%, rgba(49, 46, 129, 0.26) 48%, rgba(15, 23, 42, 0.96) 100%)",
    surfaceLight:
      "linear-gradient(135deg, rgba(237, 233, 254, 0.97) 0%, rgba(224, 231, 255, 0.94) 100%)",
    orbColor: "rgba(167, 139, 250, 0.44)",
    iconColorDark: "#c4b5fd",
    iconColorLight: "#6d28d9",
    Icon: CloudLightning,
  },
  fog: {
    kind: "fog",
    accent: "#cbd5e1",
    surfaceDark:
      "linear-gradient(135deg, rgba(148, 163, 184, 0.26) 0%, rgba(71, 85, 105, 0.22) 50%, rgba(15, 23, 42, 0.94) 100%)",
    surfaceLight:
      "linear-gradient(135deg, rgba(241, 245, 249, 0.98) 0%, rgba(226, 232, 240, 0.95) 100%)",
    orbColor: "rgba(203, 213, 225, 0.34)",
    iconColorDark: "#cbd5e1",
    iconColorLight: "#475569",
    Icon: CloudFog,
  },
};

function resolveWeatherPalette(iconType: string): WeatherPalette {
  const key = iconType.toLowerCase().trim() as WeatherKind;
  if (WEATHER_PALETTES[key]) return WEATHER_PALETTES[key];
  if (key.includes("thunder") || key.includes("storm")) return WEATHER_PALETTES.thunderstorm;
  if (key.includes("rain") || key.includes("drizzle") || key.includes("shower")) return WEATHER_PALETTES.rain;
  if (key.includes("snow") || key.includes("ice") || key.includes("sleet")) return WEATHER_PALETTES.snow;
  if (key.includes("fog") || key.includes("mist") || key.includes("haze") || key.includes("smoke")) return WEATHER_PALETTES.fog;
  if (key.includes("partly")) return WEATHER_PALETTES["partly-cloudy"];
  if (key.includes("cloud") || key.includes("overcast")) return WEATHER_PALETTES.cloudy;
  return WEATHER_PALETTES.sunny;
}

function deriveWeatherAdvisory(opts: {
  tempC: number | null;
  uv: number | null;
  windKmph: number | null;
  humidity: number | null;
  kind: WeatherKind;
}): { label: string; tone: "warn" | "info" | "calm" } | null {
  const { tempC, uv, windKmph, humidity, kind } = opts;
  if (kind === "thunderstorm") return { label: "Storm caution", tone: "warn" };
  if (uv !== null && uv >= 8) return { label: `Very high UV (${uv})`, tone: "warn" };
  if (tempC !== null && tempC >= 38) return { label: "Extreme heat", tone: "warn" };
  if (tempC !== null && tempC <= 0) return { label: "Freezing", tone: "warn" };
  if (windKmph !== null && windKmph >= 40) return { label: "Breezy gusts", tone: "info" };
  if (kind === "rain") return { label: "Carry umbrella", tone: "info" };
  if (uv !== null && uv >= 6) return { label: `High UV (${uv})`, tone: "info" };
  if (humidity !== null && humidity >= 82 && tempC !== null && tempC >= 26) {
    return { label: "Humid air", tone: "info" };
  }
  if (
    tempC !== null &&
    tempC >= 18 &&
    tempC <= 27 &&
    (kind === "sunny" || kind === "partly-cloudy")
  ) {
    return { label: "Pleasant outside", tone: "calm" };
  }
  return null;
}

const RAIN_DROPS = [12, 26, 42, 58, 74, 88];
const SNOW_FLAKES = [14, 30, 48, 66, 82];

const WeatherAtmosphere: React.FC<{
  palette: WeatherPalette;
  animateEnabled: boolean;
}> = React.memo(({ palette, animateEnabled }) => {
  const { kind, orbColor } = palette;
  return (
    <div className="pointer-events-none absolute inset-0 overflow-hidden rounded-2xl">
      {/* Primary atmospheric orb */}
      <motion.div
        className="absolute -right-10 -top-12 h-44 w-44 rounded-full blur-2xl"
        animate={
          animateEnabled
            ? { scale: [1, 1.14, 1], opacity: [0.55, 0.85, 0.55] }
            : { scale: 1, opacity: 0.65 }
        }
        transition={{ duration: 5.5, repeat: animateEnabled ? Infinity : 0, ease: "easeInOut" }}
        style={{ background: `radial-gradient(circle, ${orbColor}, transparent 70%)` }}
      />

      {/* Sunny soft halo ring */}
      {animateEnabled && kind === "sunny" && (
        <motion.div
          className="absolute -right-6 -top-8 h-32 w-32 rounded-full border border-amber-300/20"
          animate={{ scale: [0.95, 1.18, 0.95], opacity: [0.25, 0.55, 0.25] }}
          transition={{ duration: 6.5, repeat: Infinity, ease: "easeInOut" }}
        />
      )}

      {/* Slanted rain streaks */}
      {animateEnabled &&
        (kind === "rain" || kind === "thunderstorm") &&
        RAIN_DROPS.map((leftPct, i) => (
          <motion.span
            key={`drop-${i}`}
            className="absolute top-0 w-[1.5px] rounded-full bg-gradient-to-b from-transparent via-sky-300/60 to-sky-100/85"
            style={{
              left: `${leftPct}%`,
              height: 18 + (i % 3) * 6,
              rotate: "10deg",
            }}
            initial={{ y: -24, opacity: 0 }}
            animate={{ y: 210, x: -16, opacity: [0, 0.75, 0] }}
            transition={{
              duration: 0.9 + (i % 3) * 0.2,
              repeat: Infinity,
              delay: i * 0.19,
              ease: "linear",
            }}
          />
        ))}

      {/* Subtle lightning glint */}
      {animateEnabled && kind === "thunderstorm" && (
        <motion.div
          className="absolute inset-0 bg-violet-200/18"
          animate={{ opacity: [0, 0, 0.28, 0, 0.16, 0, 0] }}
          transition={{
            duration: 6,
            repeat: Infinity,
            times: [0, 0.72, 0.74, 0.76, 0.79, 0.82, 1],
          }}
        />
      )}

      {/* Drifting snow */}
      {animateEnabled &&
        kind === "snow" &&
        SNOW_FLAKES.map((leftPct, i) => (
          <motion.span
            key={`flake-${i}`}
            className="absolute top-0 rounded-full bg-cyan-50/85 shadow-[0_0_8px_rgba(165,243,252,0.8)]"
            style={{
              left: `${leftPct}%`,
              width: i % 2 === 0 ? 6 : 4,
              height: i % 2 === 0 ? 6 : 4,
            }}
            initial={{ y: -12, x: 0, opacity: 0 }}
            animate={{
              y: 200,
              x: [0, i % 2 === 0 ? 12 : -12, 0],
              opacity: [0, 0.9, 0],
            }}
            transition={{
              duration: 3.4 + (i % 3) * 0.7,
              repeat: Infinity,
              delay: i * 0.48,
              ease: "easeInOut",
            }}
          />
        ))}

      {/* Drifting mist band */}
      {animateEnabled &&
        (kind === "fog" || kind === "cloudy" || kind === "partly-cloudy") && (
          <motion.div
            className="absolute inset-x-0 bottom-0 h-20 opacity-25 blur-xl"
            animate={{ x: ["-8%", "8%", "-8%"] }}
            transition={{ duration: 10, repeat: Infinity, ease: "easeInOut" }}
            style={{
              background:
                "linear-gradient(90deg, transparent, rgba(226,232,240,0.48), transparent)",
            }}
          />
        )}
    </div>
  );
});
WeatherAtmosphere.displayName = "WeatherAtmosphere";

const WeatherCard: React.FC<{
  card: ActionCardItem;
  isDark: boolean;
  compact?: boolean;
  index: number;
}> = React.memo(({ card, isDark, compact, index }) => {
  const unitGroupId = useId();
  const [unit, setUnit] = useState<"C" | "F">("C");
  const [showDetails, setShowDetails] = useState(false);
  const prefersReducedMotion = useReducedMotion();
  const pageVisible = usePageVisible();
  const animateAmbient = !prefersReducedMotion && pageVisible;

  const p = card.payload || {};
  const rawTempC = toFiniteNumber(p.temp_c ?? p.temperature);
  const rawTempF = toFiniteNumber(p.temp_f);
  const resolvedTempC =
    rawTempC ?? (rawTempF !== null ? ((rawTempF - 32) * 5) / 9 : null);
  const resolvedFeelsC = toFiniteNumber(p.feels_like_c) ?? resolvedTempC;
  const minCNum = toFiniteNumber(p.min_c);
  const maxCNum = toFiniteNumber(p.max_c);
  const hasRange = minCNum !== null && maxCNum !== null && maxCNum >= minCNum;

  const formatTemp = useCallback(
    (cVal: number | null): string => {
      if (cVal === null) return "--";
      return unit === "C"
        ? String(Math.round(cVal))
        : String(Math.round((cVal * 9) / 5 + 32));
    },
    [unit]
  );

  const tempDisplay =
    unit === "F" && rawTempF !== null
      ? String(Math.round(rawTempF))
      : formatTemp(resolvedTempC);
  const feelsDisplay = formatTemp(resolvedFeelsC);
  const condition = String(p.condition || card.subtitle || "Clear");
  const city = String(p.city || card.title || "Local Weather");
  const humidity = toFiniteNumber(p.humidity);
  const windKmph = toFiniteNumber(p.wind_kmph ?? p.wind_speed);
  const uv = toFiniteNumber(p.uv_index);
  const iconType = String(p.icon_type || condition).toLowerCase();

  const extraTelemetry = useMemo(() => {
    const items: Array<{ label: string; value: string; Icon: React.ComponentType<{ className?: string }> }> = [];
    if (p.visibility_km != null || p.visibility != null) {
      items.push({
        label: "Visibility",
        value: `${p.visibility_km ?? p.visibility} km`,
        Icon: Eye,
      });
    }
    if (p.pressure_mb != null || p.pressure != null) {
      items.push({
        label: "Pressure",
        value: `${p.pressure_mb ?? p.pressure} hPa`,
        Icon: Gauge,
      });
    }
    if (p.sunrise) {
      items.push({ label: "Sunrise", value: String(p.sunrise), Icon: Sunrise });
    }
    if (p.sunset) {
      items.push({ label: "Sunset", value: String(p.sunset), Icon: Sunset });
    }
    return items;
  }, [p.visibility_km, p.visibility, p.pressure_mb, p.pressure, p.sunrise, p.sunset]);

  const palette = useMemo(() => resolveWeatherPalette(iconType), [iconType]);
  const WeatherIcon = palette.Icon;

  const advisory = useMemo(
    () =>
      deriveWeatherAdvisory({
        tempC: resolvedTempC,
        uv,
        windKmph,
        humidity,
        kind: palette.kind,
      }),
    [resolvedTempC, uv, windKmph, humidity, palette.kind]
  );

  const rangeProgress = useMemo(() => {
    if (!hasRange || resolvedTempC === null || minCNum === null || maxCNum === null)
      return null;
    if (maxCNum === minCNum) return 50;
    return Math.max(
      5,
      Math.min(95, ((resolvedTempC - minCNum) / (maxCNum - minCNum)) * 100)
    );
  }, [hasRange, resolvedTempC, minCNum, maxCNum]);

  const windDisplay =
    windKmph === null
      ? "--"
      : unit === "C"
        ? `${Math.round(windKmph)} km/h`
        : `${Math.round(windKmph * 0.621371)} mph`;

  const humidityRatio = humidity !== null ? Math.max(0, Math.min(1, humidity / 100)) : 0;
  const windRatio = windKmph !== null ? Math.max(0.08, Math.min(1, windKmph / 60)) : 0;

  return (
    <FluidCardShell
      isDark={isDark}
      compact={compact}
      accent={palette.accent}
      index={index}
      backgroundOverride={isDark ? palette.surfaceDark : palette.surfaceLight}
    >
      <div className="-m-3.5 sm:-m-5 p-3.5 sm:p-5 relative">
        <WeatherAtmosphere palette={palette} animateEnabled={animateAmbient} />

        {/* Header Row */}
        <div className="relative z-10 flex items-start justify-between gap-4">
          <div className="flex items-center gap-3.5 min-w-0 flex-1">
            {/* Tactile Glowing Weather Icon Tile */}
            <motion.div
              animate={
                !animateAmbient
                  ? undefined
                  : palette.kind === "sunny"
                    ? { rotate: [0, 10, -10, 0], scale: [1, 1.06, 1] }
                    : { y: [0, -3.5, 0] }
              }
              transition={{
                duration: 4.5,
                repeat: animateAmbient ? Infinity : 0,
                ease: "easeInOut",
              }}
              className={`relative flex h-13 w-13 shrink-0 items-center justify-center rounded-2xl border shadow-lg ${
                isDark
                  ? "border-white/20 bg-white/[0.09]"
                  : "border-white bg-white/90"
              }`}
            >
              <div
                className="pointer-events-none absolute inset-0 rounded-2xl opacity-55 blur-md"
                style={{ backgroundColor: palette.orbColor }}
              />
              <span
                className="relative"
                style={{ color: isDark ? palette.iconColorDark : palette.iconColorLight }}
              >
                <WeatherIcon className="h-6 w-6" />
              </span>
            </motion.div>

            <div className="min-w-0">
              <div className="flex items-center gap-1.5 flex-wrap">
                <h4 className="text-lg font-semibold tracking-tight truncate">
                  {city}
                </h4>
                {advisory && (
                  <span
                    className={`rounded-full px-2 py-0.5 text-[10px] font-semibold border ${
                      advisory.tone === "warn"
                        ? isDark
                          ? "bg-amber-500/20 border-amber-400/35 text-amber-200"
                          : "bg-amber-50 border-amber-200 text-amber-800"
                        : advisory.tone === "calm"
                          ? isDark
                            ? "bg-emerald-500/18 border-emerald-400/30 text-emerald-200"
                            : "bg-emerald-50 border-emerald-200 text-emerald-800"
                          : isDark
                            ? "bg-sky-500/18 border-sky-400/30 text-sky-200"
                            : "bg-sky-50 border-sky-200 text-sky-800"
                    }`}
                  >
                    {advisory.label}
                  </span>
                )}
              </div>
              <div className="flex items-center gap-2 mt-0.5 flex-wrap">
                <span
                  className={`text-xs font-medium ${
                    isDark ? "text-slate-200/90" : "text-slate-700"
                  }`}
                >
                  {condition}
                </span>
                {hasRange && (
                  <span
                    className={`text-xs tabular-nums ${
                      isDark ? "text-slate-300/75" : "text-slate-500"
                    }`}
                  >
                    · H {formatTemp(maxCNum)}° L {formatTemp(minCNum)}°
                  </span>
                )}
              </div>
            </div>
          </div>

          {/* Right: Big Temp + Sliding °C/°F Segmented Pill */}
          <div className="shrink-0 flex flex-col items-end gap-1.5">
            <AnimatePresence mode="wait">
              <motion.div
                key={`${tempDisplay}-${unit}`}
                initial={prefersReducedMotion ? false : { opacity: 0, y: -6, scale: 0.94 }}
                animate={{ opacity: 1, y: 0, scale: 1 }}
                exit={prefersReducedMotion ? undefined : { opacity: 0, y: 6, scale: 0.94 }}
                transition={{ duration: 0.16 }}
                className="flex items-baseline justify-end whitespace-nowrap tabular-nums"
              >
                <span className="text-3xl sm:text-4xl font-semibold tracking-tight leading-none">
                  {tempDisplay}°
                </span>
                <span className="text-sm sm:text-base font-medium opacity-70 ml-0.5">
                  {unit}
                </span>
              </motion.div>
            </AnimatePresence>

            <div
              role="radiogroup"
              aria-label="Temperature unit"
              className={`relative inline-flex items-center rounded-full p-0.5 border text-[10px] font-semibold ${
                isDark
                  ? "bg-black/30 border-white/12"
                  : "bg-white/80 border-slate-200/90"
              }`}
            >
              {(["C", "F"] as const).map((u) => {
                const active = unit === u;
                return (
                  <button
                    key={u}
                    type="button"
                    role="radio"
                    aria-checked={active}
                    onClick={() => {
                      if (unit === u) return;
                      sfx.playClick?.();
                      setUnit(u);
                    }}
                    className={`relative z-10 px-2 py-0.5 rounded-full transition-colors cursor-pointer ${
                      active
                        ? isDark
                          ? "text-slate-950"
                          : "text-white"
                        : isDark
                          ? "text-slate-300 hover:text-white"
                          : "text-slate-500 hover:text-slate-900"
                    }`}
                  >
                    {active && (
                      <motion.span
                        layoutId={`weather-unit-${unitGroupId}`}
                        transition={
                          prefersReducedMotion
                            ? { duration: 0.1 }
                            : { type: "spring", stiffness: 520, damping: 32 }
                        }
                        className={`absolute inset-0 rounded-full -z-10 ${
                          isDark ? "bg-white" : "bg-slate-900"
                        }`}
                      />
                    )}
                    °{u}
                  </button>
                );
              })}
            </div>
          </div>
        </div>

        {/* Thermal Day-Range Bar */}
        {rangeProgress !== null && (
          <div className="relative z-10 mt-3.5 flex items-center gap-2.5 text-[11px] tabular-nums">
            <span className={isDark ? "text-slate-300/80" : "text-slate-500"}>
              {formatTemp(minCNum)}°
            </span>
            <div
              className={`relative h-2 flex-1 rounded-full overflow-visible ${
                isDark ? "bg-black/30" : "bg-slate-900/10"
              }`}
            >
              <div
                className="h-full w-full rounded-full opacity-90"
                style={{
                  background:
                    "linear-gradient(90deg, #38bdf8 0%, #34d399 42%, #fbbf24 72%, #fb7185 100%)",
                }}
              />
              <motion.span
                initial={false}
                animate={{ left: `${rangeProgress}%` }}
                transition={{ duration: 0.4, ease: "easeOut" }}
                className="absolute top-1/2 -translate-x-1/2 -translate-y-1/2 h-3.5 w-3.5 rounded-full bg-white ring-2 ring-slate-950/35 shadow-[0_0_10px_rgba(255,255,255,0.75)]"
                aria-hidden="true"
              />
            </div>
            <span className={isDark ? "text-slate-100 font-semibold" : "text-slate-800 font-semibold"}>
              {formatTemp(maxCNum)}°
            </span>
          </div>
        )}

        {/* Glass Metric Tiles */}
        <div className="relative z-10 mt-3.5 grid grid-cols-3 gap-2">
          <div
            className={`rounded-xl px-2.5 py-2 border ${
              isDark
                ? "bg-white/[0.055] border-white/[0.08]"
                : "bg-white/75 border-slate-200/75"
            }`}
          >
            <div
              className={`flex items-center gap-1 text-[10.5px] ${
                isDark ? "text-slate-300/80" : "text-slate-500"
              }`}
            >
              <Thermometer className="h-3 w-3 shrink-0" style={{ color: palette.accent }} />
              <span className="truncate">Feels like</span>
            </div>
            <div className="mt-1 text-sm font-semibold tabular-nums">
              {feelsDisplay}°{unit}
            </div>
          </div>

          <div
            className={`rounded-xl px-2.5 py-2 border ${
              isDark
                ? "bg-white/[0.055] border-white/[0.08]"
                : "bg-white/75 border-slate-200/75"
            }`}
          >
            <div
              className={`flex items-center gap-1 text-[10.5px] ${
                isDark ? "text-slate-300/80" : "text-slate-500"
              }`}
            >
              <Droplets className="h-3 w-3 shrink-0 text-sky-400" />
              <span className="truncate">Humidity</span>
            </div>
            <div className="mt-1 text-sm font-semibold tabular-nums">
              {humidity !== null ? `${Math.round(humidity)}%` : "--"}
            </div>
            {humidity !== null && (
              <div
                className={`mt-1.5 h-1 w-full rounded-full overflow-hidden ${
                  isDark ? "bg-white/10" : "bg-slate-200"
                }`}
              >
                <div
                  className="h-full w-full origin-left rounded-full bg-sky-400 transition-transform duration-300"
                  style={{ transform: `scaleX(${humidityRatio})` }}
                />
              </div>
            )}
          </div>

          <div
            className={`rounded-xl px-2.5 py-2 border ${
              isDark
                ? "bg-white/[0.055] border-white/[0.08]"
                : "bg-white/75 border-slate-200/75"
            }`}
          >
            <div
              className={`flex items-center gap-1 text-[10.5px] ${
                isDark ? "text-slate-300/80" : "text-slate-500"
              }`}
            >
              <Wind className="h-3 w-3 shrink-0 text-teal-400" />
              <span className="truncate">Wind{uv !== null && uv > 0 ? " · UV" : ""}</span>
            </div>
            <div className="mt-1 text-sm font-semibold tabular-nums truncate">
              {windDisplay}
              {uv !== null && uv > 0 ? ` · ${uv}` : ""}
            </div>
            {windKmph !== null && (
              <div
                className={`mt-1.5 h-1 w-full rounded-full overflow-hidden ${
                  isDark ? "bg-white/10" : "bg-slate-200"
                }`}
              >
                <div
                  className="h-full w-full origin-left rounded-full bg-teal-400 transition-transform duration-300"
                  style={{ transform: `scaleX(${windRatio})` }}
                />
              </div>
            )}
          </div>
        </div>

        {/* Optional Expandable Telemetry Drawer */}
        {extraTelemetry.length > 0 && (
          <div className="relative z-10 mt-2.5">
            <button
              type="button"
              onClick={() => {
                sfx.playClick?.();
                setShowDetails((v) => !v);
              }}
              className={`inline-flex items-center gap-1 text-[11px] font-medium cursor-pointer transition-colors ${
                isDark
                  ? "text-slate-300/75 hover:text-white"
                  : "text-slate-600 hover:text-slate-900"
              }`}
            >
              <span>{showDetails ? "Hide details" : "More details"}</span>
              {showDetails ? (
                <ChevronUp className="h-3 w-3" />
              ) : (
                <ChevronDown className="h-3 w-3" />
              )}
            </button>

            <AnimatePresence initial={false}>
              {showDetails && (
                <motion.div
                  initial={{ height: 0, opacity: 0 }}
                  animate={{ height: "auto", opacity: 1 }}
                  exit={{ height: 0, opacity: 0 }}
                  transition={{ duration: 0.2, ease: "easeOut" }}
                  className="overflow-hidden"
                >
                  <div className="pt-2 grid grid-cols-2 sm:grid-cols-4 gap-2">
                    {extraTelemetry.map(({ label, value, Icon }) => (
                      <div
                        key={label}
                        className={`rounded-lg px-2.5 py-1.5 border text-[11px] ${
                          isDark
                            ? "bg-black/20 border-white/[0.07]"
                            : "bg-white/70 border-slate-200/70"
                        }`}
                      >
                        <div className="flex items-center gap-1 opacity-70 text-[10px]">
                          <Icon className="h-3 w-3" />
                          <span>{label}</span>
                        </div>
                        <div className="font-semibold tabular-nums mt-0.5">{value}</div>
                      </div>
                    ))}
                  </div>
                </motion.div>
              )}
            </AnimatePresence>
          </div>
        )}
      </div>
    </FluidCardShell>
  );
});
WeatherCard.displayName = "WeatherCard";

/* -------------------------------------------------------------------------- */
/*  2. Stock Quote Card (Sliding Pills, Floating Scrub HUD, Range Bars)       */
/* -------------------------------------------------------------------------- */
const STOCK_RANGES = [
  { key: "1d", label: "1D" },
  { key: "5d", label: "5D" },
  { key: "1mo", label: "1M" },
  { key: "6mo", label: "6M" },
  { key: "1y", label: "1Y" },
] as const;

function formatCompactVolume(vol: unknown): string {
  const n = toFiniteNumber(vol);
  if (n === null || n <= 0) return "--";
  if (n >= 1e9) return `${(n / 1e9).toFixed(2)}B`;
  if (n >= 1e6) return `${(n / 1e6).toFixed(2)}M`;
  if (n >= 1e3) return `${(n / 1e3).toFixed(1)}K`;
  return String(Math.round(n));
}

function buildSmoothSvgPath(coords: Array<{ x: number; y: number }>): string {
  if (coords.length === 0) return "";
  if (coords.length === 1)
    return `M ${coords[0].x.toFixed(1)},${coords[0].y.toFixed(1)}`;
  if (coords.length === 2) {
    return `M ${coords[0].x.toFixed(1)},${coords[0].y.toFixed(1)} L ${coords[1].x.toFixed(1)},${coords[1].y.toFixed(1)}`;
  }

  let d = `M ${coords[0].x.toFixed(1)},${coords[0].y.toFixed(1)}`;
  for (let i = 1; i < coords.length - 1; i++) {
    const midX = (coords[i].x + coords[i + 1].x) / 2;
    const midY = (coords[i].y + coords[i + 1].y) / 2;
    d += ` Q ${coords[i].x.toFixed(1)},${coords[i].y.toFixed(1)} ${midX.toFixed(1)},${midY.toFixed(1)}`;
  }
  const last = coords[coords.length - 1];
  d += ` L ${last.x.toFixed(1)},${last.y.toFixed(1)}`;
  return d;
}

const StockCard: React.FC<{
  card: ActionCardItem;
  isDark: boolean;
  compact?: boolean;
  accent: string;
  index: number;
}> = React.memo(({ card, isDark, compact, index }) => {
  const gradId = useId();
  const rangeGroupId = useId();
  const prefersReducedMotion = useReducedMotion();
  const pageVisible = usePageVisible();

  const [quote, setQuote] = useState<Record<string, any>>(card.payload || {});
  const [activeRange, setActiveRange] = useState<string>("1d");
  const [loadingRange, setLoadingRange] = useState<boolean>(false);
  const [rangeError, setRangeError] = useState<string | null>(null);
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);

  const svgWrapRef = useRef<HTMLDivElement>(null);
  const scrubRectRef = useRef<DOMRect | null>(null);
  const scrubRafRef = useRef<number | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const rangeCacheRef = useRef<Map<string, Record<string, any>>>(new Map());

  useEffect(() => {
    abortRef.current?.abort();
    const initialPayload = card.payload || {};
    rangeCacheRef.current = new Map([["1d", initialPayload]]);
    setQuote(initialPayload);
    setActiveRange("1d");
    setHoverIdx(null);
    setRangeError(null);
    setLoadingRange(false);
  }, [card.id, card.payload]);

  useEffect(() => {
    return () => {
      abortRef.current?.abort();
      if (scrubRafRef.current !== null) cancelAnimationFrame(scrubRafRef.current);
    };
  }, []);

  const symbol = String(quote.symbol || card.subtitle || "STOCK");
  const name = String(quote.name || card.title || symbol);
  const livePrice = toFiniteNumber(quote.price) ?? 0;
  const prevClose = toFiniteNumber(quote.previous_close);
  const currency = String(quote.currency || "USD");

  const history: number[] = useMemo(
    () =>
      Array.isArray(quote.history)
        ? quote.history
            .map((v: unknown) => toFiniteNumber(v))
            .filter((n: number | null): n is number => n !== null)
        : [],
    [quote.history]
  );

  const timestamps: string[] = useMemo(
    () => (Array.isArray(quote.timestamps) ? quote.timestamps.map(String) : []),
    [quote.timestamps]
  );

  const handleRangeChange = useCallback(
    async (rangeKey: string, forceRefresh = false) => {
      if (!forceRefresh && rangeKey === activeRange && !rangeError) return;
      sfx.playClick?.();
      setHoverIdx(null);
      setRangeError(null);

      const cached = !forceRefresh ? rangeCacheRef.current.get(rangeKey) : undefined;
      if (cached) {
        abortRef.current?.abort();
        setActiveRange(rangeKey);
        setQuote(cached);
        setLoadingRange(false);
        return;
      }

      const previousRange = activeRange;
      abortRef.current?.abort();
      const controller = new AbortController();
      abortRef.current = controller;

      setActiveRange(rangeKey);
      setLoadingRange(true);

      try {
        const res = await fetch(
          `${runtimeConfig.apiBaseUrl}/api/stock?symbol=${encodeURIComponent(symbol)}&range=${encodeURIComponent(rangeKey)}`,
          { signal: controller.signal }
        );
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        if (!data || data.error) throw new Error(data?.error || "Invalid quote");
        if (controller.signal.aborted) return;

        setQuote((prev) => {
          const merged = { ...prev, ...data };
          rangeCacheRef.current.set(rangeKey, merged);
          return merged;
        });
      } catch (err: any) {
        if (err?.name === "AbortError") return;
        setActiveRange(previousRange);
        setRangeError(`Couldn't load ${rangeKey.toUpperCase()}`);
      } finally {
        if (abortRef.current === controller) {
          setLoadingRange(false);
        }
      }
    },
    [activeRange, rangeError, symbol]
  );

  const isScrubbing =
    hoverIdx !== null && hoverIdx >= 0 && hoverIdx < history.length;
  const displayPrice = isScrubbing ? history[hoverIdx] : livePrice;
  const baseRef =
    activeRange === "1d" && prevClose !== null && prevClose > 0
      ? prevClose
      : history.length > 0 && history[0] > 0
        ? history[0]
        : null;

  const rawChange = toFiniteNumber(quote.change);
  const rawChangePct = toFiniteNumber(quote.change_pct);

  const displayChange =
    isScrubbing && baseRef !== null
      ? displayPrice - baseRef
      : activeRange !== "1d" && baseRef !== null && history.length > 1
        ? history[history.length - 1] - baseRef
        : rawChange ?? (baseRef !== null ? livePrice - baseRef : 0);

  const displayChangePct =
    isScrubbing && baseRef !== null
      ? ((displayPrice - baseRef) / baseRef) * 100
      : activeRange !== "1d" && baseRef !== null && history.length > 1
        ? ((history[history.length - 1] - baseRef) / baseRef) * 100
        : rawChangePct ?? (baseRef !== null ? ((livePrice - baseRef) / baseRef) * 100 : 0);

  const isUp = displayChange >= 0;
  const strokeColor = isUp ? "#34d399" : "#fb7185";

  const sparkline = useMemo(() => {
    if (history.length < 2) return null;
    const vals =
      prevClose !== null && activeRange === "1d" ? [...history, prevClose] : history;
    const min = Math.min(...vals);
    const max = Math.max(...vals);
    const span = max - min || 1;
    const w = 300;
    const h = 76;
    const padY = 8;

    const coords = history.map((v, i) => ({
      x: (i / (history.length - 1)) * w,
      y: h - padY - ((v - min) / span) * (h - padY * 2),
    }));

    const linePath = buildSmoothSvgPath(coords);
    const areaPath = `${linePath} L ${w},${h} L 0,${h} Z`;
    const last = coords[coords.length - 1];
    const prevY =
      prevClose !== null && activeRange === "1d"
        ? h - padY - ((prevClose - min) / span) * (h - padY * 2)
        : null;

    return { linePath, areaPath, w, h, coords, last, prevY, min, max };
  }, [history, prevClose, activeRange]);

  const scheduleScrub = useCallback(
    (clientX: number) => {
      if (!svgWrapRef.current || history.length < 2) return;
      if (scrubRafRef.current !== null) return;
      scrubRafRef.current = requestAnimationFrame(() => {
        scrubRafRef.current = null;
        const rect = scrubRectRef.current ?? svgWrapRef.current?.getBoundingClientRect();
        if (!rect) return;
        scrubRectRef.current = rect;
        const ratio = Math.min(1, Math.max(0, (clientX - rect.left) / (rect.width || 1)));
        const idx = Math.round(ratio * (history.length - 1));
        setHoverIdx((prev) => (prev === idx ? prev : idx));
      });
    },
    [history.length]
  );

  const activePoint =
    isScrubbing && sparkline ? sparkline.coords[hoverIdx] : sparkline?.last;
  const scrubPctX =
    isScrubbing && sparkline && activePoint
      ? Math.max(12, Math.min(88, (activePoint.x / sparkline.w) * 100))
      : null;

  const hoverLabel =
    isScrubbing && timestamps[hoverIdx]
      ? timestamps[hoverIdx]
      : quote.as_of
        ? `As of ${quote.as_of}`
        : "";
  const quoteUrl = sanitizeUrl(card.url || quote.url);
  const dayLow = toFiniteNumber(quote.day_low);
  const dayHigh = toFiniteNumber(quote.day_high);
  const low52 = toFiniteNumber(quote.fifty_two_week_low);
  const high52 = toFiniteNumber(quote.fifty_two_week_high);
  const volume = toFiniteNumber(quote.volume);

  const dayPos =
    dayLow !== null && dayHigh !== null && dayHigh > dayLow
      ? Math.max(4, Math.min(96, ((livePrice - dayLow) / (dayHigh - dayLow)) * 100))
      : null;

  return (
    <FluidCardShell isDark={isDark} compact={compact} accent={strokeColor} index={index}>
      {/* Top Header */}
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <span
              className="rounded-lg px-2 py-0.5 text-[11px] font-bold tracking-wider border"
              style={{
                backgroundColor: withAlpha(strokeColor, isDark ? 0.16 : 0.12),
                borderColor: withAlpha(strokeColor, 0.35),
                color: isDark ? "#fff" : "#0f172a",
              }}
            >
              {symbol}
            </span>
            {quote.exchange && (
              <span
                className={`text-[10.5px] font-medium truncate ${
                  isDark ? "text-slate-400" : "text-slate-500"
                }`}
              >
                {quote.exchange}
              </span>
            )}
          </div>
          <h4 className="mt-1.5 text-sm font-semibold truncate max-w-[220px]">
            {name}
          </h4>
        </div>

        <div className="text-right shrink-0">
          <div className="text-xl sm:text-2xl font-semibold tabular-nums leading-tight tracking-tight">
            {formatCurrencyValue(displayPrice, currency)}
          </div>
          <motion.div
            key={`${isUp}-${activeRange}`}
            initial={prefersReducedMotion ? false : { opacity: 0, scale: 0.92 }}
            animate={{ opacity: 1, scale: 1 }}
            transition={popSpring}
            className={`mt-1 inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 text-[11px] font-semibold tabular-nums border ${
              isUp
                ? isDark
                  ? "bg-emerald-500/15 border-emerald-400/25 text-emerald-300"
                  : "bg-emerald-50 border-emerald-200 text-emerald-700"
                : isDark
                  ? "bg-rose-500/15 border-rose-400/25 text-rose-300"
                  : "bg-rose-50 border-rose-200 text-rose-700"
            }`}
          >
            {isUp ? (
              <TrendingUp className="h-3 w-3" />
            ) : (
              <TrendingDown className="h-3 w-3" />
            )}
            <span>
              {isUp ? "+" : ""}
              {displayChange.toFixed(2)} ({isUp ? "+" : ""}
              {displayChangePct.toFixed(2)}%)
            </span>
          </motion.div>
        </div>
      </div>

      {/* Sliding Range Switcher + Live Timestamp / Retry */}
      <div className="mt-3.5 flex items-center justify-between gap-2">
        <div
          role="tablist"
          aria-label="Chart timeframe"
          className={`relative inline-flex items-center rounded-xl p-0.5 border ${
            isDark
              ? "bg-black/30 border-white/[0.08]"
              : "bg-slate-100/90 border-slate-200/85"
          }`}
        >
          {STOCK_RANGES.map((r) => {
            const active = activeRange === r.key;
            return (
              <button
                key={r.key}
                type="button"
                role="tab"
                aria-selected={active}
                onClick={() => handleRangeChange(r.key)}
                className={`relative z-10 rounded-lg px-2.5 py-1 text-[10.5px] font-semibold transition-colors cursor-pointer ${
                  active
                    ? isDark
                      ? "text-white"
                      : "text-slate-950"
                    : isDark
                      ? "text-slate-400 hover:text-slate-200"
                      : "text-slate-500 hover:text-slate-800"
                }`}
              >
                {active && (
                  <motion.span
                    layoutId={`stock-range-${rangeGroupId}`}
                    transition={
                      prefersReducedMotion
                        ? { duration: 0.1 }
                        : { type: "spring", stiffness: 520, damping: 34 }
                    }
                    className={`absolute inset-0 rounded-lg -z-10 ${
                      isDark
                        ? "bg-white/[0.15] shadow-xs"
                        : "bg-white shadow-xs"
                    }`}
                  />
                )}
                {r.label}
              </button>
            );
          })}
        </div>

        <div className="flex items-center gap-1.5 min-w-0">
          {rangeError ? (
            <button
              type="button"
              onClick={() => handleRangeChange(activeRange, true)}
              className={`inline-flex items-center gap-1 text-[10.5px] font-medium cursor-pointer ${
                isDark
                  ? "text-rose-300 hover:text-rose-200"
                  : "text-rose-600 hover:text-rose-700"
              }`}
            >
              <RefreshCw className="h-2.5 w-2.5" />
              <span className="truncate">{rangeError}</span>
            </button>
          ) : (
            <span
              className={`inline-flex items-center gap-1.5 text-[10.5px] tabular-nums truncate ${
                isDark ? "text-slate-400" : "text-slate-500"
              }`}
            >
              {loadingRange && <Loader2 className="h-2.5 w-2.5 animate-spin" />}
              <span>{loadingRange ? "Updating…" : hoverLabel}</span>
            </span>
          )}
        </div>
      </div>

      {/* Interactive Scrubbing Sparkline + Floating HUD Pill */}
      {sparkline && (
        <div
          ref={svgWrapRef}
          onPointerEnter={() => {
            if (svgWrapRef.current) {
              scrubRectRef.current = svgWrapRef.current.getBoundingClientRect();
            }
          }}
          onPointerDown={(e) => {
            e.currentTarget.setPointerCapture(e.pointerId);
            scrubRectRef.current = e.currentTarget.getBoundingClientRect();
            scheduleScrub(e.clientX);
          }}
          onPointerMove={(e) => scheduleScrub(e.clientX)}
          onPointerUp={() => setHoverIdx(null)}
          onPointerLeave={() => {
            scrubRectRef.current = null;
            setHoverIdx(null);
          }}
          style={{ touchAction: "pan-y" }}
          className={`relative mt-2.5 pt-2 w-full cursor-crosshair select-none transition-opacity duration-200 ${
            loadingRange ? "opacity-45" : "opacity-100"
          }`}
        >
          {/* Floating Scrub Tooltip Pill */}
          <AnimatePresence>
            {isScrubbing && scrubPctX !== null && (
              <motion.div
                initial={{ opacity: 0, y: 4 }}
                animate={{ opacity: 1, y: 0 }}
                exit={{ opacity: 0, y: 4 }}
                transition={{ duration: 0.12 }}
                style={{ left: `${scrubPctX}%` }}
                className={`pointer-events-none absolute -top-2 -translate-x-1/2 z-20 whitespace-nowrap rounded-full px-2.5 py-0.5 text-[10px] font-semibold tabular-nums border shadow-lg ${
                  isDark
                    ? "bg-slate-900/95 border-white/15 text-white"
                    : "bg-slate-900 text-white border-slate-800"
                }`}
              >
                {formatCurrencyValue(displayPrice, currency)}
                {timestamps[hoverIdx] ? ` · ${timestamps[hoverIdx]}` : ""}
              </motion.div>
            )}
          </AnimatePresence>

          <svg
            viewBox={`0 0 ${sparkline.w} ${sparkline.h}`}
            className="w-full h-[76px] overflow-visible"
            aria-label={`${symbol} price chart`}
          >
            <defs>
              <linearGradient id={gradId} x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor={strokeColor} stopOpacity="0.34" />
                <stop offset="75%" stopColor={strokeColor} stopOpacity="0.06" />
                <stop offset="100%" stopColor={strokeColor} stopOpacity="0.0" />
              </linearGradient>
            </defs>

            {sparkline.prevY !== null && (
              <line
                x1={0}
                y1={sparkline.prevY}
                x2={sparkline.w}
                y2={sparkline.prevY}
                stroke={isDark ? "rgba(255,255,255,0.18)" : "rgba(15,23,42,0.18)"}
                strokeWidth="1"
                strokeDasharray="3 3"
              />
            )}

            <motion.path
              key={`area-${activeRange}-${history.length}`}
              d={sparkline.areaPath}
              fill={`url(#${gradId})`}
              initial={prefersReducedMotion ? false : { opacity: 0 }}
              animate={{ opacity: 1 }}
              transition={{ duration: 0.35 }}
            />

            {/* Soft luminous under-stroke (cheap GPU glow without SVG blur filter) */}
            <path
              d={sparkline.linePath}
              fill="none"
              stroke={strokeColor}
              strokeOpacity={isDark ? "0.26" : "0.18"}
              strokeWidth="6"
              strokeLinecap="round"
            />

            <motion.path
              key={`line-${activeRange}-${history.length}`}
              d={sparkline.linePath}
              fill="none"
              stroke={strokeColor}
              strokeWidth="2.2"
              strokeLinecap="round"
              initial={prefersReducedMotion ? false : { pathLength: 0 }}
              animate={{ pathLength: 1 }}
              transition={{
                duration: prefersReducedMotion ? 0 : 0.55,
                ease: "easeOut",
              }}
            />

            {isScrubbing && activePoint && (
              <line
                x1={activePoint.x}
                y1={0}
                x2={activePoint.x}
                y2={sparkline.h}
                stroke={isDark ? "rgba(255,255,255,0.3)" : "rgba(15,23,42,0.26)"}
                strokeWidth="1"
                strokeDasharray="2.5 2.5"
              />
            )}

            {activePoint && (
              <>
                {!isScrubbing && !prefersReducedMotion && pageVisible && (
                  <motion.circle
                    cx={activePoint.x}
                    cy={activePoint.y}
                    r="8"
                    fill={strokeColor}
                    animate={{ r: [4, 10, 4], opacity: [0.45, 0, 0.45] }}
                    transition={{ duration: 2.2, repeat: Infinity, ease: "easeOut" }}
                  />
                )}
                <circle
                  cx={activePoint.x}
                  cy={activePoint.y}
                  r="6"
                  fill={strokeColor}
                  fillOpacity="0.22"
                />
                <circle
                  cx={activePoint.x}
                  cy={activePoint.y}
                  r="3.2"
                  fill={strokeColor}
                  stroke={isDark ? "#0b0d14" : "#ffffff"}
                  strokeWidth="1.2"
                />
              </>
            )}
          </svg>
        </div>
      )}

      {/* Visual Day-Range Bar + Market Metrics Footer */}
      <div
        className={`mt-2.5 pt-3 border-t space-y-2.5 text-[11px] ${
          isDark ? "border-white/[0.08]" : "border-slate-200/80"
        }`}
      >
        {dayPos !== null && dayLow !== null && dayHigh !== null && (
          <div className="flex items-center gap-2.5 tabular-nums">
            <span className={isDark ? "text-slate-400" : "text-slate-500"}>
              L {dayLow.toFixed(2)}
            </span>
            <div
              className={`relative h-1.5 flex-1 rounded-full ${
                isDark ? "bg-white/10" : "bg-slate-200"
              }`}
            >
              <div
                className="h-full rounded-full"
                style={{
                  width: `${dayPos}%`,
                  background: `linear-gradient(90deg, ${withAlpha(strokeColor, 0.35)}, ${strokeColor})`,
                }}
              />
              <span
                className="absolute top-1/2 -translate-x-1/2 -translate-y-1/2 h-2.5 w-2.5 rounded-full bg-white shadow-sm ring-1 ring-black/20"
                style={{ left: `${dayPos}%` }}
              />
            </div>
            <span className={isDark ? "text-slate-300 font-medium" : "text-slate-700 font-medium"}>
              H {dayHigh.toFixed(2)}
            </span>
          </div>
        )}

        <div className="flex items-center justify-between gap-3">
          <div className="flex flex-wrap items-center gap-x-4 gap-y-1 tabular-nums">
            {low52 !== null && high52 !== null && (
              <div>
                <span className={isDark ? "text-slate-400" : "text-slate-500"}>52W </span>
                <span className="font-semibold">
                  {low52.toFixed(0)}–{high52.toFixed(0)}
                </span>
              </div>
            )}
            {volume !== null && volume > 0 && (
              <div>
                <span className={isDark ? "text-slate-400" : "text-slate-500"}>Vol </span>
                <span className="font-semibold">{formatCompactVolume(volume)}</span>
              </div>
            )}
          </div>

          {quoteUrl && (
            <motion.a
              whileHover={prefersReducedMotion ? undefined : { x: 2 }}
              href={quoteUrl}
              target="_blank"
              rel="noopener noreferrer"
              className={`inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 text-[10.5px] font-semibold shrink-0 border transition-colors ${
                isDark
                  ? "bg-white/[0.06] border-white/[0.1] text-sky-300 hover:bg-white/[0.12]"
                  : "bg-slate-100 border-slate-200 text-sky-700 hover:bg-slate-200/70"
              }`}
            >
              <span>Full chart</span>
              <ArrowUpRight className="h-3 w-3" />
            </motion.a>
          )}
        </div>
      </div>
    </FluidCardShell>
  );
});
StockCard.displayName = "StockCard";

/* -------------------------------------------------------------------------- */
/*  3. Interactive Media Console (Ambient Artwork Blur, Vinyl Peek & Slider)  */
/* -------------------------------------------------------------------------- */
function extractYouTubeId(url?: string | null): string | null {
  if (!url) return null;
  try {
    const u = new URL(url);
    const host = u.hostname.toLowerCase();
    if (host.includes("youtu.be")) {
      return u.pathname.replace(/^\//, "").split("/")[0] || null;
    }
    if (host.includes("youtube.com")) {
      const v = u.searchParams.get("v");
      if (v) return v;
      const match = u.pathname.match(/^\/(?:shorts|embed|live)\/([^/?#]+)/);
      if (match) return match[1];
    }
  } catch {
    return null;
  }
  return null;
}

const EQ_HEIGHTS = [0.55, 1, 0.72, 0.9];

const MediaCard: React.FC<{
  card: ActionCardItem;
  isDark: boolean;
  compact?: boolean;
  accent: string;
  index: number;
}> = React.memo(({ card, isDark, compact, accent, index }) => {
  const prefersReducedMotion = useReducedMotion();
  const pageVisible = usePageVisible();

  const p = card.payload || {};
  const [status, setStatus] = useState<string>(
    String(p.status || "playing").toLowerCase()
  );
  const [volume, setVolume] = useState<number>(() => {
    const v = toFiniteNumber(p.volume);
    return v !== null ? Math.max(0, Math.min(100, Math.round(v))) : 50;
  });
  const [isDraggingVol, setIsDraggingVol] = useState(false);
  const [prevVolume, setPrevVolume] = useState<number>(50);
  const [thumbFailed, setThumbFailed] = useState<boolean>(false);

  const volBarRef = useRef<HTMLDivElement>(null);
  const draggingVolRef = useRef<boolean>(false);
  const lastVolRef = useRef<number>(volume);

  useEffect(() => {
    setStatus(String(p.status || "playing").toLowerCase());
    const v = toFiniteNumber(p.volume);
    if (v !== null) {
      const clamped = Math.max(0, Math.min(100, Math.round(v)));
      setVolume(clamped);
      lastVolRef.current = clamped;
    }
    setThumbFailed(false);
  }, [card.id, p.status, p.volume, card.url, p.url]);

  const isPlaying = status === "playing";
  const animatePlayback = isPlaying && !prefersReducedMotion && pageVisible;
  const mediaUrl = sanitizeUrl(card.url || p.url);
  const ytId = useMemo(() => extractYouTubeId(mediaUrl), [mediaUrl]);
  const explicitArt = sanitizeUrl(p.thumbnail || p.artwork || p.cover_url);
  const thumbUrl = !thumbFailed
    ? explicitArt || (ytId ? `https://i.ytimg.com/vi/${ytId}/hqdefault.jpg` : null)
    : null;

  const sendMediaAction = useCallback(
    async (action: string, extra?: Record<string, any>) => {
      sfx.playClick?.();
      const prevStatus = status;
      if (action === "play_pause") {
        setStatus((s) => (s === "playing" ? "paused" : "playing"));
      }
      try {
        const res = await fetch(`${runtimeConfig.apiBaseUrl}/api/media/control`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ action, ...extra }),
        });
        if (!res.ok && action === "play_pause") {
          setStatus(prevStatus);
        }
      } catch {
        // Keep optimistic state if local backend is offline
      }
    },
    [status]
  );

  const computeVolumeFromClientX = useCallback((clientX: number): number => {
    const el = volBarRef.current;
    if (!el) return lastVolRef.current;
    const rect = el.getBoundingClientRect();
    return Math.round(
      Math.min(100, Math.max(0, ((clientX - rect.left) / (rect.width || 1)) * 100))
    );
  }, []);

  const toggleMute = useCallback(() => {
    if (volume > 0) {
      setPrevVolume(volume);
      setVolume(0);
      lastVolRef.current = 0;
      sendMediaAction("volume", { level: 0 });
    } else {
      const restore = prevVolume > 0 ? prevVolume : 50;
      setVolume(restore);
      lastVolRef.current = restore;
      sendMediaAction("volume", { level: restore });
    }
  }, [volume, prevVolume, sendMediaAction]);

  const handleVolumeKeyDown = useCallback(
    (e: React.KeyboardEvent<HTMLDivElement>) => {
      let next: number | null = null;
      if (e.key === "ArrowRight" || e.key === "ArrowUp") next = Math.min(100, volume + 5);
      else if (e.key === "ArrowLeft" || e.key === "ArrowDown")
        next = Math.max(0, volume - 5);
      else if (e.key === "Home") next = 0;
      else if (e.key === "End") next = 100;

      if (next !== null) {
        e.preventDefault();
        setVolume(next);
        lastVolRef.current = next;
        sendMediaAction("volume", { level: next });
      }
    },
    [volume, sendMediaAction]
  );

  return (
    <FluidCardShell isDark={isDark} compact={compact} accent={accent} index={index}>
      {/* Immersive Ambient Blurred Album-Art Mood Backdrop */}
      {thumbUrl && (
        <div className="pointer-events-none absolute -inset-6 overflow-hidden opacity-22">
          <img
            src={thumbUrl}
            alt=""
            aria-hidden="true"
            className="h-full w-full object-cover scale-125 blur-2xl saturate-150"
          />
        </div>
      )}

      {/* Subtle ambient glow */}
      <motion.div
        className="pointer-events-none absolute -left-8 -top-8 h-36 w-36 rounded-full blur-2xl"
        animate={
          animatePlayback
            ? { opacity: [0.22, 0.4, 0.22], scale: [1, 1.09, 1] }
            : { opacity: 0.14, scale: 1 }
        }
        transition={{
          duration: 3.2,
          repeat: animatePlayback ? Infinity : 0,
          ease: "easeInOut",
        }}
        style={{ background: `radial-gradient(circle, ${accent}, transparent 70%)` }}
      />

      <div className="relative flex items-center justify-between gap-3.5">
        {/* Left: Album Art with Peeking Vinyl + Track Metadata */}
        <div className="flex items-center gap-4 min-w-0 flex-1">
          <div className="relative h-14 w-14 shrink-0">
            {thumbUrl ? (
              <>
                {/* Peeking spinning vinyl disc behind album sleeve */}
                <motion.div
                  animate={
                    animatePlayback
                      ? { x: 10, rotate: 360 }
                      : { x: 4, rotate: 0 }
                  }
                  transition={
                    animatePlayback
                      ? {
                          x: { duration: 0.35, ease: "easeOut" },
                          rotate: { duration: 6, repeat: Infinity, ease: "linear" },
                        }
                      : { duration: 0.3 }
                  }
                  className="pointer-events-none absolute inset-0.5 rounded-full bg-gradient-to-br from-neutral-800 via-neutral-950 to-black border border-white/15 flex items-center justify-center shadow-md"
                >
                  <span
                    className="h-3.5 w-3.5 rounded-full border border-white/25"
                    style={{ backgroundColor: withAlpha(accent, 0.75) }}
                  />
                </motion.div>

                <div className="relative z-10 h-14 w-14 overflow-hidden rounded-xl border border-white/20 shadow-lg">
                  <img
                    src={thumbUrl}
                    alt={String(p.title || card.title)}
                    loading="lazy"
                    onError={() => setThumbFailed(true)}
                    className="h-full w-full object-cover"
                  />
                  <div className="absolute inset-0 bg-gradient-to-t from-black/60 via-transparent to-transparent" />
                  <div className="absolute bottom-1.5 left-1.5 flex items-end gap-0.5 h-3">
                    {EQ_HEIGHTS.map((peak, i) => (
                      <motion.span
                        key={i}
                        className="w-0.5 h-full origin-bottom rounded-full bg-white"
                        animate={
                          animatePlayback
                            ? { scaleY: [0.3, peak, 0.35] }
                            : { scaleY: 0.3 }
                        }
                        transition={{
                          duration: 0.6 + i * 0.12,
                          repeat: animatePlayback ? Infinity : 0,
                          ease: "easeInOut",
                        }}
                      />
                    ))}
                  </div>
                </div>
              </>
            ) : (
              <motion.div
                animate={animatePlayback ? { rotate: 360 } : { rotate: 0 }}
                transition={{
                  duration: 7,
                  repeat: animatePlayback ? Infinity : 0,
                  ease: "linear",
                }}
                className={`flex h-14 w-14 items-center justify-center rounded-full border shadow-lg ${
                  isDark
                    ? "bg-gradient-to-br from-slate-800 via-slate-900 to-black border-white/15"
                    : "bg-gradient-to-br from-slate-100 via-white to-slate-200 border-slate-300"
                }`}
              >
                <Disc3 className="h-7 w-7" style={{ color: accent }} />
              </motion.div>
            )}
          </div>

          <div className="min-w-0 flex-1 pl-1">
            <div className="flex items-center gap-2">
              <span
                className={`inline-flex items-center gap-1.5 rounded-full px-2 py-0.5 text-[10px] font-semibold border ${
                  isDark
                    ? "bg-white/[0.08] border-white/[0.1] text-slate-100"
                    : "bg-white/80 border-slate-200 text-slate-700"
                }`}
              >
                <span
                  className={`h-1.5 w-1.5 rounded-full ${animatePlayback ? "animate-pulse" : ""}`}
                  style={{ backgroundColor: isPlaying ? "#34d399" : "#94a3b8" }}
                />
                {isPlaying ? "Now Playing" : "Paused"}
              </span>
              {mediaUrl && (
                <a
                  href={mediaUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  className={`inline-flex items-center gap-1 text-[10.5px] font-medium hover:underline ${
                    isDark ? "text-sky-300" : "text-sky-600"
                  }`}
                >
                  <span>Open</span>
                  <ExternalLink className="h-2.5 w-2.5" />
                </a>
              )}
            </div>
            <h4 className="mt-1 text-sm sm:text-[15px] font-semibold truncate">
              {p.title || card.title}
            </h4>
            <p
              className={`text-xs truncate ${
                isDark ? "text-slate-300/80" : "text-slate-600"
              }`}
            >
              {p.artist || card.subtitle || "Media Player"}
            </p>
          </div>
        </div>

        {/* Right: Tactile Transport Cluster */}
        <div
          className={`flex items-center gap-1 shrink-0 rounded-full p-1 border ${
            isDark
              ? "bg-black/25 border-white/[0.08]"
              : "bg-slate-100/85 border-slate-200/80"
          }`}
        >
          <motion.button
            type="button"
            whileHover={prefersReducedMotion ? undefined : { scale: 1.1 }}
            whileTap={prefersReducedMotion ? undefined : { scale: 0.88 }}
            onClick={() => sendMediaAction("prev")}
            className={`p-1.5 rounded-full transition-colors cursor-pointer ${
              isDark ? "hover:bg-white/10 text-slate-300" : "hover:bg-white text-slate-700"
            }`}
            aria-label="Previous track"
            title="Previous track"
          >
            <SkipBack className="h-3.5 w-3.5" />
          </motion.button>
          <motion.button
            type="button"
            whileHover={prefersReducedMotion ? undefined : { scale: 1.07 }}
            whileTap={prefersReducedMotion ? undefined : { scale: 0.9 }}
            onClick={() => sendMediaAction("play_pause")}
            style={
              isPlaying
                ? {
                    backgroundColor: accent,
                    boxShadow: `0 4px 16px -2px ${withAlpha(accent, 0.65)}`,
                  }
                : undefined
            }
            className={`flex h-9 w-9 items-center justify-center rounded-full shadow-md cursor-pointer transition-colors ${
              isPlaying
                ? "text-white"
                : isDark
                  ? "bg-white text-slate-950 hover:bg-slate-100"
                  : "bg-slate-900 text-white hover:bg-slate-800"
            }`}
            aria-label={isPlaying ? "Pause" : "Play"}
            title={isPlaying ? "Pause" : "Play"}
          >
            <AnimatePresence mode="wait">
              <motion.span
                key={isPlaying ? "pause" : "play"}
                initial={prefersReducedMotion ? false : { scale: 0.65, opacity: 0 }}
                animate={{ scale: 1, opacity: 1 }}
                exit={prefersReducedMotion ? undefined : { scale: 0.65, opacity: 0 }}
                transition={{ duration: 0.12 }}
                className="flex items-center justify-center"
              >
                {isPlaying ? (
                  <Pause className="h-4 w-4 fill-current" />
                ) : (
                  <Play className="h-4 w-4 fill-current ml-0.5" />
                )}
              </motion.span>
            </AnimatePresence>
          </motion.button>
          <motion.button
            type="button"
            whileHover={prefersReducedMotion ? undefined : { scale: 1.1 }}
            whileTap={prefersReducedMotion ? undefined : { scale: 0.88 }}
            onClick={() => sendMediaAction("next")}
            className={`p-1.5 rounded-full transition-colors cursor-pointer ${
              isDark ? "hover:bg-white/10 text-slate-300" : "hover:bg-white text-slate-700"
            }`}
            aria-label="Next track"
            title="Next track"
          >
            <SkipForward className="h-3.5 w-3.5" />
          </motion.button>
        </div>
      </div>

      {/* Silky Pointer-Capture Volume Console */}
      <div className="relative mt-3.5 flex items-center gap-2.5">
        <button
          type="button"
          onClick={toggleMute}
          className={`p-1 rounded-lg transition-colors cursor-pointer ${
            isDark
              ? "text-slate-300 hover:text-white hover:bg-white/10"
              : "text-slate-500 hover:text-slate-900 hover:bg-slate-100"
          }`}
          aria-label={volume === 0 ? "Unmute" : "Mute"}
          title={volume === 0 ? "Unmute" : "Mute"}
        >
          {volume === 0 ? (
            <VolumeX className="h-3.5 w-3.5 text-rose-400" />
          ) : (
            <Volume2 className="h-3.5 w-3.5" />
          )}
        </button>

        <div
          ref={volBarRef}
          tabIndex={0}
          role="slider"
          aria-label="Volume"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={volume}
          onKeyDown={handleVolumeKeyDown}
          onPointerDown={(e) => {
            e.currentTarget.setPointerCapture(e.pointerId);
            draggingVolRef.current = true;
            setIsDraggingVol(true);
            const pct = computeVolumeFromClientX(e.clientX);
            lastVolRef.current = pct;
            setVolume(pct);
          }}
          onPointerMove={(e) => {
            if (!draggingVolRef.current) return;
            const pct = computeVolumeFromClientX(e.clientX);
            lastVolRef.current = pct;
            setVolume(pct);
          }}
          onPointerUp={(e) => {
            if (!draggingVolRef.current) return;
            draggingVolRef.current = false;
            setIsDraggingVol(false);
            const pct = computeVolumeFromClientX(e.clientX);
            lastVolRef.current = pct;
            setVolume(pct);
            sendMediaAction("volume", { level: pct });
          }}
          onPointerCancel={() => {
            draggingVolRef.current = false;
            setIsDraggingVol(false);
          }}
          style={{ touchAction: "none" }}
          className={`group/vol relative h-2.5 flex-1 cursor-pointer rounded-full flex items-center focus:outline-none focus-visible:ring-2 focus-visible:ring-sky-400 ${
            isDark ? "bg-white/12" : "bg-slate-200/90"
          }`}
        >
          <div
            className="h-full w-full origin-left rounded-full"
            style={{
              transform: `scaleX(${volume / 100})`,
              background: `linear-gradient(90deg, ${withAlpha(accent, 0.7)}, ${accent})`,
            }}
          />
          <div
            className={`absolute top-1/2 -translate-x-1/2 -translate-y-1/2 h-4 w-4 rounded-full bg-white shadow-md ring-2 transition-transform ${
              isDraggingVol ? "scale-125" : "group-hover/vol:scale-115"
            }`}
            style={{
              left: `${volume}%`,
              borderColor: accent,
              boxShadow: isDraggingVol ? `0 0 12px ${withAlpha(accent, 0.7)}` : undefined,
            }}
          />
          {isDraggingVol && (
            <span
              className="pointer-events-none absolute -top-7 -translate-x-1/2 rounded-full bg-slate-900 px-2 py-0.5 text-[10px] font-semibold tabular-nums text-white shadow-md border border-white/15"
              style={{ left: `${Math.max(8, Math.min(92, volume))}%` }}
            >
              {volume}%
            </span>
          )}
        </div>

        <span
          className={`text-[11px] font-semibold tabular-nums w-8 text-right ${
            isDark ? "text-slate-300" : "text-slate-600"
          }`}
        >
          {volume}%
        </span>
      </div>
    </FluidCardShell>
  );
});
MediaCard.displayName = "MediaCard";

/* -------------------------------------------------------------------------- */
/*  4. Precision Chronometer Card (Ticked Dial, Quick Presets & Split Laps)   */
/* -------------------------------------------------------------------------- */
const TIMER_EXTEND_PRESETS = [
  { label: "+30s", sec: 30 },
  { label: "+1m", sec: 60 },
  { label: "+5m", sec: 300 },
] as const;

const TimerCard: React.FC<{
  card: ActionCardItem;
  isDark: boolean;
  compact?: boolean;
  accent: string;
  index: number;
}> = React.memo(({ card, isDark, compact, accent, index }) => {
  const prefersReducedMotion = useReducedMotion();
  const isStopwatch = card.type === "stopwatch";
  const initialSeconds = Math.max(
    0,
    toFiniteNumber(card.payload?.seconds ?? card.payload?.duration_seconds) ?? 0
  );

  const [totalDurationSec, setTotalDurationSec] = useState<number>(initialSeconds);
  const [displaySeconds, setDisplaySeconds] = useState<number>(
    isStopwatch ? 0 : initialSeconds
  );
  const [running, setRunning] = useState<boolean>(isStopwatch || initialSeconds > 0);
  const [laps, setLaps] = useState<Array<{ total: number; split: number }>>([]);

  const accumulatedMsRef = useRef<number>(0);
  const startedAtRef = useRef<number | null>(
    isStopwatch || initialSeconds > 0 ? performance.now() : null
  );
  const completedRef = useRef<boolean>(false);

  useEffect(() => {
    accumulatedMsRef.current = 0;
    const shouldStart = isStopwatch || initialSeconds > 0;
    startedAtRef.current = shouldStart ? performance.now() : null;
    completedRef.current = false;
    setTotalDurationSec(initialSeconds);
    setDisplaySeconds(isStopwatch ? 0 : initialSeconds);
    setRunning(shouldStart);
    setLaps([]);
  }, [card.id, initialSeconds, isStopwatch]);

  useEffect(() => {
    if (!running) return;
    if (startedAtRef.current === null) {
      startedAtRef.current = performance.now();
    }

    const tick = () => {
      const elapsedMs =
        accumulatedMsRef.current +
        (startedAtRef.current !== null ? performance.now() - startedAtRef.current : 0);

      if (isStopwatch) {
        const nextSec = Math.floor(elapsedMs / 1000);
        setDisplaySeconds((prev) => (prev === nextSec ? prev : nextSec));
        return;
      }

      const remainingMs = Math.max(0, totalDurationSec * 1000 - elapsedMs);
      const nextSec = Math.ceil(remainingMs / 1000);
      setDisplaySeconds((prev) => (prev === nextSec ? prev : nextSec));

      if (remainingMs <= 0) {
        accumulatedMsRef.current = totalDurationSec * 1000;
        startedAtRef.current = null;
        setRunning(false);
        if (!completedRef.current) {
          completedRef.current = true;
          sfx.playClick?.();
        }
      }
    };

    tick();
    const id = window.setInterval(tick, 200);
    return () => window.clearInterval(id);
  }, [running, isStopwatch, totalDurationSec]);

  const handleToggleRun = useCallback(() => {
    sfx.playClick?.();
    if (running) {
      if (startedAtRef.current !== null) {
        accumulatedMsRef.current += performance.now() - startedAtRef.current;
        startedAtRef.current = null;
      }
      setRunning(false);
      return;
    }

    if (!isStopwatch && displaySeconds <= 0 && totalDurationSec > 0) {
      accumulatedMsRef.current = 0;
      completedRef.current = false;
      setDisplaySeconds(totalDurationSec);
    }
    startedAtRef.current = performance.now();
    setRunning(true);
  }, [running, isStopwatch, displaySeconds, totalDurationSec]);

  const handleReset = useCallback(() => {
    sfx.playClick?.();
    accumulatedMsRef.current = 0;
    startedAtRef.current = null;
    completedRef.current = false;
    setTotalDurationSec(initialSeconds);
    setDisplaySeconds(isStopwatch ? 0 : initialSeconds);
    setRunning(false);
    setLaps([]);
  }, [initialSeconds, isStopwatch]);

  const handleExtend = useCallback(
    (addSec: number) => {
      sfx.playClick?.();
      if (!running && displaySeconds <= 0) {
        accumulatedMsRef.current = 0;
        completedRef.current = false;
        setTotalDurationSec(addSec);
        setDisplaySeconds(addSec);
        startedAtRef.current = performance.now();
        setRunning(true);
        return;
      }
      setTotalDurationSec((prev) => prev + addSec);
      setDisplaySeconds((prev) => prev + addSec);
    },
    [running, displaySeconds]
  );

  const handleLap = useCallback(() => {
    sfx.playClick?.();
    setLaps((prev) => {
      const lastTotal = prev.length > 0 ? prev[0].total : 0;
      const split = Math.max(0, displaySeconds - lastTotal);
      return [{ total: displaySeconds, split }, ...prev].slice(0, 5);
    });
  }, [displaySeconds]);

  const formatted = formatDuration(displaySeconds);
  const progressRatio =
    !isStopwatch && totalDurationSec > 0
      ? Math.max(0, Math.min(1, displaySeconds / totalDurationSec))
      : 1;
  const isFinished = !isStopwatch && displaySeconds === 0 && totalDurationSec > 0;
  const isUrgent = !isStopwatch && running && displaySeconds > 0 && displaySeconds <= 10;
  const activeColor = isFinished ? "#10b981" : isUrgent ? "#f59e0b" : accent;

  const radius = 20;
  const circumference = 2 * Math.PI * radius;
  const dashOffset = circumference * (1 - progressRatio);

  return (
    <FluidCardShell isDark={isDark} compact={compact} accent={activeColor} index={index}>
      <div className="flex items-center justify-between gap-3">
        {/* Left: Precision Dial + Title */}
        <div className="flex items-center gap-3.5 min-w-0">
          <div className="relative flex h-12 w-12 shrink-0 items-center justify-center">
            {isFinished && !prefersReducedMotion && (
              <motion.span
                className="absolute inset-0 rounded-full border-2 border-emerald-400"
                animate={{ scale: [1, 1.35], opacity: [0.7, 0] }}
                transition={{ duration: 1.2, repeat: Infinity, ease: "easeOut" }}
              />
            )}
            <svg className="h-12 w-12 -rotate-90" viewBox="0 0 48 48">
              <circle
                cx="24"
                cy="24"
                r={radius}
                fill="none"
                stroke={isDark ? "rgba(255,255,255,0.1)" : "rgba(15,23,42,0.1)"}
                strokeWidth="3"
                strokeDasharray="2 4"
              />
              <circle
                cx="24"
                cy="24"
                r={radius}
                fill="none"
                stroke={activeColor}
                strokeWidth="3"
                strokeLinecap="round"
                strokeDasharray={circumference}
                strokeDashoffset={dashOffset}
                style={{ transition: "stroke-dashoffset 0.3s ease-out, stroke 0.25s ease" }}
              />
            </svg>
            <TimerIcon className="absolute h-4 w-4" style={{ color: activeColor }} />
          </div>

          <div className="min-w-0">
            <h4 className="text-sm font-semibold truncate">{card.title}</h4>
            <div className="mt-0.5 flex items-center gap-1.5">
              <span
                className={`h-1.5 w-1.5 rounded-full ${
                  running && !prefersReducedMotion ? "animate-pulse" : ""
                }`}
                style={{ backgroundColor: running || isFinished ? activeColor : "#94a3b8" }}
              />
              <span className={`text-xs ${isDark ? "text-slate-300/80" : "text-slate-500"}`}>
                {isStopwatch
                  ? running
                    ? "Running"
                    : "Paused"
                  : isFinished
                    ? "Time's up!"
                    : running
                      ? isUrgent
                        ? "Almost done"
                        : "Counting down"
                      : "Paused"}
              </span>
            </div>
          </div>
        </div>

        {/* Right: Monospace Readout + Controls */}
        <div className="flex items-center gap-1.5 shrink-0">
          <motion.span
            animate={
              isFinished && !prefersReducedMotion ? { scale: [1, 1.07, 1] } : { scale: 1 }
            }
            transition={
              isFinished && !prefersReducedMotion
                ? { duration: 0.9, repeat: Infinity }
                : { duration: 0.15 }
            }
            style={{ color: isUrgent || isFinished ? activeColor : undefined }}
            className="text-2xl sm:text-[26px] font-mono font-semibold tabular-nums tracking-tight mr-1.5"
          >
            {formatted}
          </motion.span>

          {isStopwatch && (
            <motion.button
              type="button"
              whileHover={prefersReducedMotion ? undefined : { scale: 1.06 }}
              whileTap={prefersReducedMotion ? undefined : { scale: 0.92 }}
              onClick={handleLap}
              disabled={!running && displaySeconds === 0}
              className={`flex h-9 w-9 items-center justify-center rounded-xl border cursor-pointer disabled:opacity-40 ${
                isDark
                  ? "bg-white/[0.05] border-white/12 hover:bg-white/10 text-slate-200"
                  : "bg-slate-50 border-slate-200 hover:bg-slate-100 text-slate-700"
              }`}
              aria-label="Record lap"
              title="Record lap"
            >
              <Flag className="h-3.5 w-3.5" />
            </motion.button>
          )}

          <motion.button
            type="button"
            whileHover={prefersReducedMotion ? undefined : { scale: 1.07 }}
            whileTap={prefersReducedMotion ? undefined : { scale: 0.92 }}
            onClick={handleToggleRun}
            className="flex h-9 w-9 items-center justify-center rounded-xl text-white cursor-pointer shadow-md"
            style={{
              backgroundColor: activeColor,
              boxShadow: `0 6px 16px -4px ${withAlpha(activeColor, 0.6)}`,
            }}
            aria-label={running ? "Pause" : "Resume"}
            title={running ? "Pause" : isFinished ? "Restart" : "Resume"}
          >
            {running ? (
              <Pause className="h-4 w-4 fill-current" />
            ) : (
              <Play className="h-4 w-4 fill-current ml-0.5" />
            )}
          </motion.button>

          <motion.button
            type="button"
            whileHover={prefersReducedMotion ? undefined : { rotate: -40, scale: 1.06 }}
            whileTap={prefersReducedMotion ? undefined : { scale: 0.9 }}
            onClick={handleReset}
            className={`flex h-9 w-9 items-center justify-center rounded-xl border cursor-pointer ${
              isDark
                ? "bg-white/[0.05] border-white/12 hover:bg-white/10 text-slate-200"
                : "bg-slate-50 border-slate-200 hover:bg-slate-100 text-slate-700"
            }`}
            aria-label="Reset"
            title="Reset"
          >
            <RotateCcw className="h-3.5 w-3.5" />
          </motion.button>
        </div>
      </div>

      {/* Timer Progress Bar + Quick Extend Presets */}
      {!isStopwatch && (
        <div className="mt-3.5 space-y-2.5">
          {totalDurationSec > 0 && (
            <div
              className={`h-1.5 w-full overflow-hidden rounded-full ${
                isDark ? "bg-white/10" : "bg-slate-200"
              }`}
            >
              <div
                className="h-full w-full origin-left rounded-full transition-transform duration-300 ease-out"
                style={{
                  transform: `scaleX(${progressRatio})`,
                  background: `linear-gradient(90deg, ${withAlpha(activeColor, 0.75)}, ${activeColor})`,
                }}
              />
            </div>
          )}

          <div className="flex items-center justify-between gap-2">
            <span className={`text-[10.5px] ${isDark ? "text-slate-400" : "text-slate-500"}`}>
              Quick extend
            </span>
            <div className="flex items-center gap-1.5">
              {TIMER_EXTEND_PRESETS.map((preset) => (
                <motion.button
                  key={preset.label}
                  type="button"
                  whileHover={prefersReducedMotion ? undefined : { scale: 1.05 }}
                  whileTap={prefersReducedMotion ? undefined : { scale: 0.94 }}
                  onClick={() => handleExtend(preset.sec)}
                  className={`inline-flex items-center gap-0.5 rounded-full px-2.5 py-0.5 text-[10.5px] font-semibold border cursor-pointer transition-colors ${
                    isDark
                      ? "bg-white/[0.05] border-white/[0.1] text-slate-200 hover:bg-white/[0.12]"
                      : "bg-slate-100 border-slate-200 text-slate-700 hover:bg-slate-200/80"
                  }`}
                >
                  <Plus className="h-2.5 w-2.5" />
                  <span>{preset.label.slice(1)}</span>
                </motion.button>
              ))}
            </div>
          </div>
        </div>
      )}

      {/* Stopwatch Laps with Split Deltas */}
      {isStopwatch && laps.length > 0 && (
        <div
          className={`mt-3 pt-2.5 border-t flex flex-wrap gap-1.5 ${
            isDark ? "border-white/[0.08]" : "border-slate-200/80"
          }`}
        >
          {laps.map((lap, i) => (
            <span
              key={`${lap.total}-${i}`}
              className={`inline-flex items-center gap-1.5 rounded-lg px-2 py-1 text-[10.5px] font-mono tabular-nums border ${
                i === 0
                  ? isDark
                    ? "bg-white/[0.09] border-white/[0.15] text-white"
                    : "bg-slate-900 text-white border-slate-900"
                  : isDark
                    ? "bg-white/[0.04] border-white/[0.08] text-slate-300"
                    : "bg-slate-100 border-slate-200 text-slate-700"
              }`}
            >
              <span className="opacity-60">#{laps.length - i}</span>
              <span className="font-semibold">{formatDuration(lap.total)}</span>
              <span className="opacity-65">+{formatDuration(lap.split)}</span>
            </span>
          ))}
        </div>
      )}
    </FluidCardShell>
  );
});
TimerCard.displayName = "TimerCard";

/* -------------------------------------------------------------------------- */
/*  5. Interactive Reminders Card (Progress Bar, Hide Done & Smooth Checkoff) */
/* -------------------------------------------------------------------------- */
const ReminderCard: React.FC<{
  card: ActionCardItem;
  isDark: boolean;
  compact?: boolean;
  accent: string;
  index: number;
}> = React.memo(({ card, isDark, compact, accent, index }) => {
  const prefersReducedMotion = useReducedMotion();
  const reminders: any[] = useMemo(
    () => (Array.isArray(card.payload?.reminders) ? card.payload.reminders : []),
    [card.payload?.reminders]
  );

  const [completedKeys, setCompletedKeys] = useState<Set<string>>(() => new Set());
  const [expanded, setExpanded] = useState<boolean>(false);
  const [hideDone, setHideDone] = useState<boolean>(false);

  useEffect(() => {
    setCompletedKeys(new Set());
    setExpanded(false);
    setHideDone(false);
  }, [card.id]);

  const toggleItem = useCallback((key: string) => {
    sfx.playClick?.();
    setCompletedKeys((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }, []);

  const doneCount = completedKeys.size;
  const totalCount = reminders.length;
  const allDone = totalCount > 0 && doneCount >= totalCount;
  const progressRatio = totalCount > 0 ? doneCount / totalCount : 0;

  const keyedReminders = useMemo(
    () =>
      reminders.map((rem, idx) => ({
        rem,
        itemKey: String(
          rem.id ?? `${idx}-${rem.message ?? rem.text ?? rem.title ?? ""}`
        ),
      })),
    [reminders]
  );

  const filteredReminders = useMemo(
    () =>
      hideDone
        ? keyedReminders.filter(({ itemKey }) => !completedKeys.has(itemKey))
        : keyedReminders,
    [keyedReminders, hideDone, completedKeys]
  );

  const visibleReminders = expanded
    ? filteredReminders
    : filteredReminders.slice(0, 4);
  const hiddenCount = filteredReminders.length - visibleReminders.length;

  return (
    <FluidCardShell
      isDark={isDark}
      compact={compact}
      accent={allDone ? "#10b981" : accent}
      index={index}
    >
      <div className="flex items-center justify-between gap-2 mb-2.5">
        <div className="flex items-center gap-2.5 min-w-0">
          <div
            className="flex h-8 w-8 shrink-0 items-center justify-center rounded-xl border"
            style={{
              backgroundColor: withAlpha(allDone ? "#10b981" : accent, 0.14),
              borderColor: withAlpha(allDone ? "#10b981" : accent, 0.28),
            }}
          >
            {allDone ? (
              <CheckCheck className="h-4 w-4 text-emerald-400" />
            ) : (
              <motion.div
                animate={
                  prefersReducedMotion ? undefined : { rotate: [0, -10, 10, -5, 5, 0] }
                }
                transition={{ duration: 0.9, delay: 0.2 }}
              >
                <Bell className="h-4 w-4" style={{ color: accent }} />
              </motion.div>
            )}
          </div>
          <div className="min-w-0">
            <h4 className="text-sm font-semibold truncate">{card.title}</h4>
            {totalCount > 0 && (
              <p className={`text-[10.5px] tabular-nums ${isDark ? "text-slate-400" : "text-slate-500"}`}>
                {allDone
                  ? "All caught up!"
                  : `${doneCount} of ${totalCount} completed`}
              </p>
            )}
          </div>
        </div>

        <div className="flex items-center gap-1.5 shrink-0">
          {doneCount > 0 && (
            <button
              type="button"
              onClick={() => {
                sfx.playClick?.();
                setHideDone((h) => !h);
              }}
              className={`rounded-full px-2 py-0.5 text-[10px] font-medium border cursor-pointer transition-colors ${
                hideDone
                  ? isDark
                    ? "bg-white/15 border-white/20 text-white"
                    : "bg-slate-900 border-slate-900 text-white"
                  : isDark
                    ? "bg-white/[0.05] border-white/[0.08] text-slate-300 hover:bg-white/[0.1]"
                    : "bg-slate-100 border-slate-200 text-slate-600 hover:bg-slate-200/70"
              }`}
            >
              {hideDone ? "Show all" : "Hide done"}
            </button>
          )}
          <span
            className={`rounded-full px-2 py-0.5 text-[10px] font-semibold tabular-nums ${
              allDone
                ? "bg-emerald-500/20 text-emerald-400"
                : isDark
                  ? "bg-white/[0.08] text-slate-200"
                  : "bg-slate-100 text-slate-700"
            }`}
          >
            {Math.max(0, totalCount - doneCount)} left
          </span>
        </div>
      </div>

      {/* Completion Progress Bar */}
      {totalCount > 0 && (
        <div
          className={`mb-3 h-1 w-full overflow-hidden rounded-full ${
            isDark ? "bg-white/10" : "bg-slate-200"
          }`}
        >
          <div
            className="h-full w-full origin-left rounded-full transition-transform duration-300 ease-out"
            style={{
              transform: `scaleX(${progressRatio})`,
              backgroundColor: allDone ? "#10b981" : accent,
            }}
          />
        </div>
      )}

      {reminders.length === 0 ? (
        <p className={`text-xs ${isDark ? "text-slate-400" : "text-slate-500"}`}>
          {card.subtitle || "No active reminders."}
        </p>
      ) : visibleReminders.length === 0 ? (
        <p className={`text-xs py-2 text-center ${isDark ? "text-slate-400" : "text-slate-500"}`}>
          All reminders completed.
        </p>
      ) : (
        <>
          <div className="space-y-1.5 max-h-56 overflow-y-auto pr-0.5">
            {visibleReminders.map(({ rem, itemKey }) => {
              const isDone = completedKeys.has(itemKey);
              const timeText = rem.time_str || rem.time || rem.trigger_at;

              return (
                <button
                  key={itemKey}
                  type="button"
                  onClick={() => toggleItem(itemKey)}
                  className={`w-full flex items-center justify-between gap-2.5 rounded-xl px-3 py-2 text-left text-xs border transition-all cursor-pointer active:scale-[0.99] ${
                    isDone
                      ? isDark
                        ? "bg-emerald-500/[0.05] border-emerald-500/15"
                        : "bg-emerald-50/60 border-emerald-200/70"
                      : isDark
                        ? "bg-white/[0.04] hover:bg-white/[0.08] border-white/[0.08]"
                        : "bg-slate-50/90 hover:bg-white border-slate-200/80"
                  }`}
                >
                  <span className="flex items-center gap-2.5 min-w-0">
                    <span
                      className={`flex h-4 w-4 shrink-0 items-center justify-center rounded-md border transition-all ${
                        isDone
                          ? "border-emerald-500 bg-emerald-500 text-white scale-105"
                          : isDark
                            ? "border-white/25"
                            : "border-slate-300"
                      }`}
                    >
                      {isDone && <Check className="h-2.5 w-2.5 stroke-[3]" />}
                    </span>
                    <span
                      className={`truncate font-medium transition-opacity ${
                        isDone ? "line-through opacity-50" : ""
                      }`}
                    >
                      {rem.message || rem.text || rem.title || "Reminder"}
                    </span>
                  </span>
                  {timeText && (
                    <span
                      className={`shrink-0 rounded-md px-1.5 py-0.5 text-[10.5px] font-medium tabular-nums ${
                        isDark
                          ? "bg-white/[0.06] text-slate-300"
                          : "bg-slate-200/70 text-slate-600"
                      }`}
                    >
                      {timeText}
                    </span>
                  )}
                </button>
              );
            })}
          </div>

          {filteredReminders.length > 4 && (
            <button
              type="button"
              onClick={() => setExpanded((e) => !e)}
              className={`mt-2.5 inline-flex items-center gap-1 text-[11px] font-semibold cursor-pointer ${
                isDark
                  ? "text-sky-300 hover:text-sky-200"
                  : "text-sky-600 hover:text-sky-700"
              }`}
            >
              {expanded ? (
                <>
                  <ChevronUp className="h-3 w-3" />
                  <span>Show less</span>
                </>
              ) : (
                <>
                  <ChevronDown className="h-3 w-3" />
                  <span>Show {hiddenCount} more</span>
                </>
              )}
            </button>
          )}
        </>
      )}
    </FluidCardShell>
  );
});
ReminderCard.displayName = "ReminderCard";

/* -------------------------------------------------------------------------- */
/*  6. Interactive Action / Confirmation / Link Card                          */
/* -------------------------------------------------------------------------- */
const InteractiveActionCard: React.FC<{
  card: ActionCardItem;
  isDark: boolean;
  compact?: boolean;
  accent: string;
  index: number;
  onExecuteAction?: (card: ActionCardItem) => Promise<void> | void;
}> = React.memo(({ card, isDark, compact, accent, index, onExecuteAction }) => {
  const prefersReducedMotion = useReducedMotion();
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const copyTimerRef = useRef<number | null>(null);

  useEffect(() => {
    setBusy(false);
    setDone(false);
    setErrorMsg(null);
    setCopied(false);
  }, [card.id]);

  useEffect(() => {
    return () => {
      if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
    };
  }, []);

  const safeHref = useMemo(() => sanitizeUrl(card.url), [card.url]);
  const isConfirm = card.type === "confirmation";
  const isLink = card.type === "link" && Boolean(safeHref);

  const hostname = useMemo(() => {
    if (!safeHref) return null;
    try {
      return new URL(safeHref).hostname.replace(/^www\./, "");
    } catch {
      return null;
    }
  }, [safeHref]);

  const subtitleText = useMemo(() => {
    const parts = [hostname, card.subtitle].filter(
      (v): v is string => typeof v === "string" && v.trim().length > 0
    );
    return parts.length > 0 ? parts.join(" · ") : null;
  }, [hostname, card.subtitle]);

  const handleRun = useCallback(async () => {
    if (busy || done || !onExecuteAction) return;
    sfx.playClick?.();
    setBusy(true);
    setErrorMsg(null);
    try {
      await onExecuteAction(card);
      setDone(true);
    } catch (err: any) {
      setErrorMsg(err?.message || "Action failed. Tap to retry.");
    } finally {
      setBusy(false);
    }
  }, [busy, done, onExecuteAction, card]);

  const handleCopy = useCallback(async () => {
    if (!safeHref) return;
    sfx.playClick?.();
    const ok = await copyText(safeHref);
    if (!ok) return;
    setCopied(true);
    if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
    copyTimerRef.current = window.setTimeout(() => setCopied(false), 1800);
  }, [safeHref]);

  const cardAccent = errorMsg
    ? "#f43f5e"
    : isConfirm
      ? "#f59e0b"
      : done
        ? "#10b981"
        : accent;

  return (
    <FluidCardShell isDark={isDark} compact={compact} accent={cardAccent} index={index}>
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-3 min-w-0">
          <motion.div
            whileHover={prefersReducedMotion ? undefined : { rotate: [0, -7, 7, 0] }}
            transition={{ duration: 0.35 }}
            className="flex h-11 w-11 shrink-0 items-center justify-center rounded-xl border shadow-inner"
            style={{
              backgroundColor: withAlpha(cardAccent, isDark ? 0.16 : 0.1),
              borderColor: withAlpha(cardAccent, isDark ? 0.3 : 0.22),
              color: cardAccent,
            }}
          >
            {isConfirm ? (
              <ShieldAlert className="h-5 w-5" />
            ) : isLink ? (
              <Link2 className="h-4 w-4" />
            ) : done ? (
              <Check className="h-5 w-5" />
            ) : (
              <Sparkles className="h-4 w-4" />
            )}
          </motion.div>

          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <h4 className="text-sm font-semibold truncate">{card.title}</h4>
              {card.badge && (
                <span
                  className="rounded-full px-2 py-0.5 text-[10px] font-semibold shrink-0 border"
                  style={{
                    backgroundColor: withAlpha(cardAccent, 0.14),
                    borderColor: withAlpha(cardAccent, 0.28),
                    color: isDark ? "#e2e8f0" : "#0f172a",
                  }}
                >
                  {card.badge}
                </span>
              )}
            </div>
            {errorMsg ? (
              <p className="text-xs truncate mt-0.5 text-rose-400">{errorMsg}</p>
            ) : (
              subtitleText && (
                <p
                  className={`text-xs truncate mt-0.5 ${
                    isDark ? "text-slate-300/80" : "text-slate-500"
                  }`}
                >
                  {subtitleText}
                </p>
              )
            )}
          </div>
        </div>

        <div className="flex items-center gap-1.5 shrink-0">
          {isLink && safeHref ? (
            <>
              <motion.button
                type="button"
                whileHover={prefersReducedMotion ? undefined : { scale: 1.06 }}
                whileTap={prefersReducedMotion ? undefined : { scale: 0.92 }}
                onClick={handleCopy}
                className={`p-2 rounded-xl border text-xs transition-colors cursor-pointer ${
                  copied
                    ? "border-emerald-500/40 bg-emerald-500/15 text-emerald-400"
                    : isDark
                      ? "border-white/12 bg-white/[0.04] hover:bg-white/10 text-slate-300"
                      : "border-slate-200 bg-slate-50 hover:bg-slate-100 text-slate-600"
                }`}
                aria-label="Copy URL"
                title={copied ? "Copied!" : "Copy URL"}
              >
                <AnimatePresence mode="wait">
                  <motion.span
                    key={copied ? "copied" : "copy"}
                    initial={prefersReducedMotion ? false : { scale: 0.65, opacity: 0 }}
                    animate={{ scale: 1, opacity: 1 }}
                    exit={prefersReducedMotion ? undefined : { scale: 0.65, opacity: 0 }}
                    transition={{ duration: 0.12 }}
                    className="flex"
                  >
                    {copied ? (
                      <Check className="h-3.5 w-3.5" />
                    ) : (
                      <Copy className="h-3.5 w-3.5" />
                    )}
                  </motion.span>
                </AnimatePresence>
              </motion.button>
              <motion.a
                whileHover={prefersReducedMotion ? undefined : { scale: 1.04 }}
                whileTap={prefersReducedMotion ? undefined : { scale: 0.94 }}
                href={safeHref}
                target="_blank"
                rel="noopener noreferrer"
                className="relative overflow-hidden inline-flex items-center gap-1.5 rounded-xl px-3.5 py-2 text-xs font-semibold text-white shadow-md"
                style={{
                  background: `linear-gradient(135deg, ${accent}, ${withAlpha(accent, 0.82)})`,
                  boxShadow: `0 8px 20px -6px ${withAlpha(accent, 0.65)}`,
                }}
              >
                <span>Open</span>
                <ExternalLink className="h-3 w-3" />
              </motion.a>
            </>
          ) : (
            onExecuteAction && (
              <motion.button
                type="button"
                whileHover={
                  busy || done || prefersReducedMotion ? undefined : { scale: 1.04 }
                }
                whileTap={
                  busy || done || prefersReducedMotion ? undefined : { scale: 0.94 }
                }
                onClick={handleRun}
                disabled={busy || done}
                className="relative overflow-hidden inline-flex items-center gap-1.5 rounded-xl px-3.5 py-2 text-xs font-semibold text-white shadow-md transition-colors cursor-pointer disabled:cursor-default disabled:opacity-85"
                style={{
                  background: `linear-gradient(135deg, ${cardAccent}, ${withAlpha(cardAccent, 0.84)})`,
                  boxShadow: `0 8px 20px -6px ${withAlpha(cardAccent, 0.65)}`,
                }}
              >
                {busy ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : done ? (
                  <motion.span
                    initial={prefersReducedMotion ? false : { scale: 0 }}
                    animate={{ scale: 1 }}
                    transition={popSpring}
                  >
                    <Check className="h-3.5 w-3.5" />
                  </motion.span>
                ) : errorMsg ? (
                  <RefreshCw className="h-3.5 w-3.5" />
                ) : null}
                <span>
                  {done
                    ? "Done"
                    : errorMsg
                      ? "Retry"
                      : isConfirm
                        ? "Confirm"
                        : "Run"}
                </span>
              </motion.button>
            )
          )}
        </div>
      </div>
    </FluidCardShell>
  );
});
InteractiveActionCard.displayName = "InteractiveActionCard";

/* -------------------------------------------------------------------------- */
/*  Main Deck Container                                                       */
/* -------------------------------------------------------------------------- */
export const ActionCardDeck: React.FC<ActionCardDeckProps> = React.memo(
  ({ cards, colorTheme = "beams", isDark = true, compact = false, onExecuteAction }) => {
    if (!cards || cards.length === 0) return null;

    const theme = COLOR_THEMES[colorTheme] || COLOR_THEMES.beams || COLOR_THEMES.violet;
    const accent = theme?.accent || "#38bdf8";

    const renderCard = (card: ActionCardItem, index: number) => {
      switch (card.type) {
        case "weather":
          return (
            <WeatherCard
              card={card}
              isDark={isDark}
              compact={compact}
              index={index}
            />
          );
        case "stock":
          return (
            <StockCard
              card={card}
              isDark={isDark}
              compact={compact}
              accent={accent}
              index={index}
            />
          );
        case "media":
          return (
            <MediaCard
              card={card}
              isDark={isDark}
              compact={compact}
              accent={accent}
              index={index}
            />
          );
        case "timer":
        case "stopwatch":
          return (
            <TimerCard
              card={card}
              isDark={isDark}
              compact={compact}
              accent={accent}
              index={index}
            />
          );
        case "reminder":
          return (
            <ReminderCard
              card={card}
              isDark={isDark}
              compact={compact}
              accent={accent}
              index={index}
            />
          );
        default:
          return (
            <InteractiveActionCard
              card={card}
              isDark={isDark}
              compact={compact}
              accent={accent}
              index={index}
              onExecuteAction={onExecuteAction}
            />
          );
      }
    };

    return (
      <motion.section
        aria-label="Amigo live activities"
        layout
        className={`relative w-full pointer-events-auto ${
          compact ? "space-y-3" : "mx-auto mt-4 mb-3 max-w-xl space-y-4 z-30"
        }`}
      >
        <AnimatePresence mode="popLayout" initial={false}>
          {cards.map((card, index) => (
            <motion.div
              key={card.id}
              layout
              initial={{ opacity: 0, y: 18, scale: .97 }}
              animate={{ opacity: 1, y: 0, scale: 1 }}
              exit={{ opacity: 0, y: -10, scale: .98 }}
              transition={{ type: "spring", stiffness: 360, damping: 30, mass: .8 }}
            >
              <CardErrorBoundary isDark={isDark}>
                {renderCard(card, index)}
              </CardErrorBoundary>
            </motion.div>
          ))}
        </AnimatePresence>
      </motion.section>
    );
  }
);
ActionCardDeck.displayName = "ActionCardDeck";