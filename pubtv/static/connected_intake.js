/* Connected intake chooser and editable-row behavior. */
(function (root) {
  'use strict';

  function splitPaths(value) {
    return String(value || '').split(/\r?\n/).map(function (item) { return item.trim(); }).filter(Boolean);
  }

  function mergePaths(current, selected) {
    var result = splitPaths(current);
    (selected || []).forEach(function (path) {
      path = String(path || '').trim();
      if (path && result.indexOf(path) === -1) result.push(path);
    });
    return result;
  }

  function stateFor(payload) {
    payload = payload || {};
    return {step: payload.step || 'select', rows: Array.isArray(payload.rows) ? payload.rows : []};
  }

  function visibleEpisodeIds(options, showId) {
    return (options || []).filter(function (option) {
      return !option.showId || String(option.showId) === String(showId || '');
    }).map(function (option) { return String(option.id); });
  }

  function selectablePremiereDates(choices, showId) {
    return ((choices || {})[String(showId || '')] || []).filter(function (choice) {
      return !choice.occupied;
    }).map(function (choice) { return String(choice.date); });
  }

  var api = {splitPaths: splitPaths, mergePaths: mergePaths, stateFor: stateFor,
             visibleEpisodeIds: visibleEpisodeIds, selectablePremiereDates: selectablePremiereDates};
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  if (!root.document) return;

  root.document.querySelectorAll('textarea[name="paths"]').forEach(function (area) {
    area.addEventListener('change', function () { area.value = splitPaths(area.value).join('\n'); });
  });

  var form = root.document.getElementById('connected-intake-form');
  var chooser = form && form.querySelector('[data-choose-files]');
  var area = form && form.querySelector('textarea[name="paths"]');
  var status = form && form.querySelector('[data-picker-status]');
  if (chooser && area) chooser.addEventListener('click', async function () {
    status.textContent = 'Opening Finder…';
    chooser.disabled = true;
    try {
      var csrf = form.querySelector('[name=csrfmiddlewaretoken]').value;
      var originField = form.querySelector('[name=originating_station]');
      var singleFile = form.hasAttribute('data-single-file');
      var body = new URLSearchParams({kind: singleFile ? 'file' : 'files'});
      if (originField) body.append('originating_station', originField.value);
      var response = await root.fetch(form.dataset.picker, {
        method: 'POST', headers: {'X-CSRFToken': csrf, 'Content-Type': 'application/x-www-form-urlencoded'}, body: body
      });
      var result = await response.json();
      if (!response.ok) throw new Error(result.error || 'The local file chooser failed.');
      if (result.cancelled) status.textContent = 'File selection cancelled.';
      else if (result.paths && result.paths.length) {
        area.value = singleFile ? result.paths[0] : mergePaths(area.value, result.paths).join('\n');
        status.textContent = result.paths.length + ' file' + (result.paths.length === 1 ? '' : 's') + ' selected.';
        if (form.hasAttribute('data-inspect-on-pick')) {
          status.textContent = 'Checking selected files…';
          form.requestSubmit();
        }
      } else status.textContent = result.error || 'No files selected.';
    } catch (error) {
      status.textContent = error.message || 'The local file chooser is unavailable; paste absolute paths below.';
    } finally { chooser.disabled = false; }
  });

  var choicesNode = root.document.getElementById('connected-intake-premiere-choices');
  var choices = choicesNode ? JSON.parse(choicesNode.textContent || '{}') : {};
  var lengthsNode = root.document.getElementById('intake-lengths');
  var lengths = lengthsNode ? JSON.parse(lengthsNode.textContent) : {};
  var rows = Array.from(root.document.querySelectorAll('[data-file-row]'));
  var editor = root.document.getElementById('connected-intake-review-form');
  var confirmation = root.document.querySelector('[data-confirm-media]');
  if (editor && confirmation) {
    // An edit must go through review again, even if the user closes the editor.
    editor.addEventListener('input', function () {
      confirmation.querySelector('button').disabled = true;
      confirmation.querySelector('button').textContent = 'Review your edits below before saving';
    });
  }

  if (editor) editor.addEventListener('keydown', function (event) {
    if (event.key === 'Enter' && event.target.tagName === 'INPUT' && !event.isComposing) {
      event.preventDefault();
      var setup = event.target.closest('.inline-setup');
      editor.requestSubmit((setup || editor).querySelector(setup ? 'button[name=setup]' : 'button[value=resolve]'));
    }
  });
  rows.forEach(function (row) {
    var kind = row.querySelector('[data-kind-select]');
    var episodeFields = row.querySelector('[data-episode-fields]');
    var reusableFields = row.querySelector('[data-reusable-fields]');
    var newFields = row.querySelector('[data-new-episode]');
    var show = row.querySelector('[data-show-select]');
    var episode = row.querySelector('[data-episode-select]');
    var premiere = row.querySelector('[data-premiere-select]');
    var help = row.querySelector('[data-premiere-help]');
    var addSlot = row.querySelector('[data-add-slot]');
    var encoding = row.querySelector('[data-encoding]');
    var saved = {};
    var previousShow = show && show.value;

    function syncFields() {
      var reusable = kind ? kind.value === 'reusable' : !episodeFields;
      if (episodeFields) episodeFields.hidden = reusable;
      if (reusableFields) {
        reusableFields.hidden = !reusable;
        reusableFields.querySelector('input').disabled = !reusable;
      }
      if (show) show.required = !reusable;
      if (episode) {
        episode.required = !reusable;
        Array.from(episode.options).forEach(function (option) {
          option.hidden = Boolean(option.dataset.show) && option.dataset.show !== show.value;
        });
        if (episode.selectedOptions[0] && episode.selectedOptions[0].hidden) episode.value = 'new';
        newFields.hidden = episode.value !== 'new';
        newFields.querySelectorAll('input').forEach(function (input) {
          input.disabled = reusable || newFields.hidden;
        });
      }
      if (premiere) {
        var candidates = choices[show.value] || [];
        var available = selectablePremiereDates(choices, show.value);
        premiere.disabled = reusable || !available.length;
        help.textContent = !show.value ? 'Choose a show to see its premiere dates.'
          : !candidates.length ? 'No premiere dates configured. Save this file now or set up a premiere time.'
          : !available.length ? 'All listed dates are taken. Save without scheduling and choose a later date in the Library.'
          : 'Choosing a date also fills the show’s repeat slots until the next premiere. Times are Eastern.';
        addSlot.hidden = !show.value;
        var repeat = candidates.length > 0;
        addSlot.querySelector('summary').textContent = repeat ? 'Add a weekly repeat' : 'Set up a premiere time';
        addSlot.querySelector('[data-save-slot]').value = (repeat ? 'repeat:' : 'premiere:') + row.dataset.rowIndex;
        var length = lengths[show.value];
        var duration = addSlot.querySelector('[data-duration]');
        if (duration) duration.hidden = Boolean(length);
        addSlot.querySelector('[data-inherited-length]').textContent = length ? 'Show length · ' + length : '';
      }
      if (encoding) {
        var reuse = row.querySelector('input[value="reuse"]:checked');
        encoding.hidden = Boolean(reuse);
      }
    }
    function changeShow() {
      if (previousShow) saved[previousShow] = premiere.value;
      var candidates = choices[show.value] || [];
      premiere.textContent = '';
      premiere.add(new Option('Schedule later', ''));
      candidates.forEach(function (candidate) {
        var option = new Option(candidate.label + ' · ' + candidate.reason +
          (candidate.recommended ? ' (recommended)' : ''), candidate.date);
        option.disabled = candidate.occupied;
        premiere.add(option);
      });
      var available = selectablePremiereDates(choices, show.value);
      premiere.value = available.includes(saved[show.value]) ? saved[show.value] : '';
      var hint = row.querySelector('[data-show-hint]');
      if (hint) hint.hidden = true;
      var setup = row.querySelector('[data-create-show]');
      if (setup && show.value) setup.open = false;
      addSlot.open = false;
      previousShow = show.value;
    }
    if (show && premiere) show.addEventListener('change', changeShow);
    row.addEventListener('change', syncFields);
    syncFields();
  });
})(typeof window !== 'undefined' ? window : globalThis);
