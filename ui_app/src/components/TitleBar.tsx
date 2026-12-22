import React, { useState, useEffect, useCallback } from "react";
import { motion, AnimatePresence, useReducedMotion } from "motion/react";
import { AudioLines, History, Settings, MessageSquare } from "lucide-react";
import { MOTION_SPRING, MOTION_DURATION, MOTION_EASE } from "../utils/motionConfig";
import { ColorTheme, PluginMode, ViewMode } from "../types";
import { COLOR_THEMES } from "../data/presets";
import { runtimeConfig } from "../config/runtimeConfig";
import { TextAnimationStyle } from "./KineticText";
import { sfx } from "../utils/audio";

export interface TitleBarProps {
  isDark: boolean;
  colorTheme: ColorTheme;
  showHistory: boolean;
  onToggleHistory: () => void;
  historyCount: number;
  showSettings?: boolean;
  onToggleSettings?: () => void;
  onOpenBackendSettings?: () => void;
  isBackendCustom?: boolean;
  viewMode?: ViewMode;
  onToggleViewMode?: () => void;
  onChangeViewMode?: (mode: ViewMode) => void;
  // Legacy / optional props kept for backward-compatible interface calls
  onToggleTheme?: () => void;
  soundEnabled?: boolean;
  onToggleSound?: () => void;
  onChangeColorTheme?: (theme: ColorTheme) => void;
  textAnimationStyle?: TextAnimationStyle;
  onChangeTextAnimationStyle?: (style: TextAnimationStyle) => void;
  onReset?: () => void;
  pluginMode?: PluginMode;
  onChangePluginMode?: (mode: PluginMode) => void;
  isOpen?: boolean;
  onToggleOpen?: () => void;
}

