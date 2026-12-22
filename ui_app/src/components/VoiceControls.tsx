import React, { useState, useEffect, useRef, useCallback } from "react";
import { motion, AnimatePresence, useReducedMotion } from "motion/react";
import {
  Mic,
  ArrowUp,
  Loader2,
  Square,
  Plus,
  File as FileIcon,
  FileText,
  Image as ImageIcon,
  Folder,
  X,
  CheckCircle2,
  AlertCircle,
  FileCode,
  RefreshCw,
} from "lucide-react";
import { sfx } from "../utils/audio";
import { transcribeAudio, uploadFileToBackend } from "../services/assistantApi";
import { BackendConfig, ColorTheme, AttachmentItem } from "../types";
import { COLOR_THEMES } from "../data/presets";
import { audioBus } from "../utils/audioBus";
import { HaloSearchInput } from "@/components/ui/halo-search";

interface VoiceControlsProps {
  onProcessCommand: (prompt: string, attachment?: AttachmentItem) => void;
  isListening: boolean;
  onSetListening: (listening: boolean) => void;
  onAudioLevelChange?: (level: number) => void;
  onTranscriptChange?: (text: string) => void;
  onPromptFocusChange?: (engaged: boolean) => void;
  isDark: boolean;
  colorTheme?: ColorTheme;
  disabled?: boolean;
  backendConfig?: BackendConfig;
  isLoading?: boolean;
  loadingText?: string;
}

const IMAGE_EXTENSIONS = new Set([
  "png", "jpg", "jpeg", "webp", "gif", "bmp", "svg", "ico",
]);

const DOCUMENT_EXTENSIONS = new Set([
  "docx", "doc", "txt", "csv", "md", "json", "py", "xlsx", "xls", "pptx",
  "ppt", "rtf", "odt", "js", "ts", "jsx", "tsx", "html", "htm", "css",
  "scss", "yaml", "yml", "xml", "sql", "sh", "bat", "ps1", "log", "ini",
  "toml", "c", "cpp", "h", "java", "go", "rs", "php", "rb",
]);

