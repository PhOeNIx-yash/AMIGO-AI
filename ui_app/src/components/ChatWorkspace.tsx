import React, { useState, useEffect, useRef, useMemo, useCallback } from "react";
import { motion } from "motion/react";
import {
  Sparkles,
  Mic,
  Square,
  Loader2,
  Copy,
  Check,
  Volume2,
  VolumeX,
  RotateCcw,
  Paperclip,
  X,
  FileText,
  Image as ImageIcon,
  ArrowDown,
  Trash2,
} from "lucide-react";
import { StreamingResponse } from "@/components/ui/streaming-response";
import { PromptBox, type PromptEffort } from "@/components/ui/prompt-box";
import { AiStatus, type AiStatusState } from "@/components/ui/ai-status";
import {
  HistoryEntry,
  ColorTheme,
  AttachmentItem,
  BackendConfig,
} from "../types";
import { COLOR_THEMES, ColorThemeDefinition } from "../data/presets";
import { speakText, sfx } from "../utils/audio";
import { uploadFileToBackend, transcribeAudio, executeBackendAction } from "../services/assistantApi";
import { ActionCardDeck } from "./ActionCardDeck";
import {
  DataVisualizationCard,
  ParsedTableData,
} from "./DataVisualizationCard";

export type ChatContentSegment =
  | { type: "text"; text: string }
  | { type: "table"; table: ParsedTableData };

interface ChatTurnItemProps {
  entry: HistoryEntry;
  isLatest: boolean;
  isLoading: boolean;
  speakingId: string | null;
  retryingId: string | null;
  isDark: boolean;
  theme: ColorTheme | ColorThemeDefinition;
  onToggleSpeak: (id: string, text: string) => void;
  onRetry: (prompt: string, entryId: string) => void;
}

