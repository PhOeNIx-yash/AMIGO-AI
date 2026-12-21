import React, { useMemo, useState, useEffect, useRef, useCallback } from "react";
import { motion, useReducedMotion, type Variants } from "motion/react";
import { Check, Copy } from "lucide-react";
import { sfx } from "../utils/audio";
import { ColorTheme } from "../types";
import { COLOR_THEMES } from "../data/presets";

export type TextAnimationStyle =
  | "silk_blur"
  | "fluid_glide"
  | "ambient_shimmer"
  | "calm_breathe";

const STYLE_ALIASES: Record<string, TextAnimationStyle> = {
  silk_blur: "silk_blur",
  fluid_glide: "fluid_glide",
  elastic_bounce: "fluid_glide",
  stagger_cascade: "fluid_glide",
  ambient_shimmer: "ambient_shimmer",
  gradient_shine: "ambient_shimmer",
  aurora_glow: "ambient_shimmer",
  neon_pulse: "ambient_shimmer",
  calm_breathe: "calm_breathe",
  floating_lift: "calm_breathe",
  kinetic_wave: "calm_breathe",
  hologram_typewriter: "calm_breathe",
};

export function normalizeAnimationStyle(style?: string): TextAnimationStyle {
  return (style && STYLE_ALIASES[style]) || "silk_blur";
}

const staggerContainer: Variants = {
  hidden: { opacity: 0 },
  visible: {
    opacity: 1,
    transition: { staggerChildren: 0.025, delayChildren: 0.01 },
  },
};

const staggerItem: Variants = {
  hidden: { opacity: 0, y: 6 },
  visible: {
    opacity: 1,
    y: 0,
    transition: { duration: 0.2, ease: [0.16, 1, 0.3, 1] },
  },
};

const LATEX_SYMBOLS: Record<string, string> = {
  "\\Rightarrow": "⇒",
  "\\rightarrow": "→",
  "\\leftarrow": "←",
  "\\approx": "≈",
  "\\equiv": "≡",
  "\\notin": "∉",
  "\\subset": "⊂",
  "\\partial": "∂",
  "\\nabla": "∇",
  "\\forall": "∀",
  "\\exists": "∃",
  "\\degree": "°",
  "\\ldots": "…",
  "\\times": "×",
  "\\infty": "∞",
  "\\alpha": "α",
  "\\gamma": "γ",
  "\\delta": "δ",
  "\\theta": "θ",
  "\\lambda": "λ",
  "\\sigma": "σ",
  "\\omega": "ω",
  "\\Delta": "Δ",
  "\\Sigma": "Σ",
  "\\Omega": "Ω",
  "\\cdot": "·",
  "\\beta": "β",
  "\\circ": "°",
  "\\dots": "…",
  "\\prod": "∏",
  "\\quad": " ",
  "\\div": "÷",
  "\\neq": "≠",
  "\\leq": "≤",
  "\\geq": "≥",
  "\\phi": "φ",
  "\\sum": "∑",
  "\\int": "∫",
  "\\cup": "∪",
  "\\cap": "∩",
  "\\pm": "±",
  "\\mp": "∓",
  "\\ne": "≠",
  "\\le": "≤",
  "\\ge": "≥",
  "\\to": "→",
  "\\mu": "μ",
  "\\pi": "π",
  "\\in": "∈",
  "\\%": "%",
  "\\$": "$",
};

// Precompile sorted command regexes so longer commands match before shorter prefixes
const LATEX_COMMAND_ENTRIES: Array<[RegExp, string]> = Object.entries(LATEX_SYMBOLS)
  .sort((a, b) => b[0].length - a[0].length)
  .map(([cmd, sym]) => {
    const escaped = cmd.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    const isAlphaCmd = /^\\[a-zA-Z]+$/.test(cmd);
    return [new RegExp(isAlphaCmd ? `${escaped}(?![a-zA-Z])` : escaped, "g"), sym];
  });

const SUPERSCRIPTS: Record<string, string> = {
  "0": "⁰", "1": "¹", "2": "²", "3": "³", "4": "⁴",
  "5": "⁵", "6": "⁶", "7": "⁷", "8": "⁸", "9": "⁹",
  "+": "⁺", "-": "⁻", "n": "ⁿ", "i": "ⁱ",
};

const SUBSCRIPTS: Record<string, string> = {
  "0": "₀", "1": "₁", "2": "₂", "3": "₃", "4": "₄",
  "5": "₅", "6": "₆", "7": "₇", "8": "₈", "9": "₉",
  "+": "₊", "-": "₋",
};

