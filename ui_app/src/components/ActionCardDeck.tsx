import React, { useState, useEffect, useMemo, useRef } from "react";
import { motion, AnimatePresence } from "motion/react";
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
/*  Shared Fluent Reveal Glassmorphic Card Shell                              */
/* -------------------------------------------------------------------------- */
interface FluidCardShellProps {
  isDark: boolean;
  compact?: boolean;
  accent: string;
  index?: number;
  children: React.ReactNode;
}

const FluidCardShell: React.FC<FluidCardShellProps> = ({
  isDark,
  compact,
  accent,
  index = 0,
  children,
}) => {
  const cardRef = useRef<HTMLDivElement>(null);

  const handleMouseMove = (e: React.MouseEvent<HTMLDivElement>) => {
    const el = cardRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    el.style.setProperty("--mx", `${e.clientX - rect.left}px`);
    el.style.setProperty("--my", `${e.clientY - rect.top}px`);
  };

  return (
    <motion.div
      ref={cardRef}
      onMouseMove={handleMouseMove}
      initial={{ opacity: 0, y: 14, scale: 0.97 }}
      animate={{ opacity: 1, y: 0, scale: 1 }}
      exit={{ opacity: 0, y: -8, scale: 0.97 }}
      whileHover={{ y: -2, scale: 1.005 }}
      transition={{
        ...fluidSpring,
        delay: Math.min(index * 0.05, 0.2),
        opacity: { duration: 0.22, delay: Math.min(index * 0.05, 0.2) },
      }}
      style={{ willChange: "transform, opacity" }}
      className={`group relative overflow-hidden rounded-2xl border backdrop-blur-xl transition-colors duration-300 ${
        compact ? "p-3.5" : "p-4 sm:p-5"
      } ${
        isDark
          ? "bg-gradient-to-br from-white/[0.065] via-white/[0.035] to-white/[0.02] border-white/[0.11] text-slate-100 shadow-[0_14px_44px_rgba(0,0,0,0.5),inset_0_1px_0_rgba(255,255,255,0.08)]"
          : "bg-gradient-to-br from-white/90 via-white/80 to-slate-50/75 border-slate-200/85 text-slate-900 shadow-[0_12px_34px_rgba(15,23,42,0.08),inset_0_1px_0_rgba(255,255,255,0.9)]"
      }`}
    >
      {/* Top specular hairline */}
      <div
        className="pointer-events-none absolute inset-x-6 top-0 h-px opacity-60"
        style={{
          background: `linear-gradient(90deg, transparent, ${accent}88, transparent)`,
        }}
      />

      {/* Zero-rerender Fluent mouse-follow spotlight */}
      <div
        className="pointer-events-none absolute inset-0 opacity-0 group-hover:opacity-100 transition-opacity duration-300"
        style={{
          background: `radial-gradient(240px circle at var(--mx, 50%) var(--my, 50%), ${accent}${
            isDark ? "1c" : "14"
          }, transparent 70%)`,
        }}
      />

      <div className="relative z-10">{children}</div>
    </motion.div>
  );
};

/* -------------------------------------------------------------------------- */
/*  1. Weather Card (Weather-Adaptive Atmospheric Scene & Micro-Animations)   */
/* -------------------------------------------------------------------------- */
type WeatherKind = "sunny" | "partly-cloudy" | "cloudy" | "rain" | "snow" | "thunderstorm" | "fog";

interface WeatherPalette {
  kind: WeatherKind;
  accent: string;
  surfaceDark: string;
  surfaceLight: string;
  orbColor: string;
  iconColor: string;
  Icon: React.ComponentType<{ className?: string }>;
}

const WEATHER_PALETTES: Record<WeatherKind, WeatherPalette> = {
  sunny: {
    kind: "sunny",
    accent: "#fbbf24",
    surfaceDark: "linear-gradient(135deg, rgba(245, 158, 11, 0.24) 0%, rgba(234, 88, 12, 0.12) 42%, rgba(15, 23, 42, 0.88) 100%)",
    surfaceLight: "linear-gradient(135deg, rgba(254, 243, 199, 0.95) 0%, rgba(255, 237, 213, 0.88) 50%, rgba(255, 255, 255, 0.95) 100%)",
    orbColor: "rgba(251, 191, 36, 0.42)",
    iconColor: "#fbbf24",
    Icon: Sun,
  },
  "partly-cloudy": {
    kind: "partly-cloudy",
    accent: "#38bdf8",
    surfaceDark: "linear-gradient(135deg, rgba(56, 189, 248, 0.22) 0%, rgba(251, 191, 36, 0.10) 45%, rgba(15, 23, 42, 0.88) 100%)",
    surfaceLight: "linear-gradient(135deg, rgba(224, 242, 254, 0.95) 0%, rgba(241, 245, 249, 0.92) 100%)",
    orbColor: "rgba(56, 189, 248, 0.35)",
    iconColor: "#38bdf8",
    Icon: Cloud,
  },
  cloudy: {
    kind: "cloudy",
    accent: "#94a3b8",
    surfaceDark: "linear-gradient(135deg, rgba(100, 116, 139, 0.28) 0%, rgba(51, 65, 85, 0.22) 50%, rgba(15, 23, 42, 0.90) 100%)",
    surfaceLight: "linear-gradient(135deg, rgba(226, 232, 240, 0.95) 0%, rgba(241, 245, 249, 0.95) 100%)",
    orbColor: "rgba(148, 163, 184, 0.32)",
    iconColor: "#cbd5e1",
    Icon: Cloud,
  },
  rain: {
    kind: "rain",
    accent: "#38bdf8",
    surfaceDark: "linear-gradient(135deg, rgba(14, 165, 233, 0.26) 0%, rgba(30, 64, 175, 0.22) 48%, rgba(15, 23, 42, 0.92) 100%)",
    surfaceLight: "linear-gradient(135deg, rgba(224, 242, 254, 0.95) 0%, rgba(219, 234, 254, 0.90) 100%)",
    orbColor: "rgba(14, 165, 233, 0.36)",
    iconColor: "#38bdf8",
    Icon: CloudRain,
  },
  snow: {
    kind: "snow",
    accent: "#bae6fd",
    surfaceDark: "linear-gradient(135deg, rgba(186, 230, 253, 0.22) 0%, rgba(99, 102, 241, 0.14) 50%, rgba(15, 23, 42, 0.90) 100%)",
    surfaceLight: "linear-gradient(135deg, rgba(240, 249, 255, 0.98) 0%, rgba(224, 242, 254, 0.92) 100%)",
    orbColor: "rgba(186, 230, 253, 0.36)",
    iconColor: "#bae6fd",
    Icon: CloudSnow,
  },
  thunderstorm: {
    kind: "thunderstorm",
    accent: "#a78bfa",
    surfaceDark: "linear-gradient(135deg, rgba(124, 58, 237, 0.30) 0%, rgba(49, 46, 129, 0.24) 48%, rgba(15, 23, 42, 0.94) 100%)",
    surfaceLight: "linear-gradient(135deg, rgba(237, 233, 254, 0.95) 0%, rgba(224, 231, 255, 0.92) 100%)",
    orbColor: "rgba(167, 139, 250, 0.38)",
    iconColor: "#c4b5fd",
    Icon: CloudLightning,
  },
  fog: {
    kind: "fog",
    accent: "#cbd5e1",
    surfaceDark: "linear-gradient(135deg, rgba(148, 163, 184, 0.24) 0%, rgba(71, 85, 105, 0.20) 50%, rgba(15, 23, 42, 0.90) 100%)",
    surfaceLight: "linear-gradient(135deg, rgba(241, 245, 249, 0.96) 0%, rgba(226, 232, 240, 0.92) 100%)",
    orbColor: "rgba(203, 213, 225, 0.30)",
    iconColor: "#cbd5e1",
    Icon: CloudFog,
  },
};

