import React, { useState, useEffect, useMemo, useRef } from "react";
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
import { VoiceSettingsTab } from "./VoiceSettingsTab";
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

const LEGACY_VOICES = new Set(["af_heart", "am_adam", "nicole", "nova", "en-default", "default"]);

const TEXT_STYLES: { id: TextAnimationStyle; label: string; desc: string }[] = [
  { id: "silk_blur", label: "Silk Blur", desc: "Optical blur dissipation" },
  { id: "fluid_glide", label: "Fluid Glide", desc: "Spring upward glide" },
  { id: "ambient_shimmer", label: "Ambient Shimmer", desc: "Light sweep across text" },
  { id: "calm_breathe", label: "Calm Breathe", desc: "Soft floating motion" },
];

const LAYOUT_MODES: { id: PluginMode; label: string; icon: React.FC<{ className?: string }> }[] = [
  { id: "fullscreen", label: "Fullscreen", icon: Maximize2 },
  { id: "floating", label: "Floating", icon: Minimize2 },
  { id: "docked_right", label: "Dock Right", icon: Sidebar },
  { id: "docked_bottom", label: "Dock Bottom", icon: LayoutTemplate },
];

const SwitchToggle: React.FC<{
  checked: boolean;
  onChange: () => void;
  primaryColor: string;
  isDark: boolean;
  label: string;
}> = ({ checked, onChange, primaryColor, isDark, label }) => (
  <button
    type="button"
    role="switch"
    aria-checked={checked}
    aria-label={label}
    onClick={onChange}
    className={`relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors duration-200 focus:outline-none ${
      !checked ? (isDark ? "bg-white/20" : "bg-slate-300") : ""
    }`}
    style={checked ? { backgroundColor: primaryColor } : undefined}
  >
    <motion.span
      layout
      transition={{ type: "spring", stiffness: 500, damping: 32 }}
      className={`inline-block h-4 w-4 rounded-full bg-white shadow-sm ${
        checked ? "translate-x-6" : "translate-x-1"
      }`}
    />
  </button>
);

