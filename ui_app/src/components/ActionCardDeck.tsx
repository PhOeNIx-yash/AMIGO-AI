import React, { useState, useEffect, useMemo } from "react";
import { motion } from "motion/react";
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

interface ActionCardDeckProps {
  cards: ActionCardItem[];
  colorTheme?: ColorTheme;
  isDark?: boolean;
  compact?: boolean;
  onExecuteAction?: (card: ActionCardItem) => Promise<void> | void;
}

function getCardShellClass(isDark: boolean, compact?: boolean) {
  return `relative overflow-hidden rounded-2xl border backdrop-blur-xl transition-all ${
    compact ? "p-3.5" : "p-4 sm:p-5"
  } ${
    isDark
      ? "bg-white/[0.045] border-white/[0.1] text-slate-100 shadow-[0_12px_40px_rgba(0,0,0,0.45)]"
      : "bg-white/80 border-slate-200/80 text-slate-900 shadow-[0_10px_30px_rgba(15,23,42,0.08)]"
  }`;
}

/* -------------------------------------------------------------------------- */
/*  1. Weather Card                                                           */
/* -------------------------------------------------------------------------- */
const WeatherCard: React.FC<{
  card: ActionCardItem;
  isDark: boolean;
  compact?: boolean;
}> = ({ card, isDark, compact }) => {
  const [unit, setUnit] = useState<"C" | "F">("C");
  const p = card.payload || {};
  const temp = unit === "C" ? (p.temp_c ?? p.temperature ?? "--") : (p.temp_f ?? "--");
  const feels = unit === "C" ? (p.feels_like_c ?? temp) : undefined;
  const condition = String(p.condition || card.subtitle || "Clear");
  const city = String(p.city || card.title || "Local Weather");
  const humidity = p.humidity ?? "--";
  const wind = p.wind_kmph ?? p.wind_speed ?? "--";
  const uv = p.uv_index ?? "0";
  const iconType = String(p.icon_type || condition).toLowerCase();

  const WeatherIcon = useMemo(() => {
    if (iconType.includes("rain") || iconType.includes("drizzle")) return CloudRain;
    if (iconType.includes("snow") || iconType.includes("ice")) return CloudSnow;
    if (iconType.includes("thunder") || iconType.includes("storm")) return CloudLightning;
    if (iconType.includes("fog") || iconType.includes("mist") || iconType.includes("haze")) return CloudFog;
    if (iconType.includes("cloud") || iconType.includes("overcast")) return Cloud;
    return Sun;
  }, [iconType]);

  return (
    <div className={getCardShellClass(isDark, compact)}>
      <div
        className="pointer-events-none absolute -right-10 -top-10 h-36 w-36 rounded-full opacity-25 blur-2xl"
        style={{
          background: iconType.includes("rain")
            ? "radial-gradient(circle, #38bdf8, transparent)"
            : "radial-gradient(circle, #fbbf24, transparent)",
        }}
      />
      <div className="relative flex items-start justify-between gap-3">
        <div className="flex items-center gap-3">
          <div
            className={`flex h-11 w-11 items-center justify-center rounded-xl border ${
              isDark ? "bg-sky-500/15 border-sky-400/25 text-sky-300" : "bg-sky-50 border-sky-200 text-sky-600"
            }`}
          >
            <WeatherIcon className="h-6 w-6" />
          </div>
          <div>
            <div className="flex items-center gap-2">
              <h4 className="text-sm sm:text-base font-semibold tracking-tight">{city}</h4>
              <span
                className={`rounded-full px-2 py-0.5 text-[10px] font-medium ${
                  isDark ? "bg-white/[0.08] text-slate-300" : "bg-slate-100 text-slate-600"
                }`}
              >
                {condition}
              </span>
            </div>
            <p className={`text-xs mt-0.5 ${isDark ? "text-slate-400" : "text-slate-500"}`}>
              Live local forecast
            </p>
          </div>
        </div>

        <button
          type="button"
          onClick={() => {
            sfx.playClick?.();
            setUnit((u) => (u === "C" ? "F" : "C"));
          }}
          className="text-right group cursor-pointer"
          title="Toggle °C / °F"
        >
          <span className="text-2xl sm:text-3xl font-semibold tracking-tight tabular-nums">
            {temp}°{unit}
          </span>
        </button>
      </div>

      <div className="relative mt-3.5 grid grid-cols-3 gap-2">
        {[
          { icon: Thermometer, label: "Feels Like", val: feels !== undefined ? `${feels}°${unit}` : `${temp}°${unit}` },
          { icon: Droplets, label: "Humidity", val: `${humidity}%` },
          { icon: Wind, label: "Wind / UV", val: `${wind} km/h · UV ${uv}` },
        ].map((stat) => (
          <div
            key={stat.label}
            className={`rounded-xl px-2.5 py-2 border ${
              isDark ? "bg-white/[0.03] border-white/[0.06]" : "bg-slate-50/90 border-slate-200/70"
            }`}
          >
            <div className={`flex items-center gap-1 text-[10px] ${isDark ? "text-slate-400" : "text-slate-500"}`}>
              <stat.icon className="h-3 w-3" />
              <span>{stat.label}</span>
            </div>
            <div className="mt-0.5 text-xs font-medium tabular-nums truncate">{stat.val}</div>
          </div>
        ))}
      </div>
    </div>
  );
};