function formatFileSize(bytes: number): string {
  if (!bytes || bytes <= 0) return "0 B";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function classifyFileType(
  file: File
): "pdf" | "image" | "document" | "generic" {
  const ext = file.name.split(".").pop()?.toLowerCase() || "";
  if (ext === "pdf" || file.type === "application/pdf") return "pdf";
  if (file.type.startsWith("image/") || IMAGE_EXTENSIONS.has(ext)) return "image";
  if (
    file.type.startsWith("text/") ||
    file.type.includes("json") ||
    file.type.includes("javascript") ||
    file.type.includes("typescript") ||
    file.type.includes("xml") ||
    file.type.includes("document") ||
    file.type.includes("sheet") ||
    file.type.includes("presentation") ||
    DOCUMENT_EXTENSIONS.has(ext)
  ) {
    return "document";
  }
  return "generic";
}

export const VoiceControls: React.FC<VoiceControlsProps> = React.memo(
  ({
    onProcessCommand,
    isListening,
    onSetListening,
    onAudioLevelChange,
    onTranscriptChange,
    onPromptFocusChange,
    isDark,
    colorTheme = "beams",
    disabled = false,
    backendConfig,
    isLoading = false,
    loadingText = "Searching...",
  }) => {
    const prefersReducedMotion = useReducedMotion();
    const [inputText, setInputText] = useState("");
    const [isTranscribing, setIsTranscribing] = useState(false);
    const [isSubmitting, setIsSubmitting] = useState(false);
    const [liveTranscript, setLiveTranscript] = useState("");
    const [attachment, setAttachment] = useState<AttachmentItem | null>(null);
    const [isMenuOpen, setIsMenuOpen] = useState(false);
    const [isDraggingOver, setIsDraggingOver] = useState(false);
    const dockFocusedRef = useRef(false);
    const dockHoveredRef = useRef(false);
    const emitPromptEngaged = useCallback(() => {
      onPromptFocusChange?.(dockFocusedRef.current || dockHoveredRef.current);
    }, [onPromptFocusChange]);

    const theme =
      COLOR_THEMES[colorTheme] || COLOR_THEMES.beams;

    const liveTranscriptRef = useRef("");
    const micAuraRef = useRef<HTMLSpanElement | null>(null);
    const smoothedLevelRef = useRef(0);
    const lastLevelEmitRef = useRef(0);
    const lastEmittedLevelRef = useRef(-1);

    const onProcessCommandRef = useRef(onProcessCommand);
    const onSetListeningRef = useRef(onSetListening);
    const onAudioLevelChangeRef = useRef(onAudioLevelChange);
    const onTranscriptChangeRef = useRef(onTranscriptChange);
    const backendConfigRef = useRef(backendConfig);
    const disabledRef = useRef(disabled);

    useEffect(() => {
      onProcessCommandRef.current = onProcessCommand;
    }, [onProcessCommand]);
    useEffect(() => {
      onSetListeningRef.current = onSetListening;
    }, [onSetListening]);
    useEffect(() => {
      onAudioLevelChangeRef.current = onAudioLevelChange;
    }, [onAudioLevelChange]);
    useEffect(() => {
      onTranscriptChangeRef.current = onTranscriptChange;
    }, [onTranscriptChange]);
    useEffect(() => {
      backendConfigRef.current = backendConfig;
    }, [backendConfig]);
    useEffect(() => {
      disabledRef.current = disabled;
    }, [disabled]);

    const discardOnStopRef = useRef(false);
    const recordingSessionIdRef = useRef(0);
    const attachmentRef = useRef<AttachmentItem | null>(null);
    const menuRef = useRef<HTMLDivElement | null>(null);
    const fileInputRef = useRef<HTMLInputElement | null>(null);
    const dragDepthRef = useRef(0);

    const mediaRecorderRef = useRef<MediaRecorder | null>(null);
    const audioChunksRef = useRef<Blob[]>([]);
    const audioContextRef = useRef<AudioContext | null>(null);
    const analyserRef = useRef<AnalyserNode | null>(null);
    const animFrameRef = useRef<number | null>(null);
    const streamRef = useRef<MediaStream | null>(null);
    const speechRecognitionRef = useRef<any>(null);
    const webSpeechActiveRef = useRef<boolean>(false);
    const isListeningRef = useRef(false);

    useEffect(() => {
      attachmentRef.current = attachment;
    }, [attachment]);

    useEffect(() => {
      if (!isLoading) setIsSubmitting(false);
    }, [isLoading]);

    // Audio-reactive mic halo with smooth lerp (zero React re-renders, no CSS fighting)
    useEffect(() => {
      if (!isListening || prefersReducedMotion) {
        smoothedLevelRef.current = 0;
        return;
      }
      return audioBus.subscribe((level) => {
        const el = micAuraRef.current;
        if (!el) return;
        const clamped = Math.min(Math.max(level, 0), 1);
        smoothedLevelRef.current += (clamped - smoothedLevelRef.current) * 0.32;
        const v = smoothedLevelRef.current;
        el.style.transform = `scale(${(1 + v * 0.62).toFixed(3)}) translateZ(0)`;
        el.style.opacity = `${(0.32 + v * 0.55).toFixed(3)}`;
      });
    }, [isListening, prefersReducedMotion]);

    const isAttachmentPending = Boolean(
      attachment &&
        (attachment.uploadStatus === "uploading" ||
          attachment.uploadStatus === "error")
    );

    const clearAttachment = useCallback((revokePreview = true) => {
      if (revokePreview && attachmentRef.current?.previewUrl) {
        try {
          URL.revokeObjectURL(attachmentRef.current.previewUrl);
        } catch {}
      }
      setAttachment(null);
    }, []);

    const openFileDialog = useCallback((accept: string) => {
      if (fileInputRef.current) {
        fileInputRef.current.accept = accept;
        fileInputRef.current.click();
      }
      setIsMenuOpen(false);
    }, []);

    // Close attachment menu on outside click or Escape key
    useEffect(() => {
      if (!isMenuOpen) return;
      const handleClickOutside = (e: MouseEvent) => {
        if (menuRef.current && !menuRef.current.contains(e.target as Node)) {
          setIsMenuOpen(false);
        }
      };
      const handleKeyDown = (e: KeyboardEvent) => {
        if (e.key === "Escape") setIsMenuOpen(false);
      };
      document.addEventListener("mousedown", handleClickOutside);
      document.addEventListener("keydown", handleKeyDown);
      return () => {
        document.removeEventListener("mousedown", handleClickOutside);
        document.removeEventListener("keydown", handleKeyDown);
      };
    }, [isMenuOpen]);

    const handleFileSelected = useCallback(async (file: File) => {
      setIsMenuOpen(false);
      if (!file) return;

      if (attachmentRef.current?.previewUrl) {
        try {
          URL.revokeObjectURL(attachmentRef.current.previewUrl);
        } catch {}
      }

      const fileType = classifyFileType(file);
      let previewUrl = "";
      if (fileType === "image") {
        try {
          previewUrl = URL.createObjectURL(file);
        } catch {}
      }

      const currentAttachmentId = `att-${Date.now()}`;
      const item: AttachmentItem = {
        id: currentAttachmentId,
        file,
        filename: file.name,
        fileType,
        size: file.size,
        previewUrl,
        uploadStatus: "uploading",
      };
      setAttachment(item);
      sfx.playClick?.();

      try {
        const res = await uploadFileToBackend(file);
        setAttachment((prev) =>
          prev && prev.id === currentAttachmentId
            ? res.success
              ? {
                  ...prev,
                  uploadStatus: "success",
                  filepath: res.filepath,
                  extractedPreview: res.extractedPreview,
                }
              : {
                  ...prev,
                  uploadStatus: "error",
                  error: res.error || "Upload failed",
                }
            : prev
        );
      } catch (err: any) {
        console.warn("Upload error:", err);
        setAttachment((prev) =>
          prev && prev.id === currentAttachmentId
            ? {
                ...prev,
                uploadStatus: "error",
                error: err?.message || "Upload failed",
              }
            : prev
        );
      }
    }, []);

    // Global paste listener using fresh ref
    const handleFileSelectedRef = useRef(handleFileSelected);
    useEffect(() => {
      handleFileSelectedRef.current = handleFileSelected;
    }, [handleFileSelected]);

    useEffect(() => {
      const onWindowPaste = (e: ClipboardEvent) => {
        if (disabledRef.current) return;
        const clipboardData = e.clipboardData;
        if (!clipboardData) return;

        const normalizePastedFile = (file: File): File => {
          if (!file.name || file.name === "image.png" || file.name === "blob") {
            const ext = file.type.split("/")[1] || "png";
            return new File([file], `pasted_image_${Date.now()}.${ext}`, {
              type: file.type,
            });
          }
          return file;
        };

        if (clipboardData.files && clipboardData.files.length > 0) {
          const file = clipboardData.files[0];
          if (
            file &&
            (file.type.startsWith("image/") ||
              file.name.endsWith(".pdf") ||
              file.size > 0)
          ) {
            e.preventDefault();
            handleFileSelectedRef.current(normalizePastedFile(file));
            return;
          }
        }

        if (clipboardData.items && clipboardData.items.length > 0) {
          for (let i = 0; i < clipboardData.items.length; i++) {
            const item = clipboardData.items[i];
            if (item.kind === "file") {
              const file = item.getAsFile();
              if (file) {
                e.preventDefault();
                handleFileSelectedRef.current(normalizePastedFile(file));
                return;
              }
            }
          }
        }
      };

      window.addEventListener("paste", onWindowPaste);
      return () => window.removeEventListener("paste", onWindowPaste);
    }, []);

    const handleDragEnter = useCallback((e: React.DragEvent) => {
      e.preventDefault();
      e.stopPropagation();
      dragDepthRef.current += 1;
      if (e.dataTransfer?.types?.includes("Files")) {
        setIsDraggingOver(true);
      }
    }, []);

    const handleDragOver = useCallback((e: React.DragEvent) => {
      e.preventDefault();
      e.stopPropagation();
    }, []);

    const handleDragLeave = useCallback((e: React.DragEvent) => {
      e.preventDefault();
      e.stopPropagation();
      dragDepthRef.current = Math.max(0, dragDepthRef.current - 1);
      if (dragDepthRef.current === 0) setIsDraggingOver(false);
    }, []);

    const handleDrop = useCallback(
      (e: React.DragEvent) => {
        e.preventDefault();
        e.stopPropagation();
        dragDepthRef.current = 0;
        setIsDraggingOver(false);
        if (e.dataTransfer.files && e.dataTransfer.files.length > 0) {
          handleFileSelected(e.dataTransfer.files[0]);
        }
      },
      [handleFileSelected]
    );

    const updateTranscript = useCallback((text: string) => {
      liveTranscriptRef.current = text;
      setLiveTranscript(text);
      onTranscriptChangeRef.current?.(text);
    }, []);

    const stopRecordingAndAnalysis = useCallback(() => {
      recordingSessionIdRef.current++;
      if (animFrameRef.current !== null) {
        cancelAnimationFrame(animFrameRef.current);
        animFrameRef.current = null;
      }
      audioBus.emit(0);
      onAudioLevelChangeRef.current?.(0);

      if (speechRecognitionRef.current) {
        try {
          speechRecognitionRef.current.stop();
        } catch {}
        speechRecognitionRef.current = null;
      }
      webSpeechActiveRef.current = false;

      if (
        mediaRecorderRef.current &&
        mediaRecorderRef.current.state !== "inactive"
      ) {
        try {
          mediaRecorderRef.current.stop();
        } catch {}
      }
      mediaRecorderRef.current = null;

      if (streamRef.current) {
        streamRef.current.getTracks().forEach((track) => track.stop());
        streamRef.current = null;
      }

      if (audioContextRef.current && audioContextRef.current.state !== "closed") {
        try {
          audioContextRef.current.close();
        } catch {}
        audioContextRef.current = null;
      }
      analyserRef.current = null;
    }, []);

    const startWebSpeechRecognition = useCallback(() => {
      if (backendConfigRef.current?.transcriptionEngine !== "web-speech") return;
      const SpeechRecognition =
        (window as any).SpeechRecognition ||
        (window as any).webkitSpeechRecognition;
      if (!SpeechRecognition) return;

      try {
        const recognition = new SpeechRecognition();
        recognition.continuous = true;
        recognition.interimResults = true;
        recognition.lang = "en-US";
        webSpeechActiveRef.current = false;

        recognition.onresult = (event: any) => {
          webSpeechActiveRef.current = true;
          let fullTranscript = "";
          for (let i = 0; i < event.results.length; ++i) {
            fullTranscript += event.results[i][0].transcript;
          }
          const current = fullTranscript.trim();
          if (current) updateTranscript(current);
        };

        recognition.onerror = (e: any) => {
          console.warn("Web Speech error:", e);
          webSpeechActiveRef.current = false;
          if (
            e.error === "network" ||
            e.error === "not-allowed" ||
            e.error === "service-not-allowed"
          ) {
            try {
              recognition.stop();
            } catch {}
            speechRecognitionRef.current = null;
          }
        };

        recognition.onend = () => {
          webSpeechActiveRef.current = false;
        };

        recognition.start();
        speechRecognitionRef.current = recognition;
      } catch (err) {
        console.warn("Could not start Web Speech:", err);
        webSpeechActiveRef.current = false;
        speechRecognitionRef.current = null;
      }
    }, [updateTranscript]);

    const startRecordingAndAnalysis = useCallback(async () => {
      discardOnStopRef.current = false;
      const sessionId = ++recordingSessionIdRef.current;

      try {
        if (!navigator.mediaDevices?.getUserMedia) {
          throw new Error("Microphone access is not supported by this browser.");
        }

        const stream = await navigator.mediaDevices.getUserMedia({
          audio: {
            echoCancellation: true,
            noiseSuppression: true,
            autoGainControl: true,
          },
        });

        if (
          sessionId !== recordingSessionIdRef.current ||
          !isListeningRef.current ||
          discardOnStopRef.current
        ) {
          stream.getTracks().forEach((track) => track.stop());
          return;
        }

        streamRef.current = stream;

        const AudioCtx =
          window.AudioContext || (window as any).webkitAudioContext;
        const audioCtx = new AudioCtx();
        if (audioCtx.state === "suspended") {
          try {
            await audioCtx.resume();
          } catch {}
        }
        audioContextRef.current = audioCtx;

        const source = audioCtx.createMediaStreamSource(stream);
        const analyser = audioCtx.createAnalyser();
        analyser.fftSize = 64;
        source.connect(analyser);
        analyserRef.current = analyser;

        const bufferLength = analyser.frequencyBinCount;
        const dataArray = new Uint8Array(bufferLength);

        const recordingStartTime = performance.now();
        let lastSpeechTime = recordingStartTime;
        let hasGenuineSpeech = false;
        let consecutiveSpeechFrames = 0;
        let totalVoicedFrames = 0;
        let noiseFloorSum = 0;
        let noiseFloorSamples = 0;
        let noiseFloor = 0.12;

        const checkVolume = () => {
          if (!analyserRef.current || sessionId !== recordingSessionIdRef.current) {
            return;
          }
          analyserRef.current.getByteFrequencyData(dataArray);

          let sum = 0;
          for (let i = 0; i < bufferLength; i++) sum += dataArray[i];
          const normalized = Math.min(1.0, sum / bufferLength / 120);

          // Full-speed zero-rerender bus emission
          audioBus.emit(normalized, dataArray);

          // Throttle React callback to ~15fps to prevent 60fps parent tree re-renders
          const now = performance.now();
          if (
            onAudioLevelChangeRef.current &&
            (now - lastLevelEmitRef.current > 65 ||
              Math.abs(normalized - lastEmittedLevelRef.current) > 0.08)
          ) {
            lastLevelEmitRef.current = now;
            lastEmittedLevelRef.current = normalized;
            onAudioLevelChangeRef.current(normalized);
          }

          let vocalSum = 0;
          const vocalBins = Math.min(5, bufferLength);
          for (let i = 0; i < vocalBins; i++) vocalSum += dataArray[i];
          const vocalNormalized = Math.min(1.0, vocalSum / vocalBins / 110);

          if (!hasGenuineSpeech && now - recordingStartTime < 800) {
            noiseFloorSum += vocalNormalized;
            noiseFloorSamples++;
            noiseFloor = noiseFloorSum / noiseFloorSamples;
          } else if (!hasGenuineSpeech) {
            noiseFloor = noiseFloor * 0.985 + vocalNormalized * 0.015;
          }

          const speechThreshold = Math.max(0.14, noiseFloor + 0.08);
          const hasWebSpeechText =
            webSpeechActiveRef.current &&
            liveTranscriptRef.current.trim().length > 0;

          if (vocalNormalized > speechThreshold || hasWebSpeechText) {
            consecutiveSpeechFrames++;
            totalVoicedFrames++;
            if (consecutiveSpeechFrames >= 6 || hasWebSpeechText) {
              hasGenuineSpeech = true;
              lastSpeechTime = now;
            }
          } else {
            consecutiveSpeechFrames = Math.max(0, consecutiveSpeechFrames - 2);
          }

          if (hasGenuineSpeech && now - lastSpeechTime > 3500) {
            onSetListeningRef.current(false);
            return;
          }

          if (now - recordingStartTime > 90000) {
            onSetListeningRef.current(false);
            return;
          }

          animFrameRef.current = requestAnimationFrame(checkVolume);
        };

        animFrameRef.current = requestAnimationFrame(checkVolume);

        const isWebSpeechConfigured =
          backendConfigRef.current?.transcriptionEngine === "web-speech";
        const SpeechRec =
          (window as any).SpeechRecognition ||
          (window as any).webkitSpeechRecognition;
        if (SpeechRec && isWebSpeechConfigured) {
          startWebSpeechRecognition();
        }

        audioChunksRef.current = [];
        let recorder: MediaRecorder;
        try {
          recorder = new MediaRecorder(stream, { mimeType: "audio/webm" });
        } catch {
          recorder = new MediaRecorder(stream);
        }

        recorder.ondataavailable = (e) => {
          if (e.data && e.data.size > 0) {
            audioChunksRef.current.push(e.data);
          }
        };

        recorder.onstop = async () => {
          // Guard against unmounts or superseded recording sessions
          if (
            discardOnStopRef.current ||
            recordingSessionIdRef.current > sessionId + 1
          ) {
            return;
          }

          const spoken = liveTranscriptRef.current.trim();
          const audioBlob = new Blob(audioChunksRef.current, {
            type: recorder.mimeType || "audio/webm",
          });

          const cfg = backendConfigRef.current;
          const processCommand = onProcessCommandRef.current;

          if ((!hasGenuineSpeech || totalVoicedFrames < 6) && !spoken) {
            updateTranscript("");
            return;
          }

          if (audioBlob.size > 0 && hasGenuineSpeech) {
            if (spoken && cfg?.transcriptionEngine === "web-speech") {
              processCommand(spoken);
              updateTranscript("");
              return;
            }

            setIsTranscribing(true);
            try {
              const text = await transcribeAudio(
                audioBlob,
                cfg?.transcriptionUrl,
                cfg?.apiKey
              );
              const finalText = (text && text.trim()) || spoken;
              const cleanText = finalText
                .replace(/^[.\s,?!-]+|[.\s,?!-]+$/g, "")
                .trim();
              if (cleanText.length >= 2 && !discardOnStopRef.current) {
                processCommand(cleanText);
              }
            } catch (err) {
              console.warn("Transcription error:", err);
              const cleanSpoken = spoken
                .replace(/^[.\s,?!-]+|[.\s,?!-]+$/g, "")
                .trim();
              if (cleanSpoken.length >= 2 && !discardOnStopRef.current) {
                processCommand(cleanSpoken);
              }
            } finally {
              setIsTranscribing(false);
              updateTranscript("");
            }
          } else if (spoken && hasGenuineSpeech && !discardOnStopRef.current) {
            const cleanSpoken = spoken
              .replace(/^[.\s,?!-]+|[.\s,?!-]+$/g, "")
              .trim();
            if (cleanSpoken.length >= 2) {
              processCommand(cleanSpoken);
            }
            updateTranscript("");
          } else {
            updateTranscript("");
          }
        };

        recorder.start(250);
        mediaRecorderRef.current = recorder;
      } catch (err) {
        console.warn("Microphone access error:", err);
        stopRecordingAndAnalysis();
        onSetListeningRef.current(false);
      }
    }, [startWebSpeechRecognition, stopRecordingAndAnalysis, updateTranscript]);

    // Clean up on unmount (reset discardOnStopRef on mount for React StrictMode)
    useEffect(() => {
      discardOnStopRef.current = false;
      return () => {
        discardOnStopRef.current = true;
        stopRecordingAndAnalysis();
        if (attachmentRef.current?.previewUrl) {
          try {
            URL.revokeObjectURL(attachmentRef.current.previewUrl);
          } catch {}
        }
      };
    }, [stopRecordingAndAnalysis]);

    // Synchronize recording state whenever isListening prop changes
    useEffect(() => {
      if (isListening && !isListeningRef.current) {
        isListeningRef.current = true;
        updateTranscript("");
        startRecordingAndAnalysis();
      } else if (!isListening && isListeningRef.current) {
        isListeningRef.current = false;
        stopRecordingAndAnalysis();
      }
    }, [
      isListening,
      startRecordingAndAnalysis,
      stopRecordingAndAnalysis,
      updateTranscript,
    ]);

    const handleToggleListening = useCallback(() => {
      if (disabled || isTranscribing) return;
      if (isListening) {
        sfx.playMicOff();
        onSetListening(false);
      } else {
        sfx.playMicOn();
        onSetListening(true);
      }
    }, [disabled, isTranscribing, isListening, onSetListening]);

    const handleSubmitText = useCallback(
      (e: React.FormEvent) => {
        e.preventDefault();
        const activeAtt = attachmentRef.current;
        if (
          disabled ||
          isListening ||
          isTranscribing ||
          isLoading ||
          isSubmitting ||
          isAttachmentPending
        ) {
          return;
        }
        const command = inputText.trim();
        if (!command && !activeAtt) return;

        sfx.playSubmit();
        const promptToSend =
          command || (activeAtt ? `Analyze ${activeAtt.filename}` : "");
        const currentAttachment = activeAtt || undefined;

        setIsSubmitting(true);
        setInputText("");
        // Do not revoke previewUrl when handing attachment off to chat history
        clearAttachment(false);
        try {
          onProcessCommandRef.current(promptToSend, currentAttachment);
        } catch {
          setInputText(command);
          if (currentAttachment) setAttachment(currentAttachment);
          setIsSubmitting(false);
        }
      },
      [
        disabled,
        isListening,
        isTranscribing,
        isLoading,
        isSubmitting,
        isAttachmentPending,
        inputText,
        clearAttachment,
      ]
    );

    const isSearching = Boolean(isLoading || isSubmitting || isTranscribing);
    const canSubmit =
      !disabled &&
      (Boolean(inputText.trim()) || Boolean(attachment)) &&
      !isListening &&
      !isTranscribing &&
      !isAttachmentPending;

    return (
      <div className="w-full max-w-2xl mx-auto flex flex-col items-center px-3 pb-[max(0.5rem,calc(env(safe-area-inset-bottom)+0.25rem))]">
        {/* Single unified hidden file input */}
        <input
          ref={fileInputRef}
          type="file"
          tabIndex={-1}
          aria-hidden="true"
          style={{ display: "none" }}
          className="hidden"
          onChange={(e) => {
            if (e.target.files && e.target.files[0]) {
              handleFileSelected(e.target.files[0]);
              e.target.value = "";
            }
          }}
        />

        {/* Attachment Preview Chip */}
        <AnimatePresence>
          {attachment && (
            <motion.div
              initial={prefersReducedMotion ? { opacity: 0 } : { opacity: 0, y: 8, scale: 0.96 }}
              animate={{ opacity: 1, y: 0, scale: 1 }}
              exit={prefersReducedMotion ? { opacity: 0 } : { opacity: 0, y: 6, scale: 0.96 }}
              transition={{ duration: 0.18 }}
              className={`mb-2 w-full flex items-center justify-between px-3 py-2 rounded-2xl backdrop-blur-xl border shadow-lg ${
                attachment.uploadStatus === "error"
                  ? isDark
                    ? "bg-rose-950/75 border-rose-500/35 text-rose-100"
                    : "bg-rose-50/95 border-rose-200 text-rose-900"
                  : isDark
                    ? "bg-[var(--surface-elevated)] border-white/[0.08] text-zinc-100"
                    : "bg-white/95 border-black/10 text-zinc-800"
              }`}
            >
              <div className="flex items-center space-x-2.5 min-w-0 flex-1">
                {attachment.fileType === "image" && attachment.previewUrl ? (
                  <div className="relative w-9 h-9 rounded-xl overflow-hidden border border-white/20 shrink-0 bg-black/20">
                    <img
                      src={attachment.previewUrl}
                      alt={attachment.filename}
                      className="w-full h-full object-cover"
                    />
                  </div>
                ) : attachment.fileType === "pdf" ? (
                  <div className="w-9 h-9 rounded-xl bg-rose-500/20 border border-rose-500/30 flex items-center justify-center shrink-0 text-rose-400">
                    <FileText className="w-5 h-5"/>
                  </div>
                ) : (
                  <div className="w-9 h-9 rounded-xl bg-indigo-500/20 border border-indigo-500/30 flex items-center justify-center shrink-0 text-indigo-400">
                    <FileCode className="w-5 h-5"/>
                  </div>
                )}

                <div className="min-w-0 flex-1 pr-2">
                  <p className="text-xs sm:text-sm font-medium truncate">
                    {attachment.filename}
                  </p>
                  <div className="flex items-center space-x-2 text-[11px] opacity-75">
                    <span className="tabular-nums">{formatFileSize(attachment.size)}</span>
                    <span>•</span>
                    {attachment.uploadStatus === "uploading" ? (
                      <span className="flex items-center space-x-1 text-amber-400 font-medium">
                        <Loader2 className="w-3 h-3 animate-spin"/>
                        <span>Indexing document...</span>
                      </span>
                    ) : attachment.uploadStatus === "success" ? (
                      <span className="flex items-center space-x-1 text-emerald-400 font-medium">
                        <CheckCircle2 className="w-3 h-3"/>
                        <span>Ready & Indexed</span>
                      </span>
                    ) : attachment.uploadStatus === "error" ? (
                      <span className="flex items-center space-x-1 text-rose-400 font-medium truncate">
                        <AlertCircle className="w-3 h-3 shrink-0"/>
                        <span className="truncate">
                          {attachment.error || "Upload failed"}
                        </span>
                      </span>
                    ) : (
                      <span>Ready</span>
                    )}
                  </div>
                </div>
              </div>

              <div className="flex items-center gap-1 shrink-0">
                {attachment.uploadStatus === "error" && attachment.file && (
                  <button
                    type="button"
                    onClick={() => handleFileSelected(attachment.file!)}
                    className={`p-1.5 rounded-full transition-colors cursor-pointer ${
                      isDark
                        ? "hover:bg-white/15 text-rose-300"
                        : "hover:bg-rose-100 text-rose-600"
                    }`}
                    aria-label="Retry upload"
                    title="Retry upload"
                  >
                    <RefreshCw className="w-3.5 h-3.5"/>
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => {
                    sfx.playClick?.();
                    clearAttachment(true);
                  }}
                  className={`p-1.5 rounded-full transition-transform hover:scale-110 active:scale-95 cursor-pointer ${
                    isDark
                      ? "hover:bg-white/15 text-slate-400 hover:text-white"
                      : "hover:bg-black/10 text-slate-500 hover:text-black"
                  }`}
                  aria-label="Remove attachment"
                  title="Remove attachment"
                >
                  <X className="w-4 h-4"/>
                </button>
              </div>
            </motion.div>
          )}
        </AnimatePresence>

        {/* Halo Search Input Capsule */}
        <form
          onSubmit={handleSubmitText}
          autoComplete="off"
          onDragEnter={handleDragEnter}
          onDragOver={handleDragOver}
          onDragLeave={handleDragLeave}
          onDrop={handleDrop}
          className={`relative w-full flex justify-center rounded-full transition-all duration-200 ${
            isDraggingOver
              ? "ring-2 ring-sky-400/80 ring-offset-2 ring-offset-transparent scale-[1.01]"
              : ""
          }`}
        >
          <AnimatePresence>
            {isDraggingOver && (
              <motion.div
                initial={{ opacity: 0, y: 4 }}
                animate={{ opacity: 1, y: 0 }}
                exit={{ opacity: 0, y: 4 }}
                transition={{ duration: 0.12 }}
                className="pointer-events-none absolute -top-9 left-1/2 -translate-x-1/2 px-3 py-1 rounded-full text-[11px] font-medium bg-sky-500 text-white shadow-lg"
              >
                Drop file to attach
              </motion.div>
            )}
          </AnimatePresence>

          <HaloSearchInput
            id="voice-text-input"
            name="amigo_search_query_prompt"
            value={isSearching ? "" : inputText}
            onChange={(e) => setInputText(e.target.value)}
            onClear={() => setInputText("")}
            onCancel={() => {
              setIsSubmitting(false);
              setIsTranscribing(false);
              if (isListening) {
                discardOnStopRef.current = true;
                onSetListening(false);
              }
            }}
            placeholder={
              attachment
                ? `Ask about ${attachment.filename}...`
                : "Ask anything or search..."
            }
            shortcutHint="Ctrl+K"
            onDockHoverChange={(hovered) => {
              dockHoveredRef.current = hovered;
              emitPromptEngaged();
            }}
            onFocusStateChange={(focused) => {
              dockFocusedRef.current = focused;
              emitPromptEngaged();
            }}
            isLoading={isSearching}
            loadingText={
              isTranscribing
                ? "Listening to your voice..."
                : loadingText || "Searching..."
            }
            isListening={isListening}
            listeningText={liveTranscript}
            disabled={disabled || isListening}
            className="w-full max-w-3xl"
            onFocus={() => {
              if (window.scrollY !== 0) window.scrollTo(0, 0);
            }}
            leftSlot={
              <div
                className="relative z-30 flex items-center shrink-0"
                ref={menuRef}
              >
                <AnimatePresence>
                  {isMenuOpen && (
                    <>
                      {/* Top Circle: Image / Photo */}
                      <motion.div
                        key="attach-img"
                        initial={{ opacity: 0, scale: 0.35, x: 0, y: 0 }}
                        animate={{ opacity: 1, scale: 1, x: 0, y: -54 }}
                        exit={{ opacity: 0, scale: 0.35, x: 0, y: 0 }}
                        transition={
                          prefersReducedMotion
                            ? { duration: 0.1 }
                            : { type: "spring", stiffness: 520, damping: 28, mass: 0.75 }
                        }
                        className="absolute top-0 left-0 w-9 h-9 pointer-events-auto"
                      >
                        <button
                          type="button"
                          onClick={() => {
                            sfx.playClick?.();
                            openFileDialog(
                              "image/*,.png,.jpg,.jpeg,.webp,.gif,.bmp,.svg,.ico"
                            );
                          }}
                          className={`w-9 h-9 rounded-full flex items-center justify-center transition-transform duration-150 hover:scale-105 active:scale-[0.96] focus:outline-none focus-visible:ring-2 cursor-pointer border shadow-lg ${
                            isDark
                              ? "border-white/[0.1] bg-[var(--surface-control)] text-sky-400 hover:bg-white/[0.08]"
                              : "border-black/[0.08] bg-white text-sky-600 hover:bg-sky-50"
                          }`}
                          title="Attach Image or Photo"
                          aria-label="Attach Image"
                        >
                          <ImageIcon className="w-4 h-4" strokeWidth={1.8} />
                        </button>
                      </motion.div>

                      {/* Left Circle: Document / PDF */}
                      <motion.div
                        key="attach-doc"
                        initial={{ opacity: 0, scale: 0.35, x: 0, y: 0 }}
                        animate={{ opacity: 1, scale: 1, x: -34, y: -28 }}
                        exit={{ opacity: 0, scale: 0.35, x: 0, y: 0 }}
                        transition={
                          prefersReducedMotion
                            ? { duration: 0.1 }
                            : {
                                type: "spring",
                                stiffness: 520,
                                damping: 28,
                                mass: 0.75,
                                delay: 0.02,
                              }
                        }
                        className="absolute top-0 left-0 w-9 h-9 pointer-events-auto"
                      >
                        <button
                          type="button"
                          onClick={() => {
                            sfx.playClick?.();
                            openFileDialog(
                              ".pdf,.docx,.doc,.txt,.csv,.md,.json,.py,.js,.ts,.tsx,.html,.css,.yaml,.yml,.xml,.sql,.xlsx,.xls,.pptx,.rtf,.odt"
                            );
                          }}
                          className={`w-9 h-9 rounded-full flex items-center justify-center transition-transform duration-150 hover:scale-105 active:scale-[0.96] focus:outline-none focus-visible:ring-2 cursor-pointer border shadow-lg ${
                            isDark
                              ? "border-white/[0.1] bg-[var(--surface-control)] text-rose-400 hover:bg-white/[0.08]"
                              : "border-black/[0.08] bg-white text-rose-600 hover:bg-rose-50"
                          }`}
                          title="Attach Document or PDF"
                          aria-label="Attach Document"
                        >
                          <FileIcon className="w-4 h-4" strokeWidth={1.8} />
                        </button>
                      </motion.div>

                      {/* Right Circle: Browse All Files */}
                      <motion.div
                        key="attach-all"
                        initial={{ opacity: 0, scale: 0.35, x: 0, y: 0 }}
                        animate={{ opacity: 1, scale: 1, x: 34, y: -28 }}
                        exit={{ opacity: 0, scale: 0.35, x: 0, y: 0 }}
                        transition={
                          prefersReducedMotion
                            ? { duration: 0.1 }
                            : {
                                type: "spring",
                                stiffness: 520,
                                damping: 28,
                                mass: 0.75,
                                delay: 0.04,
                              }
                        }
                        className="absolute top-0 left-0 w-9 h-9 pointer-events-auto"
                      >
                        <button
                          type="button"
                          onClick={() => {
                            sfx.playClick?.();
                            openFileDialog("*/*");
                          }}
                          className={`w-9 h-9 rounded-full flex items-center justify-center transition-transform duration-150 hover:scale-105 active:scale-[0.96] focus:outline-none focus-visible:ring-2 cursor-pointer border shadow-lg ${
                            isDark
                              ? "border-white/[0.1] bg-[var(--surface-control)] text-zinc-300 hover:bg-white/[0.08] hover:text-white"
                              : "border-black/[0.08] bg-white text-zinc-700 hover:bg-zinc-100"
                          }`}
                          title="Browse All Files"
                          aria-label="Browse All Files"
                        >
                          <Folder className="w-4 h-4" strokeWidth={1.8} />
                        </button>
                      </motion.div>
                    </>
                  )}
                </AnimatePresence>

                <button
                  id="attach-file-button"
                  type="button"
                  aria-expanded={isMenuOpen}
                  aria-haspopup="menu"
                  onClick={() => {
                    sfx.playClick?.();
                    setIsMenuOpen((open) => !open);
                  }}
                  disabled={disabled || isListening || isTranscribing}
                  className={`relative z-10 w-8 h-8 sm:w-9 sm:h-9 rounded-full flex items-center justify-center transition-all duration-150 active:scale-[0.96] focus:outline-none cursor-pointer border ${
                    isMenuOpen
                      ? "text-white"
                      : isDark
                        ? "bg-white/[0.04] border-white/[0.07] text-zinc-400 hover:text-zinc-100 hover:bg-white/[0.09]"
                        : "bg-black/[0.04] border-black/[0.06] text-zinc-600 hover:text-zinc-950 hover:bg-black/[0.08]"
                  }`}
                  style={
                    isMenuOpen
                      ? {
                          backgroundColor: "var(--accent-soft)",
                          borderColor: "var(--accent-border)",
                          color: "var(--accent)",
                        }
                      : undefined
                  }
                  title={
                    isMenuOpen
                      ? "Close attachment menu"
                      : "Attach image, document, or files"
                  }
                  aria-label={
                    isMenuOpen ? "Close attachment menu" : "Attach files"
                  }
                >
                  <Plus
                    className="w-4 h-4 transition-transform duration-200 ease-out"
                    strokeWidth={2}
                    style={{ transform: isMenuOpen ? "rotate(45deg)" : "rotate(0deg)" }}
                  />
                </button>
              </div>
            }
            rightSlot={
              <div className="flex items-center space-x-1 sm:space-x-1.5 shrink-0">
                {/* Audio-Reactive Microphone Button */}
                <div className="relative flex items-center justify-center">
                  {isListening && !prefersReducedMotion && (
                    <>
                      <span
                        ref={micAuraRef}
                        className="absolute inset-0 rounded-full bg-rose-500/45 pointer-events-none"
                      />
                      <motion.span
                        initial={{ scale: 0.9, opacity: 0.65 }}
                        animate={{ scale: 1.6, opacity: 0 }}
                        transition={{
                          repeat: Infinity,
                          duration: 1.6,
                          ease: "easeOut",
                        }}
                        className="absolute inset-0 rounded-full bg-rose-400/45 pointer-events-none"
                      />
                    </>
                  )}

                  <button
                    id="voice-toggle-button"
                    type="button"
                    onClick={handleToggleListening}
                    disabled={disabled || isTranscribing}
                    aria-label={
                      isListening ? "Stop listening" : "Start voice listening"
                    }
                    className={`relative w-8 h-8 sm:w-9 sm:h-9 rounded-full transition-all duration-150 flex items-center justify-center active:scale-[0.96] z-10 overflow-hidden border cursor-pointer focus:outline-none ${
                      isListening
                        ? "text-white shadow-lg border-transparent"
                        : isDark
                          ? "bg-white/[0.04] border-white/[0.07] text-zinc-300 hover:text-white hover:bg-white/[0.09]"
                          : "bg-black/[0.04] border-black/[0.06] text-zinc-700 hover:text-zinc-950 hover:bg-black/[0.08]"
                    }`}
                    style={
                      isListening
                        ? {
                            background:
                              "linear-gradient(135deg, #f43f5e 0%, #e11d48 50%, #be123c 100%)",
                            boxShadow:
                              "0 0 22px rgba(244, 63, 94, 0.7), inset 0 1px 1px rgba(255, 255, 255, 0.35)",
                          }
                        : undefined
                    }
                    title={
                      isListening
                        ? "Stop listening"
                        : "Click to speak voice command"
                    }
                  >
                    {isListening ? (
                      <Square className="w-3.5 h-3.5 fill-white text-white relative z-10"/>
                    ) : isTranscribing ? (
                      <Loader2 className="w-3.5 h-3.5 animate-spin relative z-10 text-indigo-400"/>
                    ) : (
                      <Mic className="w-3.5 h-3.5 relative z-10"/>
                    )}
                  </button>
                </div>

                {/* Submit Button */}
                <motion.button
                  id="send-command-button"
                  type="submit"
                  disabled={!canSubmit}
                  aria-label="Send message"
                  animate={
                    canSubmit
                      ? { scale: 1, opacity: 1 }
                      : { scale: 0.94, opacity: 0.65 }
                  }
                  whileTap={canSubmit && !prefersReducedMotion ? { scale: 0.92 } : undefined}
                  transition={{ duration: 0.14, ease: [0.16, 1, 0.3, 1] }}
                  className={`w-8 h-8 sm:w-9 sm:h-9 rounded-full transition-[background-color,border-color,color,box-shadow] duration-150 flex items-center justify-center shrink-0 border focus:outline-none ${
                    canSubmit
                      ? "border-transparent text-white cursor-pointer hover:brightness-110"
                      : isDark
                        ? "bg-white/[0.03] border-white/[0.06] text-zinc-600 cursor-not-allowed"
                        : "bg-black/[0.03] border-black/[0.06] text-zinc-400 cursor-not-allowed"
                  }`}
                  style={
                    canSubmit
                      ? {
                          backgroundColor: "var(--accent-primary)",
                          boxShadow: "0 2px 12px var(--accent-glow), inset 0 1px 0 rgba(255,255,255,0.22)",
                        }
                      : undefined
                  }
                  title={
                    isAttachmentPending
                      ? "Please wait for document indexing to complete"
                      : attachment
                        ? "Send message with attachment (Enter)"
                        : "Send message (Enter)"
                  }
                >
                  <ArrowUp className="w-4 h-4" strokeWidth={2.25} />
                </motion.button>
              </div>
            }
          />
        </form>

        {/* Live region for assistive technology */}
        <div role="status" aria-live="polite" className="sr-only">
          {isListening ? liveTranscript || "Listening for speech..." : ""}
        </div>
      </div>
    );
  }
);
VoiceControls.displayName = "VoiceControls";