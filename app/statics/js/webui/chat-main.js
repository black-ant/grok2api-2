// Split from webui/chat.js (top-level shared scope; load order matters).
// Original wrapped these lines in a single IIFE — the wrapper is
// removed so classic <script> files share one global lexical scope.
  async function loadModels() {
    const headers = await getAuthHeaders();
    const res = await fetch(MODELS_ENDPOINT, { headers, cache: 'no-store' });
    if (!res.ok) throw new Error(`models ${res.status}`);

    const data = await res.json();
    const items = Array.isArray(data && data.data) ? data.data : [];
    availableModels = items.filter((item) => item && item.id);
    const ids = items.map((item) => item && item.id).filter(Boolean);

    modelSelect.innerHTML = '';
    availableModels.forEach((item) => {
      const opt = document.createElement('option');
      opt.value = item.id;
      opt.textContent = formatModelOptionLabel(item.id, item.name || item.id);
      modelSelect.appendChild(opt);
    });
    modelSelect.value = ids.includes(PREFERRED_MODEL) ? PREFERRED_MODEL : (ids[0] || PREFERRED_MODEL);
  }

  async function sendMessage() {
    if (sending) return;

    const prompt = (promptInput.value || '').trim();
    const capability = currentModelCapability();
    if (!prompt) {
      toast(text('webui.chat.errors.enterPrompt', 'Please enter a message'), 'error');
      return;
    }

    const session = getCurrentSession();
    if (!session) return;
    activeEdit = null;

    let userMessage;
    try {
      userMessage = buildUserMessage(prompt, capability);
    } catch (error) {
      toast(error.message || String(error), 'error');
      return;
    }

    session.model = modelSelect.value || PREFERRED_MODEL;
    session.system = currentSystemPrompt();
    messages.push(userMessage);
    if (!session.titleLocked) session.title = createSessionTitle(messages);
    session.updatedAt = Date.now();
    moveSessionToTop(session);
    persistStore();
    renderSessionList();

    messages[messages.length - 1].createdAt = Date.now();
    messages[messages.length - 1].feedback = '';
    const userEntry = createMessage('user', userMessage.content, '', messages.length - 1);
    void userEntry;
    const assistantCreatedAt = Date.now();
    const assistantEntry = createMessage('assistant', '', '', -1);
    scrollThread(true);

    promptInput.value = '';
    pendingFiles = [];
    if (fileInput) fileInput.value = '';
    renderUploadMeta();
    resizePromptInput();
    abortController = new AbortController();
    setSending(true);
    setStatus(text('webui.chat.statusConnecting', 'Connecting...'));

    try {
      const headers = {
        'Content-Type': 'application/json',
        ...(await getAuthHeaders()),
      };
      const res = await fetch(CHAT_ENDPOINT, {
        method: 'POST',
        headers,
        body: JSON.stringify(buildPayload()),
        signal: abortController.signal,
      });
      if (!res.ok) {
        const detail = await res.text().catch(() => '');
        throw new Error(detail || `HTTP ${res.status}`);
      }

      const reader = res.body.getReader();
      const decoder = new TextDecoder('utf-8');
      let buffer = '';

      function handleStreamChunk(chunk) {
        const messageEvent = parseSseEvent(chunk);
        const payload = messageEvent.data.trim();
        if (!payload) return false;
        if (payload === '[DONE]') {
          const finalReasoning = hasVisibleReasoning(assistantEntry.reasoningText) ? assistantEntry.reasoningText : '';
          messages.push({
            role: 'assistant',
            content: assistantEntry.text,
            reasoning_content: finalReasoning,
            createdAt: assistantCreatedAt,
            feedback: '',
          });
          syncCurrentSession();
          finalizeAssistantEntry(assistantEntry, messages.length - 1);
          setStatus(text('webui.chat.statusDone', 'Completed'));
          return true;
        }

        let json;
        try {
          json = JSON.parse(payload);
        } catch {
          return false;
        }

        if (messageEvent.event === 'error' || json.error) {
          const errorMessage = json.error && json.error.message
            ? json.error.message
            : text('webui.chat.errors.requestFailed', 'Request failed');
          throw new Error(errorMessage);
        }

        const choice = json && json.choices && json.choices[0];
        const delta = choice && choice.delta ? choice.delta : {};
        if (typeof delta.reasoning_content === 'string') {
          updateReasoning(assistantEntry, delta.reasoning_content);
          if (hasVisibleReasoning(assistantEntry.reasoningText)) {
            setStatus(text('webui.chat.statusThinking', 'Thinking...'));
          }
        }
        if (delta.content) {
          updateAssistant(assistantEntry, delta.content);
          setStatus(text('webui.chat.statusGenerating', 'Generating...'));
        }
        return false;
      }

      while (true) {
        const { value, done } = await reader.read();
        if (done) break;

        buffer += decoder.decode(value, { stream: true }).replace(/\r\n/g, '\n');
        const chunks = buffer.split('\n\n');
        buffer = chunks.pop() || '';

        for (const chunk of chunks) {
          if (handleStreamChunk(chunk)) return;
        }
      }

      if (buffer.trim() && handleStreamChunk(buffer)) return;

      const finalReasoning = hasVisibleReasoning(assistantEntry.reasoningText) ? assistantEntry.reasoningText : '';
      messages.push({
        role: 'assistant',
        content: assistantEntry.text,
        reasoning_content: finalReasoning,
        createdAt: assistantCreatedAt,
        feedback: '',
      });
      syncCurrentSession();
      finalizeAssistantEntry(assistantEntry, messages.length - 1);
      setStatus(text('webui.chat.statusDone', 'Completed'));
    } catch (error) {
      if (error && error.name === 'AbortError') {
        if (hasMessageContent(assistantEntry.text)) {
          const stoppedReasoning = hasVisibleReasoning(assistantEntry.reasoningText) ? assistantEntry.reasoningText : '';
          messages.push({
            role: 'assistant',
            content: assistantEntry.text,
            reasoning_content: stoppedReasoning,
            createdAt: assistantCreatedAt,
            feedback: '',
          });
          syncCurrentSession();
          finalizeAssistantEntry(assistantEntry, messages.length - 1);
        } else {
          if (assistantEntry.renderFrame) {
            window.clearTimeout(assistantEntry.renderFrame);
            assistantEntry.renderFrame = 0;
          }
          assistantEntry.wrap.remove();
        }
        setStatus(text('webui.chat.statusStopped', 'Stopped'));
      } else {
        messages.push({
          role: 'error',
          content: `${text('webui.chat.errors.requestFailed', 'Request failed')}: ${error.message || error}`,
          createdAt: Date.now(),
          feedback: '',
        });
        syncCurrentSession();
        renderThread();
        toast(text('webui.chat.errors.requestFailed', 'Request failed'), 'error');
        setStatus(text('webui.chat.statusFailed', 'Failed'));
      }
    } finally {
      abortController = null;
      setSending(false);
      scrollThread();
    }
  }

  function stopMessage() {
    if (abortController) abortController.abort();
  }

  function restoreSessions() {
    const stored = loadStore();
    sessions = stored.sessions.map(normalizeSession);
    currentSessionId = stored.currentSessionId;

    if (!sessions.length) {
      startNewSession();
      return;
    }

    const existing = sessions.find((item) => item.id === currentSessionId) || sessions[0];
    switchSession(existing.id);
  }

  async function boot() {
    await renderWebuiHeader?.();
    await renderSiteFooter?.();
    if (window.I18n?.apply) I18n.apply(document);
    renderSendButton();
    window.I18n?.onReady?.(renderSendButton);
    if (!await ensureAccess()) return;
    loadSidebarState();
    await loadModels();
    restoreSessions();
    resizePromptInput();
    promptInput.focus();
  }

  newChatBtn?.addEventListener('click', startNewSession);
  sidebarToggleBtn.addEventListener('click', toggleSidebar);
  sendBtn.addEventListener('click', () => {
    if (sending) {
      stopMessage();
      return;
    }
    sendMessage();
  });
  modelSelect.addEventListener('change', syncCurrentSession);
  systemInput?.addEventListener('change', syncCurrentSession);
  uploadBtn.addEventListener('click', () => fileInput.click());
  fileInput.addEventListener('change', async () => {
    try {
      pendingFiles = await preparePendingFiles(fileInput.files || []);
      renderUploadMeta();
    } catch (error) {
      pendingFiles = [];
      if (fileInput) fileInput.value = '';
      renderUploadMeta();
      toast(error.message || String(error), 'error');
    }
  });
  sessionModalCancel.addEventListener('click', () => closeSessionModal(false));
  sessionModalConfirm.addEventListener('click', () => {
    const result = sessionModalInputWrap.hidden ? true : sessionModalInput.value;
    closeSessionModal(result);
  });
  sessionModal.addEventListener('click', (event) => {
    if (event.target === sessionModal) closeSessionModal(false);
  });
  sessionModalInput.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && !isComposingEvent(event)) {
      event.preventDefault();
      closeSessionModal(sessionModalInput.value);
    }
  });
  promptInput.addEventListener('input', resizePromptInput);
  promptInput.addEventListener('keydown', (event) => {
    if (event.key !== 'Enter' || event.shiftKey || isComposingEvent(event)) return;
    event.preventDefault();
    sendMessage();
  });

  thread.addEventListener('scroll', () => {
    threadFollowsBottom = distanceFromThreadBottom() <= THREAD_BOTTOM_THRESHOLD;
    updateScrollBottomButton();
  }, { passive: true });

  scrollBottomBtn?.addEventListener('click', () => {
    threadFollowsBottom = true;
    thread.scrollTop = thread.scrollHeight;
    updateScrollBottomButton();
  });

  boot().catch((error) => {
    console.error('webui chat boot failed', error);
    toast(text('webui.chat.errors.initFailed', 'Chat page initialization failed'), 'error');
    setStatus(text('webui.chat.statusInitFailed', 'Initialization failed'));
  });