function resolveWeatherPalette(iconType: string): WeatherPalette {
  const key = iconType.toLowerCase().trim() as WeatherKind;
  if (WEATHER_PALETTES[key]) return WEATHER_PALETTES[key];
  if (key.includes("thunder") || key.includes("storm")) return WEATHER_PALETTES.thunderstorm;
  if (key.includes("rain") || key.includes("drizzle") || key.includes("shower")) return WEATHER_PALETTES.rain;
  if (key.includes("snow") || key.includes("ice")) return WEATHER_PALETTES.snow;
  if (key.includes("fog") || key.includes("mist") || key.includes("haze")) return WEATHER_PALETTES.fog;
  if (key.includes("partly")) return WEATHER_PALETTES["partly-cloudy"];
  if (key.includes("cloud") || key.includes("overcast")) return WEATHER_PALETTES.cloudy;
  return WEATHER_PALETTES.sunny;
}

const RAIN_DROPS = [14, 28, 44, 62, 78, 90];
const SNOW_FLAKES = [12, 26, 40, 56, 72, 86];

const WeatherAtmosphere: React.FC<{ palette: WeatherPalette }> = ({ palette }) => {
  const { kind, orbColor } = palette;
  return (
    <div className="pointer-events-none absolute inset-0 overflow-hidden rounded-2xl">
      {/* Ambient weather glow orb */}
      <motion.div
        className="absolute -right-8 -top-10 h-36 w-36 rounded-full blur-2xl"
        animate={{ scale: [1, 1.14, 1], opacity: [0.55, 0.85, 0.55] }}
        transition={{ duration: 4.5, repeat: Infinity, ease: "easeInOut" }}
        style={{ background: `radial-gradient(circle, ${orbColor}, transparent 70%)` }}
      />

      {/* Rain / Thunderstorm falling streaks */}
      {(kind === "rain" || kind === "thunderstorm") &&
        RAIN_DROPS.map((leftPct, i) => (
          <motion.span
            key={`drop-${i}`}
            className="absolute top-0 w-[1.5px] rounded-full bg-gradient-to-b from-transparent via-sky-300/60 to-sky-200/80"
            style={{ left: `${leftPct}%`, height: 18 + (i % 3) * 6 }}
            initial={{ y: -24, opacity: 0 }}
            animate={{ y: 190, opacity: [0, 0.7, 0] }}
            transition={{
              duration: 0.95 + (i % 3) * 0.22,
              repeat: Infinity,
              delay: i * 0.18,
              ease: "linear",
            }}
          />
        ))}

      {/* Subtle lightning pulse */}
      {kind === "thunderstorm" && (
        <motion.div
          className="absolute inset-0 bg-violet-200/15"
          animate={{ opacity: [0, 0, 0.3, 0, 0.18, 0, 0] }}
          transition={{ duration: 5.5, repeat: Infinity, times: [0, 0.72, 0.74, 0.76, 0.79, 0.82, 1] }}
        />
      )}

      {/* Drifting snow particles */}
      {kind === "snow" &&
        SNOW_FLAKES.map((leftPct, i) => (
          <motion.span
            key={`flake-${i}`}
            className="absolute top-0 h-1.5 w-1.5 rounded-full bg-cyan-100/80 shadow-[0_0_6px_rgba(165,243,252,0.8)]"
            style={{ left: `${leftPct}%` }}
            initial={{ y: -12, x: 0, opacity: 0 }}
            animate={{ y: 185, x: [0, i % 2 === 0 ? 10 : -10, 0], opacity: [0, 0.85, 0] }}
            transition={{
              duration: 3.2 + (i % 3) * 0.7,
              repeat: Infinity,
              delay: i * 0.45,
              ease: "easeInOut",
            }}
          />
        ))}

      {/* Soft fog / cloud mist drift */}
      {(kind === "fog" || kind === "cloudy" || kind === "partly-cloudy") && (
        <motion.div
          className="absolute inset-x-0 bottom-0 h-16 opacity-20 blur-xl"
          animate={{ x: ["-8%", "8%", "-8%"] }}
          transition={{ duration: 9, repeat: Infinity, ease: "easeInOut" }}
          style={{
            background: "linear-gradient(90deg, transparent, rgba(226,232,240,0.45), transparent)",
          }}
        />
      )}
    </div>
  );
};

