import React, {
  useState,
  useEffect,
  useRef,
  useMemo,
  useCallback,
} from "react";
import { motion, AnimatePresence, useReducedMotion } from "motion/react";
import {
  MessageSquare,
  Mic,
  Square,
  Loader2,
  Volume2,
  VolumeX,
  Paperclip,
  X,
  FileText,
  Image as ImageIcon,
  ArrowDown,
  Trash2,
  AlertCircle,
  Check,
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
import { MOTION_DURATION, MOTION_EASE } from "../utils/motionConfig";
import {
  uploadFileToBackend,
  transcribeAudio,
  executeBackendAction,
} from "../services/assistantApi";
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
  /** Prefer per-turn boolean to avoid re-rendering every turn on speech toggle */
  isSpeaking?: boolean;
  isRetrying?: boolean;
  /** Backward-compatible optional props */
  speakingId?: string | null;
  retryingId?: string | null;
  isDark: boolean;
  theme: ColorTheme | ColorThemeDefinition;
  colorTheme?: ColorTheme;
  onToggleSpeak: (id: string, text: string) => void;
  onRetry: (prompt: string, entryId: string) => void;
}

const PROMPT_EFFORTS: PromptEffort[] = [
  { id: "quick", label: "Quick" },
  { id: "think", label: "Reason", color: "#38bdf8" },
  { id: "deep", label: "Deep Research", color: "#818cf8" },
];

const DEFAULT_SUGGESTIONS = [
  "Compare two options in a table",
  "Summarize an attached file",
  "Check today's weather",
  "Draft a structured study plan",
];

