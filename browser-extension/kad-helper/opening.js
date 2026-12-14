// Confirm only this local tab, even when the browser redacts tabs.get().url.
(() => {
  const api = globalThis.browser || globalThis.chrome;
  api.tabs.getCurrent().then(tab => {
    api.runtime.onMessage.addListener((message, sender, reply) => {
      if (sender.id === api.runtime.id && message.type === 'opening-check' && message.tabId === tab.id)
        reply({tabId: tab.id});
    });
  });
})();
