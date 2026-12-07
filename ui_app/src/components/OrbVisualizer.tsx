import React, { useEffect, useRef, useMemo, useState, useCallback } from "react";
import { Orb, type OrbState, type OrbVariant } from "@yogesharc/thinking-orbs";
import { torus, cube } from "@yogesharc/thinking-orbs/shapes";
import { mesh, dashes } from "@yogesharc/thinking-orbs/renders";
import { AssistantState, ColorTheme, VisualizerMode, ThinkingOrbStyle } from "../types";
import { COLOR_THEMES } from "../data/presets";
import { audioBus } from "../utils/audioBus";

export interface OrbVisualizerProps {
  mode?: VisualizerMode;
  state: AssistantState;
  colorTheme: ColorTheme;
  isDark: boolean;
  compact?: boolean;
  isPaused?: boolean;
  thinkingOrbStyle?: ThinkingOrbStyle;
  webSearchOrbStyle?: ThinkingOrbStyle;
  activeIntent?: string | null;
  activePrompt?: string | null;
  onClick?: () => void;
}

export type CanvasVisualizerProps = OrbVisualizerProps;

export const AMIGO_ORB_PRESETS: {
  id: ThinkingOrbStyle;
  name: string;
  orbState: OrbState;
  desc: string;
}[] = [
  { id: "orbits", name: "Cosmic Orbits", orbState: "working", desc: "3D planetary particle orbits" },
  { id: "rubik", name: "Puzzle Matrix", orbState: "reasoning", desc: "3D geometric reasoning cube matrix" },
  { id: "morph", name: "Morphing Core", orbState: "compacting", desc: "3D topological squeeze-and-fuse geometry" },
  { id: "ring", name: "Harmonic Rings", orbState: "working", desc: "3D quantum torus concentric orbital ring" },
  { id: "web", name: "Neural Web", orbState: "reasoning", desc: "3D synaptic constellation neural network mesh" },
  { id: "globe", name: "Radar Globe", orbState: "searching", desc: "3D scanning coordinate sphere with radar sweep" },
];

export const WEB_SEARCH_ORB_PRESETS: {
  id: ThinkingOrbStyle;
  name: string;
  orbState: OrbState;
  desc: string;
}[] = [
  { id: "globe", name: "Radar Globe", orbState: "searching", desc: "3D scanning coordinate sphere with radar sweep" },
  { id: "web", name: "Neural Web", orbState: "searching", desc: "3D synaptic constellation with packet routing" },
  { id: "orbits", name: "Satellite Orbits", orbState: "working", desc: "3D planetary orbital tracking bands" },
  { id: "rubik", name: "Index Matrix", orbState: "reasoning", desc: "3D segmented search index matrix" },
];

export const THINKING_ORB_PRESETS = AMIGO_ORB_PRESETS;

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

/**
 * Computes full 3D visual configuration for the thinking orb based on
 * assistant state, web search status, and selected visual style preset.
 */