function withAlpha(color: string, alpha: number): string {
  const clamped = Math.max(0, Math.min(1, alpha));
  const trimmed = (color || "#38bdf8").trim();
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

function formatFileSize(bytes?: number): string {
  if (!bytes || bytes <= 0) return "";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

/**
 * Normalizes markdown line spacing while preserving fenced code blocks intact.
 */
export function normalizeMarkdown(raw: string): string {
  if (!raw) return "";
  const unified = raw.replace(/\r\n/g, "\n");
  const parts = unified.split(/(```[\s\S]*?```)/g);
  return parts
    .map((part) => {
      if (part.startsWith("```")) return part;
      let s = part.replace(/([^\n])\n(\s*(?:[-*+]|\d+\.)\s+)/g, "$1\n\n$2");
      s = s.replace(/([^\n])\n(#{1,6}\s)/g, "$1\n\n$2");
      return s;
    })
    .join("")
    .trim();
}

/**
 * Extracts GFM pipe tables into structured visualization segments while
 * ignoring pipes inside fenced code blocks.
 */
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
  let inFence = false;

  const flushText = () => {
    const txt = currentTextLines.join("\n").trim();
    if (txt) segments.push({ type: "text", text: txt });
    currentTextLines = [];
  };

  const parsePipeRow = (row: string): string[] => {
    const trimmed = row.trim().replace(/^\|/, "").replace(/\|$/, "");
    return trimmed.split("|").map((c) => c.trim());
  };

  const isDivider = (ln: string) =>
    /^\s*\|?\s*:?-{2,}:?\s*\|\s*:?-{2,}:?[\s\-:|]*$/.test(ln);

  const flushTable = () => {
    if (tableLines.length >= 2) {
      const sepIdx = tableLines.findIndex(isDivider);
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
          const rawMarkdown = tableLines.slice(sepIdx - 1).join("\n");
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
    const trimmed = line.trim();

    if (/^```/.test(trimmed)) {
      if (inTable) flushTable();
      inFence = !inFence;
      currentTextLines.push(line);
      continue;
    }

    if (inFence) {
      currentTextLines.push(line);
      continue;
    }

    const isPipeLine =
      trimmed.startsWith("|") ||
      (line.includes("|") && trimmed.endsWith("|")) ||
      (line.split("|").length >= 3 && !trimmed.includes("||"));

    if (isPipeLine || isDivider(line)) {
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

export const ChatTurnItem: React.FC<ChatTurnItemProps> = React.memo(
  ({
    entry,
    isLatest,
    isSpeaking: isSpeakingProp,
    isRetrying: isRetryingProp,
    speakingId,
    retryingId,
    isDark,
    theme,
    colorTheme,
    onToggleSpeak,
    onRetry,
  }) => {
    const rawReply =
      entry.response?.executionSummary?.details ||
      entry.response?.speechReply ||
      "";
    const isError =
      entry.status === "error" ||
      entry.response?.executionSummary?.status === "error";
    const isSpeaking =
      isSpeakingProp !== undefined ? isSpeakingProp : speakingId === entry.id;
    const isRetrying =
      isRetryingProp !== undefined ? isRetryingProp : retryingId === entry.id;

    const { segments, hasTable } = useMemo(
      () => extractTables(rawReply),
      [rawReply]
    );
    const normalizedText = useMemo(
      () => (hasTable ? "" : normalizeMarkdown(rawReply)),
      [rawReply, hasTable]
    );

    const themeAccent =
      typeof theme === "string"
        ? COLOR_THEMES[theme]?.accent || "#38bdf8"
        : theme.accent || theme.primary || "#38bdf8";

    const themeNameForCard: ColorTheme =
      colorTheme ??
      (typeof theme === "string" ? (theme as ColorTheme) : "beams");

    const handleRetryClick = useCallback(() => {
      sfx.playClick?.();
      onRetry(entry.prompt, entry.id);
    }, [entry.prompt, entry.id, onRetry]);

    const handleCopyClick = useCallback(() => {
      sfx.playClick?.();
    }, []);

    const handleExecuteAction = useCallback(async (card: any) => {
      await executeBackendAction(card);
      sfx.playSuccess?.();
    }, []);

    const handleSpeakClick = useCallback(() => {
      sfx.playClick?.();
      onToggleSpeak(entry.id, rawReply);
    }, [entry.id, rawReply, onToggleSpeak]);

    const prefersReducedMotion = useReducedMotion();

    return (
      <motion.div
        initial={prefersReducedMotion ? { opacity: 0 } : { opacity: 0, y: 8 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ duration: MOTION_DURATION.control, ease: MOTION_EASE.snappy }}
        className="group space-y-4"
        style={
          isLatest
            ? undefined
            : { contentVisibility: "auto", containIntrinsicSize: "auto 140px" }
        }
      >
        {/* User Turn */}
        {entry.prompt && (
          <div className="flex justify-end">
            <div
              className={`max-w-[84%] sm:max-w-[76%] rounded-2xl rounded-tr-md px-4 py-2.5 text-[14.5px] leading-relaxed break-words border shadow-xs ${
                isDark
                  ? "bg-gradient-to-br from-white/[0.09] to-white/[0.05] border-white/[0.1] text-slate-100"
                  : "bg-slate-100/95 border-slate-200/80 text-slate-900"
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
              className="w-7 h-7 rounded-full flex items-center justify-center shrink-0 mt-0.5 border"
              style={{
                backgroundColor: "var(--surface-control)",
                borderColor: "var(--border-subtle)",
              }}
            >
              <span
                className={`w-2 h-2 rounded-full ${isRetrying ? "animate-ping" : ""}`}
                style={{ backgroundColor: "var(--accent)" }}
              />
            </div>

            <div className="min-w-0 flex-1 space-y-2.5">
              {isError ? (
                <div
                  className={`rounded-xl px-4 py-3 text-sm border flex items-start gap-2.5 ${
                    isDark
                      ? "bg-rose-500/10 border-rose-500/25 text-rose-200"
                      : "bg-rose-50 border-rose-200 text-rose-800"
                  }`}
                >
                  <AlertCircle className="w-4 h-4 shrink-0 mt-0.5 text-rose-400" />
                  <span className="min-w-0 break-words">{rawReply}</span>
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
                        onRetry={handleRetryClick}
                        onCopy={handleCopyClick}
                      />
                    )
                  )}
                </div>
              ) : (
                <StreamingResponse
                  text={normalizedText}
                  status="done"
                  ink={themeAccent}
                  onRetry={handleRetryClick}
                  onCopy={handleCopyClick}
                />
              )}

              {entry.response?.actionCards &&
                entry.response.actionCards.length > 0 && (
                  <div className="pt-1">
                    <ActionCardDeck
                      cards={entry.response.actionCards}
                      colorTheme={themeNameForCard}
                      isDark={isDark}
                      compact
                      onExecuteAction={handleExecuteAction}
                    />
                  </div>
                )}

              {/* Read-aloud toggle */}
              <div className="flex items-center gap-1 opacity-65 group-hover:opacity-100 focus-within:opacity-100 transition-opacity">
                <button
                  type="button"
                  onClick={handleSpeakClick}
                  className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg text-[11px] font-medium transition-colors cursor-pointer ${
                    isSpeaking
                      ? isDark
                        ? "bg-rose-500/15 text-rose-300"
                        : "bg-rose-50 text-rose-600"
                      : isDark
                        ? "text-slate-400 hover:text-slate-100 hover:bg-white/[0.06]"
                        : "text-slate-500 hover:text-slate-900 hover:bg-slate-100"
                  }`}
                  title={isSpeaking ? "Stop speaking" : "Read aloud"}
                >
                  {isSpeaking ? (
                    <>
                      <VolumeX className="w-3.5 h-3.5" />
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
      </motion.div>
    );
  }
);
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
  suggestedPrompts?: string[];
}

export function getTimeGreeting(userName?: string): {
  headline: string;
  subtitle: string;
} {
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

export const ChatWorkspace: React.FC<ChatWorkspaceProps> = React.memo(
  ({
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
    suggestedPrompts,
  }) => {
    const prefersReducedMotion = useReducedMotion();
    const theme =
      COLOR_THEMES[colorTheme] || COLOR_THEMES.beams;
    const themeAccent = theme.accent || theme.primary || "#38bdf8";

    const [inputText, setInputText] = useState("");
    const [attachment, setAttachment] = useState<AttachmentItem | null>(null);
    const [isUploading, setIsUploading] = useState(false);
    const [speakingId, setSpeakingId] = useState<string | null>(null);
    const [retryingId, setRetryingId] = useState<string | null>(null);
    const [pendingPrompt, setPendingPrompt] = useState<string>("");
    const [showScrollBottom, setShowScrollBottom] = useState(false);
    const [confirmClear, setConfirmClear] = useState(false);
    const [isDraggingOver, setIsDraggingOver] = useState(false);

    // Faster-Whisper multilingual mic recording state
    const [isListening, setIsListening] = useState(false);
    const [isTranscribing, setIsTranscribing] = useState(false);

    const mediaRecorderRef = useRef<MediaRecorder | null>(null);
    const mediaStreamRef = useRef<MediaStream | null>(null);
    const audioChunksRef = useRef<BlobPart[]>([]);
    const discardRecordingRef = useRef(false);
    const mountedRef = useRef(true);
    const uploadIdRef = useRef<string | null>(null);
    const attachmentRef = useRef<AttachmentItem | null>(null);
    const confirmTimerRef = useRef<number | null>(null);

    const scrollContainerRef = useRef<HTMLDivElement>(null);
    const messagesEndRef = useRef<HTMLDivElement>(null);
    const fileInputRef = useRef<HTMLInputElement>(null);
    const scrollRafRef = useRef<number | null>(null);
    const isNearBottomRef = useRef(true);
    const dragDepthRef = useRef(0);
    const prevHistoryLenRef = useRef(history.length);

    useEffect(() => {
      attachmentRef.current = attachment;
    }, [attachment]);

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

    const scrollToBottom = useCallback(
      (behavior: ScrollBehavior = "smooth") => {
        messagesEndRef.current?.scrollIntoView({
          behavior: prefersReducedMotion ? "auto" : behavior,
          block: "end",
        });
      },
      [prefersReducedMotion]
    );

    // Auto-scroll only when already near bottom or when a fresh prompt is submitted
    useEffect(() => {
      if (messages.length === 0) {
        setShowScrollBottom(false);
        isNearBottomRef.current = true;
        return;
      }
      if (isNearBottomRef.current || Boolean(pendingPrompt)) {
        scrollToBottom(messages.length <= 1 ? "auto" : "smooth");
      }
    }, [messages.length, pendingPrompt, isLoading, scrollToBottom]);

    const handleScroll = useCallback(() => {
      if (scrollRafRef.current !== null) return;
      scrollRafRef.current = requestAnimationFrame(() => {
        scrollRafRef.current = null;
        const el = scrollContainerRef.current;
        if (!el) return;
        const distFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
        isNearBottomRef.current = distFromBottom < 120;
        const shouldShow = distFromBottom > 200;
        setShowScrollBottom((prev) => (prev === shouldShow ? prev : shouldShow));
      });
    }, []);

    // Keep speakingId synchronized if browser speech synthesis finishes naturally
    useEffect(() => {
      if (!speakingId || typeof window === "undefined" || !window.speechSynthesis) {
        return;
      }
      const id = window.setInterval(() => {
        if (!window.speechSynthesis.speaking && !window.speechSynthesis.pending) {
          setSpeakingId(null);
        }
      }, 600);
      return () => window.clearInterval(id);
    }, [speakingId]);

    const stopMicResources = useCallback(() => {
      try {
        if (
          mediaRecorderRef.current &&
          mediaRecorderRef.current.state !== "inactive"
        ) {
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
      mountedRef.current = true;
      return () => {
        mountedRef.current = false;
        discardRecordingRef.current = true;
        stopMicResources();
        if (scrollRafRef.current !== null) cancelAnimationFrame(scrollRafRef.current);
        if (confirmTimerRef.current !== null) window.clearTimeout(confirmTimerRef.current);
        if (attachmentRef.current?.previewUrl) {
          try {
            URL.revokeObjectURL(attachmentRef.current.previewUrl);
          } catch {}
        }
        try {
          window.speechSynthesis?.cancel();
        } catch {}
      };
    }, [stopMicResources]);

    const clearLocalAttachment = useCallback((revokePreview = true) => {
      uploadIdRef.current = null;
      if (revokePreview && attachmentRef.current?.previewUrl) {
        try {
          URL.revokeObjectURL(attachmentRef.current.previewUrl);
        } catch {}
      }
      setAttachment(null);
      setIsUploading(false);
    }, []);

    const processSelectedFile = useCallback(async (file: File) => {
      if (!file) return;
      sfx.playClick?.();

      if (attachmentRef.current?.previewUrl) {
        try {
          URL.revokeObjectURL(attachmentRef.current.previewUrl);
        } catch {}
      }

      const id = `attach-${Date.now()}`;
      uploadIdRef.current = id;
      const isImg = file.type.startsWith("image/");
      let previewUrl: string | undefined;
      if (isImg) {
        try {
          previewUrl = URL.createObjectURL(file);
        } catch {}
      }

      const item: AttachmentItem = {
        id,
        file,
        filename: file.name,
        fileType: isImg
          ? "image"
          : file.name.toLowerCase().endsWith(".pdf")
            ? "pdf"
            : "document",
        size: file.size,
        previewUrl,
        uploadStatus: "uploading",
      };

      setIsUploading(true);
      setAttachment(item);

      try {
        const res = await uploadFileToBackend(file);
        if (!mountedRef.current || uploadIdRef.current !== id) return;
        if (res.success) {
          setAttachment((prev) =>
            prev && prev.id === id
              ? {
                  ...prev,
                  uploadStatus: "success",
                  filepath: res.filepath,
                  extractedPreview: res.extractedPreview,
                  fileType: res.fileType || prev.fileType,
                }
              : prev
          );
        } else {
          setAttachment((prev) =>
            prev && prev.id === id
              ? { ...prev, uploadStatus: "error", error: res.error || "Upload failed" }
              : prev
          );
        }
      } catch (err: any) {
        if (!mountedRef.current || uploadIdRef.current !== id) return;
        setAttachment((prev) =>
          prev && prev.id === id
            ? {
                ...prev,
                uploadStatus: "error",
                error: err?.message || "Upload failed",
              }
            : prev
        );
      } finally {
        if (mountedRef.current && uploadIdRef.current === id) {
          setIsUploading(false);
        }
      }
    }, []);

    const handleFileSelect = useCallback(
      (e: React.ChangeEvent<HTMLInputElement>) => {
        const file = e.target.files?.[0];
        e.target.value = "";
        if (file) processSelectedFile(file);
      },
      [processSelectedFile]
    );

    const handleToggleMic = useCallback(async () => {
      sfx.playClick?.();
      if (isListening) {
        discardRecordingRef.current = false;
        setIsListening(false);
        try {
          if (
            mediaRecorderRef.current &&
            mediaRecorderRef.current.state !== "inactive"
          ) {
            mediaRecorderRef.current.stop();
          }
        } catch {}
        return;
      }

      if (!navigator.mediaDevices?.getUserMedia) return;

      try {
        discardRecordingRef.current = false;
        const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
        if (!mountedRef.current) {
          stream.getTracks().forEach((t) => t.stop());
          return;
        }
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

          if (discardRecordingRef.current || !mountedRef.current) return;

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
            if (clean && mountedRef.current) {
              setInputText((prev) => (prev ? `${prev.trim()} ${clean}` : clean));
            }
          } catch (err) {
            console.warn("Chat dictation transcription failed:", err);
          } finally {
            if (mountedRef.current) setIsTranscribing(false);
          }
        };

        mediaRecorderRef.current = recorder;
        recorder.start(250);
        setIsListening(true);
      } catch (err) {
        console.warn("Microphone access denied:", err);
        stopMicResources();
        if (mountedRef.current) setIsListening(false);
      }
    }, [isListening, backendConfig, stopMicResources]);

    const handleSend = useCallback(
      (overrideText?: string, overrideEffort?: PromptEffort) => {
        const raw = (overrideText ?? inputText).trim();
        const activeAtt = attachmentRef.current;
        if (!raw && !activeAtt) return;
        if (isLoading || isUploading || activeAtt?.uploadStatus === "error") return;

        const activeEffId = overrideEffort?.id ?? "quick";
        let finalPrompt = raw || `Analyze attached file: ${activeAtt?.filename}`;
        if (activeEffId === "think") finalPrompt = `[Reason deeply] ${finalPrompt}`;
        else if (activeEffId === "deep")
          finalPrompt = `[Deep Research] ${finalPrompt}`;

        sfx.playClick?.();
        isNearBottomRef.current = true;
        setPendingPrompt(raw || activeAtt?.filename || "Processing...");
        setInputText("");
        const sentAtt = activeAtt ?? undefined;
        // Hand off attachment without revoking its preview URL
        clearLocalAttachment(false);
        onProcessCommand(finalPrompt, sentAtt);
      },
      [inputText, isLoading, isUploading, clearLocalAttachment, onProcessCommand]
    );

    const handleToggleSpeak = useCallback(
      (id: string, text: string) => {
        if (speakingId === id) {
          try {
            window.speechSynthesis?.cancel();
          } catch {}
          setSpeakingId(null);
          return;
        }
        try {
          window.speechSynthesis?.cancel();
        } catch {}
        setSpeakingId(id);
        speakText(text);
      },
      [speakingId]
    );

    const handleRetry = useCallback(
      (prompt: string, entryId: string) => {
        if (!prompt || isLoading) return;
        isNearBottomRef.current = true;
        setRetryingId(entryId);
        setPendingPrompt(prompt);
        onProcessCommand(prompt);
      },
      [isLoading, onProcessCommand]
    );

    const handleClearClick = useCallback(() => {
      sfx.playClick?.();
      if (!confirmClear) {
        setConfirmClear(true);
        if (confirmTimerRef.current !== null) window.clearTimeout(confirmTimerRef.current);
        confirmTimerRef.current = window.setTimeout(() => setConfirmClear(false), 3200);
        return;
      }
      if (confirmTimerRef.current !== null) window.clearTimeout(confirmTimerRef.current);
      setConfirmClear(false);
      onClearHistory();
    }, [confirmClear, onClearHistory]);

    const handleDragEnter = useCallback((e: React.DragEvent) => {
      e.preventDefault();
      dragDepthRef.current += 1;
      if (e.dataTransfer?.types?.includes("Files")) {
        setIsDraggingOver(true);
      }
    }, []);

    const handleDragOver = useCallback((e: React.DragEvent) => {
      e.preventDefault();
    }, []);

    const handleDragLeave = useCallback((e: React.DragEvent) => {
      e.preventDefault();
      dragDepthRef.current = Math.max(0, dragDepthRef.current - 1);
      if (dragDepthRef.current === 0) setIsDraggingOver(false);
    }, []);

    const handleDrop = useCallback(
      (e: React.DragEvent) => {
        e.preventDefault();
        dragDepthRef.current = 0;
        setIsDraggingOver(false);
        const file = e.dataTransfer?.files?.[0];
        if (file) processSelectedFile(file);
      },
      [processSelectedFile]
    );

    const handlePaste = useCallback(
      (e: React.ClipboardEvent) => {
        const files = e.clipboardData?.files;
        if (files && files.length > 0) {
          const file = files[0];
          if (file && file.size > 0) {
            e.preventDefault();
            processSelectedFile(file);
          }
        }
      },
      [processSelectedFile]
    );

    const greeting = useMemo(() => getTimeGreeting(userName), [userName]);
    const suggestions =
      suggestedPrompts && suggestedPrompts.length > 0
        ? suggestedPrompts
        : DEFAULT_SUGGESTIONS;

    const aiStatusState: AiStatusState =
      assistantState === "working" ? "analyzing" : "thinking";
    const aiStatusLabel = liveParams?.label ? String(liveParams.label) : undefined;
    const aiStatusDetail = liveParams?.detail ? String(liveParams.detail) : undefined;

    return (
      <div
        onDragEnter={handleDragEnter}
        onDragOver={handleDragOver}
        onDragLeave={handleDragLeave}
        onDrop={handleDrop}
        onPaste={handlePaste}
        className={`relative flex-1 w-full min-h-0 flex flex-col bg-[var(--surface-canvas)] transition-colors duration-200 ${
          isDark ? "text-zinc-100" : "text-zinc-900"
        }`}
        style={
          isDark
            ? {
                backgroundImage: `radial-gradient(ellipse 72% 42% at 50% 0%, ${withAlpha(
                  themeAccent,
                  0.1
                )} 0%, transparent 72%)`,
              }
            : {
                backgroundImage: `radial-gradient(ellipse 72% 38% at 50% 0%, ${withAlpha(
                  themeAccent,
                  0.06
                )} 0%, transparent 72%)`,
              }
        }
      >
        {/* Drag-and-drop overlay */}
        <AnimatePresence>
          {isDraggingOver && (
            <motion.div
              initial={{ opacity: 0 }}
              animate={{ opacity: 1 }}
              exit={{ opacity: 0 }}
              transition={{ duration: 0.14 }}
              className="pointer-events-none absolute inset-3 z-40 rounded-2xl border-2 border-dashed flex items-center justify-center backdrop-blur-xs"
              style={{
                borderColor: withAlpha(themeAccent, 0.75),
                backgroundColor: isDark
                  ? "rgba(5, 5, 7, 0.65)"
                  : "rgba(255, 255, 255, 0.72)",
              }}
            >
              <div className="flex items-center gap-2 rounded-full px-4 py-2 text-xs font-semibold shadow-lg border bg-black/80 text-white border-white/15">
                <Paperclip className="w-3.5 h-3.5" style={{ color: themeAccent }} />
                <span>Drop file or image to attach</span>
              </div>
            </motion.div>
          )}
        </AnimatePresence>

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
          <div className="max-w-3xl mx-auto space-y-6 pb-8">
            <AnimatePresence initial={false}>
              {messages.length > 0 && (
                <motion.div
                  key="clear-chat-row"
                  initial={prefersReducedMotion ? { opacity: 0 } : { opacity: 0, y: -4 }}
                  animate={{ opacity: 1, y: 0 }}
                  exit={prefersReducedMotion ? { opacity: 0 } : { opacity: 0, y: -4 }}
                  transition={{ duration: MOTION_DURATION.micro, ease: MOTION_EASE.snappy }}
                  className="flex justify-end"
                >
                  <button
                    type="button"
                    onClick={handleClearClick}
                    className={`text-[11px] font-medium flex items-center gap-1.5 px-2.5 py-1 rounded-lg border transition-colors active:scale-[0.96] cursor-pointer ${
                      confirmClear
                        ? "bg-rose-500/15 border-rose-500/35 text-rose-400 hover:bg-rose-500/25"
                        : isDark
                          ? "border-transparent text-slate-500 hover:text-slate-200 hover:bg-white/[0.06]"
                          : "border-transparent text-slate-400 hover:text-slate-800 hover:bg-slate-100"
                    }`}
                  >
                    <Trash2 className="w-3 h-3" />
                    <span>{confirmClear ? "Confirm clear?" : "Clear chat"}</span>
                  </button>
                </motion.div>
              )}
            </AnimatePresence>

            {/* Empty State */}
            <AnimatePresence mode="wait" initial={false}>
              {messages.length === 0 && !isLoading && !pendingPrompt && (
                <motion.div
                  key="chat-empty-state"
                  initial={prefersReducedMotion ? { opacity: 0 } : { opacity: 0, y: 10, scale: 0.985 }}
                  animate={{ opacity: 1, y: 0, scale: 1 }}
                  exit={prefersReducedMotion ? { opacity: 0 } : { opacity: 0, y: -6, scale: 0.985 }}
                  transition={{ duration: MOTION_DURATION.control, ease: MOTION_EASE.snappy }}
                  className="py-14 flex flex-col items-center justify-center text-center space-y-5"
                >
                  <div className="relative">
                    <div
                      className="absolute -inset-4 rounded-full opacity-55 pointer-events-none blur-md"
                      style={{
                        background: `radial-gradient(circle, ${withAlpha(
                          themeAccent,
                          0.32
                        )} 0%, transparent 70%)`,
                      }}
                    />
                    <div
                      className="relative w-12 h-12 rounded-2xl flex items-center justify-center border"
                      style={{
                        backgroundColor: "var(--surface-elevated)",
                        borderColor: "var(--border-subtle)",
                      }}
                    >
                      <MessageSquare className="w-5 h-5" style={{ color: "var(--accent)" }} strokeWidth={1.75} />
                    </div>
                  </div>
                  <div className="space-y-1.5">
                    <h2 className="text-2xl sm:text-3xl font-semibold tracking-[-0.02em]">
                      {greeting.headline}
                    </h2>
                    <p
                      className={`text-sm ${
                        isDark ? "text-slate-400" : "text-slate-500"
                      }`}
                    >
                      {greeting.subtitle}
                    </p>
                  </div>
                  <div className="flex flex-wrap items-center justify-center gap-2 max-w-lg pt-1">
                    {suggestions.map((suggestion) => (
                      <button
                        key={suggestion}
                        type="button"
                        onClick={() => handleSend(suggestion)}
                        className={`px-3.5 py-1.5 rounded-full text-xs font-medium border transition-all cursor-pointer active:scale-[0.96] ${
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
            </AnimatePresence>

            {/* Thread Messages */}
            {messages.map((entry, idx) => (
              <ChatTurnItem
                key={entry.id}
                entry={entry}
                isLatest={idx === messages.length - 1}
                isLoading={isLoading}
                isSpeaking={speakingId === entry.id}
                isRetrying={retryingId === entry.id}
                isDark={isDark}
                theme={theme}
                colorTheme={colorTheme}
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
                      className={`max-w-[84%] sm:max-w-[76%] rounded-2xl rounded-tr-md px-4 py-2.5 text-[14.5px] leading-relaxed border ${
                        isDark
                          ? "bg-white/[0.07] border-white/[0.09] text-slate-100"
                          : "bg-slate-100 border-slate-200/75 text-slate-900"
                      }`}
                    >
                      {pendingPrompt}
                    </div>
                  </div>
                )}

                <div className="flex items-center gap-3">
                  <div
                    className="w-7 h-7 rounded-full flex items-center justify-center shrink-0 border"
                    style={{
                      backgroundColor: "var(--surface-control)",
                      borderColor: "var(--border-subtle)",
                    }}
                  >
                    <span
                      className="w-2 h-2 rounded-full animate-pulse"
                      style={{ backgroundColor: "var(--accent)" }}
                    />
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

        {/* Floating Scroll to Bottom Button */}
        <AnimatePresence>
          {showScrollBottom && messages.length > 0 && (
            <motion.div
              initial={prefersReducedMotion ? { opacity: 0 } : { opacity: 0, y: 8, scale: 0.9 }}
              animate={{ opacity: 1, y: 0, scale: 1 }}
              exit={prefersReducedMotion ? { opacity: 0 } : { opacity: 0, y: 8, scale: 0.9 }}
              transition={{ duration: 0.16 }}
              className="absolute bottom-28 left-1/2 -translate-x-1/2 z-20"
            >
              <button
                type="button"
                onClick={() => {
                  isNearBottomRef.current = true;
                  scrollToBottom("smooth");
                }}
                aria-label="Scroll to latest message"
                className={`w-9 h-9 rounded-full shadow-lg border backdrop-blur-md flex items-center justify-center transition-colors cursor-pointer ${
                  isDark
                    ? "bg-[#1c1c22]/90 border-white/15 text-slate-200 hover:bg-[#2a2a33]"
                    : "bg-white/95 border-slate-200 text-slate-700 hover:bg-slate-50"
                }`}
                title="Scroll to bottom"
              >
                <ArrowDown className="w-4 h-4" />
              </button>
            </motion.div>
          )}
        </AnimatePresence>

        {/* Bottom Composer */}
        <div
          className="shrink-0 px-4 sm:px-6 pb-4 pt-2 border-t transition-colors duration-200"
          style={{
            borderColor: "var(--border-subtle)",
            backgroundColor: "var(--surface-canvas)",
          }}
        >
          <div className="max-w-3xl mx-auto space-y-2">
            {/* Attachment / Dictation Status Row */}
            <AnimatePresence>
              {(attachment || isListening || isTranscribing) && (
                <motion.div
                  initial={prefersReducedMotion ? { opacity: 0 } : { opacity: 0, y: 6 }}
                  animate={{ opacity: 1, y: 0 }}
                  exit={prefersReducedMotion ? { opacity: 0 } : { opacity: 0, y: 6 }}
                  transition={{ duration: 0.15 }}
                  className="flex flex-wrap items-center gap-2"
                >
                  {attachment && (
                    <div
                      className={`inline-flex items-center gap-2 px-2.5 py-1.5 rounded-xl border text-xs ${
                        attachment.uploadStatus === "error"
                          ? isDark
                            ? "bg-rose-950/50 border-rose-500/35 text-rose-200"
                            : "bg-rose-50 border-rose-200 text-rose-700"
                          : isDark
                            ? "bg-white/[0.06] border-white/12 text-slate-200"
                            : "bg-slate-100 border-slate-200 text-slate-800"
                      }`}
                    >
                      {attachment.fileType === "image" && attachment.previewUrl ? (
                        <img
                          src={attachment.previewUrl}
                          alt={attachment.filename}
                          className="w-5 h-5 rounded object-cover shrink-0"
                        />
                      ) : attachment.fileType === "image" ? (
                        <ImageIcon
                          className="w-3.5 h-3.5 shrink-0"
                          style={{ color: themeAccent }}
                        />
                      ) : (
                        <FileText
                          className="w-3.5 h-3.5 shrink-0"
                          style={{ color: themeAccent }}
                        />
                      )}
                      <span className="truncate max-w-[190px] font-medium">
                        {attachment.filename}
                      </span>
                      {attachment.size ? (
                        <span className="text-[10.5px] opacity-60 tabular-nums">
                          {formatFileSize(attachment.size)}
                        </span>
                      ) : null}
                      {attachment.uploadStatus === "uploading" && (
                        <Loader2 className="w-3 h-3 animate-spin opacity-80" />
                      )}
                      {attachment.uploadStatus === "success" && (
                        <Check className="w-3 h-3 text-emerald-400" />
                      )}
                      {attachment.uploadStatus === "error" && (
                        <AlertCircle className="w-3 h-3 text-rose-400" />
                      )}
                      <button
                        type="button"
                        onClick={() => clearLocalAttachment(true)}
                        className="opacity-65 hover:opacity-100 cursor-pointer"
                        aria-label="Remove attachment"
                        title="Remove attachment"
                      >
                        <X className="w-3.5 h-3.5" />
                      </button>
                    </div>
                  )}

                  {(isListening || isTranscribing) && (
                    <div
                      className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full border text-[11px] font-medium ${
                        isListening
                          ? "bg-rose-500/15 border-rose-500/30 text-rose-400"
                          : isDark
                            ? "bg-white/[0.06] border-white/10 text-slate-300"
                            : "bg-slate-100 border-slate-200 text-slate-600"
                      }`}
                    >
                      {isTranscribing ? (
                        <Loader2 className="w-3 h-3 animate-spin" />
                      ) : (
                        <span className="h-2 w-2 rounded-full bg-rose-500 animate-pulse" />
                      )}
                      <span>
                        {isTranscribing ? "Transcribing speech…" : "Recording voice…"}
                      </span>
                    </div>
                  )}
                </motion.div>
              )}
            </AnimatePresence>

            <PromptBox
              value={inputText}
              onValueChange={setInputText}
              onSubmit={handleSend}
              status={isLoading ? "streaming" : "idle"}
              placeholder={
                attachment
                  ? `Ask Amigo about ${attachment.filename}...`
                  : "Message Amigo..."
              }
              efforts={PROMPT_EFFORTS}
              hint="Enter to send"
              disabled={isLoading || isUploading}
              className="w-full border transition-colors shadow-2xl bg-[var(--surface-control)] border-[var(--border-subtle)] focus-within:border-[var(--accent-border)] text-zinc-900 dark:text-zinc-100"
              actions={
                <div className="flex items-center gap-1.5">
                  <button
                    type="button"
                    onClick={() => fileInputRef.current?.click()}
                    disabled={isLoading || isUploading}
                    className={`w-8 h-8 rounded-full flex items-center justify-center transition-colors cursor-pointer disabled:opacity-40 ${
                      isDark
                        ? "text-slate-300 hover:text-white hover:bg-white/10"
                        : "text-slate-600 hover:text-black hover:bg-black/5"
                    }`}
                    aria-label="Attach file or image"
                    title="Attach file or image"
                  >
                    <Paperclip className="w-4 h-4" />
                  </button>

                  <button
                    type="button"
                    onClick={handleToggleMic}
                    disabled={isTranscribing || isLoading}
                    className={`w-8 h-8 rounded-full flex items-center justify-center transition-colors cursor-pointer disabled:opacity-40 ${
                      isListening
                        ? "bg-rose-500 text-white shadow-md"
                        : isDark
                          ? "text-slate-300 hover:text-white hover:bg-white/10"
                          : "text-slate-600 hover:text-black hover:bg-black/5"
                    }`}
                    aria-label={
                      isTranscribing
                        ? "Transcribing speech"
                        : isListening
                          ? "Stop recording"
                          : "Voice dictation"
                    }
                    title={
                      isTranscribing
                        ? "Transcribing..."
                        : isListening
                          ? "Stop recording"
                          : "Voice dictation"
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
  }
);
ChatWorkspace.displayName = "ChatWorkspace";