function _toScript(
  s: string,
  map: Record<string, string>,
  fallbackPrefix: string
): string {
  const chars = [...s];
  return chars.every((c) => c in map)
    ? chars.map((c) => map[c]).join("")
    : `${fallbackPrefix}${s}`;
}

function _unwrapCommand(expr: string, cmd: string): string {
  const re = new RegExp(`\\\\${cmd}\\s*\\{([^{}]*)\\}`, "g");
  let prev = "";
  let out = expr;
  while (out !== prev) {
    prev = out;
    out = out.replace(re, "$1");
  }
  return out;
}

export function formatLatexMath(raw: string): string {
  let s = raw.trim();
  s = s.replace(/\\left\b|\\right\b/g, "");
  for (const cmd of ["text", "mathrm", "mathbf", "mathit", "textbf", "operatorname"]) {
    s = _unwrapCommand(s, cmd);
  }
  let prev = "";
  while (s !== prev) {
    prev = s;
    s = s.replace(/\\frac\s*\{([^{}]+)\}\s*\{([^{}]+)\}/g, "($1) / ($2)");
    s = s.replace(/\\sqrt\s*\{([^{}]+)\}/g, "√($1)");
  }
  for (const [regex, sym] of LATEX_COMMAND_ENTRIES) {
    s = s.replace(regex, sym);
  }
  s = s.replace(/\^\{([^{}]+)\}/g, (_, g) => _toScript(g.trim(), SUPERSCRIPTS, "^"));
  s = s.replace(/\^([0-9+\-ni])/g, (_, g) => _toScript(g, SUPERSCRIPTS, "^"));
  s = s.replace(/_\{([^{}]+)\}/g, (_, g) => _toScript(g.trim(), SUBSCRIPTS, "_"));
  s = s.replace(/_([0-9+\-])/g, (_, g) => _toScript(g, SUBSCRIPTS, "_"));
  s = s.replace(/[{}]/g, "");
  return s.replace(/\s+/g, " ").trim();
}

export function splitMarkdownLines(text: string): string[] {
  if (!text) return [];
  const normalized = text
    .replace(
      /\$\$([\s\S]*?)\$\$/g,
      (_, body) => `\n$$ ${body.replace(/\s*\n\s*/g, " ").trim()} $$\n`
    )
    .replace(
      /\\\[([\s\S]*?)\\\]/g,
      (_, body) => `\n$$ ${body.replace(/\s*\n\s*/g, " ").trim()} $$\n`
    );
  return normalized
    .split(/\r?\n/)
    .map((l) => l.trimEnd())
    .filter((l) => l.trim().length > 0);
}

