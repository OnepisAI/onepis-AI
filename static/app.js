'use strict';
const $ = s => document.querySelector(s);
const el = (tag, cls, text) => {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
};
const root = document.documentElement;
const touch = matchMedia('(pointer: coarse)').matches;
const MAX_BYTES = 15 * 1024 * 1024;

const S = {
  chats: [], active: null, rude: false, mode: 'login',
  files: [],            // {file, url}
  streams: new Map(),   // chatId -> {text, status, el, failed}
  preparing: false, load: 0, poll: 0,
};

/* ---------- сервер ---------- */
async function api(url, options = {}) {
  let res;
  try {
    res = await fetch(url, options);
  } catch {
    throw new Error('Нет связи с сервером. Проверь интернет.');
  }
  if (res.ok) return res;
  let detail = '';
  try { detail = (await res.json()).detail; } catch { /* не JSON */ }
  if (res.status === 401 && !url.endsWith('/login')) showAuth();
  const err = new Error(typeof detail === 'string' && detail ? detail : 'Ошибка сервера (' + res.status + ')');
  err.status = res.status;
  throw err;
}
const json = async (url, method = 'GET', body) => (await api(url, {
  method, headers: body ? { 'Content-Type': 'application/json' } : undefined,
  body: body ? JSON.stringify(body) : undefined,
})).json();

let toastTimer;
function toast(text) {
  const t = $('#toast');
  t.textContent = text;
  t.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove('show'), 3500);
}

/* ---------- разметка ответа ---------- */
DOMPurify.addHook('afterSanitizeAttributes', node => {
  if (node.tagName === 'A') { node.target = '_blank'; node.rel = 'noopener noreferrer'; }
});
function markdown(text) {
  return DOMPurify.sanitize(marked.parse(text, { breaks: true, gfm: true }), {
    FORBID_TAGS: ['img', 'style', 'form', 'input', 'button', 'video', 'audio', 'iframe', 'svg'],
    FORBID_ATTR: ['style', 'id', 'class'],
  });
}
async function copy(text) {
  try {
    await navigator.clipboard.writeText(text);
  } catch { // по http в локальной сети clipboard недоступен
    const a = el('textarea');
    a.value = text;
    document.body.append(a);
    a.select();
    const ok = document.execCommand('copy');
    a.remove();
    if (!ok) return toast('Не удалось скопировать');
  }
  toast('Скопировано ✓');
}

/* ---------- прокрутка ---------- */
const scroller = $('#scroll');
let stick = true;
const toEnd = () => { scroller.scrollTop = scroller.scrollHeight; };
scroller.addEventListener('scroll', () => {
  stick = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 80;
  $('#toBottom').hidden = stick;
}, { passive: true });
$('#toBottom').onclick = () => { stick = true; scroller.scrollTo({ top: scroller.scrollHeight, behavior: 'smooth' }); };
new ResizeObserver(() => { if (stick) toEnd(); }).observe(scroller);

/* ---------- сообщения ---------- */
function mascot() {
  const m = el('div', 'mascot');
  m.setAttribute('aria-hidden', 'true');
  m.append(el('i', 'eye'), el('i', 'eye'), el('b'));
  return m;
}
function thumbs(files) {
  const box = el('div', 'thumbs');
  for (const f of files) {
    const video = f.file.type.startsWith('video') || /\.(mp4|mov|mkv|avi)$/i.test(f.file.name);
    const node = el(video ? 'video' : 'img');
    node.src = f.url;
    if (video) { node.muted = true; node.playsInline = true; node.preload = 'metadata'; } else node.alt = f.file.name;
    box.append(node);
  }
  return box;
}
function addMessage(role, content, { files, animate } = {}) {
  const row = el('div', 'msg ' + (role === 'assistant' ? 'bot' : 'user') + (animate ? ' new' : ''));
  const bubble = el('div', 'bubble');
  if (role === 'assistant') {
    const body = el('div', 'md');
    body.innerHTML = markdown(content);
    bubble.append(body);
    if (content) bubble.append(copyTools(content));
    row.append(mascot(), bubble);
  } else {
    if (files?.length) bubble.append(thumbs(files));
    bubble.append(document.createTextNode(content));
    row.append(bubble);
  }
  $('#messages').append(row);
  return row;
}
function copyTools(text) {
  const tools = el('div', 'tools');
  const b = el('button', '', 'Копировать');
  b.type = 'button';
  b.onclick = () => copy(text);
  tools.append(b);
  return tools;
}