export const TitleBar: React.FC<TitleBarProps> = React.memo(
  ({
    isDark,
    colorTheme,
    showHistory,
    onToggleHistory,
    historyCount,
    showSettings = false,
    onToggleSettings,
    onOpenBackendSettings,
    isBackendCustom = false,
    viewMode = "assistant",
    onToggleViewMode,
    onChangeViewMode,
  }) => {
    const prefersReducedMotion = useReducedMotion();
    const theme = COLOR_THEMES[colorTheme] || COLOR_THEMES.beams;

    const [isOnline, setIsOnline] = useState<boolean>(true);
    const [latencyMs, setLatencyMs] = useState<number | null>(null);
    const [tabVisible, setTabVisible] = useState<boolean>(
      typeof document !== "undefined" ? !document.hidden : true
    );

    useEffect(() => {
      let isSubscribed = true;
      let abortController: AbortController | null = null;
      let timeoutId: ReturnType<typeof setTimeout> | null = null;
      let consecutiveMisses = 0;

      const clearPendingTimer = () => {
        if (timeoutId !== null) {
          clearTimeout(timeoutId);
          timeoutId = null;
        }
      };

      // Listen to real-time SSE stream status events from App.tsx
      const handleBackendStatus = (e: Event) => {
        const customEvent = e as CustomEvent<{ online: boolean }>;
        if (typeof customEvent.detail?.online === "boolean") {
          consecutiveMisses = customEvent.detail.online ? 0 : 2;
          setIsOnline(customEvent.detail.online);
        }
      };
      window.addEventListener("amigo_backend_status", handleBackendStatus);

      const checkBackendStatus = async () => {
        if (typeof document !== "undefined" && document.hidden) return;

        abortController?.abort();
        clearPendingTimer();

        const controller = new AbortController();
        abortController = controller;
        timeoutId = setTimeout(() => {
          try {
            controller.abort();
          } catch {}
        }, 3500);

        const base = runtimeConfig?.apiBaseUrl || "";
        const started = performance.now();

        try {
          const res = await fetch(`${base}/api/system-stats`, {
            signal: controller.signal,
          });
          clearPendingTimer();
          if (!isSubscribed || controller.signal.aborted) return;

          if (res.ok) {
            const stats = await res.json();
            const healthy = stats?.online !== false;
            consecutiveMisses = healthy ? 0 : consecutiveMisses + 1;
            setIsOnline(healthy);
            setLatencyMs(Math.round(performance.now() - started));
          } else {
            consecutiveMisses += 1;
            if (consecutiveMisses >= 2) setIsOnline(false);
          }
        } catch (err: any) {
          clearPendingTimer();
          if (!isSubscribed) return;
          if (err?.name !== "AbortError") {
            consecutiveMisses += 1;
            if (consecutiveMisses >= 2) {
              setIsOnline(false);
              setLatencyMs(null);
            }
          }
        }
      };

      checkBackendStatus();
      const interval = setInterval(checkBackendStatus, 20000);

      const handleVisibility = () => {
        const visible = !document.hidden;
        setTabVisible(visible);
        if (visible) checkBackendStatus();
      };
      document.addEventListener("visibilitychange", handleVisibility);

      return () => {
        isSubscribed = false;
        clearPendingTimer();
        try {
          abortController?.abort();
        } catch {}
        window.removeEventListener("amigo_backend_status", handleBackendStatus);
        document.removeEventListener("visibilitychange", handleVisibility);
        clearInterval(interval);
      };
    }, []);

    const handleSelectMode = useCallback(
      (target: ViewMode) => {
        if (viewMode === target) return;
        sfx.playClick?.();
        if (onChangeViewMode) onChangeViewMode(target);
        else onToggleViewMode?.();
      },
      [viewMode, onChangeViewMode, onToggleViewMode]
    );

    const handleHistoryClick = useCallback(() => {
      sfx.playClick?.();
      onToggleHistory();
    }, [onToggleHistory]);

    const handleSettingsClick = useCallback(() => {
      sfx.playClick?.();
      onToggleSettings?.();
    }, [onToggleSettings]);

    const showPing = isOnline && tabVisible && !prefersReducedMotion;
    const statusTooltip = isOnline
      ? `Backend connected${latencyMs !== null ? ` (${latencyMs}ms)` : ""}${
          onOpenBackendSettings ? " — Click to configure" : ""
        }`
      : `Backend disconnected${onOpenBackendSettings ? " — Click to configure" : ""}`;
    const formattedHistoryCount = historyCount > 99 ? "99+" : String(historyCount);

    const statusContent = (
      <>
        <span className="relative flex h-1.5 w-1.5">
          {showPing && (
            <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-emerald-400 opacity-75" />
          )}
          <span
            className={`relative inline-flex rounded-full h-1.5 w-1.5 ${
              isOnline ? "bg-emerald-400" : "bg-rose-400"
            }`}
          />
        </span>
        <span>{isOnline ? "Online" : "Offline"}</span>
        {isBackendCustom && (
          <span
            className="w-1.5 h-1.5 rounded-full bg-cyan-400"
            title="Custom Endpoint"
          />
        )}
      </>
    );

    return (
      <header
        id="windows-11-titlebar"
        className={`relative z-50 w-full shrink-0 min-w-0 flex items-center justify-between gap-2 px-3.5 pt-[max(0.625rem,env(safe-area-inset-top))] pb-2.5 border-b select-none transition-colors duration-200 ${
          isDark ? "text-zinc-200" : "text-zinc-800"
        }`}
        style={{
          backgroundColor: "color-mix(in srgb, var(--surface-canvas) 88%, transparent)",
          borderColor: "var(--border-subtle)",
          backdropFilter: "blur(16px)",
          WebkitBackdropFilter: "blur(16px)",
        }}
      >
        {/* Left: Brand Identity & History */}
        <div className="flex items-center space-x-2.5 sm:space-x-3 min-w-0">
          <div className="flex items-center space-x-2">
            <div
              className="w-6 h-6 rounded-md flex items-center justify-center border transition-colors duration-200"
              style={{
                backgroundColor: "var(--surface-control)",
                borderColor: "var(--border-strong)",
                boxShadow: "var(--highlight-inner)",
              }}
              aria-hidden="true"
            >
              <span
                className="w-2 h-2 rounded-full transition-colors duration-200"
                style={{
                  backgroundColor: "var(--accent)",
                  boxShadow: "0 0 8px var(--accent-glow)",
                }}
              />
            </div>

            <div className="flex items-center space-x-1.5">
              <span className="text-xs font-semibold tracking-tight">Amigo</span>
              {onOpenBackendSettings ? (
                <button
                  type="button"
                  onClick={onOpenBackendSettings}
                  aria-label={statusTooltip}
                  title={statusTooltip}
                  className={`text-[10px] px-2 py-0.5 rounded-full font-mono border flex items-center space-x-1 transition-colors duration-200 cursor-pointer focus:outline-none focus-visible:ring-2 ${
                    isOnline
                      ? "bg-emerald-500/10 text-emerald-500 dark:text-emerald-400 border-emerald-500/25 hover:bg-emerald-500/15"
                      : "bg-rose-500/10 text-rose-500 dark:text-rose-400 border-rose-500/25 hover:bg-rose-500/15"
                  }`}
                >
                  {statusContent}
                </button>
              ) : (
                <span
                  title={statusTooltip}
                  className={`text-[10px] px-1.5 py-0.5 rounded-full font-mono border flex items-center space-x-1 transition-colors duration-200 ${
                    isOnline
                      ? "bg-emerald-500/10 text-emerald-500 dark:text-emerald-400 border-emerald-500/25"
                      : "bg-rose-500/10 text-rose-500 dark:text-rose-400 border-rose-500/25"
                  }`}
                >
                  {statusContent}
                </span>
              )}
            </div>
          </div>

          <span className="text-xs opacity-15 hidden sm:inline">|</span>

          <button
            id="history-sidebar-toggle-btn"
            type="button"
            aria-label="Toggle Command History Panel"
            aria-pressed={showHistory}
            onClick={handleHistoryClick}
            className={`relative px-2.5 py-1 rounded-lg transition-all duration-200 flex items-center space-x-1.5 text-xs border cursor-pointer active:scale-[0.96] focus:outline-none focus-visible:ring-2 focus-visible:ring-[var(--accent-border)] ${
              showHistory
                ? isDark
                  ? "text-zinc-50 font-medium"
                  : "text-zinc-950 font-medium"
                : isDark
                  ? "text-zinc-400 hover:text-zinc-100 hover:bg-white/[0.05]"
                  : "text-zinc-600 hover:text-zinc-950 hover:bg-black/[0.04]"
            }`}
            style={
              showHistory
                ? {
                    backgroundColor: "var(--accent-soft)",
                    borderColor: "var(--accent-border)",
                  }
                : {
                    backgroundColor: "transparent",
                    borderColor: "var(--border-subtle)",
                  }
            }
            title="Toggle Command History Panel"
          >
            <History
              className="w-3.5 h-3.5 transition-colors duration-200"
              strokeWidth={1.75}
              style={{ color: showHistory ? "var(--accent)" : undefined }}
            />
            <span className="hidden sm:inline">History</span>
            <AnimatePresence initial={false}>
              {historyCount > 0 && (
                <motion.span
                  key="history-count-badge"
                  initial={prefersReducedMotion ? { opacity: 0 } : { opacity: 0, scale: 0.72 }}
                  animate={{ opacity: 1, scale: 1 }}
                  exit={prefersReducedMotion ? { opacity: 0 } : { opacity: 0, scale: 0.72 }}
                  transition={{ duration: MOTION_DURATION.micro, ease: MOTION_EASE.settle }}
                  className={`text-[10px] font-medium px-1.5 py-0.5 rounded-full tabular-nums ${
                    showHistory
                      ? isDark
                        ? "bg-white/10 text-zinc-100"
                        : "bg-black/10 text-zinc-900"
                      : isDark
                        ? "bg-white/[0.07] text-zinc-400"
                        : "bg-black/[0.06] text-zinc-600"
                  }`}
                >
                  {formattedHistoryCount}
                </motion.span>
              )}
            </AnimatePresence>
          </button>
        </div>

        {/* Right Controls: Unified Segmented Control & Settings */}
        <div className="flex items-center space-x-2 shrink-0">
          <div
            role="tablist"
            aria-label="Workspace mode"
            className="relative flex items-center p-0.5 rounded-lg border text-xs transition-colors duration-200"
            style={{
              backgroundColor: "var(--surface-elevated)",
              borderColor: "var(--border-subtle)",
            }}
          >
            <button
              id="titlebar-mode-assistant-btn"
              type="button"
              role="tab"
              aria-selected={viewMode === "assistant"}
              aria-label="Switch to Assistant Voice Mode"
              onClick={() => handleSelectMode("assistant")}
              className={`relative z-10 px-2.5 py-1 rounded-md flex items-center space-x-1.5 transition-colors duration-200 text-xs cursor-pointer focus:outline-none ${
                viewMode === "assistant"
                  ? isDark
                    ? "text-zinc-50 font-medium"
                    : "text-zinc-950 font-medium"
                  : isDark
                    ? "text-zinc-400 hover:text-zinc-200"
                    : "text-zinc-500 hover:text-zinc-800"
              }`}
              title="Assistant Mode (Voice & Orb)"
            >
              {viewMode === "assistant" && (
                <motion.span
                  layoutId="view-mode-active-pill"
                  transition={
                    prefersReducedMotion
                      ? { duration: 0.1 }
                      : MOTION_SPRING.indicator
                  }
                  className="absolute inset-0 rounded-[6px] border -z-10"
                  style={{
                    backgroundColor: "var(--surface-control)",
                    borderColor: "var(--border-strong)",
                    boxShadow: "var(--highlight-inner)",
                  }}
                />
              )}
              <AudioLines
                className="w-3.5 h-3.5 transition-colors duration-200"
                strokeWidth={1.75}
                style={{ color: viewMode === "assistant" ? "var(--accent)" : undefined }}
              />
              <span className="hidden sm:inline">Assistant</span>
            </button>

            <button
              id="titlebar-mode-chat-btn"
              type="button"
              role="tab"
              aria-selected={viewMode === "chat"}
              aria-label="Switch to Chat Mode"
              onClick={() => handleSelectMode("chat")}
              className={`relative z-10 px-2.5 py-1 rounded-md flex items-center space-x-1.5 transition-colors duration-200 text-xs cursor-pointer focus:outline-none ${
                viewMode === "chat"
                  ? isDark
                    ? "text-zinc-50 font-medium"
                    : "text-zinc-950 font-medium"
                  : isDark
                    ? "text-zinc-400 hover:text-zinc-200"
                    : "text-zinc-500 hover:text-zinc-800"
              }`}
              title="Chat Mode (Threads, Graphs & Tables)"
            >
              {viewMode === "chat" && (
                <motion.span
                  layoutId="view-mode-active-pill"
                  transition={
                    prefersReducedMotion
                      ? { duration: 0.1 }
                      : MOTION_SPRING.indicator
                  }
                  className="absolute inset-0 rounded-[6px] border -z-10"
                  style={{
                    backgroundColor: "var(--surface-control)",
                    borderColor: "var(--border-strong)",
                    boxShadow: "var(--highlight-inner)",
                  }}
                />
              )}
              <MessageSquare
                className="w-3.5 h-3.5 transition-colors duration-200"
                strokeWidth={1.75}
                style={{ color: viewMode === "chat" ? "var(--accent)" : undefined }}
              />
              <span>Chat</span>
            </button>
          </div>

          <button
            id="settings-page-toggle-btn"
            type="button"
            aria-label="Toggle Assistant Settings"
            aria-pressed={showSettings}
            onClick={handleSettingsClick}
            className={`relative px-2.5 py-1 rounded-lg transition-all duration-200 flex items-center space-x-1.5 text-xs border cursor-pointer active:scale-[0.96] focus:outline-none focus-visible:ring-2 focus-visible:ring-[var(--accent-border)] ${
              showSettings
                ? isDark
                  ? "text-zinc-50 font-medium"
                  : "text-zinc-950 font-medium"
                : isDark
                  ? "text-zinc-400 hover:text-zinc-100 hover:bg-white/[0.05]"
                  : "text-zinc-600 hover:text-zinc-950 hover:bg-black/[0.04]"
            }`}
            style={
              showSettings
                ? {
                    backgroundColor: "var(--accent-soft)",
                    borderColor: "var(--accent-border)",
                  }
                : {
                    backgroundColor: "transparent",
                    borderColor: "var(--border-subtle)",
                  }
            }
            title="Toggle Assistant Settings"
          >
            <Settings
              className="w-3.5 h-3.5 transition-colors duration-200"
              strokeWidth={1.75}
              style={{ color: showSettings ? "var(--accent)" : undefined }}
            />
            <span className="hidden sm:inline">Settings</span>
          </button>
        </div>
      </header>
    );
  }
);
TitleBar.displayName = "TitleBar";