function isSafeHttpUrl(url: string): boolean {
  try {
    const parsed = new URL(url);
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}

export function renderInlineFormatting(
  text: string,
  _heroMode = false,
  isDark = true
): React.ReactNode {
  if (!text) return null;

  const tokens = text.split(
    /(\$\$[^$]+\$\$|\\\[[^\]]+\\\]|\\\([^\)]+\\\)|(?<!\$)\$(?!\s|\d+(?:[.,]\d+)?(?:\s|$))[^\n$]+?\$(?!\$)|`[^`]+`|\*\*[^*]+\*\*|\[[^\]]+\]\(https?:\/\/[^\s\)]+\)|https?:\/\/[^\s\)]+)/g
  );

  return tokens.map((part, index) => {
    if (!part) return null;

    if (
      (part.startsWith("$$") && part.endsWith("$$") && part.length > 4) ||
      (part.startsWith("\\[") && part.endsWith("\\]") && part.length > 4)
    ) {
      const inner = formatLatexMath(part.slice(2, -2));
      return (
        <span
          key={index}
          className={`inline-block px-2.5 py-1 my-0.5 rounded-lg font-mono text-[0.92em] font-medium border ${
            isDark
              ? "bg-white/[0.06] text-slate-100 border-white/[0.12]"
              : "bg-slate-100 text-slate-900 border-slate-200"
          }`}
        >
          {inner}
        </span>
      );
    }

    if (
      (part.startsWith("\\(") && part.endsWith("\\)") && part.length > 4) ||
      (part.startsWith("$") && part.endsWith("$") && part.length > 2)
    ) {
      const sliceLen = part.startsWith("\\(") ? 2 : 1;
      const inner = formatLatexMath(part.slice(sliceLen, -sliceLen));
      return (
        <span
          key={index}
          className={`inline-block px-1.5 py-0.2 rounded font-mono text-[0.9em] ${
            isDark ? "text-indigo-200 bg-white/[0.05]" : "text-indigo-700 bg-indigo-50"
          }`}
        >
          {inner}
        </span>
      );
    }

    if (part.startsWith("`") && part.endsWith("`") && part.length >= 2) {
      return (
        <code
          key={index}
          className={`inline-block px-1.5 py-0.5 mx-0.5 rounded text-[0.85em] font-mono border align-baseline ${
            isDark
              ? "bg-white/[0.08] text-slate-100 border-white/[0.12]"
              : "bg-slate-100 text-slate-900 border-slate-200"
          }`}
        >
          {part.slice(1, -1)}
        </code>
      );
    }

    if (part.startsWith("**") && part.endsWith("**") && part.length >= 4) {
      return (
        <strong
          key={index}
          className={`font-semibold ${isDark ? "text-white" : "text-slate-950"}`}
        >
          {part.slice(2, -2)}
        </strong>
      );
    }

    const mdLink = part.match(/^\[([^\]]+)\]\((https?:\/\/[^\s\)]+)\)$/);
    if (mdLink && isSafeHttpUrl(mdLink[2])) {
      return (
        <a
          key={index}
          href={mdLink[2]}
          target="_blank"
          rel="noopener noreferrer"
          className={`inline-flex items-center px-1 rounded text-[0.9em] font-medium underline underline-offset-2 transition-colors ${
            isDark
              ? "text-sky-300 hover:text-sky-200"
              : "text-sky-700 hover:text-sky-900"
          }`}
        >
          {mdLink[1]}
        </a>
      );
    }

    if (/^https?:\/\/[^\s\)]+$/.test(part)) {
      const cleaned = part.replace(/[.,;!?]+$/, "");
      const trailing = part.slice(cleaned.length);
      if (isSafeHttpUrl(cleaned)) {
        return (
          <React.Fragment key={index}>
            <a
              href={cleaned}
              target="_blank"
              rel="noopener noreferrer"
              className={`inline-flex items-center px-1 rounded text-[0.9em] font-medium underline underline-offset-2 break-all transition-colors ${
                isDark
                  ? "text-sky-300 hover:text-sky-200"
                  : "text-sky-700 hover:text-sky-900"
              }`}
            >
              {cleaned}
            </a>
            {trailing}
          </React.Fragment>
        );
      }
    }

    return <React.Fragment key={index}>{part}</React.Fragment>;
  });
}

/* -------------------------------------------------------------------------- */
/*  Structured Block Parser (Preserves Text + Code + Tables Together)         */
/* -------------------------------------------------------------------------- */
interface TableData {
  headers: string[];
  rows: string[][];
}

type ParsedBlock =
  | { kind: "line"; text: string; keyIdx: number }
  | { kind: "code"; lang: string; code: string; keyIdx: number }
  | { kind: "table"; table: TableData; keyIdx: number };

const TABLE_DIVIDER_RE = /^\|?\s*:?-{2,}:?\s*\|\s*:?-{2,}:?[\s\-:|]*$/;

function splitPipeRow(line: string): string[] {
  return line
    .trim()
    .replace(/^\|/, "")
    .replace(/\|$/, "")
    .split("|")
    .map((c) => c.trim());
}

function parseMarkdownBlocks(text: string): ParsedBlock[] {
  if (!text) return [];
  const normalized = text
    .replace(/\r\n/g, "\n")
    .replace(
      /\$\$([\s\S]*?)\$\$/g,
      (_, body) => `\n$$ ${body.replace(/\s*\n\s*/g, " ").trim()} $$\n`
    )
    .replace(
      /\\\[([\s\S]*?)\\\]/g,
      (_, body) => `\n$$ ${body.replace(/\s*\n\s*/g, " ").trim()} $$\n`
    );

  const rawLines = normalized.split("\n");
  const blocks: ParsedBlock[] = [];
  let i = 0;

  while (i < rawLines.length) {
    const trimmed = rawLines[i].trim();
    if (!trimmed) {
      i++;
      continue;
    }

    // Fenced code block
    const fenceMatch = trimmed.match(/^```(\w*)/);
    if (fenceMatch) {
      const startIdx = i;
      const lang = fenceMatch[1] || "";
      const codeLines: string[] = [];
      i++;
      while (i < rawLines.length && !rawLines[i].trim().startsWith("```")) {
        codeLines.push(rawLines[i]);
        i++;
      }
      if (i < rawLines.length) i++; // skip closing fence
      blocks.push({
        kind: "code",
        lang,
        code: codeLines.join("\n"),
        keyIdx: startIdx,
      });
      continue;
    }

    // GFM table detection (header + divider + >= 1 data row)
    if (
      rawLines[i].includes("|") &&
      i + 2 < rawLines.length &&
      TABLE_DIVIDER_RE.test(rawLines[i + 1].trim())
    ) {
      const startIdx = i;
      const headers = splitPipeRow(rawLines[i]);
      const rows: string[][] = [];
      i += 2;
      while (
        i < rawLines.length &&
        rawLines[i].trim().includes("|") &&
        !rawLines[i].trim().startsWith("```")
      ) {
        rows.push(splitPipeRow(rawLines[i]));
        i++;
      }
      if (headers.length >= 2 && rows.length > 0) {
        blocks.push({ kind: "table", table: { headers, rows }, keyIdx: startIdx });
        continue;
      }
    }

    blocks.push({ kind: "line", text: rawLines[i].trimEnd(), keyIdx: i });
    i++;
  }

  return blocks;
}