function paintStream(st) {
  if (!st.el?.isConnected) return;
  const bubble = st.el.querySelector('.bubble');
  const body = el('div', 'md');
  if (st.text) body.innerHTML = markdown(st.text);
  else if (!st.failed) {
    const dots = el('span', 'dots');
    dots.setAttribute('aria-label', st.status);
    dots.append(el('i'), el('i'), el('i'));
    body.append(dots);
  }
  bubble.replaceChildren(body);
  st.el.querySelector('.mascot').classList.toggle('think', !st.failed);
  if (st.failed) {
    bubble.append(el('p', 'err', '⚠️ ' + st.failed));
    const tools = el('div', 'tools');
    const again = el('button', '', '↻ Повторить');
    again.type = 'button';
    again.onclick = () => retry(st);
    tools.append(again);
    bubble.append(tools);
  }
  if (stick) toEnd();
}
// Перерисовываем не чаще ~12 раз в секунду: длинные ответы не тормозят телефон.
function schedulePaint(st) {
  if (st.timer) return;
  st.timer = setTimeout(() => { st.timer = 0; paintStream(st); }, 80);
}

/* ---------- состояние интерфейса ---------- */
function refreshUI() {
  const st = S.streams.get(S.active);
  const busy = !!(st && !st.failed);
  $('#send').classList.toggle('busy', busy);
  $('#send').setAttribute('aria-label', busy ? 'Остановить' : 'Отправить');
  $('#send').disabled = S.preparing;
  $('#mascot').classList.toggle('think', busy);
  $('#state').textContent = S.preparing ? 'готовлю файлы…' : busy ? st.status : S.rude ? 'сегодня не в духе' : 'на связи';
  root.classList.toggle('rude', S.rude);
  $('#rudeChip').hidden = !S.rude;
  $('#rudeToggle').checked = S.rude;
  $('#empty').hidden = $('#messages').childElementCount > 0;
}

