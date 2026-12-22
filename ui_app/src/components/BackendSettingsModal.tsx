import React, { useState, useEffect, useRef, useMemo, useCallback } from "react";
import { motion, AnimatePresence } from "motion/react";
import { fluidSpring, scaleFade, getTransition } from "../utils/motionConfig";
import {
  Server,
  X,
  CheckCircle2,
  AlertCircle,
  Activity,
  Key,
  Globe,
  Radio,
  Code2,
  RotateCcw,
  Brain,
  Eye,
  EyeOff,
  Copy,
  Check,
  ChevronDown,
  Zap,
} from "lucide-react";
import { BackendConfig, ColorTheme } from "../types";
import { COLOR_THEMES } from "../data/presets";
import { testBackendConnection } from "../services/assistantApi";
import { sfx } from "../utils/audio";

interface BackendSettingsModalProps {
  isOpen: boolean;
  onClose: () => void;
  config: BackendConfig;
  onSaveConfig: (config: BackendConfig) => void;
  isDark: boolean;
  colorTheme?: ColorTheme;
}

const EXAMPLE_RESPONSE_SCHEMA = `{
  "speechReply": "I found 3 emails and scheduled your meeting.",
  "displayTitle": "Schedule meeting with team",
  "intent": "schedule_meeting",
  "actionCards": [
    {
      "id": "act-1",
      "type": "calendar",
      "title": "Team Sync at 3:00 PM",
      "subtitle": "Room 4B • 4 attendees",
      "selected": true
    }
  ],
  "executionSummary": {
    "status": "completed",
    "headline": "Meeting Scheduled",
    "details": "Invitation sent to engineering team."
  }
}`;

const InlineSwitch: React.FC<{
  checked: boolean;
  onToggle: () => void;
  accentColor: string;
  isDark: boolean;
  label: string;
  description: string;
  icon?: React.ReactNode;
}> = React.memo(({ checked, onToggle, accentColor, isDark, label, description, icon }) => (
  <button
    type="button"
    role="switch"
    aria-checked={checked}
    onClick={onToggle}
    className={`w-full p-3 rounded-xl border text-left flex items-center justify-between gap-3 transition-colors duration-150 ${
      checked
        ? isDark
          ? "bg-white/[0.06] border-white/20"
          : "bg-slate-50 border-slate-300"
        : isDark
          ? "bg-white/[0.02] border-white/10 hover:bg-white/[0.04]"
          : "bg-black/[0.02] border-black/10 hover:bg-black/[0.04]"
    }`}
    style={checked ? { borderColor: `${accentColor}66`, backgroundColor: `${accentColor}12` } : undefined}
  >
    <div className="min-w-0 flex items-start gap-2.5">
      {icon && <div className="mt-0.5 shrink-0">{icon}</div>}
      <div className="min-w-0">
        <div className="text-xs font-semibold truncate">{label}</div>
        <div className="text-[11px] opacity-60 truncate mt-0.5">{description}</div>
      </div>
    </div>
    <span
      className={`relative inline-flex h-5 w-9 shrink-0 items-center rounded-full transition-colors duration-200 ${
        !checked ? (isDark ? "bg-white/20" : "bg-slate-300") : ""
      }`}
      style={checked ? { backgroundColor: accentColor } : undefined}
    >
      <span
        className={`inline-block h-3.5 w-3.5 rounded-full bg-white shadow-sm transform transition-transform duration-200 ease-out will-change-transform ${
          checked ? "translate-x-[18px]" : "translate-x-[3px]"
        }`}
      />
    </span>
  </button>
));

