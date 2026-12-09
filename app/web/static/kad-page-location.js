/* Store helper 0.3.0 requires a fragment-free service document URL. */
(() => {
  function normalizeAnchor() {
    if (!location.hash) return;
    const target = location.hash.slice(1);
    // Preserve registry/filter query and history state without navigating or losing edits.
    history.replaceState(history.state, '', location.pathname + location.search);
    const scroll = () => {
      const section = document.getElementById(target);
      if (target === 'document-upload' && section?.tagName === 'DETAILS') section.open = true;
      section?.scrollIntoView();
      if (target === 'document-upload') document.getElementById('document-files')?.focus({preventScroll: true});
    };
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', scroll, {once: true});
    } else {
      scroll();
    }
  }
  normalizeAnchor();
  window.addEventListener('hashchange', normalizeAnchor);
})();
