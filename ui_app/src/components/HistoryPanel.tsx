import React, {
  useState,
  useRef,
  useEffect,
  useMemo,
  useCallback,
  type ComponentProps,
  type ReactNode,
} from "react";
import {
  motion,
  AnimatePresence,
  animate,
  useMotionTemplate,
  useMotionValue,
  useReducedMotion,
  useTransform,
  type Transition,
} from "motion/react";
import {
  History as HistoryIcon,
  Play,
  Search,
  Clock,
  ChevronRight,
  ChevronDown,
  Check,
  Copy,
  MessageSquare,
  Utensils,
  MapPin,
  Calendar,
  ArrowUpRight,
  X,
  Pin,
  Sun,
  Folder,
  Cpu,
  Music,
} from "lucide-react";
import { HistoryEntry, ColorTheme } from "../types";
import { COLOR_THEMES } from "../data/presets";
import { sfx } from "../utils/audio";
import { MOTION_DURATION, MOTION_EASE, staggerDelay } from "../utils/motionConfig";
import { renderInlineFormatting, splitMarkdownLines } from "./KineticText";

/* -------------------------------------------------------------------------- */
/*  Shared Pure Helpers                                                       */
/* -------------------------------------------------------------------------- */
function cn(...classes: (string | undefined | null | false)[]) {
  return classes.filter(Boolean).join(" ");
}

