import React, { useEffect, useRef, useMemo, useState, useCallback } from "react";
import { Orb, type OrbState, type OrbVariant } from "@yogesharc/thinking-orbs";
import { torus, cube, octahedron, tetrahedron } from "@yogesharc/thinking-orbs/shapes";
import { mesh, dashes, squares, crosses, halftone, lines, verticalLines } from "@yogesharc/thinking-orbs/renders";
import { AssistantState, ColorTheme, ThinkingOrbStyle } from "../types";
import { COLOR_THEMES } from "../data/presets";
import { audioBus } from "../utils/audioBus";

export interface OrbVisualizerProps {
  state: AssistantState;
  colorTheme: ColorTheme;
  isDark: boolean;
  compact?: boolean;
  isPaused?: boolean;
  thinkingOrbStyle?: ThinkingOrbStyle;
  webSearchOrbStyle?: ThinkingOrbStyle;
  activeIntent?: string | null;
  activePrompt?: string | null;
  isPromptFocused?: boolean;
  onClick?: () => void;
}

export type CanvasVisualizerProps = OrbVisualizerProps;

export const STYLE_TO_ORB_STATE: Record<ThinkingOrbStyle, OrbState> = {
  globe: "searching",
  orbits: "working",
  web: "reasoning",
  morph: "compacting",
  ring: "working",
  rubik: "reasoning",
};

const ORB_LABELS: Record<AssistantState, string> = {
  idle: "Amigo is ready",
  listening: "Amigo is listening",
  processing: "Amigo is thinking",
  action_card: "Amigo is preparing choices",
  contact_picker: "Amigo is connecting details",
  working: "Amigo is working",
  completed: "Amigo completed the task",
  generated_content: "Amigo generated content for review",
};

const ORB_COLORS_DARK: Record<AssistantState, string> = {
  listening: "#00ffff",
  processing: "#67e8f9",
  working: "#a5b4fc",
  completed: "#34d399",
  generated_content: "#34d399",
  action_card: "#38bdf8",
  contact_picker: "#38bdf8",
  idle: "#38bdf8",
};

const ORB_COLORS_LIGHT: Record<AssistantState, string> = {
  listening: "#06b6d4",
  processing: "#3b82f6",
  working: "#6366f1",
  completed: "#10b981",
  generated_content: "#10b981",
  action_card: "#0284c7",
  contact_picker: "#0284c7",
  idle: "#0284c7",
};

interface OrbRenderConfig {
  state: OrbState;
  variant?: OrbVariant<OrbState>;
  shape?: any;
  render?: any;
  shapeId: string;
  renderId: string;
  speed: number;
  tilt?: number;
}

