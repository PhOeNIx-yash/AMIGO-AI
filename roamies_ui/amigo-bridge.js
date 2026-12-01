/**
 * Amigo <-> Roamies UI Browser Bridge
 * Shims window.__TAURI__.core.invoke and connects Roamies' desktop canvas (host.js)
 * and control panel (panel.js) to Amigo's Flask backend (/events SSE + /api/* REST).
 */
(() => {
  'use strict';
  if (window.__TAURI__?.core?.invoke) return; // Running inside real Tauri

  const LOOKS = [
    ['jarvis', 'JARVIS'],
    ['classic', 'Roamie'],
    ['glayos', 'GlayOS'],
    ['ultren', 'Ultren'],
    ['anime', 'Anime Girl'],
    ['sarah', 'Sarah'],
    ['adrian', 'Adrian'],
    ['rita', 'Rita X'],
  ];
  const LOOK_NAMES = Object.fromEntries(LOOKS);
  const SIZES = [
    ['default', 'Default'],
    ['small', 'Small'],
    ['cursor', 'Cursor'],
  ];

  const PREFS_KEY = 'amigo_roamies_prefs_v1';
  const loadPrefs = () => {
    try {
      return JSON.parse(localStorage.getItem(PREFS_KEY) || '{}');
    } catch {
      return {};
    }
  };
  const savePrefs = (patch) => {
    const next = { ...loadPrefs(), ...patch };
    try {
      localStorage.setItem(PREFS_KEY, JSON.stringify(next));
    } catch {}
    return next;
  };

  const bc = typeof BroadcastChannel !== 'undefined' ? new BroadcastChannel('amigo-roamies') : null;
  const isPanel = !!document.getElementById('pane-home');

  const emitHost = (msg) => {
    if (typeof window.__roamieHost === 'function') {
      try {
        window.__roamieHost(msg);
      } catch (err) {
        console.warn('[AmigoBridge] __roamieHost error:', err);
      }
    }
  };

  const apiJson = async (url, opts = {}) => {
    const res = await fetch(url, {
      headers: { 'Content-Type': 'application/json', ...(opts.headers || {}) },
      ...opts,
    });
    if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
    return res.json();
  };

  // Map Amigo tool names to Roamies agent-tools.js animations
  const mapToolAnim = (toolName, label, detail) => {
    const t = String(toolName || '').toLowerCase();
    let animTool = 'run';
    let variant = 'progress';
    if (t.includes('search') || t.includes('web') || t.includes('news') || t.includes('weather') || t.includes('stock')) {
      animTool = 'web';
      variant = t.includes('fetch') || t.includes('open_url') ? 'fetch' : 'search';
    } else if (t.includes('screen') || t.includes('vision') || t.includes('look')) {
      animTool = 'look';
      variant = 'screen';
    } else if (t.includes('screenshot')) {
      animTool = 'screenshot';
      variant = 'screen';
    } else if (t.includes('read') || t.includes('file') || t.includes('rag') || t.includes('email') || t.includes('calendar') || t.includes('memory')) {
      animTool = 'read';
      variant = 'search';
    } else if (t.includes('write') || t.includes('create') || t.includes('edit') || t.includes('note')) {
      animTool = 'write';
      variant = 'edit';
    } else if (t.includes('delete') || t.includes('remove')) {
      animTool = 'write';
      variant = 'delete';
    }
    return {
      tool: animTool,
      variant,
      label: label || t.replace(/_/g, ' ') || 'Working',
      detail: detail || '',
    };
  };

  // ---------------------------------------------------------------------------
  // Desktop Canvas State & SSE Connection
  // ---------------------------------------------------------------------------
  let activeToolId = null;
  let turnActive = false;
  let sseStarted = false;
  let lastPromptId = 0;

  const openAskBar = (initialValue = '') => {
    lastPromptId += 1;
    emitHost({
      kind: 'ask',
      id: `ask-${lastPromptId}`,
      bar: true,
      prompt: 'Ask Amigo anything…',
      value: initialValue,
    });
  };

  const applyPrefsToDesktop = () => {
    const prefs = loadPrefs();
    const look = prefs.look || 'jarvis';
    const size = prefs.size || 'default';
    const sound = prefs.sound !== false;
    const volume = typeof prefs.volume === 'number' ? prefs.volume : 0.8;
    const notch = prefs.notch || null;
    emitHost({ kind: 'look', look });
    emitHost({ kind: 'size', size });
    emitHost({ kind: 'sound', on: sound });
    emitHost({ kind: 'volume', v: volume });
    emitHost({ kind: 'keep_replies', on: true });
    emitHost({ kind: 'notch', on: !!notch, style: notch || 'drop' });
  };

  const connectSSE = () => {
    if (sseStarted || isPanel) return;
    sseStarted = true;
    const es = new EventSource('/events');
    es.onmessage = (ev) => {
      if (!ev.data) return;
      let payload;
      try {
        payload = JSON.parse(ev.data);
      } catch {
        return;
      }
      const type = payload.type;
      if (type === 'state_change') {
        const st = payload.state;
        if (st === 'listening') {
          emitHost({ kind: 'voice', type: 'state', state: 'listening', mode: 'handsfree' });
        } else if (st === 'thinking') {
          if (!turnActive) {
            turnActive = true;
            emitHost({ kind: 'agent', e: { type: 'start' } });
          }
        } else if (st === 'idle') {
          if (activeToolId) {
            emitHost({ kind: 'agent', e: { type: 'tool_end', id: activeToolId, isError: false } });
            activeToolId = null;
          }
          emitHost({ kind: 'voice', type: 'state', state: 'idle' });
          if (turnActive) {
            turnActive = false;
            emitHost({ kind: 'agent', e: { type: 'done', speech: 'amigo-tts' } });
          }
        }
      } else if (type === 'intent_detected') {
        if (!turnActive) {
          turnActive = true;
          emitHost({ kind: 'agent', e: { type: 'start' } });
        }
        if (activeToolId) {
          emitHost({ kind: 'agent', e: { type: 'tool_end', id: activeToolId, isError: false } });
        }
        activeToolId = `tool-${Date.now()}`;
        emitHost({
          kind: 'agent',
          e: {
            type: 'tool',
            id: activeToolId,
            anim: mapToolAnim(payload.tool || payload.intent, payload.label, payload.detail),
          },
        });
      } else if (type === 'chat_message') {
        if (payload.sender === 'user') {
          emitHost({ kind: 'voice', type: 'final', text: payload.text || '' });
          if (!turnActive) {
            turnActive = true;
            emitHost({ kind: 'agent', e: { type: 'start' } });
          }
        } else if (payload.sender === 'assistant') {
          if (activeToolId) {
            emitHost({ kind: 'agent', e: { type: 'tool_end', id: activeToolId, isError: false } });
            activeToolId = null;
          }
          if (!turnActive) {
            turnActive = true;
            emitHost({ kind: 'agent', e: { type: 'start' } });
          }
          if (payload.thought) {
            emitHost({ kind: 'agent', e: { type: 'thinking', text: String(payload.thought) } });
          }
          if (payload.text) {
            emitHost({ kind: 'agent', e: { type: 'text', text: String(payload.text) } });
          }
          turnActive = false;
          emitHost({ kind: 'agent', e: { type: 'done', speech: 'amigo-tts', rate: true } });
        }
      } else if (type === 'proactive_nudge' || type === 'reminder_due') {
        const msg = payload.message || payload.text || payload.title;
        if (msg) emitHost({ kind: 'say', text: String(msg), mood: 'remind' });
      }
    };
  };

  // ---------------------------------------------------------------------------
  // Control Panel State Builder (for panel.js)
  // ---------------------------------------------------------------------------
  let panelState = null;

  const buildPanelState = async () => {
    const prefs = loadPrefs();
    const [statusRes, settingsRes, memoriesRes, modelsRes, voicesRes, remindersRes, historyRes] =
      await Promise.allSettled([
        apiJson('/api/status'),
        apiJson('/api/settings'),
        apiJson('/api/memories'),
        apiJson('/api/models'),
        apiJson('/api/voices'),
        apiJson('/api/reminders'),
        apiJson('/api/history'),
      ]);

    const status = statusRes.status === 'fulfilled' ? statusRes.value : { state: 'idle' };
    const settings = settingsRes.status === 'fulfilled' ? settingsRes.value : {};
    const memData = memoriesRes.status === 'fulfilled' ? memoriesRes.value : {};
    const modelsData = modelsRes.status === 'fulfilled' ? modelsRes.value : {};
    const voicesData = voicesRes.status === 'fulfilled' ? voicesRes.value : {};
    const remData = remindersRes.status === 'fulfilled' ? remindersRes.value : {};
    const histData = historyRes.status === 'fulfilled' ? historyRes.value : {};

    const rawMemories = Array.isArray(memData) ? memData : memData.memories || memData.items || [];
    const facts = rawMemories.map((m, idx) => ({
      id: String(m.id ?? m.memory_id ?? idx),
      text: String(m.text ?? m.content ?? m.fact ?? m.summary ?? JSON.stringify(m)),
    }));

    const rawReminders = Array.isArray(remData) ? remData : remData.reminders || [];
    const commitments = rawReminders.map((r, idx) => ({
      id: String(r.id ?? idx),
      text: String(r.text ?? r.message ?? r.title ?? ''),
      when: String(r.when ?? r.due_at ?? r.time ?? ''),
      overdue: !!r.overdue,
    }));

    const rawHistory = Array.isArray(histData) ? histData : histData.history || histData.messages || [];
    const recent = rawHistory.slice(-12).reverse().map((h) => ({
      at: h.timestamp ? new Date(h.timestamp).getTime() : Date.now(),
      kind: h.sender === 'user' || h.role === 'user' ? 'ask' : 'did',
      text: String(h.text || h.content || h.query || '').slice(0, 120),
    }));

    const activeModelId = modelsData.active || modelsData.current || settings.model || 'amigo-local';
    const rawModels = Array.isArray(modelsData.models) ? modelsData.models : [];
    const modelItems = rawModels.length
      ? rawModels.map((m) => ({
          id: String(m.id ?? m.key ?? m.name ?? m),
          name: String(m.name ?? m.label ?? m.id ?? m),
          levels: [],
        }))
      : [{ id: activeModelId, name: activeModelId, levels: [] }];
    const activeModelObj = modelItems.find((m) => m.id === activeModelId) || modelItems[0];

    const rawVoices = Array.isArray(voicesData.voices) ? voicesData.voices : [];
    const activeVoice = voicesData.active || voicesData.current || settings.voice || 'default';
    const geminiVoices = rawVoices.length
      ? rawVoices.map((v) => ({
          id: String(v.id ?? v.key ?? v.name ?? v),
          style: String(v.style ?? v.engine ?? 'Amigo TTS'),
        }))
      : [{ id: String(activeVoice), style: 'Amigo TTS' }];

    const look = prefs.look || 'jarvis';
    const size = prefs.size || 'default';
    const sound = prefs.sound !== false;

    panelState = {
      version: 'Amigo + Roamies',
      os: /Win/.test(navigator.platform) ? 'win' : 'mac',
      status: {
        state: status.state === 'idle' ? 'ready' : status.state,
        text: status.state === 'idle' ? 'Ready' : String(status.state),
      },
      busy: status.state === 'thinking' || status.state === 'listening',
      canNew: true,
      model: {
        provider: 'local',
        id: activeModelObj.id,
        name: activeModelObj.name,
        providerLabel: 'Amigo Engine',
      },
      providers: [
        {
          id: 'local',
          label: 'Amigo Local & Cloud Models',
          on: true,
          method: 'local',
          models: modelItems,
          textModels: modelItems,
        },
      ],
      localServers: [{ id: 'amigo', label: 'Amigo Python Backend', custom: false, baseUrl: location.origin, on: true, note: 'Connected' }],
      loggingIn: null,
      recent,
      usage: { requests: recent.length, tokens: 0, input: 0, cacheRead: 0, cacheWrite: 0, out: 0 },
      usageHistory: [],
      usageTotals: { week: { tokens: 0, requests: recent.length }, month: { tokens: 0, requests: recent.length } },
      trustAll: false,
      facts,
      commitments,
      jobs: [],
      skills: [],
      learnSkills: true,
      recentActivity: true,
      connections: [],
      name: LOOK_NAMES[look] || 'JARVIS',
      look,
      looks: LOOKS,
      size,
      sizes: SIZES,
      replies: settings.tts_enabled === false ? 'text' : 'voice',
      tts: 'gemini',
      geminiKey: true,
      geminiShared: true,
      geminiVoice: String(activeVoice),
      geminiVoices,
      geminiModel: 'amigo-tts',
      geminiModels: [{ id: 'amigo-tts', name: 'Amigo TTS', per10s: 0 }],
      fishKey: false,
      fishModels: [],
      hybrid: { on: false, jobs: [], active: '' },
      subagents: { on: false, delegate: 'ask', crew: [] },
      fallbacks: { on: false, slots: ['', ''], limited: [], using: '' },
      efforts: { default: '' },
      voice: {
        on: true,
        keys: 'Ctrl+Alt',
        ready: true,
        mac: false,
        lang: 'auto',
        studioSpeak: 'short',
        mute: false,
        autoListen: false,
        listenEvery: false,
        listenSecs: 8,
        listenChoices: [3, 5, 8, 10, 15],
        mics: [],
        mic: '',
        micAuto: 'System Default',
        wake: !!settings.wake_word,
        wakeWord: !!settings.wake_word,
        wakeName: 'Amigo',
      },
      askKeys: 'Ctrl+Shift',
      brief: { on: true, todoist: false, canTodoist: false },
      focus: { until: null, task: '', list: [], custom: false },
      sync: { dir: '', at: null, error: null, paused: false },
      shortcuts: {
        talk: { value: 'control+alt', pairs: [['control+alt', 'Ctrl+Alt']] },
        keys: [
          { id: 'summon', words: 'Ctrl+Alt+S' },
          { id: 'ask', words: 'Ctrl+Shift' },
        ],
      },
      writeKeys: { value: 'control+shift', pairs: [['control+shift', 'Ctrl+Shift']] },
      sound,
      notch: prefs.notch || null,
      notchReal: false,
      actions: true,
      skipAllow: false,
      login: { on: false },
      update: { available: null, installing: false, checking: false, result: null },
      intro: false,
    };

    if (typeof window.__roamiePanel === 'function') {
      window.__roamiePanel(panelState);
    }
    return panelState;
  };

  // ---------------------------------------------------------------------------
  // Handle messages from Roamies UI -> Amigo Backend
  // ---------------------------------------------------------------------------
  const handlePanelMenu = async (id) => {
    if (!id) return;
    if (id.startsWith('look:')) {
      const look = id.slice(5);
      savePrefs({ look });
      bc?.postMessage({ type: 'prefs', look });
      await buildPanelState();
      return;
    }
    if (id.startsWith('size:')) {
      const size = id.slice(5);
      savePrefs({ size });
      bc?.postMessage({ type: 'prefs', size });
      await buildPanelState();
      return;
    }
    if (id === 'sound') {
      const next = !(loadPrefs().sound !== false);
      savePrefs({ sound: next });
      bc?.postMessage({ type: 'prefs', sound: next });
      await buildPanelState();
      return;
    }
    if (id.startsWith('notch:')) {
      const val = id.slice(6);
      const notch = val === 'off' ? null : val;
      savePrefs({ notch });
      bc?.postMessage({ type: 'prefs', notch });
      await buildPanelState();
      return;
    }
    if (id.startsWith('forget:')) {
      const memId = id.slice(7);
      await apiJson(`/api/memories/${encodeURIComponent(memId)}`, { method: 'DELETE' }).catch(() => {});
      await buildPanelState();
      return;
    }
    if (id.startsWith('done:')) {
      const remId = id.slice(5);
      await apiJson('/api/reminders', { method: 'DELETE', body: JSON.stringify({ id: remId }) }).catch(() => {});
      await buildPanelState();
      return;
    }
    if (id.startsWith('model:')) {
      const modelId = id.slice(6).replace(/^local:/, '');
      await apiJson('/api/models', { method: 'POST', body: JSON.stringify({ model: modelId }) }).catch(() => {});
      await buildPanelState();
      return;
    }
    if (id.startsWith('gemvoice:')) {
      const voice = id.slice(9);
      await apiJson('/api/voices', { method: 'POST', body: JSON.stringify({ voice }) }).catch(() => {});
      await buildPanelState();
      return;
    }
    if (id === 'new') {
      await apiJson('/api/clear-memory', { method: 'POST' }).catch(() => {});
      await buildPanelState();
      return;
    }
    if (id === 'stop') {
      await apiJson('/api/stop-speaking', { method: 'POST' }).catch(() => {});
      return;
    }
    if (id === 'quit') {
      await apiJson('/api/shutdown', { method: 'POST' }).catch(() => {});
      return;
    }
    if (id === 'ask') {
      bc?.postMessage({ type: 'desktop_cmd', cmd: 'ask' });
      return;
    }
    if (id === 'show') {
      bc?.postMessage({ type: 'desktop_cmd', cmd: 'show' });
      return;
    }
    if (id === 'list') {
      bc?.postMessage({ type: 'desktop_cmd', cmd: 'list' });
      return;
    }
  };

  const handleSidecarSend = async (msg) => {
    if (!msg || typeof msg !== 'object') return;

    if (msg.type === 'ui_ready') {
      connectSSE();
      applyPrefsToDesktop();
      setTimeout(() => {
        emitHost({ kind: 'summon', show: true });
        emitHost({ kind: 'greet' });
      }, 180);
      return;
    }

    if (msg.type === 'panel_open') {
      await buildPanelState();
      return;
    }

    if (msg.type === 'answer' && msg.text) {
      const prompt = String(msg.text).trim();
      if (!prompt) return;
      if (!turnActive) {
        turnActive = true;
        emitHost({ kind: 'agent', e: { type: 'start' } });
      }
      try {
        const res = await apiJson('/api/assistant/process', {
          method: 'POST',
          body: JSON.stringify({ prompt, isVoice: false }),
        });
        // If SSE didn't already close the turn, deliver the reply directly
        if (turnActive) {
          const replyText = res?.executionSummary?.details || res?.speechReply || '';
          if (res?.metadata?.thought) {
            emitHost({ kind: 'agent', e: { type: 'thinking', text: String(res.metadata.thought) } });
          }
          if (replyText) {
            emitHost({ kind: 'agent', e: { type: 'text', text: String(replyText) } });
          }
          turnActive = false;
          emitHost({ kind: 'agent', e: { type: 'done', speech: 'amigo-tts', rate: true } });
        }
      } catch (err) {
        turnActive = false;
        emitHost({ kind: 'agent', e: { type: 'error', message: `Amigo error: ${err.message}` } });
      }
      return;
    }

    if (msg.type === 'menu') {
      await handlePanelMenu(msg.id);
      return;
    }

    if (msg.type === 'feedback') {
      await apiJson('/api/feedback', {
        method: 'POST',
        body: JSON.stringify({ rating: msg.good ? 'positive' : 'negative', good: !!msg.good }),
      }).catch(() => {});
      return;
    }

    if (msg.type === 'open_link' && msg.url) {
      window.open(msg.url, '_blank', 'noopener');
      return;
    }

    if (msg.type === 'listen_cancel') {
      await apiJson('/api/stop-speaking', { method: 'POST' }).catch(() => {});
      return;
    }
  };

  window.__TAURI__ = {
    core: {
      invoke: async (cmd, args = {}) => {
        if (cmd === 'sidecar_send') {
          await handleSidecarSend(args.msg);
          return null;
        }
        if (cmd === 'panel_hide') {
          if (window.parent && window.parent !== window) {
            window.parent.postMessage({ type: 'amigo-panel-close' }, '*');
          } else {
            window.close();
          }
          return null;
        }
        return null;
      },
    },
  };

  // Sync changes from Panel <-> Desktop
  if (bc) {
    bc.onmessage = (ev) => {
      const d = ev.data;
      if (!d || isPanel) return;
      if (d.type === 'prefs') applyPrefsToDesktop();
      if (d.type === 'desktop_cmd') {
        if (d.cmd === 'ask') openAskBar();
        if (d.cmd === 'show') emitHost({ kind: 'summon', show: true });
        if (d.cmd === 'list') {
          apiJson('/api/reminders')
            .then((r) => emitHost({ kind: 'list', items: r.reminders || r || [] }))
            .catch(() => {});
        }
      }
    };
  }

  // ---------------------------------------------------------------------------
  // Browser Desktop UX: Mouse tracking, hotkeys, backdrop & subtle HUD
  // ---------------------------------------------------------------------------
  if (!isPanel) {
    window.addEventListener('mousemove', (e) => {
      window.__roamiePtr?.(e.clientX, e.clientY, performance.now());
    });

    window.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        emitHost({ kind: 'esc' });
        const drawer = document.getElementById('amigo-panel-drawer');
        if (drawer && !drawer.hidden) drawer.hidden = true;
      } else if ((e.ctrlKey && e.shiftKey) || (e.key === '/' && document.activeElement === document.body)) {
        e.preventDefault();
        openAskBar();
      } else if (e.ctrlKey && e.altKey && e.key.toLowerCase() === 's') {
        e.preventDefault();
        emitHost({ kind: 'summon' });
      }
    });

    window.addEventListener('message', (ev) => {
      if (ev.data?.type === 'amigo-panel-close') {
        const drawer = document.getElementById('amigo-panel-drawer');
        if (drawer) drawer.hidden = true;
      }
    });

    const mountBrowserHud = () => {
      if (!document.body || document.getElementById('amigo-roamies-hud')) return;
      document.documentElement.style.background =
        'radial-gradient(circle at 50% 35%, #161b26 0%, #0b0e14 68%, #07090d 100%)';

      const style = document.createElement('style');
      style.textContent = `
        #amigo-roamies-hud {
          position: fixed; bottom: 18px; left: 50%; transform: translateX(-50%);
          display: flex; align-items: center; gap: 8px; padding: 8px 12px;
          background: rgba(16, 20, 29, 0.84); border: 1px solid rgba(120, 255, 226, 0.22);
          border-radius: 999px; backdrop-filter: blur(14px); z-index: 9000;
          font-family: "Martian Mono", ui-monospace, SFMono-Regular, Menlo, monospace;
          font-size: 12px; color: #e8eef7; box-shadow: 0 12px 32px rgba(0,0,0,0.45);
        }
        #amigo-roamies-hud button, #amigo-roamies-hud select {
          background: rgba(255,255,255,0.06); color: #e8eef7;
          border: 1px solid rgba(255,255,255,0.12); border-radius: 999px;
          padding: 6px 12px; font: inherit; cursor: pointer; transition: 140ms ease;
        }
        #amigo-roamies-hud button:hover, #amigo-roamies-hud select:hover {
          border-color: rgba(120, 255, 226, 0.6); background: rgba(120, 255, 226, 0.12);
        }
        #amigo-roamies-hud button.primary {
          background: rgba(120, 255, 226, 0.18); border-color: rgba(120, 255, 226, 0.55); color: #78ffe2;
        }
        #amigo-panel-drawer {
          position: fixed; inset: 0; background: rgba(6, 8, 12, 0.65); backdrop-filter: blur(6px);
          display: flex; align-items: center; justify-content: center; z-index: 9500;
        }
        #amigo-panel-drawer[hidden] { display: none; }
        #amigo-panel-drawer iframe {
          width: min(920px, 94vw); height: min(680px, 90vh); border: none; border-radius: 14px;
          box-shadow: 0 24px 64px rgba(0,0,0,0.65); background: #11151e;
        }
      `;
      document.head.appendChild(style);

      const hud = document.createElement('div');
      hud.id = 'amigo-roamies-hud';

      const askBtn = document.createElement('button');
      askBtn.className = 'primary';
      askBtn.textContent = 'Ask Amigo (/)';
      askBtn.onclick = () => openAskBar();

      const talkBtn = document.createElement('button');
      talkBtn.textContent = 'Talk';
      talkBtn.onclick = () => apiJson('/api/listen', { method: 'POST' }).catch(() => {});

      const lookSel = document.createElement('select');
      lookSel.title = 'Switch Roamie';
      const curLook = loadPrefs().look || 'jarvis';
      for (const [val, label] of LOOKS) {
        const opt = document.createElement('option');
        opt.value = val;
        opt.textContent = label;
        if (val === curLook) opt.selected = true;
        lookSel.appendChild(opt);
      }
      lookSel.onchange = () => {
        savePrefs({ look: lookSel.value });
        applyPrefsToDesktop();
      };

      const panelBtn = document.createElement('button');
      panelBtn.textContent = 'Panel';

      const drawer = document.createElement('div');
      drawer.id = 'amigo-panel-drawer';
      drawer.hidden = true;
      const iframe = document.createElement('iframe');
      iframe.src = '/panel/';
      drawer.appendChild(iframe);
      drawer.onclick = (e) => {
        if (e.target === drawer) drawer.hidden = true;
      };
      panelBtn.onclick = () => {
        iframe.contentWindow?.location.reload();
        drawer.hidden = false;
      };

      hud.append(askBtn, talkBtn, lookSel, panelBtn);
      document.body.append(hud, drawer);
    };

    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', mountBrowserHud);
    } else {
      mountBrowserHud();
    }
  }
})();