/* ---------- чаты ---------- */
function renderChats() {
  const list = $('#chatList');
  list.replaceChildren(...S.chats.map(c => {
    const li = el('li', c.id === S.active ? 'active' : '');
    const open = el('button', 'open-chat', c.title);
    open.onclick = () => { closeSheets(); if (c.id !== S.active) openChat(c.id); };
    const more = el('button', 'more', '⋯');
    more.setAttribute('aria-label', 'Действия с чатом ' + c.title);
    more.setAttribute('aria-expanded', 'false');
    more.onclick = () => {
      const opened = li.querySelector('.menu');
      for (const m of list.querySelectorAll('.menu')) m.remove();
      for (const x of list.querySelectorAll('.more')) x.setAttribute('aria-expanded', 'false');
      if (opened) return;
      more.setAttribute('aria-expanded', 'true');
      const menu = el('div', 'menu');
      const del = el('button', '', 'Удалить');
      del.onclick = () => { del.disabled = true; removeChat(c.id); };
      menu.append(el('span', '', 'Вернуть будет нельзя'), del);
      li.append(menu);
    };
    li.append(open, more);
    return li;
  }));
  $('#clearAll').hidden = !S.chats.length;
}
let clearTimer;
function resetClear() {
  clearTimeout(clearTimer);
  $('#clearAll').classList.remove('sure');
  $('#clearAll').textContent = '🗑 Очистить историю';
}
$('#clearAll').onclick = async () => {
  const b = $('#clearAll');
  if (!b.classList.contains('sure')) { // второе нажатие подтверждает
    b.classList.add('sure');
    b.textContent = 'Удалить ВСЕ чаты навсегда?';
    clearTimer = setTimeout(resetClear, 4000);
    return;
  }
  resetClear();
  try { await json('/api/conversations', 'DELETE'); } catch (e) { return toast(e.message); }
  clearTimeout(S.poll);
  S.load++;
  S.streams.clear();
  S.chats = [];
  S.active = null;
  S.rude = false;
  $('#messages').replaceChildren();
  renderChats();
  refreshUI();
  closeSheets();
  toast('История очищена');
};
async function loadChats() {
  S.chats = await json('/api/conversations');
  renderChats();
}
async function openChat(id) {
  const ticket = ++S.load;
  clearTimeout(S.poll);
  if (S.streams.get(S.active)?.remote) S.streams.delete(S.active);
  if (S.streams.get(id)?.remote) S.streams.delete(id);
  S.active = id;
  Themes.store.set('onepis.chat', id);
  $('#messages').replaceChildren();
  $('#empty').hidden = true;
  renderChats();
  let data;
  try {
    data = await json(`/api/conversations/${id}/messages`);
  } catch (e) {
    if (ticket === S.load) { toast(e.message); refreshUI(); }
    return;
  }
  if (ticket !== S.load) return; // пока грузили, открыли другой чат
  S.rude = data.rude;
  $('#messages').replaceChildren();
  for (const m of data.messages) addMessage(m.role, m.content);
  const st = S.streams.get(id);
  if (st) {
    st.el = addMessage('assistant', '');
    paintStream(st);
  } else if (data.pending) { // ответ пишется на сервере, а соединение потеряно
    const row = addMessage('assistant', '');
    const ghost = { el: row, text: data.pending.text, status: 'печатает…' };
    paintStream(ghost);
    S.streams.set(id, { ...ghost, remote: true });
    S.poll = setTimeout(() => { S.streams.delete(id); if (S.active === id) openChat(id); }, 1500);
  }
  stick = true;
  refreshUI();
  toEnd();
}
let creating = null;
function newChat() {
  // не создаём пустые дубли
  if (S.active && !$('#messages').childElementCount && !S.streams.has(S.active)) {
    closeSheets();
    return Promise.resolve(S.active);
  }
  creating ||= (async () => {
    const c = await json('/api/conversations', 'POST');
    S.chats.unshift(c);
    closeSheets();
    await openChat(c.id);
    return c.id;
  })().finally(() => { creating = null; });
  return creating;
}
async function removeChat(id) {
  try {
    await json(`/api/conversations/${id}`, 'DELETE');
  } catch (e) {
    return toast(e.message);
  }
  S.streams.delete(id);
  S.chats = S.chats.filter(c => c.id !== id);
  if (S.active === id) {
    S.active = null;
    S.rude = false;
    $('#messages').replaceChildren();
    if (S.chats.length) await openChat(S.chats[0].id);
    else refreshUI();
  }
  renderChats();
}

/* ---------- файлы ---------- */
function renderPreviews() {
  const box = $('#previews');
  box.hidden = !S.files.length;
  box.replaceChildren(...S.files.map((f, i) => {
    const wrap = el('div', 'preview');
    wrap.append(thumbs([f]).firstChild);
    const x = el('button', '', '✕');
    x.type = 'button';
    x.setAttribute('aria-label', 'Убрать файл');
    x.onclick = () => { URL.revokeObjectURL(f.url); S.files.splice(i, 1); renderPreviews(); };
    wrap.append(x);
    return wrap;
  }));
}
// Уменьшаем фото прямо на телефоне: отправка в разы быстрее, и HEIC превращается в JPG.
async function shrink(file) {
  if (!file.type.startsWith('image/')) return file;
  let bitmap;
  try { bitmap = await createImageBitmap(file, { imageOrientation: 'from-image' }); } catch { return file; }
  const scale = Math.min(1, 1600 / Math.max(bitmap.width, bitmap.height));
  if (scale === 1 && file.size < 600 * 1024 && /jpeg|png|webp/.test(file.type)) return file;
  const canvas = el('canvas');
  canvas.width = Math.round(bitmap.width * scale);
  canvas.height = Math.round(bitmap.height * scale);
  const ctx = canvas.getContext('2d');
  ctx.fillStyle = '#fff';
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  ctx.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
  bitmap.close();
  const blob = await new Promise(r => canvas.toBlob(r, 'image/jpeg', .85));
  return blob ? new File([blob], file.name.replace(/\.\w+$/, '') + '.jpg', { type: 'image/jpeg' }) : file;
}
function addFiles(list) {
  for (const file of list) {
    if (S.files.length >= 4) { toast('Не больше 4 файлов'); break; }
    if (!/^(image|video)\//.test(file.type) && !/\.(mkv|avi|mov|mp4)$/i.test(file.name)) {
      toast('Можно только фото и видео');
      continue;
    }
    S.files.push({ file, url: URL.createObjectURL(file) });
  }
  renderPreviews();
}
$('#files').onchange = e => { addFiles(e.target.files); e.target.value = ''; };
$('#input').addEventListener('paste', e => { if (e.clipboardData.files.length) { e.preventDefault(); addFiles(e.clipboardData.files); } });

