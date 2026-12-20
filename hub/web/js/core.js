/* Outils communs : éléments, appels au serveur, formats, navigation à la télécommande, pop-up (voir docs/popups.md), pile de pages.
   Écrit en JavaScript sobre (pas de ?. ni de ??) pour passer sur les navigateurs un peu anciens des télés. */
(function () {
  'use strict';
  var H = window.Hub = window.Hub || {};

  // --- Éléments ---------------------------------------------------------------
  function add(el, c) {
    if (c === null || c === undefined || c === false) return;
    if (Array.isArray(c)) c.forEach(function (x) { add(el, x); });
    else if (c.nodeType) el.appendChild(c);
    else el.appendChild(document.createTextNode(String(c)));
  }
  H.h = function (tag, attrs) {
    var el = document.createElement(tag);
    if (attrs) Object.keys(attrs).forEach(function (k) {
      var v = attrs[k];
      if (v === null || v === undefined || v === false) return;
      if (k === 'class') el.className = v;
      else if (k.indexOf('on') === 0) el.addEventListener(k.slice(2), v);
      else if (k === 'text') el.textContent = v;
      else if (k === 'html') el.innerHTML = v;
      else if (k === 'style') el.style.cssText = v;
      else if (k === 'value' || k === 'checked' || k === 'disabled' || k === 'hidden') el[k] = v;
      else el.setAttribute(k, v === true ? '' : v);
    });
    for (var i = 2; i < arguments.length; i++) add(el, arguments[i]);
    return el;
  };
  var h = H.h;
  H.clear = function (el) { while (el.firstChild) el.removeChild(el.firstChild); return el; };

  var ICONS = {
    play: 'M8 5v14l11-7z', pause: 'M6 5h4v14H6zM14 5h4v14h-4z',
    rew: 'M11 18V6l-8.5 6zm.5-6l8.5 6V6z', fwd: 'M4 18l8.5-6L4 6v12zm9-12v12l8.5-6L13 6z',
    next: 'M6 18l8.5-6L6 6v12zM16 6v12h2V6h-2z', prev: 'M6 6h2v12H6zm3.5 6l8.5 6V6z',
    audio: 'M3 9v6h4l5 5V4L7 9H3zm13.5 3A4.5 4.5 0 0 0 14 8v8a4.5 4.5 0 0 0 2.5-4z',
    mute: 'M16.5 12A4.5 4.5 0 0 0 14 8v2.18l2.45 2.45c.03-.2.05-.41.05-.63zm2.5 0c0 .94-.2 1.82-.54 2.64l1.51 1.51A8.8 8.8 0 0 0 21 12c0-4.28-2.99-7.86-7-8.77v2.06c2.89.86 5 3.54 5 6.71zM4.27 3L3 4.27 7.73 9H3v6h4l5 5v-6.73l4.25 4.25c-.67.52-1.42.93-2.25 1.18v2.06a8.99 8.99 0 0 0 3.69-1.81L19.73 21 21 19.73l-9-9L4.27 3zM12 4L9.91 6.09 12 8.18V4z',
    subs: 'M19 4H5a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V6a2 2 0 0 0-2-2zM6 10h5v1.5H7.5v1H11V14H6zm7 0h5v1.5h-3.5v1H18V14h-5z',
    gear: 'M19.14 12.94c.04-.3.06-.61.06-.94 0-.32-.02-.64-.07-.94l2.03-1.58a.49.49 0 0 0 .12-.61l-1.92-3.32a.488.488 0 0 0-.59-.22l-2.39.96c-.5-.38-1.03-.7-1.62-.94l-.36-2.54a.484.484 0 0 0-.48-.41h-3.84c-.24 0-.43.17-.47.41l-.36 2.54c-.59.24-1.13.57-1.62.94l-2.39-.96c-.22-.08-.47 0-.59.22L2.74 8.87c-.12.21-.08.47.12.61l2.03 1.58c-.05.3-.09.63-.09.94s.02.64.07.94l-2.03 1.58a.49.49 0 0 0-.12.61l1.92 3.32c.12.22.37.29.59.22l2.39-.96c.5.38 1.03.7 1.62.94l.36 2.54c.05.24.24.41.48.41h3.84c.24 0 .44-.17.47-.41l.36-2.54c.59-.24 1.13-.56 1.62-.94l2.39.96c.22.08.47 0 .59-.22l1.92-3.32c.12-.22.07-.47-.12-.61l-2.01-1.58zM12 15.6c-1.98 0-3.6-1.62-3.6-3.6s1.62-3.6 3.6-3.6 3.6 1.62 3.6 3.6-1.62 3.6-3.6 3.6z',
    search: 'M15.5 14h-.79l-.28-.27A6.47 6.47 0 0 0 16 9.5 6.5 6.5 0 1 0 9.5 16c1.61 0 3.09-.59 4.23-1.57l.27.28v.79l5 4.99L20.49 19l-4.99-5zm-6 0C7.01 14 5 11.99 5 9.5S7.01 5 9.5 5 14 7.01 14 9.5 11.99 14 9.5 14z',
    check: 'M9 16.2L4.8 12l-1.4 1.4L9 19 21 7l-1.4-1.4z', close: 'M19 6.4L17.6 5 12 10.6 6.4 5 5 6.4 10.6 12 5 17.6 6.4 19 12 13.4 17.6 19 19 17.6 13.4 12z',
    full: 'M7 14H5v5h5v-2H7v-3zm-2-4h2V7h3V5H5v5zm12 7h-3v2h5v-5h-2v3zM14 5v2h3v3h2V5h-5z',
    back: 'M20 11H7.8l5.6-5.6L12 4l-8 8 8 8 1.4-1.4L7.8 13H20v-2z',
    shuffle: 'M10.6 9.2L5.4 4 4 5.4l5.2 5.2 1.4-1.4zM14.5 4l2.04 2.04L4 18.6 5.4 20l12.56-12.56L20 9.5V4h-5.5zm.5 9.8l-1.4 1.4 3.36 3.36L15 20.5h5.5V15l-2.04 2.04L15 13.8z',
    quality: 'M4 6h16v2H4zm3 5h10v2H7zm3 5h4v2h-4z', chapters: 'M3 5h3v3H3zm5 .5h13v2H8zM3 10.5h3v3H3zm5 .5h13v2H8zM3 16h3v3H3zm5 .5h13v2H8z', refresh: 'M17.65 6.35A8 8 0 1 0 19.74 14h-2.08A6 6 0 1 1 12 6c1.66 0 3.14.69 4.22 1.78L13 11h7V4l-2.35 2.35z',
    note: 'M12 3v10.55A4 4 0 1 0 14 17V7h4V3z', home: 'M10 20v-6h4v6h5v-8h3L12 3 2 12h3v8z',
    queue: 'M15 6H3v2h12V6zm0 4H3v2h12v-2zM3 16h8v-2H3v2zM17 6v8.18c-.31-.11-.65-.18-1-.18-1.66 0-3 1.34-3 3s1.34 3 3 3 3-1.34 3-3V8h3V6h-5z',
    plus: 'M19 13h-6v6h-2v-6H5v-2h6V5h2v6h6v2z',
    info: 'M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20zm1 15h-2v-6h2v6zm0-8h-2V7h2v2z',
    flag: 'M14.4 6L14 4H5v17h2v-7h5.6l.4 2h7V6z',
    more: 'M6 10c-1.1 0-2 .9-2 2s.9 2 2 2 2-.9 2-2-.9-2-2-2zm12 0c-1.1 0-2 .9-2 2s.9 2 2 2 2-.9 2-2-.9-2-2-2zm-6 0c-1.1 0-2 .9-2 2s.9 2 2 2 2-.9 2-2-.9-2-2-2z',
    download: 'M5 20h14v-2H5v2zM19 9h-4V3H9v6H5l7 7 7-7z', upload: 'M5 20h14v-2H5v2zM9 16h6v-6h4l-7-7-7 7h4v6z', up: 'M7.41 15.41L12 10.83l4.59 4.58L18 14l-6-6-6 6z', down: 'M7.41 8.59L12 13.17l4.59-4.58L18 10l-6 6-6-6z',
    trash: 'M6 19c0 1.1.9 2 2 2h8c1.1 0 2-.9 2-2V7H6v12zM19 4h-3.5l-1-1h-5l-1 1H5v2h14V4z',
    edit: 'M3 17.25V21h3.75L17.81 9.94l-3.75-3.75L3 17.25zM20.71 7.04c.39-.39.39-1.02 0-1.41l-2.34-2.34a1 1 0 0 0-1.41 0l-1.83 1.83 3.75 3.75 1.83-1.83z',
    // L'avis personnel : une forme par avis, pour qu'on les distingue sans la couleur (pouce levé, trait, pouce baissé)
    like: 'M1 21h4V9H1v12zm22-11c0-1.1-.9-2-2-2h-6.31l.95-4.57.03-.32c0-.41-.17-.79-.44-1.06L14.17 1 7.59 7.59C7.22 7.95 7 8.45 7 9v10c0 1.1.9 2 2 2h9c.83 0 1.54-.5 1.84-1.22l3.02-7.05c.09-.23.14-.47.14-.73v-2z',
    soso: 'M4 10.5h16v3H4z',
    speed: 'M20.38 8.57l-1.23 1.85a8 8 0 0 1-.22 7.58H5.07A8 8 0 0 1 15.58 6.85l1.85-1.23A10 10 0 0 0 3.35 19a2 2 0 0 0 1.72 1h13.85a2 2 0 0 0 1.74-1 10 10 0 0 0-.27-10.44zm-9.79 6.84a2 2 0 0 0 2.83 0l5.66-8.49-8.49 5.66a2 2 0 0 0 0 2.83z',
    bell: 'M12 22c1.1 0 2-.9 2-2h-4c0 1.1.9 2 2 2zm6-6v-5c0-3.07-1.63-5.64-4.5-6.32V4c0-.83-.67-1.5-1.5-1.5s-1.5.67-1.5 1.5v.68C7.64 5.36 6 7.92 6 11v5l-2 2v1h16v-1l-2-2z',
    // L'entrée Administration de la barre du haut : une clé à molette, distincte de l'engrenage des paramètres.
    admin: 'M22.7 19l-9.1-9.1c.9-2.3.4-5-1.5-6.9-2-2-5-2.4-7.4-1.3L9 6 6 9 1.6 4.7C.4 7.1.9 10.1 2.9 12.1c1.9 1.9 4.6 2.4 6.9 1.5l9.1 9.1c.4.4 1 .4 1.4 0l2.3-2.3c.5-.4.5-1.1.1-1.4z',
    dislike: 'M15 3H6c-.83 0-1.54.5-1.84 1.22l-3.02 7.05c-.09.23-.14.47-.14.73v2c0 1.1.9 2 2 2h6.31l-.95 4.57-.03.32c0 .41.17.79.44 1.06L9.83 23l6.59-6.59c.36-.36.58-.86.58-1.41V5c0-1.1-.9-2-2-2zm4 0v12h4V3h-4z'
  };
  H.icon = function (name, cls) {
    return h('span', { class: 'ic' + (cls ? ' ' + cls : ''), 'aria-hidden': 'true', html: '<svg viewBox="0 0 24 24"><path d="' + (ICONS[name] || '') + '"/></svg>' });
  };
  // L'avis personnel d'un film ou d'une série (`rating` de l'API) : sa valeur, son icône et son libellé. L'ordre est celui des boutons de la fiche et du menu.
  H.ratings = [
    { value: 'up', icon: 'like', label: H.t('J’aime') },
    { value: 'mid', icon: 'soso', label: H.t('Bof') },
    { value: 'down', icon: 'dislike', label: H.t('Je n’aime pas') }
  ];
  H.ratingOf = function (value) { return H.ratings.filter(function (r) { return r.value === value; })[0] || null; };
  H.button = function (label, icon, attrs) {
    attrs = attrs || {};
    attrs.class = 'btn f' + (attrs.class ? ' ' + attrs.class : '');
    return h('button', attrs, icon ? H.icon(icon) : null, label ? h('span', { class: 'lbl' }, label) : null);
  };

  // --- Vitesse de lecture (lecteur vidéo, barre de musique) ------------------------------------
  // Le temps d'une lecture seulement : rien n'est retenu, chaque ouverture repart à 1×. `playbackRate` ne recharge pas le média ; `defaultPlaybackRate` la garde quand la source change (piste suivante, flux relancé après un saut).
  // La hauteur du son est gardée (`preservesPitch`, vrai par défaut : on n'y touche pas).
  var SPEEDS = [0.75, 1, 1.25, 1.5, 2], speedsOk = null;
  H.speedLabel = function (rate) { return String(rate).replace('.', H.lang === 'fr' ? ',' : '.') + '×'; };
  // Les vitesses que ce navigateur accepte : une affectation qui lève une exception, ou qui ne prend pas, l'écarte du menu.
  H.speeds = function () {
    if (speedsOk) return speedsOk;
    var probe = document.createElement('audio');
    speedsOk = SPEEDS.filter(function (r) {
      try { probe.playbackRate = r; return probe.playbackRate === r; } catch (e) { return r === 1; }
    });
    return speedsOk;
  };
  // Applique `rate` à l'élément ; refusée, la vitesse précédente reste. Rend la vitesse en vigueur, et la montre sur le bouton `btn` :
  // cerné (.on) hors 1×, libellé `idle` à 1× s'il est donné (« Vitesse » dans le lecteur), sinon la vitesse elle-même.
  H.setSpeed = function (media, rate, btn, idle) {
    var before = media.playbackRate || 1, speed = before;
    try { media.defaultPlaybackRate = rate; media.playbackRate = rate; speed = media.playbackRate; } catch (e) {
      try { media.defaultPlaybackRate = before; media.playbackRate = before; } catch (x) { /* tant pis */ }
      H.toast(H.t('Vitesse non prise en charge par ce navigateur.'));
    }
    if (btn) {
      btn.querySelector('.lbl').textContent = speed === 1 && idle ? idle : H.speedLabel(speed);
      btn.classList.toggle('on', speed !== 1);
      btn.setAttribute('aria-label', H.t('Vitesse de lecture : {rate}', { rate: H.speedLabel(speed) }));
    }
    return speed;
  };
  // Le menu « Vitesse » (un choice) : la vitesse en cours cochée et focalisée, 1× marquée « normale ». `open` remplace H.menu (le lecteur vidéo n'empile pas ses menus).
  H.speedMenu = function (current, onPick, open) {
    var options = H.speeds().map(function (r) { return { label: H.speedLabel(r), detail: r === 1 ? H.t('normale') : '', value: r }; });
    (open || H.menu)(H.t('Vitesse'), options, current, onPick);
  };

  // --- Volume : un bouton muet et un curseur, partagés par la barre de musique et le lecteur vidéo -------------------
  // Le navigateur qui ne laisse pas régler le volume (iPhone, iPad : `volume` reste à 1) se reconnaît à l'essai, pas à son nom.
  var volumeOk = null;
  H.volumeAdjustable = function () {
    if (volumeOk === null) {
      try { var probe = document.createElement('audio'); probe.volume = 0.5; volumeOk = probe.volume === 0.5; } catch (e) { volumeOk = false; }
    }
    return volumeOk;
  };
  // Rend { el, mute, slider, toggle } pour `media`, réglé d'après la préférence `key` ({ v, m }) et qui l'enregistre à chaque changement.
  // Le curseur est caché quand le volume ne se règle pas : le bouton muet, lui, marche partout. Gauche et droite règlent le curseur (le navigateur), haut et bas naviguent (H.focus).
  H.volume = function (media, key) {
    function toggle() { media.muted = !media.muted; if (!media.muted && !media.volume) media.volume = 0.5; }
    var mute = H.button('', 'audio', { 'aria-label': H.t('Couper le son'), onclick: toggle });
    var slider = h('input', { type: 'range', class: 'vol f', min: '0', max: '1', step: '0.05', 'aria-label': H.t('Volume'), hidden: !H.volumeAdjustable(), oninput: function () {
      media.volume = Number(slider.value);
      media.muted = media.volume === 0;
    } });
    function paint() {
      var silent = media.muted || media.volume === 0;
      var icon = mute.querySelector('.ic');
      if (icon) mute.replaceChild(H.icon(silent ? 'mute' : 'audio'), icon);
      mute.setAttribute('aria-label', silent ? H.t('Remettre le son') : H.t('Couper le son'));
      slider.value = silent ? 0 : media.volume;
      H.pref(key, { v: media.volume, m: media.muted });
    }
    var saved = H.pref(key);
    if (saved && typeof saved.v === 'number') { media.volume = Math.min(1, Math.max(0, saved.v)); media.muted = !!saved.m; }
    media.addEventListener('volumechange', paint);
    paint();
    return { el: h('div', { class: 'vl' }, mute, slider), mute: mute, slider: slider, toggle: toggle };
  };

  // --- Serveur ----------------------------------------------------------------
  H.api = function (path, body, opts) {
    var init = { credentials: 'same-origin', headers: {} };
    if (opts && opts.raw) {              // un fichier envoyé tel quel (Blob), pas du JSON
      init.method = 'POST';
      init.headers['Content-Type'] = body.type || 'application/octet-stream';
      init.body = body;
    } else if (body !== undefined && body !== null) {
      init.method = 'POST';
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(body);
    }
    if (opts && opts.keepalive) init.keepalive = true;
    if (opts && opts.method) init.method = opts.method;          // DELETE : supprimer un envoi de la boîte de réception
    return fetch(path, init).then(function (r) {
      if (r.status === 401) { location.href = '/login'; throw new Error('connexion requise'); }
      return r.text().then(function (t) {
        var data = parsed(t);
        if (!r.ok) throw failure(r, data);
        if (opts && opts.status) opts.status(r.status);          // le code d'une réponse réussie, pour qui distingue 200 de 201 (POST /api/requests)
        return data;
      });
    });
  };

  function parsed(text) {          // le JSON d'une réponse ; null pour un corps vide ou illisible
    try { return text ? JSON.parse(text) : null; } catch (e) { return null; }
  }

  // L'erreur d'une réponse refusée : le message du serveur (traduit), sinon « Erreur 500 ». `data` : le reste de la réponse, `item` d'un film déjà dans la médiathèque (409 de POST /api/requests).
  function failure(r, data) {
    var err = new Error(data && data.error ? H.tr(data.error) : H.t('Erreur {status}', { status: r.status }));
    err.status = r.status;
    err.data = data;
    return err;
  }

  // Le nom de fichier d'un en-tête Content-Disposition (`filename*=UTF-8''…` d'abord, comme l'écrit le serveur) ; '' sans nom.
  function attachmentName(header) {
    var m = /filename\*=UTF-8''([^;]+)/i.exec(header || '');
    if (m) { try { return decodeURIComponent(m[1]); } catch (e) { /* nom mal codé : on essaie la forme simple */ } }
    m = /filename="?([^";]+)"?/i.exec(header || '');
    return m ? m[1] : '';
  }

  // Donne `blob` au navigateur comme un fichier téléchargé sous le nom `name` (un lien `download`), sans repasser par le serveur.
  H.saveBlob = function (blob, name) {
    var url = URL.createObjectURL(blob), a = document.createElement('a');
    a.href = url; a.download = name; a.style.display = 'none';
    document.body.appendChild(a);
    a.click();
    setTimeout(function () { URL.revokeObjectURL(url); a.parentNode.removeChild(a); }, 1000);          // le navigateur a pris le fichier : on libère la mémoire
    return name;
  };

  // Télécharge `path` (une pièce jointe du serveur) sans quitter la page : le fichier arrive sous le nom que donne le serveur. Rend une promesse de ce nom ;
  // une réponse refusée est rejetée comme par H.api (message du serveur), au lieu qu'un simple lien remplace la page par le JSON de l'erreur.
  H.download = function (path) {
    return fetch(path, { credentials: 'same-origin' }).then(function (r) {
      if (r.status === 401) { location.href = '/login'; throw new Error('connexion requise'); }
      if (!r.ok) return r.text().then(function (t) { throw failure(r, parsed(t)); });
      var name = attachmentName(r.headers.get('Content-Disposition')) || 'media_hub';
      return r.blob().then(function (blob) { return H.saveBlob(blob, name); });
    });
  };

  // Qui est connecté : rempli à partir de /api/state (démarrage, Paramètres, Administration). Serveur ouvert (`auth` faux) : un seul profil, administrateur.
  // Masquer une action n'est qu'un confort : le serveur refuse (403) ce que le rôle ne permet pas.
  // `canRequest` : le compte peut demander un film (`can_request`) ; `requestSearch` : il peut aussi chercher dans TMDB un titre à demander (`request_search` : le droit, et une clé TMDB sur le serveur) ;
  // `discord` : le bot Discord est configuré sur le serveur et le compte a le droit de s'en servir (bouton « ▶ Discord ») ; `pending` : les demandes en attente, `suggestions` : les suggestions pas encore traitées ; /api/state ne les donne qu'à l'administrateur (0 sinon).
  H.session = { auth: false, user: null, settings: {}, canRequest: false, requestSearch: false, pending: 0, suggestions: 0, discord: false };
  H.setSession = function (state) {
    H.session = { auth: !!(state && state.auth), user: (state && state.user) || null, settings: (state && state.settings) || {},
      canRequest: !!(state && state.can_request), requestSearch: !!(state && state.request_search), pending: state && typeof state.requests_pending === 'number' ? state.requests_pending : 0,
      suggestions: state && typeof state.suggestions_new === 'number' ? state.suggestions_new : 0, discord: !!(state && state.discord) };
  };
  // Les réglages du compte (gardés sur le serveur : ils le suivent d'un appareil à l'autre) ; `name` : « music_view »...
  H.setting = function (name) { return (H.session.settings || {})[name]; };
  H.saveSetting = function (name, value) {
    var change = {};
    change[name] = value;
    return H.api('/api/me/settings', change).then(function (res) { H.session.settings = res.settings; return res.settings; });
  };
  // « Masquer les épisodes non vus » : vrai quand la partie `part` (`image`, `title` ou `summary`) de l'épisode `e` (un fichier de l'API) est à cacher, c'est-à-dire que le réglage du compte
  // la cache et qu'il n'a pas commencé l'épisode (pas de `progress`). Un épisode en cours ou vu reste net. La seule décision : chaque vue la demande en se dessinant, et elle se redessine
  // au retour (une fiche, l'accueil), ce qui suit le réglage et la progression sans recharger.
  var SPOILER_PARTS = { image: ['image'], image_summary: ['image', 'summary'], all: ['image', 'title', 'summary'] };        // chaque valeur de `hide_spoilers` et ce qu'elle cache ; `show` : rien
  H.spoiler = function (e, part) { return (SPOILER_PARTS[H.setting('hide_spoilers')] || []).indexOf(part) >= 0 && !(e && e.progress); };
  // Les langues qu'un compte peut préférer pour le son et les sous-titres (celles que le serveur connaît : subs.LANG_NAMES), chacune nommée dans sa langue : un nom propre, il ne se traduit pas.
  H.spoken = [['fr', 'Français'], ['en', 'English'], ['es', 'Español'], ['de', 'Deutsch'], ['it', 'Italiano'], ['ja', '日本語'], ['pt', 'Português'], ['nl', 'Nederlands'], ['sv', 'Svenska'],
    ['da', 'Dansk'], ['no', 'Norsk'], ['fi', 'Suomi'], ['pl', 'Polski'], ['ru', 'Русский'], ['ko', '한국어'], ['zh', '中文'], ['ar', 'العربية'], ['he', 'עברית'], ['tr', 'Türkçe']];
  var THREE_LETTERS = { fre: 'fr', fra: 'fr', eng: 'en', spa: 'es', ger: 'de', deu: 'de', ita: 'it', jpn: 'ja', por: 'pt', dut: 'nl', nld: 'nl', swe: 'sv', dan: 'da', nor: 'no', fin: 'fi',
    pol: 'pl', rus: 'ru', kor: 'ko', chi: 'zh', zho: 'zh', ara: 'ar', heb: 'he', tur: 'tr' };
  // Le code à deux lettres d'une de ces langues (« fre », « FR » -> « fr ») ; vide pour une autre.
  H.langCode = function (code) {
    var c = String(code || '').toLowerCase();
    c = THREE_LETTERS[c] || c;
    return H.spoken.some(function (l) { return l[0] === c; }) ? c : '';
  };
  // Le choix de sous-titres que ce navigateur retenait avant que le compte ne le garde (`subLang` : « off », « any » ou la langue d'une piste) passe une fois dans le compte,
  // si celui-ci n'a encore rien choisi ; puis il est oublié, que le serveur l'ait pris ou non. À appeler au démarrage, une fois la session connue.
  H.adoptSubLang = function () {
    var old = H.pref('subLang'), s = H.session.settings || {}, change = null;
    if (old === null) return;
    var untouched = !(s.sub_langs && s.sub_langs.length) && (s.sub_mode || 'forced') === 'forced';
    if (untouched && old === 'off') change = { sub_mode: 'never' };
    else if (untouched && H.langCode(old)) change = { sub_langs: [H.langCode(old)], sub_mode: 'always' };         // une langue choisie : le lecteur prenait ses sous-titres complets
    function forget() { try { localStorage.removeItem('hub.subLang'); } catch (e) { /* stockage fermé : rien à oublier */ } }
    if (!change) { forget(); return; }
    H.api('/api/me/settings', change).then(function (res) { H.session.settings = res.settings; forget(); }, forget);
  };
  // Ce navigateur peut servir à plusieurs comptes : ce qui est propre à un compte (la file audio) ne doit pas passer de l'un à l'autre.
  // On retient l'id du dernier compte vu ; s'il change, on purge. Serveur ouvert : pas de compte, rien à purger. À appeler au démarrage, avant de relire la file.
  H.syncAccount = function () {
    var me = H.session.auth && H.session.user;
    if (!me) return;
    if (H.pref('account') !== me.id) H.pref('queue', null);
    H.pref('account', me.id);
  };
  H.forgetAccount = function () { H.pref('queue', null); H.pref('account', null); };     // déconnexion, compte supprimé
  H.isAdmin = function () { return !H.session.auth || !H.session.user || H.session.user.role === 'admin'; };

  H.pref = function (key, value) {
    try {
      if (value === undefined) { var v = localStorage.getItem('hub.' + key); return v === null ? null : JSON.parse(v); }
      localStorage.setItem('hub.' + key, JSON.stringify(value));
    } catch (e) { return null; }
    return value;
  };

  // --- Appareil : pc, phone, tablet ou tv ----------------------------------------------
  // Le navigateur ne dit pas « je suis une télé » : on le devine à son identifiant (Tizen, webOS, Fire TV…), puis au toucher. Approximatif, donc modifiable dans Paramètres.
  H.devices = [['auto', H.t('Automatique')], ['pc', H.t('Ordinateur')], ['phone', H.t('Smartphone')], ['tablet', 'Tablette'], ['tv', H.t('Télévision')]];
  H.detectDevice = function () {
    var ua = navigator.userAgent || '', touch = (navigator.maxTouchPoints || 0) > 1;
    var tizenPhone = /Tizen/i.test(ua) && /Mobile/i.test(ua) && !/TV/i.test(ua);                        // Tizen est aussi celui de quelques téléphones Samsung ; un Fire TV, lui, s'annonce « Mobile »
    if (/SMART-?TV|HbbTV|Tizen|Web0S|webOS|NetCast|VIDAA|CrKey|AppleTV|Roku|Viera|PhilipsTV|BRAVIA|AFT[A-Z0-9]+\b|Android.*\b(TV|SHIELD)\b/i.test(ua) && !tizenPhone) return 'tv';
    if (/iPad|Tablet/i.test(ua) || (/Macintosh/.test(ua) && touch)) return 'tablet';             // un iPad se présente comme un Mac : seul le toucher le trahit
    if (/Android/i.test(ua)) return /Mobile/i.test(ua) ? 'phone' : 'tablet';
    if (/Mobi|iPhone|iPod/i.test(ua)) return 'phone';
    return 'pc';
  };
  H.applyDevice = function () {
    var chosen = H.pref('device');
    H.device = H.devices.some(function (d) { return d[0] === chosen && chosen !== 'auto'; }) ? chosen : H.detectDevice();
    document.documentElement.setAttribute('data-device', H.device);
    return H.device;
  };
  H.applyDevice();

  // --- Taille du texte : celle de l'appareil (par défaut) ou un cran plus petit, au choix, sur n'importe quel appareil ---
  H.textSizes = [['normal', H.t('Normale'), H.t('La taille prévue pour l’appareil')], ['small', H.t('Petite'), H.t('Un peu plus petite, sur tous les appareils')]];
  H.applyTextSize = function () {
    var chosen = H.pref('textSize');
    H.textSize = H.textSizes.some(function (s) { return s[0] === chosen; }) ? chosen : 'normal';
    if (H.textSize === 'normal') document.documentElement.removeAttribute('data-text'); else document.documentElement.setAttribute('data-text', H.textSize);
    return H.textSize;
  };
  H.applyTextSize();

  // --- Formats ----------------------------------------------------------------
  function pad(n) { return n < 10 ? '0' + n : '' + n; }
  H.time = function (s) {
    s = Math.max(0, Math.floor(s || 0));
    var hh = Math.floor(s / 3600), mm = Math.floor((s % 3600) / 60), ss = s % 60;
    return hh ? hh + ':' + pad(mm) + ':' + pad(ss) : mm + ':' + pad(ss);
  };
  H.dur = function (s) {
    s = Math.round((s || 0) / 60);
    if (!s) return '';
    return s >= 60 ? Math.floor(s / 60) + ' h ' + pad(s % 60) : s + ' min';
  };
  H.hue = function (text) {
    var x = 0;
    for (var i = 0; i < text.length; i++) x = (x * 31 + text.charCodeAt(i)) % 360;
    return x;
  };
  // --- Plein écran : la scène -------------------------------------------------------------
  // En plein écran, le navigateur n'affiche que l'élément mis en plein écran (le lecteur) : une fenêtre ou un message posé dans `body` existe mais reste invisible, derrière le film.
  // Fenêtres et messages se posent donc sur la scène (l'élément en plein écran, sinon `body`), et la suivent quand on entre en plein écran ou qu'on en sort.
  function stage() { return document.fullscreenElement || document.webkitFullscreenElement || document.body; }
  var toastBox = null;          // gardé ici : le message peut être resté dans un lecteur qu'on a quitté depuis
  function toastEl() { return toastBox || (toastBox = document.getElementById('toast')); }
  function onStage(node) { var host = stage(); if (node && node.parentNode !== host) host.appendChild(node); }
  function restage() {
    var a = document.activeElement;
    onStage(toastEl());
    overlays.forEach(onStage);
    if (a && a !== document.activeElement && document.body.contains(a)) H.focus.set(a, true);       // déplacer un nœud lui ôte le focus : la télécommande le retrouve
  }
  document.addEventListener('fullscreenchange', restage);
  document.addEventListener('webkitfullscreenchange', restage);

  H.toast = function (message, ms) {
    var box = toastEl();
    onStage(box);
    box.textContent = message;
    box.classList.add('on');
    clearTimeout(H.toast.timer);
    H.toast.timer = setTimeout(function () { box.classList.remove('on'); }, ms || 3200);
  };

  // --- Fenêtres : pile, voile, bouton Retour -----------------------------------------
  // Chaque fenêtre ouverte ajoute une entrée à l'historique : le bouton Retour de la télécommande la ferme sans quitter la page.
  var overlays = [], skipPops = 0, afterPop = null;
  H.overlay = {
    // `onCancel` : appelé une fois la fenêtre refermée sans qu'une action l'ait fait (Annuler, voile, Retour, Échap).
    open: function (el, onClose, onCancel) {
      var back = h('div', { class: 'veil', onclick: function (e) { if (e.target === back) H.overlay.close(); } }, el);
      back.hubClose = onClose;
      back.hubCancel = onCancel;
      back.opener = document.activeElement;
      stage().appendChild(back);
      overlays.push(back);
      try { history.pushState({ ov: overlays.length }, ''); } catch (e) { /* tant pis : Échap fermera */ }
      H.focus.first(back);
      return back;
    },
    close: function (then) {
      var top = overlays.pop();
      if (!top) { if (then) then(); return; }
      cleanup(top);
      then = then || top.hubCancel;
      if (history.state && history.state.ov) { skipPops++; afterPop = then || null; history.back(); } else if (then) then();
    },
    closeAll: function () { while (overlays.length) cleanup(overlays.pop()); },
    isOpen: function () { return overlays.length > 0; },
    top: function () { return overlays[overlays.length - 1] || null; },
    bottom: function () { return overlays[0] || null; }          // la première ouverte : son `opener` est dans la page
  };
  function cleanup(back) {
    if (back.parentNode) back.parentNode.removeChild(back);
    if (back.hubClose) back.hubClose();
    if (back.opener && document.body.contains(back.opener)) H.focus.set(back.opener, true);
  }
  window.addEventListener('popstate', function () {
    if (skipPops > 0) {
      skipPops--;
      var then = afterPop; afterPop = null;
      if (then) then();
      return;
    }
    if (overlays.length) { var gone = overlays.pop(); cleanup(gone); if (gone.hubCancel) gone.hubCancel(); }
  });

  // --- Pop-up : un gabarit (`.menu`), quatre déclinaisons, pas une de plus (voir docs/popups.md) ---------------
  //   choice  : choisir dans une liste, un clic ferme                      → H.menu
  //   confirm : une question, un bouton d'action (rouge si on détruit), Annuler   → H.confirm
  //   form    : un ou plusieurs champs, ou un petit réglage, avec Valider / Annuler → H.form, H.prompt (un seul champ)
  //   wide    : contenu libre (liste à gérer, recherche, image à recadrer) avec un pied de boutons → H.box('wide …') puis H.overlay.open
  // Un nouveau pop-up part d'une de ces quatre ; il ne construit jamais son `div role="dialog"` lui-même (un test le vérifie).
  // `kind` : la déclinaison, suivie au besoin d'un modificateur (« wide queue ») ; les enfants suivants sont ajoutés tels quels.
  H.box = function (kind, title) {
    var box = h('div', { class: 'menu ' + kind, role: 'dialog', 'aria-label': title }, h('h3', null, title));
    for (var i = 2; i < arguments.length; i++) add(box, arguments[i]);
    box.addEventListener('focusin', function (e) { try { e.target.scrollIntoView({ block: 'nearest' }); } catch (x) { /* tant pis */ } });   // petit écran ou télé : la fenêtre défile jusqu'à l'élément atteint
    return box;
  };

  // choice : un menu de choix : [{label, detail, value, disabled, level}] ; `current` est la valeur cochée ; `level` : le retrait d'une liste hiérarchique (borné : le titre garde sa place sur un téléphone).
  H.menu = function (title, options, current, onPick) {
    var list = h('div', { class: 'menu-list' });
    var box = H.box('choice', title, list);
    options.forEach(function (o) {
      var on = o.value === current;
      var b = h('button', { class: 'opt f' + (on ? ' on' : ''), disabled: !!o.disabled, 'data-autofocus': on ? '1' : null, 'data-level': o.level ? Math.min(o.level, 3) : null,
        onclick: function () { H.overlay.close(function () { onPick(o.value); }); } },
        h('span', { class: 'mark' }, on ? H.icon('check') : null), h('span', { class: 'lbl' }, o.label), o.detail ? h('span', { class: 'det' }, o.detail) : null);
      list.appendChild(b);
    });
    if (!options.length) list.appendChild(h('p', { class: 'muted' }, H.t('Rien à choisir.')));
    H.overlay.open(box);
  };

  // form : une fenêtre à champs, ou à contenu propre : o = {title, lead: [phrases], fields: [{key, label, type: 'text' | 'password' | 'textarea', auto, maxlength, value}], extra: [éléments sous les champs],
  // ok: libellé du bouton, danger, kind (« form » par défaut s'il y a des champs), cls (modificateur), submit(valeurs) → texte (refus affiché dans la fenêtre) ou promesse,
  // alt: {label, submit(valeurs)} (facultatif) : une seconde action, entre la première et Annuler (« Rétablir »), qui passe par le même chemin que `submit` (un seul envoi à la fois, erreur dans la fenêtre),
  // done(résultat) une fois la fenêtre fermée, cancel() une fois fermée sans avoir agi}. Une erreur du serveur reste affichée dans la fenêtre, qui reste ouverte. Entrée passe au champ suivant, puis valide.
  // `restore: function (valeurs)` sur un champ ajoute sous lui, à droite, un petit bouton « Rétablir » (même chemin que `submit`, et `valeurs` est ce qui est saisi : la valeur rendue part dans le même envoi que ce que l'appelant y ajoute, ce qu'on a tapé ailleurs n'est pas perdu) ; un élément de `extra` peut être une fonction qui reçoit `restoreButton(clé, action)` et rend le nœud (un réglage en puces qui se rétablit aussi).
  // `value` préremplit le premier champ, qui s'ouvre alors sélectionné (comme H.prompt). Un `textarea` (un texte long) garde ses retours à la ligne, qui s'écrivent avec Maj+Entrée : Entrée seule passe au champ suivant ou valide, comme ailleurs.
  // `rows` (un `textarea`, 5 par défaut) : sa hauteur en lignes ; le `min-height` commun des `textarea` de fenêtre (style.css) l'emporte sur lui : une fenêtre qui veut moins de 5 lignes pose un `cls` et abaisse ce minimum pour lui.
  // Un texte d'une ligne comme la fenêtre le rend : espaces de toute sorte (insécables compris) ramenés à un seul, rien aux bords. Qui compare à ce qu'une fenêtre a rendu normalise de même.
  H.tidy = function (text) { return text.replace(/\s+/g, ' ').trim(); };
  H.form = function (o) {
    var fields = o.fields || [], inputs = {}, list = [], busy = false, ok, err = h('p', { class: 'formerr', role: 'alert' });
    var box = H.box((o.kind || (fields.length ? 'form' : 'confirm')) + (fields.length > 1 || o.alt ? ' stacked' : '') + (o.cls ? ' ' + o.cls : ''), o.title);
    (o.lead || []).forEach(function (t) { box.appendChild(h('p', { class: 'lead' }, t)); });
    function show(text) { err.textContent = text || ''; }
    function send(act) {
      if (busy) return;
      var values = {};
      fields.forEach(function (f) { var v = inputs[f.key].value; values[f.key] = f.type === 'password' ? v : f.type === 'textarea' ? v.trim() : H.tidy(v); });
      act = act || o.submit;
      var r = act ? act(values) : Promise.resolve();
      if (typeof r === 'string') { show(r); return; }
      busy = true; show('');
      r.then(function (res) { H.overlay.close(function () { if (o.done) o.done(res); }); },
        function (e) { busy = false; show(e.message); });
    }
    function restoreButton(key, act) { return H.button(H.t('Rétablir'), null, { class: 'restore', type: 'button', 'data-key': 'restore-' + key, onclick: function () { send(act); } }); }
    fields.forEach(function (f, i) {
      var long = f.type === 'textarea';
      var input = h(long ? 'textarea' : 'input', { class: 'f field big', type: long ? null : f.type === 'password' ? 'password' : 'text', rows: long ? String(f.rows || 5) : null, maxlength: String(f.maxlength || (f.type === 'password' ? 200 : 40)), autocomplete: f.auto || 'off',
        'data-autofocus': i === 0 ? '1' : null,
        onkeydown: function (e) {
          if (e.key !== 'Enter' || (long && e.shiftKey)) return;
          e.preventDefault();
          if (list[i + 1]) list[i + 1].focus(); else send();
        } });
      input.value = f.value || '';
      inputs[f.key] = input; list.push(input);
      var label = h('label', { class: 'flab' }, f.label, input);
      box.appendChild(f.restore ? h('div', { class: 'fld' }, label, restoreButton(f.key, f.restore)) : label);
    });
    (o.extra || []).forEach(function (x) { box.appendChild(typeof x === 'function' ? x(restoreButton) : x); });
    box.appendChild(err);
    ok = H.button(o.ok || H.t('Valider'), o.danger ? 'trash' : 'check', { class: o.danger ? 'danger' : 'primary', onclick: function () { send(); } });
    box.appendChild(h('div', { class: 'btns' }, ok, o.alt ? H.button(o.alt.label, null, { 'data-key': 'form-alt', onclick: function () { send(o.alt.submit); } }) : null, H.button(H.t('Annuler'), null, { 'data-autofocus': fields.length ? null : '1', onclick: function () { H.overlay.close(); } })));   // sans champ, le focus part sur Annuler : Entrée ne détruit rien
    H.overlay.open(box, null, o.cancel);
    if (fields.length) setTimeout(function () { try { list[0].focus(); if (fields[0].value) list[0].select(); } catch (e) { /* tant pis */ } }, 30);
  };

  // confirm : « Supprimer ceci ? ». o = {title, lead, ok, danger, extra, submit, done} comme H.form, sans champ ; `done` est appelé une fois la fenêtre fermée.
  H.confirm = function (o) { o.fields = []; delete o.kind; H.form(o); };

  // Une question à une ligne de texte (nom d'une playlist) : `onOk(texte)` est appelé si le texte n'est pas vide.
  // `opts` (facultatif) : {maxlength} (80 par défaut : une adresse web en demande davantage), {placeholder}.
  H.prompt = function (title, initial, okLabel, onOk, opts) {
    opts = opts || {};
    var input = h('input', { class: 'f field big', type: 'text', value: initial || '', maxlength: String(opts.maxlength || 80), placeholder: opts.placeholder || null, 'aria-label': title, 'data-autofocus': '1', autocomplete: 'off' });
    function submit() {
      var text = H.tidy(input.value);
      if (!text) { input.focus(); return; }
      H.overlay.close(function () { onOk(text); });
    }
    input.addEventListener('keydown', function (e) { if (e.key === 'Enter') { e.preventDefault(); submit(); } });
    var box = H.box('form prompt', title, input,
      h('div', { class: 'btns' }, H.button(okLabel || H.t('Valider'), 'check', { class: 'primary', onclick: submit }), H.button(H.t('Annuler'), null, { onclick: function () { H.overlay.close(); } })));
    H.overlay.open(box);
    setTimeout(function () { try { input.focus(); input.select(); } catch (e) { /* tant pis */ } }, 30);
  };

  // --- Focus à la télécommande ----------------------------------------------------
  var TOL = 6;
  function visible(el) {
    if (el.disabled || el.hasAttribute('hidden')) return false;
    var r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && el.getClientRects().length > 0;
  }
  function interval(a1, a2, b1, b2) { return Math.max(0, Math.max(a1, b1) - Math.min(a2, b2)); }
  function candidates() {
    var scope = H.overlay.top() || document;
    return Array.prototype.filter.call(scope.querySelectorAll('.f'), visible);
  }
  function score(c, r, dir) {
    var gap, cross, off, penalty = 0;
    if (dir === 'right' || dir === 'left') {
      if (dir === 'right' ? r.cx <= c.cx : r.cx >= c.cx) return null;
      gap = dir === 'right' ? r.left - c.right : c.left - r.right;
      if (gap < -TOL) { penalty = 400; gap = 0; }
      cross = interval(c.top, c.bottom, r.top, r.bottom); off = Math.abs(r.cy - c.cy);
    } else {
      if (dir === 'down' ? r.cy <= c.cy : r.cy >= c.cy) return null;
      gap = dir === 'down' ? r.top - c.bottom : c.top - r.bottom;
      if (gap < -TOL) { penalty = 400; gap = 0; }
      cross = interval(c.left, c.right, r.left, r.right); off = Math.abs(r.cx - c.cx);
    }
    return Math.max(0, gap) + penalty + cross * 3 + off * 0.6;
  }
  function box(el) {
    var r = el.getBoundingClientRect();
    return { left: r.left, right: r.right, top: r.top, bottom: r.bottom, cx: (r.left + r.right) / 2, cy: (r.top + r.bottom) / 2 };
  }
  function reveal(el) {
    var nav = document.getElementById('nav');
    var navH = nav && nav.offsetHeight && !document.body.classList.contains('full') ? nav.offsetHeight : 0;
    var bar = document.getElementById('abar');
    var barH = bar && !bar.hidden && !document.body.classList.contains('full') ? bar.offsetHeight : 0;
    var row = el.closest ? el.closest('.row') : null;
    if (row) {
      var rr = row.getBoundingClientRect(), er = el.getBoundingClientRect();
      if (er.left < rr.left + 8 || er.right > rr.right - 8) row.scrollLeft += (er.left + er.right) / 2 - (rr.left + rr.right) / 2;
    }
    if (el.closest && el.closest('.veil, .full')) return;
    var r = el.getBoundingClientRect();
    if (r.top < navH + 24 || r.bottom > window.innerHeight - barH - 24) {
      var target = window.scrollY + (r.top + r.bottom) / 2 - (navH + (window.innerHeight - barH - navH) / 2);
      window.scrollTo(0, Math.max(0, target));
    }
  }
  // Dans une ligne, le lien secondaire (`data-aside`) et le premier bouton sont voisins pour les flèches gauche et droite : sur un grand écran, ils sont trop loin l'un de l'autre pour que la distance les rapproche.
  function besideAside(cur, dir) {
    var line = (dir === 'left' || dir === 'right') && cur.closest ? cur.closest('.line') : null;
    var aside = line && line.querySelector('.f[data-aside]');
    if (!aside) return null;
    var first = line.querySelector('.f:not([data-aside])');
    if (cur === aside) return dir === 'right' ? first : null;
    return cur === first && dir === 'left' ? aside : null;
  }
  // Haut et bas vont de bouton en bouton : le lien secondaire d'une ligne qui a un bouton ne s'atteint que de côté (voir besideAside), même quand il est le plus proche, sur un écran étroit. Seul dans sa ligne, il reste une étape.
  function skippedUpDown(el, dir, all) {
    if ((dir !== 'up' && dir !== 'down') || !el.hasAttribute('data-aside')) return false;
    var line = el.closest('.line');
    return !!line && all.some(function (x) { return x !== el && line.contains(x); });
  }
  H.focus = {
    set: function (el, noScroll) {
      if (!el || !H.focus.shown(el)) return false;          // un élément d'une page quittée (masquée) ou retirée : ni focus, ni défilement pour le « montrer » (ses mesures sont des zéros : `reveal` remonterait la page affichée)
      try { el.focus({ preventScroll: true }); } catch (e) { el.focus(); }
      if (!noScroll) reveal(el);
      return true;
    },
    first: function (root) {
      var scoped = root && root !== document;
      root = root || H.overlay.top() || document;
      var pick = function (scope) {
        var el = scope.querySelector('[data-autofocus]:not([hidden])');
        if (el && visible(el)) return el;
        return Array.prototype.filter.call(scope.querySelectorAll('.f:not([data-aside])'), function (x) { return x.tagName !== 'INPUT' && visible(x); })[0] || null;   // un champ de saisie ouvrirait le clavier à l'écran de la télé ; `data-aside` : un lien secondaire, atteint aux flèches seulement
      };
      var el = null;
      if (!scoped && !H.overlay.top()) {            // sans fenêtre ouverte : le contenu de la page, pas la barre du haut
        var views = document.querySelectorAll('#views > .view');
        for (var i = views.length - 1; i >= 0; i--) if (views[i].style.display !== 'none') { el = pick(views[i]); return el ? H.focus.set(el, true) : false; }
      }
      return H.focus.set(pick(root), true);
    },
    // Une page qui se redessine à l'arrivée d'une réponse peut avoir été quittée entre-temps : `first()` sans racine prendrait alors le focus de la page courante (la barre de la liseuse, dont les flèches ne tournent plus les pages).
    // `shown(el)` : `el` est dans le document et aucun de ses parents n'est masqué (une page en réserve est `display: none`) ; une page revenue par Retour est de nouveau affichée, elle passe.
    shown: function (el) {
      for (var n = el; n && n !== document.body; n = n.parentNode) if (n.style && n.style.display === 'none') return false;
      return !!el && document.body.contains(el);
    },
    firstIfShown: function (el) { return H.focus.shown(el) && H.focus.first(); },
    key: function (root, key, noScroll) {
      var el = null;
      Array.prototype.forEach.call((root || document).querySelectorAll('[data-key]'), function (x) { if (!el && x.getAttribute('data-key') === key) el = x; });
      return el ? H.focus.set(el, noScroll) : false;
    },
    move: function (dir) {
      var cur = document.activeElement;
      var all = candidates();
      if (!cur || cur === document.body || all.indexOf(cur) < 0) {
        if (H.overlay.top() && H.overlay.top().contains(cur)) return false;
        return H.focus.first();
      }
      var mate = besideAside(cur, dir);
      if (mate && all.indexOf(mate) >= 0) return H.focus.set(mate);
      var c = box(cur), best = null, bestScore = Infinity;
      all.forEach(function (el) {
        if (el === cur || skippedUpDown(el, dir, all)) return;
        var s = score(c, box(el), dir);
        if (s !== null && s < bestScore) { best = el; bestScore = s; }
      });
      if (best) return H.focus.set(best);
      if (dir === 'down' && H.audio && H.audio.focusBar && !H.overlay.top()) return H.audio.focusBar();
      return false;
    }
  };

  var ARROWS = { ArrowLeft: 'left', ArrowRight: 'right', ArrowUp: 'up', ArrowDown: 'down', 37: 'left', 39: 'right', 38: 'up', 40: 'down' };
  var BACK_KEYS = { Escape: 1, BrowserBack: 1, GoBack: 1, XF86Back: 1 };
  var BACK_CODES = { 27: 1, 4: 1, 10009: 1, 461: 1, 166: 1 };      // deux tables : chercher la touche « 4 » (e.key === '4') parmi les codes fermait toute fenêtre à la frappe du chiffre 4
  document.addEventListener('keydown', function (e) {
    document.body.classList.remove('mouse');
    if (e.defaultPrevented || e.ctrlKey || e.metaKey || e.altKey) return;
    var key = e.key, code = e.keyCode;
    var t = e.target, typing = t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.tagName === 'SELECT');
    var dir = ARROWS[key] || ARROWS[code];
    if (dir) {
      if (typing && t.tagName === 'INPUT' && (dir === 'left' || dir === 'right')) {
        var atStart = t.selectionStart === 0 && t.selectionEnd === 0, atEnd = t.selectionStart === t.value.length;
        if (!((dir === 'left' && atStart) || (dir === 'right' && atEnd))) return;
      }
      if (typing && t.tagName === 'SELECT') return;
      if (H.focus.move(dir)) e.preventDefault(); else if (dir === 'left' || dir === 'right') e.preventDefault();
      return;
    }
    if (BACK_KEYS[key] || BACK_CODES[code] || (key === 'Backspace' && !typing)) {
      if (typing && key === 'Escape') { t.blur(); e.preventDefault(); return; }
      e.preventDefault();
      H.back();
      return;
    }
    if ((key === 'Enter' || code === 13 || code === 23) && t && t.classList && t.classList.contains('f') && !/^(A|BUTTON|INPUT|SELECT|TEXTAREA)$/.test(t.tagName)) {
      e.preventDefault();
      t.click();
    }
  });
  ['pointermove', 'mousedown', 'touchstart'].forEach(function (name) {
    document.addEventListener(name, function () { document.body.classList.add('mouse'); }, { passive: true });
  });

  // --- Pile de pages ----------------------------------------------------------------
  // Chaque page ouverte garde son DOM (filtres, défilement, focus) tant qu'elle est dans la pile : Retour la retrouve telle qu'elle était.
  var routes = [], stack = [], MAX = 10, leaving = false;
  H.route = function (pattern, factory) { routes.push({ pattern: pattern, factory: factory }); };
  H.routed = 0;
  H.replaceNext = false;

  function create(hash) {
    var path = hash.replace(/^#/, '') || '/';
    var query = {}, qi = path.indexOf('?');
    if (qi >= 0) {
      path.slice(qi + 1).split('&').forEach(function (p) { var kv = p.split('='); if (kv[0]) query[decodeURIComponent(kv[0])] = decodeURIComponent((kv[1] || '').replace(/\+/g, ' ')); });
      path = path.slice(0, qi);
    }
    for (var i = 0; i < routes.length; i++) {
      var m = routes[i].pattern.exec(path);
      if (m) {
        var view = routes[i].factory(m, query);
        view.el.classList.add('view');
        document.getElementById('views').appendChild(view.el);
        return { hash: hash, el: view.el, view: view, scroll: 0, focus: null };
      }
    }
    var el = h('section', { class: 'view empty' }, h('h1', null, H.t('Page introuvable')), h('a', { class: 'btn f', href: '#/', 'data-autofocus': '1' }, H.t('Retour à l’accueil')));
    document.getElementById('views').appendChild(el);
    return { hash: hash, el: el, view: { el: el }, scroll: 0, focus: null };
  }
  // Une page mise de côté reste dans le DOM ; celle qui fait encore quelque chose (le lecteur et sa vidéo) le suspend dans `parked()`, et le reprend dans `shown(false)`.
  function park(entry) {
    entry.scroll = window.scrollY;
    entry.focus = document.activeElement && entry.el.contains(document.activeElement) ? document.activeElement : null;
    entry.el.style.display = 'none';
    try { if (entry.view.parked) entry.view.parked(); } catch (e) { console.error(e); }
  }
  function destroy(entry) {
    try { if (entry.view.destroy) entry.view.destroy(); } catch (e) { console.error(e); }
    if (entry.el.parentNode) entry.el.parentNode.removeChild(entry.el);
  }
  // `ahead` : on y arrive par une entrée neuve de l'historique (un lien, H.go, une adresse tapée), pas par Retour ou Suivant.
  // Une page gardée de côté peut ne pas reprendre de la même façon (le lecteur : en lecture, ou en pause).
  function present(entry, fresh, ahead) {
    entry.el.style.display = '';
    document.body.classList.toggle('full', !!entry.view.full);
    document.body.setAttribute('data-lib', entry.view.lib || '');
    H.nav.mark(entry.view.nav || entry.hash);
    if (fresh) {
      window.scrollTo(0, 0);
      H.focus.first();
    } else {
      window.scrollTo(0, entry.scroll);
      if (entry.focus && document.body.contains(entry.focus)) H.focus.set(entry.focus, true); else H.focus.first();
      if (entry.view.refresh) entry.view.refresh();
    }
    if (entry.view.shown) entry.view.shown(fresh, ahead);
  }
  // Chaque entrée de l'historique où l'on arrive est marquée (`history.state`) : y revenir, par le Retour de l'application, du navigateur ou de la télécommande, se reconnaît à sa marque.
  // Une entrée neuve n'en a pas (état nul), qu'on y vienne par un lien, H.go ou une adresse tapée. Les fenêtres (`{ ov }`) sont des entrées déjà marquées.
  function freshEntry() {
    var state = null;
    try { state = history.state; } catch (e) { return false; }
    if (state) return false;
    try { history.replaceState({ hub: 1 }, ''); } catch (e) { /* tant pis : cette entrée passera encore pour neuve */ }
    return true;
  }
  var resumed = null;          // une navigation suspendue par `leave()` puis acceptée : elle garde ce qu'elle était
  function onRoute() {
    var hash = location.hash || '#/';
    var ahead = freshEntry();
    if (resumed !== null) { ahead = resumed; resumed = null; }
    H.overlay.closeAll();
    var top = stack[stack.length - 1];
    if (top && top.hash === hash) return;
    // Une page qui ne doit pas être quittée sans l'accord de la personne (des envois en cours) le dit par `leave()` : {title, lead, ok, accept}, ou rien si elle peut partir.
    // La question se pose sans toucher à l'historique : si la personne accepte, la navigation reprend telle quelle ; sinon on remet l'adresse de la page.
    var ask = !leaving && top && top.view.leave ? top.view.leave() : null;
    leaving = false;
    if (ask) {
      H.confirm({ title: ask.title, lead: ask.lead, ok: ask.ok, danger: true,
        submit: function () { if (ask.accept) ask.accept(); return Promise.resolve(); },
        done: function () { leaving = true; resumed = ahead; onRoute(); },
        cancel: function () { H.replaceNext = false; location.replace(top.hash); } });
      return;
    }
    H.routed++;
    var back = -1;
    for (var i = stack.length - 2; i >= 0; i--) if (stack[i].hash === hash) { back = i; break; }
    if (back >= 0 && !H.replaceNext) {
      while (stack.length - 1 > back) destroy(stack.pop());
      present(stack[back], false, ahead);
      return;
    }
    if (top) { if (H.replaceNext) destroy(stack.pop()); else park(top); }
    H.replaceNext = false;
    var entry = create(hash);
    stack.push(entry);
    while (stack.length > MAX) destroy(stack.shift());
    present(entry, true);
  }
  H.start = function () { window.addEventListener('hashchange', onRoute); onRoute(); };
  H.go = function (hash, replace) {
    if (replace) { H.replaceNext = true; location.replace(hash); } else location.hash = hash;
  };
  H.current = function () { return stack[stack.length - 1] || null; };
  H.below = function () { return stack[stack.length - 2] || null; };          // la page gardée juste derrière la page courante
  // Jette les pages gardées en réserve derrière la page courante : ce qu'elles montrent est périmé (un nom de bibliothèque changé). Retour les refait à neuf, avec les bons textes.
  H.dropParked = function () { while (stack.length > 1) destroy(stack.shift()); };
  // Retour : ferme la fenêtre ouverte, sinon remonte d'une page ; `fallback` sert quand la page a été ouverte directement.
  H.back = function (fallback) {
    if (H.overlay.isOpen()) { H.overlay.close(); return; }
    var top = H.current();
    if (top && top.view.onBack && top.view.onBack()) return;
    if (stack.length > 1 || H.routed > 1) history.back();
    else if (fallback && location.hash !== fallback) location.hash = fallback;
    else if (location.hash && location.hash !== '#/') location.hash = '#/';
  };
})();
