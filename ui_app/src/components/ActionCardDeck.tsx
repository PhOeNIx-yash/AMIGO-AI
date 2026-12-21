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
  Moon,
  Cloud,
  CloudSun,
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
/*  Shared Pure Utilities & Real-Time Artwork Palette Extraction              */
/* -------------------------------------------------------------------------- */

const GLASS_NOISE_BG = `url("data:image/svg+xml,%3Csvg viewBox='0 0 200 200' xmlns='http://www.w3.org/2000/svg'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='0.85' numOctaves='3' stitchTiles='stitch'/%3E%3C/filter%3E%3Crect width='100%25' height='100%25' filter='url(%23n)' opacity='1'/%3E%3C/svg%3E")`;

const SMOOTH_COLOR_TRANSITION = "700ms cubic-bezier(0.22, 1, 0.36, 1)";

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

function rgbToHsl(r: number, g: number, b: number): [number, number, number] {
  const rn = r / 255;
  const gn = g / 255;
  const bn = b / 255;
  const max = Math.max(rn, gn, bn);
  const min = Math.min(rn, gn, bn);
  const l = (max + min) / 2;
  if (max === min) return [0, 0, l];
  const d = max - min;
  const s = l > 0.5 ? d / (2 - max - min) : d / (max + min);
  let h = 0;
  if (max === rn) h = (gn - bn) / d + (gn < bn ? 6 : 0);
  else if (max === gn) h = (bn - rn) / d + 2;
  else h = (rn - gn) / d + 4;
  return [h * 60, s, l];
}

function hslToHex(h: number, s: number, l: number): string {
  const hue = ((h % 360) + 360) % 360;
  const sat = Math.max(0, Math.min(1, s));
  const lig = Math.max(0, Math.min(1, l));
  const c = (1 - Math.abs(2 * lig - 1)) * sat;
  const x = c * (1 - Math.abs(((hue / 60) % 2) - 1));
  const m = lig - c / 2;
  let r = 0;
  let g = 0;
  let b = 0;
  if (hue < 60) [r, g, b] = [c, x, 0];
  else if (hue < 120) [r, g, b] = [x, c, 0];
  else if (hue < 180) [r, g, b] = [0, c, x];
  else if (hue < 240) [r, g, b] = [0, x, c];
  else if (hue < 300) [r, g, b] = [x, 0, c];
  else[r, g, b] = [c, 0, x];
  const toHex = (v: number) =>
    Math.round((v + m) * 255)
      .toString(16)
      .padStart(2, "0");
  return `#${toHex(r)}${toHex(g)}${toHex(b)}`;
}

function hueDistance(a: number, b: number): number {
  const d = Math.abs(a - b) % 360;
  return d > 180 ? 360 - d : d;
}

interface AdaptivePalette {
  accent: string;
  secondary: string;
  surfaceDark: string;
  surfaceLight: string;
  isExtracted: boolean;
}

const ARTWORK_PALETTE_CACHE = new Map<string, { h1: number; s1: number; h2: number; s2: number }>();

function buildAdaptivePalette(
  h1: number,
  s1: number,
  h2: number,
  s2: number,
  isDark: boolean
): AdaptivePalette {
  const sat1 = Math.max(0.56, Math.min(0.92, s1 * 1.15));
  const sat2 = Math.max(0.48, Math.min(0.88, s2 * 1.1));
  const accent = hslToHex(h1, sat1, isDark ? 0.62 : 0.44);
  const secondary = hslToHex(h2, sat2, isDark ? 0.58 : 0.48);

  const deepTop = hslToHex(h1, Math.min(0.55, sat1 * 0.68), 0.16);
  const deepMid = hslToHex(h2, Math.min(0.45, sat2 * 0.55), 0.11);
  const deepBot = hslToHex(h1, Math.min(0.35, sat1 * 0.4), 0.07);

  const lightTop = hslToHex(h1, Math.min(0.65, sat1 * 0.55), 0.94);
  const lightMid = hslToHex(h2, Math.min(0.55, sat2 * 0.45), 0.96);

  return {
    accent,
    secondary,
    surfaceDark: `linear-gradient(145deg, ${withAlpha(deepTop, 0.9)} 0%, ${withAlpha(deepMid, 0.93)} 54%, ${withAlpha(deepBot, 0.96)} 100%)`,
    surfaceLight: `linear-gradient(145deg, ${withAlpha(lightTop, 0.95)} 0%, ${withAlpha(lightMid, 0.92)} 58%, rgba(255, 255, 255, 0.96) 100%)`,
    isExtracted: true,
  };
}

function sampleImageHues(img: HTMLImageElement): { h1: number; s1: number; h2: number; s2: number } | null {
  try {
    const size = 36;
    const canvas = document.createElement("canvas");
    canvas.width = size;
    canvas.height = size;
    const ctx = canvas.getContext("2d", { willReadFrequently: true });
    if (!ctx) return null;

    // Crop inward slightly to ignore YouTube letterbox / album borders
    const natW = img.naturalWidth || img.width || size;
    const natH = img.naturalHeight || img.height || size;
    const insetX = Math.floor(natW * 0.12);
    const insetY = Math.floor(natH * 0.14);
    ctx.drawImage(
      img,
      insetX,
      insetY,
      Math.max(1, natW - insetX * 2),
      Math.max(1, natH - insetY * 2),
      0,
      0,
      size,
      size
    );

    const { data } = ctx.getImageData(0, 0, size, size);
    const numBins = 24;
    const bins = Array.from({ length: numBins }, () => ({
      weight: 0,
      cosSum: 0,
      sinSum: 0,
      satSum: 0,
    }));

    let fallbackR = 0;
    let fallbackG = 0;
    let fallbackB = 0;
    let fallbackCount = 0;

    for (let i = 0; i < data.length; i += 4) {
      const a = data[i + 3];
      if (a < 180) continue;
      const r = data[i];
      const g = data[i + 1];
      const b = data[i + 2];
      fallbackR += r;
      fallbackG += g;
      fallbackB += b;
      fallbackCount += 1;

      const [h, s, l] = rgbToHsl(r, g, b);
      // Ignore washed-out whites, pure blacks, and muddy grays
      if (l < 0.12 || l > 0.88 || s < 0.18) continue;

      const lumFactor = 1 - Math.abs(l - 0.5) * 1.4;
      const w = (s * s * 2.2 + 0.15) * Math.max(0.2, lumFactor);
      const binIdx = Math.floor((h % 360) / (360 / numBins)) % numBins;
      const rad = (h * Math.PI) / 180;
      bins[binIdx].weight += w;
      bins[binIdx].cosSum += Math.cos(rad) * w;
      bins[binIdx].sinSum += Math.sin(rad) * w;
      bins[binIdx].satSum += s * w;
    }

    const ranked = bins
      .filter((b) => b.weight > 0.05)
      .map((b) => {
        const angle = (Math.atan2(b.sinSum, b.cosSum) * 180) / Math.PI;
        return {
          hue: (angle + 360) % 360,
          sat: b.satSum / b.weight,
          weight: b.weight,
        };
      })
      .sort((a, b) => b.weight - a.weight);

    if (ranked.length === 0) {
      if (fallbackCount === 0) return null;
      const [fh, fs] = rgbToHsl(
        fallbackR / fallbackCount,
        fallbackG / fallbackCount,
        fallbackB / fallbackCount
      );
      return { h1: fh, s1: Math.max(0.35, fs), h2: (fh + 32) % 360, s2: Math.max(0.3, fs) };
    }

    const primary = ranked[0];
    const distinctSecondary = ranked.find(
      (b) => hueDistance(b.hue, primary.hue) >= 34 && b.weight >= primary.weight * 0.18
    );

    return {
      h1: primary.hue,
      s1: primary.sat,
      h2: distinctSecondary ? distinctSecondary.hue : (primary.hue + 32) % 360,
      s2: distinctSecondary ? distinctSecondary.sat : primary.sat * 0.9,
    };
  } catch {
    return null;
  }
}

function useArtworkPalette(
  imageUrl: string | null,
  fallbackAccent: string,
  isDark: boolean
): AdaptivePalette {
  const [extracted, setExtracted] = useState<{
    h1: number;
    s1: number;
    h2: number;
    s2: number;
  } | null>(() => (imageUrl ? ARTWORK_PALETTE_CACHE.get(imageUrl) ?? null : null));

  useEffect(() => {
    if (!imageUrl) {
      setExtracted(null);
      return;
    }

    const cached = ARTWORK_PALETTE_CACHE.get(imageUrl);
    if (cached) {
      setExtracted(cached);
      return;
    }

    let cancelled = false;
    const probe = new Image();
    probe.crossOrigin = "anonymous";
    probe.decoding = "async";
    probe.onload = () => {
      if (cancelled) return;
      const result = sampleImageHues(probe);
      if (result) {
        if (ARTWORK_PALETTE_CACHE.size > 64) {
          const oldestKey = ARTWORK_PALETTE_CACHE.keys().next().value;
          if (oldestKey) ARTWORK_PALETTE_CACHE.delete(oldestKey);
        }
        ARTWORK_PALETTE_CACHE.set(imageUrl, result);
        setExtracted(result);
      } else {
        setExtracted(null);
      }
    };
    probe.onerror = () => {
      if (!cancelled) setExtracted(null);
    };
    probe.src = imageUrl;

    return () => {
      cancelled = true;
    };
  }, [imageUrl]);

  return useMemo(() => {
    if (extracted) {
      return buildAdaptivePalette(
        extracted.h1,
        extracted.s1,
        extracted.h2,
        extracted.s2,
        isDark
      );
    }
    return {
      accent: fallbackAccent,
      secondary: fallbackAccent,
      surfaceDark: `linear-gradient(155deg, rgba(28, 32, 46, 0.84) 0%, rgba(14, 16, 24, 0.90) 58%, rgba(9, 11, 17, 0.94) 100%)`,
      surfaceLight: `linear-gradient(155deg, rgba(255, 255, 255, 0.92) 0%, rgba(246, 248, 252, 0.88) 100%)`,
      isExtracted: false,
    };
  }, [extracted, fallbackAccent, isDark]);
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
    // Fallback below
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
          className={`flex items-center gap-2.5 rounded-[22px] border px-4 py-3 text-xs backdrop-blur-xl ${this.props.isDark
            ? "border-rose-400/20 bg-rose-950/40 text-rose-200"
            : "border-rose-200 bg-rose-50/90 text-rose-700"
            }`}
        >
          <AlertCircle className="h-4 w-4 shrink-0" />
          <span>Unable to display this live activity card.</span>
        </div>
      );
    }
    return this.props.children;
  }
}

/* -------------------------------------------------------------------------- */
/*  Liquid Glass Live Activity Shell (Smooth Color-Adaptive Transitions)      */
/* -------------------------------------------------------------------------- */

interface LiveActivityShellProps {
  isDark: boolean;
  compact?: boolean;
  accent: string;
  secondaryAccent?: string;
  index?: number;
  backgroundOverride?: string;
  backdropLayer?: React.ReactNode;
  children: React.ReactNode;
}

