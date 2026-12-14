(() => {
  'use strict';
  const t = (key, ...args) => globalThis.MoMoChatLocalization ? MoMoChatLocalization.text(key, ...args) : key.replace(/\{(\d+)\}/g, (_, i) => String(args[Number(i)] ?? ''));
  const core = MoMoChatCore, root = document.querySelector('#transcript');
  const historyLoader = document.querySelector('#history-loader');
  const working = document.querySelector('#working');
  const responseSlot = document.querySelector('#response-slot');
  const activityMark = working.querySelector('.activity-mark');
  const brandMotion = MoMoCreateBrandMotion(activityMark);
  const motionPreference = window.matchMedia('(prefers-reduced-motion: reduce)');
  const pin = new core.PinState(), views = new Map();
  let latest = null, session = null, first = true, frame = null, previousBusy = false, previousStopped = false;
  let waitingKey = null, waitingSince = 0, waitingTimer = null;
  let previousActivity = 'idle';
  let reduced = false, pageSuspended = false, userScrolling = false, wheelScrolling = false, wheelTimer;
  let restoring = null, restoreEpoch = 0, readingTimer = null, lastReading = null;
  let focusedRequest = null, openingChat = false, newMessageBelow = null;
  let entryGuard = null, entryGuardEpoch = 0, entryGuardSettleDeadline = 0;
  let lastEntryKind = 'bottom', lastEntryMessageID = null;
  let hasUserScrolled = false, lastHeaderInset = null;
  let loadingOlder = false, loadingOlderTimer = null, loadOlderDebounce = null;
  let pendingPrependAnchor = null;
  let internalScrollDepth = 0;
  const nativeScrollTo = window.scrollTo.bind(window);
  function internalScrollTo(top) {
    internalScrollDepth += 1;
    try { nativeScrollTo({ top, behavior: 'auto' }); }
    finally { internalScrollDepth -= 1; }
  }
  window.scrollTo = function(...args) {
    if (internalScrollDepth === 0) {
      hasUserScrolled = true;
      openingChat = false;
      cancelScrollIntent();
    }
    const result = nativeScrollTo(...args);
    if (internalScrollDepth === 0) {
      const height = currentScrollHeight();
      const near = Math.ceil(window.scrollY + window.innerHeight) >= Math.floor(height - 8);
      pin.pinned = near;
      pin.top = window.scrollY;
    }
    return result;
  };
  let jumpMotion = null;
  const jump = document.querySelector('#jump');
  let lastJumpHidden = jump.hidden, lastJumpText = jump.textContent, lastJumpHasNew = false, lastJumpAria = jump.getAttribute('aria-label') || '';
  let cachedScrollHeight = 0;
  let bubbleSyncFrame = null, bubbleSyncTimer = null, lastBubbleRegionsSig = null;
  let referenceNowMs = Date.now(), previousTurnCount = -1;
  const choiceSpecs = new Map(), choiceStates = new Map();
  const post = (type, value) => window.webkit?.messageHandlers?.chat?.postMessage({ type, value });
  const escape = text => text.replace(/[&<>"']/g, c => ({ '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;' }[c]));
  core.installRecordingSourceLinks(marked);
  marked.use({
    renderer: {
      html(token) { return escape(token.text); },
      image(token) { return escape(token.text || t("图片")); },
      checkbox(token) {
        return `<span role="img" aria-label="${token.checked ? t("已完成") : t("未完成")}">${token.checked ? '☑' : '☐'}</span> `;
      }
    },
    extensions: [{
      name: 'mathBlock', level: 'block', start: source => source.indexOf('$$'),
      tokenizer(source) {
        const match = /^\$\$\s*\n?([\s\S]+?)\$\$(?:\n|$)/.exec(source);
        return match ? { type:'mathBlock', raw:match[0], text:match[1], display:true } : undefined;
      }, renderer: math
    }, {
      name: 'mathInline', level:'inline', start: source => source.indexOf('$'),
      tokenizer(source) {
        const match = /^\$([^$\n]+?)\$(?!\$)/.exec(source);
        return match && !/^\s|\s$/.test(match[1]) ? { type:'mathInline', raw:match[0], text:match[1], display:false } : undefined;
      }, renderer: math
    }]
  });
  function math(token) {
    return katex.renderToString(token.text, { displayMode:token.display, throwOnError:false,
      trust:false, maxExpand:1000, maxSize:20, output:'htmlAndMathml', strict:'ignore' });
  }
  function element(tag, className, text) {
    const result = document.createElement(tag);
    if (className) result.className = className;
    if (text !== undefined) result.textContent = text;
    return result;
  }
  function button(label, text, action) {
    const result = element('button', '', text); result.type = 'button';
    result.setAttribute('aria-label', label); result.dataset.action = action; return result;
  }
  function replyButton(label, action, svg) {
    const result = button(label, '', action);
    // Bundled application icon, never model HTML.
    result.innerHTML = svg;
    return result;
  }
  function syncActivityMotion() {
    const phase = working.dataset.phase;
    const selector = phase === 'thinking' ? '.reasoning-step[data-active=true] > summary' :
      phase === 'tool' ? '.tool-card[data-active=true] > summary' : null;
    const anchor = selector ? [...(root.lastElementChild?.querySelectorAll(selector) || [])].at(-1) : null;
    const target = anchor || working;
    // Reuse the original brand mark across activity phases and incremental snapshots.
    if (activityMark.parentElement !== target) target.prepend(activityMark);
    const visibleActivity = Boolean(anchor) || (!working.hidden && phase !== 'contextFailed');
    const active = visibleActivity && !pageSuspended && !document.hidden && !reduced && !motionPreference.matches;
    working.dataset.animating = String(active && !working.hidden);
    document.documentElement.dataset.activityAnimating = String(active);
    brandMotion.update(visibleActivity && phase !== 'waiting', reduced || motionPreference.matches);
  }
  function getChoiceState(id) {
    let state = choiceStates.get(id);
    if (!state) { state = { selected: new Set(), status: 'open', sentText: '' }; choiceStates.set(id, state); }
    return state;
  }
  function renderChoiceCard(card, spec) {
    const state = getChoiceState(spec.id);
    card.dataset.choiceId = spec.id;
    card.dataset.multi = spec.multi ? 'true' : 'false';
    card.dataset.status = state.status;
    card.replaceChildren();
    if (spec.title) card.append(element('div', 'momo-choice-title', spec.title));
    if (state.status === 'submitted') {
      const done = element('div', 'momo-choice-done');
      done.append(element('span', 'momo-choice-done-badge', t('已发送')));
      done.append(element('span', 'momo-choice-done-text', state.sentText.replace(/\n+/g, ' · ')));
      card.append(done);
      return;
    }
    if (state.status === 'dismissed') {
      card.append(element('div', 'momo-choice-dismissed', t('已跳过')));
      return;
    }
    const list = element('div', 'momo-choice-list');
    spec.options.forEach((opt, idx) => {
      const picked = state.selected.has(idx);
      const row = element('button', 'momo-choice-opt');
      row.type = 'button';
      row.dataset.action = 'choiceToggle';
      row.dataset.choiceId = spec.id;
      row.dataset.index = String(idx);
      row.setAttribute('aria-pressed', picked ? 'true' : 'false');
      if (picked) row.classList.add('selected');
      const box = element('span', spec.multi ? 'momo-choice-box' : 'momo-choice-radio', picked && spec.multi ? '✓' : '');
      const copy = element('span', 'momo-choice-copy');
      copy.append(element('span', 'momo-choice-label', opt.label));
      if (opt.detail) copy.append(element('span', 'momo-choice-detail', opt.detail));
      row.append(box, copy);
      list.append(row);
    });
    card.append(list);
    const actions = element('div', 'momo-choice-actions');
    const count = state.selected.size;
    const submitText = spec.multi && count > 0 ? `${spec.submitLabel} (${count})` : spec.submitLabel;
    const submitBtn = element('button', 'momo-choice-submit', submitText);
    submitBtn.type = 'button';
    submitBtn.dataset.action = 'choiceSubmit';
    submitBtn.dataset.choiceId = spec.id;
    submitBtn.disabled = count === 0;
    const dismissBtn = element('button', 'momo-choice-dismiss', spec.dismissLabel);
    dismissBtn.type = 'button';
    dismissBtn.dataset.action = 'choiceDismiss';
    dismissBtn.dataset.choiceId = spec.id;
    actions.append(submitBtn, dismissBtn);
    card.append(actions);
  }
  function buildChoiceCard(spec) {
    choiceSpecs.set(spec.id, spec);
    const card = element('div', 'momo-choice-card');
    renderChoiceCard(card, spec);
    return card;
  }
  function sanitized(html) {
    const template = document.createElement('template');
    template.innerHTML = DOMPurify.sanitize(html, {
      USE_PROFILES:{ html:true, mathMl:true },
      FORBID_TAGS:['img','iframe','form','input','object','embed','video','audio','style'],
      FORBID_ATTR:['id','name'],
      ALLOWED_URI_REGEXP:/^(?:https?:\/\/|momoagent:\/\/(?:source|memory)\/)/i
    });
    template.content.querySelectorAll('table').forEach(table => {
      const wrapper = element('div','table-scroll'); wrapper.tabIndex = 0;
      wrapper.setAttribute('role','region'); wrapper.setAttribute('aria-label',t("表格，可横向滚动"));
      table.replaceWith(wrapper); wrapper.append(table);
    });
    template.content.querySelectorAll('pre').forEach(pre => {
      const code = pre.querySelector('code'), language = (code?.className.replace('language-','') || 'text').trim();
      if (language.toLowerCase() === 'momo-choices' && code) {
        const spec = core.parseChoiceSpec(code.textContent || '');
        if (spec) {
          pre.replaceWith(buildChoiceCard(spec));
          return;
        }
      }
      const wrapper = element('div','code-wrap'), header = element('div','code-head');
      if (code && hljs.getLanguage(language)) {
        code.innerHTML = DOMPurify.sanitize(hljs.highlight(code.textContent,{ language,ignoreIllegals:true }).value,
          { USE_PROFILES:{ html:true } });
      }
      header.append(element('span','',language));
      pre.replaceWith(wrapper); wrapper.append(header,pre);
    });
    template.content.querySelectorAll('code').forEach(code => {
      if (code.closest('pre,a')) return;
      const raw = (code.textContent || '').trim();
      if (/^(?:(?:projects|topics|people|journal)\/[^\s/]+\.md|BRIEFING\.md|MEMORY\.md|USER\.md)$/i.test(raw)) {
        const link = element('a','memory-note-link',`📔 ${raw}`);
        link.href = 'momoagent://memory/' + raw.split('/').map(encodeURIComponent).join('/');
        link.rel = 'noopener noreferrer';
        code.replaceWith(link);
      }
    });
    template.content.querySelectorAll('a').forEach(link => {
      link.rel = 'noopener noreferrer';
      const href = link.getAttribute('href') || '';
      if (core.isRecordingSourceURL(href)) {
        link.classList.add('recording-source');
        // Autolinks and model-authored links whose label is the raw URL are also compact.
        if (link.textContent.trim() === href) link.textContent = t("查看录音");
      } else if (/^momoagent:\/\/memory\//i.test(href)) {
        link.classList.add('memory-note-link');
      }
    });
    return template.content;
  }
  function selectionIntersects(node) {
    const selection = window.getSelection();
    return selection && !selection.isCollapsed && [...Array(selection.rangeCount).keys()]
      .some(index => selection.getRangeAt(index).intersectsNode(node));
  }
  function unwrapFades(node) {
    node.querySelectorAll('span.delta-fade,span.delta-run').forEach(span => {
      span.replaceWith(...span.childNodes);
    });
    node.normalize();
  }
  function morphChildren(target, incoming, animate) {
    const next = [...incoming.childNodes];
    next.forEach((node, index) => {
      const old = target.childNodes[index];
      if (!old) { target.append(node); if (animate && node.nodeType === 1) node.classList.add('delta-enter'); return; }
      if (old.nodeType !== node.nodeType || old.nodeName !== node.nodeName) { old.replaceWith(node); return; }
      if (node.nodeType === 3) {
        if (old.nodeValue === node.nodeValue) return;
        const text = node.nodeValue || '', prefix = core.stablePrefix(old.nodeValue || '',text);
        if (animate && text.startsWith(prefix) && prefix) {
          const span = element('span','delta-fade',text.slice(prefix.length));
          // A span is flattened before the next patch, so source text never accumulates wrappers.
          const run = element('span','delta-run'); run.append(document.createTextNode(prefix),span);
          old.replaceWith(run);
        } else old.nodeValue = text;
        return;
      }
      for (const attr of [...old.attributes]) if (!node.hasAttribute(attr.name)) old.removeAttribute(attr.name);
      for (const attr of [...node.attributes]) if (old.getAttribute(attr.name) !== attr.value) old.setAttribute(attr.name,attr.value);
      morphChildren(old,node,animate);
    });
    while (target.childNodes.length > next.length) target.lastChild.remove();
  }
  function patchMarkdown(view, text, streaming, animate) {
    if (view.lastText === text && view.lastStreaming === streaming) return;
    if (selectionIntersects(view.node)) return;
    const chunks = view.document.update(text,streaming), kept = new Set();
    chunks.forEach((chunk,index) => {
      kept.add(chunk.id);
      let item = view.chunks.get(chunk.id);
      if (!item) {
        item = { node:element('div','md-chunk'), html:null }; item.node.dataset.chunk = chunk.id;
        view.chunks.set(chunk.id,item);
      }
      if (item.html !== chunk.html) {
        unwrapFades(item.node);
        morphChildren(item.node,sanitized(chunk.html),animate && !reduced);
        item.html = chunk.html;
      }
      const position = view.node.children[index];
      if (position !== item.node) view.node.insertBefore(item.node,position || null);
    });
    for (const [id,item] of view.chunks) if (!kept.has(id)) { item.node.remove(); view.chunks.delete(id); }
    view.lastText = text; view.lastStreaming = streaming;
  }
  function makeProse(part, hydrated) {
    return { node:element('section','prose'), document:new core.MarkdownStream(marked), chunks:new Map(),
      target:part.text, shown:hydrated || !part.streaming ? part.text : '', streaming:part.streaming,
      lastText:null, lastStreaming:null };
  }
  function processView(part) {
    const node = element('div','process-group'), disclosure = element('details','process-disclosure');
    const summary = element('summary'), label = element('span','process-label');
    const body = element('div','process-steps'), receipts = element('div','action-results');
    summary.append(label,element('span','chevron','›'));
    summary.addEventListener('click',() => { cancelScrollIntent(); pin.pinned = false; });
    disclosure.append(summary,body); node.append(disclosure,receipts);
    return { node, disclosure, summary, label, body, receipts, completed:false, cards:new Map(), steps:new Map() };
  }
  function updateProcess(view, part, busy, completed) {
    const finishing = completed && !view.completed;
    view.node.dataset.completed = String(completed);
    view.summary.hidden = !completed;
    if (!completed) view.disclosure.open = true;
    else if (finishing) view.disclosure.open = false;
    const hasTools = part.steps.some(step => step.type === 'tool');
    const hasReasoning = part.steps.some(step => step.type === 'reasoning');
    view.label.textContent = hasTools ? `${hasReasoning ? t("思考与工具") : t("工具调用")} · ${core.processSummary(part.steps,false)}` : t("思考过程");
    const running = part.steps.some(step => step.type === 'tool' && ['pending','running'].includes(step.tool.state));
    const active = busy && (running || part.steps.at(-1)?.type === 'reasoning');
    view.node.dataset.state = active ? 'running' : 'settled';
    const visibleCards = new Set();
    for (const step of part.steps) {
      if (step.type !== 'tool') continue;
      const receipt = core.actionReceipt(step.tool);
      if (!receipt) continue;
      visibleCards.add(receipt.actionID);
      let card = view.cards.get(receipt.actionID);
      const signature = JSON.stringify(receipt);
      if (!card) { card = {node:element('section','system-action-card'),signature:null}; view.cards.set(receipt.actionID,card); view.receipts.append(card.node); }
      if (card.signature === signature) continue;
      const content = core.actionCard(step.tool,receipt);
      card.node.dataset.kind = content.kind; card.node.dataset.state = content.state;
      const button = element('button','action-card-open');
      button.type = 'button'; button.addEventListener('click',() => post('systemAction',{actionID:receipt.actionID,sessionID:latest.sessionID}));
      button.setAttribute('aria-label',t("{0}：{1}，{2}，查看或修改", content.kindLabel, content.title, content.status));
      const head = element('div','action-card-head'), symbol = document.createElementNS('http://www.w3.org/2000/svg','svg');
      symbol.setAttribute('viewBox','0 0 32 32'); symbol.setAttribute('aria-hidden','true');
      const paths = {alarm:['M23 17a7 7 0 1 1-14 0 7 7 0 0 1 14 0Z','M16 13v5l3 2M7 8l-3 3m21-3 3 3M11 25l-2 3m12-3 2 3'],reminder:['M8 6h17v22H7V7M11 3v6m10-6v6','m11 17 3 3 7-7'],event:['M5 8h22v20H5ZM5 13h22M11 4v7m10-7v7','M11 18h3m4 0h3m-10 5h3']};
      for (const d of paths[content.kind] || paths.event) { const path = document.createElementNS(symbol.namespaceURI,'path'); path.setAttribute('d',d); symbol.append(path); }
      const arrow = document.createElementNS(symbol.namespaceURI,'svg'); arrow.setAttribute('viewBox','0 0 32 32'); arrow.setAttribute('aria-hidden','true'); arrow.classList.add('action-card-arrow');
      const arrowPath = document.createElementNS(symbol.namespaceURI,'path'); arrowPath.setAttribute('d','m8 24 16-16M8 8h16v16'); arrow.append(arrowPath);
      head.append(symbol,element('span','action-card-status',content.status),arrow);
      button.append(head);
      if (content.kind === 'alarm' && content.time) button.append(element('div','action-card-time',content.time));
      button.append(element('strong','action-card-title',content.title));
      if (content.kind !== 'alarm' && content.time) button.append(element('div','action-card-when',content.time));
      if (content.detail) button.append(element('p','action-card-detail',content.detail));
      card.node.replaceChildren(button); card.signature = signature;
    }
    for (const [id,card] of view.cards) if (!visibleCards.has(id)) { card.node.remove(); view.cards.delete(id); }
    const ids = new Set();
    part.steps.forEach((step,index) => {
      ids.add(step.id); let item = view.steps.get(step.id);
      if (!item) {
        const reasoning = step.type === 'reasoning';
        const node = element('details',reasoning ? 'process reasoning-step' : 'step tool-card');
        const content = element('div',reasoning ? 'process-body step-content' : 'step-content');
        const summary = element('summary');
        if (reasoning) summary.append(element('span','process-title'),element('span','chevron','›'));
        else summary.append(element('span','step-icon'),element('span','step-label'),element('span','badge'),element('span','chevron','›'));
        node.append(summary);
        summary.addEventListener('click',() => { item.touched = true; cancelScrollIntent(); pin.pinned = false; });
        node.append(content);
        node.dataset.step = step.id;
        item = { node, content, signature:null, touched:false }; view.steps.set(step.id,item);
      }
      if (step.type === 'reasoning') {
        const thinking = busy && !running && part.steps.at(-1)?.id === step.id;
        item.node.dataset.active = String(thinking);
        const title = item.node.querySelector('.process-title');
        title.textContent = thinking ? t("正在思考") : t("思考过程");
        title.classList.toggle('activity-shimmer',thinking);
        // The completed group's disclosure owns reasoning visibility, so one tap reveals it.
        if (completed) item.node.open = true;
        else if (!item.touched) item.node.open = thinking;
      } else {
        const active = busy && ['pending','running'].includes(core.toolDisplayState(step.tool));
        item.node.dataset.active = String(active);
      }
      const signature = JSON.stringify(step);
      if (item.signature !== signature) {
        if (step.type === 'reasoning') {
          item.content.replaceChildren(element('div','reasoning',step.redacted ? t("此模型未公开思考内容。") : step.text || t("此模型未提供可展示的思考内容。")));
        } else {
          const label = item.node.querySelector('.step-label'), badge = item.node.querySelector('.badge');
          const icon = item.node.querySelector('.step-icon');
          const tool = step.tool, displayState = core.toolDisplayState(tool), working = ['pending','running'].includes(displayState);
          label.replaceChildren(element('span','tool-name',core.toolLabel(tool)));
          const preview = core.toolPreview(tool);
          if (preview) label.append(element('span','step-preview',preview));
          icon.className = working ? 'step-icon loading-dot' : 'step-icon';
          icon.innerHTML = working ? '' : displayState === 'succeeded'
            ? '<svg aria-hidden="true" viewBox="0 0 20 20" fill="none"><path d="m5 10 3.2 3.2L15 6.5" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>'
            : '<svg aria-hidden="true" viewBox="0 0 20 20" fill="none"><path d="M5 10h10" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg>';
          badge.textContent = { failed:t("失败"), interrupted:t("已中断"), pending:t("等待中"), running:t("进行中"), succeeded:'', outcome_unknown:t("待核对"), needs_permission:t("待连接"), needs_clarification:t("待补充"), conflict:t("已变化") }[displayState];
          badge.className = `badge ${displayState}`;
          item.content.replaceChildren();
          const outcome = core.toolOutcome(tool);
          if (preview) item.content.append(element('p','tool-query',preview));
          if (outcome) {
            item.content.append(element('p','tool-outcome',outcome.summary));
            if (outcome.text) item.content.append(element('div','tool-excerpt',outcome.text));
            if (outcome.more) item.content.append(element('p','tool-more',t("还有更多结果")));
          } else if (tool.output != null) item.content.append(element('pre','tool-output',pretty(tool.output)));
          else if (tool.state === 'interrupted') item.content.append(element('p','',t("执行已中断，没有确认完成结果。")));
          else item.content.append(element('p','tool-outcome',working ? t("正在执行，结果会显示在这里。") : t("未返回结果。")));
        }
        item.signature = signature;
      }
      item.node.querySelector('.tool-name')?.classList.toggle('activity-shimmer',item.node.dataset.active === 'true');
      if (finishing && step.type === 'tool') item.node.open = false;
      if (view.body.children[index] !== item.node) view.body.insertBefore(item.node,view.body.children[index] || null);
    });
    for (const [id,item] of view.steps) if (!ids.has(id)) { item.node.remove(); view.steps.delete(id); }
    view.completed = completed;
    return finishing;
  }
  function pretty(text) {
    let result = text;
    try { result = JSON.stringify(JSON.parse(text),null,2); } catch { /* Plain tool output is valid. */ }
    return result.length > 24000 ? result.slice(0,24000) + t("\n…显示已截短；原始执行结果仍保存在会话中。") : result;
  }
  function renderTurns(hydrated) {
    const items = core.turns(latest.messages), kept = new Set();
    if (hydrated || items.length !== previousTurnCount || Number.isFinite(latest.nowMs)) {
      referenceNowMs = Number.isFinite(latest.nowMs) ? latest.nowMs : Date.now();
      previousTurnCount = items.length;
    }
    let previousMarkerSentAtMs = null;
    const receiptIndex = items.findLastIndex(turn => turn.role === 'user');
    const finishing = items.some((turn,index) => core.replyFinished(turn,latest.busy && index === items.length - 1) &&
      [...(views.get(turn.id)?.pieces.values() || [])].some(piece => piece.type === 'process' && !piece.completed));
    const firstNode = root.firstElementChild;
    const firstNodeSourceIds = firstNode ? JSON.parse(firstNode.dataset.sourceIds || '[]') : [];
    const prepending = !hydrated && items.length > 0 && firstNode && firstNode.dataset.message !== items[0].id &&
      items.some(turn => turn.id === firstNode.dataset.message
        || (firstNodeSourceIds.length > 0 && turn.messageIDs.some(id => firstNodeSourceIds.includes(id))));
    const loaderWillChange = historyLoader ? willHistoryLoaderChange() : false;
    const shouldPreserveAnchor = ((prepending || loaderWillChange) && !pin.pinned)
      || (finishing && !pin.pinned && !restoring && !entryGuard && !userScrolling && !wheelScrolling);
    const anchor = shouldPreserveAnchor ?
      [...root.querySelectorAll('.md-chunk,.user-bubble,.system-action-card')].find(node => {
        const rect = node.getBoundingClientRect(); return rect.height > 0 && rect.bottom > headerInset() && rect.top < innerHeight;
      }) : null;
    const anchorTop = anchor?.getBoundingClientRect().top;
    syncHistoryLoader();
    let collapsed = false;
    const replacingOutgoing = [...views.keys()].some(id => id.startsWith('outgoing-'));
    items.forEach((turn,index) => {
      kept.add(turn.id); let view = views.get(turn.id);
      if (!view) {
        const node = element('article',`turn ${turn.role}`), parts = element('div','parts');
        if (!hydrated && !prepending && turn.role === 'assistant') node.classList.add('assistant-enter');
        node.dataset.message = turn.id;
        if (turn.role !== 'system') node.setAttribute('aria-label',turn.role === 'user' ? t("你") : t("助理"));
        node.append(parts); view = { node, parts, pieces:new Map(), actions:null, timestamp:null, sentAtMs:null }; views.set(turn.id,view);
      }
      if (view.sentAtMs == null && Number.isFinite(turn.sentAtMs)) view.sentAtMs = turn.sentAtMs;
      let marker = null;
      if (turn.role !== 'system' && Number.isFinite(view.sentAtMs)) {
        if (core.shouldShowTimestampMarker(previousMarkerSentAtMs, view.sentAtMs)) {
          marker = {
            iso: new Date(view.sentAtMs).toISOString(),
            label: core.formatTimestampMarker(view.sentAtMs, referenceNowMs)
          };
          previousMarkerSentAtMs = view.sentAtMs;
        }
      }
      view.node.dataset.hasTimestamp = String(Boolean(marker));
      if (marker) {
        if (!view.timestamp) {
          const wrap = element('div','turn-timestamp'), time = element('time');
          wrap.setAttribute('data-markdown-copy','exclude');
          wrap.append(time);
          view.node.insertBefore(wrap,view.parts);
          view.timestamp = { wrap, time, iso:null, label:null };
        }
        if (view.timestamp.iso !== marker.iso) {
          view.timestamp.time.setAttribute('datetime',marker.iso);
          view.timestamp.iso = marker.iso;
        }
        if (view.timestamp.label !== marker.label) {
          view.timestamp.time.textContent = marker.label;
          view.timestamp.label = marker.label;
        }
      } else if (view.timestamp) {
        view.timestamp.wrap.remove();
        view.timestamp = null;
      }
      // Capture IDs from the snapshot actually rendered into this DOM node.
      view.node.dataset.sourceIds = JSON.stringify(turn.messageIDs);
      const currentBusy = latest.busy && index === items.length - 1;
      const completed = core.replyFinished(turn,currentBusy);
      const busy = currentBusy && !completed;
      if (turn.role === 'user') {
        const showReceipt = ['delivered','read'].includes(turn.delivery) && index === receiptIndex && !items.slice(index + 1).some(item => item.role === 'assistant');
        const signature = JSON.stringify([turn.text, turn.attachments.map(item => [item.attachmentID,item.name,item.preview,item.format,item.size])]);
        if (view.userSignature !== signature) {
          const firstBubble = view.userSignature === undefined;
          view.userSignature = signature;
          const nodes = [];
          if (turn.attachments.length) {
            const attachments = element('div','message-attachments');
            for (const item of turn.attachments) {
              const card = element('button','message-attachment');
              card.type = 'button'; card.setAttribute('aria-label',t("预览{0}", item.name || t("附件")));
              card.addEventListener('click',() => post('attachment',{attachmentID:item.attachmentID,sessionID:latest.sessionID}));
              if (typeof item.preview === 'string' && /^data:image\/jpeg;base64,[A-Za-z0-9+/=]+$/.test(item.preview)) {
                card.classList.add('is-image');
                const image = element('img','attachment-preview'); image.src = item.preview; image.alt = ''; image.decoding = 'async'; card.append(image);
              } else {
                card.append(element('span','attachment-name',item.name || t("附件")),
                  element('span','attachment-size',item.size || ''),element('span','attachment-format',item.format || t("文件")));
              }
              attachments.append(card);
            }
            nodes.push(attachments);
          }
          const bubble = element('div','user-bubble',turn.text);
          bubble.dataset.bubbleId = `${turn.id}:user`;
          bubble.dataset.copyText = turn.text;
          if (!hydrated && !prepending && firstBubble && !replacingOutgoing) bubble.classList.add('user-enter');
          if (turn.text) {
            const row = element('div','user-message-row'); row.append(bubble);
            nodes.push(row);
          }
          view.parts.replaceChildren(...nodes);
        }
        // Patch delivery details separately to preserve the bubble and attachment cards.
        let failure = view.parts.querySelector('.delivery-failure');
        if (turn.delivery === 'failed') {
          if (!failure) {
            failure = element('div','delivery-failure');
            failure.setAttribute('data-markdown-copy','exclude');
            const reason = element('span','delivery-error');
            const retry = element('button','delivery-retry');
            retry.type = 'button';
            retry.addEventListener('click',() => post('retryMessage',{turnID:retry.dataset.turn,sessionID:latest.sessionID}));
            failure.append(reason, retry);
            view.parts.insertBefore(failure,view.parts.querySelector('.read-receipt'));
          }
          const [reason,retry] = failure.children;
          const error = turn.deliveryError || t('发送失败');
          const action = turn.deliveryAction || t('重试');
          if (reason.textContent !== error) reason.textContent = error;
          if (retry.textContent !== action) retry.textContent = action;
          retry.dataset.turn = turn.turnID;
          retry.setAttribute('aria-label',turn.deliveryAction || t('发送失败，点击重试'));
        } else { failure?.remove(); }
        // Dots keeps the receipt independent of the outgoing bubble and animates
        // only its opacity (initial:false). Its reserved space must not reflow history.
        let receipt = view.parts.querySelector('.read-receipt');
        const receiptLabel = t(turn.delivery === 'read' ? '已读' : '已送达');
        if (!receipt) {
          receipt = element('div','read-receipt',receiptLabel);
          receipt.setAttribute('role','status');
          receipt.setAttribute('data-markdown-copy','exclude');
          view.parts.append(receipt);
        }
        if (receipt.textContent !== receiptLabel) receipt.firstChild.nodeValue = receiptLabel;
        receipt.setAttribute('aria-hidden',String(!showReceipt || (!turn.text && !turn.attachments.length)));
      } else if (turn.role === 'system') {
        if (view.statusText !== turn.text) {
          view.statusText = turn.text;
          view.parts.replaceChildren(element('div','run-status',turn.text));
        }
      } else {
        collapsed = patchAssistantTurn(view, turn, busy, completed, hydrated || prepending) || collapsed;
      }
      if (root.children[index] !== view.node) root.insertBefore(view.node,root.children[index] || null);
    });
    for (const [id,view] of views) if (!kept.has(id)) { view.node.remove(); views.delete(id); }
    cachedScrollHeight = 0;
    if ((collapsed || prepending || loaderWillChange) && anchor?.isConnected) {
      const top = scrollY + anchor.getBoundingClientRect().top - anchorTop;
      internalScrollTo(Math.max(0,Math.min(maximumScrollTop(true),top)));
      pin.top = scrollY;
      if (prepending && !pin.pinned) {
        pendingPrependAnchor = { node: anchor, top: anchorTop, framesLeft: 2 };
      }
    }
    syncResponseFooter(items.at(-1), core.responseActivity(items,latest.busy && !latest.stopped,latest.stopped ? 'idle' : latest.contextState));
  }
  function desiredHistoryLoaderState() {
    if (!latest || !latest.hasOlderMessages) return { kind: 'hidden', text: '' };
    if (latest.loadingOlderMessages) return { kind: 'loading', text: '' };
    if (latest.olderMessagesError) return { kind: 'error', text: String(latest.olderMessagesError) };
    return { kind: 'hidden', text: '' };
  }
  function willHistoryLoaderChange() {
    if (!historyLoader) return false;
    const next = desiredHistoryLoaderState();
    return historyLoader.dataset.state !== next.kind || (historyLoader.dataset.error || '') !== next.text;
  }
  function syncHistoryLoader() {
    if (!historyLoader) return;
    const next = desiredHistoryLoaderState();
    if (historyLoader.dataset.state === next.kind && (historyLoader.dataset.error || '') === next.text) return;
    historyLoader.dataset.state = next.kind;
    historyLoader.dataset.error = next.text;
    if (next.kind === 'hidden') {
      historyLoader.hidden = true;
      historyLoader.replaceChildren();
      return;
    }
    historyLoader.hidden = false;
    if (next.kind === 'loading') {
      const spinner = element('span', 'history-spinner');
      spinner.setAttribute('aria-hidden', 'true');
      historyLoader.replaceChildren(spinner);
    } else {
      const msg = element('span', 'history-error-text', next.text);
      const retry = element('button', 'history-retry', t('重试'));
      retry.type = 'button';
      retry.dataset.action = 'loadOlder';
      historyLoader.replaceChildren(msg, retry);
    }
  }
  function patchAssistantTurn(view, turn, busy, completed, hydrated) {
    let collapsed = false;
    const ids = new Set();
    turn.parts.forEach((part,position) => {
      ids.add(part.id); let piece = view.pieces.get(part.id);
      if (!piece) {
        piece = part.type === 'text' ? makeProse(part,hydrated) : processView(part);
        piece.node.dataset.part = part.id; piece.type = part.type; view.pieces.set(part.id,piece);
      }
      if (part.type === 'text') {
        piece.target = part.text; piece.streaming = part.streaming;
        piece.shown = piece.target;
        piece.node.dataset.bubbleId = `${turn.id}:${part.id}`;
        piece.node.dataset.messageId = turn.messageID || '';
        piece.node.dataset.copyText = part.text;
        patchMarkdown(piece,piece.shown,piece.streaming,!hydrated);
      } else {
        const toolStillRunning = part.steps.some(step => step.tool && ['running','pending'].includes(step.tool.state));
        collapsed = updateProcess(piece,part,busy && (position === turn.parts.length - 1 || toolStillRunning),completed) || collapsed;
      }
      if (view.parts.children[position] !== piece.node) view.parts.insertBefore(piece.node,view.parts.children[position] || null);
      piece.node.dataset.sourceMessage = part.messageID || '';
    });
    for (const [id,piece] of view.pieces) if (!ids.has(id)) { piece.node.remove(); view.pieces.delete(id); }
    if (turn.attachments.length) {
      const attachmentSignature = JSON.stringify(turn.attachments.map(item => [item.attachmentID,item.name,item.preview,item.format,item.size]));
      if (view.attachmentSignature !== attachmentSignature) {
        view.attachmentSignature = attachmentSignature;
        if (!view.assistantAttachments) {
          view.assistantAttachments = element('div','assistant-attachments');
          view.assistantAttachments.setAttribute('data-markdown-copy','exclude');
          view.node.insertBefore(view.assistantAttachments, view.actions || null);
        }
        const cards = [];
        for (const item of turn.attachments) {
          const card = element('button','assistant-attachment');
          card.type = 'button';
          const nameText = item.name || t("附件");
          const fmtRaw = String(item.format || '').trim();
          const fmtLower = fmtRaw.toLowerCase();
          if (fmtLower) card.dataset.format = fmtLower;
          card.setAttribute('aria-label',t("预览{0}", nameText));
          card.addEventListener('click',() => post('attachment',{attachmentID:item.attachmentID,sessionID:latest.sessionID}));
          const badge = element('span','assistant-attachment-badge',fmtRaw || t("文件"));
          const info = element('span','assistant-attachment-info');
          info.append(
            element('span','assistant-attachment-name',nameText),
            element('span','assistant-attachment-meta',item.size ? `${item.size} · ${t("点击查看")}` : t("点击查看"))
          );
          const chevron = element('span','assistant-attachment-chevron','›');
          chevron.setAttribute('aria-hidden','true');
          card.append(badge, info, chevron);
          cards.push(card);
        }
        view.assistantAttachments.replaceChildren(...cards);
      }
    } else if (view.assistantAttachments) {
      view.assistantAttachments.remove();
      view.assistantAttachments = null;
      view.attachmentSignature = null;
    }
    if (!view.actions) {
      view.actions = element('div','actions');
      view.actions.append(
        replyButton(t("重新生成回复"),'regenerate','<svg aria-hidden="true" viewBox="0 0 20 20" fill="none"><path d="M16 7a6.3 6.3 0 1 0 .2 5M16 3.5V7h-3.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>'),
        element('span','end-status')
      );
      view.node.append(view.actions);
    }
    view.actions.hidden = turn.state === 'streaming' || !turn.text || (latest.canRegenerate === false && !['failed','truncated'].includes(turn.state));
    view.actions.querySelector('[data-action=regenerate]').disabled = latest.busy;
    view.actions.querySelector('[data-action=regenerate]').hidden = latest.canRegenerate === false;
    view.actions.dataset.message = turn.messageID;
    view.actions.dataset.text = turn.text;
    view.actions.querySelector('.end-status').textContent = { failed:t("回复中断"), truncated:t("已达到回复长度上限") }[turn.state] || '';
    return collapsed;
  }
  function syncResponseFooter(last, activity) {
    const replyBusy = latest.busy && !latest.stopped && activity !== 'idle';
    const contextLabel = core.contextActivityLabel(activity);
    const waiting = latest.waitingForReply ?? (activity === 'waiting');
    // Reserve the reply slot as soon as the local outgoing message exists.
    // A server receipt reveals dots in that slot without scrolling every bubble.
    responseSlot.dataset.reserved = String(!latest.stopped && last?.role === 'user' && last.delivery !== 'failed');
    working.hidden = !waiting && !contextLabel;
    working.dataset.phase = waiting ? 'waiting' : activity;
    updateWaiting(waiting ? `${session}:${last?.id || 'new'}` : null,last?.role === 'assistant');
    if (contextLabel) working.querySelector('.working-label').textContent = contextLabel;
    working.querySelector('.working-label').classList.toggle('activity-shimmer',activity !== 'contextFailed');
    syncActivityMotion();
    if (latest.stopped && !previousStopped) {
      document.querySelector('#announcer').textContent = t("已停止回复");
    } else if (!latest.stopped && contextLabel && activity !== previousActivity) {
      document.querySelector('#announcer').textContent = contextLabel;
    } else if (!latest.stopped && previousBusy !== replyBusy) {
      document.querySelector('#announcer').textContent = replyBusy ? t("助理正在回复") :
        last?.state === 'failed' ? t("回复中断") : t("回复已完成");
    }
    previousBusy = replyBusy; previousStopped = !!latest.stopped;
    previousActivity = activity;
    follow();
  }
  function patchTailMessage(tailMessage) {
    if (!latest || !Array.isArray(latest.messages) || !latest.messages.length || !tailMessage || tailMessage.role !== 'assistant') {
      if (latest && tailMessage) renderTurns(false);
      return false;
    }
    const lastIdx = latest.messages.length - 1;
    latest.messages[lastIdx] = tailMessage;
    let tailStart = lastIdx;
    while (tailStart > 0 && latest.messages[tailStart - 1].role === 'assistant' && latest.messages[tailStart - 1].turnID === tailMessage.turnID) {
      tailStart--;
    }
    const tailTurns = core.turns(latest.messages.slice(tailStart));
    const turn = tailTurns.length === 1 ? tailTurns[0] : null;
    const view = turn ? views.get(turn.id) : null;
    if (!turn || !view || root.lastElementChild !== view.node) {
      renderTurns(false);
      return false;
    }
    view.node.dataset.sourceIds = JSON.stringify(turn.messageIDs);
    const currentBusy = latest.busy;
    const completed = core.replyFinished(turn, currentBusy);
    patchAssistantTurn(view, turn, currentBusy && !completed, completed, false);
    cachedScrollHeight = 0;
    syncResponseFooter(turn, core.responseActivity([turn], latest.busy && !latest.stopped, latest.stopped ? 'idle' : latest.contextState));
    return true;
  }
  function updateWaiting(key, afterTool) {
    if (waitingTimer !== null) { clearTimeout(waitingTimer); waitingTimer = null; }
    if (key !== waitingKey) { waitingKey = key; waitingSince = performance.now(); }
    if (key === null) return;
    const seconds = Math.floor((performance.now() - waitingSince) / 1000);
    working.querySelector('.working-label').textContent = seconds >= 10 ? t("仍在等待回复 · {0} 秒", seconds) : afterTool ? t("正在整理回复") : t("正在准备回复");
    if (!document.hidden && !pageSuspended) waitingTimer = setTimeout(() => updateWaiting(key,afterTool),1000);
  }
  function entryGuardTargetTop(guard) {
    if (!guard) return null;
    const maximum = maximumScrollTop(true);
    if (guard.kind === 'message') {
      const anchor = messageAnchor(guard.messageID);
      if (!anchor) return null;
      return Math.max(0, Math.min(maximum, scrollY + anchor.getBoundingClientRect().top - headerInset() - 16));
    }
    return maximum;
  }
  function applyEntryGuardNow() {
    if (!entryGuard || userScrolling || wheelScrolling) return false;
    const top = entryGuardTargetTop(entryGuard);
    if (top === null) return false;
    internalScrollTo(top);
    const maximum = maximumScrollTop();
    pin.top = window.scrollY;
    pin.pinned = entryGuard.kind === 'bottom' || maximum - window.scrollY <= 8;
    if (window.scrollY > 8) {
      post('syncEntryScroll', { top: window.scrollY, maximum, epoch: entryGuard.epoch });
    }
    return Math.abs(window.scrollY - top) <= 8 || maximum <= 8;
  }
  function armEntryGuard(kind, messageID = null) {
    if (userScrolling || wheelScrolling) return;
    const epoch = ++entryGuardEpoch;
    lastEntryKind = kind;
    lastEntryMessageID = kind === 'message' ? messageID : null;
    entryGuardSettleDeadline = performance.now() + 600;
    entryGuard = { kind, messageID, epoch, fontsReady: false, settledFrames: 0, attempts: 0 };
    applyEntryGuardNow();
    document.fonts.ready.then(() => {
      if (!entryGuard || entryGuard.epoch !== epoch) return;
      entryGuard.fontsReady = true;
      follow();
    });
    follow();
  }
  function follow() {
    if (frame !== null) return;
    frame = requestAnimationFrame(now => {
      frame = null;
      cachedScrollHeight = document.documentElement.scrollHeight;
      if (restoring && !userScrolling && !wheelScrolling) {
        restoreReadingPosition();
      } else if (entryGuard && !userScrolling && !wheelScrolling) {
        const guard = entryGuard;
        guard.attempts += 1;
        const targetTop = entryGuardTargetTop(guard);
        if (targetTop === null) {
          entryGuard = null;
        } else {
          const nearTarget = Math.abs(window.scrollY - targetTop) <= 8;
          if (!nearTarget) {
            guard.settledFrames = 0;
            internalScrollTo(targetTop);
          } else if (guard.fontsReady) {
            guard.settledFrames += 1;
          }
          const maximum = maximumScrollTop();
          pin.top = window.scrollY;
          pin.pinned = guard.kind === 'bottom' || maximum - window.scrollY <= 8;
          if ((guard.fontsReady && guard.settledFrames >= 2) || guard.attempts >= 24) {
            if (window.scrollY > 8) {
              post('syncEntryScroll', { top: window.scrollY, maximum, epoch: guard.epoch });
            }
            entryGuard = null;
            updateJump();
            saveReadingPosition();
            syncBubbleRegions();
            return;
          }
          updateJump();
          syncBubbleRegions();
          follow();
          return;
        }
      } else if (pendingPrependAnchor && !pin.pinned && !userScrolling && !wheelScrolling) {
        const saved = pendingPrependAnchor;
        if (!saved.node?.isConnected) {
          pendingPrependAnchor = null;
        } else {
          const drift = saved.node.getBoundingClientRect().top - saved.top;
          if (Math.abs(drift) >= 1) {
            internalScrollTo(Math.max(0, Math.min(maximumScrollTop(true), scrollY + drift)));
            pin.top = window.scrollY;
          }
          saved.framesLeft -= 1;
          if (saved.framesLeft <= 0) pendingPrependAnchor = null;
          else follow();
        }
      } else if (pin.pinned && !userScrolling) {
        let top = maximumScrollTop();
        if (jumpMotion) {
          // Use the current bottom on every frame so streaming and viewport resizes
          // share the button's scroll instead of issuing a competing jump.
          jumpMotion.start ??= now;
          const progress = reduced || motionPreference.matches ? 1 : Math.min(1,(now - jumpMotion.start) / jumpMotion.duration);
          const eased = progress * progress * (3 - 2 * progress);
          top = jumpMotion.from + (top - jumpMotion.from) * eased;
          if (progress === 1) jumpMotion = null;
        }
        internalScrollTo(top);
        pin.top = window.scrollY;
        if (jumpMotion) { follow(); return; }
      }
      updateJump();
      scheduleReadingPosition();
      syncBubbleRegions();
    });
  }
  function headerInset() { return latest?.appearance?.headerInset || 0; }
  let bottomInsetPx = 0;
  function visibleViewportBottom() { return Math.max(headerInset(), window.innerHeight - bottomInsetPx); }
  function setBottomInset(px) {
    const next = Number.isFinite(px) ? Math.max(0, Math.round(px)) : 0;
    if (next === bottomInsetPx) return;
    bottomInsetPx = next;
    document.documentElement.style.setProperty('--bottom-inset', `${next}px`);
    cachedScrollHeight = 0;
    if (pin.pinned && !userScrolling && !restoring && !entryGuard) {
      cachedScrollHeight = document.documentElement.scrollHeight;
      internalScrollTo(maximumScrollTop());
      pin.top = window.scrollY;
    }
    updateJump();
  }
  function currentScrollHeight() {
    if (cachedScrollHeight <= 0) cachedScrollHeight = document.documentElement.scrollHeight;
    return cachedScrollHeight;
  }
  function maximumScrollTop(fresh = false) {
    if (fresh) cachedScrollHeight = document.documentElement.scrollHeight;
    return Math.max(0, currentScrollHeight() - window.innerHeight);
  }
  function restoreReadingPosition() {
    if (!restoring) return;
    const anchor = restoring.anchorID && [...root.children].find(node => node.dataset.message === restoring.anchorID);
    const maximum = maximumScrollTop(true);
    const top = restoring.following ? maximum :
      anchor ? scrollY + anchor.getBoundingClientRect().top - headerInset() - restoring.anchorOffset : restoring.top;
    // WebKit's native scroll update can apply the requested value after the DOM
    // has already clamped it. Never request a position outside this layout.
    internalScrollTo(Math.max(0,Math.min(maximum,top)));
    pin.pinned = restoring.following;
    pin.top = scrollY;
  }
  function cancelScrollIntent() {
    restoring = null; restoreEpoch++;
    entryGuard = null; entryGuardEpoch++; entryGuardSettleDeadline = 0;
    post('cancelEntryScroll', { epoch: entryGuardEpoch });
    if (jumpMotion) {
      jumpMotion = null;
      pin.top = scrollY;
      pin.pinned = maximumScrollTop() - scrollY <= 8;
      updateJump();
    }
  }
  function messageAnchor(id) {
    const row = [...root.children].find(node => JSON.parse(node.dataset.sourceIds || '[]').includes(id));
    return row && ([...row.querySelectorAll('[data-source-message]')].find(node => node.dataset.sourceMessage === id) || row);
  }
  function showMessage(id, guardEntry = false) {
    const anchor = messageAnchor(id);
    if (!anchor) return false;
    cancelScrollIntent(); pin.pinned = false;
    if (guardEntry) {
      armEntryGuard('message', id);
      return true;
    }
    internalScrollTo(Math.max(0,Math.min(maximumScrollTop(),scrollY + anchor.getBoundingClientRect().top - headerInset() - 16)));
    pin.top = scrollY;
    if (maximumScrollTop() - scrollY <= 8) pin.pinned = true;
    scheduleReadingPosition();
    return true;
  }
  function focusNotification(target) {
    if (!target || target.requestID === focusedRequest) return;
    openingChat = false;
    if (showMessage(target.messageID)) focusedRequest = target.requestID;
  }
  function openChat() {
    // A tab return (or a recreated WebView with a session bookmark) resumes
    // reading. A notification or the explicit jump button has its own intent.
    if (!latest || latest.focus || (!pin.pinned && !entryGuard)) return;
    openingChat = true; lastReading = null;
    cancelScrollIntent();
    pin.pinned = true;
    applyChatEntry();
    if (!entryGuard && pin.pinned) armEntryGuard('bottom');
    else follow();
  }
  function applyChatEntry() {
    if (!openingChat) return;
    if (latest.firstUnreadMessageID && showMessage(latest.firstUnreadMessageID, true)) {
      openingChat = false;
    } else if (latest.chatEntryReady !== false && latest.messages.length && !latest.firstUnreadMessageID) {
      openingChat = false;
    }
  }
  function updateJump() {
    const nextHidden = pin.pinned || maximumScrollTop() - scrollY <= 8;
    if (nextHidden !== lastJumpHidden) {
      jump.hidden = nextHidden;
      lastJumpHidden = nextHidden;
    }
    const visibleBottom = visibleViewportBottom();
    if (nextHidden || (newMessageBelow && messageAnchor(newMessageBelow)?.getBoundingClientRect().bottom <= visibleBottom)) newMessageBelow = null;
    const hasNew = Boolean(newMessageBelow);
    const label = hasNew ? t('新消息') : '';
    const nextText = label ? label + ' ↓' : '↓';
    if (nextText !== lastJumpText) {
      jump.textContent = nextText;
      lastJumpText = nextText;
    }
    if (hasNew !== lastJumpHasNew) {
      jump.classList.toggle('has-new', hasNew);
      lastJumpHasNew = hasNew;
    }
    const nextAria = label || t('回到最新消息');
    if (nextAria !== lastJumpAria) {
      jump.setAttribute('aria-label', nextAria);
      lastJumpAria = nextAria;
    }
  }
  function firstVisibleTurnIndex(children, minBottom) {
    let lo = 0, hi = children.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (children[mid].getBoundingClientRect().bottom <= minBottom) lo = mid + 1;
      else hi = mid;
    }
    return lo;
  }
  function saveReadingPosition() {
    clearTimeout(readingTimer); readingTimer = null;
    if (!latest || session === 'new' || restoring || jumpMotion || openingChat || entryGuard) return;
    const top = scrollY;
    // Preserve the last settled position during native overscroll. Do not turn
    // an out-of-bounds visible offset into a seemingly valid persisted anchor.
    if (top < 0 || top > maximumScrollTop()) { scheduleReadingPosition(); return; }
    const children = root.children;
    const minBottom = headerInset();
    const visibleBottom = visibleViewportBottom();
    const startIdx = firstVisibleTurnIndex(children, minBottom);
    const anchor = startIdx < children.length ? children[startIdx] : null;
    const visibleMessageIDs = [];
    for (let i = startIdx; i < children.length; i++) {
      const row = children[i];
      const rect = row.getBoundingClientRect();
      if (rect.top >= visibleBottom) break;
      if (rect.bottom <= minBottom) continue;
      const ends = new Map();
      for (const part of row.querySelectorAll('[data-source-message]')) {
        if (part.dataset.sourceMessage && part.getBoundingClientRect().height > 0) ends.set(part.dataset.sourceMessage,part);
      }
      for (const id of JSON.parse(row.dataset.sourceIds || '[]')) {
        const bottom = ends.get(id)?.getBoundingClientRect().bottom ?? rect.bottom;
        if (bottom > minBottom && bottom <= visibleBottom) visibleMessageIDs.push(id);
      }
    }
    const value = { sessionID:session, following:pin.pinned, top, visibleMessageIDs:visibleMessageIDs.slice(-500),
      anchorID:anchor?.dataset.message || null, anchorOffset:anchor ? anchor.getBoundingClientRect().top - minBottom : 0 };
    const encoded = JSON.stringify(value);
    if (encoded !== lastReading) { lastReading = encoded; post('readingPosition',value); }
  }
  function scheduleReadingPosition() {
    if (readingTimer !== null) clearTimeout(readingTimer);
    readingTimer = setTimeout(saveReadingPosition, 180);
  }
  function render(snapshot) {
    if (snapshot.locale && snapshot.locale !== latest?.locale) {
      core.setLocale(snapshot.locale);
      document.documentElement.lang = snapshot.locale;
      document.title = t('聊天');
      root.setAttribute('aria-label', t('聊天记录'));
      lastJumpAria = t('回到最新消息');
      jump.setAttribute('aria-label', lastJumpAria);
      views.clear(); root.replaceChildren();
      cachedScrollHeight = 0;
      previousTurnCount = -1; referenceNowMs = Date.now();
    }
    const sessionChanged = snapshot.sessionID !== session;
    if (sessionChanged) {
      jumpMotion = null;
      if (bubbleSyncTimer !== null) { clearTimeout(bubbleSyncTimer); bubbleSyncTimer = null; }
      lastBubbleRegionsSig = null;
      saveReadingPosition();
      newMessageBelow = null; openingChat = false;
      entryGuard = null; entryGuardEpoch++; entryGuardSettleDeadline = 0;
      lastEntryKind = 'bottom'; lastEntryMessageID = null;
      hasUserScrolled = false; lastHeaderInset = null;
      loadingOlder = false; clearTimeout(loadingOlderTimer); loadingOlderTimer = null;
      clearTimeout(loadOlderDebounce); loadOlderDebounce = null;
      pendingPrependAnchor = null;
      session = snapshot.sessionID; views.clear(); root.replaceChildren(); pin.reset(); first = true; focusedRequest = null;
      previousTurnCount = -1; referenceNowMs = Date.now();
      previousBusy = false; previousStopped = false; previousActivity = 'idle';
      lastReading = null; userScrolling = false; wheelScrolling = false;
      restoring = snapshot.readingPosition?.sessionID === session ? snapshot.readingPosition : null;
      const epoch = ++restoreEpoch;
      if (restoring) {
        pin.pinned = restoring.following;
        // Restore after layout and bundled font settlement; an actual new gesture cancels this intent.
        document.fonts.ready.then(() => requestAnimationFrame(() => requestAnimationFrame(() => {
          if (epoch !== restoreEpoch || !restoring) return;
          restoreReadingPosition(); restoring = null; saveReadingPosition();
        })));
      }
    }
    const previousFirstID = !sessionChanged && !first && latest?.messages?.length ? latest.messages[0].id : null;
    const previousMessageCount = !sessionChanged && !first && latest?.messages?.length ? latest.messages.length : 0;
    const lastIncoming = snapshot.messages.findLast(message => message.role === 'assistant');
    if (!pin.pinned && latest?.sessionID === session && lastIncoming &&
        !latest.messages.some(message => message.id === lastIncoming.id)) newMessageBelow = lastIncoming.id;
    latest = snapshot; reduced = !!snapshot.appearance.reduceMotion;
    const nextInset = headerInset();
    const insetChanged = lastHeaderInset !== null && Math.abs(lastHeaderInset - nextInset) > 0.5;
    lastHeaderInset = nextInset;
    document.documentElement.dataset.dark = String(snapshot.appearance.dark);
    document.documentElement.dataset.reduceMotion = String(reduced);
    document.documentElement.dataset.largeType = String(snapshot.appearance.scale > 1.4);
    const isDesktop = !!snapshot.appearance.desktopHeader;
    document.documentElement.toggleAttribute('data-desktop', isDesktop);
    document.documentElement.toggleAttribute('data-desktop-edge', isDesktop && nextInset > 0);
    document.documentElement.style.setProperty('--header-inset', nextInset + 'px');
    document.documentElement.style.setProperty('--scale',Math.max(.8,Math.min(3.2,snapshot.appearance.scale)));
    const wasFirst = first;
    renderTurns(first); first = false;
    const prependedOlderPage = previousFirstID !== null && snapshot.messages.length > previousMessageCount && snapshot.messages[0]?.id !== previousFirstID;
    if (prependedOlderPage || !snapshot.hasOlderMessages || (!snapshot.loadingOlderMessages && snapshot.olderMessagesError)) {
      loadingOlder = false;
      clearTimeout(loadingOlderTimer); loadingOlderTimer = null;
    }
    if (snapshot.focus) {
      focusNotification(snapshot.focus);
    } else {
      applyChatEntry();
      if (!restoring && !entryGuard) {
        if (pin.pinned && (wasFirst || (insetChanged && !hasUserScrolled))) {
          armEntryGuard('bottom');
        } else if (insetChanged && !hasUserScrolled && lastEntryMessageID) {
          armEntryGuard('message', lastEntryMessageID);
        }
      }
    }
    // Dots parity: if the loaded window does not fill the viewport yet, automatically fetch one more older page.
    if (snapshot.hasOlderMessages && !snapshot.loadingOlderMessages && !snapshot.olderMessagesError && !loadingOlder &&
        !restoring && currentScrollHeight() <= window.innerHeight + 1) {
      queueMicrotask(() => {
        if (latest?.hasOlderMessages && !latest.loadingOlderMessages && !latest.olderMessagesError && !loadingOlder &&
            document.documentElement.scrollHeight <= window.innerHeight + 1) {
          requestOlderMessages();
        }
      });
    }
  }
  function collectBubbleRegions() {
    if (!latest) return [];
    const vh = window.innerHeight;
    const docRect = document.documentElement.getBoundingClientRect();
    const ox = docRect.left, oy = docRect.top;
    const regions = [];
    const children = root.children;
    const startIdx = firstVisibleTurnIndex(children, -300);
    for (let i = startIdx; i < children.length; i++) {
      const row = children[i];
      const rowRect = row.getBoundingClientRect();
      if (rowRect.top > vh + 300) break;
      if (rowRect.bottom < -300) continue;
      for (const node of row.querySelectorAll('.user-bubble[data-copy-text], .assistant .prose[data-copy-text]')) {
        const r = node.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0 || r.bottom < -300 || r.top > vh + 300) continue;
        const copyText = node.dataset.copyText || '';
        if (!copyText) continue;
        const codeBlocks = [];
        for (const wrap of node.querySelectorAll('.code-wrap')) {
          const cr = wrap.getBoundingClientRect();
          const code = wrap.querySelector('code')?.textContent || '';
          if (cr.width > 0 && cr.height > 0 && code) {
            codeBlocks.push({ x: cr.left - ox, y: cr.top - oy, vpX: cr.left, vpY: cr.top, width: cr.width, height: cr.height, text: code });
          }
        }
        const links = [];
        for (const el of node.querySelectorAll('a, button, summary')) {
          const lr = el.getBoundingClientRect();
          if (lr.width > 0 && lr.height > 0) {
            links.push({ x: lr.left - ox, y: lr.top - oy, vpX: lr.left, vpY: lr.top, width: lr.width, height: lr.height });
          }
        }
        regions.push({
          id: node.dataset.bubbleId || '',
          messageID: node.dataset.messageId || '',
          isUser: node.classList.contains('user-bubble'),
          x: r.left - ox,
          y: r.top - oy,
          vpX: r.left,
          vpY: r.top,
          width: r.width,
          height: r.height,
          copyText,
          codeBlocks,
          links
        });
      }
    }
    return regions;
  }
  function flushBubbleRegions() {
    if (!latest) return;
    const regions = collectBubbleRegions();
    const sig = JSON.stringify(regions.map(item => [item.id, Math.round(item.vpX), Math.round(item.vpY), Math.round(item.width), Math.round(item.height), item.copyText.length]));
    if (sig !== lastBubbleRegionsSig) {
      lastBubbleRegionsSig = sig;
      post('bubbleRegions', regions);
    }
  }
  function syncBubbleRegions(delayMs = 0) {
    if (delayMs > 0) {
      if (bubbleSyncTimer !== null) clearTimeout(bubbleSyncTimer);
      bubbleSyncTimer = setTimeout(() => {
        bubbleSyncTimer = null;
        syncBubbleRegions(0);
      }, delayMs);
      return;
    }
    if (bubbleSyncFrame !== null) return;
    bubbleSyncFrame = requestAnimationFrame(() => {
      bubbleSyncFrame = null;
      flushBubbleRegions();
    });
  }
  function setBubbleHidden(id, hidden) {
    const escaped = typeof CSS !== 'undefined' && CSS.escape ? CSS.escape(id) : id.replace(/"/g, '\\"');
    const node = root.querySelector(`[data-bubble-id="${escaped}"]`);
    if (node) {
      if (hidden) node.setAttribute('data-context-hidden', 'true');
      else node.removeAttribute('data-context-hidden');
    }
  }
  function extractBubbleSelectionLayout(id) {
    const escaped = typeof CSS !== 'undefined' && CSS.escape ? CSS.escape(id) : id.replace(/"/g, '\\"');
    const bubble = root.querySelector(`[data-bubble-id="${escaped}"]`);
    if (!bubble) return null;
    const docRect = document.documentElement.getBoundingClientRect();
    const ox = docRect.left, oy = docRect.top;
    const br = bubble.getBoundingClientRect();
    const approxLen = (bubble.textContent || '').length;
    const groupWords = approxLen > 3500;
    const walker = document.createTreeWalker(bubble, NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT, {
      acceptNode(cur) {
        if (cur.nodeType === 1) {
          if (cur.matches('.code-head,[data-markdown-copy="exclude"]')) return NodeFilter.FILTER_REJECT;
          return cur.tagName === 'BR' ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_SKIP;
        }
        if (!cur.nodeValue) return NodeFilter.FILTER_REJECT;
        if (cur.parentElement?.closest('.code-head,[data-markdown-copy="exclude"]')) return NodeFilter.FILTER_REJECT;
        return NodeFilter.FILTER_ACCEPT;
      }
    });
    const range = document.createRange();
    let fullText = '';
    const boxes = [];
    let cur;
    let lastBlock = null;
    const isAsciiTokenChar = code => (code >= 48 && code <= 57) || (code >= 65 && code <= 90) || (code >= 97 && code <= 122) || code === 95;
    while ((cur = walker.nextNode())) {
      if (cur.nodeType === 1) {
        if (fullText && !fullText.endsWith('\n')) fullText += '\n';
        continue;
      }
      const val = cur.nodeValue;
      const inPre = Boolean(cur.parentElement?.closest('pre,code,.user-bubble'));
      if (!inPre && !val.trim() && val.includes('\n')) continue;
      const block = cur.parentElement?.closest('p,li,h1,h2,h3,h4,h5,h6,pre,blockquote,tr,div.md-chunk,div.user-bubble') || bubble;
      if (lastBlock && block !== lastBlock && fullText && !fullText.endsWith('\n')) {
        fullText += '\n';
      }
      lastBlock = block;
      let i = 0;
      const n = val.length;
      while (i < n) {
        const c0 = val.charCodeAt(i);
        if (c0 === 10 || c0 === 13) {
          fullText += val[i];
          i += 1;
          continue;
        }
        let step = (c0 >= 0xD800 && c0 <= 0xDBFF && i + 1 < n) ? 2 : 1;
        if (groupWords && step === 1 && isAsciiTokenChar(c0)) {
          while (i + step < n && step < 24 && isAsciiTokenChar(val.charCodeAt(i + step))) step += 1;
        }
        const startUTF16 = fullText.length;
        fullText += val.slice(i, i + step);
        const endUTF16 = fullText.length;
        range.setStart(cur, i);
        range.setEnd(cur, i + step);
        const clientRects = range.getClientRects();
        for (let k = 0; k < clientRects.length; k++) {
          const r = clientRects[k];
          if (r.width > 0 && r.height > 0) {
            boxes.push(
              startUTF16,
              endUTF16,
              Math.round((r.left - ox) * 2) / 2,
              Math.round((r.top - oy) * 2) / 2,
              Math.round(r.width * 2) / 2,
              Math.round(r.height * 2) / 2
            );
          }
        }
        i += step;
      }
    }
    if (!fullText || !boxes.length) return null;
    return {
      id,
      isUser: bubble.classList.contains('user-bubble'),
      docX: br.left - ox,
      docY: br.top - oy,
      width: br.width,
      height: br.height,
      text: fullText,
      boxes
    };
  }
  document.addEventListener('pointerdown', event => {
    const target = event.target;
    if (!(target instanceof Element)) return;
    const bubble = target.closest('.user-bubble[data-copy-text], .assistant .prose[data-copy-text]');
    if (!bubble) {
      post('pressedBubble', { hit: false, selectedText: (window.getSelection()?.toString() || '').trim() });
      return;
    }
    const docRect = document.documentElement.getBoundingClientRect();
    const r = bubble.getBoundingClientRect();
    post('pressedBubble', {
      hit: true,
      id: bubble.dataset.bubbleId || '',
      messageID: bubble.dataset.messageId || '',
      isUser: bubble.classList.contains('user-bubble'),
      isLink: Boolean(target.closest('a,button,summary')),
      docX: r.left - docRect.left,
      docY: r.top - docRect.top,
      dx: r.left - event.clientX,
      dy: r.top - event.clientY,
      vpX: r.left,
      vpY: r.top,
      width: r.width,
      height: r.height,
      copyText: bubble.dataset.copyText || '',
      codeText: target.closest('.code-wrap')?.querySelector('code')?.textContent || '',
      selectedText: (window.getSelection()?.toString() || '').trim()
    });
  }, { passive: true });
  document.addEventListener('click',event => {
    const anchor = event.target.closest('a');
    if (anchor) { event.preventDefault(); post('link',anchor.getAttribute('href')); return; }
    const action = event.target.closest('button[data-action]');
    if (!action) return;
    if (action.dataset.action === 'loadOlder') {
      requestOlderMessages();
      return;
    }
    if (action.dataset.action === 'regenerate') {
      if (!latest.busy) post('regenerate',{ sessionID:session, messageID:action.closest('.actions')?.dataset.message });
      return;
    }
    if (action.dataset.action === 'choiceToggle') {
      const cid = action.dataset.choiceId, idx = Number(action.dataset.index);
      const spec = choiceSpecs.get(cid), card = action.closest('.momo-choice-card');
      if (!spec || !card || !Number.isInteger(idx)) return;
      const state = getChoiceState(cid);
      if (state.status !== 'open') return;
      if (spec.multi) {
        if (state.selected.has(idx)) state.selected.delete(idx);
        else state.selected.add(idx);
      } else {
        state.selected = new Set([idx]);
      }
      renderChoiceCard(card, spec);
      return;
    }
    if (action.dataset.action === 'choiceSubmit') {
      const cid = action.dataset.choiceId, spec = choiceSpecs.get(cid), card = action.closest('.momo-choice-card');
      if (!spec || !card) return;
      const state = getChoiceState(cid);
      if (state.status !== 'open' || state.selected.size === 0) return;
      const text = core.formatChoiceReply(spec, [...state.selected]);
      if (!text) return;
      state.status = 'submitted';
      state.sentText = text;
      renderChoiceCard(card, spec);
      post('quickReply', { sessionID: session, text });
      return;
    }
    if (action.dataset.action === 'choiceDismiss') {
      const cid = action.dataset.choiceId, spec = choiceSpecs.get(cid), card = action.closest('.momo-choice-card');
      if (!spec || !card) return;
      const state = getChoiceState(cid);
      state.status = 'dismissed';
      renderChoiceCard(card, spec);
      return;
    }
  });
  function scrollToBottom(animate = false) {
    openingChat = false;
    cancelScrollIntent();
    pin.pinned = true;
    const distance = maximumScrollTop() - scrollY;
    if (animate && !reduced && !motionPreference.matches && distance > 8) {
      jumpMotion = { from:scrollY, start:null, duration:Math.min(460,220 + distance / 10) };
      updateJump();
    }
    follow();
  }
  jump.addEventListener('click',() => { hasUserScrolled = true; scrollToBottom(true); });
  function requestOlderMessages() {
    if (!latest || !latest.hasOlderMessages || latest.loadingOlderMessages || loadingOlder) return;
    loadingOlder = true;
    clearTimeout(loadingOlderTimer);
    loadingOlderTimer = setTimeout(() => { loadingOlder = false; loadingOlderTimer = null; }, 2500);
    post('loadOlder', { sessionID: session, count: latest.messages.length });
  }
  function scheduleLoadOlderIfNeeded() {
    clearTimeout(loadOlderDebounce); loadOlderDebounce = null;
    if (!latest || !latest.hasOlderMessages || latest.loadingOlderMessages || latest.olderMessagesError || loadingOlder) return;
    if (first || restoring || jumpMotion || entryGuard || openingChat || pin.pinned) return;
    if (window.scrollY > 200) return;
    // Dots parity: 100ms debounce near top (<= 200px) prevents burst multi-page fetches during momentum flicks.
    loadOlderDebounce = setTimeout(() => {
      loadOlderDebounce = null;
      if (!latest || !latest.hasOlderMessages || latest.loadingOlderMessages || latest.olderMessagesError || loadingOlder) return;
      if (first || restoring || jumpMotion || entryGuard || openingChat || pin.pinned) return;
      if (window.scrollY > 200) return;
      requestOlderMessages();
    }, 100);
  }
  window.addEventListener('scroll',() => {
    if (internalScrollDepth > 0 || restoring || jumpMotion) return;
    if (entryGuard) {
      if (!userScrolling && !wheelScrolling) follow();
      return;
    }
    if (!hasUserScrolled && !userScrolling && !wheelScrolling &&
        window.scrollY <= 1 && pin.top > 100 && performance.now() < entryGuardSettleDeadline) {
      armEntryGuard(lastEntryKind, lastEntryMessageID);
      return;
    }
    // Native scroll updates can return to an older offset before settling at the
    // requested bottom. Observe both directions so reaching that bottom restores
    // following; upward movement away from it still releases the reading position.
    pin.observe(window.scrollY,window.innerHeight,currentScrollHeight());
    updateJump();
    scheduleReadingPosition();
    scheduleLoadOlderIfNeeded();
  },{ passive:true });
  window.addEventListener('scrollend',() => { cachedScrollHeight = document.documentElement.scrollHeight; saveReadingPosition(); syncBubbleRegions(); },{ passive:true });
  window.addEventListener('wheel',() => { pendingPrependAnchor = null; hasUserScrolled = true; openingChat = false; cancelScrollIntent(); wheelScrolling = true; clearTimeout(wheelTimer); wheelTimer = setTimeout(() => { wheelScrolling = false; },300); },{ passive:true });
  window.addEventListener('touchstart',() => { pendingPrependAnchor = null; hasUserScrolled = true; openingChat = false; cancelScrollIntent(); userScrolling = true; },{ passive:true });
  window.addEventListener('keydown',() => { pendingPrependAnchor = null; hasUserScrolled = true; openingChat = false; cancelScrollIntent(); });
  const finishTouch = () => { userScrolling = false; };
  window.addEventListener('touchend',finishTouch,{ passive:true });
  window.addEventListener('touchcancel',finishTouch,{ passive:true });
  let hadDesktopSelection = false;
  document.addEventListener('selectionchange',() => {
    const sel = window.getSelection();
    if (sel && !sel.isCollapsed) {
      hadDesktopSelection = true;
      return;
    }
    if (hadDesktopSelection && latest) {
      hadDesktopSelection = false;
      renderTurns(false);
    }
  });
  function handleViewportResize() {
    cachedScrollHeight = 0;
    if (frame === null) {
      frame = requestAnimationFrame(() => {
        frame = null;
        cachedScrollHeight = document.documentElement.scrollHeight;
        if (pin.pinned && !userScrolling && !restoring && !entryGuard) {
          internalScrollTo(maximumScrollTop());
          pin.top = window.scrollY;
        }
        updateJump();
        scheduleReadingPosition();
        // Coalesce bubble-region IPC until keyboard animation settles instead of posting every frame.
        syncBubbleRegions(140);
      });
    }
  }
  new ResizeObserver(() => { cachedScrollHeight = 0; follow(); }).observe(document.body);
  // A growing native composer/keyboard resizes the viewport, not necessarily the body.
  window.addEventListener('resize', handleViewportResize);
  window.visualViewport?.addEventListener('resize', handleViewportResize);
  document.addEventListener('visibilitychange',() => {
    if (document.hidden) { jumpMotion = null; saveReadingPosition(); }
    syncActivityMotion();
    if (!document.hidden && latest) {
      for (const view of views.values()) for (const piece of view.pieces.values()) {
        if (piece.type === 'text') piece.shown = piece.target;
      }
      renderTurns(false);
    }
  });
  motionPreference.addEventListener('change',syncActivityMotion);
  function suspend() {
    pageSuspended = true;
    jumpMotion = null;
    if (bubbleSyncTimer !== null) { clearTimeout(bubbleSyncTimer); bubbleSyncTimer = null; }
    brandMotion.suspend();
    saveReadingPosition(); working.dataset.animating = 'false';
    document.documentElement.dataset.activityAnimating = 'false';
    if (waitingTimer !== null) { clearTimeout(waitingTimer); waitingTimer = null; }
  }
  function setSuspended(value) {
    const next = !!value;
    if (pageSuspended === next) return;
    if (next) {
      suspend();
    } else {
      pageSuspended = false;
      brandMotion.resume();
      syncActivityMotion();
    }
  }
  window.addEventListener('pagehide',suspend);
  window.addEventListener('pageshow',() => {
    pageSuspended = false; brandMotion.resume();
    if (latest) renderTurns(false); else syncActivityMotion();
  });
  window.MoMoChat = { render, patchTailMessage, openChat, scrollToBottom, setBottomInset, saveReadingPosition, suspend, setSuspended, setBubbleHidden, extractBubbleSelectionLayout };
  post('ready',true);
})();
