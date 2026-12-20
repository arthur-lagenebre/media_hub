/* La musique côté interface : lire depuis une pochette, la file d'attente, les playlists. */
(function () {
  'use strict';
  var H = window.Hub, h = H.h;
  var M = H.music = {};

  function musicLib() { return H.libs.filter(function (l) { return l.kind === 'music'; })[0] || null; }
  M.libId = function () { var l = musicLib(); return l ? l.id : 'musique'; };

  // --- Des pistes, au format du lecteur ---------------------------------------------
  M.fromDetail = function (d) {
    return d.entries.map(function (e) { return { id: e.id, title: e.title, artist: e.artist || d.artist || '', album: d.title, item: d.id, duration: e.duration }; });
  };
  M.tracksOf = function (itemId) { return H.api('/api/item/' + itemId).then(M.fromDetail); };

  // Les invités d'une piste, à montrer sous son titre : « Kavinsky feat. Havoc » (l'artiste de la piste) ou « Protovision (feat. Havoc) » (le titre, qui perd alors sa parenthèse).
  var GUEST_ARTIST = /\s(?:feat|ft|featuring)\.?\s+(.+)$/i, GUEST_TITLE = /\s*[(\[]\s*(?:feat|ft|featuring)\.?\s+([^)\]]+?)\s*[)\]]/i;
  M.guests = function (title, artist) {
    var inArtist = GUEST_ARTIST.exec(artist || ''), inTitle = GUEST_TITLE.exec(title || ''), bare = inTitle ? title.replace(inTitle[0], '').trim() : '';
    return { title: bare || title, guests: inArtist ? inArtist[1] : inTitle ? inTitle[1] : '' };
  };
  // La ligne sous le titre d'une piste, dans la liste des pistes d'un album : ses artistes quand ils diffèrent de ceux de l'album (une compilation, une bande originale),
  // et seulement ce qui s'y ajoute quand la piste est de l'artiste de l'album.
  // Ce qui s'y ajoute vient de la liste des artistes de la piste (`artists`, le tag ARTISTS : un nom par artiste, sans liaison) : « Poppy », « Poppy, Bloodywood ».
  // Un fichier qui n'a pas cette liste (album pas encore repassé par media_library) garde la règle sur le tag ARTIST : « feat. Poppy ».
  M.GUEST_SEPARATOR = ', ';        // ce qui sépare les invités dans la ligne : un seul endroit à changer
  function same(a, b) { return String(a || '').replace(/\s+/g, ' ').trim().toLowerCase() === String(b || '').replace(/\s+/g, ' ').trim().toLowerCase(); }
  // Les invités de la liste, ou null quand la liste ne s'applique pas (absente, ou l'artiste de l'album n'est pas de la piste : une compilation).
  // Un artiste de la piste est de l'album si son identifiant est parmi ceux de l'album ; faute d'identifiants pour tous, si son nom est celui de l'album.
  function listedGuests(artists, albumArtist, albumIds) {
    if (!artists || !artists.length) return null;
    var ids = (albumIds || []).filter(Boolean), byId = ids.length > 0 && artists.every(function (a) { return a.id; });
    function own(a) { return byId ? ids.indexOf(a.id) >= 0 : same(a.name, albumArtist); }
    return artists.some(own) ? artists.filter(function (a) { return !own(a); }).map(function (a) { return a.name; }) : null;
  }
  M.credit = function (title, artist, albumArtist, artists, albumIds) {
    var listed = listedGuests(artists, albumArtist, albumIds);
    if (listed) {
      var inTitle = M.guests(title, '');          // « Titre (feat. X) » : géré comme avant quand la liste n'a pas d'invité
      return { title: inTitle.title, line: listed.length ? listed.join(M.GUEST_SEPARATOR) : inTitle.guests ? 'feat. ' + inTitle.guests : '' };
    }
    var shown = M.guests(title, artist), found = GUEST_ARTIST.exec(artist || ''), own = (found ? artist.slice(0, found.index) : artist || '').trim();
    if (!own || same(own, albumArtist)) return { title: shown.title, line: shown.guests ? 'feat. ' + shown.guests : '' };
    return { title: shown.title, line: own + (shown.guests ? ' feat. ' + shown.guests : '') };
  };
  function fail(e) { H.toast(e && e.message ? e.message : H.t('Impossible pour le moment.')); }

  M.playItem = function (itemId, shuffle) { return M.tracksOf(itemId).then(function (list) { if (list.length) H.audio.play(list, 0, shuffle); }).catch(fail); };
  M.queueItem = function (itemId, where, title) {
    return M.tracksOf(itemId).then(function (list) { queueTracks(list, where, title); }).catch(fail);
  };
  function queueTracks(list, where, title) {
    var playing = H.audio.active();
    var n = H.audio.enqueue(list, where);
    if (!n) return;
    var what = title || H.plural(n, 'piste');
    H.toast(!playing ? H.t('Lecture : {what}', { what: what }) : where === 'next' ? H.t('Jouée ensuite : {what}', { what: what }) : H.t('Ajouté à la file : {what}', { what: what }));
  }
  M.queueTracks = queueTracks;

  // --- Ajouter à une playlist ---------------------------------------------------------
  M.addToPlaylist = function (entryIds, label) {
    H.api('/api/playlists').then(function (res) {
      var options = [{ label: H.t('Nouvelle playlist…'), value: '+' }].concat(res.playlists.map(function (p) { return { label: p.name, detail: H.plural(p.count, 'piste'), value: p.id }; }));
      H.menu(H.t('Ajouter à une playlist'), options, null, function (v) {
        if (v === '+') {
          H.prompt(H.t('Nom de la nouvelle playlist'), '', H.t('Créer'), function (name) {
            H.api('/api/playlists', { name: name, entries: entryIds }).then(function (p) { H.toast(H.t('Ajouté à « {name} »', { name: p.name })); }).catch(fail);
          });
        } else {
          H.api('/api/playlist/' + v + '/add', { entries: entryIds }).then(function (p) { H.toast(label ? H.t('Ajouté à « {name} » : {label}', { name: p.name, label: label }) : H.t('Ajouté à « {name} »', { name: p.name })); }).catch(fail);
        }
      });
    }).catch(fail);
  };

  // --- Menus d'actions ---------------------------------------------------------------
  function canHear(libId) { return libId ? H.actions.canPlay(libId) : H.actions.canPlayKind('music'); }
  function canGet(libId) { return libId ? H.actions.canDownload(libId) : H.actions.canDownloadKind('music'); }          // une file ou une playlist mêle les bibliothèques : sans la sienne, une bibliothèque de musique au moins
  M.albumMenu = function (itemId, title, libId) {
    H.menu(title, (canHear(libId) ? [
      { label: H.t('Lire l’album'), value: 'play' }, { label: H.t('Lecture aléatoire'), value: 'shuffle' },
      { label: H.t('Jouer ensuite'), value: 'next' }, { label: H.t('Ajouter à la file d’attente'), value: 'end' }] : []).concat(D.on(libId) ? [{ label: H.t('▶ Discord'), value: 'discord' }] : [], [{ label: H.t('Ajouter à une playlist…'), value: 'list' }]).concat(canGet(libId) ? [{ label: H.t('Télécharger l’album'), value: 'download' }] : [], [{ label: H.t('Infos des fichiers'), value: 'info' }, { label: H.t('Signaler un problème'), value: 'report' }]), null, function (v) {
      if (v === 'report') H.actions.report({ item: itemId, title: title });
      else if (v === 'info') H.actions.albumInfo(itemId, title);
      else if (v === 'download') M.tracksOf(itemId).then(function (list) { H.actions.download(list.map(function (t) { return t.id; })); }).catch(fail);
      else if (v === 'play') M.playItem(itemId);
      else if (v === 'discord') D.play('item', itemId);
      else if (v === 'shuffle') M.playItem(itemId, true);
      else if (v === 'next' || v === 'end') M.queueItem(itemId, v, title);
      else M.tracksOf(itemId).then(function (list) { M.addToPlaylist(list.map(function (t) { return t.id; }), title); }).catch(fail);
    });
  };
  // `extra` : actions propres à l'endroit où l'on est (dans une playlist : monter, descendre, retirer) : [{label, value, run}]
  M.trackMenu = function (track, extra, libId) {
    var options = (canHear(libId) ? [{ label: H.t('Jouer ensuite'), value: 'next' }, { label: H.t('Ajouter à la file d’attente'), value: 'end' }] : []).concat(D.on(libId) ? [{ label: H.t('▶ Discord'), value: 'discord' }] : [], [{ label: H.t('Ajouter à une playlist…'), value: 'list' }]).concat(canGet(libId) ? [{ label: H.t('Télécharger'), value: 'download' }] : [], [{ label: H.t('Infos du fichier'), value: 'info' }], track.item ? [{ label: H.t('Signaler un problème'), value: 'report' }] : [], extra || []);
    H.menu(track.title, options, null, function (v) {
      if (v === 'report') H.actions.report({ item: track.item, entry: track.id, title: track.title });
      else if (v === 'download') H.actions.download([track.id]);
      else if (v === 'info') H.actions.entryInfo(track.id);
      else if (v === 'discord') D.play('entry', track.id);
      else if (v === 'next' || v === 'end') queueTracks([track], v, track.title);
      else if (v === 'list') M.addToPlaylist([track.id], track.title);
      else (extra || []).forEach(function (x) { if (x.value === v) x.run(); });
    });
  };

  // --- Le bouton « lecture » posé sur une pochette (souris et doigt) -------------------
  M.cardTools = function (it) {
    function stop(e) { e.preventDefault(); e.stopPropagation(); }
    return h('div', { class: 'qa' },
      canHear() ? h('button', { class: 'qbtn', tabindex: '-1', 'aria-label': H.t('Lire {title}', { title: it.title }), title: H.t('Lire'), onclick: function (e) { stop(e); M.playItem(it.id); } }, H.icon('play')) : null,
      h('button', { class: 'qbtn', tabindex: '-1', 'aria-label': H.t('Plus d’actions'), title: H.t('Plus d’actions'), onclick: function (e) { stop(e); M.albumMenu(it.id, it.title); } }, H.icon('more')));
  };
  // Touche « lecture / pause » de la télécommande sur une pochette : lance l'album
  document.addEventListener('keydown', function (e) {
    if (e.key !== 'MediaPlayPause' && e.key !== 'MediaPlay' && e.keyCode !== 179) return;
    var a = document.activeElement;
    if (!a || !a.classList || !a.classList.contains('card') || a.getAttribute('data-type') !== 'album' || H.overlay.isOpen() || !canHear()) return;
    e.preventDefault();
    M.playItem(a.getAttribute('data-key'));
  });

  // --- Le bot Discord (music-bot) : le serveur relaie (POST /api/discord/…), le navigateur ne parle jamais au bot -------
  var D = M.discord = {};
  D.on = function (libId) { return H.session.discord && canHear(libId); };
  // `what` : `entry` (un morceau) ou `item` (un album) ; le serveur retrouve le chemin, le bot répond combien de morceaux il a mis dans sa file.
  D.play = function (what, id) {
    return H.api('/api/discord/play/' + what + '/' + id, {}).then(function (res) { H.toast(H.t('Ajouté sur Discord : {tracks}', { tracks: H.plural(res.queued || 0, 'piste') })); }).catch(fail);
  };
  // La télécommande : le morceau en cours, la file, pause / reprise, suivant, stop. Relue après chaque commande, et à la demande (« Actualiser ») : le salon peut aussi la changer.
  D.openRemote = function () {
    var list = h('div', { class: 'menu-list qlist' }), footer = h('div', { class: 'btns' });
    var box = H.box('wide queue', H.t('Discord'), list, footer);
    function command(name, key) { H.api('/api/discord/' + name, {}).then(function () { paint(key); }).catch(fail); }
    function row(t, now) {
      return h('div', { class: 'qrow' + (now ? ' now' : '') }, h('div', { class: 'qt' }, h('span', { class: 'no' }, now ? H.icon('play') : ''), h('span', { class: 'ti' }, h('b', null, t.title || t.relativePath || ''))));
    }
    function buttons(s) {
      H.clear(footer);
      if (s && s.current) {
        footer.appendChild(H.button(s.paused ? H.t('Reprendre') : H.t('Pause'), s.paused ? 'play' : 'pause', { 'data-key': 'dp', onclick: function () { command(s.paused ? 'resume' : 'pause', 'dp'); } }));
        footer.appendChild(H.button(H.t('Suivant'), 'next', { 'data-key': 'dn', onclick: function () { command('skip', 'dn'); } }));
        footer.appendChild(H.button(H.t('Arrêter'), 'close', { 'data-key': 'ds', onclick: function () { command('stop', 'dr'); } }));
      }
      footer.appendChild(H.button(H.t('Actualiser'), null, { 'data-key': 'dr', onclick: function () { paint('dr'); } }));
      footer.appendChild(H.button(H.t('Fermer'), null, { 'data-key': 'dc', onclick: function () { H.overlay.close(); } }));
    }
    function paint(focusKey) {
      return H.api('/api/discord/status').then(function (s) {
        var queue = s.queue || [];
        H.clear(list);
        if (s.current) list.appendChild(row(s.current, true));
        queue.forEach(function (t) { list.appendChild(row(t)); });
        if (!s.current && !queue.length) list.appendChild(h('p', { class: 'muted' }, H.t('Rien ne joue sur Discord.')));
        buttons(s);
      }).catch(function (e) {
        H.clear(list).appendChild(h('p', { class: 'muted' }, e.message));
        buttons(null);
      }).then(function () { H.focus.key(box, footer.querySelector('[data-key="' + focusKey + '"]') ? focusKey : footer.firstChild.getAttribute('data-key')); });
    }
    buttons(null);
    H.overlay.open(box);
    paint();
  };

  // --- La file d'attente ---------------------------------------------------------------
  M.openQueue = function () {
    var list = h('div', { class: 'menu-list qlist' });
    var footer = h('div', { class: 'btns' });
    var box = H.box('wide queue', H.t('File d’attente'), list, footer);
    var title = box.querySelector('h3');

    function paint(focusKey) {
      var s = H.audio.state();
      H.clear(list); H.clear(footer);
      title.textContent = s.queue.length ? H.t('File d’attente') + ' · ' + H.plural(s.queue.length, 'piste') : H.t('File d’attente');
      if (!s.queue.length) list.appendChild(h('p', { class: 'muted' }, H.t('Rien en attente. Ajoute un album ou une piste avec « Jouer ensuite » ou « Ajouter à la file d’attente ».')));
      s.queue.forEach(function (t, i) {
        var now = i === s.idx;
        list.appendChild(h('div', { class: 'qrow' + (now ? ' now' : '') },
          h('button', { class: 'qt f', 'data-key': 'q' + i, 'data-autofocus': now ? '1' : null, onclick: function () { H.audio.jump(i); paint('q' + i); } },
            h('span', { class: 'no' }, now ? H.icon('play') : i + 1), h('span', { class: 'ti' }, h('b', null, t.title), h('small', null, [t.artist, t.album].filter(Boolean).join(' · '))), h('span', { class: 'du' }, t.duration ? H.time(t.duration) : '')),
          H.button('', 'up', { class: 'qb', 'aria-label': H.t('Monter'), disabled: i === 0, onclick: function () { H.audio.move(i, i - 1); paint('qu' + (i - 1)); }, 'data-key': 'qu' + i }),
          H.button('', 'down', { class: 'qb', 'aria-label': H.t('Descendre'), disabled: i === s.queue.length - 1, onclick: function () { H.audio.move(i, i + 1); paint('qd' + (i + 1)); }, 'data-key': 'qd' + i }),
          H.button('', 'close', { class: 'qb', 'aria-label': H.t('Retirer de la file'), onclick: function () { H.audio.remove(i); if (H.audio.state().queue.length) paint('q' + Math.min(i, H.audio.state().queue.length - 1)); else H.overlay.close(); }, 'data-key': 'qx' + i })));
      });
      if (s.queue.length) {
        footer.appendChild(H.button(H.t('Enregistrer en playlist'), 'plus', { onclick: function () { M.addToPlaylist(H.audio.state().queue.map(function (t) { return t.id; }), H.t('la file d’attente')); } }));
        if (s.idx < s.queue.length - 1) footer.appendChild(H.button(H.t('Vider la suite'), null, { onclick: function () { H.audio.clearNext(); paint(); } }));
        footer.appendChild(H.button(H.t('Tout arrêter'), 'close', { onclick: function () { H.audio.clear(); H.overlay.close(); } }));
      }
      footer.appendChild(H.button(H.t('Fermer'), null, { onclick: function () { H.overlay.close(); } }));
      if (focusKey) H.focus.key(box, focusKey);
      var now = list.querySelector('.qrow.now');
      if (now && !focusKey) now.scrollIntoView({ block: 'center' });
    }
    H.overlay.open(box);
    paint();
  };

  // --- Playlists : la liste ------------------------------------------------------------
  function mosaic(p) {
    var box = h('div', { class: 'poster sq mosaic n' + Math.min(4, p.covers.length) }, h('span', { class: 'ph', style: '--h:' + H.hue(p.name) }, (p.name || '?').charAt(0).toUpperCase()));
    p.covers.slice(0, 4).forEach(function (id) {
      box.appendChild(h('img', { src: '/img/item/' + id + '?w=200', alt: '', loading: 'lazy', onload: function () { this.classList.add('in'); }, onerror: function () { if (this.parentNode) this.parentNode.removeChild(this); } }));
    });
    return box;
  }
  function subOf(p) { return [H.plural(p.count, 'piste'), p.duration ? H.dur(p.duration) : ''].filter(Boolean).join(' · '); }

  H.route(/^\/playlists$/, function () {
    var lib = M.libId();
    var el = h('section', { class: 'library playlists', 'data-lib': lib });
    var grid = h('div', { class: 'grid sq' });
    function create() {
      H.prompt(H.t('Nom de la nouvelle playlist'), '', H.t('Créer'), function (name) {
        H.api('/api/playlists', { name: name }).then(function (p) { H.go('#/playlist/' + p.id); }).catch(fail);
      });
    }
    function load() {
      return H.api('/api/playlists').then(function (res) {
        H.clear(grid);
        res.playlists.forEach(function (p) {
          grid.appendChild(h('a', { class: 'card sq f', href: '#/playlist/' + p.id, 'data-key': p.id, title: p.name }, mosaic(p), h('div', { class: 't' }, p.name), h('div', { class: 's' }, subOf(p))));
        });
        empty.hidden = res.playlists.length > 0;
      }).catch(function (e) { H.clear(grid); H.clear(empty).appendChild(h('p', null, e.message)); empty.hidden = false; });
    }
    var empty = h('div', { class: 'blank', hidden: true }, h('h2', null, H.t('Aucune playlist pour l’instant')),
      h('p', null, H.t('Crée une playlist, puis ajoute-y des pistes ou des albums entiers avec « Ajouter à une playlist » (bouton ⋯ d’une pochette, d’un album ou d’une piste).')));
    var tools = h('div', { class: 'tools' }, H.button(H.t('Nouvelle playlist'), 'plus', { class: 'primary', 'data-autofocus': '1', onclick: create }), H.button(H.t('Retour à la musique'), 'back', { onclick: function () { H.go('#/l/' + lib); } }));
    el.appendChild(h('h1', null, H.t('Playlists'))); el.appendChild(tools); el.appendChild(grid); el.appendChild(empty);
    load();
    return { el: el, nav: '#/l/' + lib, lib: lib, refresh: load };
  });

  // --- La fiche d'un artiste ou d'un groupe ---------------------------------------------
  // Les albums possédés et ceux qui manquent, rangés ensemble par année puis par titre (les possédés arrivent déjà dans cet ordre ; ceux sans année restent à la fin)
  function firstIndex(list, test) {            // Array.prototype.findIndex est de l'ES2015 : absent des navigateurs de télé les plus anciens
    for (var i = 0; i < list.length; i++) if (test(list[i])) return i;
    return -1;
  }
  function shelf(d) {
    var out = (d.albums || []).slice();
    (d.wanted || []).forEach(function (w) {
      var after = firstIndex(out, function (a) { return a.year && (a.year > w.year || (a.year === w.year && a.title.toLowerCase() > w.title.toLowerCase())); });
      var undated = firstIndex(out, function (a) { return !a.year; });
      var at = after >= 0 ? after : (undated >= 0 ? undated : out.length);
      out.splice(at, 0, { wanted: true, title: w.title, year: w.year, cover: w.cover });
    });
    return out;
  }
  // Un album qui manque : sa pochette grisée, rien à ouvrir ni à lire (la case n'est donc pas dans la navigation à la télécommande)
  function wantedCard(w) {
    return h('div', { class: 'card wanted', title: H.t('{title} (manquant)', { title: w.title }) },
      H.picture(w.cover ? w.cover + '?w=300' : '', w.title, 'sq'),
      h('div', { class: 't' }, w.title), h('div', { class: 's' }, [w.year, H.t('Manquant')].join(' · ')));
  }
  // Recadrer une photo : un cadre carré (la vignette) sur l'image qu'on déplace et qu'on agrandit. `src` est l'image à montrer ; `onOk(cadre)` envoie le cadre (x, y, largeur, hauteur en fractions de l'image) et rend une promesse : la fenêtre se ferme si elle réussit, reste ouverte avec le message si elle échoue. Ce qui est hors du cadre ne sera pas gardé.
  H.cropPhoto = cropPhoto;          // la page d'une personne recadre sa photo de la même façon (views.js)
  function cropPhoto(src, onOk, onClosed) {
    var S = 0, pad = 0, F = 0;       // côté de la fenêtre de l'image, marge autour du cadre, côté du cadre (voir size)
    var nw = 0, nh = 0, base = 1, zoom = 1, ox = 0, oy = 0, busy = false, drag = null;
    var err = h('p', { class: 'formerr', role: 'alert' });
    var ok = H.button(H.t('Valider'), null, { class: 'primary', disabled: true, onclick: validate });
    var img = h('img', { alt: '', draggable: 'false', onload: function () {
      nw = this.naturalWidth; nh = this.naturalHeight;
      if (!nw || !nh) { err.textContent = H.t('Image illisible.'); return; }
      ok.disabled = false; layout();
    }, onerror: function () { err.textContent = H.t('Image illisible.'); } });
    var slider = h('input', { type: 'range', class: 'f', min: '0', max: '100', step: '1', value: '0', 'aria-label': H.t('Zoom'), oninput: function () { zoomTo(1 + this.value / 25); } });
    var frameEl = h('div', { class: 'crop-frame' });
    var stage = h('div', { class: 'crop-stage f', tabindex: '0', role: 'application', 'aria-label': H.t('Photo à recadrer : flèches pour déplacer, + et - pour agrandir, Entrée pour valider'), 'data-autofocus': '1' }, img, frameEl);
    function size(side) {
      S = Math.round(side); pad = Math.round(S * 0.08); F = S - 2 * pad;
      stage.style.width = stage.style.height = S + 'px';
      frameEl.style.left = frameEl.style.top = pad + 'px'; frameEl.style.width = frameEl.style.height = F + 'px';
    }
    function layout() {       // l'image remplit le cadre, centrée, sans zoom
      if (nw) {
        base = F / Math.min(nw, nh); zoom = 1; slider.value = '0';
        ox = pad + (F - nw * base) / 2; oy = pad + (F - nh * base) / 2;
        place();
      }
    }
    function place() {       // l'image garde toujours le cadre plein : jamais de bord vide dans la vignette
      var w = nw * base * zoom, ht = nh * base * zoom;
      ox = Math.min(pad, Math.max(pad + F - w, ox)); oy = Math.min(pad, Math.max(pad + F - ht, oy));
      img.style.width = w + 'px'; img.style.height = ht + 'px'; img.style.left = ox + 'px'; img.style.top = oy + 'px';
    }
    function zoomTo(z, ax, ay) {       // autour du point (ax, ay) de la fenêtre, par défaut le centre du cadre
      if (!nw) return;
      z = Math.min(5, Math.max(1, z));
      ax = ax === undefined ? pad + F / 2 : ax; ay = ay === undefined ? pad + F / 2 : ay;
      var k = z / zoom;
      ox = ax - (ax - ox) * k; oy = ay - (ay - oy) * k; zoom = z;
      slider.value = String(Math.round((z - 1) * 25));
      place();
    }
    function frame() {
      var w = nw * base * zoom, ht = nh * base * zoom, x = (pad - ox) / w, y = (pad - oy) / ht;
      x = Math.min(1, Math.max(0, x)); y = Math.min(1, Math.max(0, y));
      return { x: +x.toFixed(5), y: +y.toFixed(5), w: +Math.min(1 - x, F / w).toFixed(5), h: +Math.min(1 - y, F / ht).toFixed(5) };
    }
    function validate() {
      if (busy || !nw) return;
      busy = true; ok.disabled = true; err.textContent = '';
      Promise.resolve(onOk(frame())).then(function () { H.overlay.close(); }, function (e) { busy = false; ok.disabled = false; err.textContent = e && e.message ? e.message : H.t('Impossible pour le moment.'); });
    }
    stage.addEventListener('pointerdown', function (e) {
      if (e.button) return;
      drag = { x: e.clientX, y: e.clientY, ox: ox, oy: oy };
      try { stage.setPointerCapture(e.pointerId); } catch (x) { /* tant pis */ }
      e.preventDefault();
    });
    stage.addEventListener('pointermove', function (e) { if (drag) { ox = drag.ox + e.clientX - drag.x; oy = drag.oy + e.clientY - drag.y; place(); } });
    ['pointerup', 'pointercancel'].forEach(function (name) { stage.addEventListener(name, function () { drag = null; }); });
    stage.addEventListener('wheel', function (e) {
      e.preventDefault();
      var r = stage.getBoundingClientRect();
      zoomTo(zoom * (e.deltaY < 0 ? 1.1 : 1 / 1.1), e.clientX - r.left, e.clientY - r.top);
    }, { passive: false });
    stage.addEventListener('keydown', function (e) {
      var step = e.shiftKey ? 40 : 10, k = e.key;
      if (k === 'ArrowLeft') ox += step; else if (k === 'ArrowRight') ox -= step; else if (k === 'ArrowUp') oy += step; else if (k === 'ArrowDown') oy -= step;
      else if (k === '+' || k === '=') zoomTo(zoom * 1.1); else if (k === '-') zoomTo(zoom / 1.1);
      else if (k === 'Enter') validate(); else return;
      e.preventDefault(); place();
    });
    img.src = src;       // après les gestionnaires : une image déjà en cache déclenche onload tout de suite
    var box = H.box('wide crop', H.t('Recadrer la photo'),
      h('p', { class: 'lead' }, H.t('Déplace l’image et agrandis-la : seule la partie dans le cadre est gardée, le reste est retiré de la photo.')),
      stage, h('label', { class: 'zoom' }, h('span', null, H.t('Zoom')), slider), err,
      h('div', { class: 'btns' }, ok, H.button(H.t('Annuler'), null, { onclick: function () { H.overlay.close(); } })));
    size(Math.max(160, Math.min(560, window.innerWidth * 0.92 - 80)));
    H.overlay.open(box, onClosed);
    // La fenêtre ne dépasse jamais l'écran, quelle que soit la taille du texte (rem) : l'image prend ce qui reste une fois le reste mesuré
    var rest = box.scrollHeight - S, room = box.clientHeight || window.innerHeight * 0.84;
    if (box.scrollHeight > room || S > room - rest - 24) { size(Math.max(120, Math.min(S, room - rest - 24))); layout(); }
  }

  // --- Corriger un artiste (administrateur, hors télé : saisir à la télécommande se fait mal) ---------------------
  // Nom affiché, genres, résumé, pays, années d'activité, gardés dans la base du hub (POST /api/artist/<lib>/<id>/edit) : ni l'identifiant de l'artiste ni la médiathèque ne changent. Seuls les champs changés partent ;
  // chaque champ déjà corrigé (`edited` de la fiche) porte son « Rétablir », qui envoie aussi ce qui a été saisi ailleurs (comme « Modifier l'album »).
  // Le pays et les années d'activité s'ouvrent préremplis de ce que la fiche montre (`info.country`, `info.active` : la correction, sinon MusicBrainz ; les années de MusicBrainz sont en français, traduites comme sur la fiche). Un champ laissé tel quel ne part pas
  // (la valeur de MusicBrainz ne doit pas se figer en correction). Vidé, il rétablit la valeur d'origine (`null`) s'il était corrigé, et ne part pas s'il ne l'était pas : jamais de chaîne vide envoyée.
  var ARTIST_FIELDS = [['name', H.t('Nom affiché'), 200], ['genres', H.t('Genres (séparés par des virgules)'), 1500], ['summary', H.t('Résumé'), 5000, 'textarea'], ['country', H.t('Pays'), 100], ['active', H.t('Années d’activité'), 60]];
  // Ce que la fiche montre aujourd'hui, dans la forme où la fenêtre le rend (H.form normalise les espaces d'une ligne, et retire ceux des bords d'un texte long).
  function artistStart(d) {
    var info = d.info || {}, edited = d.edited || [], summary = typeof info.summary === 'string' ? info.summary : (info.wiki && info.wiki.extract) || '';
    var active = info.active || '';
    return { name: H.tidy(d.name || ''), genres: (d.genres || []).map(H.tidy).join(', '), summary: summary.trim(), country: H.tidy(info.country || ''),
      active: H.tidy(edited.indexOf('active') >= 0 ? active : H.tr(active)) };
  }
  // `edited` : les champs déjà corrigés (`d.edited`). Un pays ou des années vidés rétablissent la valeur d'origine s'ils étaient corrigés, sinon il n'y a rien à envoyer.
  function artistChanges(start, values, edited) {
    var changed = {};
    ['name', 'summary', 'country', 'active'].forEach(function (k) {
      if (values[k] === start[k]) return;
      if (values[k] === '' && (k === 'country' || k === 'active')) { if (edited.indexOf(k) >= 0) changed[k] = null; return; }
      changed[k] = values[k];
    });
    var genres = H.actions.genreList(values.genres);
    if (genres.join(', ') !== start.genres) changed.genres = genres;
    return changed;
  }
  // `done(message)` : appelé une fois la correction gardée (la fiche se recharge).
  function editArtist(lib, id, d, done) {
    var edited = d.edited || [], start = artistStart(d);
    function send(body, message) { return H.api('/api/artist/' + lib + '/' + id + '/edit', body).then(function () { return message; }); }
    function restore(field) { return function (values) { var body = artistChanges(start, values, edited); body[field] = null; return send(body, H.t('Valeur d’origine rétablie')); }; }
    H.form({ title: H.t('Modifier l’artiste'), ok: H.t('Enregistrer'), cls: 'artistedit',
      lead: [H.t('Correction limitée au hub : les fichiers ne sont pas modifiés.')],
      fields: ARTIST_FIELDS.map(function (f) { return { key: f[0], label: f[1], maxlength: f[2], type: f[3], rows: f[3] ? 3 : null, value: start[f[0]], restore: edited.indexOf(f[0]) >= 0 ? restore(f[0]) : null }; }),
      submit: function (values) {
        var changed = artistChanges(start, values, edited);
        return Object.keys(changed).length ? send(changed, H.t('Artiste corrigé')) : Promise.resolve(null);
      },
      done: function (message) { if (message) done(message); } });
  }
  // --- Choisir la fiche MusicBrainz d'un artiste (administrateur, hors télé) ------------------------------------
  // Quand « Fiches artistes » l'a rapproché d'un homonyme. La recherche (par le serveur : GET …/musicbrainz?q=) part sur le nom de l'artiste, et se relance par Entrée ou « Chercher » : pas à chaque touche, MusicBrainz
  // n'accepte qu'une requête par seconde. Le résultat choisi est demandé à MusicBrainz et gardé (POST …/musicbrainz) ; la fiche montrée est cochée. « Revenir au rapprochement automatique » n'est là que si une fiche
  // a été choisie (`edited` contient `mbid`). Une fenêtre `wide picker`, comme le choix des films d'une saga ; une erreur reste dans la fenêtre.
  var MB_ARTIST = /musicbrainz\.org\/artist\/([0-9a-f-]{36})/i;
  function shownMbid(d) {
    var link = ((d.info || {}).links || []).filter(function (l) { return l.label === 'MusicBrainz'; })[0], found = link && MB_ARTIST.exec(link.url);
    return found ? found[1].toLowerCase() : '';
  }
  function pickMusicBrainz(lib, id, d, done) {
    var base = '/api/artist/' + lib + '/' + id + '/musicbrainz', current = shownMbid(d), busy = false, seq = 0;
    var input = h('input', { class: 'f field big', type: 'search', maxlength: '200', 'aria-label': H.t('Nom de l’artiste'), autocomplete: 'off',
      onkeydown: function (e) { if (e.key === 'Enter') { e.preventDefault(); search(); } } });
    input.value = d.name || '';
    var list = h('div', { class: 'menu-list picklist' }), err = h('p', { class: 'formerr', role: 'alert' });
    var box = H.box('wide picker', H.t('Choisir la fiche MusicBrainz'),
      h('p', { class: 'lead' }, H.t('La fiche choisie est demandée à MusicBrainz tout de suite : résumé, membres et liens viennent d’elle.')), input, list, err,
      h('div', { class: 'btns' }, H.button(H.t('Chercher'), 'search', { 'data-key': 'mb-search', onclick: search }),
        (d.edited || []).indexOf('mbid') >= 0 ? H.button(H.t('Revenir au rapprochement automatique'), 'refresh', { 'data-key': 'mb-auto', onclick: function () { choose(null); } }) : null,
        H.button(H.t('Fermer'), null, { 'data-key': 'mb-close', onclick: function () { H.overlay.close(); } })));
    function choose(mbid) {
      if (busy) return;
      busy = true; err.textContent = '';
      H.api(base, { mbid: mbid }).then(function () {
        H.overlay.close(function () { done(mbid ? H.t('Fiche MusicBrainz enregistrée') : H.t('Rapprochement automatique rétabli')); });
      }, function (e) { busy = false; err.textContent = e.message; });
    }
    function draw(results) {
      H.clear(list);
      results.forEach(function (r) {
        var on = r.mbid === current;
        list.appendChild(h('button', { class: 'opt f' + (on ? ' on' : ''), 'data-key': 'mb-' + r.mbid, onclick: function () { choose(r.mbid); } },
          h('span', { class: 'mark' }, on ? H.icon('check') : null), h('span', { class: 'lbl' }, r.name), h('span', { class: 'det' }, [r.disambiguation, r.country].filter(Boolean).join(' · '))));
      });
      if (!results.length) list.appendChild(h('p', { class: 'muted' }, H.t('Aucun artiste trouvé.')));
    }
    function search() {
      var text = H.tidy(input.value), mine = ++seq;
      if (!text) { input.focus(); return; }
      err.textContent = '';
      H.api(base + '?q=' + encodeURIComponent(text)).then(function (r) { if (mine === seq) draw(r.results); }, function (e) { if (mine === seq) err.textContent = e.message; });
    }
    H.overlay.open(box, function () { seq++; });
    setTimeout(function () { try { input.focus(); } catch (e) { /* tant pis */ } }, 30);
    search();
  }

  H.route(/^\/artist\/([\w-]+)\/(\w+)$/, function (m) {
    var lib = m[1], id = m[2], data = null, stamp = 0;
    var el = h('section', { class: 'detail artist', 'data-lib': lib });
    var picker = h('input', { type: 'file', accept: 'image/jpeg,image/png,image/webp', hidden: true, 'aria-hidden': 'true', tabindex: '-1',
      onchange: function () { var file = this.files && this.files[0]; this.value = ''; if (file) upload(file); } });
    function saved(message) { stamp = Date.now(); H.toast(message); return load(); }
    function upload(file) {       // l'image choisie s'ouvre dans le recadrage ; rien n'est envoyé avant « Valider »
      if (file.size > 10 * 1024 * 1024) { H.toast(H.t('Image trop grosse (10 Mo au plus).')); return; }
      var url = URL.createObjectURL(file);
      cropPhoto(url, function (f) {
        return H.api('/api/artist/' + lib + '/' + id + '/photo?crop=' + [f.x, f.y, f.w, f.h].join(','), file, { raw: true }).then(function () { return saved(H.t('Photo enregistrée')); });
      }, function () { URL.revokeObjectURL(url); });
    }
    function recrop() {       // la photo qu'il a déjà, rognée une seconde fois
      cropPhoto('/img/artist/' + lib + '/' + id + '?w=1280&v=' + (stamp || 1), function (f) {
        return H.api('/api/artist/' + lib + '/' + id + '/photo/crop', f).then(function () { return saved(H.t('Photo recadrée')); });
      });
    }
    function load() {
      return H.api('/api/artist/' + lib + '/' + id).then(function (d) { data = d; render(); }).catch(function (e) {
        H.clear(el).appendChild(h('div', { class: 'blank' }, h('h1', null, H.t('Artiste introuvable')), h('p', null, e.message), h('a', { class: 'btn f', href: '#/l/' + lib, 'data-autofocus': '1' }, H.t('Retour à la musique'))));
      });
    }
    // Les boutons de la fiche d'un artiste : lire, mettre en file, et pour l'administrateur (hors télé) la photo, les corrections et le choix de la fiche MusicBrainz.
    function artistActions(d, list) {
      var hear = canHear(d.library && d.library.id), admin = H.device !== 'tv' && H.isAdmin();
      return h('div', { class: 'actions' },
        hear ? H.button(H.t('Tout lire'), 'play', { class: 'primary', 'data-autofocus': '1', disabled: !list.length, onclick: function () { H.audio.play(list, 0); } }) : null,
        hear ? H.button(H.t('Aléatoire'), 'shuffle', { disabled: !list.length, onclick: function () { H.audio.play(list, 0, true); } }) : null,
        hear ? H.button(H.t('Jouer ensuite'), null, { disabled: !list.length, onclick: function () { queueTracks(list, 'next', d.name); } }) : null,
        hear ? H.button(H.t('À la file'), 'queue', { disabled: !list.length, onclick: function () { queueTracks(list, 'end', d.name); } }) : null,
        admin ? H.button(H.t('Changer la photo'), 'edit', { 'data-key': 'photo', onclick: function () { picker.click(); } }) : null,       // le sélecteur de fichiers d'une télé se pilote mal ; la photo est réservée à l'administrateur
        admin && d.photo ? H.button(H.t('Recadrer'), 'full', { 'data-key': 'crop', onclick: recrop }) : null,
        admin ? H.button(H.t('Modifier l’artiste'), 'edit', { 'data-key': 'artist-edit', onclick: function () { editArtist(lib, id, d, saved); } }) : null,
        admin ? H.button(H.t('Choisir la fiche MusicBrainz'), 'search', { 'data-key': 'artist-mb', onclick: function () { pickMusicBrainz(lib, id, d, saved); } }) : null);
    }
    // Le texte à droite de la photo : nom, faits, genres, totaux, résumé Wikipédia, boutons.
    function artistInfo(d, info) {
      var list = d.tracks;
      var meta = [releaseCount(d), H.plural(list.length, 'piste'), d.duration ? H.dur(d.duration) : ''].filter(Boolean).join(' · ');
      var box = h('div', { class: 'info' }, h('h1', null, d.name));
      var facts = info && info.facts ? info.facts.split(' · ').map(function (part) { return H.tr(part); }) : [];
      if (info && info.disambiguation) facts.push(info.disambiguation);     // la description courte de MusicBrainz (« UK soul/jazz singer ») n'est pas un genre : elle va avec les faits
      if (facts.length) box.appendChild(h('p', { class: 'meta' }, facts.join(' · ')));
      var tags = H.genreLine(lib, d.genres, d.genres_linkable);         // un genre corrigé que la bibliothèque n'a pas reste du texte
      if (tags) box.appendChild(tags);
      box.appendChild(h('p', { class: facts.length ? 'credit' : 'meta' }, meta));
      if (info && info.summary) box.appendChild(h('p', { class: 'synopsis own' }, info.summary));           // le résumé corrigé par l'administrateur : plus celui de Wikipédia, pas de lien vers lui
      else if (info && info.wiki) box.appendChild(h('p', { class: 'synopsis' }, info.wiki.extract, ' ', h('a', { class: 'src', href: info.wiki.url, target: '_blank', rel: 'noopener noreferrer' }, H.t('Wikipédia'))));
      box.appendChild(artistActions(d, list));
      return box;
    }
    // « 12 albums · 6 collaborations » ; un artiste qui n'a que des collaborations (un participant) : « 1 collaboration ».
    function releaseCount(d) {
      var own = d.albums.length, shared = collaborations(d).length;
      return [own || !shared ? H.plural(own, 'album') : '', shared ? H.plural(shared, 'collaboration') : ''].filter(Boolean).join(' · ');
    }
    function collaborations(d) { return d.collaborations || []; }
    function artistHero(d, box) {
      var first = d.albums[0] || collaborations(d)[0], face = d.photo ? '/img/artist/' + lib + '/' + id : '/img/item/' + first.id, v = stamp ? '&v=' + stamp : '';       // la photo de l'artiste, sinon la pochette de son premier album
      return h('div', { class: 'hero' }, h('div', { class: 'hero-bg', style: 'background-image:url(' + face + '?w=320' + v + ')' }),
        h('div', { class: 'hero-in' }, H.picture(face + '?w=480' + v, d.name, 'sq big'), box));
    }
    // Sur la fiche d'un artiste, le nom de l'artiste sous chaque pochette serait répété : la carte n'a que l'année.
    function withoutGroup(a) {
      var copy = {};
      for (var k in a) if (Object.prototype.hasOwnProperty.call(a, k) && k !== 'grp') copy[k] = a[k];
      return copy;
    }
    function albumsSection(d) {
      var list = shelf(d);
      if (!list.length) return null;           // un participant n'a que des collaborations
      return h('section', null, h('h2', null, H.t('Albums')), h('div', { class: 'grid' }, list.map(function (a) { return a.wanted ? wantedCard(a) : H.card(withoutGroup(a), false); })));
    }
    // Les albums partagés avec d'autres artistes : la carte garde « A & B », qui dit avec qui.
    function collaborationsSection(d) {
      var list = collaborations(d);
      if (!list.length) return null;
      return h('section', null, h('h2', null, H.t('Collaborations')), h('div', { class: 'grid' }, list.map(function (a) { return H.card(a, false); })));
    }
    // Les membres du groupe : les actuels, puis les anciens.
    function memberSections(info) {
      if (!(info && info.members && info.members.length)) return [];
      var current = info.members.filter(function (p) { return !p.former; }), former = info.members.filter(function (p) { return p.former; });
      var members = function (title, list) {
        if (!list.length) return null;
        return h('section', { class: 'cast' }, h('h2', null, title), h('ul', null, list.map(function (p) {
          return h('li', null, h('b', null, p.name), [p.roles.join(', '), p.period].filter(Boolean).length ? h('span', null, [p.roles.join(', '), H.tr(p.period)].filter(Boolean).join(' · ')) : null);
        })));
      };
      return [members(former.length ? H.t('Membres actuels') : H.t('Membres'), current), members(H.t('Anciens membres'), former)];       // « actuels » ne veut dire quelque chose que s'il y en a d'anciens
    }
    // Les liens de la fiche. L'administrateur (hors télé : saisir une adresse à la télécommande se fait mal) peut en ajouter et en retirer ; le serveur répond par la liste à jour.
    function linksSection(info) {
      var manage = !!info && H.isAdmin() && H.device !== 'tv';
      if (!info || (!manage && !(info.links && info.links.length))) return null;
      var section = h('section', { class: 'links-out' });
      function draw(focusKey) {
        var key = focusKey || (document.activeElement && section.contains(document.activeElement) ? document.activeElement.getAttribute('data-key') : null);
        H.clear(section);
        section.appendChild(h('h2', null, H.t('Liens')));
        var box = h('div', { class: 'actions' });
        (info.links || []).forEach(function (l, i) {
          var label = H.tr(l.label), a = h('a', { class: 'btn f', href: l.url, target: '_blank', rel: 'noopener noreferrer' }, label);
          if (!manage) { box.appendChild(a); return; }
          box.appendChild(h('span', { class: 'linkset' }, a, H.button('', 'close', { class: 'linkx', 'data-key': 'lx' + i, 'aria-label': H.t('Retirer le lien « {label} »', { label: label }), title: H.t('Retirer ce lien'),
            onclick: function () { drop(l, label, i); } })));
        });
        if (manage) box.appendChild(H.button(H.t('Ajouter un lien'), 'plus', { 'data-key': 'link-add', onclick: add }));
        section.appendChild(box);
        if (key && !H.focus.key(section, key, true) && manage) H.focus.key(section, 'link-add', true);
      }
      function done(reply, message, focusKey) { info.links = reply.links || []; draw(focusKey); H.toast(message); }
      function add() {
        H.prompt(H.t('Ajouter un lien'), '', H.t('Ajouter'), function (url) {
          H.api('/api/artist/' + lib + '/' + id + '/links', { url: url }).then(function (reply) { done(reply, H.t('Lien ajouté'), 'link-add'); }).catch(fail);
        }, { maxlength: 2000, placeholder: 'https://' });
      }
      function drop(l, label, i) {
        H.confirm({ title: H.t('Retirer le lien « {label} » ?', { label: label }), lead: [H.t('Pour le remettre, ajoute la même adresse')], ok: H.t('Retirer le lien'), danger: true, done: function () {
          H.api('/api/artist/' + lib + '/' + id + '/links/remove', { url: l.url }).then(function (reply) {
            done(reply, H.t('Lien retiré. Pour le remettre, ajoute la même adresse.'), (reply.links || []).length ? 'lx' + Math.min(i, reply.links.length - 1) : 'link-add');
          }).catch(fail);
        } });
      }
      draw();
      return section;
    }
    function noSheetNote(info) {
      if (info) return null;
      return h('p', { class: 'muted' }, H.isAdmin() ? H.t('Pas encore de fiche : lance « Fiches artistes » dans Administration > Médiathèque pour récupérer le résumé, les membres et les liens.') : H.t('Pas encore de fiche pour cet artiste.'));
    }
    function artistBody(d, info) {
      var body = h('div', { class: 'body' });
      [albumsSection(d), collaborationsSection(d)].concat(memberSections(info), [linksSection(info), noSheetNote(info)]).forEach(function (node) { if (node) body.appendChild(node); });
      return body;
    }
    function render() {
      var d = data, info = d.info || null;
      var focusKey = document.activeElement && el.contains(document.activeElement) ? document.activeElement.getAttribute('data-key') : null;
      H.clear(el);
      el.appendChild(picker);
      el.appendChild(artistHero(d, artistInfo(d, info)));
      el.appendChild(artistBody(d, info));
      H.audio.mark();
      if (!H.focus.shown(el)) return;          // une réponse tardive : la page a été quittée
      if (focusKey) H.focus.key(el, focusKey); else H.focus.first();
    }
    load();
    return { el: el, nav: '#/l/' + lib, lib: lib, refresh: load };
  });

  // --- Playlists : une playlist --------------------------------------------------------
  H.route(/^\/playlist\/(\w+)$/, function (m) {
    var pid = m[1], lib = M.libId(), data = null;
    var el = h('section', { class: 'detail playlist', 'data-lib': lib });
    function load() {
      return H.api('/api/playlist/' + pid).then(function (d) { data = d; render(); }).catch(function (e) {
        H.clear(el).appendChild(h('div', { class: 'blank' }, h('h1', null, H.t('Playlist introuvable')), h('p', null, e.message), h('a', { class: 'btn f', href: '#/playlists', 'data-autofocus': '1' }, H.t('Toutes les playlists'))));
      });
    }
    function edit(action, body, focus) { return H.api('/api/playlist/' + pid + '/' + action, body).then(function (d) { data = d; render(focus); }).catch(fail); }
    function tracks() { return data.tracks.map(function (t) { return { id: t.id, title: t.title, artist: t.artist, album: t.album, item: t.item, duration: t.duration }; }); }
    function render(focusKey) {
      var d = data, list = tracks();
      focusKey = focusKey || (document.activeElement && el.contains(document.activeElement) ? document.activeElement.getAttribute('data-key') : null);
      H.clear(el);
      var meta = [H.plural(d.count, 'piste'), d.duration ? H.dur(d.duration) : ''].filter(Boolean).join(' · ');
      var info = h('div', { class: 'info' }, h('h1', null, d.name), h('p', { class: 'meta' }, meta));
      if (d.missing) info.appendChild(h('p', { class: 'muted' }, d.missing > 1 ? H.t('{n} pistes introuvables (fichier déplacé ou supprimé).', { n: d.missing }) : H.t('{n} piste introuvable (fichier déplacé ou supprimé).', { n: d.missing })));
      var hear = canHear();
      var actions = h('div', { class: 'actions' },
        hear ? H.button(H.t('Lire'), 'play', { class: 'primary', 'data-autofocus': '1', disabled: !list.length, onclick: function () { H.audio.play(list, 0); } }) : null,
        hear ? H.button(H.t('Aléatoire'), 'shuffle', { disabled: !list.length, onclick: function () { H.audio.play(list, 0, true); } }) : null,
        hear ? H.button(H.t('Jouer ensuite'), null, { disabled: !list.length, onclick: function () { queueTracks(list, 'next', d.name); } }) : null,
        H.button(H.t('Renommer'), 'edit', { onclick: function () { H.prompt(H.t('Renommer la playlist'), d.name, H.t('Renommer'), function (name) { edit('rename', { name: name }); }); } }),
        H.button(H.t('Supprimer'), 'trash', { onclick: function () {
          H.confirm({ title: H.t('Supprimer « {name} » ?', { name: d.name }), ok: H.t('Supprimer la playlist'), danger: true, done: function () {
            H.api('/api/playlist/' + pid + '/delete', {}).then(function () { H.toast(H.t('Playlist supprimée')); H.go('#/playlists', true); }).catch(fail);
          } });
        } }));
      info.appendChild(actions);
      var hero = h('div', { class: 'hero' }, h('div', { class: 'hero-bg', style: d.covers[0] ? 'background-image:url(/img/item/' + d.covers[0] + '?w=300)' : '' }), h('div', { class: 'hero-in' }, mosaic(d), info));
      el.appendChild(hero);
      var body = h('div', { class: 'body' });
      if (!list.length) body.appendChild(h('div', { class: 'blank' }, h('h2', null, H.t('Cette playlist est vide')), h('p', null, H.t('Ajoute des pistes depuis un album : bouton ⋯ d’une piste, ou « Playlist » en haut de l’album.'))));
      else {
        var box = h('div', { class: 'tracks' });
        list.forEach(function (t, i) {
          var tools = [];
          if (i > 0) tools.push({ label: H.t('Monter'), value: 'up', run: function () { edit('move', { from: i, to: i - 1 }, 'p' + (i - 1)); } });
          if (i < list.length - 1) tools.push({ label: H.t('Descendre'), value: 'down', run: function () { edit('move', { from: i, to: i + 1 }, 'p' + (i + 1)); } });
          tools.push({ label: H.t('Retirer de la playlist'), value: 'remove', run: function () { edit('remove', { index: i }, 'p' + Math.min(i, list.length - 2)); } });
          box.appendChild(h('div', { class: 'trkwrap' },
            h('button', { class: 'trk f', 'data-key': 'p' + i, 'data-track': t.id, onclick: function () { H.audio.play(list, i); } },
              h('span', { class: 'no' }, i + 1), h('span', { class: 'ti' }, h('b', null, t.title), h('small', null, [t.artist, t.album].filter(Boolean).join(' · '))), h('span', { class: 'du' }, t.duration ? H.time(t.duration) : '')),
            H.button('', 'more', { class: 'trkmore', 'aria-label': H.t('Actions de la piste'), 'data-key': 'pm' + i, onclick: function () { M.trackMenu(t, tools); } })));
        });
        body.appendChild(box);
      }
      el.appendChild(body);
      H.audio.mark();
      if (!H.focus.shown(el)) return;          // une réponse tardive : la page a été quittée
      if (focusKey) H.focus.key(el, focusKey); else H.focus.first();
    }
    load();
    return { el: el, nav: '#/l/' + lib, lib: lib, refresh: load };
  });
})();