const LiveActivityShell: React.FC<LiveActivityShellProps> = React.memo(
  ({
    isDark,
    compact,
    accent,
    secondaryAccent,
    index = 0,
    backgroundOverride,
    backdropLayer,
    children,
  }) => {
    const cardRef = useRef<HTMLDivElement>(null);
    const rectRef = useRef<DOMRect | null>(null);
    const rafRef = useRef<number | null>(null);
    const prefersReducedMotion = useReducedMotion();
    const entranceDelay = prefersReducedMotion ? 0 : Math.min(index * 0.05, 0.18);
    const secAccent = secondaryAccent || accent;

    useEffect(
      () => () => {
        if (rafRef.current !== null) cancelAnimationFrame(rafRef.current);
      },
      []
    );

    const handlePointerMove = useCallback(
      (event: React.PointerEvent<HTMLDivElement>) => {
        if (prefersReducedMotion || event.pointerType === "touch" || !cardRef.current)
          return;
        const element = cardRef.current;
        const { clientX, clientY } = event;
        if (rafRef.current !== null) return;
        rafRef.current = requestAnimationFrame(() => {
          rafRef.current = null;
          const rect = rectRef.current ?? element.getBoundingClientRect();
          rectRef.current = rect;
          element.style.setProperty("--px", `${clientX - rect.left}px`);
          element.style.setProperty("--py", `${clientY - rect.top}px`);
        });
      },
      [prefersReducedMotion]
    );

    const defaultBg = isDark
      ? `linear-gradient(155deg, rgba(28, 32, 46, 0.84) 0%, rgba(14, 16, 24, 0.90) 58%, rgba(9, 11, 17, 0.94) 100%)`
      : `linear-gradient(155deg, rgba(255, 255, 255, 0.92) 0%, rgba(246, 248, 252, 0.88) 100%)`;

    const bgValue = backgroundOverride ?? defaultBg;

    return (
      <motion.div
        ref={cardRef}
        onPointerEnter={() => {
          rectRef.current = cardRef.current?.getBoundingClientRect() ?? null;
        }}
        onPointerMove={handlePointerMove}
        onPointerLeave={() => {
          rectRef.current = null;
        }}
        layout
        initial={
          prefersReducedMotion
            ? { opacity: 0 }
            : { opacity: 0, y: 18, scale: 0.96, filter: "blur(10px)" }
        }
        animate={{ opacity: 1, y: 0, scale: 1, filter: "blur(0px)" }}
        exit={
          prefersReducedMotion
            ? { opacity: 0 }
            : { opacity: 0, y: -10, scale: 0.97, filter: "blur(6px)" }
        }
        whileHover={prefersReducedMotion ? undefined : { y: -2 }}
        transition={
          prefersReducedMotion
            ? { duration: 0.14 }
            : {
              ...fluidSpring,
              delay: entranceDelay,
              opacity: { duration: 0.28, delay: entranceDelay },
              filter: { duration: 0.3, delay: entranceDelay },
            }
        }
        style={{
          boxShadow: isDark
            ? `0 24px 56px -22px rgba(0, 0, 0, 0.88), 0 10px 28px -14px ${withAlpha(accent, 0.34)}, inset 0 1px 0 rgba(255, 255, 255, 0.16), inset 0 -1px 0 rgba(255, 255, 255, 0.04)`
            : `0 20px 48px -26px rgba(15, 23, 42, 0.22), 0 8px 22px -12px ${withAlpha(accent, 0.22)}, inset 0 1px 0 rgba(255, 255, 255, 0.95), inset 0 -1px 0 rgba(15, 23, 42, 0.04)`,
          borderColor: isDark
            ? withAlpha(accent, 0.24)
            : withAlpha(accent, 0.22),
          transition: `box-shadow ${SMOOTH_COLOR_TRANSITION}, border-color ${SMOOTH_COLOR_TRANSITION}`,
        }}
        className={`group relative isolate overflow-hidden rounded-[28px] border backdrop-blur-2xl backdrop-saturate-150 ${compact ? "p-4" : "p-4 sm:p-5"
          } ${isDark ? "text-white" : "text-slate-900"}`}
      >
        {/* Crossfading Base Surface Gradient */}
        <AnimatePresence mode="sync" initial={false}>
          <motion.div
            key={bgValue}
            aria-hidden="true"
            initial={prefersReducedMotion ? false : { opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            transition={{ duration: prefersReducedMotion ? 0.1 : 0.72, ease: [0.22, 1, 0.36, 1] }}
            className="pointer-events-none absolute inset-0"
            style={{ background: bgValue }}
          />
        </AnimatePresence>

        {/* Optional full-bleed scene / artwork backdrop */}
        {backdropLayer}

        {/* Dual Opposing Color-Adaptive Ambient Blooms */}
        <motion.div
          aria-hidden="true"
          className="pointer-events-none absolute -right-14 -top-16 h-56 w-56 rounded-full blur-3xl"
          animate={{
            backgroundColor: withAlpha(accent, isDark ? 0.26 : 0.16),
          }}
          transition={{ duration: prefersReducedMotion ? 0.1 : 0.75, ease: "easeInOut" }}
        />
        <motion.div
          aria-hidden="true"
          className="pointer-events-none absolute -left-16 -bottom-20 h-48 w-48 rounded-full blur-3xl"
          animate={{
            backgroundColor: withAlpha(secAccent, isDark ? 0.2 : 0.12),
          }}
          transition={{ duration: prefersReducedMotion ? 0.1 : 0.75, ease: "easeInOut" }}
        />

        {/* Delicate optical grain (prevents dark gradient banding) */}
        <div
          aria-hidden="true"
          className="pointer-events-none absolute inset-0 mix-blend-overlay"
          style={{
            opacity: isDark ? 0.032 : 0.02,
            backgroundImage: GLASS_NOISE_BG,
            backgroundSize: "140px 140px",
          }}
        />

        {/* Specular top glass rim highlight */}
        <div
          aria-hidden="true"
          className="pointer-events-none absolute inset-x-10 top-0 h-[1px]"
          style={{
            background: isDark
              ? `linear-gradient(90deg, transparent, rgba(255,255,255,0.42) 30%, ${withAlpha(accent, 0.85)} 50%, ${withAlpha(secAccent, 0.65)} 70%, transparent)`
              : `linear-gradient(90deg, transparent, rgba(255,255,255,0.98) 50%, transparent)`,
            transition: `background ${SMOOTH_COLOR_TRANSITION}`,
          }}
        />

        {/* Subtle interactive glass lensing sheen on pointer move */}
        {!prefersReducedMotion && (
          <div
            aria-hidden="true"
            className="pointer-events-none absolute inset-0 opacity-0 transition-opacity duration-300 group-hover:opacity-100"
            style={{
              background: `radial-gradient(280px circle at var(--px, 50%) var(--py, 50%), ${isDark ? "rgba(255,255,255,0.085)" : "rgba(255,255,255,0.48)"
                }, transparent 68%)`,
            }}
          />
        )}

        <div className="relative z-10">{children}</div>
      </motion.div>
    );
  }
);
LiveActivityShell.displayName = "LiveActivityShell";

/* -------------------------------------------------------------------------- */
/*  1. Weather-Adaptive Live Activity (Dynamic Sky, Rain, Clouds, Stars)      */
/* -------------------------------------------------------------------------- */

type WeatherKind =
  | "sunny"
  | "clear-night"
  | "partly-cloudy"
  | "cloudy"
  | "rain"
  | "snow"
  | "thunderstorm"
  | "fog";

interface WeatherPalette {
  kind: WeatherKind;
  accent: string;
  secondaryAccent: string;
  skyDark: string;
  skyLight: string;
  orbColor: string;
  iconColorDark: string;
  iconColorLight: string;
  Icon: React.ComponentType<{ className?: string }>;
}

const WEATHER_PALETTES: Record<WeatherKind, WeatherPalette> = {
  sunny: {
    kind: "sunny",
    accent: "#fbbf24",
    secondaryAccent: "#38bdf8",
    skyDark:
      "linear-gradient(142deg, #1a4b9c 0%, #2464b8 40%, #16366e 76%, #0f1f40 100%)",
    skyLight:
      "linear-gradient(142deg, #cde8ff 0%, #eaf5ff 48%, #fff6df 100%)",
    orbColor: "rgba(253, 224, 71, 0.72)",
    iconColorDark: "#fde047",
    iconColorLight: "#d97706",
    Icon: Sun,
  },
  "clear-night": {
    kind: "clear-night",
    accent: "#818cf8",
    secondaryAccent: "#38bdf8",
    skyDark:
      "linear-gradient(145deg, #0b1433 0%, #15214d 48%, #090e24 100%)",
    skyLight:
      "linear-gradient(145deg, #dbeafe 0%, #e0e7ff 52%, #f1f5f9 100%)",
    orbColor: "rgba(165, 180, 252, 0.48)",
    iconColorDark: "#c7d2fe",
    iconColorLight: "#4338ca",
    Icon: Moon,
  },
  "partly-cloudy": {
    kind: "partly-cloudy",
    accent: "#38bdf8",
    secondaryAccent: "#fbbf24",
    skyDark:
      "linear-gradient(145deg, #1a3f72 0%, #28568a 46%, #182b47 100%)",
    skyLight:
      "linear-gradient(145deg, #daf0ff 0%, #eef6fd 52%, #fef9e5 100%)",
    orbColor: "rgba(251, 191, 36, 0.50)",
    iconColorDark: "#7dd3fc",
    iconColorLight: "#0284c7",
    Icon: CloudSun,
  },
  cloudy: {
    kind: "cloudy",
    accent: "#94a3b8",
    secondaryAccent: "#64748b",
    skyDark:
      "linear-gradient(145deg, #334155 0%, #222d3f 50%, #131924 100%)",
    skyLight:
      "linear-gradient(145deg, #dde5ef 0%, #edf2f7 58%, #ffffff 100%)",
    orbColor: "rgba(148, 163, 184, 0.36)",
    iconColorDark: "#cbd5e1",
    iconColorLight: "#475569",
    Icon: Cloud,
  },
  rain: {
    kind: "rain",
    accent: "#38bdf8",
    secondaryAccent: "#6366f1",
    skyDark:
      "linear-gradient(150deg, #142a46 0%, #162844 45%, #0c1729 100%)",
    skyLight:
      "linear-gradient(150deg, #cfe6f9 0%, #e1effb 54%, #f2f7fd 100%)",
    orbColor: "rgba(56, 189, 248, 0.44)",
    iconColorDark: "#7dd3fc",
    iconColorLight: "#0369a1",
    Icon: CloudRain,
  },
  snow: {
    kind: "snow",
    accent: "#7dd3fc",
    secondaryAccent: "#a5b4fc",
    skyDark:
      "linear-gradient(145deg, #243e61 0%, #1f3352 50%, #121c2e 100%)",
    skyLight:
      "linear-gradient(145deg, #e5f5ff 0%, #f1faff 55%, #ffffff 100%)",
    orbColor: "rgba(186, 230, 253, 0.56)",
    iconColorDark: "#bae6fd",
    iconColorLight: "#0284c7",
    Icon: CloudSnow,
  },
  thunderstorm: {
    kind: "thunderstorm",
    accent: "#a78bfa",
    secondaryAccent: "#38bdf8",
    skyDark:
      "linear-gradient(145deg, #281e4d 0%, #191a38 50%, #0d1022 100%)",
    skyLight:
      "linear-gradient(145deg, #e2dcfb 0%, #edeafd 55%, #f9f8ff 100%)",
    orbColor: "rgba(167, 139, 250, 0.54)",
    iconColorDark: "#c4b5fd",
    iconColorLight: "#6d28d9",
    Icon: CloudLightning,
  },
  fog: {
    kind: "fog",
    accent: "#d6cbb8",
    secondaryAccent: "#94a3b8",
    skyDark:
      "linear-gradient(145deg, #3c3a3a 0%, #2a2e38 52%, #151922 100%)",
    skyLight:
      "linear-gradient(145deg, #ece8df 0%, #eff2f5 60%, #ffffff 100%)",
    orbColor: "rgba(214, 203, 184, 0.36)",
    iconColorDark: "#e5dec9",
    iconColorLight: "#57534e",
    Icon: CloudFog,
  },
};

function resolveWeatherPalette(iconType: string, isDay?: unknown): WeatherPalette {
  const key = iconType.toLowerCase().trim();
  const isNight =
    isDay === false ||
    isDay === 0 ||
    key.includes("night") ||
    key.includes("moon");

  if (key.includes("thunder") || key.includes("storm") || key.includes("lightning")) {
    return WEATHER_PALETTES.thunderstorm;
  }
  if (key.includes("rain") || key.includes("drizzle") || key.includes("shower") || key.includes("downpour")) {
    return WEATHER_PALETTES.rain;
  }
  if (key.includes("snow") || key.includes("ice") || key.includes("sleet") || key.includes("blizzard")) {
    return WEATHER_PALETTES.snow;
  }
  if (
    key.includes("fog") ||
    key.includes("mist") ||
    key.includes("haze") ||
    key.includes("smog") ||
    key.includes("smoke") ||
    key.includes("dust")
  ) {
    return WEATHER_PALETTES.fog;
  }
  if (key.includes("partly") || key.includes("scattered") || key.includes("broken")) {
    return WEATHER_PALETTES["partly-cloudy"];
  }
  if (key.includes("cloud") || key.includes("overcast")) {
    return WEATHER_PALETTES.cloudy;
  }
  if (isNight) {
    return WEATHER_PALETTES["clear-night"];
  }
  return WEATHER_PALETTES.sunny;
}

function deriveWeatherAdvisory(opts: {
  tempC: number | null;
  uv: number | null;
  windKmph: number | null;
  humidity: number | null;
  kind: WeatherKind;
  condition?: string;
}): { label: string; tone: "warn" | "info" | "calm" } | null {
  const { tempC, uv, windKmph, humidity, kind, condition = "" } = opts;
  const condLower = condition.toLowerCase();
  if (kind === "thunderstorm") return { label: "Storm", tone: "warn" };
  if (condLower.includes("smog") || condLower.includes("smoke")) return { label: "Smoggy", tone: "warn" };
  if (uv !== null && uv >= 8) return { label: `UV ${uv}`, tone: "warn" };
  if (tempC !== null && tempC >= 38) return { label: "Heat", tone: "warn" };
  if (tempC !== null && tempC <= 0) return { label: "Freezing", tone: "warn" };
  if (windKmph !== null && windKmph >= 40) return { label: "Windy", tone: "info" };
  if (kind === "rain") return { label: "Umbrella", tone: "info" };
  if (kind === "fog") return { label: "Hazy", tone: "info" };
  if (kind === "snow") return { label: "Snow", tone: "info" };
  if (uv !== null && uv >= 6) return { label: `UV ${uv}`, tone: "info" };
  if (humidity !== null && humidity >= 82 && tempC !== null && tempC >= 26) {
    return { label: "Humid", tone: "info" };
  }
  if (
    tempC !== null &&
    tempC >= 18 &&
    tempC <= 27 &&
    (kind === "sunny" || kind === "partly-cloudy" || kind === "clear-night")
  ) {
    return { label: "Pleasant", tone: "calm" };
  }
  return null;
}

function thermalColorForC(c: number): string {
  if (c <= -4) return "#818cf8"; // icy indigo
  if (c <= 3) return "#38bdf8";  // freezing sky
  if (c <= 11) return "#22d3ee"; // cold cyan
  if (c <= 18) return "#2dd4bf"; // cool teal
  if (c <= 24) return "#34d399"; // mild emerald
  if (c <= 30) return "#fbbf24"; // warm amber
  if (c <= 35) return "#fb923c"; // hot orange
  return "#fb7185";              // extreme coral-red
}

function buildThermalBarGradient(minC: number, maxC: number): string {
  const midC = (minC + maxC) / 2;
  return `linear-gradient(90deg, ${thermalColorForC(minC)} 0%, ${thermalColorForC(midC)} 52%, ${thermalColorForC(maxC)} 100%)`;
}

const RAIN_LAYER_FRONT = [
  { left: 9, h: 26, dur: 0.72, delay: 0.0 },
  { left: 21, h: 22, dur: 0.82, delay: 0.24 },
  { left: 34, h: 28, dur: 0.68, delay: 0.12 },
  { left: 48, h: 24, dur: 0.78, delay: 0.36 },
  { left: 61, h: 27, dur: 0.70, delay: 0.18 },
  { left: 74, h: 23, dur: 0.80, delay: 0.44 },
  { left: 86, h: 25, dur: 0.74, delay: 0.08 },
];

const RAIN_LAYER_BACK = [
  { left: 15, h: 15, dur: 1.15, delay: 0.1 },
  { left: 29, h: 14, dur: 1.25, delay: 0.5 },
  { left: 43, h: 16, dur: 1.10, delay: 0.28 },
  { left: 57, h: 14, dur: 1.22, delay: 0.65 },
  { left: 70, h: 15, dur: 1.18, delay: 0.35 },
  { left: 82, h: 16, dur: 1.12, delay: 0.78 },
  { left: 93, h: 14, dur: 1.28, delay: 0.2 },
];

const RAIN_RIPPLES = [18, 46, 76];

const SNOW_FLAKES = [
  { left: 12, size: 5.5, dur: 3.8, delay: 0.0 },
  { left: 24, size: 3.5, dur: 4.6, delay: 0.7 },
  { left: 37, size: 5.0, dur: 4.0, delay: 0.3 },
  { left: 51, size: 3.0, dur: 5.0, delay: 1.1 },
  { left: 64, size: 5.5, dur: 3.7, delay: 0.5 },
  { left: 77, size: 4.0, dur: 4.4, delay: 1.4 },
  { left: 89, size: 4.5, dur: 4.1, delay: 0.9 },
];

const NIGHT_STARS = [
  { left: 14, top: 18, size: 2.2, delay: 0.0 },
  { left: 28, top: 12, size: 1.6, delay: 0.9 },
  { left: 44, top: 24, size: 2.0, delay: 0.4 },
  { left: 58, top: 15, size: 2.5, delay: 1.3 },
  { left: 72, top: 22, size: 1.8, delay: 0.6 },
  { left: 84, top: 14, size: 2.2, delay: 1.7 },
  { left: 36, top: 34, size: 1.5, delay: 1.1 },
  { left: 66, top: 32, size: 1.6, delay: 0.2 },
];

const WeatherAtmosphere: React.FC<{
  palette: WeatherPalette;
  isDark: boolean;
  animateEnabled: boolean;
}> = React.memo(({ palette, isDark, animateEnabled }) => {
  const { kind, orbColor } = palette;

  return (
    <AnimatePresence mode="sync" initial={false}>
      <motion.div
        key={kind}
        aria-hidden="true"
        initial={{ opacity: 0 }}
        animate={{ opacity: 1 }}
        exit={{ opacity: 0 }}
        transition={{ duration: 0.75, ease: [0.22, 1, 0.36, 1] }}
        className="pointer-events-none absolute inset-0 overflow-hidden"
      >
        {/* Radiant primary sky orb */}
        <motion.div
          className="absolute -right-12 -top-16 h-52 w-52 rounded-full blur-3xl"
          animate={
            animateEnabled
              ? { scale: [1, 1.12, 1], opacity: [0.62, 0.9, 0.62] }
              : { scale: 1, opacity: 0.72 }
          }
          transition={{ duration: 6, repeat: animateEnabled ? Infinity : 0, ease: "easeInOut" }}
          style={{ background: `radial-gradient(circle, ${orbColor}, transparent 68%)` }}
        />

        {/* Clear / Sunny: Soft ambient golden sun bloom (no hard striped rays) */}
        {(kind === "sunny" || kind === "partly-cloudy") && (
          <motion.div
            className="absolute -right-8 -top-10 h-44 w-44 rounded-full blur-2xl"
            style={{
              background: isDark
                ? kind === "sunny"
                  ? "radial-gradient(circle, rgba(254,240,138,0.42) 0%, rgba(251,191,36,0.16) 45%, transparent 72%)"
                  : "radial-gradient(circle, rgba(251,191,36,0.24) 0%, transparent 68%)"
                : "radial-gradient(circle, rgba(251,191,36,0.42) 0%, rgba(253,224,71,0.16) 48%, transparent 72%)",
            }}
            animate={animateEnabled ? { scale: [0.94, 1.08, 0.94], opacity: [0.75, 1, 0.75] } : undefined}
            transition={{ duration: 6, repeat: animateEnabled ? Infinity : 0, ease: "easeInOut" }}
          />
        )}

        {/* Clear Night: Twinkling starfield + silver moon aura */}
        {kind === "clear-night" && (
          <>
            {NIGHT_STARS.map((star, idx) => (
              <motion.span
                key={`star-${idx}`}
                className="absolute rounded-full bg-white shadow-[0_0_6px_rgba(199,210,254,0.95)]"
                style={{
                  left: `${star.left}%`,
                  top: `${star.top}%`,
                  width: star.size,
                  height: star.size,
                }}
                animate={
                  animateEnabled
                    ? { opacity: [0.25, 0.95, 0.25], scale: [0.85, 1.2, 0.85] }
                    : { opacity: 0.7 }
                }
                transition={{
                  duration: 2.6 + (idx % 3) * 0.7,
                  repeat: animateEnabled ? Infinity : 0,
                  delay: star.delay,
                  ease: "easeInOut",
                }}
              />
            ))}
          </>
        )}

        {/* Rain / Thunderstorm: Layered parallax rain streaks + storm clouds + splash ripples */}
        {(kind === "rain" || kind === "thunderstorm") && (
          <>
            {/* Dark upper storm cloud bank */}
            <motion.div
              className="absolute -inset-x-8 -top-6 h-20 rounded-full blur-2xl"
              animate={animateEnabled ? { x: ["-4%", "4%", "-4%"] } : undefined}
              transition={{ duration: 10, repeat: Infinity, ease: "easeInOut" }}
              style={{
                background: isDark
                  ? "radial-gradient(ellipse at 50% 0%, rgba(148,163,184,0.28), transparent 72%)"
                  : "radial-gradient(ellipse at 50% 0%, rgba(71,85,105,0.24), transparent 72%)",
              }}
            />

            {animateEnabled &&
              RAIN_LAYER_BACK.map((d, i) => (
                <motion.span
                  key={`rb-${i}`}
                  className="absolute top-0 w-[1px] rounded-full bg-gradient-to-b from-transparent via-sky-300/35 to-sky-200/55"
                  style={{ left: `${d.left}%`, height: d.h, rotate: "12deg" }}
                  initial={{ y: -24, opacity: 0 }}
                  animate={{ y: 240, x: -22, opacity: [0, 0.55, 0] }}
                  transition={{
                    duration: d.dur,
                    repeat: Infinity,
                    delay: d.delay,
                    ease: "linear",
                  }}
                />
              ))}

            {animateEnabled &&
              RAIN_LAYER_FRONT.map((d, i) => (
                <motion.span
                  key={`rf-${i}`}
                  className="absolute top-0 w-[1.75px] rounded-full bg-gradient-to-b from-transparent via-sky-300/65 to-white/90"
                  style={{ left: `${d.left}%`, height: d.h, rotate: "12deg" }}
                  initial={{ y: -32, opacity: 0 }}
                  animate={{ y: 245, x: -28, opacity: [0, 0.85, 0] }}
                  transition={{
                    duration: d.dur,
                    repeat: Infinity,
                    delay: d.delay,
                    ease: "linear",
                  }}
                />
              ))}

            {/* Subtle raindrop glass splash ripples along bottom edge */}
            {animateEnabled &&
              RAIN_RIPPLES.map((leftPct, i) => (
                <motion.span
                  key={`rip-${i}`}
                  className="absolute bottom-2 h-2 w-7 rounded-full border border-sky-200/35"
                  style={{ left: `${leftPct}%` }}
                  animate={{ scale: [0.3, 1.5], opacity: [0.55, 0] }}
                  transition={{
                    duration: 1.4,
                    repeat: Infinity,
                    delay: i * 0.48,
                    ease: "easeOut",
                  }}
                />
              ))}
          </>
        )}

        {/* Thunderstorm intermittent lightning flash */}
        {animateEnabled && kind === "thunderstorm" && (
          <motion.div
            className="absolute inset-0 bg-gradient-to-b from-violet-200/35 via-indigo-200/15 to-transparent"
            animate={{ opacity: [0, 0, 0.65, 0.08, 0.42, 0, 0] }}
            transition={{
              duration: 5.8,
              repeat: Infinity,
              times: [0, 0.72, 0.74, 0.76, 0.785, 0.82, 1],
            }}
          />
        )}

        {/* Snow: Multi-size swaying crystals + subtle icy bottom glow */}
        {kind === "snow" && (
          <>
            <div
              className="absolute inset-x-0 bottom-0 h-16 blur-xl"
              style={{
                background:
                  "linear-gradient(0deg, rgba(224,242,254,0.22), transparent)",
              }}
            />
            {animateEnabled &&
              SNOW_FLAKES.map((f, i) => (
                <motion.span
                  key={`flake-${i}`}
                  className="absolute top-0 rounded-full bg-white/90 shadow-[0_0_8px_rgba(186,230,253,0.95)]"
                  style={{ left: `${f.left}%`, width: f.size, height: f.size }}
                  initial={{ y: -14, x: 0, opacity: 0 }}
                  animate={{
                    y: 230,
                    x: [0, i % 2 === 0 ? 14 : -14, 0],
                    opacity: [0, 0.92, 0],
                  }}
                  transition={{
                    duration: f.dur,
                    repeat: Infinity,
                    delay: f.delay,
                    ease: "easeInOut",
                  }}
                />
              ))}
          </>
        )}

        {/* Cloudy / Partly Cloudy / Fog: Dual-speed volumetric cloud & mist bands */}
        {(kind === "fog" || kind === "cloudy" || kind === "partly-cloudy") && (
          <>
            <motion.div
              className="absolute -left-10 top-6 h-20 w-56 rounded-full blur-2xl"
              animate={animateEnabled ? { x: ["-8%", "16%", "-8%"] } : undefined}
              transition={{ duration: 14, repeat: Infinity, ease: "easeInOut" }}
              style={{
                opacity: kind === "fog" ? 0.34 : isDark ? 0.22 : 0.55,
                background:
                  "radial-gradient(ellipse, rgba(226,232,240,0.7), transparent 72%)",
              }}
            />
            <motion.div
              className="absolute inset-x-0 bottom-0 h-24 blur-2xl"
              animate={animateEnabled ? { x: ["6%", "-6%", "6%"] } : undefined}
              transition={{ duration: 11, repeat: Infinity, ease: "easeInOut" }}
              style={{
                opacity: kind === "fog" ? 0.38 : isDark ? 0.16 : 0.45,
                background:
                  "linear-gradient(90deg, transparent, rgba(226,232,240,0.68), transparent)",
              }}
            />
          </>
        )}
      </motion.div>
    </AnimatePresence>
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
    const items: Array<{
      label: string;
      value: string;
      Icon: React.ComponentType<{ className?: string }>;
    }> = [];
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
    if (p.sunrise) items.push({ label: "Sunrise", value: String(p.sunrise), Icon: Sunrise });
    if (p.sunset) items.push({ label: "Sunset", value: String(p.sunset), Icon: Sunset });
    return items;
  }, [p.visibility_km, p.visibility, p.pressure_mb, p.pressure, p.sunrise, p.sunset]);

  const palette = useMemo(
    () => resolveWeatherPalette(iconType, p.is_day),
    [iconType, p.is_day]
  );
  const WeatherIcon = palette.Icon;

  const advisory = useMemo(
    () =>
      deriveWeatherAdvisory({
        tempC: resolvedTempC,
        uv,
        windKmph,
        humidity,
        kind: palette.kind,
        condition,
      }),
    [resolvedTempC, uv, windKmph, humidity, palette.kind, condition]
  );

  const rangeProgress = useMemo(() => {
    if (!hasRange || resolvedTempC === null || minCNum === null || maxCNum === null)
      return null;
    if (maxCNum === minCNum) return 50;
    return Math.max(
      6,
      Math.min(94, ((resolvedTempC - minCNum) / (maxCNum - minCNum)) * 100)
    );
  }, [hasRange, resolvedTempC, minCNum, maxCNum]);

  const windValue =
    windKmph === null
      ? "--"
      : unit === "C"
        ? String(Math.round(windKmph))
        : String(Math.round(windKmph * 0.621371));
  const windUnit = unit === "C" ? "km/h" : "mph";

  return (
    <LiveActivityShell
      isDark={isDark}
      compact={compact}
      accent={palette.accent}
      secondaryAccent={palette.secondaryAccent}
      index={index}
      backgroundOverride={isDark ? palette.skyDark : palette.skyLight}
      backdropLayer={
        <WeatherAtmosphere
          palette={palette}
          isDark={isDark}
          animateEnabled={animateAmbient}
        />
      }
    >
      {/* Top Bar: Location + Advisory + Floating °C/°F Pill */}
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-2 min-w-0">
          <h4 className="text-[15px] sm:text-base font-semibold tracking-tight truncate">
            {city}
          </h4>
          {advisory && (
            <span
              className={`shrink-0 rounded-full px-2 py-0.5 text-[10px] font-semibold backdrop-blur-md border transition-colors duration-500 ${advisory.tone === "warn"
                ? isDark
                  ? "bg-amber-400/20 border-amber-300/35 text-amber-100"
                  : "bg-amber-500/12 border-amber-500/25 text-amber-800"
                : advisory.tone === "calm"
                  ? isDark
                    ? "bg-emerald-400/18 border-emerald-300/30 text-emerald-100"
                    : "bg-emerald-500/12 border-emerald-500/25 text-emerald-800"
                  : isDark
                    ? "bg-white/15 border-white/20 text-white"
                    : "bg-sky-500/12 border-sky-500/25 text-sky-800"
                }`}
            >
              {advisory.label}
            </span>
          )}
        </div>

        <div
          role="radiogroup"
          aria-label="Temperature unit"
          className={`relative inline-flex items-center rounded-full p-0.5 border text-[10px] font-semibold backdrop-blur-md ${isDark
            ? "bg-black/25 border-white/15"
            : "bg-white/70 border-slate-900/10"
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
                className={`relative z-10 px-2 py-0.5 rounded-full transition-colors cursor-pointer ${active
                  ? isDark
                    ? "text-slate-950"
                    : "text-white"
                  : isDark
                    ? "text-white/75 hover:text-white"
                    : "text-slate-600 hover:text-slate-950"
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
                    className={`absolute inset-0 rounded-full -z-10 ${isDark ? "bg-white/22 backdrop-blur-md shadow-inner" : "bg-slate-900/85 shadow-sm"
                      }`}
                  />
                )}
                <span className={active && isDark ? "text-white" : ""}>°{u}</span>
              </button>
            );
          })}
        </div>
      </div>

      {/* Hero Temperature & Atmospheric Emblem */}
      <div className="mt-2.5 flex items-end justify-between gap-4">
        <div className="min-w-0">
          <AnimatePresence mode="wait">
            <motion.div
              key={`${tempDisplay}-${unit}`}
              initial={prefersReducedMotion ? false : { opacity: 0, y: -5 }}
              animate={{ opacity: 1, y: 0 }}
              exit={prefersReducedMotion ? undefined : { opacity: 0, y: 5 }}
              transition={{ duration: 0.18 }}
              className="flex items-start tabular-nums leading-none"
            >
              <span className="text-[50px] sm:text-[56px] font-medium tracking-[-0.045em]">
                {tempDisplay}
              </span>
              <span className="text-2xl sm:text-[28px] font-light opacity-75 mt-1">
                °
              </span>
            </motion.div>
          </AnimatePresence>

          <div className="mt-1.5 flex items-center gap-2 flex-wrap">
            <span
              className={`text-[13px] font-medium tracking-tight ${isDark ? "text-white/90" : "text-slate-800"
                }`}
            >
              {condition}
            </span>
          </div>
        </div>

        {/* Borderless Floating Weather Emblem with Soft Halo */}
        <motion.div
          animate={
            !animateAmbient
              ? undefined
              : palette.kind === "sunny"
                ? { rotate: [0, 6, -6, 0], scale: [1, 1.05, 1] }
                : { y: [0, -5, 0] }
          }
          transition={{
            duration: 5.2,
            repeat: animateAmbient ? Infinity : 0,
            ease: "easeInOut",
          }}
          className="relative flex h-16 w-16 shrink-0 items-center justify-center"
        >
          <div
            className="pointer-events-none absolute inset-0 rounded-full opacity-55 blur-xl"
            style={{
              backgroundColor: palette.orbColor,
              transition: `background-color ${SMOOTH_COLOR_TRANSITION}`,
            }}
          />
          <AnimatePresence mode="wait">
            <motion.span
              key={palette.kind}
              initial={prefersReducedMotion ? false : { scale: 0.72, opacity: 0, rotate: -12 }}
              animate={{ scale: 1, opacity: 1, rotate: 0 }}
              exit={prefersReducedMotion ? undefined : { scale: 0.72, opacity: 0, rotate: 12 }}
              transition={{ duration: 0.3, ease: [0.22, 1, 0.36, 1] }}
              className="relative drop-shadow-[0_6px_18px_rgba(0,0,0,0.28)]"
              style={{
                color: isDark ? palette.iconColorDark : palette.iconColorLight,
              }}
            >
              <WeatherIcon className="h-11 w-11 stroke-[1.6]" />
            </motion.span>
          </AnimatePresence>
        </motion.div>
      </div>

      {/* Temperature-Accurate Range Spectrum Pill */}
      {rangeProgress !== null && minCNum !== null && maxCNum !== null && (
        <div className="mt-3.5 flex items-center gap-2.5 text-[11px] font-medium tabular-nums">
          <span className={isDark ? "text-white/65" : "text-slate-500"}>
            {formatTemp(minCNum)}°
          </span>
          <div
            className={`relative h-[6px] flex-1 rounded-full ${isDark ? "bg-black/25" : "bg-slate-900/10"
              }`}
          >
            <div
              className="h-full w-full rounded-full"
              style={{ background: buildThermalBarGradient(minCNum, maxCNum) }}
            />
            <motion.span
              initial={prefersReducedMotion ? false : { left: "0%", scale: 0.6, opacity: 0 }}
              animate={{ left: `${rangeProgress}%`, scale: 1, opacity: 1 }}
              transition={{ duration: 0.55, delay: 0.1, ease: [0.22, 1, 0.36, 1] }}
              className="absolute top-1/2 -translate-x-1/2 -translate-y-1/2 h-3.5 w-3.5 rounded-full bg-white shadow-[0_0_12px_rgba(255,255,255,0.9)] ring-2 ring-slate-900/25"
              aria-hidden="true"
            />
          </div>
          <span className={isDark ? "text-white" : "text-slate-900"}>
            {formatTemp(maxCNum)}°
          </span>
        </div>
      )}

      {/* Unified Translucent Liquid Glass Metric Strip */}
      <div
        className={`mt-3.5 grid grid-cols-3 divide-x rounded-[18px] border backdrop-blur-md ${isDark
          ? "bg-black/22 border-white/[0.10] divide-white/[0.08]"
          : "bg-white/65 border-slate-900/[0.07] divide-slate-900/[0.07]"
          }`}
      >
        <div className="px-3 py-2.5">
          <div
            className={`flex items-center gap-1 text-[10px] font-medium uppercase tracking-wider ${isDark ? "text-white/55" : "text-slate-500"
              }`}
          >
            <Thermometer
              className="h-3 w-3 shrink-0"
              style={{
                color: palette.accent,
                transition: `color ${SMOOTH_COLOR_TRANSITION}`,
              }}
            />
            <span className="truncate">Feels</span>
          </div>
          <div className="mt-0.5 text-sm font-semibold tabular-nums">
            {feelsDisplay}
            <span className={`ml-0.5 text-xs font-normal ${isDark ? "text-white/55" : "text-slate-500"}`}>
              °{unit}
            </span>
          </div>
        </div>

        <div className="px-3 py-2.5">
          <div
            className={`flex items-center gap-1 text-[10px] font-medium uppercase tracking-wider ${isDark ? "text-white/55" : "text-slate-500"
              }`}
          >
            <Droplets className="h-3 w-3 shrink-0 text-sky-400" />
            <span className="truncate">Humidity</span>
          </div>
          <div className="mt-0.5 text-sm font-semibold tabular-nums">
            {humidity !== null ? (
              <>
                {Math.round(humidity)}
                <span className={`ml-0.5 text-xs font-normal ${isDark ? "text-white/55" : "text-slate-500"}`}>
                  %
                </span>
              </>
            ) : (
              "--"
            )}
          </div>
        </div>

        <div className="px-3 py-2.5">
          <div
            className={`flex items-center gap-1 text-[10px] font-medium uppercase tracking-wider ${isDark ? "text-white/55" : "text-slate-500"
              }`}
          >
            <Wind className="h-3 w-3 shrink-0 text-teal-300" />
            <span className="truncate">Wind{uv !== null && uv > 0 ? " · UV" : ""}</span>
          </div>
          <div className="mt-0.5 text-sm font-semibold tabular-nums truncate">
            {windValue}
            {windValue !== "--" && (
              <span className={`ml-1 text-xs font-normal ${isDark ? "text-white/55" : "text-slate-500"}`}>
                {windUnit}
              </span>
            )}
            {uv !== null && uv > 0 && (
              <span className={`ml-1 text-xs font-normal ${isDark ? "text-white/60" : "text-slate-500"}`}>
                · {uv}
              </span>
            )}
          </div>
        </div>
      </div>

      {/* Expandable Details Drawer */}
      {extraTelemetry.length > 0 && (
        <div className="mt-2.5">
          <button
            type="button"
            onClick={() => {
              sfx.playClick?.();
              setShowDetails((v) => !v);
            }}
            className={`inline-flex items-center gap-1 text-[11px] font-medium cursor-pointer transition-colors ${isDark
              ? "text-white/70 hover:text-white"
              : "text-slate-600 hover:text-slate-950"
              }`}
          >
            <span>{showDetails ? "Less" : "Atmospheric details"}</span>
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
                transition={{ duration: 0.22, ease: "easeOut" }}
                className="overflow-hidden"
              >
                <div className="pt-2 grid grid-cols-2 sm:grid-cols-4 gap-2">
                  {extraTelemetry.map(({ label, value, Icon }) => (
                    <div
                      key={label}
                      className={`rounded-2xl px-2.5 py-2 border text-[11px] backdrop-blur-md ${isDark
                        ? "bg-black/20 border-white/[0.08]"
                        : "bg-white/75 border-slate-900/[0.06]"
                        }`}
                    >
                      <div className="flex items-center gap-1 opacity-65 text-[10px]">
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
    </LiveActivityShell>
  );
});
WeatherCard.displayName = "WeatherCard";

/* -------------------------------------------------------------------------- */
/*  2. Stock Quote Live Activity (Glowing Sparkline Stage + Floating HUD)     */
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

  useEffect(
    () => () => {
      abortRef.current?.abort();
      if (scrubRafRef.current !== null) cancelAnimationFrame(scrubRafRef.current);
    },
    []
  );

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
  const stockSecondary = isUp ? "#14b8a6" : "#f97316";

  const sparkline = useMemo(() => {
    if (history.length < 2) return null;
    const vals =
      prevClose !== null && activeRange === "1d" ? [...history, prevClose] : history;
    const min = Math.min(...vals);
    const max = Math.max(...vals);
    const span = max - min || 1;
    const w = 320;
    const h = 88;
    const padY = 10;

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

    return { linePath, areaPath, w, h, coords, last, prevY };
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
        const ratio = Math.min(
          1,
          Math.max(0, (clientX - rect.left) / (rect.width || 1))
        );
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
      ? Math.max(14, Math.min(86, (activePoint.x / sparkline.w) * 100))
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
    <LiveActivityShell
      isDark={isDark}
      compact={compact}
      accent={strokeColor}
      secondaryAccent={stockSecondary}
      index={index}
    >
      {/* Top Row: Ticker Pill + Editorial Price */}
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <span
              className="inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 text-[11px] font-bold tracking-wider border"
              style={{
                backgroundColor: withAlpha(strokeColor, isDark ? 0.16 : 0.12),
                borderColor: withAlpha(strokeColor, 0.34),
                color: isDark ? "#ffffff" : "#0f172a",
                transition: `background-color ${SMOOTH_COLOR_TRANSITION}, border-color ${SMOOTH_COLOR_TRANSITION}`,
              }}
            >
              <span
                className="h-1.5 w-1.5 rounded-full"
                style={{
                  backgroundColor: strokeColor,
                  transition: `background-color ${SMOOTH_COLOR_TRANSITION}`,
                }}
              />
              {symbol}
            </span>
            {quote.exchange && (
              <span
                className={`text-[10.5px] font-medium truncate ${isDark ? "text-slate-400" : "text-slate-500"
                  }`}
              >
                {quote.exchange}
              </span>
            )}
          </div>
          <h4 className="mt-1.5 text-sm font-medium opacity-85 truncate max-w-[230px]">
            {name}
          </h4>
        </div>

        <div className="text-right shrink-0">
          <div className="text-2xl sm:text-[28px] font-semibold tabular-nums leading-none tracking-tight">
            {formatCurrencyValue(displayPrice, currency)}
          </div>
          <motion.div
            key={`${isUp}-${activeRange}`}
            initial={prefersReducedMotion ? false : { opacity: 0, scale: 0.92 }}
            animate={{ opacity: 1, scale: 1 }}
            transition={popSpring}
            className={`mt-1.5 inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 text-[11px] font-semibold tabular-nums border ${isUp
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

      {/* Interactive Sparkline Stage */}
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
          className={`relative mt-3 pt-3 w-full cursor-crosshair select-none transition-opacity duration-200 ${loadingRange ? "opacity-45" : "opacity-100"
            }`}
        >
          <AnimatePresence>
            {isScrubbing && scrubPctX !== null && (
              <motion.div
                initial={{ opacity: 0, y: 4 }}
                animate={{ opacity: 1, y: 0 }}
                exit={{ opacity: 0, y: 4 }}
                transition={{ duration: 0.12 }}
                style={{ left: `${scrubPctX}%` }}
                className="pointer-events-none absolute -top-1 -translate-x-1/2 z-20 whitespace-nowrap rounded-full px-2.5 py-0.5 text-[10px] font-semibold tabular-nums bg-slate-950/92 text-white border border-white/15 shadow-lg backdrop-blur-md"
              >
                {formatCurrencyValue(displayPrice, currency)}
                {timestamps[hoverIdx] ? ` · ${timestamps[hoverIdx]}` : ""}
              </motion.div>
            )}
          </AnimatePresence>

          <svg
            viewBox={`0 0 ${sparkline.w} ${sparkline.h}`}
            className="w-full h-[88px] overflow-visible"
            aria-label={`${symbol} price chart`}
          >
            <defs>
              <linearGradient id={gradId} x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor={strokeColor} stopOpacity="0.34" />
                <stop offset="72%" stopColor={strokeColor} stopOpacity="0.06" />
                <stop offset="100%" stopColor={strokeColor} stopOpacity="0" />
              </linearGradient>
            </defs>

            {sparkline.prevY !== null && (
              <line
                x1={0}
                y1={sparkline.prevY}
                x2={sparkline.w}
                y2={sparkline.prevY}
                stroke={isDark ? "rgba(255,255,255,0.16)" : "rgba(15,23,42,0.16)"}
                strokeWidth="1"
                strokeDasharray="3 4"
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

            <path
              d={sparkline.linePath}
              fill="none"
              stroke={strokeColor}
              strokeOpacity={isDark ? "0.24" : "0.16"}
              strokeWidth="6.5"
              strokeLinecap="round"
            />

            <motion.path
              key={`line-${activeRange}-${history.length}`}
              d={sparkline.linePath}
              fill="none"
              stroke={strokeColor}
              strokeWidth="2.3"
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
                stroke={isDark ? "rgba(255,255,255,0.28)" : "rgba(15,23,42,0.24)"}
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
                    animate={{ r: [4, 11, 4], opacity: [0.45, 0, 0.45] }}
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
                  r="3.4"
                  fill={strokeColor}
                  stroke={isDark ? "#0b0d14" : "#ffffff"}
                  strokeWidth="1.4"
                />
              </>
            )}
          </svg>
        </div>
      )}

      {/* Timeframe Segmented Control + Live Timestamp */}
      <div className="mt-2 flex items-center justify-between gap-2">
        <div
          role="tablist"
          aria-label="Chart timeframe"
          className={`relative inline-flex items-center rounded-full p-0.5 border ${isDark
            ? "bg-black/25 border-white/[0.08]"
            : "bg-slate-900/[0.05] border-slate-900/[0.06]"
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
                className={`relative z-10 rounded-full px-2.5 py-1 text-[10.5px] font-semibold transition-colors cursor-pointer ${active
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
                    className={`absolute inset-0 rounded-full -z-10 shadow-sm ${isDark ? "bg-white/[0.16]" : "bg-white"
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
              className={`inline-flex items-center gap-1 text-[10.5px] font-medium cursor-pointer ${isDark
                ? "text-rose-300 hover:text-rose-200"
                : "text-rose-600 hover:text-rose-700"
                }`}
            >
              <RefreshCw className="h-2.5 w-2.5" />
              <span className="truncate">{rangeError}</span>
            </button>
          ) : (
            <span
              className={`inline-flex items-center gap-1.5 text-[10.5px] tabular-nums truncate ${isDark ? "text-slate-400" : "text-slate-500"
                }`}
            >
              {loadingRange && <Loader2 className="h-2.5 w-2.5 animate-spin" />}
              <span>{loadingRange ? "Updating…" : hoverLabel}</span>
            </span>
          )}
        </div>
      </div>

      {/* Compact Day Range + Market Footer */}
      {(dayPos !== null || (low52 !== null && high52 !== null) || (volume !== null && volume > 0) || quoteUrl) && (
        <div
          className={`mt-3 pt-3 border-t space-y-2.5 text-[11px] ${isDark ? "border-white/[0.08]" : "border-slate-900/[0.07]"
            }`}
        >
          {dayPos !== null && dayLow !== null && dayHigh !== null && (
            <div className="flex items-center gap-2.5 tabular-nums">
              <span className={isDark ? "text-slate-400" : "text-slate-500"}>
                L {dayLow.toFixed(2)}
              </span>
              <div
                className={`relative h-1.5 flex-1 rounded-full ${isDark ? "bg-white/10" : "bg-slate-200"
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
              <span className={isDark ? "text-slate-200 font-medium" : "text-slate-700 font-medium"}>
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
                whileHover={prefersReducedMotion ? undefined : { x: 1.5 }}
                href={quoteUrl}
                target="_blank"
                rel="noopener noreferrer"
                className={`inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 text-[10.5px] font-semibold shrink-0 border transition-colors ${isDark
                  ? "bg-white/[0.07] border-white/[0.11] text-sky-300 hover:bg-white/[0.14]"
                  : "bg-slate-900/[0.04] border-slate-900/[0.08] text-sky-700 hover:bg-slate-900/[0.08]"
                  }`}
              >
                <span>Chart</span>
                <ArrowUpRight className="h-3 w-3" />
              </motion.a>
            )}
          </div>
        </div>
      )}
    </LiveActivityShell>
  );
});
StockCard.displayName = "StockCard";

/* -------------------------------------------------------------------------- */
/*  3. Color-Adaptive Media Live Activity (Real Artwork Palette + Crossfade)  */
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

const WAVE_BARS = [0.45, 0.95, 0.65, 1, 0.55, 0.8];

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
  const [thumbStage, setThumbStage] = useState<0 | 1 | 2>(0);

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
    setThumbStage(0);
  }, [card.id, p.status, p.volume, card.url, p.url]);

  const isPlaying = status === "playing";
  const animatePlayback = isPlaying && !prefersReducedMotion && pageVisible;
  const mediaUrl = sanitizeUrl(card.url || p.url);
  const ytId = useMemo(() => extractYouTubeId(mediaUrl), [mediaUrl]);
  const explicitArt = sanitizeUrl(p.thumbnail || p.artwork || p.cover_url);

  // Prefer mqdefault.jpg (16:9, zero black letterbox bars + CORS-enabled!) -> fallback hqdefault.jpg
  const thumbUrl = useMemo(() => {
    if (thumbStage >= 2) return null;
    if (explicitArt && thumbStage === 0) return explicitArt;
    if (ytId) {
      return thumbStage === 0
        ? `https://i.ytimg.com/vi/${ytId}/mqdefault.jpg`
        : `https://i.ytimg.com/vi/${ytId}/hqdefault.jpg`;
    }
    return null;
  }, [explicitArt, ytId, thumbStage]);

  // Live color extraction directly from the currently playing track's artwork
  const adaptive = useArtworkPalette(thumbUrl, accent, isDark);
  const liveAccent = adaptive.accent;
  const liveSecondary = adaptive.secondary;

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

  // Smoothly crossfading blurred artwork mood backdrop
  const artworkBackdrop = (
    <AnimatePresence mode="sync" initial={false}>
      {thumbUrl && (
        <motion.div
          key={thumbUrl}
          aria-hidden="true"
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          exit={{ opacity: 0 }}
          transition={{ duration: prefersReducedMotion ? 0.1 : 0.75, ease: [0.22, 1, 0.36, 1] }}
          className="pointer-events-none absolute inset-0 overflow-hidden"
        >
          <img
            src={thumbUrl}
            alt=""
            className={`h-full w-full object-cover scale-150 blur-3xl saturate-200 ${isDark ? "opacity-42" : "opacity-26"
              }`}
          />
          <div
            className="absolute inset-0"
            style={{
              background: isDark
                ? `linear-gradient(155deg, ${withAlpha(liveAccent, 0.14)} 0%, rgba(10,12,20,0.52) 45%, rgba(8,10,16,0.82) 100%)`
                : `linear-gradient(155deg, rgba(255,255,255,0.62) 0%, rgba(248,250,252,0.86) 100%)`,
              transition: `background ${SMOOTH_COLOR_TRANSITION}`,
            }}
          />
        </motion.div>
      )}
    </AnimatePresence>
  );

  return (
    <LiveActivityShell
      isDark={isDark}
      compact={compact}
      accent={liveAccent}
      secondaryAccent={liveSecondary}
      index={index}
      backgroundOverride={isDark ? adaptive.surfaceDark : adaptive.surfaceLight}
      backdropLayer={artworkBackdrop}
    >
      {/* Top Row: Clean Edge-to-Edge Album Art + Track Info + Adaptive Waveform */}
      <div className="flex items-center justify-between gap-3.5">
        <div className="flex items-center gap-3.5 min-w-0 flex-1">
          <div className="relative h-[60px] w-[60px] shrink-0">
            {/* Soft adaptive halo behind album cover */}
            <div
              aria-hidden="true"
              className="pointer-events-none absolute -inset-1 rounded-[20px] blur-md opacity-55"
              style={{
                background: `linear-gradient(135deg, ${withAlpha(liveAccent, 0.65)}, ${withAlpha(liveSecondary, 0.45)})`,
                transition: `background ${SMOOTH_COLOR_TRANSITION}`,
              }}
            />

            {thumbUrl ? (
              <motion.div
                animate={
                  animatePlayback ? { scale: [1, 1.025, 1] } : { scale: 0.96 }
                }
                transition={{
                  duration: 3.6,
                  repeat: animatePlayback ? Infinity : 0,
                  ease: "easeInOut",
                }}
                className="relative h-full w-full overflow-hidden rounded-[18px] border border-white/25 shadow-[0_12px_28px_-8px_rgba(0,0,0,0.65)] bg-black/40"
              >
                <AnimatePresence mode="wait">
                  <motion.img
                    key={thumbUrl}
                    src={thumbUrl}
                    alt={String(p.title || card.title)}
                    loading="lazy"
                    initial={prefersReducedMotion ? false : { opacity: 0, scale: 1.08 }}
                    animate={{ opacity: 1, scale: 1.04 }}
                    exit={{ opacity: 0 }}
                    transition={{ duration: 0.4, ease: "easeOut" }}
                    onError={() => setThumbStage((s) => (s < 2 ? ((s + 1) as 1 | 2) : 2))}
                    className="h-full w-full object-cover"
                  />
                </AnimatePresence>
                <div className="pointer-events-none absolute inset-0 rounded-[18px] ring-1 ring-inset ring-white/20" />
              </motion.div>
            ) : (
              <motion.div
                animate={animatePlayback ? { rotate: 360 } : { rotate: 0 }}
                transition={{
                  duration: 8,
                  repeat: animatePlayback ? Infinity : 0,
                  ease: "linear",
                }}
                className={`relative flex h-full w-full items-center justify-center rounded-full border shadow-lg ${isDark
                  ? "bg-gradient-to-br from-slate-800 via-slate-900 to-black border-white/20"
                  : "bg-gradient-to-br from-white via-slate-100 to-slate-200 border-slate-300"
                  }`}
              >
                <Disc3
                  className="h-7 w-7"
                  style={{
                    color: liveAccent,
                    transition: `color ${SMOOTH_COLOR_TRANSITION}`,
                  }}
                />
              </motion.div>
            )}
          </div>

          <div className="min-w-0 flex-1">
            <h4 className="text-[15px] font-semibold tracking-tight truncate">
              {p.title || card.title}
            </h4>
            <p
              className={`mt-0.5 text-xs font-medium truncate ${isDark ? "text-white/75" : "text-slate-600"
                }`}
            >
              {p.artist || card.subtitle || "Media Player"}
            </p>
            <div className="mt-1.5 flex items-center gap-2">
              <span
                className={`inline-flex items-center gap-1.5 text-[10.5px] font-medium ${isDark ? "text-white/65" : "text-slate-500"
                  }`}
              >
                <span
                  className={`h-1.5 w-1.5 rounded-full ${animatePlayback ? "animate-pulse" : ""}`}
                  style={{
                    backgroundColor: isPlaying ? liveAccent : "#94a3b8",
                    transition: `background-color ${SMOOTH_COLOR_TRANSITION}`,
                  }}
                />
                {isPlaying ? "Playing" : "Paused"}
              </span>
              {mediaUrl && (
                <a
                  href={mediaUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  className={`inline-flex items-center gap-0.5 text-[10.5px] font-semibold transition-opacity hover:opacity-100 ${isDark ? "text-white/80" : "text-slate-700"
                    }`}
                >
                  <span>Open</span>
                  <ExternalLink className="h-2.5 w-2.5" />
                </a>
              )}
            </div>
          </div>
        </div>

        {/* Dynamic Island Color-Adaptive Live Waveform */}
        <div
          aria-hidden="true"
          style={{
            borderColor: withAlpha(liveAccent, isDark ? 0.28 : 0.2),
            backgroundColor: withAlpha(liveAccent, isDark ? 0.12 : 0.08),
            transition: `background-color ${SMOOTH_COLOR_TRANSITION}, border-color ${SMOOTH_COLOR_TRANSITION}`,
          }}
          className="flex items-center gap-[3px] h-7 px-2.5 rounded-full border backdrop-blur-md shrink-0"
        >
          {WAVE_BARS.map((peak, i) => (
            <motion.span
              key={i}
              className="w-[2.5px] h-4 rounded-full origin-center"
              style={{
                backgroundColor: isPlaying
                  ? i % 2 === 0
                    ? liveAccent
                    : liveSecondary
                  : isDark
                    ? "rgba(255,255,255,0.35)"
                    : "rgba(15,23,42,0.3)",
                transition: `background-color ${SMOOTH_COLOR_TRANSITION}`,
              }}
              animate={
                animatePlayback
                  ? { scaleY: [0.22, peak, 0.3, peak * 0.75, 0.22] }
                  : { scaleY: 0.22 }
              }
              transition={{
                duration: 0.9 + i * 0.11,
                repeat: animatePlayback ? Infinity : 0,
                ease: "easeInOut",
              }}
            />
          ))}
        </div>
      </div>

      {/* Bottom Unified Control Dock: Adaptive Transport + Dual-Tone Volume Pill */}
      <div
        className={`mt-4 flex flex-wrap sm:flex-nowrap items-center gap-3 rounded-[20px] px-3 py-2 border backdrop-blur-xl ${isDark
          ? "bg-black/30 border-white/[0.11]"
          : "bg-white/75 border-slate-900/[0.07]"
          }`}
      >
        {/* Transport Buttons */}
        <div className="flex items-center gap-1 shrink-0">
          <motion.button
            type="button"
            whileHover={prefersReducedMotion ? undefined : { scale: 1.08 }}
            whileTap={prefersReducedMotion ? undefined : { scale: 0.88 }}
            onClick={() => sendMediaAction("prev")}
            className={`flex h-8 w-8 items-center justify-center rounded-full transition-colors cursor-pointer ${isDark
              ? "hover:bg-white/12 text-white/80 hover:text-white"
              : "hover:bg-slate-900/10 text-slate-700"
              }`}
            aria-label="Previous track"
            title="Previous track"
          >
            <SkipBack className="h-4 w-4 fill-current" />
          </motion.button>

          <motion.button
            type="button"
            whileHover={prefersReducedMotion ? undefined : { scale: 1.06 }}
            whileTap={prefersReducedMotion ? undefined : { scale: 0.9 }}
            onClick={() => sendMediaAction("play_pause")}
            style={
              isPlaying
                ? {
                  background: `linear-gradient(135deg, ${liveAccent}, ${liveSecondary})`,
                  boxShadow: `0 6px 20px -3px ${withAlpha(liveAccent, 0.75)}, inset 0 1px 0 rgba(255,255,255,0.28)`,
                  transition: `background ${SMOOTH_COLOR_TRANSITION}, box-shadow ${SMOOTH_COLOR_TRANSITION}`,
                }
                : undefined
            }
            className={`flex h-9 w-9 items-center justify-center rounded-full shadow-md cursor-pointer transition-colors ${isPlaying
              ? "text-white"
              : isDark
                ? "bg-white text-slate-950 hover:bg-white/90"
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
            whileHover={prefersReducedMotion ? undefined : { scale: 1.08 }}
            whileTap={prefersReducedMotion ? undefined : { scale: 0.88 }}
            onClick={() => sendMediaAction("next")}
            className={`flex h-8 w-8 items-center justify-center rounded-full transition-colors cursor-pointer ${isDark
              ? "hover:bg-white/12 text-white/80 hover:text-white"
              : "hover:bg-slate-900/10 text-slate-700"
              }`}
            aria-label="Next track"
            title="Next track"
          >
            <SkipForward className="h-4 w-4 fill-current" />
          </motion.button>
        </div>

        {/* Hairline Divider */}
        <div
          aria-hidden="true"
          className={`hidden sm:block h-5 w-[1px] shrink-0 ${isDark ? "bg-white/12" : "bg-slate-900/10"
            }`}
        />

        {/* Control-Center Thick Glass Volume Slider */}
        <div className="flex items-center gap-2 flex-1 min-w-[140px]">
          <button
            type="button"
            onClick={toggleMute}
            className={`p-1 rounded-full transition-colors cursor-pointer ${isDark
              ? "text-white/75 hover:text-white hover:bg-white/10"
              : "text-slate-600 hover:text-slate-950 hover:bg-slate-900/5"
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
            className={`relative flex-1 cursor-pointer rounded-full overflow-hidden transition-all duration-150 focus:outline-none focus-visible:ring-2 focus-visible:ring-sky-400 ${isDraggingVol ? "h-3.5" : "h-2"
              } ${isDark ? "bg-white/15" : "bg-slate-900/12"}`}
          >
            <div
              className="h-full w-full origin-left rounded-full"
              style={{
                transform: `scaleX(${volume / 100})`,
                background: isDark
                  ? `linear-gradient(90deg, rgba(255,255,255,0.88), ${liveAccent} 55%, ${liveSecondary})`
                  : `linear-gradient(90deg, ${liveAccent}, ${liveSecondary})`,
                transition: `background ${SMOOTH_COLOR_TRANSITION}`,
              }}
            />
          </div>

          <span
            className={`text-[11px] font-semibold tabular-nums w-8 text-right ${isDark ? "text-white/75" : "text-slate-600"
              }`}
          >
            {volume}%
          </span>
        </div>
      </div>
    </LiveActivityShell>
  );
});
MediaCard.displayName = "MediaCard";

/* -------------------------------------------------------------------------- */
/*  4. Chronometer Live Activity (StandBy Dial + Hero Tabular Readout)        */
/* -------------------------------------------------------------------------- */

const TIMER_EXTEND_PRESETS = [
  { label: "+30s", sec: 30 },
  { label: "+1m", sec: 60 },
  { label: "+5m", sec: 300 },
] as const;

const DIAL_TICKS = Array.from({ length: 24 }, (_, i) => i * 15);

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
  const progressRatio = isStopwatch
    ? (displaySeconds % 60) / 60
    : totalDurationSec > 0
      ? Math.max(0, Math.min(1, displaySeconds / totalDurationSec))
      : 1;
  const isFinished = !isStopwatch && displaySeconds === 0 && totalDurationSec > 0;
  const isUrgent = !isStopwatch && running && displaySeconds > 0 && displaySeconds <= 10;
  const activeColor = isFinished ? "#34d399" : isUrgent ? "#fbbf24" : accent;

  const radius = 23;
  const circumference = 2 * Math.PI * radius;
  const dashOffset = circumference * (1 - progressRatio);

  return (
    <LiveActivityShell isDark={isDark} compact={compact} accent={activeColor} index={index}>
      <div className="flex items-center justify-between gap-4">
        {/* Left: Precision Watch-Face Dial + Hero Monospace Time */}
        <div className="flex items-center gap-4 min-w-0">
          <div className="relative flex h-14 w-14 shrink-0 items-center justify-center">
            {isFinished && !prefersReducedMotion && (
              <motion.span
                className="absolute inset-0 rounded-full border-2 border-emerald-400"
                animate={{ scale: [1, 1.38], opacity: [0.75, 0] }}
                transition={{ duration: 1.3, repeat: Infinity, ease: "easeOut" }}
              />
            )}
            <svg className="h-14 w-14 -rotate-90" viewBox="0 0 56 56">
              {DIAL_TICKS.map((deg) => (
                <line
                  key={deg}
                  x1="28"
                  y1="3.5"
                  x2="28"
                  y2={deg % 90 === 0 ? "7" : "5.5"}
                  transform={`rotate(${deg} 28 28)`}
                  stroke={
                    isDark
                      ? deg % 90 === 0
                        ? "rgba(255,255,255,0.28)"
                        : "rgba(255,255,255,0.12)"
                      : deg % 90 === 0
                        ? "rgba(15,23,42,0.28)"
                        : "rgba(15,23,42,0.12)"
                  }
                  strokeWidth={deg % 90 === 0 ? "1.3" : "1"}
                  strokeLinecap="round"
                />
              ))}
              <circle
                cx="28"
                cy="28"
                r={radius}
                fill="none"
                stroke={isDark ? "rgba(255,255,255,0.08)" : "rgba(15,23,42,0.08)"}
                strokeWidth="3"
              />
              <circle
                cx="28"
                cy="28"
                r={radius}
                fill="none"
                stroke={activeColor}
                strokeWidth="3.2"
                strokeLinecap="round"
                strokeDasharray={circumference}
                strokeDashoffset={dashOffset}
                style={{
                  transition: `stroke-dashoffset 0.3s ease-out, stroke ${SMOOTH_COLOR_TRANSITION}`,
                }}
              />
            </svg>
            <TimerIcon
              className="absolute h-4 w-4"
              style={{
                color: activeColor,
                transition: `color ${SMOOTH_COLOR_TRANSITION}`,
              }}
            />
          </div>

          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <span
                className="h-1.5 w-1.5 rounded-full shrink-0"
                style={{
                  backgroundColor: running || isFinished ? activeColor : "#94a3b8",
                  transition: `background-color ${SMOOTH_COLOR_TRANSITION}`,
                }}
              />
              <h4 className="text-xs font-semibold uppercase tracking-wider opacity-70 truncate">
                {card.title}
              </h4>
            </div>

            <motion.div
              animate={
                isFinished && !prefersReducedMotion
                  ? { scale: [1, 1.04, 1] }
                  : { scale: 1 }
              }
              transition={
                isFinished && !prefersReducedMotion
                  ? { duration: 1, repeat: Infinity }
                  : { duration: 0.15 }
              }
              style={{
                color: isUrgent || isFinished ? activeColor : undefined,
                transition: `color ${SMOOTH_COLOR_TRANSITION}`,
              }}
              className="mt-0.5 text-[34px] sm:text-[38px] font-mono font-light tabular-nums leading-none tracking-tight"
            >
              {formatted}
            </motion.div>
          </div>
        </div>

        {/* Right: Circular Liquid Glass Controls */}
        <div className="flex items-center gap-2 shrink-0">
          {isStopwatch && (
            <motion.button
              type="button"
              whileHover={prefersReducedMotion ? undefined : { scale: 1.07 }}
              whileTap={prefersReducedMotion ? undefined : { scale: 0.9 }}
              onClick={handleLap}
              disabled={!running && displaySeconds === 0}
              className={`flex h-10 w-10 items-center justify-center rounded-full border cursor-pointer disabled:opacity-40 transition-colors ${isDark
                ? "bg-white/[0.08] border-white/[0.14] hover:bg-white/[0.15] text-white"
                : "bg-slate-900/[0.05] border-slate-900/[0.1] hover:bg-slate-900/[0.1] text-slate-800"
                }`}
              aria-label="Record lap"
              title="Record lap"
            >
              <Flag className="h-4 w-4" />
            </motion.button>
          )}

          <motion.button
            type="button"
            whileHover={prefersReducedMotion ? undefined : { rotate: -35, scale: 1.06 }}
            whileTap={prefersReducedMotion ? undefined : { scale: 0.9 }}
            onClick={handleReset}
            className={`flex h-10 w-10 items-center justify-center rounded-full border cursor-pointer transition-colors ${isDark
              ? "bg-white/[0.08] border-white/[0.14] hover:bg-white/[0.15] text-white/85"
              : "bg-slate-900/[0.05] border-slate-900/[0.1] hover:bg-slate-900/[0.1] text-slate-700"
              }`}
            aria-label="Reset"
            title="Reset"
          >
            <RotateCcw className="h-4 w-4" />
          </motion.button>

          <motion.button
            type="button"
            whileHover={prefersReducedMotion ? undefined : { scale: 1.07 }}
            whileTap={prefersReducedMotion ? undefined : { scale: 0.9 }}
            onClick={handleToggleRun}
            className="flex h-11 w-11 items-center justify-center rounded-full text-white cursor-pointer shadow-lg"
            style={{
              backgroundColor: activeColor,
              boxShadow: `0 8px 22px -6px ${withAlpha(activeColor, 0.72)}`,
              transition: `background-color ${SMOOTH_COLOR_TRANSITION}, box-shadow ${SMOOTH_COLOR_TRANSITION}`,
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
        </div>
      </div>

      {/* Timer Footer: Slim Progress Line + Quick Extend Pills */}
      {!isStopwatch && (
        <div className="mt-4 space-y-2.5">
          {totalDurationSec > 0 && (
            <div
              className={`h-1.5 w-full overflow-hidden rounded-full ${isDark ? "bg-white/10" : "bg-slate-900/10"
                }`}
            >
              <div
                className="h-full w-full origin-left rounded-full"
                style={{
                  transform: `scaleX(${progressRatio})`,
                  background: `linear-gradient(90deg, ${withAlpha(activeColor, 0.65)}, ${activeColor})`,
                  transition: `transform 0.3s ease-out, background ${SMOOTH_COLOR_TRANSITION}`,
                }}
              />
            </div>
          )}

          <div className="flex items-center justify-between gap-2">
            <span
              className={`text-[11px] font-medium ${isDark ? "text-white/55" : "text-slate-500"
                }`}
            >
              {isFinished
                ? "Time's up!"
                : running
                  ? isUrgent
                    ? "Almost done"
                    : "Counting down"
                  : "Paused"}
            </span>

            <div className="flex items-center gap-1.5">
              {TIMER_EXTEND_PRESETS.map((preset) => (
                <motion.button
                  key={preset.label}
                  type="button"
                  whileHover={prefersReducedMotion ? undefined : { scale: 1.05 }}
                  whileTap={prefersReducedMotion ? undefined : { scale: 0.94 }}
                  onClick={() => handleExtend(preset.sec)}
                  className={`inline-flex items-center gap-0.5 rounded-full px-2.5 py-0.5 text-[10.5px] font-semibold border cursor-pointer transition-colors ${isDark
                    ? "bg-white/[0.06] border-white/[0.11] text-white/85 hover:bg-white/[0.14]"
                    : "bg-slate-900/[0.04] border-slate-900/[0.08] text-slate-700 hover:bg-slate-900/[0.09]"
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

      {/* Stopwatch Laps */}
      {isStopwatch && laps.length > 0 && (
        <div
          className={`mt-3.5 pt-3 border-t flex flex-wrap gap-1.5 ${isDark ? "border-white/[0.08]" : "border-slate-900/[0.07]"
            }`}
        >
          {laps.map((lap, i) => (
            <span
              key={`${lap.total}-${i}`}
              className={`inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-[10.5px] font-mono tabular-nums border ${i === 0
                ? isDark
                  ? "bg-white/[0.12] border-white/[0.18] text-white"
                  : "bg-slate-900 text-white border-slate-900"
                : isDark
                  ? "bg-white/[0.05] border-white/[0.08] text-slate-300"
                  : "bg-slate-900/[0.04] border-slate-900/[0.08] text-slate-700"
                }`}
            >
              <span className="opacity-60">#{laps.length - i}</span>
              <span className="font-semibold">{formatDuration(lap.total)}</span>
              <span className="opacity-65">+{formatDuration(lap.split)}</span>
            </span>
          ))}
        </div>
      )}
    </LiveActivityShell>
  );
});
TimerCard.displayName = "TimerCard";

/* -------------------------------------------------------------------------- */
/*  5. Reminders Live Activity (Mini Progress Ring + Clean Apple List Sheet)  */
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

  const initialCompleted = useMemo(
    () =>
      new Set(
        keyedReminders
          .filter(({ rem }) => Boolean(rem?.done))
          .map(({ itemKey }) => itemKey)
      ),
    [keyedReminders]
  );

  const [completedKeys, setCompletedKeys] = useState<Set<string>>(
    () => initialCompleted
  );
  const [expanded, setExpanded] = useState<boolean>(false);
  const [hideDone, setHideDone] = useState<boolean>(false);

  useEffect(() => {
    setCompletedKeys(initialCompleted);
    setExpanded(false);
    setHideDone(false);
  }, [card.id, initialCompleted]);

  const toggleItem = useCallback((itemKey: string, reminderId?: string) => {
    sfx.playClick?.();
    setCompletedKeys((prev) => {
      const next = new Set(prev);
      if (next.has(itemKey)) next.delete(itemKey);
      else next.add(itemKey);
      return next;
    });
    if (!reminderId) return;
    fetch(`/api/reminders/${encodeURIComponent(reminderId)}/toggle`, {
      method: "POST",
    })
      .then((res) => {
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
      })
      .catch(() => {
        setCompletedKeys((prev) => {
          const reverted = new Set(prev);
          if (reverted.has(itemKey)) reverted.delete(itemKey);
          else reverted.add(itemKey);
          return reverted;
        });
      });
  }, []);

  const doneCount = completedKeys.size;
  const totalCount = reminders.length;
  const allDone = totalCount > 0 && doneCount >= totalCount;
  const progressRatio = totalCount > 0 ? doneCount / totalCount : 0;
  const ringColor = allDone ? "#34d399" : accent;
  const ringCircumference = 2 * Math.PI * 14;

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
    <LiveActivityShell
      isDark={isDark}
      compact={compact}
      accent={ringColor}
      index={index}
    >
      {/* Header with Mini Completion Ring */}
      <div
        className={`flex items-center justify-between gap-3 ${
          totalCount > 0 ? "mb-3" : ""
        }`}
      >
        <div className="flex items-center gap-3 min-w-0">
          <div className="relative flex h-9 w-9 shrink-0 items-center justify-center">
            <svg className="h-9 w-9 -rotate-90" viewBox="0 0 36 36">
              <circle
                cx="18"
                cy="18"
                r="14"
                fill="none"
                stroke={isDark ? "rgba(255,255,255,0.12)" : "rgba(15,23,42,0.10)"}
                strokeWidth="2.5"
              />
              {totalCount > 0 && (
                <circle
                  cx="18"
                  cy="18"
                  r="14"
                  fill="none"
                  stroke={ringColor}
                  strokeWidth="2.5"
                  strokeLinecap="round"
                  strokeDasharray={ringCircumference}
                  strokeDashoffset={ringCircumference * (1 - progressRatio)}
                  style={{
                    transition: `stroke-dashoffset 0.35s ease-out, stroke ${SMOOTH_COLOR_TRANSITION}`,
                  }}
                />
              )}
            </svg>
            {allDone ? (
              <CheckCheck className="absolute h-3.5 w-3.5 text-emerald-400" />
            ) : (
              <Bell
                className={`absolute h-3.5 w-3.5 ${
                  totalCount === 0 ? (isDark ? "opacity-55" : "opacity-45") : ""
                }`}
                style={{ color: totalCount === 0 ? (isDark ? "#e2e8f0" : "#475569") : ringColor }}
              />
            )}
          </div>

          <div className="min-w-0">
            <h4 className="text-sm font-semibold tracking-tight truncate">
              {card.title}
            </h4>
            {totalCount > 0 ? (
              <p
                className={`text-[11px] tabular-nums ${isDark ? "text-white/55" : "text-slate-500"
                  }`}
              >
                {allDone
                  ? "All caught up"
                  : `${doneCount} of ${totalCount} done`}
              </p>
            ) : card.subtitle && !/^\d+$/.test(card.subtitle.trim()) ? (
              <p
                className={`text-[11.5px] leading-snug line-clamp-2 ${isDark ? "text-white/60" : "text-slate-500"
                  }`}
              >
                {card.subtitle}
              </p>
            ) : null}
          </div>
        </div>

        {totalCount > 0 && (
          <div className="flex items-center gap-1.5 shrink-0">
            {doneCount > 0 && (
              <button
                type="button"
                onClick={() => {
                  sfx.playClick?.();
                  setHideDone((h) => !h);
                }}
                className={`rounded-full px-2.5 py-0.5 text-[10px] font-semibold border cursor-pointer transition-colors ${hideDone
                  ? isDark
                    ? "bg-white text-slate-950 border-white"
                    : "bg-slate-900 text-white border-slate-900"
                  : isDark
                    ? "bg-white/[0.06] border-white/[0.11] text-white/80 hover:bg-white/[0.12]"
                    : "bg-slate-900/[0.04] border-slate-900/[0.08] text-slate-600 hover:bg-slate-900/[0.08]"
                  }`}
              >
                {hideDone ? "Show all" : "Hide done"}
              </button>
            )}
            <span
              className={`rounded-full px-2.5 py-0.5 text-[10px] font-semibold tabular-nums transition-colors duration-500 ${allDone
                ? "bg-emerald-500/20 text-emerald-300"
                : isDark
                  ? "bg-white/[0.08] text-white/85"
                  : "bg-slate-900/[0.06] text-slate-700"
                }`}
            >
              {Math.max(0, totalCount - doneCount)} left
            </span>
          </div>
        )}
      </div>

      {/* Clean Grouped List Sheet */}
      {reminders.length === 0 ? null : visibleReminders.length === 0 ? (
        <p className={`text-xs py-3 text-center ${isDark ? "text-white/55" : "text-slate-500"}`}>
          All reminders completed.
        </p>
      ) : (
        <>
          <div
            className={`rounded-[18px] border divide-y overflow-hidden max-h-60 overflow-y-auto ${isDark
              ? "bg-black/22 border-white/[0.08] divide-white/[0.06]"
              : "bg-white/75 border-slate-900/[0.07] divide-slate-900/[0.06]"
              }`}
          >
            {visibleReminders.map(({ rem, itemKey }) => {
              const isDone = completedKeys.has(itemKey);
              let timeText = rem.time_str || rem.time || rem.trigger_at || "";
              if (!timeText && rem.target_time) {
                const parsed = new Date(rem.target_time);
                if (!Number.isNaN(parsed.getTime())) {
                  timeText = parsed.toLocaleString(undefined, {
                    month: "short",
                    day: "numeric",
                    hour: "numeric",
                    minute: "2-digit",
                  });
                }
              }
              const priority =
                rem.priority === "high" ||
                  rem.priority === "medium" ||
                  rem.priority === "low"
                  ? rem.priority
                  : null;

              return (
                <button
                  key={itemKey}
                  type="button"
                  onClick={() => toggleItem(itemKey, rem.id ? String(rem.id) : undefined)}
                  className={`w-full flex items-center justify-between gap-3 px-3.5 py-2.5 text-left text-xs transition-colors cursor-pointer ${isDark ? "hover:bg-white/[0.05]" : "hover:bg-slate-900/[0.03]"
                    }`}
                >
                  <span className="flex items-center gap-3 min-w-0">
                    <motion.span
                      animate={
                        isDone && !prefersReducedMotion ? { scale: [0.8, 1.12, 1] } : undefined
                      }
                      transition={{ duration: 0.2 }}
                      className={`flex h-[18px] w-[18px] shrink-0 items-center justify-center rounded-full border transition-colors ${isDone
                        ? "border-emerald-400 bg-emerald-500 text-white"
                        : isDark
                          ? "border-white/30"
                          : "border-slate-300"
                        }`}
                    >
                      {isDone && <Check className="h-2.5 w-2.5 stroke-[3]" />}
                    </motion.span>
                    <span
                      className={`truncate font-medium transition-opacity ${isDone ? "line-through opacity-45" : ""
                        }`}
                    >
                      {rem.message || rem.text || rem.title || "Reminder"}
                    </span>
                  </span>
                  <span className="flex items-center gap-1.5 shrink-0">
                    {priority && !isDone && (
                      <span
                        className={`rounded-full px-1.5 py-0.5 text-[9px] font-bold uppercase tracking-wide ${priority === "high"
                          ? "bg-rose-500/20 text-rose-400"
                          : priority === "medium"
                            ? "bg-amber-500/20 text-amber-400"
                            : isDark
                              ? "bg-white/[0.07] text-white/60"
                              : "bg-slate-900/[0.06] text-slate-500"
                          }`}
                      >
                        {priority}
                      </span>
                    )}
                    {timeText && (
                      <span
                        className={`rounded-full px-2 py-0.5 text-[10px] font-semibold tabular-nums ${isDark
                          ? "bg-white/[0.07] text-white/70"
                          : "bg-slate-900/[0.05] text-slate-600"
                          }`}
                      >
                        {timeText}
                      </span>
                    )}
                  </span>
                </button>
              );
            })}
          </div>

          {filteredReminders.length > 4 && (
            <button
              type="button"
              onClick={() => setExpanded((e) => !e)}
              className={`mt-2.5 inline-flex items-center gap-1 text-[11px] font-semibold cursor-pointer ${isDark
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
    </LiveActivityShell>
  );
});
ReminderCard.displayName = "ReminderCard";

/* -------------------------------------------------------------------------- */
/*  6. Interactive Action / Confirmation / Link Banner                        */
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

  useEffect(
    () => () => {
      if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
    },
    []
  );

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
    ? "#fb7185"
    : isConfirm
      ? "#fbbf24"
      : done
        ? "#34d399"
        : accent;

  return (
    <LiveActivityShell isDark={isDark} compact={compact} accent={cardAccent} index={index}>
      <div className="flex items-center justify-between gap-3.5">
        <div className="flex items-center gap-3.5 min-w-0">
          <div
            className="relative flex h-12 w-12 shrink-0 items-center justify-center rounded-[18px] border"
            style={{
              background: `linear-gradient(145deg, ${withAlpha(cardAccent, isDark ? 0.24 : 0.16)}, ${withAlpha(cardAccent, isDark ? 0.08 : 0.05)})`,
              borderColor: withAlpha(cardAccent, isDark ? 0.34 : 0.24),
              color: cardAccent,
              transition: `background ${SMOOTH_COLOR_TRANSITION}, border-color ${SMOOTH_COLOR_TRANSITION}, color ${SMOOTH_COLOR_TRANSITION}`,
            }}
          >
            {isConfirm ? (
              <ShieldAlert className="h-5 w-5" />
            ) : isLink ? (
              <Link2 className="h-[18px] w-[18px]" />
            ) : done ? (
              <Check className="h-5 w-5" />
            ) : (
              <Sparkles className="h-[18px] w-[18px]" />
            )}
          </div>

          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <h4 className="text-sm font-semibold tracking-tight truncate">
                {card.title}
              </h4>
              {card.badge && (
                <span
                  className="rounded-full px-2 py-0.5 text-[10px] font-semibold shrink-0 border"
                  style={{
                    backgroundColor: withAlpha(cardAccent, 0.14),
                    borderColor: withAlpha(cardAccent, 0.28),
                    color: isDark ? "#f8fafc" : "#0f172a",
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
                  className={`text-xs truncate mt-0.5 ${isDark ? "text-white/60" : "text-slate-500"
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
                className={`flex h-9 w-9 items-center justify-center rounded-full border text-xs transition-colors cursor-pointer ${copied
                  ? "border-emerald-400/40 bg-emerald-500/18 text-emerald-300"
                  : isDark
                    ? "border-white/14 bg-white/[0.06] hover:bg-white/[0.14] text-white/80"
                    : "border-slate-900/10 bg-slate-900/[0.04] hover:bg-slate-900/[0.08] text-slate-600"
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
                className="inline-flex items-center gap-1.5 rounded-full px-4 py-2 text-xs font-semibold text-white shadow-md"
                style={{
                  background: `linear-gradient(135deg, ${accent}, ${withAlpha(accent, 0.82)})`,
                  boxShadow: `0 8px 20px -6px ${withAlpha(accent, 0.68)}, inset 0 1px 0 rgba(255,255,255,0.28)`,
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
                className="inline-flex items-center gap-1.5 rounded-full px-4 py-2 text-xs font-semibold text-white shadow-md transition-colors cursor-pointer disabled:cursor-default disabled:opacity-85"
                style={{
                  background: `linear-gradient(135deg, ${cardAccent}, ${withAlpha(cardAccent, 0.84)})`,
                  boxShadow: `0 8px 20px -6px ${withAlpha(cardAccent, 0.68)}, inset 0 1px 0 rgba(255,255,255,0.28)`,
                  transition: `background ${SMOOTH_COLOR_TRANSITION}, box-shadow ${SMOOTH_COLOR_TRANSITION}`,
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
    </LiveActivityShell>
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
        className={`relative w-full pointer-events-auto ${compact ? "space-y-3" : "mx-auto mt-4 mb-3 max-w-xl space-y-3.5 z-30"
          }`}
      >
        <AnimatePresence mode="popLayout" initial={false}>
          {cards.map((card, index) => (
            <motion.div
              key={card.id}
              layout
              initial={{ opacity: 0, y: 16, scale: 0.97 }}
              animate={{ opacity: 1, y: 0, scale: 1 }}
              exit={{ opacity: 0, y: -10, scale: 0.98 }}
              transition={{ type: "spring", stiffness: 360, damping: 30, mass: 0.8 }}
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