const WeatherCard: React.FC<{
  card: ActionCardItem;
  isDark: boolean;
  compact?: boolean;
  index: number;
}> = ({ card, isDark, compact, index }) => {
  const [unit, setUnit] = useState<"C" | "F">("C");
  const p = card.payload || {};
  const minCNum = Number(p.min_c);
  const maxCNum = Number(p.max_c);
  const hasRange = Number.isFinite(minCNum) && Number.isFinite(maxCNum) && maxCNum >= minCNum;

  const toDisp = (cVal: any) => {
    const n = Number(cVal);
    if (!Number.isFinite(n)) return "--";
    return unit === "C" ? String(Math.round(n)) : String(Math.round((n * 9) / 5 + 32));
  };

  const temp = unit === "C" ? (p.temp_c ?? p.temperature ?? "--") : (p.temp_f ?? toDisp(p.temp_c));
  const feels = toDisp(p.feels_like_c ?? p.temp_c ?? p.temperature);
  const condition = String(p.condition || card.subtitle || "Clear");
  const city = String(p.city || card.title || "Local Weather");
  const humidity = p.humidity ?? "--";
  const wind = p.wind_kmph ?? p.wind_speed ?? "--";
  const uv = p.uv_index ?? "0";
  const iconType = String(p.icon_type || condition).toLowerCase();

  const palette = useMemo(() => resolveWeatherPalette(iconType), [iconType]);
  const WeatherIcon = palette.Icon;

  return (
    <motion.div
      initial={{ opacity: 0, y: 14, scale: 0.97 }}
      animate={{ opacity: 1, y: 0, scale: 1 }}
      exit={{ opacity: 0, y: -8, scale: 0.97 }}
      whileHover={{ y: -2, scale: 1.005 }}
      transition={{
        ...fluidSpring,
        delay: Math.min(index * 0.05, 0.2),
        opacity: { duration: 0.22 },
      }}
      style={{ background: isDark ? palette.surfaceDark : palette.surfaceLight, willChange: "transform, opacity" }}
      className={`relative overflow-hidden rounded-2xl border backdrop-blur-xl ${
        compact ? "p-4" : "p-5"
      } ${
        isDark
          ? "border-white/[0.14] text-slate-100 shadow-[0_18px_48px_rgba(0,0,0,0.52),inset_0_1px_0_rgba(255,255,255,0.12)]"
          : "border-slate-200/90 text-slate-900 shadow-[0_14px_36px_rgba(15,23,42,0.10),inset_0_1px_0_rgba(255,255,255,0.9)]"
      }`}
    >
      <WeatherAtmosphere palette={palette} />

      {/* Header Row */}
      <div className="relative z-10 flex items-center justify-between gap-4">
        <div className="flex items-center gap-3.5 min-w-0 flex-1">
          {/* Clean Animated Weather Icon */}
          <motion.div
            animate={
              palette.kind === "sunny"
                ? { rotate: [0, 8, -8, 0], scale: [1, 1.06, 1] }
                : { y: [0, -3, 0] }
            }
            transition={{ duration: 4, repeat: Infinity, ease: "easeInOut" }}
            className="relative flex h-12 w-12 shrink-0 items-center justify-center rounded-2xl border border-white/15 bg-white/[0.07] shadow-inner"
          >
            <div
              className="pointer-events-none absolute inset-0 rounded-2xl opacity-45 blur-md"
              style={{ backgroundColor: palette.orbColor }}
            />
            <span className="relative" style={{ color: isDark ? palette.iconColor : palette.accent }}>
              <WeatherIcon className="h-6 w-6" />
            </span>
          </motion.div>

          <div className="min-w-0">
            <div className="flex items-center gap-2 flex-wrap">
              <h4 className="text-lg font-semibold tracking-tight truncate">{city}</h4>
              <span
                className={`rounded-full px-2.5 py-0.5 text-[11px] font-medium border ${
                  isDark
                    ? "bg-white/[0.08] border-white/[0.1] text-slate-200"
                    : "bg-white/80 border-slate-200 text-slate-700"
                }`}
              >
                {condition}
              </span>
            </div>
            <p className={`text-xs mt-0.5 tabular-nums ${isDark ? "text-slate-300/80" : "text-slate-600"}`}>
              {hasRange ? `High ${toDisp(maxCNum)}° · Low ${toDisp(minCNum)}°` : "Current conditions"}
            </p>
          </div>
        </div>

        {/* Right-aligned Temperature Toggle (with safe padding so nothing clips) */}
        <motion.button
          type="button"
          whileHover={{ scale: 1.05 }}
          whileTap={{ scale: 0.95 }}
          onClick={() => {
            sfx.playClick?.();
            setUnit((u) => (u === "C" ? "F" : "C"));
          }}
          className="shrink-0 px-1 text-right cursor-pointer select-none"
          title="Click to toggle °C / °F"
        >
          <AnimatePresence mode="wait">
            <motion.div
              key={`${temp}-${unit}`}
              initial={{ opacity: 0, y: -6 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: 6 }}
              transition={{ duration: 0.16 }}
              className="flex items-baseline justify-end whitespace-nowrap tabular-nums"
            >
              <span className="text-3xl sm:text-4xl font-semibold tracking-tight leading-none">{temp}°</span>
              <span className="text-base sm:text-lg font-medium opacity-75 ml-0.5">{unit}</span>
            </motion.div>
          </AnimatePresence>
        </motion.button>
      </div>

      {/* Clean Minimal Footer Metrics */}
      <div
        className={`relative z-10 mt-4 pt-3.5 border-t grid grid-cols-3 gap-3 ${
          isDark ? "border-white/[0.1]" : "border-slate-900/[0.08]"
        }`}
      >
        <div>
          <div className={`flex items-center gap-1.5 text-[11px] ${isDark ? "text-slate-300/75" : "text-slate-500"}`}>
            <Thermometer className="h-3.5 w-3.5" style={{ color: palette.accent }} />
            <span>Feels like</span>
          </div>
          <div className="mt-0.5 text-sm font-semibold tabular-nums">{feels}°{unit}</div>
        </div>

        <div>
          <div className={`flex items-center gap-1.5 text-[11px] ${isDark ? "text-slate-300/75" : "text-slate-500"}`}>
            <Droplets className="h-3.5 w-3.5 text-sky-400" />
            <span>Humidity</span>
          </div>
          <div className="mt-0.5 text-sm font-semibold tabular-nums">{humidity}%</div>
        </div>

        <div>
          <div className={`flex items-center gap-1.5 text-[11px] ${isDark ? "text-slate-300/75" : "text-slate-500"}`}>
            <Wind className="h-3.5 w-3.5 text-teal-400" />
            <span>Wind{Number(uv) > 0 ? " · UV" : ""}</span>
          </div>
          <div className="mt-0.5 text-sm font-semibold tabular-nums truncate">
            {wind} km/h{Number(uv) > 0 ? ` · ${uv}` : ""}
          </div>
        </div>
      </div>
    </motion.div>
  );
};

/* -------------------------------------------------------------------------- */
/*  2. Stock Quote Card with Interactive Sparkline & Range Switcher           */
/* -------------------------------------------------------------------------- */
const STOCK_RANGES = [
  { key: "1d", label: "1D" },
  { key: "5d", label: "5D" },
  { key: "1mo", label: "1M" },
  { key: "6mo", label: "6M" },
  { key: "1y", label: "1Y" },
] as const;

function formatCompactVolume(vol: any): string {
  const n = Number(vol);
  if (!Number.isFinite(n) || n <= 0) return "--";
  if (n >= 1e9) return `${(n / 1e9).toFixed(2)}B`;
  if (n >= 1e6) return `${(n / 1e6).toFixed(2)}M`;
  if (n >= 1e3) return `${(n / 1e3).toFixed(1)}K`;
  return String(Math.round(n));
}