/* -------------------------------------------------------------------------- */
/*  Memoized Sub-Renderers (Isolates Checkbox & Copy State Updates)           */
/* -------------------------------------------------------------------------- */
const CodeBlockView: React.FC<{
  lang: string;
  code: string;
  isDark: boolean;
}> = React.memo(({ lang, code, isDark }) => {
  const [copied, setCopied] = useState(false);
  const timerRef = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    };
  }, []);

  const handleCopy = useCallback(() => {
    sfx.playClick?.();
    navigator.clipboard?.writeText(code).catch(() => {});
    setCopied(true);
    if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    timerRef.current = window.setTimeout(() => setCopied(false), 1600);
  }, [code]);

  return (
    <div
      className={`w-full overflow-hidden rounded-xl border ${
        isDark
          ? "bg-black/45 border-white/[0.1]"
          : "bg-slate-900 text-slate-100 border-slate-800"
      }`}
    >
      <div className="flex items-center justify-between px-3 py-1.5 border-b border-white/[0.08] text-[11px] text-slate-400">
        <span className="font-mono uppercase tracking-wider">{lang || "code"}</span>
        <button
          type="button"
          onClick={handleCopy}
          className="inline-flex items-center gap-1 hover:text-white transition-colors cursor-pointer"
        >
          {copied ? (
            <>
              <Check className="w-3 h-3 text-emerald-400"/>
              <span className="text-emerald-400">Copied</span>
            </>
          ) : (
            <>
              <Copy className="w-3 h-3"/>
              <span>Copy</span>
            </>
          )}
        </button>
      </div>
      <pre className="p-3 text-xs sm:text-[13px] font-mono leading-relaxed overflow-x-auto text-slate-100">
        <code>{code}</code>
      </pre>
    </div>
  );
});
CodeBlockView.displayName = "CodeBlockView";

