import React, { useState, useEffect, useMemo, useRef, useCallback } from "react";
import { motion, AnimatePresence } from "motion/react";
import {
  Palette,
  Server,
  CheckCircle2,
  AlertCircle,
  Sparkles,
  Sun,
  Moon,
  ArrowLeft,
  RotateCcw,
  Check,
  Orbit,
  Globe,
  Database,
  RefreshCw,
  Brain,
  Volume2,
  Pencil,
  Trash2,
  Plus,
  X,
  Sidebar,
  Minimize2,
  Maximize2,
  LayoutTemplate,
  Search,
  Eye,
  EyeOff,
  Save,
  ShieldAlert,
} from "lucide-react";
import {
  BackendConfig,
  ColorTheme,
  PluginMode,
  VisualizerMode,
  ThinkingOrbStyle,
} from "../types";
import { KineticHeading, TextAnimationStyle } from "./KineticText";
import { COLOR_THEMES, GREETING_PRESETS } from "../data/presets";
import {
  testBackendConnection,
  fetchRagStatus,
  triggerRagReindex,
  fetchAssistantSettings,
  RagStatusData,
  UserMemoryItem,
  fetchUserMemories,
  addUserMemory,
  updateUserMemory,
  deleteUserMemory,
} from "../services/assistantApi";
import { VoiceSettingsTab, VOICES_CATALOG } from "./VoiceSettingsTab";
import { AMIGO_ORB_PRESETS, WEB_SEARCH_ORB_PRESETS } from "./OrbVisualizer";

interface SettingsPageProps {
  isOpen: boolean;
  onClose: () => void;
  isDark: boolean;
  onToggleTheme: () => void;
  colorTheme: ColorTheme;
  onChangeColorTheme: (theme: ColorTheme) => void;
  visualizerMode: VisualizerMode;
  onChangeVisualizerMode: (mode: VisualizerMode) => void;
  thinkingOrbStyle?: ThinkingOrbStyle;
  onChangeThinkingOrbStyle?: (style: ThinkingOrbStyle) => void;
  webSearchOrbStyle?: ThinkingOrbStyle;
  onChangeWebSearchOrbStyle?: (style: ThinkingOrbStyle) => void;
  textAnimationStyle: TextAnimationStyle;
  onChangeTextAnimationStyle: (style: TextAnimationStyle) => void;
  greetingText: string;
  onChangeGreetingText: (text: string) => void;
  autoCycleGreetings: boolean;
  onToggleAutoCycleGreetings: () => void;
  autoCycleInterval?: number;
  onChangeAutoCycleInterval?: (seconds: number) => void;
  pluginMode: PluginMode;
  onChangePluginMode: (mode: PluginMode) => void;
  soundEnabled: boolean;
  onToggleSound: () => void;
  backendConfig: BackendConfig;
  onSaveBackendConfig: (config: BackendConfig) => void;
  historyCount: number;
  onClearHistory: () => void | Promise<void>;
  onResetAssistant: () => void;
}

type TabType = "appearance" | "voice" | "backend" | "data";

const VALID_VOICE_IDS = new Set(VOICES_CATALOG.map((v) => v.id));
const DEFAULT_VOICE_ID = VOICES_CATALOG[0]?.id ?? "f1";

const resolveValidVoice = (id?: string | null): string =>
  id && VALID_VOICE_IDS.has(id) ? id : DEFAULT_VOICE_ID;

const COLOR_THEME_KEYS = Object.keys(COLOR_THEMES) as ColorTheme[];

const TEXT_STYLES: { id: TextAnimationStyle; label: string; desc: string }[] = [
  { id: "silk_blur", label: "Silk Blur", desc: "Optical blur dissipation" },
  { id: "fluid_glide", label: "Fluid Glide", desc: "Spring upward glide" },
  { id: "ambient_shimmer", label: "Ambient Shimmer", desc: "Light sweep across text" },
  { id: "calm_breathe", label: "Calm Breathe", desc: "Soft floating motion" },
];

const LAYOUT_MODES: { id: PluginMode; label: string; desc: string; icon: React.FC<{ className?: string }> }[] = [
  { id: "fullscreen", label: "Fullscreen", desc: "Immersive canvas", icon: Maximize2 },
  { id: "floating", label: "Floating", desc: "Compact overlay", icon: Minimize2 },
  { id: "docked_right", label: "Dock Right", desc: "Side panel", icon: Sidebar },
  { id: "docked_bottom", label: "Dock Bottom", desc: "Bottom bar", icon: LayoutTemplate },
];

const TABS = [
  { id: "appearance" as const, label: "Appearance", icon: Palette },
  { id: "voice" as const, label: "Voice", icon: Volume2 },
  { id: "backend" as const, label: "AI & Endpoint", icon: Server },
  { id: "data" as const, label: "Knowledge & Data", icon: Database },
];

/** Pure GPU-composited switch (zero layout thrashing) */
const SwitchToggle: React.FC<{
  checked: boolean;
  onChange: () => void;
  primaryColor: string;
  isDark: boolean;
  label: string;
}> = React.memo(({ checked, onChange, primaryColor, isDark, label }) => (
  <button
    type="button"
    role="switch"
    aria-checked={checked}
    aria-label={label}
    onClick={onChange}
    className={`relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors duration-200 focus:outline-none focus-visible:ring-2 focus-visible:ring-offset-1 ${
      !checked ? (isDark ? "bg-white/20" : "bg-slate-300") : ""
    }`}
    style={checked ? { backgroundColor: primaryColor } : undefined}
  >
    <span
      className={`inline-block h-4 w-4 rounded-full bg-white shadow-sm transform transition-transform duration-200 ease-out will-change-transform ${
        checked ? "translate-x-6" : "translate-x-1"
      }`}
    />
  </button>
));