const StockCard: React.FC<{
  card: ActionCardItem;
  isDark: boolean;
  compact?: boolean;
  accent: string;
  index: number;
}> = ({ card, isDark, compact, index }) => {
  const [quote, setQuote] = useState<Record<string, any>>(card.payload || {});
  const [activeRange, setActiveRange] = useState<string>("1d");
  const [loadingRange, setLoadingRange] = useState<boolean>(false);
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);
  const svgWrapRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    setQuote(card.payload || {});
    setActiveRange("1d");
    setHoverIdx(null);
  }, [card.id, card.payload]);

  const symbol = String(quote.symbol || card.subtitle || "STOCK");
  const name = String(quote.name || card.title || symbol);
  const livePrice = Number(quote.price ?? 0);
  const prevClose = Number(quote.previous_close);
  const currency = String(quote.currency || "USD");

  const history: number[] = Array.isArray(quote.history)
    ? quote.history.map(Number).filter((n) => Number.isFinite(n))
    : [];
  const timestamps: string[] = Array.isArray(quote.timestamps) ? quote.timestamps.map(String) : [];

  const handleRangeChange = async (rangeKey: string) => {
    if (rangeKey === activeRange || loadingRange) return;
    sfx.playClick?.();
    setActiveRange(rangeKey);
    setHoverIdx(null);
    setLoadingRange(true);
    try {
      const res = await fetch(
        `${runtimeConfig.apiBaseUrl}/api/stock?symbol=${encodeURIComponent(symbol)}&range=${encodeURIComponent(rangeKey)}`
      );
      if (res.ok) {
        const data = await res.json();
        if (data && !data.error) {
          setQuote((prev) => ({ ...prev, ...data }));
        }
      }
    } catch {
      // Keep current quote if network fails
    } finally {
      setLoadingRange(false);
    }
  };

  // Compute displayed price & change (reflects hovered point when scrubbing)
  const isScrubbing = hoverIdx !== null && hoverIdx >= 0 && hoverIdx < history.length;
  const displayPrice = isScrubbing ? history[hoverIdx] : livePrice;
  const baseRef = activeRange === "1d" && Number.isFinite(prevClose) && prevClose > 0 ? prevClose : history[0];
  const displayChange =
    isScrubbing && Number.isFinite(baseRef) && baseRef > 0
      ? displayPrice - baseRef
      : Number(quote.change ?? 0);
  const displayChangePct =
    isScrubbing && Number.isFinite(baseRef) && baseRef > 0
      ? ((displayPrice - baseRef) / baseRef) * 100
      : Number(quote.change_pct ?? 0);
  const isUp = displayChange >= 0;
  const strokeColor = isUp ? "#34d399" : "#fb7185";

  const sparkline = useMemo(() => {
    if (history.length < 2) return null;
    const vals = Number.isFinite(prevClose) && activeRange === "1d" ? [...history, prevClose] : history;
    const min = Math.min(...vals);
    const max = Math.max(...vals);
    const span = max - min || 1;
    const w = 280;
    const h = 64;
    const padY = 6;
    const coords = history.map((v, i) => ({
      x: (i / (history.length - 1)) * w,
      y: h - padY - ((v - min) / span) * (h - padY * 2),
    }));
    const pts = coords.map((c) => `${c.x.toFixed(1)},${c.y.toFixed(1)}`);
    const linePath = `M ${pts.join(" L ")}`;
    const areaPath = `${linePath} L ${w},${h} L 0,${h} Z`;
    const last = coords[coords.length - 1];
    const prevY =
      Number.isFinite(prevClose) && activeRange === "1d"
        ? h - padY - ((prevClose - min) / span) * (h - padY * 2)
        : null;
    return { linePath, areaPath, w, h, coords, last, prevY };
  }, [history, prevClose, activeRange]);

  const handleScrub = (clientX: number) => {
    if (!svgWrapRef.current || history.length < 2) return;
    const rect = svgWrapRef.current.getBoundingClientRect();
    const ratio = Math.min(1, Math.max(0, (clientX - rect.left) / (rect.width || 1)));
    const idx = Math.round(ratio * (history.length - 1));
    setHoverIdx(idx);
  };

  const activePoint = isScrubbing && sparkline ? sparkline.coords[hoverIdx] : sparkline?.last;
  const hoverLabel = isScrubbing && timestamps[hoverIdx] ? timestamps[hoverIdx] : quote.as_of ? `As of ${quote.as_of}` : "";
  const quoteUrl = card.url || quote.url;

  return (
    <FluidCardShell isDark={isDark} compact={compact} accent={strokeColor} index={index}>
      {/* Top Header */}
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <span
              className={`rounded-md px-2 py-0.5 text-[11px] font-bold tracking-wider ${
                isDark ? "bg-white/[0.12] text-white" : "bg-slate-900 text-white"
              }`}
            >
              {symbol}
            </span>
            {quote.exchange && (
              <span className={`text-[10px] font-medium truncate ${isDark ? "text-slate-400" : "text-slate-500"}`}>
                {quote.exchange}
              </span>
            )}
          </div>
          <h4 className="mt-1 text-sm font-medium truncate max-w-[210px]">{name}</h4>
        </div>

        <div className="text-right shrink-0">
          <div className="text-xl sm:text-2xl font-semibold tabular-nums leading-tight">
            {displayPrice.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}{" "}
            <span className={`text-xs font-normal ${isDark ? "text-slate-400" : "text-slate-500"}`}>{currency}</span>
          </div>
          <motion.div
            initial={{ opacity: 0, scale: 0.9 }}
            animate={{ opacity: 1, scale: 1 }}
            transition={popSpring}
            className={`mt-0.5 inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium tabular-nums ${
              isUp
                ? isDark
                  ? "bg-emerald-500/15 text-emerald-300"
                  : "bg-emerald-50 text-emerald-700"
                : isDark
                  ? "bg-rose-500/15 text-rose-300"
                  : "bg-rose-50 text-rose-700"
            }`}
          >
            {isUp ? <TrendingUp className="h-3 w-3" /> : <TrendingDown className="h-3 w-3" />}
            <span>
              {isUp ? "+" : ""}
              {displayChange.toFixed(2)} ({isUp ? "+" : ""}
              {displayChangePct.toFixed(2)}%)
            </span>
          </motion.div>
        </div>
      </div>

      {/* Range Switcher + Timestamp */}
      <div className="mt-3 flex items-center justify-between gap-2">
        <div
          className={`inline-flex items-center rounded-lg p-0.5 border ${
            isDark ? "bg-white/[0.04] border-white/[0.07]" : "bg-slate-100/80 border-slate-200/80"
          }`}
        >
          {STOCK_RANGES.map((r) => {
            const active = activeRange === r.key;
            return (
              <button
                key={r.key}
                type="button"
                onClick={() => handleRangeChange(r.key)}
                className={`relative rounded-md px-2 py-0.5 text-[10px] font-semibold transition-colors cursor-pointer ${
                  active
                    ? isDark
                      ? "bg-white/[0.14] text-white"
                      : "bg-white text-slate-900 shadow-xs"
                    : isDark
                      ? "text-slate-400 hover:text-slate-200"
                      : "text-slate-500 hover:text-slate-800"
                }`}
              >
                {r.label}
              </button>
            );
          })}
        </div>

        <span className={`text-[10.5px] tabular-nums truncate ${isDark ? "text-slate-400" : "text-slate-500"}`}>
          {loadingRange ? "Updating..." : hoverLabel}
        </span>
      </div>

      {/* Interactive Scrubbing Sparkline */}
      {sparkline && (
        <div
          ref={svgWrapRef}
          onMouseMove={(e) => handleScrub(e.clientX)}
          onMouseLeave={() => setHoverIdx(null)}
          onTouchMove={(e) => e.touches[0] && handleScrub(e.touches[0].clientX)}
          onTouchEnd={() => setHoverIdx(null)}
          className={`mt-2 w-full cursor-crosshair select-none transition-opacity duration-200 ${
            loadingRange ? "opacity-45" : "opacity-100"
          }`}
        >
          <svg viewBox={`0 0 ${sparkline.w} ${sparkline.h}`} className="w-full h-16 overflow-visible">
            <defs>
              <linearGradient id={`stock-grad-${card.id}`} x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor={strokeColor} stopOpacity="0.32" />
                <stop offset="100%" stopColor={strokeColor} stopOpacity="0.0" />
              </linearGradient>
            </defs>

            {/* Previous close dashed reference line */}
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
              fill={`url(#stock-grad-${card.id})`}
              initial={{ opacity: 0 }}
              animate={{ opacity: 1 }}
              transition={{ duration: 0.4 }}
            />
            <motion.path
              key={`line-${activeRange}-${history.length}`}
              d={sparkline.linePath}
              fill="none"
              stroke={strokeColor}
              strokeWidth="2"
              strokeLinecap="round"
              initial={{ pathLength: 0 }}
              animate={{ pathLength: 1 }}
              transition={{ duration: 0.7, ease: "easeOut" }}
            />

            {/* Hover crosshair */}
            {isScrubbing && activePoint && (
              <line
                x1={activePoint.x}
                y1={0}
                x2={activePoint.x}
                y2={sparkline.h}
                stroke={isDark ? "rgba(255,255,255,0.28)" : "rgba(15,23,42,0.25)"}
                strokeWidth="1"
                strokeDasharray="2 2"
              />
            )}

            {/* Active / Live endpoint dot */}
            {activePoint && (
              <>
                <circle cx={activePoint.x} cy={activePoint.y} r="5.5" fill={strokeColor} fillOpacity="0.22" />
                <circle cx={activePoint.x} cy={activePoint.y} r="3" fill={strokeColor} />
              </>
            )}
          </svg>
        </div>
      )}

      {/* Footer Market Metrics + Chart Link */}
      <div
        className={`mt-2.5 pt-2.5 border-t flex items-center justify-between gap-3 text-[11px] ${
          isDark ? "border-white/[0.08]" : "border-slate-200/80"
        }`}
      >
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1 tabular-nums">
          {quote.day_low != null && quote.day_high != null && (
            <div>
              <span className={isDark ? "text-slate-400" : "text-slate-500"}>Day </span>
              <span className="font-medium">
                {Number(quote.day_low).toFixed(2)}–{Number(quote.day_high).toFixed(2)}
              </span>
            </div>
          )}
          {quote.fifty_two_week_low != null && quote.fifty_two_week_high != null && (
            <div className="hidden sm:block">
              <span className={isDark ? "text-slate-400" : "text-slate-500"}>52W </span>
              <span className="font-medium">
                {Number(quote.fifty_two_week_low).toFixed(0)}–{Number(quote.fifty_two_week_high).toFixed(0)}
              </span>
            </div>
          )}
          {quote.volume != null && Number(quote.volume) > 0 && (
            <div>
              <span className={isDark ? "text-slate-400" : "text-slate-500"}>Vol </span>
              <span className="font-medium">{formatCompactVolume(quote.volume)}</span>
            </div>
          )}
        </div>

        {quoteUrl && (
          <motion.a
            whileHover={{ x: 2 }}
            href={quoteUrl}
            target="_blank"
            rel="noopener noreferrer"
            className={`inline-flex items-center gap-1 font-medium shrink-0 hover:underline ${
              isDark ? "text-sky-300" : "text-sky-600"
            }`}
          >
            <span>Chart</span>
            <ExternalLink className="h-3 w-3" />
          </motion.a>
        )}
      </div>
    </FluidCardShell>
  );
};