function getIntentOrbConfig(intent: string | null | undefined, webSearchOrbStyle: ThinkingOrbStyle): OrbRenderConfig | null {
  const key = (intent || "").trim().toLowerCase();
  if (!key) return null;

  if (key === "web_search" || key === "search_web" || key === "show_images" || key === "get_stock" || key === "stock_quote") {
    switch (webSearchOrbStyle) {
      case "web":
        return { state: "searching", variant: "default", render: mesh, shapeId: "sphere", renderId: "mesh", speed: 1.4, tilt: 20 };
      case "orbits":
        return { state: "working", variant: "gyro", render: dashes, shapeId: "sphere", renderId: "dashes", speed: 1.45, tilt: 25 };
      case "rubik":
        return { state: "reasoning", variant: "twins", shape: cube, shapeId: "cube", renderId: "dots", speed: 1.35, tilt: 20 };
      case "ring":
        return { state: "background", variant: "spiral", shape: torus, shapeId: "torus", renderId: "dots", speed: 1.4, tilt: 35 };
      case "morph":
        return { state: "compacting", variant: "squeeze", shape: octahedron, shapeId: "octahedron", renderId: "dots", speed: 1.35, tilt: 20 };
      case "globe":
      default:
        return { state: "searching", variant: "lighthouse", shapeId: "sphere", renderId: "dots", speed: 1.5, tilt: 20 };
    }
  }

  switch (key) {
    case "document_qa":
    case "summarize_document":
    case "ask_document":
    case "local_files":
    case "search_files":
      return { state: "using", variant: "scroll", render: lines, shapeId: "sphere", renderId: "lines", speed: 1.25, tilt: 20 };
    case "screen":
    case "read_screen":
    case "take_screenshot":
      return { state: "using", variant: "zoom", render: crosses, shapeId: "sphere", renderId: "crosses", speed: 1.25, tilt: 20 };
    case "text_delivery":
    case "generate_content":
    case "rewrite_clipboard":
      return { state: "using", variant: "type", render: verticalLines, shapeId: "sphere", renderId: "verticalLines", speed: 1.3, tilt: 20 };
    case "app_control":
    case "open_app":
    case "close_app":
      return { state: "using", variant: "snap", render: squares, shapeId: "sphere", renderId: "squares", speed: 1.35, tilt: 20 };
    case "browser":
    case "open_website":
    case "play_youtube":
      return { state: "background", variant: "spiral", render: mesh, shapeId: "sphere", renderId: "mesh", speed: 1.35, tilt: 20 };
    case "media":
      return { state: "background", variant: "default", shape: torus, shapeId: "torus", renderId: "dots", speed: 1.25, tilt: 35 };
    case "system":
      return { state: "working", variant: "gyro", shape: octahedron, shapeId: "octahedron", renderId: "dots", speed: 1.4, tilt: 20 };
    case "schedule":
    case "set_timer":
    case "set_reminder":
      return { state: "waiting", variant: "default", shape: tetrahedron, shapeId: "tetrahedron", renderId: "dots", speed: 1.25, tilt: 20 };
    case "mail_calendar":
      return { state: "using", variant: "scroll", render: halftone, shapeId: "sphere", renderId: "halftone", speed: 1.2, tilt: 20 };
    case "memory":
      return { state: "compacting", variant: "fuse", shape: octahedron, shapeId: "octahedron", renderId: "dots", speed: 1.3, tilt: 20 };
    case "info":
    case "weather":
      return { state: "searching", variant: "default", render: dashes, shapeId: "sphere", renderId: "dashes", speed: 1.25, tilt: 20 };
    case "pending_confirmation":
      return { state: "retrying", variant: "surge", shape: tetrahedron, shapeId: "tetrahedron", renderId: "dots", speed: 1.3, tilt: 20 };
    default:
      return null;
  }
}

/**
 * Computes full 3D visual configuration for the thinking orb based on
 * assistant state, active backend intent, and selected visual style preset.
 */