/* -------------------------------------------------------------------------- */
/*  2. Stock Quote Card with Sparkline                                        */
/* -------------------------------------------------------------------------- */
const StockCard: React.FC<{
  card: ActionCardItem;
  isDark: boolean;
  compact?: boolean;
}> = ({ card, isDark, compact }) => {
  const p = card.payload || {};
  const symbol = String(p.symbol || card.subtitle || "STOCK");
  const name = String(p.name || card.title || symbol);
  const price = Number(p.price ?? 0);
  const change = Number(p.change ?? 0);
  const changePct = Number(p.change_pct ?? 0);
  const currency = String(p.currency || "USD");
  const isUp = change >= 0;
  const history: number[] = Array.isArray(p.history)
    ? p.history.map(Number).filter((n) => Number.isFinite(n))
    : [];

  const sparkline = useMemo(() => {
    if (history.length < 2) return null;
    const min = Math.min(...history);
    const max = Math.max(...history);
    const span = max - min || 1;
    const w = 240;
    const h = 52;
    const pts = history.map((v, i) => {
      const x = (i / (history.length - 1)) * w;
      const y = h - ((v - min) / span) * (h - 8) - 4;
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    });
    const linePath = `M ${pts.join(" L ")}`;
    const areaPath = `${linePath} L ${w},${h} L 0,${h} Z`;
    return { linePath, areaPath, w, h };
  }, [history]);

  const strokeColor = isUp ? "#34d399" : "#fb7185";
  const quoteUrl = card.url || p.url;

  return (
    <div className={getCardShellClass(isDark, compact)}>
      <div className="flex items-start justify-between gap-3">
        <div>
          <div className="flex items-center gap-2">
            <span
              className={`rounded-md px-2 py-0.5 text-[11px] font-bold tracking-wider ${
                isDark ? "bg-white/[0.1] text-white" : "bg-slate-900 text-white"
              }`}
            >
              {symbol}
            </span>
            {p.exchange && (
              <span className={`text-[10px] font-medium ${isDark ? "text-slate-400" : "text-slate-500"}`}>
                {p.exchange}
              </span>
            )}
          </div>
          <h4 className="mt-1 text-sm font-medium truncate max-w-[210px]">{name}</h4>
        </div>

        <div className="text-right">
          <div className="text-xl sm:text-2xl font-semibold tabular-nums">
            {price.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}{" "}
            <span className={`text-xs font-normal ${isDark ? "text-slate-400" : "text-slate-500"}`}>{currency}</span>
          </div>
          <div
            className={`inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium tabular-nums ${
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
              {change.toFixed(2)} ({isUp ? "+" : ""}
              {changePct.toFixed(2)}%)
            </span>
          </div>
        </div>
      </div>

      {sparkline && (
        <div className="mt-3 w-full overflow-hidden">
          <svg viewBox={`0 0 ${sparkline.w} ${sparkline.h}`} className="w-full h-14 overflow-visible">
            <defs>
              <linearGradient id={`stock-grad-${card.id}`} x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor={strokeColor} stopOpacity="0.28" />
                <stop offset="100%" stopColor={strokeColor} stopOpacity="0.0" />
              </linearGradient>
            </defs>
            <path d={sparkline.areaPath} fill={`url(#stock-grad-${card.id})`} />
            <path d={sparkline.linePath} fill="none" stroke={strokeColor} strokeWidth="2" strokeLinecap="round" />
          </svg>
        </div>
      )}

      <div className="mt-2.5 flex items-center justify-between gap-2 text-[11px]">
        <div className={`flex flex-wrap gap-x-3 gap-y-1 ${isDark ? "text-slate-400" : "text-slate-500"}`}>
          {p.day_low != null && p.day_high != null && (
            <span className="tabular-nums">
              Day: {Number(p.day_low).toFixed(2)} – {Number(p.day_high).toFixed(2)}
            </span>
          )}
          {p.as_of && <span>As of {p.as_of}</span>}
        </div>
        {quoteUrl && (
          <a
            href={quoteUrl}
            target="_blank"
            rel="noopener noreferrer"
            className={`inline-flex items-center gap-1 font-medium hover:underline ${
              isDark ? "text-sky-300" : "text-sky-600"
            }`}
          >
            <span>Chart</span>
            <ExternalLink className="h-3 w-3" />
          </a>
        )}
      </div>
    </div>
  );
};