/* -------------------------------------------------------------------------- */
/*  3. Interactive Media Player Card                                          */
/* -------------------------------------------------------------------------- */
function extractYouTubeId(url?: string): string | null {
  if (!url) return null;
  try {
    const u = new URL(url);
    if (u.hostname.includes("youtu.be")) {
      return u.pathname.replace(/^\//, "").split("/")[0] || null;
    }
    if (u.hostname.includes("youtube.com")) {
      return u.searchParams.get("v") || null;
    }
  } catch {
    return null;
  }
  return null;
}

const MediaCard: React.FC<{
  card: ActionCardItem;
  isDark: boolean;
  compact?: boolean;
  accent: string;
  index: number;
}> = ({ card, isDark, compact, accent, index }) => {
  const p = card.payload || {};
  const [status, setStatus] = useState<string>(String(p.status || "playing").toLowerCase());
  const [volume, setVolume] = useState<number>(Number(p.volume ?? 50));
  const [prevVolume, setPrevVolume] = useState<number>(50);
  const [thumbFailed, setThumbFailed] = useState<boolean>(false);
  const volBarRef = useRef<HTMLDivElement>(null);

  const isPlaying = status === "playing";
  const mediaUrl = card.url || p.url;
  const ytId = useMemo(() => extractYouTubeId(mediaUrl), [mediaUrl]);
  const thumbUrl = ytId && !thumbFailed ? `https://i.ytimg.com/vi/${ytId}/hqdefault.jpg` : null;

  useEffect(() => {
    setThumbFailed(false);
  }, [mediaUrl]);

  const sendMediaAction = async (action: string, extra?: Record<string, any>) => {
    sfx.playClick?.();
    if (action === "play_pause") {
      setStatus((s) => (s === "playing" ? "paused" : "playing"));
    }
    try {
      await fetch(`${runtimeConfig.apiBaseUrl}/api/media/control`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action, ...extra }),
      });
    } catch {
      // Non-fatal optimistic UI
    }
  };

  const applyVolumeFromClientX = (clientX: number, commit = false) => {
    const el = volBarRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    const pct = Math.round(Math.min(100, Math.max(0, ((clientX - rect.left) / (rect.width || 1)) * 100)));
    setVolume(pct);
    if (commit) {
      sendMediaAction("volume", { level: pct });
    }
  };

  const toggleMute = () => {
    if (volume > 0) {
      setPrevVolume(volume);
      setVolume(0);
      sendMediaAction("volume", { level: 0 });
    } else {
      const restore = prevVolume > 0 ? prevVolume : 50;
      setVolume(restore);
      sendMediaAction("volume", { level: restore });
    }
  };

  return (
    <FluidCardShell isDark={isDark} compact={compact} accent={accent} index={index}>
      {/* Subtle ambient artwork glow */}
      <motion.div
        className="pointer-events-none absolute -left-8 -top-8 h-36 w-36 rounded-full blur-2xl"
        animate={isPlaying ? { opacity: [0.22, 0.38, 0.22], scale: [1, 1.08, 1] } : { opacity: 0.12, scale: 1 }}
        transition={{ duration: 3, repeat: isPlaying ? Infinity : 0, ease: "easeInOut" }}
        style={{ background: `radial-gradient(circle, ${accent}, transparent 70%)` }}
      />

      <div className="relative flex items-center justify-between gap-3.5">
        {/* Left: Artwork / Spinning Vinyl + Track Metadata */}
        <div className="flex items-center gap-3.5 min-w-0 flex-1">
          <div className="relative h-14 w-14 shrink-0">
            {thumbUrl ? (
              <div className="relative h-14 w-14 overflow-hidden rounded-xl border border-white/15 shadow-lg">
                <img
                  src={thumbUrl}
                  alt={p.title || card.title}
                  onError={() => setThumbFailed(true)}
                  className="h-full w-full object-cover"
                />
                <div className="absolute inset-0 bg-gradient-to-t from-black/50 via-transparent to-transparent" />
                <div className="absolute bottom-1.5 left-1.5 flex items-end gap-0.5 h-3">
                  {[0.55, 1, 0.7, 0.9].map((h, i) => (
                    <motion.span
                      key={i}
                      className="w-0.5 rounded-full bg-white"
                      animate={isPlaying ? { height: ["30%", `${Math.round(h * 100)}%`, "35%"] } : { height: "30%" }}
                      transition={{ duration: 0.6 + i * 0.12, repeat: isPlaying ? Infinity : 0, ease: "easeInOut" }}
                    />
                  ))}
                </div>
              </div>
            ) : (
              <motion.div
                animate={isPlaying ? { rotate: 360 } : { rotate: 0 }}
                transition={{ duration: 7, repeat: isPlaying ? Infinity : 0, ease: "linear" }}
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

          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-2">
              <span
                className={`inline-flex items-center gap-1.5 rounded-full px-2 py-0.5 text-[10px] font-semibold border ${
                  isDark ? "bg-white/[0.07] border-white/[0.08] text-slate-200" : "bg-slate-100 border-slate-200 text-slate-700"
                }`}
              >
                <span
                  className={`h-1.5 w-1.5 rounded-full ${isPlaying ? "animate-pulse" : ""}`}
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
            <h4 className="mt-1 text-sm sm:text-[15px] font-semibold truncate">{p.title || card.title}</h4>
            <p className={`text-xs truncate ${isDark ? "text-slate-400" : "text-slate-500"}`}>
              {p.artist || card.subtitle || "Amigo Media"}
            </p>
          </div>
        </div>

        {/* Right: High-Contrast Transport Controls */}
        <div className="flex items-center gap-1 shrink-0">
          <motion.button
            type="button"
            whileHover={{ scale: 1.1 }}
            whileTap={{ scale: 0.9 }}
            onClick={() => sendMediaAction("prev")}
            className={`p-2 rounded-full transition-colors cursor-pointer ${
              isDark ? "hover:bg-white/10 text-slate-300" : "hover:bg-slate-100 text-slate-700"
            }`}
            title="Previous track"
          >
            <SkipBack className="h-4 w-4" />
          </motion.button>
          <motion.button
            type="button"
            whileHover={{ scale: 1.07 }}
            whileTap={{ scale: 0.92 }}
            onClick={() => sendMediaAction("play_pause")}
            className={`flex h-10 w-10 items-center justify-center rounded-full shadow-lg cursor-pointer ${
              isDark ? "bg-white text-slate-950 hover:bg-slate-100" : "bg-slate-900 text-white hover:bg-slate-800"
            }`}
            title={isPlaying ? "Pause" : "Play"}
          >
            <AnimatePresence mode="wait">
              <motion.span
                key={isPlaying ? "pause" : "play"}
                initial={{ scale: 0.65, opacity: 0 }}
                animate={{ scale: 1, opacity: 1 }}
                exit={{ scale: 0.65, opacity: 0 }}
                transition={{ duration: 0.14 }}
                className="flex items-center justify-center"
              >
                {isPlaying ? <Pause className="h-4 w-4 fill-current" /> : <Play className="h-4 w-4 fill-current ml-0.5" />}
              </motion.span>
            </AnimatePresence>
          </motion.button>
          <motion.button
            type="button"
            whileHover={{ scale: 1.1 }}
            whileTap={{ scale: 0.9 }}
            onClick={() => sendMediaAction("next")}
            className={`p-2 rounded-full transition-colors cursor-pointer ${
              isDark ? "hover:bg-white/10 text-slate-300" : "hover:bg-slate-100 text-slate-700"
            }`}
            title="Next track"
          >
            <SkipForward className="h-4 w-4" />
          </motion.button>
        </div>
      </div>

      {/* Custom Sleek Volume Bar + Mute Toggle */}
      <div className="relative mt-3.5 flex items-center gap-2.5">
        <button
          type="button"
          onClick={toggleMute}
          className={`p-1 rounded-md transition-colors cursor-pointer ${
            isDark ? "text-slate-400 hover:text-white hover:bg-white/10" : "text-slate-500 hover:text-slate-900 hover:bg-slate-100"
          }`}
          title={volume === 0 ? "Unmute" : "Mute"}
        >
          {volume === 0 ? <VolumeX className="h-3.5 w-3.5 text-rose-400" /> : <Volume2 className="h-3.5 w-3.5" />}
        </button>

        <div
          ref={volBarRef}
          onClick={(e) => applyVolumeFromClientX(e.clientX, true)}
          onMouseMove={(e) => {
            if (e.buttons === 1) applyVolumeFromClientX(e.clientX, false);
          }}
          onMouseUp={(e) => applyVolumeFromClientX(e.clientX, true)}
          className={`group/vol relative h-2 flex-1 cursor-pointer rounded-full flex items-center ${
            isDark ? "bg-white/10" : "bg-slate-200"
          }`}
          role="slider"
          aria-label="Volume"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={volume}
        >
          <div
            className="h-full rounded-full transition-[width] duration-75"
            style={{ width: `${volume}%`, backgroundColor: accent }}
          />
          <div
            className="absolute top-1/2 -translate-x-1/2 -translate-y-1/2 h-3.5 w-3.5 rounded-full bg-white shadow-md transition-transform group-hover/vol:scale-125"
            style={{ left: `${volume}%` }}
          />
        </div>

        <span className={`text-[11px] font-medium tabular-nums w-8 text-right ${isDark ? "text-slate-400" : "text-slate-500"}`}>
          {volume}%
        </span>
      </div>
    </FluidCardShell>
  );
};

/* -------------------------------------------------------------------------- */
/*  4. Live Timer / Stopwatch Card                                            */
/* -------------------------------------------------------------------------- */
const TimerCard: React.FC<{
  card: ActionCardItem;
  isDark: boolean;
  compact?: boolean;
  accent: string;
  index: number;
}> = ({ card, isDark, compact, accent, index }) => {
  const isStopwatch = card.type === "stopwatch";
  const initialSeconds = Math.max(0, Number(card.payload?.seconds ?? card.payload?.duration_seconds ?? 0));
  const [secondsLeft, setSecondsLeft] = useState<number>(isStopwatch ? 0 : initialSeconds);
  const [running, setRunning] = useState<boolean>(true);

  useEffect(() => {
    if (!running) return;
    const id = window.setInterval(() => {
      setSecondsLeft((prev) => {
        if (isStopwatch) return prev + 1;
        if (prev <= 1) {
          setRunning(false);
          return 0;
        }
        return prev - 1;
      });
    }, 1000);
    return () => window.clearInterval(id);
  }, [running, isStopwatch]);

  const mins = Math.floor(secondsLeft / 60);
  const secs = secondsLeft % 60;
  const formatted = `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
  const pct = !isStopwatch && initialSeconds > 0 ? Math.max(0, (secondsLeft / initialSeconds) * 100) : 100;
  const radius = 16;
  const circumference = 2 * Math.PI * radius;
  const dashOffset = circumference * (1 - pct / 100);

  return (
    <FluidCardShell isDark={isDark} compact={compact} accent={accent} index={index}>
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-3">
          <div className="relative flex h-10 w-10 items-center justify-center">
            <svg className="h-10 w-10 -rotate-90" viewBox="0 0 40 40">
              <circle
                cx="20"
                cy="20"
                r={radius}
                fill="none"
                stroke={isDark ? "rgba(255,255,255,0.1)" : "rgba(15,23,42,0.1)"}
                strokeWidth="2.5"
              />
              <motion.circle
                cx="20"
                cy="20"
                r={radius}
                fill="none"
                stroke={accent}
                strokeWidth="2.5"
                strokeLinecap="round"
                strokeDasharray={circumference}
                animate={{ strokeDashoffset: dashOffset }}
                transition={{ duration: 0.6, ease: "easeOut" }}
              />
            </svg>
            <TimerIcon className="absolute h-4 w-4" style={{ color: accent }} />
          </div>
          <div>
            <h4 className="text-sm font-semibold">{card.title}</h4>
            <p className={`text-xs ${isDark ? "text-slate-400" : "text-slate-500"}`}>
              {isStopwatch ? (running ? "Running" : "Paused") : secondsLeft === 0 ? "Time's up!" : "Counting down"}
            </p>
          </div>
        </div>

        <div className="flex items-center gap-2">
          <motion.span
            animate={!isStopwatch && secondsLeft === 0 ? { scale: [1, 1.08, 1] } : {}}
            transition={{ duration: 0.8, repeat: Infinity }}
            className="text-2xl font-mono font-semibold tabular-nums tracking-tight"
          >
            {formatted}
          </motion.span>
          <motion.button
            type="button"
            whileHover={{ scale: 1.08 }}
            whileTap={{ scale: 0.9 }}
            onClick={() => {
              sfx.playClick?.();
              setRunning((r) => !r);
            }}
            className="flex h-8 w-8 items-center justify-center rounded-lg text-white"
            style={{ backgroundColor: accent }}
            title={running ? "Pause" : "Resume"}
          >
            {running ? <Pause className="h-3.5 w-3.5" /> : <Play className="h-3.5 w-3.5 ml-0.5" />}
          </motion.button>
          <motion.button
            type="button"
            whileHover={{ rotate: -45, scale: 1.06 }}
            whileTap={{ scale: 0.9 }}
            onClick={() => {
              sfx.playClick?.();
              setSecondsLeft(isStopwatch ? 0 : initialSeconds);
              setRunning(false);
            }}
            className={`flex h-8 w-8 items-center justify-center rounded-lg border ${
              isDark ? "border-white/10 hover:bg-white/10" : "border-slate-200 hover:bg-slate-100"
            }`}
            title="Reset"
          >
            <RotateCcw className="h-3.5 w-3.5" />
          </motion.button>
        </div>
      </div>

      {!isStopwatch && initialSeconds > 0 && (
        <div className={`mt-3 h-1.5 w-full overflow-hidden rounded-full ${isDark ? "bg-white/10" : "bg-slate-200"}`}>
          <motion.div
            className="h-full rounded-full"
            animate={{ width: `${pct}%` }}
            transition={{ duration: 0.6, ease: "easeOut" }}
            style={{ backgroundColor: accent }}
          />
        </div>
      )}
    </FluidCardShell>
  );
};

/* -------------------------------------------------------------------------- */
/*  5. Reminders Card                                                         */
/* -------------------------------------------------------------------------- */
const ReminderCard: React.FC<{
  card: ActionCardItem;
  isDark: boolean;
  compact?: boolean;
  accent: string;
  index: number;
}> = ({ card, isDark, compact, accent, index }) => {
  const reminders: any[] = Array.isArray(card.payload?.reminders) ? card.payload.reminders : [];

  return (
    <FluidCardShell isDark={isDark} compact={compact} accent={accent} index={index}>
      <div className="flex items-center justify-between gap-2 mb-2.5">
        <div className="flex items-center gap-2">
          <motion.div
            animate={{ rotate: [0, -10, 10, -6, 6, 0] }}
            transition={{ duration: 1.2, delay: 0.3 }}
          >
            <Bell className="h-4 w-4" style={{ color: accent }} />
          </motion.div>
          <h4 className="text-sm font-semibold">{card.title}</h4>
        </div>
        <span
          className={`rounded-full px-2 py-0.5 text-[10px] font-medium ${
            isDark ? "bg-white/[0.08] text-slate-300" : "bg-slate-100 text-slate-600"
          }`}
        >
          {reminders.length} active
        </span>
      </div>

      {reminders.length === 0 ? (
        <p className={`text-xs ${isDark ? "text-slate-400" : "text-slate-500"}`}>
          {card.subtitle || "No active reminders."}
        </p>
      ) : (
        <div className="space-y-1.5 max-h-40 overflow-y-auto pr-1">
          {reminders.slice(0, 5).map((rem: any, idx: number) => (
            <motion.div
              key={rem.id || idx}
              initial={{ opacity: 0, x: -10 }}
              animate={{ opacity: 1, x: 0 }}
              transition={{ ...fluidSpring, delay: 0.06 + idx * 0.05 }}
              whileHover={{ x: 2 }}
              className={`flex items-center justify-between gap-2 rounded-xl px-3 py-2 text-xs border ${
                isDark ? "bg-white/[0.03] border-white/[0.06]" : "bg-slate-50 border-slate-200/70"
              }`}
            >
              <span className="truncate font-medium">{rem.message || rem.text || rem.title || "Reminder"}</span>
              {(rem.time_str || rem.trigger_at || rem.time) && (
                <span className={`shrink-0 text-[11px] tabular-nums ${isDark ? "text-slate-400" : "text-slate-500"}`}>
                  {rem.time_str || rem.time || rem.trigger_at}
                </span>
              )}
            </motion.div>
          ))}
        </div>
      )}
    </FluidCardShell>
  );
};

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
}> = ({ card, isDark, compact, accent, index, onExecuteAction }) => {
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState(false);
  const [copied, setCopied] = useState(false);

  const isConfirm = card.type === "confirmation";
  const isLink = card.type === "link" && Boolean(card.url);

  const hostname = useMemo(() => {
    if (!card.url) return null;
    try {
      return new URL(card.url).hostname.replace(/^www\./, "");
    } catch {
      return null;
    }
  }, [card.url]);

  const handleRun = async () => {
    if (busy || done || !onExecuteAction) return;
    sfx.playClick?.();
    setBusy(true);
    try {
      await onExecuteAction(card);
      setDone(true);
    } finally {
      setBusy(false);
    }
  };

  return (
    <FluidCardShell
      isDark={isDark}
      compact={compact}
      accent={isConfirm ? "#f59e0b" : done ? "#10b981" : accent}
      index={index}
    >
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-3 min-w-0">
          <motion.div
            whileHover={{ rotate: [0, -6, 6, 0] }}
            transition={{ duration: 0.35 }}
            className={`flex h-10 w-10 shrink-0 items-center justify-center rounded-xl border ${
              isConfirm
                ? isDark
                  ? "bg-amber-500/15 border-amber-400/25 text-amber-300"
                  : "bg-amber-50 border-amber-200 text-amber-600"
                : isDark
                  ? "bg-white/[0.07] border-white/10"
                  : "bg-slate-100 border-slate-200"
            }`}
          >
            {isConfirm ? (
              <ShieldAlert className="h-4 w-4" />
            ) : isLink ? (
              <Link2 className="h-4 w-4" style={{ color: accent }} />
            ) : (
              <Sparkles className="h-4 w-4" style={{ color: accent }} />
            )}
          </motion.div>
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <h4 className="text-sm font-semibold truncate">{card.title}</h4>
              {card.badge && (
                <span
                  className={`rounded-full px-2 py-0.5 text-[10px] font-medium shrink-0 border ${
                    isDark
                      ? "bg-white/[0.07] border-white/[0.08] text-slate-300"
                      : "bg-slate-100 border-slate-200 text-slate-600"
                  }`}
                >
                  {card.badge}
                </span>
              )}
            </div>
            {(hostname || card.subtitle) && (
              <p className={`text-xs truncate mt-0.5 ${isDark ? "text-slate-400" : "text-slate-500"}`}>
                {hostname ? `${hostname} · ${card.subtitle}` : card.subtitle}
              </p>
            )}
          </div>
        </div>

        <div className="flex items-center gap-1.5 shrink-0">
          {isLink && card.url ? (
            <>
              <motion.button
                type="button"
                whileHover={{ scale: 1.07 }}
                whileTap={{ scale: 0.92 }}
                onClick={() => {
                  sfx.playClick?.();
                  navigator.clipboard.writeText(card.url!);
                  setCopied(true);
                  setTimeout(() => setCopied(false), 1800);
                }}
                className={`p-2 rounded-xl border text-xs transition-colors ${
                  isDark
                    ? "border-white/10 hover:bg-white/10 text-slate-300"
                    : "border-slate-200 hover:bg-slate-100 text-slate-600"
                }`}
                title="Copy URL"
              >
                <AnimatePresence mode="wait">
                  <motion.span
                    key={copied ? "copied" : "copy"}
                    initial={{ scale: 0.6, opacity: 0 }}
                    animate={{ scale: 1, opacity: 1 }}
                    exit={{ scale: 0.6, opacity: 0 }}
                    transition={{ duration: 0.14 }}
                    className="flex"
                  >
                    {copied ? <Check className="h-3.5 w-3.5 text-emerald-400" /> : <Copy className="h-3.5 w-3.5" />}
                  </motion.span>
                </AnimatePresence>
              </motion.button>
              <motion.a
                whileHover={{ scale: 1.04 }}
                whileTap={{ scale: 0.94 }}
                href={card.url}
                target="_blank"
                rel="noopener noreferrer"
                className="relative overflow-hidden inline-flex items-center gap-1.5 rounded-xl px-3.5 py-1.5 text-xs font-semibold text-white shadow-md"
                style={{
                  backgroundColor: accent,
                  boxShadow: `0 6px 18px -4px ${accent}75`,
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
                whileHover={busy || done ? undefined : { scale: 1.04 }}
                whileTap={busy || done ? undefined : { scale: 0.94 }}
                onClick={handleRun}
                disabled={busy || done}
                className="relative overflow-hidden inline-flex items-center gap-1.5 rounded-xl px-3.5 py-1.5 text-xs font-semibold text-white shadow-md transition-colors disabled:opacity-75"
                style={{
                  backgroundColor: done ? "#10b981" : accent,
                  boxShadow: `0 6px 18px -4px ${done ? "#10b981" : accent}75`,
                }}
              >
                {busy ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : done ? (
                  <motion.span initial={{ scale: 0 }} animate={{ scale: 1 }} transition={popSpring}>
                    <Check className="h-3.5 w-3.5" />
                  </motion.span>
                ) : null}
                <span>{done ? "Done" : isConfirm ? "Confirm" : "Run"}</span>
              </motion.button>
            )
          )}
        </div>
      </div>
    </FluidCardShell>
  );
};

/* -------------------------------------------------------------------------- */
/*  Main Deck Container                                                       */
/* -------------------------------------------------------------------------- */
export const ActionCardDeck: React.FC<ActionCardDeckProps> = ({
  cards,
  colorTheme = "beams",
  isDark = true,
  compact = false,
  onExecuteAction,
}) => {
  if (!cards || cards.length === 0) return null;

  const theme = COLOR_THEMES[colorTheme] || COLOR_THEMES.beams || COLOR_THEMES.violet;
  const accent = theme.accent || "#38bdf8";

  return (
    <motion.div
      layout
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      exit={{ opacity: 0 }}
      transition={{ duration: 0.2 }}
      className={`w-full ${compact ? "space-y-2.5" : "max-w-xl mx-auto mt-4 mb-2 space-y-3 pointer-events-auto z-30"}`}
    >
      <AnimatePresence mode="popLayout">
        {cards.map((card, index) => {
          switch (card.type) {
            case "weather":
              return (
                <WeatherCard
                  key={card.id}
                  card={card}
                  isDark={isDark}
                  compact={compact}
                  index={index}
                />
              );
            case "stock":
              return (
                <StockCard
                  key={card.id}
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
                  key={card.id}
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
                  key={card.id}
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
                  key={card.id}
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
                  key={card.id}
                  card={card}
                  isDark={isDark}
                  compact={compact}
                  accent={accent}
                  index={index}
                  onExecuteAction={onExecuteAction}
                />
              );
          }
        })}
      </AnimatePresence>
    </motion.div>
  );
};
