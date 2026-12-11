import React, { useState, useEffect, useCallback } from "react";
import { motion, useReducedMotion } from "motion/react";
import { Sparkles, History, Settings, MessageSquare } from "lucide-react";
import { ColorTheme, PluginMode, VisualizerMode, ViewMode } from "../types";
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
  visualizerMode?: VisualizerMode;
  onChangeVisualizerMode?: (mode: VisualizerMode) => void;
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
    const theme = COLOR_THEMES[colorTheme] || COLOR_THEMES.beams || COLOR_THEMES.violet;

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
        className={`relative z-50 w-full shrink-0 min-w-0 flex items-center justify-between gap-2 px-3.5 pt-[max(0.625rem,env(safe-area-inset-top))] pb-2.5 transition-colors duration-300 border-b select-none ${
          viewMode === "chat"
            ? isDark
              ? "bg-[#050507]/90 border-white/[0.08] text-slate-100 backdrop-blur-xl"
              : "bg-white/92 border-slate-200/85 text-slate-900 backdrop-blur-xl"
            : isDark
              ? "bg-black/30 border-white/[0.07] text-slate-200 backdrop-blur-xl"
              : "bg-white/75 border-black/[0.06] text-slate-800 backdrop-blur-xl"
        }`}
      >
        {/* Subtle bottom accent hairline */}
        <div
          className="pointer-events-none absolute inset-x-10 bottom-0 h-px opacity-45"
          style={{
            background: `linear-gradient(90deg, transparent, ${theme.accent}, transparent)`,
          }}
        />

        {/* Left: Brand Identity & History */}
        <div className="flex items-center space-x-2.5 sm:space-x-3 min-w-0">
          <div className="flex items-center space-x-2">
            <div
              className="w-6 h-6 rounded-lg flex items-center justify-center text-white shadow-sm transition-transform hover:scale-105"
              style={{
                background: theme.gradient,
                boxShadow: `0 2px 10px ${theme.glow}`,
              }}
            >
              <Sparkles className="w-3.5 h-3.5"/>
            </div>

            <div className="flex items-center space-x-1.5">
              <span className="text-xs font-semibold tracking-tight">Amigo</span>
              {onOpenBackendSettings ? (
                <button
                  type="button"
                  onClick={onOpenBackendSettings}
                  aria-label={statusTooltip}
                  title={statusTooltip}
                  className={`text-[10px] px-2 py-0.5 rounded-full font-mono border flex items-center space-x-1 transition-colors duration-200 cursor-pointer focus:outline-none focus-visible:ring-2 focus-visible:ring-sky-400 ${
                    isOnline
                      ? "bg-emerald-500/15 text-emerald-400 border-emerald-500/30 hover:bg-emerald-500/25"
                      : "bg-rose-500/15 text-rose-400 border-rose-500/30 hover:bg-rose-500/25"
                  }`}
                >
                  {statusContent}
                </button>
              ) : (
                <span
                  title={statusTooltip}
                  className={`text-[10px] px-1.5 py-0.5 rounded-full font-mono border flex items-center space-x-1 transition-colors duration-200 ${
                    isOnline
                      ? "bg-emerald-500/15 text-emerald-400 border-emerald-500/30"
                      : "bg-rose-500/15 text-rose-400 border-rose-500/30"
                  }`}
                >
                  {statusContent}
                </span>
              )}
            </div>
          </div>

          <span className="text-xs opacity-20 hidden sm:inline">|</span>

          <button
            id="history-sidebar-toggle-btn"
            type="button"
            aria-label="Toggle Command History Panel"
            aria-pressed={showHistory}
            onClick={handleHistoryClick}
            className={`relative px-2.5 py-1 rounded-lg transition-colors duration-200 flex items-center space-x-1.5 text-xs border cursor-pointer focus:outline-none focus-visible:ring-2 focus-visible:ring-sky-400 ${
              showHistory
                ? "text-white shadow-sm font-semibold"
                : isDark
                  ? "bg-white/[0.04] hover:bg-white/[0.09] border-white/[0.08] text-slate-300 hover:text-white"
                  : "bg-black/[0.04] hover:bg-black/[0.08] border-black/[0.08] text-slate-700 hover:text-black"
            }`}
            style={
              showHistory
                ? { backgroundColor: theme.primary, borderColor: theme.primary }
                : undefined
            }
            title="Toggle Command History Panel"
          >
            <History className="w-3.5 h-3.5" style={{ color: showHistory ? "#fff" : theme.accent }} />
            <span className="hidden sm:inline">History</span>
            {historyCount > 0 && (
              <span
                className={`text-[10px] font-bold px-1.5 py-0.5 rounded-full tabular-nums ${
                  showHistory
                    ? "bg-white/25 text-white"
                    : isDark
                      ? "bg-white/10 text-slate-300"
                      : "bg-black/10 text-slate-700"
                }`}
              >
                {formattedHistoryCount}
              </span>
            )}
          </button>
        </div>

        {/* Right Controls: Mode Switcher & Settings */}
        <div className="flex items-center space-x-2 shrink-0">
          <div
            role="tablist"
            aria-label="Workspace mode"
            className={`relative flex items-center p-0.5 rounded-lg border text-xs ${
              isDark
                ? "bg-white/[0.04] border-white/[0.08]"
                : "bg-black/[0.04] border-black/[0.08]"
            }`}
          >
            <button
              id="titlebar-mode-assistant-btn"
              type="button"
              role="tab"
              aria-selected={viewMode === "assistant"}
              aria-label="Switch to Assistant Voice Mode"
              onClick={() => handleSelectMode("assistant")}
              className={`relative z-10 px-2.5 py-1 rounded-md flex items-center space-x-1.5 transition-colors duration-200 text-xs cursor-pointer focus:outline-none focus-visible:ring-2 focus-visible:ring-sky-400 ${
                viewMode === "assistant"
                  ? "text-white font-semibold"
                  : `opacity-70 hover:opacity-100 ${
                      isDark ? "text-slate-300" : "text-slate-700"
                    }`
              }`}
              title="Assistant Mode (Voice & 3D Orb)"
            >
              {viewMode === "assistant" && (
                <motion.span
                  layoutId="view-mode-active-pill"
                  transition={
                    prefersReducedMotion
                      ? { duration: 0.1 }
                      : { type: "spring", stiffness: 460, damping: 34 }
                  }
                  className="absolute inset-0 rounded-md shadow-sm -z-10"
                  style={{ backgroundColor: theme.primary }}
                />
              )}
              <Sparkles className="w-3.5 h-3.5"/>
              <span className="hidden sm:inline">Assistant</span>
            </button>

            <button
              id="titlebar-mode-chat-btn"
              type="button"
              role="tab"
              aria-selected={viewMode === "chat"}
              aria-label="Switch to Chat Mode"
              onClick={() => handleSelectMode("chat")}
              className={`relative z-10 px-2.5 py-1 rounded-md flex items-center space-x-1.5 transition-colors duration-200 text-xs cursor-pointer focus:outline-none focus-visible:ring-2 focus-visible:ring-sky-400 ${
                viewMode === "chat"
                  ? "text-white font-semibold"
                  : `opacity-70 hover:opacity-100 ${
                      isDark ? "text-slate-300" : "text-slate-700"
                    }`
              }`}
              title="Chat Mode (Threads, Graphs & Tables)"
            >
              {viewMode === "chat" && (
                <motion.span
                  layoutId="view-mode-active-pill"
                  transition={
                    prefersReducedMotion
                      ? { duration: 0.1 }
                      : { type: "spring", stiffness: 460, damping: 34 }
                  }
                  className="absolute inset-0 rounded-md shadow-sm -z-10"
                  style={{ backgroundColor: theme.primary }}
                />
              )}
              <MessageSquare className="w-3.5 h-3.5"/>
              <span>Chat</span>
            </button>
          </div>

          <button
            id="settings-page-toggle-btn"
            type="button"
            aria-label="Toggle Assistant Settings"
            aria-pressed={showSettings}
            onClick={handleSettingsClick}
            className={`relative px-2.5 py-1 rounded-lg transition-colors duration-200 flex items-center space-x-1.5 text-xs border cursor-pointer focus:outline-none focus-visible:ring-2 focus-visible:ring-sky-400 ${
              showSettings
                ? "text-white shadow-sm font-semibold"
                : isDark
                  ? "bg-white/[0.04] hover:bg-white/[0.09] border-white/[0.08] text-slate-300 hover:text-white"
                  : "bg-black/[0.04] hover:bg-black/[0.08] border-black/[0.08] text-slate-700 hover:text-black"
            }`}
            style={
              showSettings
                ? { backgroundColor: theme.primary, borderColor: theme.primary }
                : undefined
            }
            title="Toggle Assistant Settings"
          >
            <Settings className="w-3.5 h-3.5" style={{ color: showSettings ? "#fff" : theme.accent }} />
            <span className="hidden sm:inline">Settings</span>
          </button>
        </div>
      </header>
    );
  }
);
TitleBar.displayName = "TitleBar";