/* -------------------------------------------------------------------------- */
/*  3. Interactive Media Player Card                                          */
/* -------------------------------------------------------------------------- */
const MediaCard: React.FC<{
  card: ActionCardItem;
  isDark: boolean;
  compact?: boolean;
  accent: string;
}> = ({ card, isDark, compact, accent }) => {
  const p = card.payload || {};
  const [status, setStatus] = useState<string>(String(p.status || "playing").toLowerCase());
  const [volume, setVolume] = useState<number>(Number(p.volume ?? 50));
  const isPlaying = status === "playing";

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

  return (
    <div className={getCardShellClass(isDark, compact)}>
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-3 min-w-0">
          <div
            className="flex h-11 w-11 shrink-0 items-center justify-center rounded-xl border border-white/15"
            style={{ background: `linear-gradient(135deg, ${accent}33, ${accent}11)` }}
          >
            <div className="flex items-end gap-0.5 h-4">
              {[0.55, 1, 0.7, 0.9].map((h, i) => (
                <motion.span
                  key={i}
                  className="w-1 rounded-full"
                  style={{ backgroundColor: accent }}
                  animate={
                    isPlaying
                      ? { height: ["35%", `${Math.round(h * 100)}%`, "40%"] }
                      : { height: "35%" }
                  }
                  transition={{
                    duration: 0.7 + i * 0.12,
                    repeat: isPlaying ? Infinity : 0,
                    ease: "easeInOut",
                  }}
                />
              ))}
            </div>
          </div>
          <div className="min-w-0">
            <h4 className="text-sm font-semibold truncate">{p.title || card.title}</h4>
            <p className={`text-xs truncate ${isDark ? "text-slate-400" : "text-slate-500"}`}>
              {p.artist || card.subtitle || "Amigo Media"}
            </p>
          </div>
        </div>

        <div className="flex items-center gap-1 shrink-0">
          <button
            type="button"
            onClick={() => sendMediaAction("prev")}
            className={`p-2 rounded-lg transition-colors ${
              isDark ? "hover:bg-white/10 text-slate-300" : "hover:bg-slate-100 text-slate-700"
            }`}
            title="Previous track"
          >
            <SkipBack className="h-4 w-4" />
          </button>
          <button
            type="button"
            onClick={() => sendMediaAction("play_pause")}
            className="flex h-9 w-9 items-center justify-center rounded-xl text-white shadow-md transition-transform active:scale-95"
            style={{ backgroundColor: accent }}
            title={isPlaying ? "Pause" : "Play"}
          >
            {isPlaying ? <Pause className="h-4 w-4" /> : <Play className="h-4 w-4 ml-0.5" />}
          </button>
          <button
            type="button"
            onClick={() => sendMediaAction("next")}
            className={`p-2 rounded-lg transition-colors ${
              isDark ? "hover:bg-white/10 text-slate-300" : "hover:bg-slate-100 text-slate-700"
            }`}
            title="Next track"
          >
            <SkipForward className="h-4 w-4" />
          </button>
        </div>
      </div>

      <div className="mt-3 flex items-center gap-2.5">
        <Volume2 className={`h-3.5 w-3.5 shrink-0 ${isDark ? "text-slate-400" : "text-slate-500"}`} />
        <input
          type="range"
          min={0}
          max={100}
          value={volume}
          onChange={(e) => setVolume(Number(e.target.value))}
          onMouseUp={() => sendMediaAction("volume", { level: volume })}
          onTouchEnd={() => sendMediaAction("volume", { level: volume })}
          className="w-full h-1.5 rounded-lg appearance-none cursor-pointer accent-sky-400 bg-white/15"
        />
        <span className={`text-[11px] tabular-nums w-8 text-right ${isDark ? "text-slate-400" : "text-slate-500"}`}>
          {volume}%
        </span>
      </div>
    </div>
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
}> = ({ card, isDark, compact, accent }) => {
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

  return (
    <div className={getCardShellClass(isDark, compact)}>
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-3">
          <div
            className={`flex h-10 w-10 items-center justify-center rounded-xl border ${
              isDark ? "bg-white/[0.07] border-white/10" : "bg-slate-100 border-slate-200"
            }`}
          >
            <TimerIcon className="h-5 w-5" style={{ color: accent }} />
          </div>
          <div>
            <h4 className="text-sm font-semibold">{card.title}</h4>
            <p className={`text-xs ${isDark ? "text-slate-400" : "text-slate-500"}`}>
              {isStopwatch ? (running ? "Running" : "Paused") : secondsLeft === 0 ? "Time's up!" : "Counting down"}
            </p>
          </div>
        </div>

        <div className="flex items-center gap-2">
          <span className="text-2xl font-mono font-semibold tabular-nums tracking-tight">{formatted}</span>
          <button
            type="button"
            onClick={() => {
              sfx.playClick?.();
              setRunning((r) => !r);
            }}
            className="flex h-8 w-8 items-center justify-center rounded-lg text-white transition-transform active:scale-95"
            style={{ backgroundColor: accent }}
            title={running ? "Pause" : "Resume"}
          >
            {running ? <Pause className="h-3.5 w-3.5" /> : <Play className="h-3.5 w-3.5 ml-0.5" />}
          </button>
          <button
            type="button"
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
          </button>
        </div>
      </div>

      {!isStopwatch && initialSeconds > 0 && (
        <div className={`mt-3 h-1.5 w-full overflow-hidden rounded-full ${isDark ? "bg-white/10" : "bg-slate-200"}`}>
          <div
            className="h-full rounded-full transition-all duration-700"
            style={{ width: `${pct}%`, backgroundColor: accent }}
          />
        </div>
      )}
    </div>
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
}> = ({ card, isDark, compact, accent }) => {
  const reminders: any[] = Array.isArray(card.payload?.reminders) ? card.payload.reminders : [];

  return (
    <div className={getCardShellClass(isDark, compact)}>
      <div className="flex items-center justify-between gap-2 mb-2.5">
        <div className="flex items-center gap-2">
          <Bell className="h-4 w-4" style={{ color: accent }} />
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
            <div
              key={rem.id || idx}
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
            </div>
          ))}
        </div>
      )}
    </div>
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
  onExecuteAction?: (card: ActionCardItem) => Promise<void> | void;
}> = ({ card, isDark, compact, accent, onExecuteAction }) => {
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState(false);
  const [copied, setCopied] = useState(false);

  const isConfirm = card.type === "confirmation";
  const isLink = card.type === "link" && Boolean(card.url);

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
    <div className={getCardShellClass(isDark, compact)}>
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-3 min-w-0">
          <div
            className={`flex h-9 w-9 shrink-0 items-center justify-center rounded-xl border ${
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
          </div>
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <h4 className="text-sm font-semibold truncate">{card.title}</h4>
              {card.badge && (
                <span
                  className={`rounded-full px-2 py-0.5 text-[10px] font-medium shrink-0 ${
                    isDark ? "bg-white/[0.08] text-slate-300" : "bg-slate-100 text-slate-600"
                  }`}
                >
                  {card.badge}
                </span>
              )}
            </div>
            {card.subtitle && (
              <p className={`text-xs truncate mt-0.5 ${isDark ? "text-slate-400" : "text-slate-500"}`}>
                {card.subtitle}
              </p>
            )}
          </div>
        </div>

        <div className="flex items-center gap-1.5 shrink-0">
          {isLink && card.url ? (
            <>
              <button
                type="button"
                onClick={() => {
                  sfx.playClick?.();
                  navigator.clipboard.writeText(card.url!);
                  setCopied(true);
                  setTimeout(() => setCopied(false), 1800);
                }}
                className={`p-2 rounded-lg border text-xs ${
                  isDark ? "border-white/10 hover:bg-white/10 text-slate-300" : "border-slate-200 hover:bg-slate-100 text-slate-600"
                }`}
                title="Copy URL"
              >
                {copied ? <Check className="h-3.5 w-3.5 text-emerald-400" /> : <Copy className="h-3.5 w-3.5" />}
              </button>
              <a
                href={card.url}
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex items-center gap-1.5 rounded-xl px-3 py-1.5 text-xs font-medium text-white shadow-sm transition-opacity hover:opacity-90"
                style={{ backgroundColor: accent }}
              >
                <span>Open</span>
                <ExternalLink className="h-3 w-3" />
              </a>
            </>
          ) : (
            onExecuteAction && (
              <button
                type="button"
                onClick={handleRun}
                disabled={busy || done}
                className="inline-flex items-center gap-1.5 rounded-xl px-3 py-1.5 text-xs font-medium text-white shadow-sm transition-all disabled:opacity-60 active:scale-95"
                style={{ backgroundColor: done ? "#10b981" : accent }}
              >
                {busy ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : done ? (
                  <Check className="h-3.5 w-3.5" />
                ) : null}
                <span>{done ? "Done" : isConfirm ? "Confirm" : "Run"}</span>
              </button>
            )
          )}
        </div>
      </div>
    </div>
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
      initial={{ opacity: 0, y: 10 }}
      animate={{ opacity: 1, y: 0 }}
      exit={{ opacity: 0, y: -8 }}
      transition={{ duration: 0.24, ease: "easeOut" }}
      className={`w-full ${compact ? "space-y-2" : "max-w-lg mx-auto my-2 space-y-2.5 pointer-events-auto z-30"}`}
    >
      {cards.map((card) => {
        switch (card.type) {
          case "weather":
            return <WeatherCard key={card.id} card={card} isDark={isDark} compact={compact} />;
          case "stock":
            return <StockCard key={card.id} card={card} isDark={isDark} compact={compact} />;
          case "media":
            return <MediaCard key={card.id} card={card} isDark={isDark} compact={compact} accent={accent} />;
          case "timer":
          case "stopwatch":
            return <TimerCard key={card.id} card={card} isDark={isDark} compact={compact} accent={accent} />;
          case "reminder":
            return <ReminderCard key={card.id} card={card} isDark={isDark} compact={compact} accent={accent} />;
          default:
            return (
              <InteractiveActionCard
                key={card.id}
                card={card}
                isDark={isDark}
                compact={compact}
                accent={accent}
                onExecuteAction={onExecuteAction}
              />
            );
        }
      })}
    </motion.div>
  );
};