function getOrbRenderConfig(
  state: AssistantState,
  activeIntent: string | null | undefined,
  thinkingOrbStyle: ThinkingOrbStyle,
  webSearchOrbStyle: ThinkingOrbStyle
): OrbRenderConfig {
  // 1. Listening: audio pulse animation with recording indicator
  if (state === "listening") {
    return {
      state: "using",
      variant: "record",
      shapeId: "sphere",
      renderId: "dots",
      speed: 1.15,
      tilt: 20,
    };
  }

  // 2. Active tool intent during processing or working
  if (state === "processing" || state === "working") {
    const intentConfig = getIntentOrbConfig(activeIntent, webSearchOrbStyle);
    if (intentConfig) return intentConfig;
  }

  // 3. Processing (thinking / reasoning)
  if (state === "processing") {
    switch (thinkingOrbStyle) {
      case "globe":
        return { state: "searching", variant: "lighthouse", shapeId: "sphere", renderId: "dots", speed: 1.45, tilt: 20 };
      case "web":
        return { state: "reasoning", variant: "twins", render: mesh, shapeId: "sphere", renderId: "mesh", speed: 1.35, tilt: 20 };
      case "rubik":
        return { state: "reasoning", variant: "twins", shape: cube, shapeId: "cube", renderId: "dots", speed: 1.35, tilt: 20 };
      case "ring":
        return { state: "working", variant: "gyro", shape: torus, shapeId: "torus", renderId: "dots", speed: 1.4, tilt: 35 };
      case "morph":
        return { state: "compacting", variant: "squeeze", shapeId: "sphere", renderId: "dots", speed: 1.35, tilt: 20 };
      case "orbits":
      default:
        return { state: "working", variant: "gyro", shapeId: "sphere", renderId: "dots", speed: 1.35, tilt: 25 };
    }
  }

  // 4. Working (active background execution)
  if (state === "working") {
    switch (thinkingOrbStyle) {
      case "ring":
        return { state: "background", variant: "spiral", shape: torus, shapeId: "torus", renderId: "dots", speed: 1.5, tilt: 35 };
      case "rubik":
        return { state: "retrying", variant: "surge", shape: cube, shapeId: "cube", renderId: "dots", speed: 1.45, tilt: 20 };
      case "web":
        return { state: "background", variant: "default", render: mesh, shapeId: "sphere", renderId: "mesh", speed: 1.4, tilt: 20 };
      case "morph":
        return { state: "compacting", variant: "fuse", shapeId: "sphere", renderId: "dots", speed: 1.35, tilt: 20 };
      case "globe":
        return { state: "background", variant: "spiral", shapeId: "sphere", renderId: "dots", speed: 1.45, tilt: 20 };
      case "orbits":
      default:
        return { state: "working", variant: "default", shapeId: "sphere", renderId: "dots", speed: 1.5, tilt: 25 };
    }
  }

  // 5. Action card: user prompt/interaction needed
  if (state === "action_card") {
    return { state: "using", variant: "tap", shapeId: "sphere", renderId: "dots", speed: 1.15, tilt: 20 };
  }

  // 6. Contact picker / disambiguation
  if (state === "contact_picker") {
    return { state: "searching", variant: "default", render: halftone, shapeId: "sphere", renderId: "halftone", speed: 1.2, tilt: 20 };
  }

  // 7. Generated content: review mode
  if (state === "generated_content") {
    return { state: "using", variant: "type", render: lines, shapeId: "sphere", renderId: "lines", speed: 1.2, tilt: 20 };
  }

  // 8. Completed task
  if (state === "completed") {
    return { state: "waiting", variant: "default", shapeId: "sphere", renderId: "dots", speed: 1.25, tilt: 20 };
  }

  // 9. Idle (default standby): distinct calm look per preset
  switch (thinkingOrbStyle) {
    case "rubik":
      return { state: "reasoning", variant: "twins", shape: cube, shapeId: "cube", renderId: "dots", speed: 1.0, tilt: 20 };
    case "ring":
      return { state: "working", variant: "default", shape: torus, shapeId: "torus", renderId: "dots", speed: 1.05, tilt: 35 };
    case "web":
      return { state: "reasoning", variant: "default", render: mesh, shapeId: "sphere", renderId: "mesh", speed: 1.0, tilt: 20 };
    case "morph":
      return { state: "compacting", variant: "default", shape: octahedron, shapeId: "octahedron", renderId: "dots", speed: 0.95, tilt: 20 };
    case "globe":
      return { state: "searching", variant: "default", render: halftone, shapeId: "sphere", renderId: "halftone", speed: 1.0, tilt: 20 };
    case "orbits":
    default:
      return { state: "idle", variant: "blink", shapeId: "sphere", renderId: "dots", speed: 1.0, tilt: 25 };
  }
}