export const BackendSettingsModal: React.FC<BackendSettingsModalProps> = React.memo(
  ({ isOpen, onClose, config, onSaveConfig, isDark, colorTheme = "beams" }) => {
    const theme = useMemo(() => COLOR_THEMES[colorTheme] || COLOR_THEMES.beams, [colorTheme]);

    const [endpointUrl, setEndpointUrl] = useState(config.endpointUrl || "");
    const [actionWebhookUrl, setActionWebhookUrl] = useState(config.actionWebhookUrl || "");
    const [apiKey, setApiKey] = useState(config.apiKey || "");
    const [showApiKey, setShowApiKey] = useState(false);
    const [customHeaders, setCustomHeaders] = useState(config.customHeaders || "");
    const [transcriptionEngine, setTranscriptionEngine] = useState(
      config.transcriptionEngine || "amigo-speech"
    );
    const [autoSpeech, setAutoSpeech] = useState(config.autoSpeech !== false);
    const [thinkingEnabled, setThinkingEnabled] = useState(config.thinkingEnabled === true);

    const [testing, setTesting] = useState(false);
    const [testResult, setTestResult] = useState<{
      success?: boolean;
      latencyMs?: number;
      message?: string;
    } | null>(null);

    const [showDocs, setShowDocs] = useState(false);
    const [copiedSchema, setCopiedSchema] = useState(false);

    const isOpenRef = useRef(isOpen);
    isOpenRef.current = isOpen;
    const testReqIdRef = useRef(0);
    const copyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

    useEffect(() => {
      return () => {
        if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
      };
    }, []);

    const resetDraftsToConfig = useCallback(() => {
      setEndpointUrl(config.endpointUrl || "");
      setActionWebhookUrl(config.actionWebhookUrl || "");
      setApiKey(config.apiKey || "");
      setCustomHeaders(config.customHeaders || "");
      setTranscriptionEngine(config.transcriptionEngine || "amigo-speech");
      setAutoSpeech(config.autoSpeech !== false);
      setThinkingEnabled(config.thinkingEnabled === true);
      setTestResult(null);
      setTesting(false);
      setShowApiKey(false);
      testReqIdRef.current += 1;
    }, [config]);

    useEffect(() => {
      if (isOpen) {
        resetDraftsToConfig();
      }
    }, [isOpen, resetDraftsToConfig]);

    const handleClose = useCallback(() => {
      resetDraftsToConfig();
      onClose();
    }, [resetDraftsToConfig, onClose]);

    const handleCloseRef = useRef(handleClose);
    handleCloseRef.current = handleClose;

    useEffect(() => {
      if (!isOpen) return;
      const handleKeyDown = (e: KeyboardEvent) => {
        if (e.key === "Escape") {
          handleCloseRef.current();
        }
      };
      window.addEventListener("keydown", handleKeyDown);
      return () => window.removeEventListener("keydown", handleKeyDown);
    }, [isOpen]);

    const headersValidation = useMemo(() => {
      const trimmed = customHeaders.trim();
      if (!trimmed) return { valid: true, error: null as string | null };
      try {
        const parsed = JSON.parse(trimmed);
        if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
          return { valid: false, error: "Headers must be a JSON object" };
        }
        return { valid: true, error: null };
      } catch {
        return { valid: false, error: "Invalid JSON syntax" };
      }
    }, [customHeaders]);

    const handleTest = useCallback(async () => {
      if (!headersValidation.valid) return;
      sfx.playClick();
      const reqId = ++testReqIdRef.current;
      setTesting(true);
      setTestResult(null);

      const testConf: BackendConfig = {
        ...config,
        endpointUrl: endpointUrl.trim(),
        actionWebhookUrl: actionWebhookUrl.trim() || undefined,
        apiKey: apiKey.trim() || undefined,
        customHeaders: customHeaders.trim() || undefined,
        protocol: "rest",
        autoSpeech,
        transcriptionEngine,
        thinkingEnabled,
      };

      try {
        const result = await testBackendConnection(testConf);
        if (!isOpenRef.current || reqId !== testReqIdRef.current) return;
        setTestResult(result);
        if (result.success) {
          sfx.playSuccess();
        }
      } catch (err: any) {
        if (!isOpenRef.current || reqId !== testReqIdRef.current) return;
        setTestResult({
          success: false,
          message: err?.message || "Connection test failed",
        });
      } finally {
        if (isOpenRef.current && reqId === testReqIdRef.current) {
          setTesting(false);
        }
      }
    }, [
      headersValidation.valid,
      config,
      endpointUrl,
      actionWebhookUrl,
      apiKey,
      customHeaders,
      autoSpeech,
      transcriptionEngine,
      thinkingEnabled,
    ]);

    const handleSave = useCallback(() => {
      if (!headersValidation.valid) return;
      sfx.playSuccess();
      const updated: BackendConfig = {
        ...config,
        endpointUrl: endpointUrl.trim() || "/api/assistant/process",
        actionWebhookUrl: actionWebhookUrl.trim() || undefined,
        apiKey: apiKey.trim() || undefined,
        customHeaders: customHeaders.trim() || undefined,
        protocol: "rest",
        autoSpeech,
        transcriptionEngine,
        thinkingEnabled,
      };
      onSaveConfig(updated);
      onClose();
    }, [
      headersValidation.valid,
      config,
      endpointUrl,
      actionWebhookUrl,
      apiKey,
      customHeaders,
      autoSpeech,
      transcriptionEngine,
      thinkingEnabled,
      onSaveConfig,
      onClose,
    ]);

    const handleResetDefaults = useCallback(() => {
      sfx.playClick();
      setEndpointUrl("/api/assistant/process");
      setActionWebhookUrl("");
      setApiKey("");
      setCustomHeaders("");
      setTranscriptionEngine("amigo-speech");
      setAutoSpeech(true);
      setThinkingEnabled(false);
      setTestResult(null);
    }, []);

    const handleCopySchema = useCallback(async () => {
      try {
        await navigator.clipboard.writeText(EXAMPLE_RESPONSE_SCHEMA);
        sfx.playClick();
        setCopiedSchema(true);
        if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
        copyTimerRef.current = setTimeout(() => setCopiedSchema(false), 1800);
      } catch {}
    }, []);

    const inputCls = isDark
      ? "bg-white/[0.04] border-white/10 text-white placeholder:text-slate-500 focus:border-white/25"
      : "bg-slate-50 border-black/10 text-slate-900 placeholder:text-slate-400 focus:border-slate-400";

    const latencyTone =
      testResult?.latencyMs === undefined
        ? ""
        : testResult.latencyMs < 150
          ? "text-emerald-400 bg-emerald-500/15 border-emerald-500/30"
          : testResult.latencyMs < 500
            ? "text-amber-400 bg-amber-500/15 border-amber-500/30"
            : "text-rose-400 bg-rose-500/15 border-rose-500/30";

    return (
      <AnimatePresence>
        {isOpen && (
          <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
            {/* Lightweight Backdrop */}
            <motion.div
              initial={{ opacity: 0 }}
              animate={{ opacity: 1 }}
              exit={{ opacity: 0 }}
              transition={{ duration: 0.18 }}
              onClick={handleClose}
              className="fixed inset-0 bg-black/65 backdrop-blur-sm will-change-opacity"
            />

            {/* Modal Card */}
            <motion.div
              role="dialog"
              aria-modal="true"
              aria-labelledby="backend-settings-title"
              variants={scaleFade}
              initial="hidden"
              animate="show"
              exit="exit"
              transition={getTransition(fluidSpring)}
              className={`relative w-full max-w-xl rounded-2xl border shadow-2xl overflow-hidden flex flex-col max-h-[90vh] z-10 will-change-transform ${
                isDark
                  ? "bg-[#11111d] border-white/10 text-slate-100 shadow-black/60"
                  : "bg-white border-black/10 text-slate-900 shadow-slate-900/15"
              }`}
            >
              {/* Top Accent Hairline */}
              <div className="h-[2px] w-full shrink-0" style={{ background: theme.gradient }} />

              {/* Header */}
              <div
                className={`flex items-center justify-between px-5 py-4 border-b ${
                  isDark ? "border-white/10 bg-white/[0.03]" : "border-black/5 bg-slate-50/80"
                }`}
              >
                <div className="flex items-center gap-3 min-w-0">
                  <div
                    className="w-9 h-9 rounded-xl flex items-center justify-center text-white shadow-md shrink-0"
                    style={{ background: theme.gradient, boxShadow: `0 4px 14px ${theme.glow}` }}
                  >
                    <Server className="w-4 h-4" />
                  </div>
                  <div className="min-w-0">
                    <h2 id="backend-settings-title" className="text-sm font-semibold tracking-tight truncate">
                      Plug-and-Play Backend Connector
                    </h2>
                    <p className="text-xs opacity-60 truncate">
                      Connect your custom API, agent, or FastAPI/Flask/Express service
                    </p>
                  </div>
                </div>

                <button
                  type="button"
                  onClick={handleClose}
                  aria-label="Close backend settings"
                  className={`p-1.5 rounded-lg opacity-60 hover:opacity-100 transition-colors ${
                    isDark ? "hover:bg-white/10" : "hover:bg-black/5"
                  }`}
                >
                  <X className="w-4 h-4" />
                </button>
              </div>

              {/* Body */}
              <div className="p-5 space-y-4 overflow-y-auto custom-scrollbar flex-1 text-xs sm:text-sm">
                {/* Endpoint URL */}
                <div>
                  <div className="flex items-center justify-between mb-1.5">
                    <label
                      htmlFor="backend-endpoint-url"
                      className="text-xs font-semibold uppercase tracking-wider opacity-80"
                    >
                      Assistant Process Endpoint URL
                    </label>
                    <span className="text-[10px] font-mono px-1.5 py-0.5 rounded bg-emerald-500/10 text-emerald-400 border border-emerald-500/20">
                      POST JSON
                    </span>
                  </div>
                  <div className="relative">
                    <Globe className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 opacity-40 pointer-events-none" />
                    <input
                      id="backend-endpoint-url"
                      type="text"
                      value={endpointUrl}
                      onChange={(e) => {
                        setEndpointUrl(e.target.value);
                        if (testResult) setTestResult(null);
                      }}
                      placeholder="e.g. http://localhost:8000/api/assistant or /api/assistant/process"
                      className={`w-full pl-9 pr-3 py-2.5 rounded-xl border text-xs sm:text-sm focus:outline-none font-mono transition-colors ${inputCls}`}
                    />
                  </div>
                  <p className="text-[11px] opacity-50 mt-1">
                    Receives <code className="font-mono">{"{ prompt, context? }"}</code> and returns response JSON.
                  </p>
                </div>

                {/* Webhook & API Key */}
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                  <div>
                    <label
                      htmlFor="backend-action-webhook"
                      className="block text-xs font-semibold uppercase tracking-wider mb-1.5 opacity-80"
                    >
                      Action Webhook <span className="opacity-50 normal-case font-normal">(optional)</span>
                    </label>
                    <div className="relative">
                      <Radio className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 opacity-40 pointer-events-none" />
                      <input
                        id="backend-action-webhook"
                        type="text"
                        value={actionWebhookUrl}
                        onChange={(e) => {
                          setActionWebhookUrl(e.target.value);
                          if (testResult) setTestResult(null);
                        }}
                        placeholder="/api/assistant/action"
                        className={`w-full pl-9 pr-3 py-2 rounded-xl border text-xs focus:outline-none font-mono transition-colors ${inputCls}`}
                      />
                    </div>
                  </div>

                  <div>
                    <label
                      htmlFor="backend-api-key"
                      className="block text-xs font-semibold uppercase tracking-wider mb-1.5 opacity-80"
                    >
                      Bearer / API Key <span className="opacity-50 normal-case font-normal">(optional)</span>
                    </label>
                    <div className="relative">
                      <Key className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 opacity-40 pointer-events-none" />
                      <input
                        id="backend-api-key"
                        type={showApiKey ? "text" : "password"}
                        value={apiKey}
                        onChange={(e) => {
                          setApiKey(e.target.value);
                          if (testResult) setTestResult(null);
                        }}
                        placeholder="sk-backend-token-..."
                        className={`w-full pl-9 pr-9 py-2 rounded-xl border text-xs focus:outline-none font-mono transition-colors ${inputCls}`}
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

                {/* Custom Headers with Live Validation */}
                <div>
                  <div className="flex items-center justify-between mb-1.5">
                    <label
                      htmlFor="backend-custom-headers"
                      className="text-xs font-semibold uppercase tracking-wider opacity-80"
                    >
                      Custom Headers JSON <span className="opacity-50 normal-case font-normal">(optional)</span>
                    </label>
                    {customHeaders.trim().length > 0 && (
                      <span
                        className={`text-[10px] font-medium px-2 py-0.5 rounded-full ${
                          headersValidation.valid
                            ? "bg-emerald-500/15 text-emerald-400"
                            : "bg-rose-500/15 text-rose-400"
                        }`}
                      >
                        {headersValidation.valid ? "Valid JSON" : headersValidation.error}
                      </span>
                    )}
                  </div>
                  <textarea
                    id="backend-custom-headers"
                    rows={2}
                    value={customHeaders}
                    onChange={(e) => {
                      setCustomHeaders(e.target.value);
                      if (testResult) setTestResult(null);
                    }}
                    placeholder='{ "X-Session-ID": "user-123" }'
                    className={`w-full p-2.5 rounded-xl border text-xs focus:outline-none font-mono transition-colors ${inputCls} ${
                      !headersValidation.valid ? "border-rose-500/60" : ""
                    }`}
                  />
                </div>

                {/* STT Engine */}
                <div>
                  <label
                    htmlFor="backend-transcription-engine"
                    className="block text-xs font-semibold uppercase tracking-wider mb-1.5 opacity-80"
                  >
                    Voice Transcription (STT)
                  </label>
                  <select
                    id="backend-transcription-engine"
                    value={transcriptionEngine}
                    onChange={(e) => {
                      setTranscriptionEngine(e.target.value as BackendConfig["transcriptionEngine"]);
                      if (testResult) setTestResult(null);
                    }}
                    className={`w-full px-3 py-2.5 rounded-xl border text-xs font-medium focus:outline-none transition-colors ${
                      isDark ? "bg-[var(--surface-control)] border-white/[0.08] text-zinc-100" : "bg-zinc-50 border-black/10 text-zinc-900"
                    }`}
                  >
                    <option value="amigo-speech" className={isDark ? "bg-[#161619] text-zinc-100" : "bg-white text-zinc-900"}>
                      Amigo Local Audio STT
                    </option>
                    <option value="web-speech" className={isDark ? "bg-[#161619] text-zinc-100" : "bg-white text-zinc-900"}>
                      Browser Web Speech API
                    </option>
                  </select>
                </div>

                {/* Interactive Switch Cards */}
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
                  <InlineSwitch
                    checked={autoSpeech}
                    onToggle={() => {
                      sfx.playClick();
                      setAutoSpeech((v) => !v);
                      if (testResult) setTestResult(null);
                    }}
                    accentColor={theme.primary}
                    isDark={isDark}
                    label="Auto-speak Responses"
                    description={autoSpeech ? "Spoken TTS output active" : "Silent text responses"}
                    icon={<Zap className="w-3.5 h-3.5" style={{ color: theme.primary }} />}
                  />
                  <InlineSwitch
                    checked={thinkingEnabled}
                    onToggle={() => {
                      sfx.playClick();
                      setThinkingEnabled((v) => !v);
                      if (testResult) setTestResult(null);
                    }}
                    accentColor={theme.primary}
                    isDark={isDark}
                    label="Deep Reasoning Mode"
                    description={thinkingEnabled ? "Step-by-step analysis" : "Fast direct replies"}
                    icon={<Brain className="w-3.5 h-3.5 text-purple-400" />}
                  />
                </div>

                {/* Test Connection Result */}
                <AnimatePresence>
                  {testResult && (
                    <motion.div
                      initial={{ opacity: 0, y: 6 }}
                      animate={{ opacity: 1, y: 0 }}
                      exit={{ opacity: 0, y: -4 }}
                      transition={{ duration: 0.16 }}
                      className={`p-3 rounded-xl border flex items-center justify-between gap-3 text-xs ${
                        testResult.success
                          ? "bg-emerald-500/10 border-emerald-500/30 text-emerald-400"
                          : "bg-rose-500/10 border-rose-500/30 text-rose-400"
                      }`}
                    >
                      <div className="flex items-start gap-2.5 min-w-0">
                        {testResult.success ? (
                          <CheckCircle2 className="w-4 h-4 mt-0.5 shrink-0" />
                        ) : (
                          <AlertCircle className="w-4 h-4 mt-0.5 shrink-0" />
                        )}
                        <span className="font-semibold break-words">{testResult.message}</span>
                      </div>
                      {testResult.latencyMs !== undefined && (
                        <span className={`px-2 py-0.5 rounded-full border font-mono text-[11px] shrink-0 ${latencyTone}`}>
                          {testResult.latencyMs}ms
                        </span>
                      )}
                    </motion.div>
                  )}
                </AnimatePresence>

                {/* CSS-Grid Accordion JSON Schema */}
                <div className={`border-t pt-3 ${isDark ? "border-white/10" : "border-black/5"}`}>
                  <button
                    type="button"
                    onClick={() => setShowDocs((v) => !v)}
                    aria-expanded={showDocs}
                    className="flex items-center justify-between w-full text-xs font-medium opacity-80 hover:opacity-100 transition-opacity"
                    style={{ color: isDark ? theme.accent || theme.primary : theme.primary }}
                  >
                    <span className="flex items-center gap-1.5">
                      <Code2 className="w-3.5 h-3.5" />
                      <span>{showDocs ? "Hide" : "View"} Backend Response Format Schema</span>
                    </span>
                    <ChevronDown
                      className={`w-3.5 h-3.5 transition-transform duration-200 ${showDocs ? "rotate-180" : ""}`}
                    />
                  </button>

                  <div
                    className={`grid transition-[grid-template-rows,opacity] duration-200 ease-out ${
                      showDocs ? "grid-rows-[1fr] opacity-100 mt-2.5" : "grid-rows-[0fr] opacity-0 mt-0"
                    }`}
                  >
                    <div className="overflow-hidden">
                      <div
                        className={`relative p-3 rounded-xl border font-mono text-[11px] space-y-2 overflow-x-auto ${
                          isDark
                            ? "bg-black/40 border-white/10 text-slate-300"
                            : "bg-slate-100 border-black/10 text-slate-800"
                        }`}
                      >
                        <div className="flex items-center justify-between">
                          <span className="font-semibold" style={{ color: theme.accent || theme.primary }}>
                            // Example Backend Response JSON
                          </span>
                          <button
                            type="button"
                            onClick={handleCopySchema}
                            className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-[10px] border transition-colors ${
                              isDark
                                ? "bg-white/5 border-white/10 hover:bg-white/10 text-slate-200"
                                : "bg-white border-black/10 hover:bg-slate-50 text-slate-700"
                            }`}
                          >
                            {copiedSchema ? (
                              <>
                                <Check className="w-3 h-3 text-emerald-400" /> Copied
                              </>
                            ) : (
                              <>
                                <Copy className="w-3 h-3" /> Copy
                              </>
                            )}
                          </button>
                        </div>
                        <pre className="opacity-85 leading-relaxed">{EXAMPLE_RESPONSE_SCHEMA}</pre>
                        <p className="text-[10px] opacity-65 font-sans">
                          The frontend also adapts raw text or custom agent payloads automatically.
                        </p>
                      </div>
                    </div>
                  </div>
                </div>
              </div>

              {/* Footer */}
              <div
                className={`px-5 py-3.5 border-t flex items-center justify-between gap-2 ${
                  isDark ? "border-white/10 bg-white/[0.03]" : "border-black/5 bg-slate-50/80"
                }`}
              >
                <button
                  type="button"
                  onClick={handleResetDefaults}
                  className="flex items-center gap-1.5 text-xs opacity-60 hover:opacity-100 transition-opacity px-2 py-1.5 rounded-lg"
                  title="Reset to default local endpoint"
                >
                  <RotateCcw className="w-3.5 h-3.5" />
                  <span>Reset</span>
                </button>

                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    onClick={handleTest}
                    disabled={testing || !headersValidation.valid}
                    className={`px-3.5 py-2 rounded-xl text-xs font-semibold border flex items-center gap-1.5 transition-colors disabled:opacity-45 active:scale-[0.97] ${
                      isDark
                        ? "bg-white/5 hover:bg-white/10 border-white/10 text-slate-200"
                        : "bg-black/5 hover:bg-black/10 border-black/10 text-slate-800"
                    }`}
                  >
                    <Activity
                      className={`w-3.5 h-3.5 ${testing ? "animate-spin" : ""}`}
                      style={testing ? { color: theme.primary } : undefined}
                    />
                    <span>{testing ? "Testing..." : "Test Ping"}</span>
                  </button>

                  <button
                    type="button"
                    onClick={handleSave}
                    disabled={!headersValidation.valid}
                    className="px-4 py-2 rounded-xl text-xs font-semibold text-white shadow-md transition-transform active:scale-[0.97] disabled:opacity-45"
                    style={{ background: theme.gradient, boxShadow: `0 4px 14px ${theme.glow}` }}
                  >
                    Save & Connect
                  </button>
                </div>
              </div>
            </motion.div>
          </div>
        )}
      </AnimatePresence>
    );
  }
);