// Split from webui/masonry.js (top-level shared scope; load order matters).
// Original wrapped these lines in a single IIFE — the wrapper is
// removed so classic <script> files share one global lexical scope.
  function createStreamState(prompt, aspectRatio, quality, mode) {
    return {
      prompt,
      aspectRatio,
      quality,
      mode,
      keepRunning: true,
      userStopped: false,
      failed: false,
      batchIndex: 0,
      currentRunId: '',
      currentBatch: null,
      nextBatchQueued: false,
    };
  }

  async function ensureAccess() {
    const stored = await webuiKey.get();
    if (stored && await verifyKey(VERIFY_ENDPOINT, stored)) return true;
    if (stored) webuiKey.clear();
    if (await verifyKey(VERIFY_ENDPOINT, '')) return true;
    location.href = '/webui/login';
    return false;
  }

  async function connectSocket() {
    if (!streamState?.keepRunning) return;
    if (activeSocket && (activeSocket.readyState === WebSocket.OPEN || activeSocket.readyState === WebSocket.CONNECTING)) {
      return;
    }

    const token = await webuiKey.get();
    const wsUrl = buildWebSocketUrl(IMAGINE_WS_ENDPOINT, token ? { access_token: token } : {});
    const socket = new WebSocket(wsUrl);
    activeSocket = socket;

    socket.addEventListener('open', () => {
      if (activeSocket !== socket || !streamState?.keepRunning) return;
      scheduleNextBatch();
    });

    socket.addEventListener('message', (event) => {
      const state = streamState;
      if (!state) return;

      let payload;
      try {
        payload = JSON.parse(String(event.data || '{}'));
      } catch {
        return;
      }
      if (!payload || typeof payload !== 'object') return;

      if (payload.run_id && !state.currentRunId) state.currentRunId = String(payload.run_id);
      if (state.currentRunId && payload.run_id && String(payload.run_id) !== state.currentRunId) return;

      const batch = state.currentBatch;
      if (payload.type === 'status') {
        if (payload.status === 'running') {
          setStatus(`${text('webui.masonry.statusGenerating', '生成中…')} · ${formatRoundLabel(state.batchIndex)}`, 'running');
        } else if (payload.status === 'completed') {
          if (batch) {
            batch.completed = true;
            batch.finalized = true;
            updateBatchMeta(batch);
          }
          state.currentRunId = '';
          if (state.keepRunning && !state.userStopped && state.mode === 'continuous') {
            scheduleNextBatch();
          } else {
            state.keepRunning = false;
            setStatus(text('webui.masonry.statusCompleted', '完成'), 'completed');
            try {
              socket.close(1000, 'completed');
            } catch {}
          }
        } else if (payload.status === 'stopped') {
          state.userStopped = true;
          state.keepRunning = false;
          markBatchStopped(batch);
          setStatus(text('webui.masonry.statusStopped', '已停止'), 'stopped');
        }
        return;
      }

      if (!batch) return;

      if (payload.type === 'progress' || payload.type === 'image' || payload.type === 'moderated') {
        syncBatch(batch, payload);
        setStatus(`${text('webui.masonry.statusGenerating', '生成中…')} ${batch.readyCount}/${IMAGE_COUNT} · ${formatRoundLabel(batch.round)}`, 'running');
        return;
      }

      if (payload.type === 'error') {
        state.failed = true;
        state.keepRunning = false;
        markBatchFailed(batch);
        setStatus(text('webui.masonry.statusFailed', '失败'), 'failed');
        toast(payload.message || text('webui.masonry.errors.requestFailed', '请求失败'), 'error');
        try {
          socket.close(1011, 'error');
        } catch {}
      }
    });

    socket.addEventListener('error', () => {
      if (streamState?.keepRunning && !streamState.userStopped) {
        setStatus(text('webui.masonry.statusConnecting', '连接中…'), 'connecting');
      }
    });

    socket.addEventListener('close', () => {
      const state = streamState;
      if (activeSocket === socket) activeSocket = null;
      if (!state) {
        setSending(false);
        return;
      }

      if (state.userStopped) {
        markBatchStopped(state.currentBatch);
        setSending(false);
        streamState = null;
        setStatus(text('webui.masonry.statusStopped', '已停止'), 'stopped');
        promptInput?.focus();
        return;
      }

      if (state.failed) {
        markBatchFailed(state.currentBatch);
        setSending(false);
        streamState = null;
        setStatus(text('webui.masonry.statusFailed', '失败'), 'failed');
        promptInput?.focus();
        return;
      }

      if (state.keepRunning) {
        if (state.currentBatch && !state.currentBatch.completed) {
          markBatchFailed(state.currentBatch);
        }
        setStatus(text('webui.masonry.statusConnecting', '连接中…'), 'connecting');
        window.setTimeout(() => {
          if (streamState === state && state.keepRunning) {
            void connectSocket();
          }
        }, RECONNECT_DELAY_MS);
        return;
      }

      setSending(false);
      streamState = null;
      promptInput?.focus();
    });
  }

  function scheduleNextBatch() {
    const state = streamState;
    if (!state?.keepRunning || state.userStopped || state.failed || state.nextBatchQueued) return;
    state.nextBatchQueued = true;

    window.setTimeout(() => {
      const current = streamState;
      if (current !== state) return;
      state.nextBatchQueued = false;
      if (!state.keepRunning || state.userStopped || state.failed) return;
      if (!activeSocket || activeSocket.readyState !== WebSocket.OPEN) {
        void connectSocket();
        return;
      }

      state.batchIndex += 1;
      state.currentRunId = '';
      state.currentBatch = createBatch(state.prompt, state.aspectRatio, state.quality, state.batchIndex);
      setStatus(`${text('webui.masonry.statusGenerating', '生成中…')} · ${formatRoundLabel(state.batchIndex)}`, 'running');

      try {
        activeSocket.send(JSON.stringify({
          type: 'start',
          prompt: state.prompt,
          aspect_ratio: state.aspectRatio,
          quality: state.quality,
          count: IMAGE_COUNT,
        }));
      } catch {
        void connectSocket();
      }
    }, 0);
  }

  function stopGeneration({ silent = false } = {}) {
    if (streamState) {
      streamState.keepRunning = false;
      streamState.userStopped = true;
      streamState.nextBatchQueued = false;
    }
    const socket = activeSocket;
    if (socket) socket.__userStopped = true;
    activeSocket = null;
    if (socket) {
      try {
        socket.send(JSON.stringify({ type: 'stop' }));
      } catch {}
      try {
        socket.close(1000, 'stopped');
      } catch {}
    }
    setSending(false);
    setStatus(text('webui.masonry.statusStopped', '已停止'), 'stopped');
    markBatchStopped(streamState?.currentBatch);
    streamState = null;
    if (!silent) toast(text('webui.masonry.statusStopped', '已停止'), 'info');
  }

  async function startGeneration() {
    if (sending) {
      stopGeneration({ silent: true });
      return;
    }

    const prompt = String(promptInput?.value || '').trim();
    if (!prompt) {
      toast(text('webui.masonry.errors.enterPrompt', '请输入提示词'), 'error');
      return;
    }

    const aspectRatio = aspectRatioSelect?.value || '2:3';
    const quality = readToggleValue(qualityToggle, 'speed') === 'quality' ? 'quality' : 'speed';
    const mode = readToggleValue(modeToggle, 'single') === 'continuous' ? 'continuous' : 'single';
    streamState = createStreamState(prompt, aspectRatio, quality, mode);
    setSending(true);
    setStatus(text('webui.masonry.statusConnecting', '连接中…'), 'connecting');
    promptInput.value = '';
    resizePromptInput();
    await connectSocket();
  }

  async function boot() {
    await renderWebuiHeader?.();
    await renderSiteFooter?.();
    window.I18n?.apply?.(document);
    if (!await ensureAccess()) return;
    syncAspectRatioIndicator();
    setToggleValue(qualityToggle, 'speed');
    setToggleValue(modeToggle, 'single');
    setSending(false);
    setEmptyState();
    setStatus(text('webui.masonry.statusReady', '就绪'), 'idle');
    resizePromptInput();
    promptInput?.focus();
  }

  sendBtn?.addEventListener('click', () => {
    void startGeneration();
  });

  qualityToggle?.addEventListener('click', (event) => {
    const button = event.target instanceof Element ? event.target.closest('.webui-masonry-toggle-btn') : null;
    if (!(button instanceof HTMLButtonElement) || button.disabled) return;
    setToggleValue(qualityToggle, button.dataset.value || 'speed');
  });

  modeToggle?.addEventListener('click', (event) => {
    const button = event.target instanceof Element ? event.target.closest('.webui-masonry-toggle-btn') : null;
    if (!(button instanceof HTMLButtonElement) || button.disabled) return;
    setToggleValue(modeToggle, button.dataset.value || 'single');
  });

  promptInput?.addEventListener('input', resizePromptInput);
  aspectRatioSelect?.addEventListener('change', syncAspectRatioIndicator);
  promptInput?.addEventListener('keydown', (event) => {
    if (event.key !== 'Enter' || event.shiftKey || isComposingEvent(event)) return;
    event.preventDefault();
    if (sending) return;
    void startGeneration();
  });

  window.addEventListener('beforeunload', () => {
    if (!activeSocket) return;
    try {
      activeSocket.close(1000, 'unload');
    } catch {}
    activeSocket = null;
  });
  window.addEventListener('resize', scheduleAllBatchGridsSync);

  boot().catch((error) => {
    console.error('webui masonry boot failed', error);
    toast(text('webui.masonry.errors.initFailed', '瀑布流页面初始化失败'), 'error');
    setStatus(text('webui.masonry.statusFailed', '失败'), 'failed');
  });
