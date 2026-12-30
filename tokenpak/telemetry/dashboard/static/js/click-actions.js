/**
 * TokenPak Dashboard — Clicks on rows, chips and buttons
 *
 * `data-click` names what a click does. Stored text, such as the name of a model,
 * stays in `data-key`, `data-value` and the like. It must not go into an `onclick`
 * attribute: the browser runs that as a script, and escaped text does not help
 * there, because the browser decodes it first.
 */
(function () {
  'use strict';

  function go(change) {
    const url = new URL(window.location.href);
    change(url.searchParams);
    window.location.href = url.toString();
  }

  // The audit page has its own one, which also goes back to its first page.
  function applyFilter(key, value) {
    if (!value) return;
    go(params => {
      if (params.get(key) === value) params.delete(key); // A second click takes it away.
      else params.set(key, value);
    });
  }

  const ACTIONS = {
    filter:          el => (window.applyFilter || applyFilter)(el.dataset.key, el.dataset.value),
    'clear-filter':  el => window.clearFilter(el.dataset.key),
    'clear-filters': () => window.clearAllFilters(),
    sort:            el => window.applySort(el.dataset.key),
    page:            el => window.applyPage(el.dataset.value),
    copy:            el => window.copyText(el.dataset.value, el),
    trace:           el => window.TokenPakDrawer.loadTrace(el.dataset.traceId),
    audit: el => {
      const query = { search: el.dataset.traceId };
      // Without one, its name is hidden: a filter with the shown name finds nothing.
      if (el.dataset.provider !== undefined) query.provider = el.dataset.provider;
      window.location.href = '/dashboard/audit?' + new URLSearchParams(query);
    },
    milestone: el => window.TokenPakMilestones.dismissMilestone(Number(el.dataset.value), el),
    compare:   el => window.CompareMode.setRange(el.dataset.value),
    reload:    () => window.location.reload(),
  };

  document.addEventListener('click', e => {
    // The closest one counts: a button in a row does not also open the row.
    const el = e.target.closest('[data-click]');
    if (!el) return;
    if (el.tagName === 'A') e.preventDefault();
    ACTIONS[el.dataset.click](el);
  });
})();
