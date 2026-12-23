/* Темы. Подключается в <head>, чтобы цвета применились до первой отрисовки. */
(() => {
  // [название, фон, карточки, текст, приглушённый, акцент, второй акцент, текст на акценте, эффект]
  const T = {
    midnight: ['Чёрная', '#0b0b10', '#181821', '#f4f4f8', '#a3a3b5', '#8b7cff', '#ff6ec7', '#0b0b10', 'blobs'],
    paper:    ['Белая', '#f6f4ef', '#ffffff', '#17161c', '#5f5c6b', '#4a32d6', '#d6336c', '#ffffff', 'blobs'],
    lime:     ['Лайм', '#101408', '#1c2310', '#f2f9e4', '#adbb8f', '#c6f432', '#2ee6a6', '#131a00', 'blobs'],
    neon:     ['Неон', '#0d0221', '#1c0b3b', '#f5edff', '#b7a3d9', '#ff2bd6', '#00f0ff', '#19001f', 'grid'],
    ocean:    ['Океан', '#04182b', '#0a2942', '#e8f6ff', '#93b7d0', '#2dd4ff', '#4f8cff', '#00141f', 'bubbles'],
    sunset:   ['Закат', '#2a0f2e', '#431a40', '#fff0e8', '#d9a9b8', '#ff8a4c', '#ff4f87', '#2a0b00', 'blobs'],
    forest:   ['Лес', '#0c1a14', '#152a20', '#ecf7ee', '#9dbba8', '#5fd68a', '#d9c46a', '#04170c', 'petals'],
    sakura:   ['Сакура', '#ffeef3', '#ffffff', '#3b1426', '#855369', '#c92a63', '#8b3fd1', '#ffffff', 'petals'],
    terminal: ['Терминал', '#020a02', '#08170a', '#c8ffc8', '#72b572', '#35ff5e', '#b6ff3b', '#001a05', 'rain'],
    space:    ['Космос', '#05060f', '#11132a', '#eef0ff', '#989dc4', '#7aa2ff', '#c58bff', '#050a1f', 'stars'],
    lava:     ['Лава', '#170705', '#2b100b', '#fff1ea', '#cc9d8e', '#ff5a1f', '#ffc233', '#1d0600', 'embers'],
    mint:     ['Мята', '#e6faf4', '#ffffff', '#0d2b24', '#41685e', '#00755c', '#1976c5', '#ffffff', 'bubbles'],
    lemon:    ['Лимон', '#fff8d6', '#fffef5', '#2b2400', '#6d6126', '#ffd000', '#ff7a00', '#241c00', 'blobs'],
    grape:    ['Виноград', '#190f2b', '#2a1b45', '#f3edff', '#b4a4d4', '#b78cff', '#7ef0c5', '#160a2b', 'bubbles'],
    ice:      ['Лёд', '#eaf3ff', '#ffffff', '#0f2038', '#4b6182', '#1a62d6', '#0a9fb5', '#ffffff', 'stars'],
    coffee:   ['Кофе', '#1b120d', '#2e2018', '#fbf0e4', '#c0a692', '#d99a5b', '#f0d3a8', '#1e1005', 'embers'],
  };

  const store = {
    get(k) { try { return localStorage.getItem(k); } catch { return null; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch { /* приватный режим */ } },
  };

  const rgb = h => [1, 3, 5].map(i => parseInt(h.slice(i, i + 2), 16));
  const lum = h => {
    const [r, g, b] = rgb(h).map(v => { v /= 255; return v <= .03928 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4; });
    return .2126 * r + .7152 * g + .0722 * b;
  };
  const ratio = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((m, n) => n - m); return (x + .05) / (y + .05); };
  const mix = (a, b, t) => '#' + rgb(a).map((v, i) => Math.round(v + (rgb(b)[i] - v) * t).toString(16).padStart(2, '0')).join('');
  const best = bg => ratio(bg, '#ffffff') >= ratio(bg, '#101014') ? '#ffffff' : '#101014';

  function custom() {
    const bg = store.get('onepis.bg') || '#102a43';
    const accent = store.get('onepis.accent') || '#ffb703';
    const text = best(bg);
    return ['Своя', bg, mix(bg, text, .08), text, mix(bg, text, .72), accent, mix(accent, text, .35), best(accent), 'blobs'];
  }

  function apply(id) {
    if (id !== 'custom' && !T[id]) id = 'midnight';
    const [, bg, surface, text, muted, accent, accent2, on, fx] = id === 'custom' ? custom() : T[id];
    const root = document.documentElement;
    const vars = { bg, surface, text, muted, accent, accent2, on };
    for (const k in vars) root.style.setProperty('--' + k, vars[k]);
    // Цвет акцента для мелкого текста: если акцент сливается с фоном, берём обычный текст.
    root.style.setProperty('--accent-text', ratio(accent, surface) >= 4.5 ? accent : text);
    root.style.colorScheme = lum(bg) > .35 ? 'light' : 'dark';
    root.dataset.theme = id;
    root.dataset.fx = fx;
    document.querySelector('meta[name=theme-color]').content = bg;
    store.set('onepis.theme', id);
  }

  window.Themes = { list: T, apply, custom, store, current: () => document.documentElement.dataset.theme };
  const prefersLight = matchMedia('(prefers-color-scheme: light)').matches;
  apply(store.get('onepis.theme') || (prefersLight ? 'paper' : 'midnight'));
  const still = matchMedia('(prefers-reduced-motion: reduce)').matches;
  document.documentElement.dataset.motion = store.get('onepis.motion') || (still ? 'off' : 'on');
})();