/* ---------- отправка ---------- */
async function send() {
  if (S.preparing) return;
  const text = input.value.trim();
  const files = S.files;
  if (!text && !files.length) return input.focus();
  S.preparing = true;
  refreshUI();
  let prepared, id = S.active;
  try {
    prepared = await Promise.all(files.map(f => shrink(f.file)));
    const bad = prepared.find(f => !/\.(jpe?g|png|webp|mp4|avi|mov|mkv)$/i.test(f.name));
    if (bad) throw new Error('Формат не поддерживается: ' + bad.name);
    if (prepared.reduce((n, f) => n + f.size, 0) > MAX_BYTES) throw new Error('Файлы больше 15 МБ. Возьми видео покороче.');
    id ??= await newChat();
  } catch (e) {
    S.preparing = false;
    refreshUI();
    return toast(e.message);
  }
  S.preparing = false;
  input.value = '';
  S.files = [];
  autosize();
  renderPreviews();
  stick = true;
  const userRow = S.active === id ? addMessage('user', text || 'Проанализируй прикреплённые файлы.', { files, animate: true }) : null;
  run({ id, text, prepared, original: files, userRow });
}

async function retry(old) {
  if (S.streams.get(old.req.id) !== old) return;
  old.el?.remove();
  run(old.req, true);
}

async function run(req, isRetry = false) {
  const { id } = req;
  const st = { text: '', status: 'думает…', req };
  S.streams.set(id, st);
  if (S.active === id) st.el = addMessage('assistant', '', { animate: true });
  paintStream(st);
  refreshUI();
  if (stick) toEnd();

  const form = new FormData();
  form.append('conversation_id', id);
  form.append('prompt', req.text);
  if (isRetry && req.saved) form.append('retry', 'true'); // сервер уже сохранил это сообщение
  for (const f of req.prepared) form.append('files', f, f.name);

  let accepted = false, finished = false;
  try {
    const res = await api('/api/chat', { method: 'POST', body: form });
    accepted = req.saved = true;
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    while (!finished) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let cut;
      while ((cut = buffer.indexOf('\n\n')) >= 0) {
        const line = buffer.slice(0, cut);
        buffer = buffer.slice(cut + 2);
        if (!line.startsWith('data: ')) continue;
        const data = JSON.parse(line.slice(6));
        if (data.type === 'start') {
          const chat = S.chats.find(c => c.id === id);
          if (chat) chat.title = data.title;
          S.chats.sort((a, b) => (b.id === id) - (a.id === id));
          renderChats();
          if (data.media) st.status = 'смотрит файлы…';
          if (S.active === id) S.rude = data.rude;
          refreshUI();
        } else if (data.type === 'delta') {
          st.text += data.text;
          if (st.status !== 'печатает…') { st.status = 'печатает…'; refreshUI(); }
          schedulePaint(st);
        } else if (data.type === 'error') {
          st.failed = data.text;
          finished = true;
        } else if (data.type === 'done') {
          finished = true;
        }
      }
    }
    if (!finished) throw new Error('lost');
  } catch (e) {
    if (S.streams.get(id) !== st) return; // остановлено или чат удалён
    if (accepted) { // телефон заснул или пропала сеть: ответ продолжает писаться на сервере
      S.streams.delete(id);
      clearTimeout(st.timer);
      if (S.active === id) { toast('Связь прервалась, восстанавливаю…'); setTimeout(() => S.active === id && openChat(id), 1200); }
      return;
    }
    st.failed = e.message;
    if (e.status && e.status !== 429 && e.status < 500) { // сервер не принял запрос: возвращаем текст и файлы
      S.streams.delete(id);
      st.el?.remove();
      req.userRow?.remove();
      if (!input.value) input.value = req.text;
      if (!S.files.length) { S.files = req.original; renderPreviews(); }
      autosize();
      refreshUI();
      return toast(e.message);
    }
  }
  if (S.streams.get(id) !== st) return;
  clearTimeout(st.timer);
  st.timer = 0;
  if (st.failed) {
    paintStream(st);
  } else {
    S.streams.delete(id);
    paintStream(st);
    st.el?.querySelector('.mascot').classList.remove('think');
    st.el?.querySelector('.bubble').append(copyTools(st.text.trim()));
    if (stick) toEnd();
  }
  refreshUI();
}