export function normalizeMarkdown(raw: string): string {
  if (!raw) return "";
  let s = raw.replace(/\r\n/g, "\n");
  s = s.replace(/([^\n])\n(\s*(?:[-*+]|\d+\.)\s+)/g, "$1\n\n$2");
  s = s.replace(/([^\n])\n(#{1,6}\s)/g, "$1\n\n$2");
  return s.trim();
}

export function extractTables(markdown: string): {
  segments: ChatContentSegment[];
  hasTable: boolean;
} {
  const normalized = normalizeMarkdown(markdown);
  const lines = normalized.split("\n");
  const segments: ChatContentSegment[] = [];

  let currentTextLines: string[] = [];
  let tableLines: string[] = [];
  let inTable = false;

  const flushText = () => {
    const txt = currentTextLines.join("\n").trim();
    if (txt) segments.push({ type: "text", text: txt });
    currentTextLines = [];
  };

  const parsePipeRow = (row: string): string[] => {
    const trimmed = row.trim().replace(/^\|/, "").replace(/\|$/, "");
    return trimmed.split("|").map((c) => c.trim());
  };

  const flushTable = () => {
    if (tableLines.length >= 2) {
      const sepIdx = tableLines.findIndex((ln) =>
        /^\s*\|?[\s\-:|]{3,}\|[\s\-:|]*$/.test(ln)
      );
      if (sepIdx >= 1 && sepIdx < tableLines.length - 1) {
        const headers = parsePipeRow(tableLines[sepIdx - 1]);
        const rows = tableLines
          .slice(sepIdx + 1)
          .filter((ln) => ln.includes("|"))
          .map(parsePipeRow);
        if (headers.length >= 2 && rows.length > 0) {
          const pre = tableLines.slice(0, sepIdx - 1).join("\n").trim();
          if (pre) currentTextLines.push(pre);
          flushText();
          const rawMarkdown = tableLines.join("\n");
          segments.push({ type: "table", table: { headers, rows, rawMarkdown } });
          tableLines = [];
          inTable = false;
          return;
        }
      }
    }
    if (tableLines.length > 0) {
      currentTextLines.push(...tableLines);
      tableLines = [];
    }
    inTable = false;
  };

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const isPipeLine =
      line.trim().startsWith("|") ||
      (line.includes("|") && line.trim().endsWith("|")) ||
      line.split("|").length >= 3;
    const isDividerLine = /^\s*\|?[\s\-:|]{3,}\|[\s\-:|]*$/.test(line);

    if (isPipeLine || isDividerLine) {
      if (!inTable) {
        flushText();
        inTable = true;
      }
      tableLines.push(line);
    } else {
      if (inTable) flushTable();
      currentTextLines.push(line);
    }
  }

  if (inTable) flushTable();
  flushText();

  const hasTable = segments.some((s) => s.type === "table");
  return {
    segments: segments.length ? segments : [{ type: "text", text: normalized }],
    hasTable,
  };
}

export const ChatTurnItem: React.FC<ChatTurnItemProps> = React.memo(({
  entry,
  isLatest,
  isLoading,
  speakingId,
  retryingId,
  isDark,
  theme,
  onToggleSpeak,
  onRetry,
}) => {
  const [copiedTurn, setCopiedTurn] = useState(false);

  const rawReply =
    entry.response?.executionSummary?.details ||
    entry.response?.speechReply ||
    "";
  const isError =
    entry.status === "error" || entry.response?.executionSummary?.status === "error";
  const isSpeaking = speakingId === entry.id;
  const isRetrying = retryingId === entry.id;

  const { segments, hasTable } = useMemo(() => extractTables(rawReply), [rawReply]);
  const normalizedText = useMemo(() => normalizeMarkdown(rawReply), [rawReply]);

  const themeAccent =
    typeof theme === "string" ? "#38bdf8" : theme.accent || theme.primary || "#38bdf8";
  const themeNameForCard: ColorTheme =
    typeof theme === "string" ? (theme as ColorTheme) : "violet";

  const handleCopyTurn = () => {
    if (!rawReply) return;
    navigator.clipboard?.writeText(rawReply).catch(() => {});
    setCopiedTurn(true);
    sfx.playClick?.();
    setTimeout(() => setCopiedTurn(false), 1800);
  };

  return (
    <div className="group space-y-4">
      {/* User Turn */}
      {entry.prompt && (
        <div className="flex justify-end">
          <div
            className={`max-w-[82%] sm:max-w-[75%] rounded-2xl px-4 py-2.5 text-[14.5px] leading-relaxed break-words border ${
              isDark
                ? "bg-white/[0.07] border-white/[0.08] text-slate-100"
                : "bg-slate-100 border-slate-200/70 text-slate-900"
            }`}
          >
            {entry.prompt}
          </div>
        </div>
      )}

      {/* Assistant Turn */}
      {rawReply ? (
        <div className="flex items-start gap-3">
          <div
            className={`w-7 h-7 rounded-full flex items-center justify-center shrink-0 mt-0.5 ${
              isDark ? "bg-white/[0.08] text-slate-200" : "bg-slate-100 text-slate-700"
            }`}
          >
            <Sparkles className="w-3.5 h-3.5" style={{ color: themeAccent }} />
          </div>

          <div className="min-w-0 flex-1 space-y-2">
            {isError ? (
              <div
                className={`rounded-xl px-4 py-3 text-sm border ${
                  isDark
                    ? "bg-rose-500/10 border-rose-500/20 text-rose-200"
                    : "bg-rose-50 border-rose-200 text-rose-800"
                }`}
              >
                {rawReply}
              </div>
            ) : hasTable ? (
              <div className="space-y-3">
                {segments.map((seg, sIdx) =>
                  seg.type === "table" ? (
                    <DataVisualizationCard
                      key={`table-${sIdx}`}
                      tableData={seg.table}
                      colorTheme={themeNameForCard}
                      isDark={isDark}
                    />
                  ) : (
                    <StreamingResponse
                      key={`text-${sIdx}`}
                      text={seg.text}
                      status="done"
                      ink={themeAccent}
                      onRetry={() => {
                        sfx.playClick?.();
                        onRetry(entry.prompt, entry.id);
                      }}
                      onCopy={() => sfx.playClick?.()}
                    />
                  )
                )}
              </div>
            ) : (
              <StreamingResponse
                text={normalizedText}
                status="done"
                ink={themeAccent}
                onRetry={() => {
                  sfx.playClick?.();
                  onRetry(entry.prompt, entry.id);
                }}
                onCopy={() => sfx.playClick?.()}
              />
            )}

            {entry.response?.actionCards && entry.response.actionCards.length > 0 && (
              <div className="pt-1">
                <ActionCardDeck
                  cards={entry.response.actionCards}
                  colorTheme={themeNameForCard}
                  isDark={isDark}
                  compact
                  onExecuteAction={async (card) => {
                    await executeBackendAction(card);
                    sfx.playSuccess?.();
                  }}
                />
              </div>
            )}

            {/* Read-aloud toggle (Copy & Regenerate are already in StreamingResponse) */}
            <div className="flex items-center gap-1 opacity-60 group-hover:opacity-100 transition-opacity">
              <button
                type="button"
                onClick={() => onToggleSpeak(entry.id, rawReply)}
                className={`inline-flex items-center gap-1.5 px-2 py-1 rounded-lg text-[11px] transition-colors ${
                  isDark
                    ? "text-slate-400 hover:text-slate-100 hover:bg-white/[0.06]"
                    : "text-slate-500 hover:text-slate-900 hover:bg-slate-100"
                }`}
                title={isSpeaking ? "Stop speaking" : "Read aloud"}
              >
                {isSpeaking ? (
                  <>
                    <VolumeX className="w-3.5 h-3.5 text-rose-400" />
                    <span>Stop</span>
                  </>
                ) : (
                  <>
                    <Volume2 className="w-3.5 h-3.5" />
                    <span>Listen</span>
                  </>
                )}
              </button>
            </div>
          </div>
        </div>
      ) : null}
    </div>
  );
});

ChatTurnItem.displayName = "ChatTurnItem";

interface ChatWorkspaceProps {
  history: HistoryEntry[];
  onProcessCommand: (prompt: string, attachment?: AttachmentItem) => void;
  onClearHistory: () => void;
  isLoading: boolean;
  isDark: boolean;
  colorTheme?: ColorTheme;
  backendConfig?: BackendConfig;
  onSwitchToAssistant?: () => void;
  userName?: string;
  assistantState?: string;
  liveIntent?: string;
  liveParams?: Record<string, any> | null;
  activePrompt?: string;
}

export function getTimeGreeting(userName?: string): { headline: string; subtitle: string } {
  const hour = new Date().getHours();
  let salutation = "Good morning";
  if (hour >= 12 && hour < 17) salutation = "Good afternoon";
  else if (hour >= 17) salutation = "Good evening";
  const namePart = userName?.trim() ? `, ${userName.trim()}` : "";
  return {
    headline: `${salutation}${namePart}`,
    subtitle: "What would you like to work on?",
  };
}

export const ChatWorkspace: React.FC<ChatWorkspaceProps> = ({
  history,
  onProcessCommand,
  onClearHistory,
  isLoading,
  isDark,
  colorTheme = "beams",
  backendConfig,
  userName = "",
  assistantState,
  liveParams,
}) => {
  const theme = COLOR_THEMES[colorTheme] || COLOR_THEMES.beams || COLOR_THEMES.violet;
  const themeAccent = theme.accent || theme.primary || "#38bdf8";

  const [inputText, setInputText] = useState("");
  const [attachment, setAttachment] = useState<AttachmentItem | null>(null);
  const [isUploading, setIsUploading] = useState(false);
  const [speakingId, setSpeakingId] = useState<string | null>(null);
  const [retryingId, setRetryingId] = useState<string | null>(null);
  const [pendingPrompt, setPendingPrompt] = useState<string>("");
  const [showScrollBottom, setShowScrollBottom] = useState(false);

  // Faster-Whisper multilingual mic recording state
  const [isListening, setIsListening] = useState(false);
  const [isTranscribing, setIsTranscribing] = useState(false);
  const mediaRecorderRef = useRef<MediaRecorder | null>(null);
  const mediaStreamRef = useRef<MediaStream | null>(null);
  const audioChunksRef = useRef<BlobPart[]>([]);
  const discardRecordingRef = useRef(false);

  const scrollContainerRef = useRef<HTMLDivElement>(null);
  const messagesEndRef = useRef<HTMLDivElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const prevHistoryLenRef = useRef(history.length);

  // History comes newest-first from App.tsx; reverse for chronological chat thread
  const messages = useMemo(() => [...history].reverse(), [history]);

  // Clear pendingPrompt once backend finishes or a new turn arrives
  useEffect(() => {
    if (!isLoading || history.length > prevHistoryLenRef.current) {
      setPendingPrompt("");
      setRetryingId(null);
    }
    prevHistoryLenRef.current = history.length;
  }, [isLoading, history.length]);

  const scrollToBottom = useCallback((behavior: ScrollBehavior = "smooth") => {
    messagesEndRef.current?.scrollIntoView({ behavior, block: "end" });
  }, []);

  useEffect(() => {
    if (messages.length === 0) {
      setShowScrollBottom(false);
    }
    scrollToBottom(messages.length <= 1 ? "auto" : "smooth");
  }, [messages.length, pendingPrompt, isLoading, scrollToBottom]);

  const handleScroll = useCallback(() => {
    const el = scrollContainerRef.current;
    if (!el) return;
    const distFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    setShowScrollBottom(distFromBottom > 180);
  }, []);

  // Clean up any active microphone stream on unmount
  const stopMicResources = useCallback(() => {
    try {
      if (mediaRecorderRef.current && mediaRecorderRef.current.state !== "inactive") {
        mediaRecorderRef.current.stop();
      }
    } catch {}
    mediaRecorderRef.current = null;
    try {
      mediaStreamRef.current?.getTracks().forEach((t) => t.stop());
    } catch {}
    mediaStreamRef.current = null;
  }, []);

  useEffect(() => {
    return () => {
      discardRecordingRef.current = true;
      stopMicResources();
    };
  }, [stopMicResources]);

  const handleToggleMic = async () => {
    sfx.playClick?.();
    if (isListening) {
      discardRecordingRef.current = false;
      setIsListening(false);
      try {
        if (mediaRecorderRef.current && mediaRecorderRef.current.state !== "inactive") {
          mediaRecorderRef.current.stop();
        }
      } catch {}
      return;
    }

    if (!navigator.mediaDevices?.getUserMedia) return;

    try {
      discardRecordingRef.current = false;
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      mediaStreamRef.current = stream;
      audioChunksRef.current = [];

      let recorder: MediaRecorder;
      try {
        recorder = new MediaRecorder(stream, { mimeType: "audio/webm" });
      } catch {
        recorder = new MediaRecorder(stream);
      }

      recorder.ondataavailable = (ev) => {
        if (ev.data && ev.data.size > 0) {
          audioChunksRef.current.push(ev.data);
        }
      };

      recorder.onstop = async () => {
        try {
          mediaStreamRef.current?.getTracks().forEach((t) => t.stop());
        } catch {}
        mediaStreamRef.current = null;
        mediaRecorderRef.current = null;

        if (discardRecordingRef.current) return;

        const blob = new Blob(audioChunksRef.current, {
          type: recorder.mimeType || "audio/webm",
        });
        if (blob.size === 0) return;

        setIsTranscribing(true);
        try {
          const transcript = await transcribeAudio(
            blob,
            backendConfig?.transcriptionUrl,
            backendConfig?.apiKey
          );
          const clean = (transcript || "").trim();
          if (clean) {
            setInputText((prev) => (prev ? `${prev.trim()} ${clean}` : clean));
          }
        } catch (err) {
          console.warn("Chat dictation transcription failed:", err);
        } finally {
          setIsTranscribing(false);
        }
      };

      mediaRecorderRef.current = recorder;
      recorder.start(250);
      setIsListening(true);
    } catch (err) {
      console.warn("Microphone access denied:", err);
      stopMicResources();
      setIsListening(false);
    }
  };

  const handleFileSelect = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = "";
    if (!file) return;

    sfx.playClick?.();
    setIsUploading(true);
    const item: AttachmentItem = {
      id: `attach-${Date.now()}`,
      file,
      filename: file.name,
      fileType: file.type.startsWith("image/")
        ? "image"
        : file.name.endsWith(".pdf")
        ? "pdf"
        : "document",
      size: file.size,
      uploadStatus: "uploading",
    };
    setAttachment(item);

    try {
      const res = await uploadFileToBackend(file);
      if (res.success) {
        setAttachment((prev) =>
          prev
            ? {
                ...prev,
                uploadStatus: "success",
                filepath: res.filepath,
                extractedPreview: res.extractedPreview,
                fileType: res.fileType || prev.fileType,
              }
            : null
        );
      } else {
        setAttachment((prev) =>
          prev ? { ...prev, uploadStatus: "error", error: res.error } : null
        );
      }
    } catch {
      setAttachment((prev) => (prev ? { ...prev, uploadStatus: "error" } : null));
    } finally {
      setIsUploading(false);
    }
  };

  const handleSend = useCallback(
    (overrideText?: string, overrideEffort?: PromptEffort) => {
      const raw = (overrideText ?? inputText).trim();
      if (!raw && !attachment) return;
      if (isLoading || isUploading) return;

      const activeEffId = overrideEffort?.id ?? "quick";
      let finalPrompt = raw || `Analyze attached file: ${attachment?.filename}`;
      if (activeEffId === "think") finalPrompt = `[Reason deeply] ${finalPrompt}`;
      else if (activeEffId === "deep") finalPrompt = `[Deep Research] ${finalPrompt}`;

      sfx.playClick?.();
      setPendingPrompt(raw || attachment?.filename || "Processing...");
      setInputText("");
      const sentAtt = attachment ?? undefined;
      setAttachment(null);
      onProcessCommand(finalPrompt, sentAtt);
    },
    [inputText, attachment, isLoading, isUploading, onProcessCommand]
  );

  const handleToggleSpeak = useCallback((id: string, text: string) => {
    if (speakingId === id) {
      try {
        window.speechSynthesis?.cancel();
      } catch {}
      setSpeakingId(null);
      return;
    }
    setSpeakingId(id);
    speakText(text);
  }, [speakingId]);

  const handleRetry = useCallback(
    (prompt: string, entryId: string) => {
      if (!prompt || isLoading) return;
      setRetryingId(entryId);
      setPendingPrompt(prompt);
      onProcessCommand(prompt);
    },
    [isLoading, onProcessCommand]
  );

  const greeting = useMemo(() => getTimeGreeting(userName), [userName]);

  const aiStatusState: AiStatusState =
    assistantState === "working" ? "analyzing" : "thinking";
  const aiStatusLabel = liveParams?.label ? String(liveParams.label) : undefined;
  const aiStatusDetail = liveParams?.detail ? String(liveParams.detail) : undefined;

  return (
    <div
      className={`relative flex-1 w-full min-h-0 flex flex-col ${
        isDark ? "bg-[#050507] text-slate-100" : "bg-white text-slate-900"
      }`}
      style={
        isDark
          ? {
              backgroundImage: `radial-gradient(ellipse 70% 45% at 50% 0%, ${themeAccent}16 0%, transparent 70%)`,
            }
          : undefined
      }
    >
      {/* Hidden File Input */}
      <input
        ref={fileInputRef}
        type="file"
        onChange={handleFileSelect}
        className="hidden"
        accept=".pdf,.txt,.md,.csv,.json,.docx,.xlsx,.pptx,.py,.ts,.tsx,.js,.png,.jpg,.jpeg,.webp"
      />

      {/* Scrollable Thread */}
      <div
        ref={scrollContainerRef}
        onScroll={handleScroll}
        className="flex-1 min-h-0 overflow-y-auto px-4 sm:px-6 py-6"
      >
        <div className="max-w-3xl mx-auto space-y-6 pb-6">
          {messages.length > 0 && (
            <div className="flex justify-end">
              <button
                type="button"
                onClick={onClearHistory}
                className={`text-[11px] flex items-center gap-1.5 px-2.5 py-1 rounded-lg transition-colors ${
                  isDark
                    ? "text-slate-500 hover:text-slate-200 hover:bg-white/[0.06]"
                    : "text-slate-400 hover:text-slate-800 hover:bg-slate-100"
                }`}
              >
                <Trash2 className="w-3 h-3" />
                <span>Clear chat</span>
              </button>
            </div>
          )}

          {/* Interactive Empty State */}
          {messages.length === 0 && !isLoading && !pendingPrompt && (
            <motion.div
              initial={{ opacity: 0, y: 12 }}
              animate={{ opacity: 1, y: 0 }}
              transition={{ duration: 0.28, ease: [0.16, 1, 0.3, 1] }}
              className="py-14 flex flex-col items-center justify-center text-center space-y-5"
            >
              <div className="relative">
                <div
                  className="absolute -inset-3 rounded-full opacity-50 pointer-events-none"
                  style={{
                    background: `radial-gradient(circle, ${themeAccent}35 0%, transparent 70%)`,
                  }}
                />
                <div
                  className={`relative w-14 h-14 rounded-2xl flex items-center justify-center border shadow-lg ${
                    isDark
                      ? "bg-white/[0.06] border-white/[0.12]"
                      : "bg-slate-50 border-slate-200/80"
                  }`}
                >
                  <Sparkles className="w-6 h-6" style={{ color: themeAccent }} />
                </div>
              </div>
              <div className="space-y-1.5">
                <h2 className="text-2xl sm:text-3xl font-semibold tracking-tight">
                  {greeting.headline}
                </h2>
                <p className={`text-sm ${isDark ? "text-slate-400" : "text-slate-500"}`}>
                  {greeting.subtitle}
                </p>
              </div>
              <div className="flex flex-wrap items-center justify-center gap-2 max-w-lg pt-1">
                {[
                  "Compare NVDA vs AMD stock",
                  "Summarize my notes",
                  "What's the weather today?",
                  "Build a weekly study plan table",
                ].map((suggestion) => (
                  <button
                    key={suggestion}
                    type="button"
                    onClick={() => handleSend(suggestion)}
                    className={`px-3.5 py-1.5 rounded-full text-xs font-medium border transition-all cursor-pointer active:scale-95 ${
                      isDark
                        ? "bg-white/[0.04] border-white/[0.1] text-slate-300 hover:text-white hover:bg-white/[0.09] hover:border-white/[0.2]"
                        : "bg-slate-50 border-slate-200 text-slate-600 hover:text-slate-900 hover:bg-white hover:border-slate-300 shadow-xs"
                    }`}
                  >
                    {suggestion}
                  </button>
                ))}
              </div>
            </motion.div>
          )}

          {/* Thread Messages */}
          {messages.map((entry, idx) => (
            <ChatTurnItem
              key={entry.id}
              entry={entry}
              isLatest={idx === messages.length - 1}
              isLoading={isLoading}
              speakingId={speakingId}
              retryingId={retryingId}
              isDark={isDark}
              theme={theme}
              onToggleSpeak={handleToggleSpeak}
              onRetry={handleRetry}
            />
          ))}

          {/* Optimistic Pending Turn */}
          {(pendingPrompt || isLoading) && (
            <div className="space-y-4">
              {pendingPrompt && (
                <div className="flex justify-end">
                  <div
                    className={`max-w-[82%] sm:max-w-[75%] rounded-2xl px-4 py-2.5 text-[14.5px] leading-relaxed border ${
                      isDark ? "bg-white/[0.07] border-white/[0.08] text-slate-100" : "bg-slate-100 border-slate-200/70 text-slate-900"
                    }`}
                  >
                    {pendingPrompt}
                  </div>
                </div>
              )}

              <div className="flex items-center gap-3">
                <div
                  className={`w-7 h-7 rounded-full flex items-center justify-center shrink-0 ${
                    isDark ? "bg-white/[0.08]" : "bg-slate-100"
                  }`}
                >
                  <Sparkles className="w-3.5 h-3.5" style={{ color: themeAccent }} />
                </div>
                <AiStatus
                  state={aiStatusState}
                  label={aiStatusLabel}
                  detail={aiStatusDetail}
                  timer
                  shimmer
                  className={isDark ? "text-slate-300" : "text-slate-600"}
                />
              </div>
            </div>
          )}

          <div ref={messagesEndRef} />
        </div>
      </div>

      {/* Scroll to Bottom Button */}
      {showScrollBottom && messages.length > 0 && (
        <div className="absolute bottom-28 left-1/2 -translate-x-1/2 z-20">
          <button
            type="button"
            onClick={() => scrollToBottom("smooth")}
            className={`w-8 h-8 rounded-full shadow-lg border flex items-center justify-center transition-colors ${
              isDark
                ? "bg-[#2f2f2f] border-white/10 text-slate-200 hover:bg-[#3a3a3a]"
                : "bg-white border-slate-200 text-slate-700 hover:bg-slate-50"
            }`}
            title="Scroll to bottom"
          >
            <ArrowDown className="w-4 h-4" />
          </button>
        </div>
      )}

      {/* Minimalist Bottom Composer */}
      <div className="shrink-0 px-4 sm:px-6 pb-4 pt-2">
        <div className="max-w-3xl mx-auto space-y-2">
          {attachment && (
            <div
              className={`inline-flex items-center gap-2 px-3 py-1.5 rounded-xl border text-xs ${
                isDark
                  ? "bg-[#2f2f2f] border-white/10 text-slate-200"
                  : "bg-slate-100 border-slate-200 text-slate-800"
              }`}
            >
              {attachment.fileType === "image" ? (
                <ImageIcon className="w-3.5 h-3.5 shrink-0" style={{ color: themeAccent }} />
              ) : (
                <FileText className="w-3.5 h-3.5 shrink-0" style={{ color: themeAccent }} />
              )}
              <span className="truncate max-w-[200px]">{attachment.filename}</span>
              {attachment.uploadStatus === "uploading" && (
                <Loader2 className="w-3 h-3 animate-spin opacity-70" />
              )}
              <button
                type="button"
                onClick={() => setAttachment(null)}
                className="opacity-60 hover:opacity-100"
                title="Remove attachment"
              >
                <X className="w-3.5 h-3.5" />
              </button>
            </div>
          )}

          <PromptBox
            value={inputText}
            onValueChange={setInputText}
            onSubmit={(val, eff) => handleSend(val, eff)}
            status={isLoading ? "streaming" : "idle"}
            placeholder={
              attachment
                ? `Ask Amigo about ${attachment.filename}...`
                : "Message Amigo..."
            }
            efforts={[
              { id: "quick", label: "Quick" },
              { id: "think", label: "Reason", color: "#38bdf8" },
              { id: "deep", label: "Deep Research", color: "#818cf8" },
            ]}
            hint="Enter to send"
            disabled={isLoading}
            className={`w-full border transition-colors shadow-2xl ${
              isDark
                ? "bg-[#0e0e12] border-white/[0.11] text-white"
                : "bg-slate-50 border-slate-200 text-slate-900"
            }`}
            actions={
              <div className="flex items-center gap-1.5">
                <button
                  type="button"
                  onClick={() => fileInputRef.current?.click()}
                  className={`w-8 h-8 rounded-full flex items-center justify-center transition-colors ${
                    isDark
                      ? "text-slate-300 hover:text-white hover:bg-white/10"
                      : "text-slate-600 hover:text-black hover:bg-black/5"
                  }`}
                  title="Attach file or image"
                >
                  <Paperclip className="w-4 h-4" />
                </button>

                <button
                  type="button"
                  onClick={handleToggleMic}
                  disabled={isTranscribing}
                  className={`w-8 h-8 rounded-full flex items-center justify-center transition-colors ${
                    isListening
                      ? "bg-rose-500 text-white"
                      : isDark
                      ? "text-slate-300 hover:text-white hover:bg-white/10"
                      : "text-slate-600 hover:text-black hover:bg-black/5"
                  }`}
                  title={
                    isTranscribing
                      ? "Transcribing with Faster-Whisper..."
                      : isListening
                      ? "Stop recording"
                      : "Voice dictation (Faster-Whisper)"
                  }
                >
                  {isTranscribing ? (
                    <Loader2 className="w-4 h-4 animate-spin" />
                  ) : isListening ? (
                    <Square className="w-3.5 h-3.5 fill-white" />
                  ) : (
                    <Mic className="w-4 h-4" />
                  )}
                </button>
              </div>
            }
          />
        </div>
      </div>
    </div>
  );
};