export const SettingsPage: React.FC<SettingsPageProps> = ({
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
      const v = localStorage.getItem("amigo_selected_voice");
      return v && !LEGACY_VOICES.has(v) ? v : "alba";
    } catch {
      return "alba";
    }
  });
  const [voiceFilter, setVoiceFilter] = useState<"all" | "female" | "male">("all");
  const [playingVoiceId, setPlayingVoiceId] = useState<string | null>(null);

  useEffect(() => {
    const ac = new AbortController();
    fetchAssistantSettings(ac.signal)
      .then((data) => {
        let v = data?.user_profile?.preferences?.voice || data?.ui_settings?.voice;
        if (v && LEGACY_VOICES.has(v)) v = "alba";
        if (v) {
          setSelectedVoice(v);
          try {
            localStorage.setItem("amigo_selected_voice", v);
          } catch {}
        }
      })
      .catch(() => {});
    return () => ac.abort();
  }, []);

  // Backend form state
  const [endpointUrl, setEndpointUrl] = useState(backendConfig.endpointUrl || "/api/assistant/process");
  const [actionWebhookUrl, setActionWebhookUrl] = useState(backendConfig.actionWebhookUrl || "");
  const [apiKey, setApiKey] = useState(backendConfig.apiKey || "");
  const [transcriptionEngine, setTranscriptionEngine] = useState<"amigo-speech" | "whisper" | "web-speech" | "custom">(
    backendConfig.transcriptionEngine || "amigo-speech"
  );
  const [autoSpeech, setAutoSpeech] = useState(backendConfig.autoSpeech !== false);
  const [thinkingEnabled, setThinkingEnabled] = useState(backendConfig.thinkingEnabled === true);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<{ success?: boolean; latencyMs?: number; message?: string } | null>(null);
  const [savedBanner, setSavedBanner] = useState(false);
  const savedTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const clearMsgTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => () => {
    if (savedTimerRef.current) clearTimeout(savedTimerRef.current);
    if (clearMsgTimerRef.current) clearTimeout(clearMsgTimerRef.current);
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

  const prevIsOpenRef = useRef(isOpen);
  useEffect(() => {
    if ((isOpen && !prevIsOpenRef.current) || !isDirty) {
      setEndpointUrl(backendConfig.endpointUrl || "/api/assistant/process");
      setActionWebhookUrl(backendConfig.actionWebhookUrl || "");
      setApiKey(backendConfig.apiKey || "");
      setTranscriptionEngine(backendConfig.transcriptionEngine || "amigo-speech");
      setAutoSpeech(backendConfig.autoSpeech !== false);
      setThinkingEnabled(backendConfig.thinkingEnabled === true);
    }
    prevIsOpenRef.current = isOpen;
  }, [isOpen, backendConfig, isDirty]);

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
  const dismissTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const [isClearingHistory, setIsClearingHistory] = useState(false);
  const [clearHistoryMsg, setClearHistoryMsg] = useState<{ success: boolean; text: string } | null>(null);

  const [memories, setMemories] = useState<UserMemoryItem[]>([]);
  const [memoriesLoading, setMemoriesLoading] = useState(false);
  const [newMemoryText, setNewMemoryText] = useState("");
  const [editingMemoryId, setEditingMemoryId] = useState<string | null>(null);
  const [editingMemoryText, setEditingMemoryText] = useState("");

  const loadRagStatus = async () => {
    if (inFlightRagRef.current) return;
    inFlightRagRef.current = true;
    try {
      const stats = await fetchRagStatus();
      setRagStatus(stats);
      if (stats.indexer?.is_indexing) {
        setIsReindexing(true);
        setIndexingProgress({
          is_indexing: true,
          percent: stats.indexer.progress_percent ?? 0,
          current_file: stats.indexer.current_file || "",
          status_message: stats.indexer.status_message,
        });
      } else if (!stats.is_indexing && !indexingProgress?.is_indexing) {
        setIsReindexing(false);
      }
    } catch {
    } finally {
      inFlightRagRef.current = false;
    }
  };

  useEffect(() => {
    const handleSSE = (e: CustomEvent) => {
      const d = e.detail;
      if (!d) return;

      if (d.type === "history_cleared") {
        if (d.stats && typeof d.stats === "object") {
          setRagStatus((prev) => (prev ? { ...prev, ...d.stats } : d.stats));
        }
        loadRagStatus();
        if (d.scope === "all" || d.scope === "facts") {
          fetchUserMemories().then(setMemories).catch(() => {});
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
        dismissTimerRef.current = setTimeout(() => setIndexingProgress(null), 5000);
      }
    };
    window.addEventListener("amigo_sse", handleSSE as EventListener);
    return () => {
      window.removeEventListener("amigo_sse", handleSSE as EventListener);
      if (dismissTimerRef.current) clearTimeout(dismissTimerRef.current);
    };
  }, []);

  useEffect(() => {
    if (!isOpen || activeTab !== "data") return;
    loadRagStatus();
    setMemoriesLoading(true);
    fetchUserMemories()
      .then(setMemories)
      .finally(() => setMemoriesLoading(false));
    const interval = setInterval(loadRagStatus, 5000);
    return () => clearInterval(interval);
  }, [isOpen, activeTab]);

  const handleSave = () => {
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
    if (savedTimerRef.current) clearTimeout(savedTimerRef.current);
    setSavedBanner(true);
    savedTimerRef.current = setTimeout(() => setSavedBanner(false), 2000);
  };

  const handleCloseWithCheck = () => {
    if (isDirty && window.confirm("You have unsaved changes. Save before closing?")) {
      handleSave();
    }
    onClose();
  };

  useEffect(() => {
    if (!isOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.stopPropagation();
        handleCloseWithCheck();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [isOpen, isDirty, endpointUrl, actionWebhookUrl, apiKey, transcriptionEngine, autoSpeech, thinkingEnabled]);

  const handleTestBackend = async () => {
    setTesting(true);
    setTestResult(null);
    const res = await testBackendConnection({
      ...backendConfig,
      endpointUrl,
      actionWebhookUrl,
      apiKey,
      protocol: "rest",
      autoSpeech,
      transcriptionEngine,
      thinkingEnabled,
    });
    setTestResult(res);
    setTesting(false);
  };

  const handleTriggerReindex = async () => {
    setIsReindexing(true);
    setReindexMsg(null);
    try {
      const res = await triggerRagReindex(true);
      setReindexMsg({ success: true, text: res.message || "Re-indexing started." });
      await loadRagStatus();
    } catch (e: any) {
      setReindexMsg({ success: false, text: e?.message || "Re-indexing failed." });
      setIsReindexing(false);
    }
  };

  const handleClearHistoryClick = async () => {
    if (isClearingHistory) return;
    setIsClearingHistory(true);
    setClearHistoryMsg(null);
    try {
      await Promise.resolve(onClearHistory());
      await loadRagStatus();
      setClearHistoryMsg({ success: true, text: "Conversation history cleared." });
    } catch (e: any) {
      setClearHistoryMsg({ success: false, text: e?.message || "Failed to clear history." });
    } finally {
      setIsClearingHistory(false);
      if (clearMsgTimerRef.current) clearTimeout(clearMsgTimerRef.current);
      clearMsgTimerRef.current = setTimeout(() => setClearHistoryMsg(null), 3500);
    }
  };

  const handleAddMemory = async () => {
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
      const updated = await addUserMemory({ text: clean, category: "custom", source: "user-stated", confidence: 0.95 });
      setMemories(updated);
    } catch {
      setMemories(prevMemories);
    }
  };

  const handleSaveMemoryEdit = async (id: string) => {
    const clean = editingMemoryText.trim();
    if (clean.length < 3) return;
    const prevMemories = memories;
    setEditingMemoryId(null);
    setMemories((prev) => prev.map((m) => (m.id === id ? { ...m, text: clean, source: "user-stated" } : m)));
    try {
      const updated = await updateUserMemory(id, { text: clean, source: "user-stated" });
      if (updated) {
        setMemories((prev) => prev.map((m) => (m.id === id ? updated : m)));
      }
    } catch {
      setMemories(prevMemories);
    }
  };

  const handleDeleteMemory = async (id: string) => {
    const prevMemories = memories;
    setMemories((prev) => prev.filter((m) => m.id !== id));
    try {
      const ok = await deleteUserMemory(id);
      if (!ok) setMemories(prevMemories);
    } catch {
      setMemories(prevMemories);
    }
  };

  const handleResetToDefaults = () => {
    if (!window.confirm("Reset all assistant settings to defaults?")) return;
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
  };

  const pageBg = isDark ? "bg-[#050507] text-slate-100" : "bg-[#f8f9fc] text-slate-900";
  const headerBg = isDark ? "bg-[#0a0a0f]/90 border-white/10" : "bg-white/90 border-slate-200";
  const cardCls = isDark
    ? "bg-white/[0.03] border-white/10 text-slate-100"
    : "bg-white border-slate-200 text-slate-900 shadow-sm";
  const inputCls = isDark
    ? "bg-white/[0.04] border-white/10 text-slate-100 placeholder:text-slate-500"
    : "bg-slate-50 border-slate-200 text-slate-900 placeholder:text-slate-400";
  const mutedText = isDark ? "text-slate-400" : "text-slate-500";
  const subtleBtn = isDark
    ? "bg-white/[0.05] border-white/10 text-slate-200 hover:bg-white/10"
    : "bg-slate-100 border-slate-200 text-slate-700 hover:bg-slate-200/70";

  const tabs = [
    { id: "appearance" as const, label: "Appearance", icon: Palette },
    { id: "voice" as const, label: "Voice", icon: Volume2 },
    { id: "backend" as const, label: "AI & Endpoint", icon: Server },
    { id: "data" as const, label: "Knowledge & Data", icon: Database },
  ];

  return (
    <AnimatePresence>
      {isOpen && (
        <motion.div
          initial={{ opacity: 0, scale: 0.985 }}
          animate={{ opacity: 1, scale: 1 }}
          exit={{ opacity: 0, scale: 0.985 }}
          transition={{ duration: 0.22, ease: [0.16, 1, 0.3, 1] }}
          className={`fixed inset-0 z-[100] h-[var(--visual-viewport-height,100dvh)] flex flex-col overflow-hidden ${pageBg}`}
        >
          {/* Header */}
          <header className={`flex items-center justify-between px-4 sm:px-6 py-3 border-b backdrop-blur-xl ${headerBg}`}>
            <div className="flex items-center gap-3">
              <motion.button
                type="button"
                whileHover={{ scale: 1.04 }}
                whileTap={{ scale: 0.96 }}
                onClick={handleCloseWithCheck}
                className={`p-2 rounded-xl border transition-colors ${subtleBtn}`}
                aria-label="Back"
              >
                <ArrowLeft className="w-4 h-4" />
              </motion.button>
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
                    className="inline-flex items-center gap-1 text-xs font-medium text-emerald-500"
                  >
                    <CheckCircle2 className="w-3.5 h-3.5" /> Saved
                  </motion.span>
                )}
              </AnimatePresence>
              {isDirty && (
                <motion.button
                  type="button"
                  whileHover={{ scale: 1.02 }}
                  whileTap={{ scale: 0.97 }}
                  onClick={handleSave}
                  className="px-3.5 py-1.5 rounded-xl text-xs font-semibold text-white shadow-sm"
                  style={{ backgroundColor: theme.primary }}
                >
                  Save Changes
                </motion.button>
              )}
            </div>
          </header>

          {/* Animated Tab Bar */}
          <nav className={`flex items-center gap-1.5 px-4 sm:px-6 py-2.5 border-b overflow-x-auto ${headerBg}`}>
            {tabs.map((tab) => {
              const Icon = tab.icon;
              const active = activeTab === tab.id;
              return (
                <button
                  key={tab.id}
                  type="button"
                  onClick={() => setActiveTab(tab.id)}
                  className={`relative inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-xl text-xs font-medium whitespace-nowrap transition-colors ${
                    active ? "text-white" : isDark ? "text-slate-300 hover:text-white" : "text-slate-600 hover:text-slate-900"
                  }`}
                >
                  {active && (
                    <motion.span
                      layoutId="settingsTabPill"
                      transition={{ type: "spring", stiffness: 380, damping: 30 }}
                      className="absolute inset-0 rounded-xl shadow-sm"
                      style={{ backgroundColor: theme.primary }}
                    />
                  )}
                  <Icon className="w-3.5 h-3.5 relative z-10" />
                  <span className="relative z-10">{tab.label}</span>
                </button>
              );
            })}
          </nav>

          {/* Animated Tab Content */}
          <main className="flex-1 overflow-y-auto px-4 sm:px-6 py-6">
            <AnimatePresence mode="wait">
              <motion.div
                key={activeTab}
                initial={{ opacity: 0, y: 10 }}
                animate={{ opacity: 1, y: 0 }}
                exit={{ opacity: 0, y: -6 }}
                transition={{ duration: 0.2, ease: [0.16, 1, 0.3, 1] }}
                className="max-w-3xl mx-auto space-y-5"
              >
                {activeTab === "appearance" && (
                  <>
                    {/* Mode & Sound */}
                    <section className={`p-4 rounded-2xl border space-y-4 ${cardCls}`}>
                      <div className="flex items-center justify-between">
                        <div>
                          <h2 className="text-sm font-semibold">Theme Mode</h2>
                          <p className={`text-xs ${mutedText}`}>Switch between light and dark surfaces</p>
                        </div>
                        <motion.button
                          type="button"
                          whileHover={{ scale: 1.03 }}
                          whileTap={{ scale: 0.96 }}
                          onClick={onToggleTheme}
                          className={`inline-flex items-center gap-2 px-3.5 py-1.5 rounded-xl border text-xs font-medium ${subtleBtn}`}
                        >
                          {isDark ? <Moon className="w-3.5 h-3.5" /> : <Sun className="w-3.5 h-3.5" />}
                          <span>{isDark ? "Dark Mode" : "Light Mode"}</span>
                        </motion.button>
                      </div>

                      <div className="flex items-center justify-between pt-3 border-t border-inherit">
                        <div>
                          <h2 className="text-sm font-semibold">UI Sound Effects</h2>
                          <p className={`text-xs ${mutedText}`}>Subtle clicks and audio cues</p>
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
                      <h2 className="text-sm font-semibold">Accent Theme</h2>
                      <div className="grid grid-cols-2 sm:grid-cols-4 gap-2.5">
                        {(Object.keys(COLOR_THEMES) as ColorTheme[]).map((key) => {
                          const t = COLOR_THEMES[key];
                          const active = colorTheme === key;
                          return (
                            <motion.button
                              key={key}
                              type="button"
                              whileHover={{ scale: 1.02 }}
                              whileTap={{ scale: 0.97 }}
                              onClick={() => onChangeColorTheme(key)}
                              className={`flex items-center gap-2.5 p-2.5 rounded-xl border text-xs font-medium transition-all ${
                                active ? "shadow-sm" : subtleBtn
                              }`}
                              style={
                                active
                                  ? {
                                      borderColor: t.primary,
                                      boxShadow: `0 0 0 1px ${t.primary}, 0 4px 14px ${t.glow}`,
                                    }
                                  : undefined
                              }
                            >
                              <span className="w-4 h-4 rounded-full shrink-0 shadow-inner" style={{ background: t.gradient }} />
                              <span className="truncate">{t.name}</span>
                            </motion.button>
                          );
                        })}
                      </div>
                    </section>

                    {/* Visualizer & Orbs */}
                    <section className={`p-4 rounded-2xl border space-y-4 ${cardCls}`}>
                      <div className="flex items-center justify-between">
                        <div>
                          <h2 className="text-sm font-semibold">Visualizer Style</h2>
                          <p className={`text-xs ${mutedText}`}>Choose 3D Orb or audio Ribbon</p>
                        </div>
                        <div className="flex gap-1.5">
                          {(["orb", "ribbon"] as VisualizerMode[]).map((m) => (
                            <motion.button
                              key={m}
                              type="button"
                              whileTap={{ scale: 0.96 }}
                              onClick={() => onChangeVisualizerMode(m)}
                              className={`px-3.5 py-1.5 rounded-xl border text-xs font-medium capitalize transition-colors ${
                                visualizerMode === m ? "text-white border-transparent shadow-sm" : subtleBtn
                              }`}
                              style={visualizerMode === m ? { backgroundColor: theme.primary } : undefined}
                            >
                              {m}
                            </motion.button>
                          ))}
                        </div>
                      </div>

                      {onChangeThinkingOrbStyle && (
                        <div className="space-y-2 pt-2 border-t border-inherit">
                          <div className="flex items-center gap-1.5 text-xs font-semibold">
                            <Orbit className="w-3.5 h-3.5" style={{ color: theme.primary }} />
                            <span>Thinking Orb</span>
                          </div>
                          <div className="grid grid-cols-1 sm:grid-cols-2 md:grid-cols-3 gap-2">
                            {AMIGO_ORB_PRESETS.map((p) => {
                              const active = thinkingOrbStyle === p.id;
                              return (
                                <motion.button
                                  key={p.id}
                                  type="button"
                                  whileHover={{ scale: 1.02 }}
                                  whileTap={{ scale: 0.97 }}
                                  onClick={() => onChangeThinkingOrbStyle(p.id)}
                                  className={`p-2.5 rounded-xl border text-left transition-all ${
                                    active ? "text-white border-transparent shadow-sm" : subtleBtn
                                  }`}
                                  style={active ? { backgroundColor: theme.primary } : undefined}
                                >
                                  <div className="text-xs font-semibold truncate">{p.name}</div>
                                  <div className={`text-[11px] truncate mt-0.5 ${active ? "text-white/80" : mutedText}`}>
                                    {p.desc}
                                  </div>
                                </motion.button>
                              );
                            })}
                          </div>
                        </div>
                      )}

                      {onChangeWebSearchOrbStyle && (
                        <div className="space-y-2 pt-2 border-t border-inherit">
                          <div className="flex items-center gap-1.5 text-xs font-semibold">
                            <Globe className="w-3.5 h-3.5" style={{ color: theme.primary }} />
                            <span>Web Search Orb</span>
                          </div>
                          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                            {WEB_SEARCH_ORB_PRESETS.map((p) => {
                              const active = webSearchOrbStyle === p.id;
                              return (
                                <motion.button
                                  key={p.id}
                                  type="button"
                                  whileHover={{ scale: 1.02 }}
                                  whileTap={{ scale: 0.97 }}
                                  onClick={() => onChangeWebSearchOrbStyle(p.id)}
                                  className={`p-2.5 rounded-xl border text-left transition-all ${
                                    active ? "text-white border-transparent shadow-sm" : subtleBtn
                                  }`}
                                  style={active ? { backgroundColor: theme.primary } : undefined}
                                >
                                  <div className="text-xs font-semibold truncate">{p.name}</div>
                                  <div className={`text-[11px] truncate mt-0.5 ${active ? "text-white/80" : mutedText}`}>
                                    {p.desc}
                                  </div>
                                </motion.button>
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
                          className={`inline-flex items-center gap-1 px-2.5 py-1 rounded-lg border text-[11px] font-medium ${subtleBtn}`}
                        >
                          <RefreshCw className="w-3 h-3" /> Replay
                        </button>
                      </div>

                      <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
                        {TEXT_STYLES.map((s) => {
                          const active = textAnimationStyle === s.id;
                          return (
                            <motion.button
                              key={s.id}
                              type="button"
                              whileHover={{ scale: 1.02 }}
                              whileTap={{ scale: 0.97 }}
                              onClick={() => {
                                onChangeTextAnimationStyle(s.id);
                                setPreviewKey((k) => k + 1);
                              }}
                              className={`p-2.5 rounded-xl border text-left transition-all ${
                                active ? "text-white border-transparent shadow-sm" : subtleBtn
                              }`}
                              style={active ? { backgroundColor: theme.primary } : undefined}
                            >
                              <div className="text-xs font-semibold">{s.label}</div>
                              <div className={`text-[10.5px] mt-0.5 ${active ? "text-white/80" : mutedText}`}>
                                {s.desc}
                              </div>
                            </motion.button>
                          );
                        })}
                      </div>

                      <div className={`p-4 rounded-xl border min-h-[76px] flex items-center justify-center ${isDark ? "bg-black/30 border-white/10" : "bg-slate-50 border-slate-200"}`}>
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
                          className={`w-full px-3 py-2 rounded-xl border text-xs focus:outline-none ${inputCls}`}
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

                      <div className="flex items-center justify-between gap-3 pt-3 border-t border-inherit">
                        <div>
                          <div className="text-xs font-medium">Auto-cycle Greetings</div>
                          <div className={`text-[11px] ${mutedText}`}>Rotate idle prompts automatically</div>
                        </div>
                        <div className="flex items-center gap-2.5">
                          {autoCycleGreetings && onChangeAutoCycleInterval && (
                            <input
                              type="number"
                              min={4}
                              max={120}
                              value={autoCycleInterval}
                              onChange={(e) => onChangeAutoCycleInterval(Math.max(4, Number(e.target.value) || 10))}
                              className={`w-16 px-2 py-1 rounded-lg border text-xs text-center ${inputCls}`}
                            />
                          )}
                          <SwitchToggle
                            checked={autoCycleGreetings}
                            onChange={onToggleAutoCycleGreetings}
                            primaryColor={theme.primary}
                            isDark={isDark}
                            label="Toggle auto-cycle greetings"
                          />
                        </div>
                      </div>
                    </section>

                    {/* Layout */}
                    <section className={`p-4 rounded-2xl border space-y-3 ${cardCls}`}>
                      <h2 className="text-sm font-semibold">Window Layout</h2>
                      <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
                        {LAYOUT_MODES.map((m) => {
                          const Icon = m.icon;
                          const active = pluginMode === m.id;
                          return (
                            <motion.button
                              key={m.id}
                              type="button"
                              whileHover={{ scale: 1.02 }}
                              whileTap={{ scale: 0.97 }}
                              onClick={() => onChangePluginMode(m.id)}
                              className={`flex items-center justify-center gap-1.5 px-3 py-2.5 rounded-xl border text-xs font-medium transition-all ${
                                active ? "text-white border-transparent shadow-sm" : subtleBtn
                              }`}
                              style={active ? { backgroundColor: theme.primary } : undefined}
                            >
                              <Icon className="w-3.5 h-3.5" />
                              <span>{m.label}</span>
                            </motion.button>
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
                  <section className={`p-4 rounded-2xl border space-y-4 ${cardCls}`}>
                    <div>
                      <label className={`block text-xs font-semibold mb-1 ${mutedText}`}>Assistant Endpoint</label>
                      <input
                        type="text"
                        value={endpointUrl}
                        onChange={(e) => {
                          setEndpointUrl(e.target.value);
                          if (testResult) setTestResult(null);
                        }}
                        className={`w-full px-3 py-2 rounded-xl border text-xs font-mono focus:outline-none ${inputCls}`}
                        placeholder="/api/assistant/process"
                      />
                    </div>

                    <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                      <div>
                        <label className={`block text-xs font-semibold mb-1 ${mutedText}`}>Action Webhook (optional)</label>
                        <input
                          type="text"
                          value={actionWebhookUrl}
                          onChange={(e) => setActionWebhookUrl(e.target.value)}
                          className={`w-full px-3 py-2 rounded-xl border text-xs font-mono focus:outline-none ${inputCls}`}
                          placeholder="https://..."
                        />
                      </div>
                      <div>
                        <label className={`block text-xs font-semibold mb-1 ${mutedText}`}>API Key (optional)</label>
                        <input
                          type="password"
                          value={apiKey}
                          onChange={(e) => setApiKey(e.target.value)}
                          className={`w-full px-3 py-2 rounded-xl border text-xs font-mono focus:outline-none ${inputCls}`}
                          placeholder="Bearer token"
                        />
                      </div>
                    </div>

                    <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                      <div>
                        <label htmlFor="settings-transcription-engine" className={`block text-xs font-semibold mb-1 ${mutedText}`}>
                          Voice Transcription (STT)
                        </label>
                        <select
                          id="settings-transcription-engine"
                          value={transcriptionEngine}
                          onChange={(e) => setTranscriptionEngine(e.target.value as any)}
                          className={`w-full px-3 py-2 rounded-xl border text-xs font-medium focus:outline-none ${inputCls}`}
                        >
                          <option value="amigo-speech">Amigo Local Audio STT</option>
                          <option value="web-speech">Browser Web Speech API</option>
                        </select>
                      </div>
                      <div className="flex items-center justify-between px-3 py-2 rounded-xl border border-inherit">
                        <span className="text-xs font-medium">Auto-speak Responses</span>
                        <SwitchToggle
                          checked={autoSpeech}
                          onChange={() => setAutoSpeech(!autoSpeech)}
                          primaryColor={theme.primary}
                          isDark={isDark}
                          label="Toggle auto-speak"
                        />
                      </div>
                    </div>

                    <div className="flex items-center justify-between pt-3 border-t border-inherit">
                      <div className="flex items-center gap-2.5">
                        <Brain className="w-4 h-4" style={{ color: theme.primary }} />
                        <div>
                          <div className="text-xs font-semibold">Deep Reasoning Mode</div>
                          <div className={`text-[11px] ${mutedText}`}>
                            {thinkingEnabled ? "Step-by-step reasoning before answering" : "Direct, fast responses"}
                          </div>
                        </div>
                      </div>
                      <SwitchToggle
                        checked={thinkingEnabled}
                        onChange={() => setThinkingEnabled(!thinkingEnabled)}
                        primaryColor={theme.primary}
                        isDark={isDark}
                        label="Toggle deep reasoning"
                      />
                    </div>

                    <div className="flex flex-wrap items-center gap-2 pt-2">
                      <motion.button
                        type="button"
                        whileTap={{ scale: 0.97 }}
                        onClick={handleTestBackend}
                        disabled={testing}
                        className={`px-3.5 py-2 rounded-xl border text-xs font-medium ${subtleBtn}`}
                      >
                        {testing ? "Testing..." : "Test Connection"}
                      </motion.button>
                      <motion.button
                        type="button"
                        whileTap={{ scale: 0.97 }}
                        onClick={handleSave}
                        className="px-4 py-2 rounded-xl text-xs font-semibold text-white shadow-sm"
                        style={{ backgroundColor: theme.primary }}
                      >
                        Save Configuration
                      </motion.button>
                      {testResult && (
                        <motion.span
                          initial={{ opacity: 0, x: 6 }}
                          animate={{ opacity: 1, x: 0 }}
                          className={`inline-flex items-center gap-1 text-xs font-medium ${
                            testResult.success ? "text-emerald-500" : "text-rose-500"
                          }`}
                        >
                          {testResult.success ? <CheckCircle2 className="w-3.5 h-3.5" /> : <AlertCircle className="w-3.5 h-3.5" />}
                          {testResult.message}
                          {testResult.latencyMs !== undefined ? ` (${testResult.latencyMs}ms)` : ""}
                        </motion.span>
                      )}
                    </div>
                  </section>
                )}

                {activeTab === "data" && (
                  <>
                    {/* Knowledge Base */}
                    <section className={`p-4 rounded-2xl border space-y-3 ${cardCls}`}>
                      <div className="flex items-center justify-between">
                        <div>
                          <h2 className="text-sm font-semibold">Local Knowledge Base (RAG)</h2>
                          <p className={`text-xs ${mutedText}`}>
                            {ragStatus
                              ? `${ragStatus.documents ?? 0} documents · ${ragStatus.conversations ?? 0} conversations · ${ragStatus.total ?? 0} total indexed`
                              : "Loading index status..."}
                          </p>
                        </div>
                        <motion.button
                          type="button"
                          whileTap={{ scale: 0.96 }}
                          onClick={handleTriggerReindex}
                          disabled={isReindexing}
                          className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl border text-xs font-medium ${subtleBtn}`}
                        >
                          <RefreshCw className={`w-3.5 h-3.5 ${isReindexing ? "animate-spin" : ""}`} />
                          <span>{isReindexing ? "Indexing..." : "Re-index"}</span>
                        </motion.button>
                      </div>

                      {indexingProgress && (
                        <div className="space-y-1">
                          <div className="flex justify-between text-[11px]">
                            <span className="truncate">{indexingProgress.status_message || indexingProgress.current_file}</span>
                            <span>{Math.round(indexingProgress.percent)}%</span>
                          </div>
                          <div className={`h-1.5 rounded-full overflow-hidden ${isDark ? "bg-white/10" : "bg-slate-200"}`}>
                            <motion.div
                              className="h-full"
                              animate={{ width: `${Math.min(100, indexingProgress.percent)}%` }}
                              transition={{ duration: 0.25 }}
                              style={{ backgroundColor: theme.primary }}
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
                      <h2 className="text-sm font-semibold">Saved Memories</h2>
                      <div className="flex gap-2">
                        <input
                          type="text"
                          value={newMemoryText}
                          onChange={(e) => setNewMemoryText(e.target.value)}
                          onKeyDown={(e) => {
                            if (e.key === "Enter") handleAddMemory();
                          }}
                          placeholder="Add a fact for Amigo to remember..."
                          className={`flex-1 px-3 py-2 rounded-xl border text-xs focus:outline-none ${inputCls}`}
                        />
                        <motion.button
                          type="button"
                          whileTap={{ scale: 0.96 }}
                          onClick={handleAddMemory}
                          disabled={newMemoryText.trim().length < 3}
                          className="inline-flex items-center gap-1 px-3 py-2 rounded-xl text-xs font-semibold text-white disabled:opacity-40"
                          style={{ backgroundColor: theme.primary }}
                        >
                          <Plus className="w-3.5 h-3.5" /> Add
                        </motion.button>
                      </div>

                      {memoriesLoading ? (
                        <p className={`text-xs ${mutedText}`}>Loading memories...</p>
                      ) : memories.length === 0 ? (
                        <p className={`text-xs ${mutedText}`}>No saved memories yet.</p>
                      ) : (
                        <div className="space-y-2 max-h-64 overflow-y-auto">
                          <AnimatePresence initial={false}>
                            {memories.map((mem) => (
                              <motion.div
                                key={mem.id}
                                initial={{ opacity: 0, y: 6 }}
                                animate={{ opacity: 1, y: 0 }}
                                exit={{ opacity: 0, x: -12 }}
                                transition={{ duration: 0.18 }}
                                className={`flex items-center justify-between gap-2 p-2.5 rounded-xl border text-xs ${
                                  isDark ? "border-white/10 bg-white/[0.02]" : "border-slate-200 bg-slate-50"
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
                                      }}
                                      className={`flex-1 px-2 py-1 rounded-lg border text-xs ${inputCls}`}
                                      autoFocus
                                    />
                                    <button
                                      type="button"
                                      onClick={() => handleSaveMemoryEdit(mem.id)}
                                      className="p-1 text-emerald-500"
                                    >
                                      <Check className="w-3.5 h-3.5" />
                                    </button>
                                    <button
                                      type="button"
                                      onClick={() => setEditingMemoryId(null)}
                                      className="p-1 opacity-60"
                                    >
                                      <X className="w-3.5 h-3.5" />
                                    </button>
                                  </div>
                                ) : (
                                  <>
                                    <span className="flex-1 break-words">{mem.text}</span>
                                    <div className="flex items-center gap-1 shrink-0">
                                      <button
                                        type="button"
                                        onClick={() => {
                                          setEditingMemoryId(mem.id);
                                          setEditingMemoryText(mem.text);
                                        }}
                                        className="p-1 opacity-60 hover:opacity-100"
                                        aria-label="Edit memory"
                                      >
                                        <Pencil className="w-3.5 h-3.5" />
                                      </button>
                                      <button
                                        type="button"
                                        onClick={() => handleDeleteMemory(mem.id)}
                                        className="p-1 text-rose-500 opacity-70 hover:opacity-100"
                                        aria-label="Delete memory"
                                      >
                                        <Trash2 className="w-3.5 h-3.5" />
                                      </button>
                                    </div>
                                  </>
                                )}
                              </motion.div>
                            ))}
                          </AnimatePresence>
                        </div>
                      )}
                    </section>

                    {/* History & Reset */}
                    <section className={`p-4 rounded-2xl border space-y-2 ${cardCls}`}>
                      <div className="flex flex-wrap items-center justify-between gap-3">
                        <div>
                          <h2 className="text-sm font-semibold">History & Reset</h2>
                          <p className={`text-xs ${mutedText}`}>
                            {historyCount} items in current session history · {ragStatus?.conversations ?? 0} indexed in RAG
                          </p>
                        </div>
                        <div className="flex items-center gap-2">
                          <motion.button
                            type="button"
                            whileTap={{ scale: 0.96 }}
                            onClick={handleClearHistoryClick}
                            disabled={isClearingHistory}
                            className={`px-3 py-1.5 rounded-xl border text-xs font-medium disabled:opacity-50 ${subtleBtn}`}
                          >
                            {isClearingHistory ? "Clearing..." : "Clear History"}
                          </motion.button>
                          <motion.button
                            type="button"
                            whileTap={{ scale: 0.96 }}
                            onClick={handleResetToDefaults}
                            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl border border-rose-500/30 bg-rose-500/10 text-rose-500 text-xs font-medium hover:bg-rose-500/20"
                          >
                            <RotateCcw className="w-3.5 h-3.5" />
                            <span>Reset All</span>
                          </motion.button>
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
        </motion.div>
      )}
    </AnimatePresence>
  );
};