export const OrbVisualizer: React.FC<OrbVisualizerProps> = React.memo(({
  state,
  colorTheme,
  isDark,
  compact = false,
  isPaused = false,
  thinkingOrbStyle = "orbits",
  webSearchOrbStyle = "globe",
  activeIntent = null,
  isPromptFocused = false,
  onClick,
}) => {
  const isWebSearch =
    activeIntent === "web_search" ||
    activeIntent === "search_web" ||
    activeIntent === "show_images" ||
    state === ("searching" as any);

  const theme = COLOR_THEMES[colorTheme] || COLOR_THEMES.beams;
  const themeAccent = isDark ? (theme.accent || "#38bdf8") : (theme.primary || "#0284c7");

  let orbColor = isDark ? (ORB_COLORS_DARK[state] || themeAccent) : (ORB_COLORS_LIGHT[state] || themeAccent);
  // Sync idle & neutral interactive states with the user's chosen ColorTheme
  if (state === "idle" || state === "action_card" || state === "contact_picker") {
    orbColor = themeAccent;
  } else if (isWebSearch && (state === "processing" || state === "working")) {
    orbColor = isDark ? "#00f0ff" : "#0284c7";
  }

  const orbConfig = useMemo(
    () => getOrbRenderConfig(state, activeIntent, thinkingOrbStyle, webSearchOrbStyle),
    [state, activeIntent, thinkingOrbStyle, webSearchOrbStyle]
  );

  const stageRef = useRef<HTMLDivElement>(null);
  const coreRef = useRef<HTMLDivElement>(null);
  const glowRef = useRef<HTMLDivElement>(null);
  const audioTargetRef = useRef(0);
  const audioSmoothRef = useRef(0);
  const tiltTargetRef = useRef({ x: 0, y: 0 });
  const tiltSmoothRef = useRef({ x: 0, y: 0 });
  const [ripples, setRipples] = useState<number[]>([]);

  // Live microphone audio reactivity for natural breathing pulse
  useEffect(() => {
    return audioBus.subscribe((level) => {
      audioTargetRef.current = Math.min(Math.max(level, 0), 1);
    });
  }, []);

  const handlePointerMove = useCallback((e: React.PointerEvent<HTMLDivElement>) => {
    const el = stageRef.current;
    if (!el || isPaused || compact) return;
    const rect = el.getBoundingClientRect();
    const nx = ((e.clientX - rect.left) / (rect.width || 1) - 0.5) * 2;
    const ny = ((e.clientY - rect.top) / (rect.height || 1) - 0.5) * 2;
    tiltTargetRef.current = {
      x: Math.max(-1, Math.min(1, nx)) * 6,
      y: Math.max(-1, Math.min(1, ny)) * 6,
    };
  }, [isPaused, compact]);

  const handlePointerLeave = useCallback(() => {
    tiltTargetRef.current = { x: 0, y: 0 };
  }, []);

  const handleStageClick = useCallback(() => {
    setRipples((prev) => [...prev.slice(-2), Date.now()]);
    onClick?.();
  }, [onClick]);

  useEffect(() => {
    if (ripples.length === 0) return;
    const timer = window.setTimeout(() => {
      setRipples((prev) => prev.slice(1));
    }, 700);
    return () => window.clearTimeout(timer);
  }, [ripples]);

  useEffect(() => {
    if (isPaused || compact) return;
    let raf = 0;
    let lastTime = performance.now();
    let lastDraw = 0;

    const updateVisuals = (now: number) => {
      if (typeof document !== "undefined" && document.hidden) {
        raf = requestAnimationFrame(updateVisuals);
        return;
      }

      const hasPointerTilt =
        Math.abs(tiltTargetRef.current.x - tiltSmoothRef.current.x) > 0.02 ||
        Math.abs(tiltTargetRef.current.y - tiltSmoothRef.current.y) > 0.02;

      // Full framerate when listening or hovering/tilting; ~24fps calm breathing at idle
      const minInterval = state === "listening" || hasPointerTilt ? 0 : 42;
      if (minInterval > 0 && now - lastDraw < minInterval) {
        raf = requestAnimationFrame(updateVisuals);
        return;
      }
      lastDraw = now;

      const dt = Math.min((now - lastTime) / 1000, 0.05);
      lastTime = now;
      const targetAudio = state === "listening" ? audioTargetRef.current : 0;
      const timeConst = targetAudio > audioSmoothRef.current ? 0.024 : 0.06;
      const alpha = 1 - Math.exp(-dt / timeConst);
      audioSmoothRef.current += (targetAudio - audioSmoothRef.current) * alpha;

      // Smooth magnetic cursor tilt
      const tiltAlpha = 1 - Math.exp(-dt / 0.08);
      tiltSmoothRef.current.x += (tiltTargetRef.current.x - tiltSmoothRef.current.x) * tiltAlpha;
      tiltSmoothRef.current.y += (tiltTargetRef.current.y - tiltSmoothRef.current.y) * tiltAlpha;

      // Organic subtle breathing cycle + gentle focus response when prompt dock is hovered/focused
      const focusBoost = isPromptFocused && state === "idle" ? 0.032 : 0;
      const breathing = Math.sin(now / 1200) * 0.018;
      const scale = 1.0 + audioSmoothRef.current * 0.13 + breathing + focusBoost;
      const glowScale = 1.0 + audioSmoothRef.current * 0.24 + breathing * 1.6 + focusBoost * 2.2;
      const tx = tiltSmoothRef.current.x;
      const ty = tiltSmoothRef.current.y;

      if (coreRef.current) {
        coreRef.current.style.transform = `translate3d(${tx.toFixed(2)}px, ${ty.toFixed(2)}px, 0) scale(${scale.toFixed(3)})`;
      }
      if (glowRef.current) {
        glowRef.current.style.transform = `translate3d(${(tx * 1.4).toFixed(2)}px, ${(ty * 1.4).toFixed(2)}px, 0) scale(${glowScale.toFixed(3)})`;
      }
      raf = requestAnimationFrame(updateVisuals);
    };
    raf = requestAnimationFrame(updateVisuals);
    return () => cancelAnimationFrame(raf);
  }, [state, isPaused, compact, isPromptFocused]);

  const ariaLabel =
    isWebSearch && (state === "processing" || state === "working")
      ? "Amigo is searching the web"
      : ORB_LABELS[state] || ORB_LABELS.idle;

  // Remount SVG whenever state, variant, geometry, or renderer changes
  const orbKey = `${orbConfig.state}-${orbConfig.variant ?? "default"}-${orbConfig.shapeId}-${orbConfig.renderId}`;
  const isInteractive = Boolean(onClick);

  return (
    <div
      ref={stageRef}
      onPointerMove={handlePointerMove}
      onPointerLeave={handlePointerLeave}
      onClick={isInteractive ? handleStageClick : undefined}
      className={`amigo-orb-stage relative flex items-center justify-center z-0 transition-opacity duration-300 overflow-visible ${
        compact ? "compact opacity-0 scale-75 pointer-events-none" : "opacity-100 scale-100"
      } ${isInteractive ? "cursor-pointer pointer-events-auto" : "pointer-events-none"}`}
    >
      {/* Pure GPU-composited Volumetric Radial Aura (tight luminous core + soft outer bloom) */}
      <div
        ref={glowRef}
        className="absolute w-[22rem] h-[22rem] sm:w-[25rem] sm:h-[25rem] rounded-full pointer-events-none transition-opacity duration-500 overflow-visible will-change-transform"
        style={{
          background: isDark
            ? `radial-gradient(circle, ${orbColor}4d 0%, ${orbColor}26 24%, ${orbColor}0d 48%, transparent 70%)`
            : `radial-gradient(circle, ${orbColor}36 0%, ${orbColor}18 26%, ${orbColor}06 50%, transparent 70%)`,
          opacity:
            state === "listening"
              ? 1.0
              : state === "processing" || state === "working"
                ? 0.92
                : isPromptFocused
                  ? 0.95
                  : 0.78,
        }}
      />

      {/* Interactive Click Ripple Rings */}
      {ripples.map((id) => (
        <span
          key={id}
          aria-hidden="true"
          className="orb-ripple-ring absolute w-[12.5rem] h-[12.5rem] rounded-full pointer-events-none"
          style={{
            border: `1.5px solid ${orbColor}75`,
            boxShadow: `0 0 18px ${orbColor}40`,
          }}
        />
      ))}

      <div
        ref={coreRef}
        className="amigo-orb-core overflow-visible flex items-center justify-center transition-colors duration-500"
        style={{ color: orbColor }}
      >
        <Orb
          key={orbKey}
          state={orbConfig.state as any}
          variant={orbConfig.variant}
          shape={orbConfig.shape}
          render={orbConfig.render}
          tilt={orbConfig.tilt}
          size={compact ? 120 : 210}
          density={compact ? 0.75 : 0.85}
          dotSize={0.86}
          speed={orbConfig.speed}
          paused={Boolean(isPaused)}
          label={ariaLabel}
          className="pointer-events-none"
        />
      </div>
    </div>
  );
}, (prev, next) =>
  prev.state === next.state &&
  prev.colorTheme === next.colorTheme &&
  prev.isDark === next.isDark &&
  prev.compact === next.compact &&
  prev.isPaused === next.isPaused &&
  prev.thinkingOrbStyle === next.thinkingOrbStyle &&
  prev.webSearchOrbStyle === next.webSearchOrbStyle &&
  prev.activeIntent === next.activeIntent &&
  prev.isPromptFocused === next.isPromptFocused &&
  prev.onClick === next.onClick
);

export const CanvasVisualizer = OrbVisualizer;