async function stop() {
  const id = S.active;
  const st = S.streams.get(id);
  if (!st || st.failed) return;
  S.streams.delete(id);
  clearTimeout(st.timer);
  clearTimeout(S.poll);
  refreshUI();
  try { await json(`/api/conversations/${id}/stop`, 'POST'); } catch (e) { toast(e.message); }
  if (S.active === id) openChat(id);
}

const input = $('#input');
function autosize() {
  input.style.height = '44px';
  input.style.height = Math.min(input.scrollHeight, 140) + 'px';
}
input.addEventListener('input', autosize);
input.addEventListener('keydown', e => {
  // На телефоне Enter — новая строка, на компьютере — отправка.
  if (e.key === 'Enter' && !e.shiftKey && !touch && !e.isComposing) {
    e.preventDefault();
    const st = S.streams.get(S.active);
    if (!st || st.failed) submit();
  }
});
function submit() {
  const st = S.streams.get(S.active);
  if (st?.failed) { S.streams.delete(S.active); st.el?.querySelector('.tools')?.remove(); }
  send();
}
$('#composer').onsubmit = e => {
  e.preventDefault();
  const st = S.streams.get(S.active);
  if (st && !st.failed) stop(); else submit();
};
// не закрывать клавиатуру телефона при нажатии на кнопку отправки
$('#send').addEventListener('pointerdown', e => { if (document.activeElement === input) e.preventDefault(); });
$('#newChat').onclick = () => newChat().catch(e => toast(e.message));
for (const b of document.querySelectorAll('[data-idea]')) {
  b.onclick = () => { input.value = b.dataset.idea; autosize(); submit(); };
}

/* ---------- грубый режим ---------- */
async function setRude(value) {
  try {
    if (!S.active) await newChat();
    const id = S.active;
    await json(`/api/conversations/${id}/style`, 'PUT', { rude: value });
    if (S.active === id) S.rude = value;
    toast(value ? 'Грубый режим включён. Сам напросился 😏' : 'Ладно, буду вежливым 🙂');
  } catch (e) {
    toast(e.message);
  }
  refreshUI();
}
$('#rudeToggle').onchange = e => setRude(e.target.checked);
$('#rudeChip').onclick = () => setRude(false);

/* ---------- шторки ---------- */
let opener = null;
function closeSheets() {
  const open = document.querySelector('.sheet.open');
  if (!open) return;
  resetClear();
  open.classList.remove('open');
  open.inert = true;
  $('#shade').hidden = true;
  $('#app').inert = $('#auth').inert = false;
  opener?.focus({ preventScroll: true });
}
function openSheet(id, from) {
  const previous = from?.closest('.sheet') ? opener : from; // чтобы фокус вернулся на видимую кнопку
  closeSheets();
  opener = previous;
  const sheet = $('#' + id);
  sheet.inert = false;
  sheet.classList.add('open');
  $('#shade').hidden = false;
  $('#app').inert = $('#auth').inert = true;
  $('#rudeRow').hidden = $('#app').hidden;
  input.blur();
  if (id === 'reports') loadReports();
}
for (const b of document.querySelectorAll('[data-open]')) b.onclick = () => openSheet(b.dataset.open, b);
for (const b of document.querySelectorAll('[data-close]')) b.onclick = closeSheets;
$('#shade').onclick = closeSheets;
addEventListener('keydown', e => { if (e.key === 'Escape') closeSheets(); });
// свайп, чтобы закрыть шторку
for (const sheet of document.querySelectorAll('.sheet')) {
  let x = 0, y = 0;
  sheet.addEventListener('touchstart', e => { x = e.touches[0].clientX; y = e.touches[0].clientY; }, { passive: true });
  sheet.addEventListener('touchend', e => {
    const dx = e.changedTouches[0].clientX - x;
    const dy = e.changedTouches[0].clientY - y;
    if (Math.abs(dx) > 70 && Math.abs(dy) < 50 && (dx < 0) === sheet.classList.contains('left')) closeSheets();
  }, { passive: true });
}

