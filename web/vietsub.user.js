// ==UserScript==
// @name         Vietsub Bilibili (local)
// @namespace    vietsub-local
// @version      0.1.1
// @description  Hiện phụ đề tiếng Việt (dịch bởi scripts/vietsub.py, server local) trên trình phát Bilibili
// @match        https://www.bilibili.com/video/*
// @match        https://www.bilibili.com/*/video/*
// @match        https://www.bilibili.com/list/*
// @updateURL    http://127.0.0.1:8765/vietsub.user.js
// @downloadURL  http://127.0.0.1:8765/vietsub.user.js
// @grant        GM_xmlhttpRequest
// @grant        GM_getValue
// @grant        GM_setValue
// @connect      127.0.0.1
// @connect      localhost
// @run-at       document-idle
// ==/UserScript==

(function () {
  'use strict';

  const SERVER = 'http://127.0.0.1:8765';
  const POLL_PARTIAL_MS = 30000;  // translation still running: refresh every 30 s
  const POLL_MISSING_MS = 60000;  // no project yet / server down

  const opt = {
    on: GM_getValue('on', true),
    zh: GM_getValue('zh', false),
    bottom: GM_getValue('bottom', 9),   // % of player height
    scale: GM_getValue('scale', 1.0),
  };
  const save = () => Object.entries(opt).forEach(([k, v]) => GM_setValue(k, v));

  let key = '';          // "BV...|p"
  let data = null;       // server payload
  let nextFetch = 0;
  let loading = false;
  let lastToast = '';

  // ------------------------------------------------------------------ video id

  function currentKey() {
    const url = new URL(location.href);
    const m = url.pathname.match(/\/video\/(BV[0-9A-Za-z]{10})/);
    const bvid = m ? m[1] : url.searchParams.get('bvid');
    if (!bvid) return '';
    const p = parseInt(url.searchParams.get('p') || '1', 10) || 1;
    return `${bvid}|${p}`;
  }

  function load(force) {
    if (loading || !key || (!force && Date.now() < nextFetch)) return;
    loading = true;
    const [bvid, p] = key.split('|');
    const forKey = key;
    GM_xmlhttpRequest({
      method: 'GET',
      url: `${SERVER}/api/subs?bvid=${bvid}&p=${p}`,
      timeout: 10000,
      onload(r) {
        loading = false;
        if (forKey !== key) return;
        if (r.status === 200) {
          data = JSON.parse(r.responseText);
          const partial = data.chunks_done < data.chunks_total;
          nextFetch = partial ? Date.now() + POLL_PARTIAL_MS : Infinity;
          toast(`Vietsub: ${data.vi.length} câu` +
                (partial ? ` (đang dịch ${data.chunks_done}/${data.chunks_total} chunk)` : '') +
                (data.approved ? '' : ' · chưa duyệt'));
        } else {
          data = null;
          nextFetch = Date.now() + POLL_MISSING_MS;
          toast(r.status === 404 ? 'Vietsub: chưa có bản dịch cho video này'
                                 : `Vietsub: lỗi server ${r.status}`);
        }
      },
      onerror() { fail(forKey); },
      ontimeout() { fail(forKey); },
    });
  }

  function fail(forKey) {
    loading = false;
    if (forKey !== key) return;
    nextFetch = Date.now() + POLL_MISSING_MS;
    toast('Vietsub: không kết nối được server (chạy: python scripts/vietsub.py serve)');
  }

  // ------------------------------------------------------------------ overlay

  const layer = document.createElement('div');
  layer.id = 'vietsub-layer';
  layer.innerHTML = '<div class="vs-zh"></div><div class="vs-vi"></div><div class="vs-toast"></div>';
  const zhEl = layer.querySelector('.vs-zh');
  const viEl = layer.querySelector('.vs-vi');
  const toastEl = layer.querySelector('.vs-toast');
  let toastTimer = 0;

  const style = document.createElement('style');
  style.textContent = `
    #vietsub-layer { position:absolute; inset:0; pointer-events:none; z-index:20; }
    #vietsub-layer .vs-vi, #vietsub-layer .vs-zh {
      position:absolute; left:4%; right:4%; text-align:center; white-space:pre-line;
      color:#fff; font-family:Arial,"Segoe UI",Roboto,sans-serif; font-weight:700; line-height:1.25;
      text-shadow:-2px -2px 0 #000,2px -2px 0 #000,-2px 2px 0 #000,2px 2px 0 #000,0 0 4px #000;
    }
    #vietsub-layer .vs-zh { color:#ffe9a8; font-weight:400; }
    #vietsub-layer .vs-toast {
      position:absolute; top:12px; left:12px; padding:4px 10px; border-radius:4px;
      background:rgba(0,0,0,.7); color:#fff; font:13px Arial,sans-serif; opacity:0; transition:opacity .3s;
    }
    #vietsub-layer .vs-toast.show { opacity:1; }`;
  document.head.appendChild(style);

  function toast(msg, force) {
    if (msg === lastToast && !force) return;
    lastToast = msg;
    toastEl.textContent = msg;
    toastEl.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toastEl.classList.remove('show'), 3500);
  }

  function findVideo() {
    return document.querySelector('.bpx-player-video-wrap video, .bpx-player-video-wrap bwp-video') ||
           document.querySelector('video');
  }

  function attach(video) {
    const host = video.closest('.bpx-player-video-area') || video.parentElement;
    if (host && layer.parentElement !== host) {
      if (getComputedStyle(host).position === 'static') host.style.position = 'relative';
      host.appendChild(layer);
    }
    return host;
  }

  function cueAt(list, t) {
    let lo = 0, hi = list.length - 1, best = -1;
    while (lo <= hi) {
      const mid = (lo + hi) >> 1;
      if (list[mid].s <= t) { best = mid; lo = mid + 1; } else hi = mid - 1;
    }
    return best >= 0 && t < list[best].e ? list[best].t : '';
  }

  function setText(el, text) {
    if (el.textContent !== text) el.textContent = text;
  }

  function tick() {
    const k = currentKey();
    if (k !== key) {
      key = k; data = null; nextFetch = 0; lastToast = '';
      setText(viEl, ''); setText(zhEl, '');
    }
    if (key) load(false);

    const video = findVideo();
    if (!video) return;
    const host = attach(video);
    const h = (host && host.clientHeight) || 360;
    const size = Math.max(14, Math.round(h * 0.045 * opt.scale));
    viEl.style.fontSize = `${size}px`;
    viEl.style.bottom = `${opt.bottom}%`;
    zhEl.style.fontSize = `${Math.round(size * 0.75)}px`;
    zhEl.style.bottom = `calc(${opt.bottom}% + ${viEl.offsetHeight + 4}px)`;

    if (!opt.on || !data) { setText(viEl, ''); setText(zhEl, ''); return; }
    const t = video.currentTime;
    setText(viEl, cueAt(data.vi, t));
    setText(zhEl, opt.zh ? cueAt(data.zh, t) : '');
  }

  setInterval(tick, 100);

  // ------------------------------------------------------------------ hotkeys
  // Alt+V bật/tắt · Alt+Z hiện thêm tiếng Trung · Alt+↑/↓ dời lên/xuống · Alt+=/- cỡ chữ · Alt+R tải lại

  document.addEventListener('keydown', (e) => {
    if (!e.altKey || e.ctrlKey || e.metaKey) return;
    const tag = (e.target && e.target.tagName) || '';
    if (/INPUT|TEXTAREA/.test(tag) || (e.target && e.target.isContentEditable)) return;
    let msg = '';
    switch (e.code) {
      case 'KeyV': opt.on = !opt.on; msg = `Vietsub: ${opt.on ? 'bật' : 'tắt'}`; break;
      case 'KeyZ': opt.zh = !opt.zh; msg = `Dòng tiếng Trung: ${opt.zh ? 'bật' : 'tắt'}`; break;
      case 'ArrowUp': opt.bottom = Math.min(80, opt.bottom + 2); msg = `Vị trí: ${opt.bottom}%`; break;
      case 'ArrowDown': opt.bottom = Math.max(0, opt.bottom - 2); msg = `Vị trí: ${opt.bottom}%`; break;
      case 'Equal': opt.scale = Math.min(2.5, +(opt.scale + 0.1).toFixed(1)); msg = `Cỡ chữ: ${opt.scale}x`; break;
      case 'Minus': opt.scale = Math.max(0.5, +(opt.scale - 0.1).toFixed(1)); msg = `Cỡ chữ: ${opt.scale}x`; break;
      case 'KeyR': lastToast = ''; load(true); return;
      default: return;
    }
    e.preventDefault();
    e.stopPropagation();
    save();
    toast(msg, true);
  }, true);
})();