function getOrbRenderConfig(
  state: AssistantState,
  isWebSearch: boolean,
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

  // 2. Web search mode (during processing or working)
  if (isWebSearch && (state === "processing" || state === "working")) {
    switch (webSearchOrbStyle) {
      case "web":
        return {
          state: "searching",
          render: mesh,
          shapeId: "sphere",
          renderId: "mesh",
          speed: 1.4,
          tilt: 20,
        };
      case "orbits":
        return {
          state: "working",
          variant: "default",
          render: dashes,
          shapeId: "sphere",
          renderId: "dashes",
          speed: 1.45,
          tilt: 25,
        };
      case "rubik":
        return {
          state: "reasoning",
          variant: "twins",
          shape: cube,
          shapeId: "cube",
          renderId: "dots",
          speed: 1.35,
          tilt: 20,
        };
      case "globe":
      default:
        return {
          state: "searching",
          variant: "lighthouse",
          shapeId: "sphere",
          renderId: "dots",
          speed: 1.5,
          tilt: 20,
        };
    }
  }

  // 3. Processing (thinking / reasoning)
  if (state === "processing") {
    switch (thinkingOrbStyle) {
      case "globe":
        return {
          state: "searching",
          variant: "lighthouse",
          shapeId: "sphere",
          renderId: "dots",
          speed: 1.45,
          tilt: 20,
        };
      case "web":
        return {
          state: "reasoning",
          variant: "twins",
          render: mesh,
          shapeId: "sphere",
          renderId: "mesh",
          speed: 1.35,
          tilt: 20,
        };
      case "rubik":
        return {
          state: "reasoning",
          variant: "twins",
          shape: cube,
          shapeId: "cube",
          renderId: "dots",
          speed: 1.35,
          tilt: 20,
        };
      case "ring":
        return {
          state: "working",
          variant: "default",
          shape: torus,
          shapeId: "torus",
          renderId: "dots",
          speed: 1.4,
          tilt: 35,
        };
      case "morph":
        return {
          state: "compacting",
          variant: "squeeze",
          shapeId: "sphere",
          renderId: "dots",
          speed: 1.35,
          tilt: 20,
        };
      case "orbits":
      default:
        return {
          state: "reasoning",
          variant: "twins",
          shapeId: "sphere",
          renderId: "dots",
          speed: 1.35,
          tilt: 25,
        };
    }
  }

  // 4. Working (active task execution in background)
  if (state === "working") {
    switch (thinkingOrbStyle) {
      case "ring":
        return {
          state: "working",
          variant: "default",
          shape: torus,
          shapeId: "torus",
          renderId: "dots",
          speed: 1.5,
          tilt: 35,
        };
      case "rubik":
        return {
          state: "reasoning",
          variant: "twins",
          shape: cube,
          shapeId: "cube",
          renderId: "dots",
          speed: 1.45,
          tilt: 20,
        };
      case "web":
        return {
          state: "reasoning",
          variant: "twins",
          render: mesh,
          shapeId: "sphere",
          renderId: "mesh",
          speed: 1.4,
          tilt: 20,
        };
      case "morph":
        return {
          state: "compacting",
          variant: "fuse",
          shapeId: "sphere",
          renderId: "dots",
          speed: 1.35,
          tilt: 20,
        };
      case "globe":
        return {
          state: "searching",
          variant: "lighthouse",
          shapeId: "sphere",
          renderId: "dots",
          speed: 1.45,
          tilt: 20,
        };
      case "orbits":
      default:
        return {
          state: "working",
          variant: "default",
          shapeId: "sphere",
          renderId: "dots",
          speed: 1.5,
          tilt: 25,
        };
    }
  }

  // 5. Action card: user prompt/interaction needed
  if (state === "action_card") {
    return {
      state: "using",
      variant: "tap",
      shapeId: "sphere",
      renderId: "dots",
      speed: 1.15,
      tilt: 20,
    };
  }

  // 6. Contact picker / disambiguation: scanning coordinate spots
  if (state === "contact_picker") {
    return {
      state: "searching",
      variant: "default",
      shapeId: "sphere",
      renderId: "dots",
      speed: 1.2,
      tilt: 20,
    };
  }

  // 7. Generated content: typing characters / review mode
  if (state === "generated_content") {
    return {
      state: "using",
      variant: "type",
      shapeId: "sphere",
      renderId: "dots",
      speed: 1.2,
      tilt: 20,
    };
  }

  // 8. Completed task: comet spiraling smoothly around the orb
  if (state === "completed") {
    return {
      state: "waiting",
      variant: "default",
      shapeId: "sphere",
      renderId: "dots",
      speed: 1.25,
      tilt: 20,
    };
  }

  // 9. Idle (default standby): reflects the user's chosen aesthetic preset!
  // This guarantees each style has an immediate, unique, and visible 3D animation even at rest.
  switch (thinkingOrbStyle) {
    case "rubik":
      return {
        state: "reasoning",
        variant: "twins",
        shape: cube,
        shapeId: "cube",
        renderId: "dots",
        speed: 1.0,
        tilt: 20,
      };
    case "ring":
      return {
        state: "working",
        variant: "default",
        shape: torus,
        shapeId: "torus",
        renderId: "dots",
        speed: 1.05,
        tilt: 35,
      };
    case "web":
      return {
        state: "reasoning",
        variant: "default",
        render: mesh,
        shapeId: "sphere",
        renderId: "mesh",
        speed: 1.0,
        tilt: 20,
      };
    case "morph":
      return {
        state: "compacting",
        variant: "squeeze",
        shapeId: "sphere",
        renderId: "dots",
        speed: 0.95,
        tilt: 20,
      };
    case "globe":
      return {
        state: "searching",
        variant: "lighthouse",
        shapeId: "sphere",
        renderId: "dots",
        speed: 1.0,
        tilt: 20,
      };
    case "orbits":
    default:
      return {
        state: "working",
        variant: "default",
        shapeId: "sphere",
        renderId: "dots",
        speed: 1.0,
        tilt: 25,
      };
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
  onClick,
}) => {
  const isWebSearch =
    activeIntent === "web_search" ||
    activeIntent === "search_web" ||
    activeIntent === "show_images" ||
    state === ("searching" as any);

  const theme = COLOR_THEMES[colorTheme] || COLOR_THEMES.beams || COLOR_THEMES.violet;
  const themeAccent = isDark ? (theme.accent || "#38bdf8") : (theme.primary || "#0284c7");

  let orbColor = isDark ? (ORB_COLORS_DARK[state] || themeAccent) : (ORB_COLORS_LIGHT[state] || themeAccent);
  // Sync idle & neutral interactive states with the user's chosen ColorTheme
  if (state === "idle" || state === "action_card" || state === "contact_picker") {
    orbColor = themeAccent;
  } else if (isWebSearch && (state === "processing" || state === "working")) {
    orbColor = isDark ? "#00f0ff" : "#0284c7";
  }

  const orbConfig = useMemo(
    () => getOrbRenderConfig(state, isWebSearch, thinkingOrbStyle, webSearchOrbStyle),
    [state, isWebSearch, thinkingOrbStyle, webSearchOrbStyle]
  );

  const stageRef = useRef<HTMLDivElement>(null);
  const coreRef = useRef<HTMLDivElement>(null);
  const glowRef = useRef<HTMLDivElement>(null);
  const ringRef = useRef<HTMLDivElement>(null);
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

      // Organic subtle breathing cycle
      const breathing = Math.sin(now / 1200) * 0.018;
      const scale = 1.0 + audioSmoothRef.current * 0.13 + breathing;
      const glowScale = 1.0 + audioSmoothRef.current * 0.24 + breathing * 1.6;
      const tx = tiltSmoothRef.current.x;
      const ty = tiltSmoothRef.current.y;

      if (coreRef.current) {
        coreRef.current.style.transform = `translate3d(${tx.toFixed(2)}px, ${ty.toFixed(2)}px, 0) scale(${scale.toFixed(3)})`;
      }
      if (glowRef.current) {
        glowRef.current.style.transform = `translate3d(${(tx * 1.4).toFixed(2)}px, ${(ty * 1.4).toFixed(2)}px, 0) scale(${glowScale.toFixed(3)})`;
      }
      if (ringRef.current) {
        const ringScale = 1.0 + audioSmoothRef.current * 0.18 + Math.sin(now / 1600) * 0.02;
        ringRef.current.style.transform = `scale(${ringScale.toFixed(3)}) translateZ(0)`;
      }
      raf = requestAnimationFrame(updateVisuals);
    };
    raf = requestAnimationFrame(updateVisuals);
    return () => cancelAnimationFrame(raf);
  }, [state, isPaused, compact]);

  const ariaLabel =
    isWebSearch && (state === "processing" || state === "working")
      ? "Amigo is searching the web"
      : ORB_LABELS[state] || ORB_LABELS.idle;

  // Only remount the SVG container when geometry or renderer type actually changes
  const orbKey = `${orbConfig.shapeId}-${orbConfig.renderId}`;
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
      {/* Pure GPU-composited Soft Multi-Stop Radial Aura (no expensive CSS blur() filter) */}
      <div
        ref={glowRef}
        className="absolute w-[22rem] h-[22rem] sm:w-[26rem] sm:h-[26rem] rounded-full pointer-events-none transition-opacity duration-500 overflow-visible will-change-transform"
        style={{
          background: isDark
            ? `radial-gradient(circle, ${orbColor}42 0%, ${orbColor}22 28%, ${orbColor}0c 52%, transparent 72%)`
            : `radial-gradient(circle, ${orbColor}30 0%, ${orbColor}16 28%, ${orbColor}06 52%, transparent 72%)`,
          opacity: state === "listening" ? 1.0 : state === "processing" || state === "working" ? 0.92 : 0.8,
        }}
      />

      {/* Subtle Orbital Energy Halo Ring */}
      <div
        ref={ringRef}
        className="absolute w-[14.5rem] h-[14.5rem] sm:w-[16rem] sm:h-[16rem] rounded-full pointer-events-none transition-colors duration-500 will-change-transform"
        style={{
          border: `1px solid ${orbColor}${state === "listening" ? "55" : state === "processing" || state === "working" ? "38" : "1c"}`,
          boxShadow: `inset 0 0 28px ${orbColor}${state === "listening" ? "26" : "0f"}`,
        }}
      />

      {/* Interactive Click Ripple Rings */}
      {ripples.map((id) => (
        <span
          key={id}
          aria-hidden="true"
          className="orb-ripple-ring absolute w-[14rem] h-[14rem] rounded-full pointer-events-none"
          style={{
            border: `1.5px solid ${orbColor}80`,
            boxShadow: `0 0 20px ${orbColor}40`,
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
          density={compact ? 0.58 : 0.52}
          dotSize={1.26}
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
  prev.onClick === next.onClick
);

export const CanvasVisualizer = OrbVisualizer;