const MarkdownTableView: React.FC<{
  table: TableData;
  isDark: boolean;
  primaryColor: string;
}> = React.memo(({ table, isDark, primaryColor }) => {
  const borderSubtle = isDark ? "border-white/[0.1]" : "border-slate-200";
  const textPrimary = isDark ? "text-slate-100" : "text-slate-900";
  const textSecondary = isDark ? "text-slate-300" : "text-slate-700";
  const surfaceHover = isDark ? "hover:bg-white/[0.035]" : "hover:bg-slate-50";

  return (
    <div
      className={`w-full overflow-x-auto rounded-xl border ${borderSubtle} ${
        isDark ? "bg-white/[0.02]" : "bg-white"
      }`}
    >
      <table className="w-full text-left border-collapse">
        <thead>
          <tr
            className={`border-b ${borderSubtle} ${
              isDark ? "bg-white/[0.04]" : "bg-slate-50/90"
            }`}
          >
            {table.headers.map((h, i) => (
              <th
                key={i}
                className="py-2.5 px-3 text-xs uppercase font-semibold tracking-wider whitespace-nowrap"
                style={{ color: primaryColor }}
              >
                {h}
              </th>
            ))}
          </tr>
        </thead>
        <tbody className={`divide-y ${borderSubtle}`}>
          {table.rows.map((row, rIdx) => (
            <tr key={rIdx} className={`transition-colors ${surfaceHover}`}>
              {row.map((cell, cIdx) => (
                <td
                  key={cIdx}
                  className={`py-2 px-3 text-[14.5px] leading-relaxed tabular-nums ${
                    cIdx === 0 ? `font-medium ${textPrimary}` : textSecondary
                  }`}
                >
                  {renderInlineFormatting(cell, false, isDark)}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
});
MarkdownTableView.displayName = "MarkdownTableView";

const MarkdownLineView: React.FC<{
  rawLine: string;
  idx: number;
  isDark: boolean;
  primaryColor: string;
  checked?: boolean;
  onToggleCheck: (idx: number, next: boolean) => void;
}> = React.memo(
  ({ rawLine, idx, isDark, primaryColor, checked, onToggleCheck }) => {
    const line = rawLine.trim();
    const textPrimary = isDark ? "text-slate-100" : "text-slate-900";
    const borderSubtle = isDark ? "border-white/[0.15]" : "border-slate-300";

    const blockMathMatch = line.match(/^(?:\$\$(.+)\$\$|\\\[(.+)\\\])$/);
    if (blockMathMatch) {
      const mathText = formatLatexMath(blockMathMatch[1] || blockMathMatch[2] || "");
      return (
        <motion.div
          variants={staggerItem}
          className={`w-full px-3.5 py-2.5 rounded-xl border font-mono text-[15px] text-center overflow-x-auto ${
            isDark
              ? "bg-white/[0.05] border-white/[0.1] text-slate-100"
              : "bg-slate-100/90 border-slate-200 text-slate-900"
          }`}
        >
          {mathText}
        </motion.div>
      );
    }

    const headingMatch = line.match(/^#{1,6}\s+(.+)$/);
    if (headingMatch) {
      return (
        <motion.h3
          variants={staggerItem}
          className={`text-lg font-semibold tracking-tight pt-1 ${textPrimary}`}
        >
          {renderInlineFormatting(headingMatch[1], false, isDark)}
        </motion.h3>
      );
    }

    const taskMatch = line.match(/^[-*•]\s+\[([ xX])\]\s+(.+)$/);
    if (taskMatch) {
      const isChecked =
        checked !== undefined ? checked : taskMatch[1].toLowerCase() === "x";
      return (
        <motion.div
          variants={staggerItem}
          className="flex items-start gap-2.5 text-[15.5px] leading-relaxed"
        >
          <button
            type="button"
            onClick={() => onToggleCheck(idx, !isChecked)}
            aria-label={isChecked ? "Mark incomplete" : "Mark complete"}
            className={`mt-1 w-4 h-4 rounded flex items-center justify-center border transition-all shrink-0 cursor-pointer ${
              isChecked ? "text-white scale-105" : borderSubtle
            }`}
            style={
              isChecked
                ? { backgroundColor: primaryColor, borderColor: primaryColor }
                : undefined
            }
          >
            {isChecked && <Check className="w-3 h-3 stroke-[3]"/>}
          </button>
          <span
            className={`flex-1 break-words transition-opacity ${
              isChecked ? "line-through opacity-55" : textPrimary
            }`}
          >
            {renderInlineFormatting(taskMatch[2], false, isDark)}
          </span>
        </motion.div>
      );
    }

    const numMatch = line.match(/^(\d+)\.\s+(.+)$/);
    if (numMatch) {
      return (
        <motion.div
          variants={staggerItem}
          className="flex items-start gap-2.5 text-[15.5px] leading-relaxed"
        >
          <span
            className="font-mono text-xs font-semibold shrink-0 w-5 text-right pt-1 select-none tabular-nums"
            style={{ color: primaryColor }}
          >
            {numMatch[1]}.
          </span>
          <span className={`flex-1 break-words ${textPrimary}`}>
            {renderInlineFormatting(numMatch[2], false, isDark)}
          </span>
        </motion.div>
      );
    }

    const bulletMatch = line.match(/^[-*•]\s+(.+)$/);
    if (bulletMatch) {
      const content = bulletMatch[1];
      const startsWithEmoji = /^\p{Extended_Pictographic}/u.test(content);
      return (
        <motion.div
          variants={staggerItem}
          className="flex items-start gap-2.5 text-[15.5px] leading-relaxed"
        >
          {!startsWithEmoji && (
            <span
              className="w-1.5 h-1.5 rounded-full shrink-0 mt-2.5 select-none"
              style={{ backgroundColor: primaryColor }}
              aria-hidden="true"
            />
          )}
          <span className={`flex-1 break-words ${textPrimary}`}>
            {renderInlineFormatting(content, false, isDark)}
          </span>
        </motion.div>
      );
    }

    return (
      <motion.p
        variants={staggerItem}
        className={`text-[15.5px] sm:text-base leading-relaxed whitespace-pre-wrap break-words ${textPrimary}`}
      >
        {renderInlineFormatting(line, false, isDark)}
      </motion.p>
    );
  }
);
MarkdownLineView.displayName = "MarkdownLineView";

/* -------------------------------------------------------------------------- */
/*  KineticHeading                                                            */
/* -------------------------------------------------------------------------- */
interface KineticHeadingProps {
  text: string;
  isDark: boolean;
  colorTheme?: ColorTheme;
  animationStyle?: TextAnimationStyle;
  className?: string;
  highlightWords?: string[];
  enableShimmer?: boolean;
  turnId?: string;
  isHero?: boolean;
}

export const KineticHeading: React.FC<KineticHeadingProps> = React.memo(
  ({
    text,
    isDark,
    colorTheme = "violet",
    animationStyle = "silk_blur",
    className = "",
    highlightWords = [],
    turnId,
    isHero,
  }) => {
    const prefersReducedMotion = useReducedMotion();
    const containerRef = useRef<HTMLDivElement>(null);
    const [checkedMap, setCheckedMap] = useState<Record<number, boolean>>({});
    const theme = COLOR_THEMES[colorTheme] || COLOR_THEMES.violet;
    const activeStyle = normalizeAnimationStyle(animationStyle);

    useEffect(() => {
      if (containerRef.current) containerRef.current.scrollTop = 0;
      setCheckedMap({});
    }, [text, turnId]);

    const blocks = useMemo(() => parseMarkdownBlocks(text), [text]);
    const hasRichBlocks = useMemo(
      () => blocks.some((b) => b.kind === "table" || b.kind === "code"),
      [blocks]
    );

    const isShortHero =
      isHero !== undefined
        ? isHero
        : Boolean(
            text &&
              text.trim().length <= 220 &&
              !hasRichBlocks &&
              blocks.length <= 1
          );

    const hasInlineMarkdown = useMemo(
      () =>
        Boolean(
          text &&
            /(`[^`]+`|\*\*[^*]+\*\*|\$\$|\\\[|\\\(|(?<!\$)\$(?!\s|\d)|\[[^\]]+\]\(https?:\/\/[^\s\)]+\)|https?:\/\/)/.test(
              text
            )
        ),
      [text]
    );

    const highlightSet = useMemo(() => {
      const set = new Set<string>();
      for (const hw of highlightWords) {
        const clean = hw.trim().toLowerCase();
        if (clean.length >= 2) set.add(clean);
      }
      return set;
    }, [highlightWords]);

    const words = useMemo(
      () =>
        text && isShortHero && !hasInlineMarkdown && text.trim().length <= 160
          ? text.trim().split(/\s+/).filter(Boolean)
          : [],
      [text, isShortHero, hasInlineMarkdown]
    );

    const shimmerStyle = useMemo<React.CSSProperties>(
      () => ({
        backgroundImage: isDark
          ? `linear-gradient(110deg, #f8fafc 0%, #cbd5e1 35%, ${theme.accent} 50%, #cbd5e1 65%, #f8fafc 100%)`
          : `linear-gradient(110deg, #0f172a 0%, #334155 35%, ${theme.primary} 50%, #334155 65%, #0f172a 100%)`,
        backgroundSize: "200% 100%",
        WebkitBackgroundClip: "text",
        color: "transparent",
      }),
      [isDark, theme.accent, theme.primary]
    );

    const handleToggleCheck = useCallback((idx: number, next: boolean) => {
      sfx.playClick?.();
      setCheckedMap((prev) => ({ ...prev, [idx]: next }));
    }, []);

    const textPrimary = isDark ? "text-slate-100" : "text-slate-900";

    if (!text) return null;

    // Short plain hero reply with kinetic per-word entrance
    if (isShortHero && words.length > 0) {
      return (
        <motion.div
          key={`${turnId || "t"}-${activeStyle}`}
          ref={containerRef}
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          className={`flex flex-wrap items-center justify-center gap-x-[0.3em] gap-y-1 w-full max-w-xl mx-auto text-center py-1 select-text tracking-tight ${
            className || "text-xl sm:text-2xl font-medium leading-relaxed"
          }`}
        >
          {words.map((word, idx) => {
            const cleanWord = word.replace(/^[^\w]+|[^\w]+$/g, "").toLowerCase();
            const isHighlighted = highlightSet.has(cleanWord);
            const delay = prefersReducedMotion
              ? 0
              : Math.min(0.28, idx * (words.length > 18 ? 0.014 : 0.022));

            if (prefersReducedMotion) {
              return (
                <span
                  key={`${idx}-${word}`}
                  className={`inline-block ${isHighlighted ? "font-bold" : textPrimary}`}
                  style={isHighlighted ? { color: theme.primary } : undefined}
                >
                  {word}
                </span>
              );
            }

            const anim =
              activeStyle === "fluid_glide"
                ? {
                    initial: { opacity: 0, y: 10 },
                    animate: { opacity: 1, y: 0 },
                    transition: {
                      type: "spring" as const,
                      stiffness: 280,
                      damping: 25,
                      delay,
                    },
                  }
                : activeStyle === "silk_blur"
                  ? {
                      initial: { opacity: 0, y: 6, scale: 0.98 },
                      animate: { opacity: 1, y: 0, scale: 1 },
                      transition: {
                        duration: 0.24,
                        delay,
                        ease: [0.16, 1, 0.3, 1] as const,
                      },
                    }
                  : {
                      initial: { opacity: 0, y: 5 },
                      animate: { opacity: 1, y: 0 },
                      transition: {
                        duration: 0.28,
                        delay,
                        ease: [0.22, 1, 0.36, 1] as const,
                      },
                    };

            return (
              <motion.span
                key={`${idx}-${word}`}
                {...anim}
                className={`inline-block ${
                  activeStyle === "ambient_shimmer" ? "animate-shimmer-sweep" : ""
                } ${isHighlighted ? "font-bold" : textPrimary}`}
                style={
                  isHighlighted
                    ? { color: theme.primary }
                    : activeStyle === "ambient_shimmer"
                      ? shimmerStyle
                      : undefined
                }
              >
                {word}
              </motion.span>
            );
          })}
        </motion.div>
      );
    }

    // Short formatted hero reply
    if (isShortHero) {
      return (
        <motion.div
          key={`${turnId || "t"}-hero`}
          ref={containerRef}
          initial={prefersReducedMotion ? { opacity: 0 } : { opacity: 0, y: 6, scale: 0.99 }}
          animate={{ opacity: 1, y: 0, scale: 1 }}
          transition={{ duration: 0.22, ease: [0.16, 1, 0.3, 1] }}
          className="w-full max-w-xl mx-auto text-center py-1 select-text"
        >
          <p
            className={`tracking-tight whitespace-pre-wrap break-words ${
              className || "text-xl sm:text-2xl font-medium leading-relaxed"
            } ${textPrimary}`}
          >
            {renderInlineFormatting(text.trim(), true, isDark)}
          </p>
        </motion.div>
      );
    }

    // Full multi-block structured body (preserves prose, lists, math, code, and tables)
    return (
      <motion.div
        key={`${turnId || "t"}-body`}
        ref={containerRef}
        variants={prefersReducedMotion ? undefined : staggerContainer}
        initial={prefersReducedMotion ? false : "hidden"}
        animate="visible"
        className={`w-full ${
          hasRichBlocks ? "max-w-[680px]" : "max-w-xl"
        } mx-auto text-left py-1 space-y-2.5 select-text ${textPrimary} ${className}`}
      >
        {blocks.map((block) => {
          if (block.kind === "code") {
            return (
              <motion.div
                key={`code-${block.keyIdx}`}
                variants={prefersReducedMotion ? undefined : staggerItem}
              >
                <CodeBlockView code={block.code} isDark={isDark} lang={block.lang} />
              </motion.div>
            );
          }

          if (block.kind === "table") {
            return (
              <motion.div
                key={`table-${block.keyIdx}`}
                variants={prefersReducedMotion ? undefined : staggerItem}
              >
                <MarkdownTableView isDark={isDark} primaryColor={theme.primary} table={block.table} />
              </motion.div>
            );
          }

          return (
            <MarkdownLineView
              checked={Boolean(checkedMap[block.keyIdx])}
              idx={block.keyIdx}
              isDark={isDark}
              key={`line-${block.keyIdx}`}
              onToggleCheck={handleToggleCheck}
              primaryColor={theme.primary}
              rawLine={block.text}
            />
          );
        })}
      </motion.div>
    );
  }
);
KineticHeading.displayName = "KineticHeading";

/* -------------------------------------------------------------------------- */
/*  KineticTranscript (Zero-Lag Live Speech Rendering)                        */
/* -------------------------------------------------------------------------- */
interface KineticTranscriptProps {
  text: string;
  isDark: boolean;
  colorTheme?: ColorTheme;
  isLive?: boolean;
}

export const KineticTranscript: React.FC<KineticTranscriptProps> = React.memo(
  ({ text, isDark, colorTheme = "violet", isLive = false }) => {
    const prefersReducedMotion = useReducedMotion();
    const theme = COLOR_THEMES[colorTheme] || COLOR_THEMES.violet;
    const words = useMemo(
      () => (text ? text.trim().split(/\s+/).filter(Boolean) : []),
      [text]
    );

    if (!text) return null;

    // Only animate the tail words during live speech to prevent mounting dozens of motion nodes
    const splitAt = isLive ? Math.max(0, words.length - 2) : words.length;
    const stablePrefix = words.slice(0, splitAt).join(" ");
    const liveTail = words.slice(splitAt);

    return (
      <div className="flex flex-wrap items-center gap-1 text-xs sm:text-sm font-medium">
        {stablePrefix && (
          <span className={isDark ? "text-slate-300" : "text-slate-700"}>
            {stablePrefix}
          </span>
        )}
        {liveTail.map((word, idx) => {
          const globalIdx = splitAt + idx;
          return (
            <motion.span
              key={`${globalIdx}-${word}`}
              initial={prefersReducedMotion ? false : { opacity: 0, y: 3, scale: 0.96 }}
              animate={{ opacity: 1, y: 0, scale: 1 }}
              transition={{ duration: 0.14 }}
              className="inline-block px-1.5 py-0.5 rounded-md font-semibold text-white shadow-xs"
              style={{
                backgroundColor: theme.primary,
                boxShadow: `0 2px 10px ${theme.glow}`,
              }}
            >
              {word}
            </motion.span>
          );
        })}
        {isLive && (
          <span
            className={`inline-block w-[3px] h-4 rounded-full align-middle ml-0.5 shrink-0 ${
              prefersReducedMotion ? "" : "animate-pulse"
            }`}
            style={{ backgroundColor: theme.primary }}
          />
        )}
      </div>
    );
  }
);
KineticTranscript.displayName = "KineticTranscript";

/* -------------------------------------------------------------------------- */
/*  KineticStateBadge                                                         */
/* -------------------------------------------------------------------------- */
interface KineticStateBadgeProps {
  stateText: string;
  colorTheme?: ColorTheme;
  isDark: boolean;
  pulse?: boolean;
}

export const KineticStateBadge: React.FC<KineticStateBadgeProps> = React.memo(
  ({ stateText, colorTheme = "violet", isDark, pulse = true }) => {
    const prefersReducedMotion = useReducedMotion();
    const theme = COLOR_THEMES[colorTheme] || COLOR_THEMES.violet;

    return (
      <motion.div
        initial={prefersReducedMotion ? false : { opacity: 0, scale: 0.95 }}
        animate={{ opacity: 1, scale: 1 }}
        transition={{ duration: 0.18 }}
        className={`inline-flex items-center space-x-2 px-3.5 py-1 rounded-full text-xs font-semibold tracking-wider uppercase border backdrop-blur-xl ${
          isDark
            ? "bg-black/55 border-white/12 text-white"
            : "bg-white/90 border-slate-200 text-slate-900 shadow-xs"
        }`}
      >
        <span className="relative flex h-2 w-2">
          {pulse && !prefersReducedMotion && (
            <span
              className="animate-ping absolute inline-flex h-full w-full rounded-full opacity-75"
              style={{ backgroundColor: theme.primary }}
            />
          )}
          <span
            className="relative inline-flex rounded-full h-2 w-2"
            style={{ backgroundColor: theme.primary }}
          />
        </span>
        <span
          className="font-medium"
          style={{ color: isDark ? theme.accent : theme.primary }}
        >
          {stateText}
        </span>
      </motion.div>
    );
  }
);
KineticStateBadge.displayName = "KineticStateBadge";