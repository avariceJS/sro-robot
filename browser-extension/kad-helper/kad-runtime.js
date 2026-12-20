/* Observe page-owned WebAssembly failures before the isolated helper starts. */
(() => {
  if (location.pathname !== '/' && location.pathname !== '/Card' && !/^\/Card\/[0-9a-f-]+$/i.test(location.pathname)) return;

  const markFailure = () => document.documentElement.setAttribute('data-sro-kad-wasm-failed', '');
  const observe = (error, filename = '') => {
    if (!(error instanceof WebAssembly.RuntimeError)
        && !/\.wasm(?:[?:#]|$)|\b__wbindgen_start\b/i.test(filename)) return;
    if (document.documentElement) markFailure();
    else document.addEventListener('DOMContentLoaded', markFailure, {once: true});
  };
  window.addEventListener('error', event => observe(event.error, event.filename));
  window.addEventListener('unhandledrejection', event => observe(event.reason));
})();
