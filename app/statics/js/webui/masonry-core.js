// Split from webui/masonry.js (top-level shared scope; load order matters).
// Original wrapped these lines in a single IIFE — the wrapper is
// removed so classic <script> files share one global lexical scope.
  const VERIFY_ENDPOINT = '/webui/api/verify';
  const IMAGINE_WS_ENDPOINT = '/webui/api/imagine/ws';
  const IMAGE_COUNT = 6;
  const PROMPT_MIN_HEIGHT = 52;
  const PROMPT_MAX_HEIGHT = 160;
  const RECONNECT_DELAY_MS = 250;

  const promptInput = document.getElementById('promptInput');
  const sendBtn = document.getElementById('sendBtn');
  const feed = document.getElementById('masonryFeed');
  const emptyState = document.getElementById('masonryEmpty');
  const statusEl = document.getElementById('masonryStatus');
  const aspectRatioSelect = document.getElementById('aspectRatioSelect');
  const aspectRatioWrap = document.getElementById('aspectRatioWrap');
  const qualityToggle = document.getElementById('qualityToggle');
  const modeToggle = document.getElementById('modeToggle');

  let activeSocket = null;
  let sending = false;
  let streamState = null;
  let pendingGridSyncFrame = 0;

  function aspectRatioCss(value) {
    const ratio = String(value || '').trim();
    if (!ratio.includes(':')) return '1 / 1';
    const [w, h] = ratio.split(':');
    const width = Number(w) || 1;
    const height = Number(h) || 1;
    return `${width} / ${height}`;
  }

  function computeGridColumns(width) {
    const viewport = window.innerWidth || width || 0;
    const maxCols = viewport <= 768 ? 3 : 8;
    const minTileWidth = viewport <= 768 ? 132 : 188;
    const safeWidth = Math.max(width || 0, minTileWidth);
    return Math.max(1, Math.min(maxCols, Math.floor(safeWidth / minTileWidth)));
  }

  function syncBatchGrid(grid) {
    if (!(grid instanceof HTMLElement)) return;
    const columns = computeGridColumns(grid.clientWidth);
    if (grid.dataset.columns === String(columns)) return;
    grid.dataset.columns = String(columns);
    grid.style.setProperty('--masonry-columns', String(columns));
  }

  function syncAllBatchGrids() {
    feed?.querySelectorAll('.webui-masonry-grid').forEach((grid) => {
      syncBatchGrid(grid);
    });
  }

  function scheduleAllBatchGridsSync() {
    if (pendingGridSyncFrame) return;
    pendingGridSyncFrame = window.requestAnimationFrame(() => {
      pendingGridSyncFrame = 0;
      syncAllBatchGrids();
    });
  }

  function text(key, fallback, params) {
    if (typeof window.t !== 'function') return fallback;
    const value = t(key, params);
    return value === key ? fallback : value;
  }

  function toast(message, type = 'info') {
    if (typeof showToast === 'function') showToast(message, type);
  }

  // Enter during IME composition only commits the candidate, it must not submit.
  function isComposingEvent(event) {
    return Boolean(event && (event.isComposing || event.keyCode === 229));
  }

  function buildWebSocketUrl(path, params = {}) {
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const url = new URL(path, `${protocol}//${window.location.host}`);
    Object.entries(params).forEach(([key, value]) => {
      if (value === null || value === undefined || value === '') return;
      url.searchParams.set(key, String(value));
    });
    return url.toString();
  }

  function resizePromptInput() {
    if (!promptInput) return;
    promptInput.style.height = `${PROMPT_MIN_HEIGHT}px`;
    const nextHeight = Math.min(Math.max(promptInput.scrollHeight, PROMPT_MIN_HEIGHT), PROMPT_MAX_HEIGHT);
    promptInput.style.height = `${nextHeight}px`;
    promptInput.style.overflowY = promptInput.scrollHeight > PROMPT_MAX_HEIGHT ? 'auto' : 'hidden';
  }

  function setEmptyState() {
    if (!feed || !emptyState) return;
    const hasBatch = feed.querySelector('.webui-masonry-batch') !== null;
    emptyState.hidden = hasBatch;
    emptyState.style.display = hasBatch ? 'none' : '';
  }

  function setStatus(message, state = 'idle') {
    if (!statusEl) return;
    statusEl.textContent = message;
    statusEl.dataset.state = state;
  }

  function renderSendButton(running) {
    if (!sendBtn) return;
    const label = running
      ? text('webui.masonry.stop', '停止')
      : text('webui.masonry.generate', '生成');
    const icon = running
      ? '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M10 7v10"></path><path d="M14 7v10"></path></svg>'
      : '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14"></path><path d="m6 11 6-6 6 6"></path></svg>';
    sendBtn.innerHTML = icon;
    sendBtn.setAttribute('aria-label', label);
    sendBtn.setAttribute('title', label);
  }

  function setSending(next) {
    sending = next;
    if (aspectRatioSelect) aspectRatioSelect.disabled = next;
    qualityToggle?.querySelectorAll('.webui-masonry-toggle-btn').forEach((button) => {
      button.disabled = next;
    });
    modeToggle?.querySelectorAll('.webui-masonry-toggle-btn').forEach((button) => {
      button.disabled = next;
    });
    renderSendButton(next);
  }

  function formatRoundLabel(round) {
    return text('webui.masonry.roundLabel', '第 {n} 轮', { n: round });
  }

  function formatQualityLabel(quality) {
    return quality === 'quality'
      ? text('webui.masonry.qualityQuality', 'Quality')
      : text('webui.masonry.qualitySpeed', 'Speed');
  }

  function syncAspectRatioIndicator() {
    const ratio = aspectRatioSelect?.value || '2:3';
    if (aspectRatioWrap) aspectRatioWrap.dataset.ratio = ratio;
  }

  function readToggleValue(group, fallback) {
    const active = group?.querySelector('.webui-masonry-toggle-btn.is-active');
    return active?.dataset.value || fallback;
  }

  function setToggleValue(group, value) {
    group?.querySelectorAll('.webui-masonry-toggle-btn').forEach((button) => {
      const active = button.dataset.value === value;
      button.classList.toggle('is-active', active);
      button.setAttribute('aria-pressed', active ? 'true' : 'false');
    });
  }

  function createSlot(index) {
    const tile = document.createElement('article');
    tile.className = 'webui-masonry-tile is-pending';

    const badge = document.createElement('div');
    badge.className = 'webui-masonry-tile-badge';
    badge.textContent = String(index);

    const body = document.createElement('div');
    body.className = 'webui-masonry-tile-body';

    const link = document.createElement('a');
    link.className = 'webui-masonry-tile-link';
    link.target = '_blank';
    link.rel = 'noopener';
    link.setAttribute('aria-label', text('webui.masonry.openImage', '打开图片'));
    link.title = text('webui.masonry.openImage', '打开图片');

    const img = document.createElement('img');
    img.alt = `image ${index}`;
    img.loading = 'lazy';
    link.appendChild(img);

    const label = document.createElement('div');
    label.className = 'webui-masonry-tile-label';

    const progressShell = document.createElement('div');
    progressShell.className = 'webui-masonry-tile-progress';

    const progressValue = document.createElement('div');
    progressValue.className = 'webui-masonry-tile-progress-value';

    const progressTrack = document.createElement('div');
    progressTrack.className = 'webui-masonry-tile-progress-track';

    const progressFill = document.createElement('div');
    progressFill.className = 'webui-masonry-tile-progress-fill';
    progressTrack.appendChild(progressFill);
    progressShell.appendChild(progressValue);
    progressShell.appendChild(progressTrack);

    tile.appendChild(badge);
    tile.appendChild(body);

    return {
      index,
      id: '',
      url: '',
      progress: 0,
      moderated: false,
      tile,
      body,
      link,
      img,
      label,
      progressShell,
      progressValue,
      progressFill,
      renderedState: '',
      renderedProgress: -1,
      renderedUrl: '',
    };
  }

  function createBatch(prompt, aspectRatio, quality, round) {
    const wrap = document.createElement('section');
    wrap.className = 'webui-masonry-batch';

    const head = document.createElement('header');
    head.className = 'webui-masonry-batch-head';

    const promptEl = document.createElement('div');
    promptEl.className = 'webui-masonry-batch-prompt';
    promptEl.textContent = prompt;

    const meta = document.createElement('div');
    meta.className = 'webui-masonry-batch-meta';

    const ratio = document.createElement('span');
    ratio.className = 'webui-masonry-batch-chip is-param';
    ratio.textContent = aspectRatio;

    const qualityChip = document.createElement('span');
    qualityChip.className = 'webui-masonry-batch-chip is-param';
    qualityChip.textContent = formatQualityLabel(quality);

    const roundLabel = document.createElement('span');
    roundLabel.className = 'webui-masonry-batch-chip is-round';
    roundLabel.textContent = formatRoundLabel(round);

    const count = document.createElement('span');
    count.className = 'webui-masonry-batch-chip is-count';
    count.textContent = `0/${IMAGE_COUNT}`;

    const state = document.createElement('span');
    state.className = 'webui-masonry-batch-chip is-state';
    state.dataset.state = 'generating';
    state.textContent = text('webui.masonry.statusGenerating', '正在生成');

    meta.appendChild(roundLabel);
    meta.appendChild(ratio);
    meta.appendChild(qualityChip);
    meta.appendChild(count);
    meta.appendChild(state);

    head.appendChild(promptEl);
    head.appendChild(meta);

    const grid = document.createElement('div');
    grid.className = 'webui-masonry-grid';
    grid.style.setProperty('--tile-aspect', aspectRatioCss(aspectRatio));

    const slots = Array.from({ length: IMAGE_COUNT }, (_, index) => createSlot(index + 1));
    slots.forEach((slot) => {
      renderSlot(slot);
      grid.appendChild(slot.tile);
    });

    wrap.appendChild(head);
    wrap.appendChild(grid);
    feed.prepend(wrap);
    setEmptyState();
    syncBatchGrid(grid);

    return {
      wrap,
      count,
      state,
      slots,
      round,
      prompt,
      aspectRatio,
      quality,
      completed: false,
      failed: false,
      finalized: false,
      readyCount: 0,
      filteredCount: 0,
    };
  }

  function updateBatchMeta(batch) {
    const completed = batch.readyCount;
    const filtered = batch.filteredCount;
    batch.count.textContent = `${completed}/${IMAGE_COUNT}`;

    if (!batch.finalized) {
      batch.state.dataset.state = 'generating';
      batch.state.textContent = text('webui.masonry.statusGenerating', '正在生成');
      return;
    }

    if (completed >= IMAGE_COUNT) {
      batch.state.dataset.state = 'success';
      batch.state.textContent = text('webui.masonry.statusSuccess', '生成成功');
      return;
    }

    if (completed > 0 || (completed === 0 && filtered > 0 && filtered < IMAGE_COUNT)) {
      batch.state.dataset.state = 'partial';
      batch.state.textContent = text('webui.masonry.statusPartialFailure', '部分失败');
      return;
    }

    batch.state.dataset.state = 'failed';
    batch.state.textContent = text('webui.masonry.statusBatchFailed', '生成失败');
  }

  function markBatchFailed(batch) {
    if (!batch || batch.finalized) return;
    batch.failed = true;
    batch.finalized = true;
    updateBatchMeta(batch);
  }

  function markBatchStopped(batch) {
    if (!batch || batch.finalized) return;
    batch.finalized = true;
    updateBatchMeta(batch);
  }

  function renderSlot(slot) {
    const nextState = slot.url ? 'ready' : (slot.moderated ? 'filtered' : 'pending');
    slot.tile.classList.toggle('is-pending', nextState === 'pending');
    slot.tile.classList.toggle('is-ready', nextState === 'ready');
    slot.tile.classList.toggle('is-filtered', nextState === 'filtered');

    if (nextState === 'ready') {
      if (slot.renderedUrl !== slot.url) {
        slot.link.href = slot.url;
        slot.img.src = slot.url;
        slot.renderedUrl = slot.url;
      }
      if (slot.renderedState !== nextState) slot.body.replaceChildren(slot.link);
      slot.renderedState = nextState;
      return;
    }

    slot.renderedUrl = '';
    if (nextState === 'filtered') {
      slot.label.textContent = text('webui.masonry.batchFiltered', '已过滤');
      if (slot.renderedState !== nextState) slot.body.replaceChildren(slot.label);
      slot.renderedState = nextState;
      return;
    }

    const progress = Math.max(0, Math.min(99, slot.progress || 0));
    if (slot.renderedProgress !== progress) {
      slot.progressValue.textContent = `${progress}%`;
      slot.progressFill.style.width = `${progress}%`;
      slot.renderedProgress = progress;
    }
    if (slot.renderedState !== nextState) slot.body.replaceChildren(slot.progressShell);
    slot.renderedState = nextState;
  }

  function slotOutcome(slot) {
    if (slot.url && !slot.moderated) return 'ready';
    if (slot.moderated) return 'filtered';
    return 'pending';
  }

  function updateBatchCounts(batch, previousOutcome, nextOutcome) {
    if (previousOutcome === nextOutcome) return false;
    if (previousOutcome === 'ready') batch.readyCount = Math.max(0, batch.readyCount - 1);
    if (previousOutcome === 'filtered') batch.filteredCount = Math.max(0, batch.filteredCount - 1);
    if (nextOutcome === 'ready') batch.readyCount += 1;
    if (nextOutcome === 'filtered') batch.filteredCount += 1;
    return true;
  }

  function findSlot(batch, payload) {
    const imageId = String(payload.image_id || '').trim();
    const order = Number(payload.order);
    let slot = null;

    if (imageId) slot = batch.slots.find((item) => item.id === imageId) || null;
    if (!slot && Number.isInteger(order) && order >= 0 && order < batch.slots.length) {
      const orderedSlot = batch.slots[order] || null;
      if (orderedSlot && !orderedSlot.url && !orderedSlot.moderated) {
        slot = orderedSlot;
      }
    }
    if (!slot) {
      slot = batch.slots.find((item) => !item.url && !item.moderated) || null;
    }
    if (!slot) {
      slot = batch.slots.find((item) => !item.id && !item.url && !item.moderated) || batch.slots[0];
    }
    if (slot && imageId) slot.id = imageId;
    return slot;
  }

  function syncBatch(batch, payload) {
    const slot = findSlot(batch, payload);
    if (!slot) return;
    const previousOutcome = slotOutcome(slot);

    if (payload.type === 'progress') {
      slot.progress = Number(payload.progress) || slot.progress || 0;
    } else if (payload.type === 'image') {
      slot.progress = 100;
      slot.url = String(payload.url || '').trim();
      slot.moderated = false;
    } else if (payload.type === 'moderated') {
      slot.progress = 100;
      slot.url = '';
      slot.moderated = true;
    }

    const nextOutcome = slotOutcome(slot);
    const countsChanged = updateBatchCounts(batch, previousOutcome, nextOutcome);
    renderSlot(slot);
    if (countsChanged || payload.type !== 'progress') updateBatchMeta(batch);
  }
