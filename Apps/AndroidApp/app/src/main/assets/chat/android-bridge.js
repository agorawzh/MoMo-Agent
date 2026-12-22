(() => {
  'use strict';
  document.documentElement.dataset.platform = 'android';
  const IGNORED_EVENTS = new Set(['bubbleRegions', 'pressedBubble', 'syncEntryScroll']);
  const send = (value) => {
    if (value && typeof value === 'object' && IGNORED_EVENTS.has(value.type)) return;
    if (window.AndroidChat && window.AndroidChat.postMessage) {
      window.AndroidChat.postMessage(JSON.stringify(value));
    }
  };
  window.webkit = window.webkit || {};
  window.webkit.messageHandlers = window.webkit.messageHandlers || {};
  window.webkit.messageHandlers.chat = { postMessage: send };
})();