/* ---------- недочёты ---------- */
async function loadReports() {
  $('#reportForm').hidden = !S.user;
  $('#reportLogin').hidden = !!S.user;
  let rows;
  try { rows = await json('/api/reports'); } catch (e) { return toast(e.message); }
  const list = $('#reportList');
  list.replaceChildren(...rows.map(reportItem));
  if (!rows.length) list.append(el('li', 'muted', 'Пока никто не жаловался.'));
}
function reportItem(r) {
  const li = el('li');
  const meta = el('div', 'meta');
  meta.append(el('span', '', `${r.author} · ${r.date}`));
  if (r.can_delete) {
    const x = el('button', 'link', 'Удалить');
    x.type = 'button';
    x.onclick = async () => {
      if (x.textContent === 'Удалить') { x.textContent = 'Точно?'; return; }
      try { await json('/api/reports/' + r.id, 'DELETE'); } catch (e) { return toast(e.message); }
      loadReports();
    };
    meta.append(x);
  }
  li.append(meta, el('div', '', r.text));
  if (r.reply) {
    const answer = el('div', 'answer');
    answer.append(el('strong', '', 'Команда разработки: '), document.createTextNode(r.reply));
    li.append(answer);
  }
  if (S.user?.admin) {
    const form = el('form', 'reply-form');
    const area = el('textarea');
    area.rows = 2;
    area.maxLength = 1000;
    area.required = true;
    area.value = r.reply || '';
    area.placeholder = 'Ответ команды';
    form.append(area, el('button', 'primary', r.reply ? 'Изменить ответ' : 'Ответить'));
    form.onsubmit = async e => {
      e.preventDefault();
      if (!area.value.trim()) return;
      try { await json(`/api/reports/${r.id}/reply`, 'PUT', { text: area.value.trim() }); } catch (err) { return toast(err.message); }
      loadReports();
    };
    li.append(form);
  }
  return li;
}
$('#reportForm').onsubmit = async e => {
  e.preventDefault();
  const text = $('#reportText').value.trim();
  if (!text) return toast('Опишите проблему');
  const button = e.target.querySelector('button');
  button.disabled = true;
  try {
    await json('/api/reports', 'POST', { text });
    $('#reportText').value = '';
    toast('Отправлено, спасибо!');
    await loadReports();
  } catch (err) {
    toast(err.message);
  } finally {
    button.disabled = false;
  }
};

/* ---------- темы ---------- */
function markTheme() {
  for (const b of $('#themes').children) b.setAttribute('aria-pressed', b.dataset.id === Themes.current());
}
function changeTheme(id, event) {
  const run = () => { Themes.apply(id); markTheme(); paintCustom(); };
  if (document.startViewTransition && root.dataset.motion === 'on' && event) {
    root.style.setProperty('--cx', event.clientX + 'px');
    root.style.setProperty('--cy', event.clientY + 'px');
    document.startViewTransition(run);
  } else run();
}
function swatch(id, t) {
  const b = el('button', 'theme');
  b.type = 'button';
  b.dataset.id = id;
  const dot = el('i');
  b.append(dot, el('span', '', t[0]));
  Object.assign(b.style, { background: t[1], color: t[3] });
  dot.style.background = `linear-gradient(120deg, ${t[5]}, ${t[6]})`;
  b.onclick = e => changeTheme(id, e);
  return b;
}
function paintCustom() {
  const t = Themes.custom();
  const old = $('#themes [data-id=custom]');
  const fresh = swatch('custom', t);
  if (old) old.replaceWith(fresh); else $('#themes').append(fresh);
  $('#customBg').value = t[1];
  $('#customAccent').value = t[5];
  markTheme();
}
$('#themes').append(...Object.entries(Themes.list).map(([id, t]) => swatch(id, t)));
paintCustom();
for (const [sel, key] of [['#customBg', 'onepis.bg'], ['#customAccent', 'onepis.accent']]) {
  $(sel).oninput = e => { Themes.store.set(key, e.target.value); Themes.apply('custom'); paintCustom(); };
}
$('#motion').checked = root.dataset.motion === 'on';
$('#motion').onchange = e => {
  root.dataset.motion = e.target.checked ? 'on' : 'off';
  Themes.store.set('onepis.motion', root.dataset.motion);
};