export const SettingsPage: React.FC<SettingsPageProps> = React.memo(
  ({
    isOpen,
    onClose,
    isDark,
    onToggleTheme,
    colorTheme,
    onChangeColorTheme,
    visualizerMode,
    onChangeVisualizerMode,
    thinkingOrbStyle = "orbits",
    onChangeThinkingOrbStyle,
    webSearchOrbStyle = "globe",
    onChangeWebSearchOrbStyle,
    textAnimationStyle,
    onChangeTextAnimationStyle,
    greetingText,
    onChangeGreetingText,
    autoCycleGreetings,
    onToggleAutoCycleGreetings,
    autoCycleInterval = 10,
    onChangeAutoCycleInterval,
    pluginMode,
    onChangePluginMode,
    soundEnabled,
    onToggleSound,
    backendConfig,
    onSaveBackendConfig,
    historyCount,
    onClearHistory,
    onResetAssistant,
  }) => {
    const [activeTab, setActiveTab] = useState<TabType>("appearance");
    const [previewKey, setPreviewKey] = useState(0);
    const theme = useMemo(() => COLOR_THEMES[colorTheme] || COLOR_THEMES.violet, [colorTheme]);

    // Voice state
    const [selectedVoice, setSelectedVoice] = useState<string>(() => {
      try {
        return resolveValidVoice(localStorage.getItem("amigo_selected_voice"));
      } catch {
        return DEFAULT_VOICE_ID;
      }
    });
    const [voiceFilter, setVoiceFilter] = useState<"all" | "female" | "male">("all");
    const [playingVoiceId, setPlayingVoiceId] = useState<string | null>(null);

    // Sync voice setting only when modal opens
    useEffect(() => {
      if (!isOpen) return;
      const ac = new AbortController();
      fetchAssistantSettings(ac.signal)
        .then((data) => {
          const raw = data?.user_profile?.preferences?.voice || data?.ui_settings?.voice;
          if (!raw) return;
          const v = resolveValidVoice(raw);
          setSelectedVoice(v);
          try {
            localStorage.setItem("amigo_selected_voice", v);
          } catch {}
        })
        .catch(() => {});
      return () => ac.abort();
    }, [isOpen]);

    // Backend form state
    const [endpointUrl, setEndpointUrl] = useState(backendConfig.endpointUrl || "/api/assistant/process");
    const [actionWebhookUrl, setActionWebhookUrl] = useState(backendConfig.actionWebhookUrl || "");
    const [apiKey, setApiKey] = useState(backendConfig.apiKey || "");
    const [showApiKey, setShowApiKey] = useState(false);
    const [transcriptionEngine, setTranscriptionEngine] = useState<
      "amigo-speech" | "whisper" | "web-speech" | "custom"
    >(backendConfig.transcriptionEngine || "amigo-speech");
    const [autoSpeech, setAutoSpeech] = useState(backendConfig.autoSpeech !== false);
    const [thinkingEnabled, setThinkingEnabled] = useState(backendConfig.thinkingEnabled === true);
    const [testing, setTesting] = useState(false);
    const [testResult, setTestResult] = useState<{
      success?: boolean;
      latencyMs?: number;
      message?: string;
    } | null>(null);
    const [savedBanner, setSavedBanner] = useState(false);
    const [showUnsavedPrompt, setShowUnsavedPrompt] = useState(false);
    const [confirmingReset, setConfirmingReset] = useState(false);

    const savedTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
    const clearMsgTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
    const resetConfirmTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
    const dismissTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
    const isOpenRef = useRef(isOpen);
    isOpenRef.current = isOpen;

    useEffect(() => {
      return () => {
        if (savedTimerRef.current) clearTimeout(savedTimerRef.current);
        if (clearMsgTimerRef.current) clearTimeout(clearMsgTimerRef.current);
        if (resetConfirmTimerRef.current) clearTimeout(resetConfirmTimerRef.current);
        if (dismissTimerRef.current) clearTimeout(dismissTimerRef.current);
      };
    }, []);

    const isDirty = useMemo(
      () =>
        endpointUrl.trim() !== (backendConfig.endpointUrl || "/api/assistant/process").trim() ||
        actionWebhookUrl.trim() !== (backendConfig.actionWebhookUrl || "").trim() ||
        apiKey.trim() !== (backendConfig.apiKey || "").trim() ||
        transcriptionEngine !== (backendConfig.transcriptionEngine || "amigo-speech") ||
        autoSpeech !== (backendConfig.autoSpeech !== false) ||
        thinkingEnabled !== (backendConfig.thinkingEnabled === true),
      [endpointUrl, actionWebhookUrl, apiKey, transcriptionEngine, autoSpeech, thinkingEnabled, backendConfig]
    );

    const syncFormToConfig = useCallback(() => {
      setEndpointUrl(backendConfig.endpointUrl || "/api/assistant/process");
      setActionWebhookUrl(backendConfig.actionWebhookUrl || "");
      setApiKey(backendConfig.apiKey || "");
      setTranscriptionEngine(backendConfig.transcriptionEngine || "amigo-speech");
      setAutoSpeech(backendConfig.autoSpeech !== false);
      setThinkingEnabled(backendConfig.thinkingEnabled === true);
      setTestResult(null);
      setShowUnsavedPrompt(false);
      setConfirmingReset(false);
    }, [backendConfig]);

    const prevIsOpenRef = useRef(isOpen);
    useEffect(() => {
      if ((isOpen && !prevIsOpenRef.current) || (!isDirty && isOpen)) {
        syncFormToConfig();
      }
      prevIsOpenRef.current = isOpen;
    }, [isOpen, isDirty, syncFormToConfig]);

    // RAG & Memory state
    const [ragStatus, setRagStatus] = useState<RagStatusData | null>(null);
    const [isReindexing, setIsReindexing] = useState(false);
    const [reindexMsg, setReindexMsg] = useState<{ success: boolean; text: string } | null>(null);
    const [indexingProgress, setIndexingProgress] = useState<{
      is_indexing: boolean;
      percent: number;
      current_file: string;
      status_message?: string;
    } | null>(null);
    const inFlightRagRef = useRef(false);
    const isIndexingRef = useRef(false);
    isIndexingRef.current = Boolean(indexingProgress?.is_indexing);

    const [isClearingHistory, setIsClearingHistory] = useState(false);
    const [clearHistoryMsg, setClearHistoryMsg] = useState<{ success: boolean; text: string } | null>(null);

    const [memories, setMemories] = useState<UserMemoryItem[]>([]);
    const [memoriesLoading, setMemoriesLoading] = useState(false);
    const [memorySearch, setMemorySearch] = useState("");
    const [newMemoryText, setNewMemoryText] = useState("");
    const [editingMemoryId, setEditingMemoryId] = useState<string | null>(null);
    const [editingMemoryText, setEditingMemoryText] = useState("");

    const loadRagStatus = useCallback(async () => {
      if (inFlightRagRef.current || !isOpenRef.current) return;
      inFlightRagRef.current = true;
      try {
        const stats = await fetchRagStatus();
        if (!isOpenRef.current) return;
        setRagStatus(stats);
        if (stats.indexer?.is_indexing) {
          setIsReindexing(true);
          setIndexingProgress({
            is_indexing: true,
            percent: stats.indexer.progress_percent ?? 0,
            current_file: stats.indexer.current_file || "",
            status_message: stats.indexer.status_message,
          });
        } else if (!stats.is_indexing && !isIndexingRef.current) {
          setIsReindexing(false);
        }
      } catch {
      } finally {
        inFlightRagRef.current = false;
      }
    }, []);

    // Only attach SSE listener while SettingsPage is open
    useEffect(() => {
      if (!isOpen) return;
      const handleSSE = (e: CustomEvent) => {
        const d = e.detail;
        if (!d) return;

        if (d.type === "history_cleared") {
          if (d.stats && typeof d.stats === "object") {
            setRagStatus((prev) => (prev ? { ...prev, ...d.stats } : d.stats));
          }
          loadRagStatus();
          if (d.scope === "all" || d.scope === "facts") {
            fetchUserMemories()
              .then((res) => {
                if (isOpenRef.current) setMemories(res);
              })
              .catch(() => {});
          }
          return;
        }

        if (d.type !== "rag_indexing_progress") return;
        const isIdx = Boolean(d.is_indexing);
        const computedPct =
          isIdx && typeof d.files_total === "number" && d.files_total > 0 && typeof d.files_processed === "number"
            ? Math.round((d.files_processed / d.files_total) * 1000) / 10
            : d.progress_percent ?? 0;

        setIndexingProgress({
          is_indexing: isIdx,
          percent: computedPct,
          current_file: d.current_file || "",
          status_message: d.status_message,
        });

        if (isIdx) {
          setIsReindexing(true);
          if (dismissTimerRef.current) clearTimeout(dismissTimerRef.current);
        } else {
          setIsReindexing(false);
          loadRagStatus();
          if (dismissTimerRef.current) clearTimeout(dismissTimerRef.current);
          dismissTimerRef.current = setTimeout(() => setIndexingProgress(null), 4000);
        }
      };

      window.addEventListener("amigo_sse", handleSSE as EventListener);
      return () => {
        window.removeEventListener("amigo_sse", handleSSE as EventListener);
      };
    }, [isOpen, loadRagStatus]);

    // Fetch RAG & memories on Data tab open; poll ONLY when indexing and tab is visible
    useEffect(() => {
      if (!isOpen || activeTab !== "data") return;
      let cancelled = false;
      loadRagStatus();
      setMemoriesLoading(true);
      fetchUserMemories()
        .then((list) => {
          if (!cancelled) setMemories(list);
        })
        .catch(() => {})
        .finally(() => {
          if (!cancelled) setMemoriesLoading(false);
        });
      return () => {
        cancelled = true;
      };
    }, [isOpen, activeTab, loadRagStatus]);

    useEffect(() => {
      if (!isOpen || activeTab !== "data" || !isReindexing) return;
      const interval = setInterval(() => {
        if (!document.hidden) loadRagStatus();
      }, 4000);
      return () => clearInterval(interval);
    }, [isOpen, activeTab, isReindexing, loadRagStatus]);

    const handleSave = useCallback(() => {
      onSaveBackendConfig({
        ...backendConfig,
        endpointUrl: endpointUrl.trim() || "/api/assistant/process",
        actionWebhookUrl: actionWebhookUrl.trim() || undefined,
        apiKey: apiKey.trim() || undefined,
        protocol: "rest",
        autoSpeech,
        transcriptionEngine,
        thinkingEnabled,
      });
      setShowUnsavedPrompt(false);
      if (savedTimerRef.current) clearTimeout(savedTimerRef.current);
      setSavedBanner(true);
      savedTimerRef.current = setTimeout(() => setSavedBanner(false), 2000);
    }, [
      onSaveBackendConfig,
      backendConfig,
      endpointUrl,
      actionWebhookUrl,
      apiKey,
      autoSpeech,
      transcriptionEngine,
      thinkingEnabled,
    ]);

    const handleCloseWithCheck = useCallback(() => {
      if (isDirty) {
        setShowUnsavedPrompt(true);
        return;
      }
      onClose();
    }, [isDirty, onClose]);

    const handleCloseRef = useRef(handleCloseWithCheck);
    handleCloseRef.current = handleCloseWithCheck;

    // Stable Escape listener (never re-binds on input changes)
    useEffect(() => {
      if (!isOpen) return;
      const onKey = (e: KeyboardEvent) => {
        if (e.key === "Escape") {
          e.stopPropagation();
          handleCloseRef.current();
        }
      };
      window.addEventListener("keydown", onKey);
      return () => window.removeEventListener("keydown", onKey);
    }, [isOpen]);

    const handleTestBackend = useCallback(async () => {
      setTesting(true);
      setTestResult(null);
      try {
        const res = await testBackendConnection({
          ...backendConfig,
          endpointUrl: endpointUrl.trim(),
          actionWebhookUrl: actionWebhookUrl.trim() || undefined,
          apiKey: apiKey.trim() || undefined,
          protocol: "rest",
          autoSpeech,
          transcriptionEngine,
          thinkingEnabled,
        });
        if (isOpenRef.current) setTestResult(res);
      } catch (e: any) {
        if (isOpenRef.current) setTestResult({ success: false, message: e?.message || "Connection failed" });
      } finally {
        if (isOpenRef.current) setTesting(false);
      }
    }, [backendConfig, endpointUrl, actionWebhookUrl, apiKey, autoSpeech, transcriptionEngine, thinkingEnabled]);

    const handleTriggerReindex = useCallback(async () => {
      setIsReindexing(true);
      setReindexMsg(null);
      try {
        const res = await triggerRagReindex(true);
        if (!isOpenRef.current) return;
        setReindexMsg({ success: true, text: res.message || "Re-indexing started." });
        await loadRagStatus();
      } catch (e: any) {
        if (!isOpenRef.current) return;
        setReindexMsg({ success: false, text: e?.message || "Re-indexing failed." });
        setIsReindexing(false);
      }
    }, [loadRagStatus]);

    const handleClearHistoryClick = useCallback(async () => {
      if (isClearingHistory) return;
      setIsClearingHistory(true);
      setClearHistoryMsg(null);
      try {
        await Promise.resolve(onClearHistory());
        await loadRagStatus();
        if (isOpenRef.current) setClearHistoryMsg({ success: true, text: "Conversation history cleared." });
      } catch (e: any) {
        if (isOpenRef.current) setClearHistoryMsg({ success: false, text: e?.message || "Failed to clear history." });
      } finally {
        if (isOpenRef.current) {
          setIsClearingHistory(false);
          if (clearMsgTimerRef.current) clearTimeout(clearMsgTimerRef.current);
          clearMsgTimerRef.current = setTimeout(() => setClearHistoryMsg(null), 3500);
        }
      }
    }, [isClearingHistory, onClearHistory, loadRagStatus]);

    const handleAddMemory = useCallback(async () => {
      const clean = newMemoryText.trim();
      if (clean.length < 3) return;
      const tempId = `temp-${Date.now()}`;
      const optimisticItem: UserMemoryItem = {
        id: tempId,
        text: clean,
        category: "custom",
        importance: 1.0,
        confidence: 0.95,
        source: "user-stated",
        timestamp: new Date().toISOString(),
        effective_weight: 0.95,
      };
      const prevMemories = memories;
      setNewMemoryText("");
      setMemories((prev) => [optimisticItem, ...prev.filter((m) => m.text.toLowerCase() !== clean.toLowerCase())]);
      try {
        const updated = await addUserMemory({
          text: clean,
          category: "custom",
          source: "user-stated",
          confidence: 0.95,
        });
        if (isOpenRef.current) setMemories(updated);
      } catch {
        if (isOpenRef.current) setMemories(prevMemories);
      }
    }, [newMemoryText, memories]);

    const handleSaveMemoryEdit = useCallback(
      async (id: string) => {
        const clean = editingMemoryText.trim();
        if (clean.length < 3) return;
        const prevMemories = memories;
        setEditingMemoryId(null);
        setMemories((prev) => prev.map((m) => (m.id === id ? { ...m, text: clean, source: "user-stated" } : m)));
        try {
          const updated = await updateUserMemory(id, { text: clean, source: "user-stated" });
          if (updated && isOpenRef.current) {
            setMemories((prev) => prev.map((m) => (m.id === id ? updated : m)));
          }
        } catch {
          if (isOpenRef.current) setMemories(prevMemories);
        }
      },
      [editingMemoryText, memories]
    );

    const handleDeleteMemory = useCallback(
      async (id: string) => {
        const prevMemories = memories;
        setMemories((prev) => prev.filter((m) => m.id !== id));
        try {
          const ok = await deleteUserMemory(id);
          if (!ok && isOpenRef.current) setMemories(prevMemories);
        } catch {
          if (isOpenRef.current) setMemories(prevMemories);
        }
      },
      [memories]
    );

    const handleResetToDefaults = useCallback(() => {
      if (!confirmingReset) {
        setConfirmingReset(true);
        if (resetConfirmTimerRef.current) clearTimeout(resetConfirmTimerRef.current);
        resetConfirmTimerRef.current = setTimeout(() => setConfirmingReset(false), 5000);
        return;
      }
      setConfirmingReset(false);
      onChangeColorTheme("beams");
      onChangeVisualizerMode("orb");
      onChangeThinkingOrbStyle?.("orbits");
      onChangeWebSearchOrbStyle?.("globe");
      onChangeTextAnimationStyle("silk_blur");
      onChangePluginMode("fullscreen");
      setTranscriptionEngine("amigo-speech");
      setAutoSpeech(true);
      setThinkingEnabled(false);
      setEndpointUrl("/api/assistant/process");
      setActionWebhookUrl("");
      setApiKey("");
      onSaveBackendConfig({
        ...backendConfig,
        endpointUrl: "/api/assistant/process",
        actionWebhookUrl: "",
        apiKey: "",
        protocol: "rest",
        autoSpeech: true,
        transcriptionEngine: "amigo-speech",
        thinkingEnabled: false,
      });
      onResetAssistant();
    }, [
      confirmingReset,
      onChangeColorTheme,
      onChangeVisualizerMode,
      onChangeThinkingOrbStyle,
      onChangeWebSearchOrbStyle,
      onChangeTextAnimationStyle,
      onChangePluginMode,
      onSaveBackendConfig,
      backendConfig,
      onResetAssistant,
    ]);

    const filteredMemories = useMemo(() => {
      const q = memorySearch.trim().toLowerCase();
      if (!q) return memories;
      return memories.filter((m) => m.text.toLowerCase().includes(q));
    }, [memories, memorySearch]);

    const pageBg = isDark ? "bg-[#050507] text-slate-100" : "bg-[#f6f7fb] text-slate-900";
    const headerBg = isDark ? "bg-[#0b0b12]/95 border-white/10" : "bg-white/95 border-slate-200/90";
    const cardCls = isDark
      ? "bg-white/[0.03] border-white/10 text-slate-100"
      : "bg-white border-slate-200/90 text-slate-900 shadow-sm";
    const inputCls = isDark
      ? "bg-white/[0.04] border-white/10 text-slate-100 placeholder:text-slate-500 focus:border-white/25"
      : "bg-slate-50 border-slate-200 text-slate-900 placeholder:text-slate-400 focus:border-slate-400";
    const mutedText = isDark ? "text-slate-400" : "text-slate-500";
    const subtleBtn = isDark
      ? "bg-white/[0.05] border-white/10 text-slate-200 hover:bg-white/10"
      : "bg-slate-100 border-slate-200 text-slate-700 hover:bg-slate-200/70";

    return (
      <AnimatePresence>
        {isOpen && (
          <motion.div
            initial={{ opacity: 0, scale: 0.988 }}
            animate={{ opacity: 1, scale: 1 }}
            exit={{ opacity: 0, scale: 0.988 }}
            transition={{ duration: 0.2, ease: [0.16, 1, 0.3, 1] }}
            className={`fixed inset-0 z-[100] h-[var(--visual-viewport-height,100dvh)] flex flex-col overflow-hidden will-change-transform ${pageBg}`}
          >
            {/* Header */}
            <header className={`flex items-center justify-between px-4 sm:px-6 py-3 border-b backdrop-blur-sm ${headerBg}`}>
              <div className="flex items-center gap-3">
                <button
                  type="button"
                  onClick={handleCloseWithCheck}
                  className={`p-2 rounded-xl border transition-colors active:scale-95 ${subtleBtn}`}
                  aria-label="Back"
                >
                  <ArrowLeft className="w-4 h-4" />
                </button>
                <div>
                  <h1 className="text-base font-semibold tracking-tight">Settings</h1>
                  <p className={`text-xs ${mutedText}`}>Appearance, voice, AI endpoint, and memory</p>
                </div>
              </div>

              <div className="flex items-center gap-2">
                <AnimatePresence>
                  {savedBanner && (
                    <motion.span
                      initial={{ opacity: 0, x: 8 }}
                      animate={{ opacity: 1, x: 0 }}
                      exit={{ opacity: 0, x: 8 }}
                      className="inline-flex items-center gap-1 text-xs font-medium text-emerald-500 px-2.5 py-1 rounded-lg bg-emerald-500/10 border border-emerald-500/20"
                    >
                      <CheckCircle2 className="w-3.5 h-3.5" /> Saved
                    </motion.span>
                  )}
                </AnimatePresence>
                {isDirty && !showUnsavedPrompt && (
                  <button
                    type="button"
                    onClick={handleSave}
                    className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-xl text-xs font-semibold text-white shadow-sm transition-transform active:scale-95"
                    style={{ background: theme.gradient, boxShadow: `0 4px 14px ${theme.glow}` }}
                  >
                    <Save className="w-3.5 h-3.5" />
                    Save Changes
                  </button>
                )}
              </div>
            </header>

            {/* Non-blocking Unsaved Changes Banner */}
            <AnimatePresence>
              {showUnsavedPrompt && (
                <motion.div
                  initial={{ opacity: 0, y: -8 }}
                  animate={{ opacity: 1, y: 0 }}
                  exit={{ opacity: 0, y: -8 }}
                  transition={{ duration: 0.16 }}
                  className={`px-4 sm:px-6 py-2.5 border-b flex flex-wrap items-center justify-between gap-2 text-xs ${
                    isDark
                      ? "bg-amber-500/10 border-amber-500/25 text-amber-200"
                      : "bg-amber-50 border-amber-200 text-amber-900"
                  }`}
                >
                  <span className="flex items-center gap-2 font-medium">
                    <ShieldAlert className="w-4 h-4 text-amber-500 shrink-0" />
                    You have unsaved backend configuration changes.
                  </span>
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      onClick={() => setShowUnsavedPrompt(false)}
                      className={`px-2.5 py-1 rounded-lg border text-xs font-medium ${subtleBtn}`}
                    >
                      Stay
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        syncFormToConfig();
                        onClose();
                      }}
                      className="px-2.5 py-1 rounded-lg border border-rose-500/30 bg-rose-500/10 text-rose-400 font-medium hover:bg-rose-500/20 transition-colors"
                    >
                      Discard
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        handleSave();
                        onClose();
                      }}
                      className="px-3 py-1 rounded-lg text-white font-semibold"
                      style={{ backgroundColor: theme.primary }}
                    >
                      Save & Close
                    </button>
                  </div>
                </motion.div>
              )}
            </AnimatePresence>

            {/* Tab Bar */}
            <nav className={`flex items-center gap-1.5 px-4 sm:px-6 py-2.5 border-b overflow-x-auto ${headerBg}`}>
              {TABS.map((tab) => {
                const Icon = tab.icon;
                const active = activeTab === tab.id;
                return (
                  <button
                    key={tab.id}
                    type="button"
                    onClick={() => setActiveTab(tab.id)}
                    className={`relative inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-xl text-xs font-medium whitespace-nowrap transition-colors ${
                      active
                        ? "text-white"
                        : isDark
                          ? "text-slate-300 hover:text-white"
                          : "text-slate-600 hover:text-slate-900"
                    }`}
                  >
                    {active && (
                      <motion.span
                        layoutId="settingsTabPill"
                        transition={{ type: "spring", stiffness: 420, damping: 32 }}
                        className="absolute inset-0 rounded-xl shadow-sm"
                        style={{ background: theme.gradient, boxShadow: `0 2px 10px ${theme.glow}` }}
                      />
                    )}
                    <Icon className="w-3.5 h-3.5 relative z-10" />
                    <span className="relative z-10">{tab.label}</span>
                    {tab.id === "backend" && isDirty && (
                      <span className="relative z-10 w-1.5 h-1.5 rounded-full bg-amber-300" />
                    )}
                  </button>
                );
              })}
            </nav>

            {/* Main Content */}
            <main className="flex-1 overflow-y-auto px-4 sm:px-6 py-6 custom-scrollbar">
              <AnimatePresence mode="wait">
                <motion.div
                  key={activeTab}
                  initial={{ opacity: 0, y: 8 }}
                  animate={{ opacity: 1, y: 0 }}
                  exit={{ opacity: 0, y: -4 }}
                  transition={{ duration: 0.16, ease: [0.16, 1, 0.3, 1] }}
                  className="max-w-3xl mx-auto space-y-5 pb-14"
                >
                  {activeTab === "appearance" && (
                    <>
                      {/* Theme & Sound */}
                      <section className={`p-4 rounded-2xl border space-y-4 ${cardCls}`}>
                        <div className="flex items-center justify-between gap-3">
                          <div>
                            <h2 className="text-sm font-semibold">Theme Mode</h2>
                            <p className={`text-xs ${mutedText}`}>Switch between light and dark surfaces</p>
                          </div>
                          <button
                            type="button"
                            onClick={onToggleTheme}
                            className={`inline-flex items-center gap-2 px-3.5 py-1.5 rounded-xl border text-xs font-medium transition-transform active:scale-95 ${subtleBtn}`}
                          >
                            {isDark ? <Moon className="w-3.5 h-3.5 text-indigo-400" /> : <Sun className="w-3.5 h-3.5 text-amber-500" />}
                            <span>{isDark ? "Dark Mode" : "Light Mode"}</span>
                          </button>
                        </div>

                        <div className="flex items-center justify-between pt-3 border-t border-inherit">
                          <div>
                            <h2 className="text-sm font-semibold">UI Sound Effects</h2>
                            <p className={`text-xs ${mutedText}`}>Subtle clicks and confirmation cues</p>
                          </div>
                          <SwitchToggle
                            checked={soundEnabled}
                            onChange={onToggleSound}
                            primaryColor={theme.primary}
                            isDark={isDark}
                            label="Toggle UI sound effects"
                          />
                        </div>
                      </section>

                      {/* Color Accent */}
                      <section className={`p-4 rounded-2xl border space-y-3 ${cardCls}`}>
                        <div className="flex items-center justify-between">
                          <h2 className="text-sm font-semibold">Accent Theme</h2>
                          <span className={`text-[11px] font-medium ${mutedText}`}>{theme.name}</span>
                        </div>
                        <div className="grid grid-cols-2 sm:grid-cols-4 gap-2.5">
                          {COLOR_THEME_KEYS.map((key) => {
                            const t = COLOR_THEMES[key];
                            const active = colorTheme === key;
                            return (
                              <button
                                key={key}
                                type="button"
                                onClick={() => onChangeColorTheme(key)}
                                className={`flex items-center justify-between gap-2 p-2.5 rounded-xl border text-xs font-medium transition-transform duration-150 hover:scale-[1.015] active:scale-[0.97] ${
                                  active ? "" : subtleBtn
                                }`}
                                style={
                                  active
                                    ? {
                                        borderColor: t.primary,
                                        backgroundColor: `${t.primary}14`,
                                        boxShadow: `0 0 0 1px ${t.primary}66, 0 4px 12px ${t.glow}`,
                                      }
                                    : undefined
                                }
                              >
                                <span className="flex items-center gap-2 min-w-0">
                                  <span
                                    className="w-4 h-4 rounded-full shrink-0 ring-2 ring-white/20"
                                    style={{ background: t.gradient }}
                                  />
                                  <span className="truncate">{t.name}</span>
                                </span>
                                {active && <Check className="w-3.5 h-3.5 shrink-0" style={{ color: t.primary }} />}
                              </button>
                            );
                          })}
                        </div>
                      </section>

                      {/* Visualizer & Orbs */}
                      <section className={`p-4 rounded-2xl border space-y-4 ${cardCls}`}>
                        <div className="flex items-center justify-between gap-3">
                          <div>
                            <h2 className="text-sm font-semibold">Visualizer Style</h2>
                            <p className={`text-xs ${mutedText}`}>Choose 3D Orb or fluid audio Ribbon</p>
                          </div>
                          <div
                            className={`inline-flex p-1 rounded-xl border ${
                              isDark ? "bg-black/30 border-white/10" : "bg-slate-100 border-slate-200"
                            }`}
                          >
                            {(["orb", "ribbon"] as VisualizerMode[]).map((m) => (
                              <button
                                key={m}
                                type="button"
                                onClick={() => onChangeVisualizerMode(m)}
                                className={`px-3.5 py-1 rounded-lg text-xs font-medium capitalize transition-colors ${
                                  visualizerMode === m
                                    ? "text-white shadow-sm"
                                    : isDark
                                      ? "text-slate-400 hover:text-white"
                                      : "text-slate-600 hover:text-slate-900"
                                }`}
                                style={visualizerMode === m ? { backgroundColor: theme.primary } : undefined}
                              >
                                {m}
                              </button>
                            ))}
                          </div>
                        </div>

                        {onChangeThinkingOrbStyle && (
                          <div className="space-y-2.5 pt-3 border-t border-inherit">
                            <div className="flex items-center gap-1.5 text-xs font-semibold">
                              <Orbit className="w-3.5 h-3.5" style={{ color: theme.primary }} />
                              <span>Thinking Orb</span>
                            </div>
                            <div className="grid grid-cols-1 sm:grid-cols-2 md:grid-cols-3 gap-2">
                              {AMIGO_ORB_PRESETS.map((p) => {
                                const active = thinkingOrbStyle === p.id;
                                return (
                                  <button
                                    key={p.id}
                                    type="button"
                                    onClick={() => onChangeThinkingOrbStyle(p.id)}
                                    className={`p-2.5 rounded-xl border text-left transition-transform duration-150 hover:scale-[1.015] active:scale-[0.97] ${
                                      active ? "text-white border-transparent shadow-sm" : subtleBtn
                                    }`}
                                    style={
                                      active
                                        ? { background: theme.gradient, boxShadow: `0 4px 12px ${theme.glow}` }
                                        : undefined
                                    }
                                  >
                                    <div className="flex items-center justify-between gap-1">
                                      <span className="text-xs font-semibold truncate">{p.name}</span>
                                      {active && <Check className="w-3.5 h-3.5 shrink-0" />}
                                    </div>
                                    <div className={`text-[11px] truncate mt-0.5 ${active ? "text-white/80" : mutedText}`}>
                                      {p.desc}
                                    </div>
                                  </button>
                                );
                              })}
                            </div>
                          </div>
                        )}

                        {onChangeWebSearchOrbStyle && (
                          <div className="space-y-2.5 pt-3 border-t border-inherit">
                            <div className="flex items-center gap-1.5 text-xs font-semibold">
                              <Globe className="w-3.5 h-3.5" style={{ color: theme.primary }} />
                              <span>Web Search Orb</span>
                            </div>
                            <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                              {WEB_SEARCH_ORB_PRESETS.map((p) => {
                                const active = webSearchOrbStyle === p.id;
                                return (
                                  <button
                                    key={p.id}
                                    type="button"
                                    onClick={() => onChangeWebSearchOrbStyle(p.id)}
                                    className={`p-2.5 rounded-xl border text-left transition-transform duration-150 hover:scale-[1.015] active:scale-[0.97] ${
                                      active ? "text-white border-transparent shadow-sm" : subtleBtn
                                    }`}
                                    style={
                                      active
                                        ? { background: theme.gradient, boxShadow: `0 4px 12px ${theme.glow}` }
                                        : undefined
                                    }
                                  >
                                    <div className="flex items-center justify-between gap-1">
                                      <span className="text-xs font-semibold truncate">{p.name}</span>
                                      {active && <Check className="w-3.5 h-3.5 shrink-0" />}
                                    </div>
                                    <div className={`text-[11px] truncate mt-0.5 ${active ? "text-white/80" : mutedText}`}>
                                      {p.desc}
                                    </div>
                                  </button>
                                );
                              })}
                            </div>
                          </div>
                        )}
                      </section>

                      {/* Typography & Greeting */}
                      <section className={`p-4 rounded-2xl border space-y-4 ${cardCls}`}>
                        <div className="flex items-center justify-between">
                          <div className="flex items-center gap-1.5">
                            <Sparkles className="w-4 h-4" style={{ color: theme.primary }} />
                            <h2 className="text-sm font-semibold">Response Animation & Greeting</h2>
                          </div>
                          <button
                            type="button"
                            onClick={() => setPreviewKey((k) => k + 1)}
                            className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg border text-[11px] font-medium active:scale-95 transition-transform ${subtleBtn}`}
                          >
                            <RefreshCw className="w-3 h-3" /> Replay
                          </button>
                        </div>

                        <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
                          {TEXT_STYLES.map((s) => {
                            const active = textAnimationStyle === s.id;
                            return (
                              <button
                                key={s.id}
                                type="button"
                                onClick={() => {
                                  onChangeTextAnimationStyle(s.id);
                                  setPreviewKey((k) => k + 1);
                                }}
                                className={`p-2.5 rounded-xl border text-left transition-transform duration-150 hover:scale-[1.015] active:scale-[0.97] ${
                                  active ? "text-white border-transparent shadow-sm" : subtleBtn
                                }`}
                                style={active ? { background: theme.gradient } : undefined}
                              >
                                <div className="text-xs font-semibold">{s.label}</div>
                                <div className={`text-[10.5px] mt-0.5 ${active ? "text-white/80" : mutedText}`}>
                                  {s.desc}
                                </div>
                              </button>
                            );
                          })}
                        </div>

                        <div
                          className={`p-4 rounded-xl border min-h-[80px] flex items-center justify-center ${
                            isDark ? "bg-black/35 border-white/10" : "bg-slate-50 border-slate-200"
                          }`}
                        >
                          <KineticHeading
                            turnId={`preview-${previewKey}-${textAnimationStyle}`}
                            text={greetingText || "How can I help today?"}
                            isDark={isDark}
                            colorTheme={colorTheme}
                            animationStyle={textAnimationStyle}
                            isHero
                          />
                        </div>

                        <div className="space-y-2">
                          <label className={`block text-xs font-medium ${mutedText}`}>Custom Greeting</label>
                          <input
                            type="text"
                            value={greetingText}
                            onChange={(e) => onChangeGreetingText(e.target.value)}
                            className={`w-full px-3 py-2 rounded-xl border text-xs focus:outline-none transition-colors ${inputCls}`}
                            placeholder="How can I help today?"
                          />
                          <div className="flex flex-wrap gap-1.5">
                            {GREETING_PRESETS.slice(0, 4).map((g) => (
                              <button
                                key={g.text}
                                type="button"
                                onClick={() => {
                                  onChangeGreetingText(g.text);
                                  setPreviewKey((k) => k + 1);
                                }}
                                className={`px-2.5 py-1 rounded-lg border text-[11px] transition-colors ${subtleBtn}`}
                              >
                                {g.text}
                              </button>
                            ))}
                          </div>
                        </div>

                        <div className="space-y-3 pt-3 border-t border-inherit">
                          <div className="flex items-center justify-between gap-3">
                            <div>
                              <div className="text-xs font-medium">Auto-cycle Greetings</div>
                              <div className={`text-[11px] ${mutedText}`}>Rotate idle prompts automatically</div>
                            </div>
                            <SwitchToggle
                              checked={autoCycleGreetings}
                              onChange={onToggleAutoCycleGreetings}
                              primaryColor={theme.primary}
                              isDark={isDark}
                              label="Toggle auto-cycle greetings"
                            />
                          </div>

                          {autoCycleGreetings && onChangeAutoCycleInterval && (
                            <div className="flex items-center gap-3">
                              <span className={`text-[11px] shrink-0 ${mutedText}`}>Interval</span>
                              <input
                                type="range"
                                min={4}
                                max={60}
                                value={Math.min(60, Math.max(4, autoCycleInterval))}
                                onChange={(e) => onChangeAutoCycleInterval(Number(e.target.value))}
                                className="flex-1 accent-current cursor-pointer"
                                style={{ color: theme.primary }}
                              />
                              <span className="text-xs font-mono font-semibold w-10 text-right">
                                {autoCycleInterval}s
                              </span>
                            </div>
                          )}
                        </div>
                      </section>

                      {/* Window Layout */}
                      <section className={`p-4 rounded-2xl border space-y-3 ${cardCls}`}>
                        <h2 className="text-sm font-semibold">Window Layout</h2>
                        <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
                          {LAYOUT_MODES.map((m) => {
                            const Icon = m.icon;
                            const active = pluginMode === m.id;
                            return (
                              <button
                                key={m.id}
                                type="button"
                                onClick={() => onChangePluginMode(m.id)}
                                className={`flex flex-col items-center justify-center gap-1 px-3 py-3 rounded-xl border text-xs font-medium transition-transform duration-150 hover:scale-[1.015] active:scale-[0.97] ${
                                  active ? "text-white border-transparent shadow-sm" : subtleBtn
                                }`}
                                style={
                                  active
                                    ? { background: theme.gradient, boxShadow: `0 4px 12px ${theme.glow}` }
                                    : undefined
                                }
                              >
                                <Icon className="w-4 h-4" />
                                <span className="font-semibold">{m.label}</span>
                                <span className={`text-[10px] ${active ? "text-white/80" : mutedText}`}>
                                  {m.desc}
                                </span>
                              </button>
                            );
                          })}
                        </div>
                      </section>
                    </>
                  )}

                  {activeTab === "voice" && (
                    <VoiceSettingsTab
                      isDark={isDark}
                      theme={theme}
                      selectedVoice={selectedVoice}
                      setSelectedVoice={setSelectedVoice}
                      playingVoiceId={playingVoiceId}
                      setPlayingVoiceId={setPlayingVoiceId}
                      voiceFilter={voiceFilter}
                      setVoiceFilter={setVoiceFilter}
                    />
                  )}

                  {activeTab === "backend" && (
                    <section className={`p-4 sm:p-5 rounded-2xl border space-y-4 ${cardCls}`}>
                      <div>
                        <label className={`block text-xs font-semibold mb-1.5 ${mutedText}`}>Assistant Endpoint</label>
                        <input
                          type="text"
                          value={endpointUrl}
                          onChange={(e) => {
                            setEndpointUrl(e.target.value);
                            if (testResult) setTestResult(null);
                          }}
                          className={`w-full px-3 py-2.5 rounded-xl border text-xs font-mono focus:outline-none transition-colors ${inputCls}`}
                          placeholder="/api/assistant/process"
                        />
                      </div>

                      <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                        <div>
                          <label className={`block text-xs font-semibold mb-1.5 ${mutedText}`}>
                            Action Webhook (optional)
                          </label>
                          <input
                            type="text"
                            value={actionWebhookUrl}
                            onChange={(e) => setActionWebhookUrl(e.target.value)}
                            className={`w-full px-3 py-2.5 rounded-xl border text-xs font-mono focus:outline-none transition-colors ${inputCls}`}
                            placeholder="https://..."
                          />
                        </div>
                        <div>
                          <label className={`block text-xs font-semibold mb-1.5 ${mutedText}`}>
                            API Key (optional)
                          </label>
                          <div className="relative">
                            <input
                              type={showApiKey ? "text" : "password"}
                              value={apiKey}
                              onChange={(e) => setApiKey(e.target.value)}
                              className={`w-full pl-3 pr-9 py-2.5 rounded-xl border text-xs font-mono focus:outline-none transition-colors ${inputCls}`}
                              placeholder="Bearer token"
                            />
                            <button
                              type="button"
                              onClick={() => setShowApiKey((v) => !v)}
                              aria-label={showApiKey ? "Hide API key" : "Show API key"}
                              className="absolute right-2.5 top-1/2 -translate-y-1/2 p-1 opacity-50 hover:opacity-100 transition-opacity"
                            >
                              {showApiKey ? <EyeOff className="w-3.5 h-3.5" /> : <Eye className="w-3.5 h-3.5" />}
                            </button>
                          </div>
                        </div>
                      </div>

                      <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                        <div>
                          <label
                            htmlFor="settings-transcription-engine"
                            className={`block text-xs font-semibold mb-1.5 ${mutedText}`}
                          >
                            Voice Transcription (STT)
                          </label>
                          <select
                            id="settings-transcription-engine"
                            value={transcriptionEngine}
                            onChange={(e) =>
                              setTranscriptionEngine(e.target.value as "amigo-speech" | "whisper" | "web-speech" | "custom")
                            }
                            className={`w-full px-3 py-2.5 rounded-xl border text-xs font-medium focus:outline-none transition-colors ${
                              isDark ? "bg-[#181829] border-white/10 text-white" : "bg-slate-50 border-slate-200 text-slate-900"
                            }`}
                          >
                            <option value="amigo-speech">Amigo Local Audio STT</option>
                            <option value="web-speech">Browser Web Speech API</option>
                          </select>
                        </div>
                        <div className="flex items-center justify-between px-3.5 py-2.5 rounded-xl border border-inherit self-end">
                          <span className="text-xs font-medium">Auto-speak Responses</span>
                          <SwitchToggle
                            checked={autoSpeech}
                            onChange={() => setAutoSpeech((v) => !v)}
                            primaryColor={theme.primary}
                            isDark={isDark}
                            label="Toggle auto-speak"
                          />
                        </div>
                      </div>

                      <div className="flex items-center justify-between pt-3 border-t border-inherit">
                        <div className="flex items-center gap-2.5">
                          <Brain className="w-4 h-4 shrink-0" style={{ color: theme.primary }} />
                          <div>
                            <div className="text-xs font-semibold">Deep Reasoning Mode</div>
                            <div className={`text-[11px] ${mutedText}`}>
                              {thinkingEnabled ? "Step-by-step reasoning before answering" : "Direct, fast responses"}
                            </div>
                          </div>
                        </div>
                        <SwitchToggle
                          checked={thinkingEnabled}
                          onChange={() => setThinkingEnabled((v) => !v)}
                          primaryColor={theme.primary}
                          isDark={isDark}
                          label="Toggle deep reasoning"
                        />
                      </div>

                      <div className="flex flex-wrap items-center gap-2.5 pt-2">
                        <button
                          type="button"
                          onClick={handleTestBackend}
                          disabled={testing}
                          className={`px-3.5 py-2 rounded-xl border text-xs font-medium transition-transform active:scale-95 ${subtleBtn}`}
                        >
                          {testing ? "Testing..." : "Test Connection"}
                        </button>
                        <button
                          type="button"
                          onClick={handleSave}
                          className="px-4 py-2 rounded-xl text-xs font-semibold text-white shadow-sm transition-transform active:scale-95"
                          style={{ background: theme.gradient, boxShadow: `0 4px 12px ${theme.glow}` }}
                        >
                          Save Configuration
                        </button>
                        {testResult && (
                          <span
                            className={`inline-flex items-center gap-1.5 text-xs font-medium px-2.5 py-1 rounded-lg border ${
                              testResult.success
                                ? "bg-emerald-500/10 border-emerald-500/25 text-emerald-500"
                                : "bg-rose-500/10 border-rose-500/25 text-rose-500"
                            }`}
                          >
                            {testResult.success ? (
                              <CheckCircle2 className="w-3.5 h-3.5" />
                            ) : (
                              <AlertCircle className="w-3.5 h-3.5" />
                            )}
                            {testResult.message}
                            {testResult.latencyMs !== undefined ? ` (${testResult.latencyMs}ms)` : ""}
                          </span>
                        )}
                      </div>
                    </section>
                  )}

                  {activeTab === "data" && (
                    <>
                      {/* Knowledge Base */}
                      <section className={`p-4 rounded-2xl border space-y-3 ${cardCls}`}>
                        <div className="flex items-center justify-between gap-3">
                          <div>
                            <div className="flex items-center gap-2">
                              <h2 className="text-sm font-semibold">Local Knowledge Base (RAG)</h2>
                              <span
                                className={`w-2 h-2 rounded-full ${
                                  isReindexing ? "bg-amber-400 animate-pulse" : ragStatus ? "bg-emerald-400" : "bg-slate-400"
                                }`}
                              />
                            </div>
                            <p className={`text-xs mt-0.5 ${mutedText}`}>
                              {ragStatus
                                ? `${ragStatus.documents ?? 0} documents · ${ragStatus.conversations ?? 0} conversations · ${ragStatus.total ?? 0} total indexed`
                                : "Loading index status..."}
                            </p>
                          </div>
                          <div className="flex items-center gap-1.5">
                            <button
                              type="button"
                              onClick={loadRagStatus}
                              title="Refresh status"
                              className={`p-1.5 rounded-xl border transition-colors active:scale-95 ${subtleBtn}`}
                            >
                              <RefreshCw className="w-3.5 h-3.5" />
                            </button>
                            <button
                              type="button"
                              onClick={handleTriggerReindex}
                              disabled={isReindexing}
                              className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl border text-xs font-medium transition-transform active:scale-95 disabled:opacity-50 ${subtleBtn}`}
                            >
                              <RefreshCw className={`w-3.5 h-3.5 ${isReindexing ? "animate-spin" : ""}`} />
                              <span>{isReindexing ? "Indexing..." : "Re-index"}</span>
                            </button>
                          </div>
                        </div>

                        {indexingProgress && (
                          <div className="space-y-1.5">
                            <div className="flex justify-between text-[11px]">
                              <span className="truncate opacity-80">
                                {indexingProgress.status_message || indexingProgress.current_file}
                              </span>
                              <span className="font-mono font-semibold">{Math.round(indexingProgress.percent)}%</span>
                            </div>
                            <div className={`h-1.5 rounded-full overflow-hidden ${isDark ? "bg-white/10" : "bg-slate-200"}`}>
                              <div
                                className="h-full w-full origin-left transition-transform duration-300 ease-out will-change-transform"
                                style={{
                                  backgroundColor: theme.primary,
                                  transform: `scaleX(${Math.min(1, Math.max(0, indexingProgress.percent / 100))})`,
                                }}
                              />
                            </div>
                          </div>
                        )}

                        {reindexMsg && (
                          <p className={`text-xs ${reindexMsg.success ? "text-emerald-500" : "text-rose-500"}`}>
                            {reindexMsg.text}
                          </p>
                        )}
                      </section>

                      {/* User Memories */}
                      <section className={`p-4 rounded-2xl border space-y-3 ${cardCls}`}>
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <div className="flex items-center gap-2">
                            <h2 className="text-sm font-semibold">Saved Memories</h2>
                            <span className={`text-[11px] font-mono px-2 py-0.5 rounded-full ${subtleBtn}`}>
                              {memories.length}
                            </span>
                          </div>
                          {memories.length > 3 && (
                            <div className="relative w-full sm:w-48">
                              <Search className="absolute left-2.5 top-1/2 -translate-y-1/2 w-3.5 h-3.5 opacity-45 pointer-events-none" />
                              <input
                                type="text"
                                value={memorySearch}
                                onChange={(e) => setMemorySearch(e.target.value)}
                                placeholder="Filter memories..."
                                className={`w-full pl-8 pr-2.5 py-1.5 rounded-xl border text-xs focus:outline-none ${inputCls}`}
                              />
                            </div>
                          )}
                        </div>

                        <div className="flex gap-2">
                          <input
                            type="text"
                            value={newMemoryText}
                            onChange={(e) => setNewMemoryText(e.target.value)}
                            onKeyDown={(e) => {
                              if (e.key === "Enter") handleAddMemory();
                            }}
                            placeholder="Add a fact for Amigo to remember..."
                            className={`flex-1 px-3 py-2 rounded-xl border text-xs focus:outline-none transition-colors ${inputCls}`}
                          />
                          <button
                            type="button"
                            onClick={handleAddMemory}
                            disabled={newMemoryText.trim().length < 3}
                            className="inline-flex items-center gap-1 px-3.5 py-2 rounded-xl text-xs font-semibold text-white transition-transform active:scale-95 disabled:opacity-40"
                            style={{ backgroundColor: theme.primary }}
                          >
                            <Plus className="w-3.5 h-3.5" /> Add
                          </button>
                        </div>

                        {memoriesLoading ? (
                          <p className={`text-xs ${mutedText}`}>Loading memories...</p>
                        ) : filteredMemories.length === 0 ? (
                          <p className={`text-xs ${mutedText}`}>
                            {memorySearch.trim() ? "No matching memories found." : "No saved memories yet."}
                          </p>
                        ) : (
                          <div className="space-y-2 max-h-64 overflow-y-auto custom-scrollbar pr-0.5">
                            {filteredMemories.map((mem) => (
                              <div
                                key={mem.id}
                                className={`flex items-center justify-between gap-2 p-2.5 rounded-xl border text-xs transition-colors ${
                                  isDark
                                    ? "border-white/10 bg-white/[0.02] hover:bg-white/[0.04]"
                                    : "border-slate-200 bg-slate-50 hover:bg-slate-100/70"
                                }`}
                              >
                                {editingMemoryId === mem.id ? (
                                  <div className="flex-1 flex items-center gap-1.5">
                                    <input
                                      type="text"
                                      value={editingMemoryText}
                                      onChange={(e) => setEditingMemoryText(e.target.value)}
                                      onKeyDown={(e) => {
                                        if (e.key === "Enter") handleSaveMemoryEdit(mem.id);
                                        if (e.key === "Escape") setEditingMemoryId(null);
                                      }}
                                      className={`flex-1 px-2.5 py-1 rounded-lg border text-xs focus:outline-none ${inputCls}`}
                                      autoFocus
                                    />
                                    <button
                                      type="button"
                                      onClick={() => handleSaveMemoryEdit(mem.id)}
                                      aria-label="Save memory edit"
                                      className="p-1 text-emerald-500 hover:bg-emerald-500/10 rounded"
                                    >
                                      <Check className="w-3.5 h-3.5" />
                                    </button>
                                    <button
                                      type="button"
                                      onClick={() => setEditingMemoryId(null)}
                                      aria-label="Cancel memory edit"
                                      className="p-1 opacity-60 hover:opacity-100 rounded"
                                    >
                                      <X className="w-3.5 h-3.5" />
                                    </button>
                                  </div>
                                ) : (
                                  <>
                                    <span className="flex-1 break-words leading-relaxed">{mem.text}</span>
                                    <div className="flex items-center gap-1 shrink-0">
                                      <button
                                        type="button"
                                        onClick={() => {
                                          setEditingMemoryId(mem.id);
                                          setEditingMemoryText(mem.text);
                                        }}
                                        className="p-1.5 opacity-60 hover:opacity-100 rounded-lg transition-opacity"
                                        aria-label="Edit memory"
                                      >
                                        <Pencil className="w-3.5 h-3.5" />
                                      </button>
                                      <button
                                        type="button"
                                        onClick={() => handleDeleteMemory(mem.id)}
                                        className="p-1.5 text-rose-500 opacity-70 hover:opacity-100 rounded-lg transition-opacity"
                                        aria-label="Delete memory"
                                      >
                                        <Trash2 className="w-3.5 h-3.5" />
                                      </button>
                                    </div>
                                  </>
                                )}
                              </div>
                            ))}
                          </div>
                        )}
                      </section>

                      {/* History & Reset */}
                      <section className={`p-4 rounded-2xl border space-y-2.5 ${cardCls}`}>
                        <div className="flex flex-wrap items-center justify-between gap-3">
                          <div>
                            <h2 className="text-sm font-semibold">History & Reset</h2>
                            <p className={`text-xs ${mutedText}`}>
                              {historyCount} items in session · {ragStatus?.conversations ?? 0} indexed in RAG
                            </p>
                          </div>
                          <div className="flex items-center gap-2">
                            <button
                              type="button"
                              onClick={handleClearHistoryClick}
                              disabled={isClearingHistory}
                              className={`px-3 py-1.5 rounded-xl border text-xs font-medium transition-transform active:scale-95 disabled:opacity-50 ${subtleBtn}`}
                            >
                              {isClearingHistory ? "Clearing..." : "Clear History"}
                            </button>
                            {confirmingReset && (
                              <button
                                type="button"
                                onClick={() => setConfirmingReset(false)}
                                className={`px-2.5 py-1.5 rounded-xl border text-xs font-medium ${subtleBtn}`}
                              >
                                Cancel
                              </button>
                            )}
                            <button
                              type="button"
                              onClick={handleResetToDefaults}
                              className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl border text-xs font-medium transition-colors active:scale-95 ${
                                confirmingReset
                                  ? "border-rose-500 bg-rose-500 text-white"
                                  : "border-rose-500/30 bg-rose-500/10 text-rose-500 hover:bg-rose-500/20"
                              }`}
                            >
                              <RotateCcw className="w-3.5 h-3.5" />
                              <span>{confirmingReset ? "Confirm Reset?" : "Reset All"}</span>
                            </button>
                          </div>
                        </div>
                        {clearHistoryMsg && (
                          <p className={`text-xs ${clearHistoryMsg.success ? "text-emerald-500" : "text-rose-500"}`}>
                            {clearHistoryMsg.text}
                          </p>
                        )}
                      </section>
                    </>
                  )}
                </motion.div>
              </AnimatePresence>
            </main>

            {/* Floating Unsaved Changes Action Pill */}
            <AnimatePresence>
              {isDirty && !showUnsavedPrompt && (
                <motion.div
                  initial={{ opacity: 0, y: 18 }}
                  animate={{ opacity: 1, y: 0 }}
                  exit={{ opacity: 0, y: 18 }}
                  transition={{ duration: 0.18 }}
                  className="fixed bottom-4 left-1/2 -translate-x-1/2 z-30"
                >
                  <div
                    className={`flex items-center gap-3 px-4 py-2 rounded-2xl border shadow-xl ${
                      isDark
                        ? "bg-[#141422]/95 border-white/15 text-slate-100"
                        : "bg-white/95 border-slate-200 text-slate-900"
                    }`}
                  >
                    <span className="text-xs font-medium">Unsaved changes</span>
                    <button
                      type="button"
                      onClick={syncFormToConfig}
                      className={`px-2.5 py-1 rounded-lg text-xs font-medium border ${subtleBtn}`}
                    >
                      Discard
                    </button>
                    <button
                      type="button"
                      onClick={handleSave}
                      className="px-3 py-1 rounded-lg text-xs font-semibold text-white"
                      style={{ background: theme.gradient }}
                    >
                      Save
                    </button>
                  </div>
                </motion.div>
              )}
            </AnimatePresence>
          </motion.div>
        )}
      </AnimatePresence>
    );
  }
);