function withAlpha(color: string, alpha: number): string {
  const clamped = Math.max(0, Math.min(1, alpha));
  const trimmed = (color || "#8b5cf6").trim();

  if (trimmed.startsWith("#")) {
    let hex = trimmed.slice(1);
    if (hex.length === 3) hex = hex.split("").map((c) => c + c).join("");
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

function parseTimestampMs(timestamp: number | string | undefined): number {
  if (!timestamp) return Date.now();
  if (typeof timestamp === "number") return timestamp;
  const parsed = new Date(timestamp).getTime();
  return Number.isNaN(parsed) ? Date.now() : parsed;
}

function formatRelativeTime(timestamp: number | string | undefined): string {
  if (!timestamp) return "Just now";
  const timeMs = parseTimestampMs(timestamp);
  const diffMs = Math.max(0, Date.now() - timeMs);
  const diffSec = Math.floor(diffMs / 1000);
  const diffMin = Math.floor(diffSec / 60);
  const diffHour = Math.floor(diffMin / 60);

  if (diffSec < 45) return "Just now";
  if (diffMin < 60) return `${diffMin}m ago`;
  if (diffHour < 24) return `${diffHour}h ago`;
  return new Date(timeMs).toLocaleDateString([], {
    month: "short",
    day: "numeric",
  });
}

function getDateBucket(
  timestamp: number | string | undefined,
  isPinned: boolean
): "Pinned" | "Today" | "Yesterday" | "Earlier" {
  if (isPinned) return "Pinned";
  const date = new Date(parseTimestampMs(timestamp));
  const now = new Date();
  const startToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const startYesterday = startToday - 86_400_000;
  const t = date.getTime();
  if (t >= startToday) return "Today";
  if (t >= startYesterday) return "Yesterday";
  return "Earlier";
}

function formatPromptDisplay(rawPrompt: string): string {
  if (!rawPrompt) return "";
  const match = rawPrompt.match(/^\[Attached (?:Document|Image|File):\s*([^\]\n]+)\]/);
  if (match) {
    const filename = match[1].trim();
    const qMatch = rawPrompt.match(/User Question \/ Task:\s*(.+)$/s);
    if (qMatch && qMatch[1]) {
      const userQ = qMatch[1].trim();
      return userQ ? `${userQ} (${filename})` : filename;
    }
    return filename;
  }
  return rawPrompt;
}

function getEntryDetailsText(item: HistoryEntry): string {
  return (
    item.response?.executionSummary?.details ||
    item.response?.executionSummary?.secondaryDetails ||
    item.response?.speechReply ||
    ""
  );
}

function getIntentIcon(intent: string | undefined, accent: string) {
  const clean = (intent || "").toLowerCase();
  if (clean.includes("weather")) return <Sun className="w-3.5 h-3.5 text-amber-400" />;
  if (clean.includes("timer") || clean.includes("stopwatch") || clean.includes("clock"))
    return <Clock className="w-3.5 h-3.5 text-amber-400" />;
  if (clean.includes("file") || clean.includes("folder"))
    return <Folder className="w-3.5 h-3.5 text-indigo-400" />;
  if (clean.includes("youtube") || clean.includes("music") || clean.includes("media"))
    return <Music className="w-3.5 h-3.5 text-rose-400" />;
  if (clean.includes("search") || clean.includes("google") || clean.includes("web"))
    return <Search className="w-3.5 h-3.5 text-sky-400" />;
  if (clean.includes("email") || clean.includes("mail") || clean.includes("message"))
    return <MessageSquare className="w-3.5 h-3.5 text-blue-400" />;
  if (clean.includes("restaurant") || clean.includes("food"))
    return <Utensils className="w-3.5 h-3.5 text-emerald-400" />;
  if (clean.includes("map") || clean.includes("location"))
    return <MapPin className="w-3.5 h-3.5 text-rose-400" />;
  if (clean.includes("calendar") || clean.includes("schedule"))
    return <Calendar className="w-3.5 h-3.5 text-purple-400" />;
  if (
    clean.includes("system") ||
    clean.includes("device") ||
    clean.includes("stats") ||
    clean.includes("hardware")
  )
    return <Cpu className="w-3.5 h-3.5 text-amber-400" />;
  return <MessageSquare className="w-3.5 h-3.5" style={{ color: accent }} />;
}

/* -------------------------------------------------------------------------- */
/*  Compact Markdown Renderer (Supports Fenced Code + Theme Accents)          */
/* -------------------------------------------------------------------------- */
function renderHistoryMarkdown(
  content: string,
  isDark: boolean,
  accent: string
): React.ReactNode {
  if (!content) return "";

  const headingColor = isDark ? "text-white" : "text-slate-900";
  const parts = content.replace(/\r\n/g, "\n").split(/(```[\s\S]*?```)/g);

  return (
    <div className="space-y-1.5 leading-relaxed text-[11.5px]">
      {parts.map((part, pIdx) => {
        if (part.startsWith("```") && part.endsWith("```")) {
          const inner = part.slice(3, -3).replace(/^\w*\n/, "").trim();
          return (
            <pre
              key={`code-${pIdx}`}
              className={`rounded-lg p-2 font-mono text-[10.5px] overflow-x-auto border ${
                isDark
                  ? "bg-black/45 border-white/[0.08] text-zinc-200"
                  : "bg-zinc-900 border-zinc-800 text-zinc-100"
              }`}
            >
              <code>{inner}</code>
            </pre>
          );
        }

        const lines = splitMarkdownLines(part);
        return lines.map((line, idx) => {
          const key = `${pIdx}-${idx}`;
          const trimmed = line.trim();
          if (!trimmed) return <div key={key} className="h-1" />;

          if (trimmed.startsWith("### ")) {
            return (
              <h5 key={key} className={`font-semibold text-[11.5px] mt-1.5 pt-0.5 ${headingColor}`}>
                {trimmed.replace(/^###\s+/, "")}
              </h5>
            );
          }
          if (trimmed.startsWith("## ")) {
            return (
              <h4
                key={key}
                className={`font-bold text-[12px] mt-2 pt-0.5 border-b pb-0.5 ${headingColor} ${
                  isDark ? "border-white/10" : "border-slate-200"
                }`}
              >
                {trimmed.replace(/^##\s+/, "")}
              </h4>
            );
          }
          if (trimmed.startsWith("# ")) {
            return (
              <h3 key={key} className={`font-bold text-[13px] mt-2 pt-0.5 ${headingColor}`}>
                {trimmed.replace(/^#\s+/, "")}
              </h3>
            );
          }

          if (/^\s+[-*•]\s+/.test(line)) {
            return (
              <div key={key} className="flex items-start space-x-1.5 pl-3.5 opacity-90">
                <span className="w-1 h-1 rounded-full bg-slate-400 mt-1.5 shrink-0" />
                <span className="leading-snug">
                  {renderInlineFormatting(
                    line.trim().replace(/^[-*•]\s+/, ""),
                    false,
                    isDark
                  )}
                </span>
              </div>
            );
          }

          if (/^[-*•]\s+/.test(trimmed)) {
            return (
              <div key={key} className="flex items-start space-x-1.5 pl-1">
                <span
                  className="w-1.5 h-1.5 rounded-full mt-1.5 shrink-0"
                  style={{ backgroundColor: accent }}
                />
                <span className="leading-snug">
                  {renderInlineFormatting(trimmed.replace(/^[-*•]\s+/, ""), false, isDark)}
                </span>
              </div>
            );
          }

          const numMatch = trimmed.match(/^(\d+)\.\s+(.+)$/);
          if (numMatch) {
            return (
              <div key={key} className="flex items-start space-x-1.5 pl-1">
                <span
                  className="font-mono text-[10px] font-semibold mt-0.5 shrink-0 tabular-nums"
                  style={{ color: accent }}
                >
                  {numMatch[1]}.
                </span>
                <span className="leading-snug">
                  {renderInlineFormatting(numMatch[2], false, isDark)}
                </span>
              </div>
            );
          }

          return (
            <p key={key} className="leading-snug">
              {renderInlineFormatting(trimmed, false, isDark)}
            </p>
          );
        });
      })}
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/*  Animated Two-Step DeleteButton (Fixed Wall Reset + Reduced Motion)        */
/* -------------------------------------------------------------------------- */
const HINGE = "3px 6px";
const LID_OPEN = -35;
const WALL_TOP = 6;
const WALL_TOP_OPEN = 13.5;
const WALL_BASE = 20;

const HOLD = { deleted: 1400, kept: 600 };

const EASE = [0.32, 0.72, 0, 1] as const;
const EASE_LID = [0.34, 1.1, 0.64, 1] as const;

const WIDTH = { duration: 0.48, ease: EASE } as const;
const LID = { duration: 0.48, ease: EASE_LID } as const;
const WALL = { duration: 0.44, ease: EASE } as const;
const IN = { duration: 0.34, ease: EASE, delay: 0.1 } as const;
const OUT = { duration: 0.22, ease: EASE } as const;
const TAP = { duration: 0.16, ease: EASE } as const;
const SWAP = { duration: 0.2, ease: EASE } as const;
const SETTLE = { duration: 0.4, ease: EASE } as const;
const PRESS = {
  type: "spring",
  stiffness: 520,
  damping: 20,
  mass: 0.5,
} as const;
const INSTANT = { duration: 0 } as const;

const FOCUS = "outline-none focus-visible:ring-2 focus-visible:ring-rose-500/50";
const ACCENT = "#f43f5e";

const ICON = {
  viewBox: "0 0 24 24",
  fill: "none",
  strokeLinecap: "round",
  strokeLinejoin: "round",
  "aria-hidden": true,
} as const;

const panelMotion = {
  hidden: { opacity: 0, x: -6, transition: OUT },
  shown: { opacity: 1, x: 0, transition: { ...IN, staggerChildren: 0.05 } },
};

const circleMotion = {
  hidden: { opacity: 0, scale: 0.9, transition: OUT },
  shown: { opacity: 1, scale: 1, transition: IN },
};

function Circle({
  label,
  onClick,
  size = "default",
  isDark = true,
  children,
}: {
  label: string;
  onClick: () => void;
  size?: "sm" | "default";
  isDark?: boolean;
  children: ReactNode;
}) {
  const reduced = Boolean(useReducedMotion());
  const isSm = size === "sm";

  return (
    <motion.div className="flex" variants={reduced ? undefined : circleMotion}>
      <motion.button
        type="button"
        aria-label={label}
        onClick={onClick}
        whileHover={reduced ? undefined : { scale: 1.08 }}
        whileTap={reduced ? undefined : { scale: 0.86 }}
        transition={PRESS}
        className={cn(
          "grid place-items-center rounded-full transition-colors duration-200 cursor-pointer",
          isSm ? "h-6 w-6" : "h-7 w-7",
          isDark
            ? "bg-white/12 hover:bg-white/22 text-slate-200 shadow-sm"
            : "bg-white hover:bg-slate-50 text-slate-700 shadow-sm",
          FOCUS
        )}
      >
        <svg
          {...ICON}
          width={isSm ? "12" : "14"}
          height={isSm ? "12" : "14"}
          stroke="currentColor"
          strokeWidth="3"
        >
          {children}
        </svg>
      </motion.button>
    </motion.div>
  );
}

type DeleteStatus = "idle" | "deleted" | "kept";

export type DeleteButtonProps = Omit<
  ComponentProps<"div">,
  "onAnimationStart" | "onDrag" | "onDragStart" | "onDragEnd"
> & {
  size?: "sm" | "default";
  isDark?: boolean;
  onConfirm?: () => void;
  onCancel?: () => void;
  disabled?: boolean;
};

export function DeleteButton({
  className,
  size = "default",
  isDark = true,
  onConfirm,
  onCancel,
  disabled = false,
  ...props
}: DeleteButtonProps) {
  const reduced = Boolean(useReducedMotion());
  const [open, setOpen] = useState(false);
  const [status, setStatus] = useState<DeleteStatus>("idle");
  const wrapperRef = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const timing = (transition: Transition) => (reduced ? INSTANT : transition);

  const isSm = size === "sm";
  const TILE = isSm ? 32 : 46;
  const PANEL = isSm ? 64 : 82;
  const iconSize = isSm ? 14 : 19;

  const top = useMotionValue(WALL_TOP);
  const wall = useTransform(top, (y) => WALL_BASE - y);
  const bin = useMotionTemplate`M19 ${top}v${wall}a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V${top}`;
  const settle = useMotionValue(1);

  // Smoothly animate bin wall both open AND back closed
  useEffect(() => {
    const controls = animate(
      top,
      open ? WALL_TOP_OPEN : WALL_TOP,
      reduced ? INSTANT : WALL
    );
    return () => controls.stop();
  }, [open, reduced, top]);

  // Close confirmation drawer on outside click
  useEffect(() => {
    if (!open) return;
    const onOutside = (e: MouseEvent) => {
      if (wrapperRef.current && !wrapperRef.current.contains(e.target as Node)) {
        setOpen(false);
        setStatus("kept");
      }
    };
    document.addEventListener("mousedown", onOutside);
    return () => document.removeEventListener("mousedown", onOutside);
  }, [open]);

  useEffect(() => {
    if (status === "idle") return;
    const nudge =
      status === "kept" && !reduced
        ? animate(settle, [1, 0.86, 1], SETTLE)
        : null;
    const done = setTimeout(() => setStatus("idle"), HOLD[status]);
    return () => {
      nudge?.stop();
      clearTimeout(done);
    };
  }, [status, reduced, settle]);

  const resolve = (next: Exclude<DeleteStatus, "idle">) => {
    setOpen(false);
    setStatus(next);
    trigger.current?.focus();
    if (next === "deleted") {
      onConfirm?.();
    } else {
      onCancel?.();
    }
  };

  return (
    <motion.div
      ref={wrapperRef}
      data-slot="delete-button"
      data-state={open ? "open" : "closed"}
      data-status={status}
      className={cn(
        "relative rounded-xl border overflow-hidden transition-colors",
        isSm ? "h-[32px]" : "h-[46px]",
        isDark
          ? "bg-white/[0.06] hover:bg-white/[0.11] border-white/[0.08] text-slate-300"
          : "bg-slate-100 hover:bg-slate-200/80 border-slate-200 text-slate-600",
        disabled && "opacity-35 pointer-events-none",
        className
      )}
      animate={{ width: open ? TILE + PANEL : TILE }}
      transition={timing(WIDTH)}
      onKeyDown={(event) => {
        if (event.key === "Escape" && open) {
          event.stopPropagation();
          resolve("kept");
        }
      }}
      {...props}
    >
      <motion.button
        ref={trigger}
        type="button"
        disabled={disabled}
        aria-label="Clear history"
        aria-expanded={open}
        onClick={() => {
          if (disabled) return;
          sfx.playClick?.();
          if (open) return resolve("kept");
          setStatus("idle");
          setOpen(true);
        }}
        whileTap={reduced || disabled ? undefined : { scale: 0.92 }}
        transition={TAP}
        className={cn(
          "relative z-10 grid place-items-center rounded-xl cursor-pointer",
          isSm ? "h-[30px] w-[30px]" : "h-[44px] w-[44px]",
          FOCUS
        )}
      >
        <AnimatePresence mode="wait" initial={false}>
          {status === "deleted" ? (
            <motion.svg
              key="done"
              {...ICON}
              width={iconSize}
              height={iconSize}
              stroke={ACCENT}
              strokeWidth="2.5"
              initial={{ opacity: 0, scale: 0.6 }}
              animate={{ opacity: 1, scale: 1 }}
              exit={{ opacity: 0, scale: 0.6 }}
              transition={timing(SWAP)}
            >
              <motion.path
                d="M4 12.5 9.5 18 20 7"
                initial={reduced ? undefined : { pathLength: 0 }}
                animate={reduced ? undefined : { pathLength: 1 }}
                transition={SETTLE}
              />
            </motion.svg>
          ) : (
            <motion.svg
              key="bin"
              {...ICON}
              width={iconSize}
              height={iconSize}
              stroke="currentColor"
              strokeWidth="2"
              className="overflow-visible"
              style={{ scale: settle }}
              initial={{ opacity: 0 }}
              animate={{ opacity: 1 }}
              exit={{ opacity: 0 }}
              transition={timing(SWAP)}
            >
              <motion.path d={bin} />
              <motion.g
                style={{ transformBox: "view-box", transformOrigin: HINGE }}
                animate={{ rotate: open ? LID_OPEN : 0 }}
                transition={timing(LID)}
              >
                <path d="M3 6h18" />
                <path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2" />
              </motion.g>
            </motion.svg>
          )}
        </AnimatePresence>
      </motion.button>

      <span role="status" aria-live="polite" className="sr-only">
        {status === "deleted" ? "History cleared" : status === "kept" ? "Cancelled" : ""}
      </span>

      <AnimatePresence>
        {open && (
          <motion.div
            key="panel"
            style={{ width: PANEL }}
            className={cn(
              "absolute inset-y-0 right-0 flex items-center justify-center gap-1.5 rounded-xl border backdrop-blur-md",
              isDark
                ? "bg-black/75 border-white/10"
                : "bg-slate-200/95 border-slate-300"
            )}
            variants={reduced ? undefined : panelMotion}
            initial="hidden"
            animate="shown"
            exit="hidden"
          >
            <Circle
              label="Confirm clear all"
              size={size}
              isDark={isDark}
              onClick={() => resolve("deleted")}
            >
              <path d="M4 12.5 9.5 18 20 7" stroke={ACCENT} />
            </Circle>
            <Circle
              label="Cancel"
              size={size}
              isDark={isDark}
              onClick={() => resolve("kept")}
            >
              <path d="M6 6 18 18M18 6 6 18" />
            </Circle>
          </motion.div>
        )}
      </AnimatePresence>
    </motion.div>
  );
}

/* -------------------------------------------------------------------------- */
/*  Memoized History Item Row (Isolated Re-renders + Content-Visibility)      */
/* -------------------------------------------------------------------------- */
interface HistoryListItemProps {
  item: HistoryEntry;
  isExpanded: boolean;
  isPinned: boolean;
  isDark: boolean;
  primary: string;
  accent: string;
  gradient: string;
  onToggleExpand: (id: string) => void;
  onTogglePin: (id: string, e: React.MouseEvent) => void;
  onSelect: (entry: HistoryEntry) => void;
  onReRun: (prompt: string) => void;
}

const HistoryListItem: React.FC<HistoryListItemProps> = React.memo(
  ({
    item,
    isExpanded,
    isPinned,
    isDark,
    primary,
    accent,
    gradient,
    onToggleExpand,
    onTogglePin,
    onSelect,
    onReRun,
  }) => {
    const prefersReducedMotion = useReducedMotion();
    const [copied, setCopied] = useState(false);
    const copyTimerRef = useRef<number | null>(null);

    useEffect(() => {
      return () => {
        if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
      };
    }, []);

    const detailsText = useMemo(() => getEntryDetailsText(item), [item]);
    const formattedPrompt = useMemo(
      () => formatPromptDisplay(item.prompt),
      [item.prompt]
    );
    const timeLabel = useMemo(
      () => formatRelativeTime(item.timestamp),
      [item.timestamp]
    );
    const renderedDetails = useMemo(
      () => (isExpanded ? renderHistoryMarkdown(detailsText, isDark, accent) : null),
      [isExpanded, detailsText, isDark, accent]
    );

    const handleCopyDetails = useCallback(
      (e: React.MouseEvent) => {
        e.stopPropagation();
        if (!detailsText) return;
        sfx.playClick?.();
        navigator.clipboard?.writeText(detailsText).catch(() => {});
        setCopied(true);
        if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
        copyTimerRef.current = window.setTimeout(() => setCopied(false), 1600);
      },
      [detailsText]
    );

    return (
      <div
        role="button"
        tabIndex={0}
        aria-expanded={isExpanded}
        onClick={() => onToggleExpand(item.id)}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            onToggleExpand(item.id);
          }
        }}
        className={`group relative rounded-xl p-3 border transition-[background-color,border-color,box-shadow] duration-150 cursor-pointer focus:outline-none focus-visible:ring-2 focus-visible:ring-sky-400 ${
          isDark
            ? isExpanded
              ? "bg-white/[0.085] shadow-lg"
              : "bg-white/[0.035] hover:bg-white/[0.065]"
            : isExpanded
              ? "bg-white shadow-md"
              : "bg-white/80 hover:bg-white shadow-xs"
        }`}
        style={{
          borderColor: isExpanded
            ? withAlpha(primary, 0.55)
            : isPinned
              ? withAlpha("#f59e0b", isDark ? 0.32 : 0.35)
              : isDark
                ? withAlpha(primary, 0.16)
                : withAlpha(primary, 0.14),
          boxShadow: isExpanded
            ? `0 8px 24px -6px ${withAlpha(primary, isDark ? 0.3 : 0.16)}`
            : undefined,
          contentVisibility: isExpanded ? undefined : "auto",
          containIntrinsicSize: isExpanded ? undefined : "auto 96px",
        }}
      >
        {/* Top Row: Intent, Latency, Time & Pin */}
        <div className="flex items-center justify-between text-[11px] mb-1.5 gap-2">
          <div className="flex items-center space-x-1.5 min-w-0">
            <span
              className={`flex h-5 w-5 shrink-0 items-center justify-center rounded-md border ${
                isDark
                  ? "bg-white/[0.05] border-white/[0.08]"
                  : "bg-slate-100 border-slate-200/80"
              }`}
            >
              {getIntentIcon(item.response?.intent, accent)}
            </span>
            <span className="capitalize opacity-80 font-mono text-[10.5px] truncate">
              {item.response?.intent?.replace(/_/g, " ") || "Command"}
            </span>
          </div>

          <div className="flex items-center gap-1.5 shrink-0">
            {item.response?.metadata?.status && (
              <span
                className={`h-1.5 w-1.5 rounded-full ${
                  item.response.metadata.status === "completed"
                    ? "bg-emerald-400"
                    : "bg-rose-400"
                }`}
                title={`Status: ${item.response.metadata.status}`}
              />
            )}
            {typeof item.response?.metadata?.duration_ms === "number" && (
              <span className="text-[10px] opacity-45 tabular-nums">
                {Math.round(item.response.metadata.duration_ms)}ms
              </span>
            )}
            <span className="opacity-50 text-[10px] tabular-nums">{timeLabel}</span>
            <button
              type="button"
              aria-label={isPinned ? "Unpin entry" : "Pin entry"}
              aria-pressed={isPinned}
              onClick={(e) => onTogglePin(item.id, e)}
              className={`rounded-md p-1 transition-colors cursor-pointer ${
                isPinned
                  ? "text-amber-400 bg-amber-500/12"
                  : isDark
                    ? "opacity-35 hover:opacity-90 hover:bg-white/10"
                    : "opacity-40 hover:opacity-90 hover:bg-slate-100"
              }`}
              title={isPinned ? "Unpin entry" : "Pin entry"}
            >
              <Pin className={`h-3 w-3 ${isPinned ? "fill-current" : ""}`} />
            </button>
          </div>
        </div>

        {/* Prompt Text */}
        <p
          className={`text-xs font-semibold leading-snug ${
            isExpanded ? "" : "line-clamp-2"
          }`}
        >
          {formattedPrompt}
        </p>

        {/* Collapsed Preview */}
        {!isExpanded && detailsText && (
          <p
            className={`text-[11px] mt-1 line-clamp-1 ${
              isDark ? "text-slate-400" : "text-slate-500"
            }`}
          >
            {detailsText}
          </p>
        )}

        {/* Expanded Accordion Details (overflow-hidden prevents spill during height transition) */}
        <AnimatePresence initial={false}>
          {isExpanded && (
            <motion.div
              initial={prefersReducedMotion ? { opacity: 0 } : { opacity: 0, height: 0 }}
              animate={{ opacity: 1, height: "auto" }}
              exit={prefersReducedMotion ? { opacity: 0 } : { opacity: 0, height: 0 }}
              transition={{ duration: prefersReducedMotion ? 0.1 : 0.22, ease: "easeOut" }}
              className="overflow-hidden"
            >
              <div
                className={`mt-2.5 pt-2.5 border-t text-xs space-y-2.5 ${
                  isDark ? "border-white/10" : "border-slate-200/85"
                }`}
              >
                <div
                  onClick={(e) => e.stopPropagation()}
                  className={`p-2.5 rounded-xl border leading-relaxed max-h-80 overflow-y-auto select-text ${
                    isDark
                      ? "bg-black/35 text-slate-200"
                      : "bg-slate-50 text-slate-800"
                  }`}
                  style={{
                    borderColor: isDark
                      ? withAlpha(primary, 0.2)
                      : withAlpha(primary, 0.16),
                  }}
                >
                  {renderedDetails}
                </div>

                <div className="flex items-center justify-between gap-1.5 pt-0.5">
                  <div className="flex items-center gap-1.5">
                    <button
                      type="button"
                      onClick={(e) => {
                        e.stopPropagation();
                        sfx.playClick?.();
                        onSelect(item);
                      }}
                      className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg border transition-all text-[10.5px] font-medium cursor-pointer active:scale-[0.96] hover:brightness-110"
                      style={{
                        backgroundColor: "var(--accent-soft)",
                        borderColor: "var(--accent-border)",
                        color: "var(--accent)",
                      }}
                    >
                      <ArrowUpRight className="w-3 h-3" />
                      <span>Open</span>
                    </button>

                    <button
                      type="button"
                      onClick={handleCopyDetails}
                      className={`inline-flex items-center gap-1 px-2 py-1.5 rounded-lg border text-[10.5px] font-medium transition-colors cursor-pointer ${
                        copied
                          ? "border-emerald-500/35 bg-emerald-500/15 text-emerald-400"
                          : isDark
                            ? "border-white/10 bg-white/[0.05] text-slate-300 hover:bg-white/[0.1]"
                            : "border-slate-200 bg-slate-100 text-slate-700 hover:bg-slate-200/70"
                      }`}
                      title="Copy response"
                    >
                      {copied ? (
                        <>
                          <Check className="w-3 h-3" />
                          <span>Copied</span>
                        </>
                      ) : (
                        <>
                          <Copy className="w-3 h-3" />
                          <span>Copy</span>
                        </>
                      )}
                    </button>
                  </div>

                  <button
                    type="button"
                    onClick={(e) => {
                      e.stopPropagation();
                      sfx.playClick?.();
                      onReRun(item.prompt);
                    }}
                    className={`inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg border text-[10.5px] font-semibold transition-colors cursor-pointer active:scale-95 ${
                      isDark
                        ? "border-white/15 bg-white/[0.07] text-white hover:bg-white/[0.14]"
                        : "border-slate-300 bg-white text-slate-900 hover:bg-slate-100"
                    }`}
                    title="Re-execute this command"
                  >
                    <Play className="w-2.5 h-2.5 fill-current" />
                    <span>Re-run</span>
                  </button>
                </div>
              </div>
            </motion.div>
          )}
        </AnimatePresence>

        {/* Collapsed Footer Cue */}
        {!isExpanded && (
          <div
            className={`flex items-center justify-between mt-2 pt-1.5 border-t ${
              isDark ? "border-white/[0.06]" : "border-slate-200/60"
            }`}
          >
            <span className="text-[10px] opacity-45">Tap for details</span>
            <ChevronRight className="w-3 h-3 opacity-40 transition-transform group-hover:translate-x-0.5 group-hover:opacity-85" />
          </div>
        )}
      </div>
    );
  }
);
HistoryListItem.displayName = "HistoryListItem";

/* -------------------------------------------------------------------------- */
/*  Main HistoryPanel Drawer                                                  */
/* -------------------------------------------------------------------------- */
interface HistoryPanelProps {
  isOpen: boolean;
  onClose: () => void;
  history: HistoryEntry[];
  onReRunCommand: (prompt: string) => void;
  onSelectHistoryEntry: (entry: HistoryEntry) => void;
  onClearHistory: () => void;
  isDark: boolean;
  colorTheme?: ColorTheme;
}

const BUCKET_ORDER: Array<"Pinned" | "Today" | "Yesterday" | "Earlier"> = [
  "Pinned",
  "Today",
  "Yesterday",
  "Earlier",
];

const HistoryPanelComponent: React.FC<HistoryPanelProps> = ({
  isOpen,
  onClose,
  history,
  onReRunCommand,
  onSelectHistoryEntry,
  onClearHistory,
  isDark,
  colorTheme = "beams",
}) => {
  const prefersReducedMotion = useReducedMotion();
  const [expandedId, setExpandedId] = useState<string | null>(null);
  const [searchQuery, setSearchQuery] = useState("");
  const [intentFilter, setIntentFilter] = useState("all");
  const [isDropdownOpen, setIsDropdownOpen] = useState(false);
  const [pinnedIds, setPinnedIds] = useState<Set<string>>(() => {
    try {
      const saved = localStorage.getItem("amigo_pinned_history_ids");
      const parsed = saved ? JSON.parse(saved) : [];
      return Array.isArray(parsed)
        ? new Set(parsed.filter((v): v is string => typeof v === "string"))
        : new Set();
    } catch {
      return new Set();
    }
  });

  const dropdownRef = useRef<HTMLDivElement>(null);
  const searchInputRef = useRef<HTMLInputElement>(null);
  const theme = COLOR_THEMES[colorTheme] || COLOR_THEMES.beams;
  const primary = theme.primary || "#8b5cf6";
  const accent = theme.accent || primary;

  const intentOptions = useMemo(() => {
    return Array.from(
      new Set(history.map((item) => item.response?.intent).filter(Boolean))
    ) as string[];
  }, [history]);

  // Reset stale intent filter & prune orphaned pinned IDs when history updates
  useEffect(() => {
    if (intentFilter !== "all" && !intentOptions.includes(intentFilter)) {
      setIntentFilter("all");
    }
    if (history.length === 0) {
      setExpandedId(null);
      if (pinnedIds.size > 0) {
        setPinnedIds(new Set());
        try {
          localStorage.removeItem("amigo_pinned_history_ids");
        } catch {}
      }
      return;
    }
    const validIds = new Set(history.map((h) => h.id));
    let hasOrphan = false;
    pinnedIds.forEach((id) => {
      if (!validIds.has(id)) hasOrphan = true;
    });
    if (hasOrphan) {
      const pruned = new Set<string>();
      pinnedIds.forEach((id) => {
        if (validIds.has(id)) pruned.add(id);
      });
      setPinnedIds(pruned);
      try {
        localStorage.setItem(
          "amigo_pinned_history_ids",
          JSON.stringify(Array.from(pruned))
        );
      } catch {}
    }
  }, [history, intentFilter, intentOptions, pinnedIds]);

  // Close dropdown on click outside
  useEffect(() => {
    if (!isDropdownOpen) return;
    const handleClickOutside = (event: MouseEvent) => {
      if (
        dropdownRef.current &&
        !dropdownRef.current.contains(event.target as Node)
      ) {
        setIsDropdownOpen(false);
      }
    };
    document.addEventListener("mousedown", handleClickOutside);
    return () => document.removeEventListener("mousedown", handleClickOutside);
  }, [isDropdownOpen]);

  // Escape key closes dropdown first, then the panel
  useEffect(() => {
    if (!isOpen) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        if (isDropdownOpen) {
          setIsDropdownOpen(false);
        } else {
          onClose();
        }
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [isOpen, isDropdownOpen, onClose]);

  const togglePin = useCallback((id: string, e: React.MouseEvent) => {
    e.stopPropagation();
    sfx.playClick?.();
    setPinnedIds((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      try {
        localStorage.setItem(
          "amigo_pinned_history_ids",
          JSON.stringify(Array.from(next))
        );
      } catch {}
      return next;
    });
  }, []);

  const toggleExpand = useCallback((id: string) => {
    sfx.playClick?.();
    setExpandedId((prev) => (prev === id ? null : id));
  }, []);

  const handleClearAll = useCallback(() => {
    setExpandedId(null);
    setSearchQuery("");
    setIntentFilter("all");
    setPinnedIds(new Set());
    try {
      localStorage.removeItem("amigo_pinned_history_ids");
    } catch {}
    onClearHistory();
  }, [onClearHistory]);

  // Full-text search across prompt, title, intent, AND reply text
  const filteredHistory = useMemo(() => {
    const q = searchQuery.toLowerCase().trim();
    return history
      .filter((item) => {
        if (intentFilter !== "all" && item.response?.intent !== intentFilter) {
          return false;
        }
        if (!q) return true;
        return (
          item.prompt?.toLowerCase().includes(q) ||
          item.response?.displayTitle?.toLowerCase().includes(q) ||
          item.response?.intent?.toLowerCase().includes(q) ||
          getEntryDetailsText(item).toLowerCase().includes(q)
        );
      })
      .sort((a, b) => Number(pinnedIds.has(b.id)) - Number(pinnedIds.has(a.id)));
  }, [history, searchQuery, intentFilter, pinnedIds]);

  // Group chronologically into Pinned / Today / Yesterday / Earlier
  const groupedHistory = useMemo(() => {
    const map = new Map<string, HistoryEntry[]>();
    for (const item of filteredHistory) {
      const bucket = getDateBucket(item.timestamp, pinnedIds.has(item.id));
      const arr = map.get(bucket);
      if (arr) arr.push(item);
      else map.set(bucket, [item]);
    }
    return BUCKET_ORDER.filter((b) => map.has(b)).map((label) => ({
      label,
      items: map.get(label)!,
    }));
  }, [filteredHistory, pinnedIds]);

  const isFiltered = Boolean(searchQuery.trim()) || intentFilter !== "all";

  return (
    <AnimatePresence>
      {isOpen && (
        <>
          {/* Subtle backdrop scrim (click outside to close) */}
          <motion.div
            key="history-scrim"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            transition={{ duration: MOTION_DURATION.view, ease: MOTION_EASE.snappy }}
            onClick={onClose}
            className="absolute inset-0 z-30 bg-black/35 sm:bg-black/20 backdrop-blur-[2px]"
            aria-hidden="true"
          />

          <motion.aside
            key="history-drawer"
            id="voice-history-sidebar"
            aria-label="Activity History"
            initial={{ x: -24, opacity: 0 }}
            animate={{ x: 0, opacity: 1 }}
            exit={{ x: -20, opacity: 0 }}
            transition={
              prefersReducedMotion
                ? { duration: 0.1 }
                : { duration: MOTION_DURATION.view, ease: MOTION_EASE.snappy }
            }
            className={`absolute top-0 left-0 bottom-0 z-40 w-[86vw] max-w-88 sm:w-96 flex flex-col border-r shadow-2xl antialiased ${
              isDark ? "text-zinc-100" : "text-zinc-900"
            }`}
            style={{
              backgroundColor: "var(--surface-elevated)",
              borderColor: "var(--border-subtle)",
              boxShadow: "var(--shadow-elevated)",
            }}
          >
            {/* Header */}
            <div
              className="flex items-center justify-between px-4 py-3.5 border-b"
              style={{
                borderColor: "var(--border-subtle)",
              }}
            >
              <div className="flex items-center space-x-2.5 min-w-0">
                <div
                  className="p-1.5 rounded-lg border shrink-0"
                  style={{
                    backgroundColor: "var(--surface-control)",
                    borderColor: "var(--border-subtle)",
                    color: "var(--accent)",
                  }}
                >
                  <HistoryIcon className="w-4 h-4" strokeWidth={1.75} />
                </div>
                <div className="min-w-0">
                  <h2 className="text-xs font-semibold tracking-tight">
                    Activity History
                  </h2>
                  <p className="text-[10.5px] opacity-55 tabular-nums">
                    {isFiltered
                      ? `${filteredHistory.length} of ${history.length} matching`
                      : `${history.length} logged command${history.length === 1 ? "" : "s"}`}
                  </p>
                </div>
              </div>

              <div className="flex items-center space-x-1.5 shrink-0">
                <DeleteButton
                  size="sm"
                  isDark={isDark}
                  onConfirm={handleClearAll}
                  disabled={history.length === 0}
                  title="Clear All History"
                />
                <button
                  type="button"
                  onClick={() => {
                    sfx.playClick?.();
                    onClose();
                  }}
                  aria-label="Close history panel"
                  className={`p-1.5 rounded-lg transition-colors cursor-pointer ${
                    isDark
                      ? "opacity-65 hover:opacity-100 hover:bg-white/10"
                      : "opacity-65 hover:opacity-100 hover:bg-slate-200/70"
                  }`}
                  title="Close Panel (Esc)"
                >
                  <X className="w-4 h-4" />
                </button>
              </div>
            </div>

            {/* Search & Intent Filter */}
            {history.length > 0 && (
              <div
                className="p-3 pb-2.5 border-b space-y-2"
                style={{
                  borderColor: "var(--border-subtle)",
                }}
              >
                <div
                  className={`flex items-center space-x-2 px-3 py-1.5 rounded-lg text-xs border transition-colors ${
                    isDark
                      ? "bg-[var(--surface-control)] text-zinc-100"
                      : "bg-[var(--surface-control)] text-zinc-900"
                  }`}
                  style={{
                    borderColor: "var(--border-subtle)",
                  }}
                >
                  <Search className="w-3.5 h-3.5 opacity-45 shrink-0" />
                  <input
                    ref={searchInputRef}
                    type="text"
                    value={searchQuery}
                    onChange={(e) => setSearchQuery(e.target.value)}
                    placeholder="Search prompts & replies..."
                    className="w-full bg-transparent focus:outline-none placeholder:opacity-45"
                  />
                  {searchQuery && (
                    <button
                      type="button"
                      onClick={() => setSearchQuery("")}
                      aria-label="Clear search"
                      className="opacity-50 hover:opacity-100 cursor-pointer"
                    >
                      <X className="w-3 h-3" />
                    </button>
                  )}
                </div>

                {intentOptions.length > 1 && (
                  <div className="relative" ref={dropdownRef}>
                    <button
                      type="button"
                      id="history-intent-filter-btn"
                      aria-expanded={isDropdownOpen}
                      onClick={() => {
                        sfx.playClick?.();
                        setIsDropdownOpen((open) => !open);
                      }}
                      className={`w-full flex items-center justify-between px-3 py-1.5 rounded-xl text-xs font-medium border transition-all duration-150 cursor-pointer ${
                        isDark
                          ? "bg-white/[0.04] hover:bg-white/[0.08] text-slate-200"
                          : "bg-slate-100/75 hover:bg-slate-200/60 text-slate-800"
                      }`}
                      style={
                        isDropdownOpen
                          ? {
                              borderColor: withAlpha(primary, 0.55),
                              boxShadow: `0 0 0 2px ${withAlpha(primary, 0.2)}`,
                              backgroundColor: withAlpha(primary, isDark ? 0.1 : 0.06),
                            }
                          : {
                              borderColor: isDark
                                ? withAlpha(primary, 0.18)
                                : withAlpha(primary, 0.15),
                            }
                      }
                    >
                      <div className="flex items-center space-x-2 truncate">
                        <span className="opacity-50 text-[11px]">Filter:</span>
                        <span className="capitalize font-semibold text-xs">
                          {intentFilter === "all"
                            ? "All activity"
                            : intentFilter.replaceAll("_", " ")}
                        </span>
                      </div>
                      <ChevronDown
                        className={`w-3.5 h-3.5 opacity-60 transition-transform duration-200 shrink-0 ${
                          isDropdownOpen ? "rotate-180" : ""
                        }`}
                      />
                    </button>

                    <AnimatePresence>
                      {isDropdownOpen && (
                        <motion.div
                          initial={
                            prefersReducedMotion
                              ? { opacity: 0 }
                              : { opacity: 0, y: -6, scale: 0.97 }
                          }
                          animate={{ opacity: 1, y: 0, scale: 1 }}
                          exit={
                            prefersReducedMotion
                              ? { opacity: 0 }
                              : { opacity: 0, y: -6, scale: 0.97 }
                          }
                          transition={{ duration: 0.14, ease: "easeOut" }}
                          className={`absolute left-0 right-0 top-full mt-1.5 z-50 rounded-xl p-1.5 shadow-2xl border max-h-56 overflow-y-auto ${
                            isDark
                              ? "text-zinc-200 shadow-black/70"
                              : "text-zinc-800 shadow-black/15"
                          }`}
                          style={{
                            backgroundColor: "var(--surface-control)",
                            borderColor: "var(--border-strong)",
                          }}
                        >
                          {["all", ...intentOptions].map((intent) => {
                            const isSelected = intentFilter === intent;
                            return (
                              <button
                                key={intent}
                                type="button"
                                onClick={() => {
                                  sfx.playClick?.();
                                  setIntentFilter(intent);
                                  setIsDropdownOpen(false);
                                }}
                                className={`w-full flex items-center justify-between px-3 py-1.5 rounded-lg text-xs capitalize transition-colors cursor-pointer ${
                                  isSelected
                                    ? "font-semibold"
                                    : isDark
                                      ? "hover:bg-white/10 text-slate-300"
                                      : "hover:bg-slate-100 text-slate-700"
                                }`}
                                style={
                                  isSelected
                                    ? {
                                        backgroundColor: withAlpha(
                                          primary,
                                          isDark ? 0.2 : 0.12
                                        ),
                                        color: isDark ? accent : primary,
                                      }
                                    : undefined
                                }
                              >
                                <span className="truncate">
                                  {intent === "all"
                                    ? "All activity"
                                    : intent.replaceAll("_", " ")}
                                </span>
                                {isSelected && (
                                  <Check
                                    className="w-3.5 h-3.5 shrink-0"
                                    style={{ color: accent }}
                                  />
                                )}
                              </button>
                            );
                          })}
                        </motion.div>
                      )}
                    </AnimatePresence>
                  </div>
                )}
              </div>
            )}

            {/* Grouped Scrollable History List */}
            <div className="flex-1 overflow-y-auto p-3 space-y-4 no-scrollbar">
              <AnimatePresence mode="wait" initial={false}>
                {groupedHistory.length === 0 ? (
                  <motion.div
                    key="history-empty-state"
                    initial={prefersReducedMotion ? { opacity: 0 } : { opacity: 0, y: 8, scale: 0.98 }}
                    animate={{ opacity: 1, y: 0, scale: 1 }}
                    exit={prefersReducedMotion ? { opacity: 0 } : { opacity: 0, y: -6, scale: 0.98 }}
                    transition={{ duration: MOTION_DURATION.control, ease: MOTION_EASE.snappy }}
                    className="h-full flex flex-col items-center justify-center text-center p-6 space-y-3 opacity-65"
                  >
                    <div
                      className={`p-3.5 rounded-2xl border ${
                        isDark
                          ? "bg-white/[0.04] border-white/[0.08]"
                          : "bg-slate-100 border-slate-200"
                      }`}
                    >
                      <Clock className="w-6 h-6" style={{ color: accent }} />
                    </div>
                    <div>
                      <p className="text-xs font-semibold">No commands found</p>
                      <p className="text-[11px] opacity-70 mt-1 max-w-[215px]">
                        {isFiltered
                          ? "No past entries match your search or filter."
                          : "Speak or type a command to start building your activity log."}
                      </p>
                    </div>
                    {isFiltered && (
                      <button
                        type="button"
                        onClick={() => {
                          setSearchQuery("");
                          setIntentFilter("all");
                        }}
                        className="text-[11px] font-semibold underline underline-offset-2 cursor-pointer"
                        style={{ color: accent }}
                      >
                        Reset filters
                      </button>
                    )}
                  </motion.div>
                ) : (
                  <motion.div
                    key="history-populated-list"
                    initial={prefersReducedMotion ? { opacity: 0 } : { opacity: 0, y: 6 }}
                    animate={{ opacity: 1, y: 0 }}
                    exit={prefersReducedMotion ? { opacity: 0 } : { opacity: 0, y: -4 }}
                    transition={{ duration: MOTION_DURATION.control, ease: MOTION_EASE.snappy }}
                    className="space-y-4"
                  >
                    {groupedHistory.map((group) => (
                      <div key={group.label} className="space-y-2">
                        <div className="flex items-center gap-2 px-1">
                          <span
                            className={`text-[10px] font-semibold uppercase tracking-wider ${
                              group.label === "Pinned"
                                ? "text-amber-400"
                                : isDark
                                  ? "text-slate-400"
                                  : "text-slate-500"
                            }`}
                          >
                            {group.label}
                          </span>
                          <div
                            className={`h-px flex-1 ${
                              isDark ? "bg-white/[0.07]" : "bg-slate-200/80"
                            }`}
                          />
                        </div>

                        <div className="space-y-2">
                          {group.items.map((item, idx) => (
                            <motion.div
                              key={item.id}
                              initial={prefersReducedMotion ? { opacity: 0 } : { opacity: 0, y: 8 }}
                              animate={{ opacity: 1, y: 0 }}
                              transition={{
                                duration: MOTION_DURATION.control,
                                ease: MOTION_EASE.snappy,
                                delay: prefersReducedMotion ? 0 : staggerDelay(idx, 0.025, 0.16),
                              }}
                            >
                              <HistoryListItem
                                item={item}
                                isExpanded={expandedId === item.id}
                                isPinned={pinnedIds.has(item.id)}
                                isDark={isDark}
                                primary={primary}
                                accent={accent}
                                gradient={theme.gradient}
                                onToggleExpand={toggleExpand}
                                onTogglePin={togglePin}
                                onSelect={onSelectHistoryEntry}
                                onReRun={onReRunCommand}
                              />
                            </motion.div>
                          ))}
                        </div>
                      </div>
                    ))}
                  </motion.div>
                )}
              </AnimatePresence>
            </div>

            {/* Footer */}
            <div
              className="px-4 py-2.5 border-t flex items-center justify-between text-[10px] opacity-50"
              style={{
                borderColor: "var(--border-subtle)",
              }}
            >
              <span>Synced with Amigo Memory</span>
              <span>Esc to close</span>
            </div>
          </motion.aside>
        </>
      )}
    </AnimatePresence>
  );
};

export const HistoryPanel = React.memo(HistoryPanelComponent);
export default HistoryPanel;