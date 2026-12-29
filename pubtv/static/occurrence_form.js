(function () {
  'use strict';

  const form = document.querySelector('[data-occurrence-form]');
  if (!form) return;
  const type = form.querySelector('#id_item_type');
  const label = form.querySelector('[data-field-name="label"]');
  const show = form.querySelector('[data-field-name="show"]');
  const asset = form.querySelector('[data-field-name="asset"]');
  const details = form.querySelector('[data-occurrence-details]');
  const summary = details.querySelector('summary');
  const guidance = form.querySelector('[data-live-guidance]');

  function syncItemType() {
    const live = type.value === 'live';
    const episode = type.value === 'episode';
    label.hidden = episode;
    label.querySelector('label').textContent = live ? 'Title:' : 'Label:';
    label.querySelector('input').required = live;
    show.hidden = episode;
    asset.hidden = live && !asset.classList.contains('has-error');
    asset.querySelector('select').disabled = live;
    details.open = !live || Boolean(details.querySelector('.has-error'));
    summary.hidden = !live;
    guidance.hidden = !live;
  }

  type.addEventListener('change', syncItemType);
  syncItemType();
})();