/* ---------- фон ---------- */
for (let i = 0; i < 14; i++) {
  const p = el('i');
  const r = n => ((i * 137.5 + n * 61.8) % 100) / 100; // равномерный «случайный» разброс
  p.style.cssText = `--x:${(r(1) * 96).toFixed(1)}%;--y:${(r(2) * 92).toFixed(1)}%;--w:${Math.round(20 + r(3) * 50)}px;--t:${(9 + r(4) * 12).toFixed(1)}s;--d:-${(r(5) * 20).toFixed(1)}s`;
  $('#fx').append(p);
}
document.addEventListener('visibilitychange', () => root.classList.toggle('paused', document.hidden));

/* ---------- высота под клавиатуру телефона ---------- */
const vv = window.visualViewport;
if (vv) {
  const fit = () => {
    if (vv.scale > 1.01) return; // пользователь увеличил страницу пальцами
    root.style.setProperty('--vh', vv.height + 'px');
    window.scrollTo(0, 0);
    if (stick) toEnd();
  };
  vv.addEventListener('resize', fit);
  fit();
}

/* ---------- вход ---------- */
function showAuth() {
  closeSheets();
  S.user = null;
  clearTimeout(S.poll);
  S.streams.clear();
  S.active = null;
  S.chats = [];
  S.rude = false;
  S.load++;
  input.value = '';
  for (const f of S.files) URL.revokeObjectURL(f.url);
  S.files = [];
  renderPreviews();
  $('#messages').replaceChildren();
  renderChats();
  root.classList.remove('rude');
  $('#app').hidden = true;
  $('#auth').hidden = false;
}
async function enter(user) {
  closeSheets();
  S.user = user;
  $('#auth').hidden = true;
  $('#app').hidden = false;
  $('#userEmail').textContent = user.email;
  await loadChats();
  const saved = Number(Themes.store.get('onepis.chat'));
  const id = S.chats.find(c => c.id === saved)?.id ?? S.chats[0]?.id;
  if (id) await openChat(id); else refreshUI();
}
for (const b of document.querySelectorAll('[data-auth]')) {
  b.onclick = () => {
    S.mode = b.dataset.auth;
    document.querySelector('.seg').dataset.mode = S.mode;
    for (const x of document.querySelectorAll('[data-auth]')) x.setAttribute('aria-pressed', x === b);
    $('#authSubmit').textContent = S.mode === 'login' ? 'Войти' : 'Создать аккаунт';
    $('#password').autocomplete = S.mode === 'login' ? 'current-password' : 'new-password';
    $('#authError').textContent = '';
  };
}
$('#authForm').onsubmit = async e => {
  e.preventDefault();
  const email = $('#email').value.trim();
  const password = $('#password').value;
  const error = $('#authError');
  if (!/^\S+@\S+\.\S+$/.test(email)) return (error.textContent = 'Проверь email');
  if (password.length < 8) return (error.textContent = 'Пароль — минимум 8 символов');
  error.textContent = '';
  $('#authSubmit').disabled = true;
  try {
    const user = await json('/api/' + S.mode, 'POST', { email, password, remember: $('#remember').checked });
    $('#password').value = '';
    await enter(user);
  } catch (err) {
    error.textContent = err.status === 422 ? 'Проверь email и пароль' : err.message;
  } finally {
    $('#authSubmit').disabled = false;
  }
};
$('#logout').onclick = async () => {
  try { await json('/api/logout', 'POST'); } catch (e) { return toast(e.message); }
  showAuth();
};

(async () => {
  try {
    await enter(await json('/api/me'));
  } catch (e) {
    if (e.status !== 401) toast(e.message);
    if ($('#app').hidden) showAuth();
  }
})();
