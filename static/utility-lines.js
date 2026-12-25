// Site capture: draw, label, edit, delete and import utility lines on the site map.
// Works on both map engines: Leaflet (window.L) and Google Maps (window.google.maps).
(() => {
  const box = document.getElementById('utility-editor');
  if (!box) return;
  const $ = id => document.getElementById(id);
  const project = box.dataset.project, csrf = box.dataset.csrf;
  let types = {}, utilities = [];
  try { types = JSON.parse(box.dataset.types || '{}'); } catch { types = {}; }
  try { utilities = JSON.parse(box.dataset.utilities || '[]'); } catch { utilities = []; }
  const color = type => (types[type] || types.other || ['', '#e5e7eb'])[1];
  const typeLabel = type => (types[type] || types.other || ['Other'])[0];
  const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));

  let map = null, engine = '', drawing = false, editingId = null, draft = [];
  let saved = [], draftShapes = [];
  window.siteCaptureUtilityDrawing = false;

  // ---- map engine adapter ----------------------------------------------------------
  const isLeaflet = m => !!(window.L && m instanceof window.L.Map);
  const line = (points, opts) => {
    if (engine === 'leaflet') {
      const shadow = window.L.polyline(points, {color: '#000', opacity: .45, weight: opts.weight + 4, interactive: false, dashArray: opts.dash}).addTo(map);
      const main = window.L.polyline(points, {color: opts.color, opacity: 1, weight: opts.weight, interactive: !!opts.label, bubblingMouseEvents: true, dashArray: opts.dash}).addTo(map);
      if (opts.label) { const tip = document.createElement('span'); tip.textContent = opts.label; main.bindTooltip(tip, {sticky: true, className: 'utility-label-tip'}); }
      return {remove: () => { map.removeLayer(shadow); map.removeLayer(main); }};
    }
    const path = points.map(([lat, lng]) => ({lat, lng}));
    const g = window.google.maps;
    const dashIcons = opts.dash ? [{icon: {path: 'M 0,-1 0,1', strokeOpacity: 1, scale: opts.weight}, offset: '0', repeat: '14px'}] : undefined;
    const shadow = new g.Polyline({map, path, clickable: false, strokeColor: '#000', strokeOpacity: .45, strokeWeight: opts.weight + 4, zIndex: 40});
    const main = new g.Polyline({map, path, clickable: false, strokeColor: opts.color, strokeOpacity: opts.dash ? 0 : 1, strokeWeight: opts.weight, icons: dashIcons, zIndex: 41});
    return {remove: () => { shadow.setMap(null); main.setMap(null); }};
  };
  const dot = (point, fill) => {
    if (engine === 'leaflet') {
      const m = window.L.circleMarker(point, {radius: 5, color: '#fff', weight: 2, fillColor: fill, fillOpacity: 1, interactive: false}).addTo(map);
      return {remove: () => map.removeLayer(m)};
    }
    const g = window.google.maps;
    const m = new g.Marker({map, position: {lat: point[0], lng: point[1]}, clickable: false, zIndex: 50,
      icon: {path: g.SymbolPath.CIRCLE, scale: 5, fillColor: fill, fillOpacity: 1, strokeColor: '#fff', strokeWeight: 2}});
    return {remove: () => m.setMap(null)};
  };
  const onMapClick = handler => {
    if (engine === 'leaflet') map.on('click', e => handler([e.latlng.lat, e.latlng.lng]));
    else map.addListener('click', e => handler([e.latLng.lat(), e.latLng.lng()]));
  };
  const setDoubleClickZoom = enabled => {
    if (engine === 'leaflet') enabled ? map.doubleClickZoom.enable() : map.doubleClickZoom.disable();
    else map.setOptions({disableDoubleClickZoom: !enabled});
  };

  // ---- rendering -------------------------------------------------------------------
  const hint = text => { $('utility-hint').textContent = text; };
  const drawSaved = () => {
    saved.forEach(shape => shape.remove()); saved = [];
    if (!map) return;
    utilities.forEach(u => {
      if (u.id === editingId) return;
      saved.push(line(u.points, {color: u.color || color(u.type), weight: 4, label: [typeLabel(u.type), u.label].filter(Boolean).join(' · ')}));
    });
  };
  const drawDraft = () => {
    draftShapes.forEach(shape => shape.remove()); draftShapes = [];
    if (map && draft.length) {
      const c = color($('utility-type').value);
      if (draft.length > 1) draftShapes.push(line(draft, {color: c, weight: 5, dash: '8 6'}));
      draft.forEach(p => draftShapes.push(dot(p, c)));
    }
    $('utility-undo').disabled = !draft.length;
    $('utility-save').disabled = draft.length < 2;
    $('utility-cancel').disabled = !drawing && !editingId && !draft.length;
  };
  const renderList = () => {
    const list = $('utility-list');
    if (!utilities.length) { list.innerHTML = '<li class="empty">No utility lines yet.</li>'; return; }
    list.innerHTML = utilities.map(u => `<li data-id="${u.id}"${u.id === editingId ? ' class="editing"' : ''}><i style="background:${esc(u.color || color(u.type))}"></i><span>${esc(u.label || typeLabel(u.type))} <small>${esc(typeLabel(u.type))} · ${u.points.length} points</small></span><button type="button" data-act="edit">Edit</button><button type="button" class="del" data-act="delete">Delete</button></li>`).join('');
  };
  const refresh = () => { drawSaved(); drawDraft(); renderList(); };

  // ---- editing state ---------------------------------------------------------------
  const stopDrawing = () => {
    drawing = false; window.siteCaptureUtilityDrawing = false;
    if (map) setDoubleClickZoom(true);
    $('utility-draw').textContent = editingId ? 'Add points' : 'Draw line';
  };
  const reset = message => {
    stopDrawing(); editingId = null; draft = [];
    $('utility-label').value = ''; $('utility-draw').textContent = 'Draw line';
    refresh(); if (message) hint(message);
  };
  const startDrawing = () => {
    if (!map) { hint('The map is still loading. Try again in a moment.'); return; }
    window.siteCaptureStopTools?.();
    drawing = true; window.siteCaptureUtilityDrawing = true; setDoubleClickZoom(false);
    $('utility-draw').textContent = 'Drawing… click map';
    hint('Click along the utility on the map. Double-click to finish, then Save line.');
    drawDraft();
  };

  // ---- server calls ----------------------------------------------------------------
  const post = async (url, form) => {
    form.append('_csrf', csrf); form.append('project', project);
    const response = await fetch(url, {method: 'POST', body: form, credentials: 'same-origin',
      headers: {'X-Requested-With': 'XMLHttpRequest', 'X-CSRF-Token': csrf}});
    let data = null;
    try { data = await response.json(); } catch { data = null; }
    if (!response.ok || !data || !data.ok) throw new Error((data && data.message) || 'Something went wrong. Reload and try again.');
    utilities = data.utilities || utilities;
    return data.message;
  };
  const save = async () => {
    if (draft.length < 2) { hint('Draw at least two points for the utility line.'); return; }
    const form = new FormData();
    form.append('utility_type', $('utility-type').value);
    form.append('label', $('utility-label').value.trim());
    form.append('points', JSON.stringify(draft));
    if (editingId) form.append('id', String(editingId));
    $('utility-save').disabled = true;
    try { reset(await post('/admin/projects/utilities', form)); }
    catch (error) { hint(error.message); drawDraft(); }
  };

  // ---- events ----------------------------------------------------------------------
  $('utility-draw').addEventListener('click', () => (drawing ? (stopDrawing(), hint(draft.length > 1 ? 'Line paused. Save line, or Add points to continue.' : 'Drawing paused.'), drawDraft()) : startDrawing()));
  $('utility-undo').addEventListener('click', () => { draft.pop(); drawDraft(); });
  $('utility-cancel').addEventListener('click', () => reset('Cancelled. Nothing was changed.'));
  $('utility-save').addEventListener('click', save);
  $('utility-type').addEventListener('change', drawDraft);
  $('utility-list').addEventListener('click', async event => {
    const button = event.target.closest('button'); if (!button) return;
    const id = Number(button.closest('li').dataset.id), item = utilities.find(u => u.id === id);
    if (!item) return;
    if (button.dataset.act === 'edit') {
      stopDrawing(); editingId = id; draft = item.points.map(p => [...p]);
      $('utility-type').value = item.type; $('utility-label').value = item.label || '';
      $('utility-draw').textContent = 'Add points';
      hint('Editing: change the type or label, use Undo point or Add points, then Save line.');
      refresh();
      return;
    }
    if (!confirm(`Delete the utility line “${item.label || typeLabel(item.type)}”? Clients will no longer see it.`)) return;
    try {
      const message = await post(`/admin/projects/utilities/${id}/delete`, new FormData());
      if (editingId === id) reset(message); else { refresh(); hint(message); }
    } catch (error) { hint(error.message); }
  });
  $('utility-import').addEventListener('submit', async event => {
    event.preventDefault();
    const formEl = event.currentTarget, form = new FormData(formEl), button = formEl.querySelector('button');
    button.disabled = true; hint('Importing…');
    try { const message = await post('/admin/projects/utilities/import', form); formEl.reset(); reset(message); }
    catch (error) { hint(error.message); }
    finally { button.disabled = false; }
  });
  // Other drawing tools take over the map: pause utility drawing first.
  document.addEventListener('click', event => {
    if (drawing && event.target.closest('#path-draw,#addRoute,#site-boundary-draw,#path-center,#alignImage')) {
      stopDrawing(); hint('Utility drawing paused while you use another tool.'); drawDraft();
    }
  }, true);
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && drawing) { stopDrawing(); hint('Drawing paused. Save line, or Add points to continue.'); drawDraft(); }
  });

  // ---- attach to the map once it exists (Google Maps loads asynchronously) -----------
  const attach = () => {
    const candidate = window.siteCaptureMap;
    if (!candidate) return false;
    if (isLeaflet(candidate)) engine = 'leaflet';
    else if (window.google?.maps && candidate instanceof window.google.maps.Map) engine = 'google';
    else return false;
    map = candidate;
    onMapClick(point => {
      if (!drawing) return;
      const last = draft[draft.length - 1];
      if (last && Math.abs(last[0] - point[0]) < 1e-9 && Math.abs(last[1] - point[1]) < 1e-9) return;
      draft.push(point); drawDraft();
    });
    const finish = () => { if (drawing && draft.length >= 2) { stopDrawing(); hint('Line finished. Check the type and label, then Save line.'); drawDraft(); } };
    if (engine === 'leaflet') map.on('dblclick', finish); else map.addListener('dblclick', finish);
    refresh();
    return true;
  };
  renderList();
  if (!attach()) {
    let tries = 0;
    const timer = setInterval(() => { if (attach() || ++tries > 100) clearInterval(timer); }, 300);
  }
})();
