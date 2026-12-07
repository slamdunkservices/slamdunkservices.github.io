/* Data store: cart, checkout and downloads for the static /data/ pages.
 *
 * The site is static; the only server is the small function in _store/fulfillment/main.py.
 * Its URL arrives in <meta name="sdb-store-api">, and the price list in
 * <script type="application/json" id="sdb-store-prices">, both written by _scripts/store/build.py.
 *
 *   any /data/ page     "Add" buttons ([data-store-add]) put {league, dataset, season} in the cart
 *   /data/cart.html     the cart, with the total and the Stripe checkout button
 *   /data/open.html     where Stripe sends a buyer back (?session_id=cs_...) and where a library link
 *                       points (#t=<token>): keeps the secret, goes on to one of the two pages below
 *   /data/thanks.html   trades the paid checkout for a library token
 *   /data/library.html  lists the files the token unlocks and downloads them
 *   recover form        email + receipt number -> the same token
 *
 * Prices shown here are for display. The server prices the cart again from Stripe at checkout,
 * so editing this page changes nothing a buyer pays.
 *
 * Where the secrets go. The checkout reference and the library token arrive in the URL of
 * data/open.html, a bare page with no analytics on it, which moves them to sessionStorage and loads the
 * real page with a clean address. So neither reaches analytics or stays in the history list. (A link
 * that lands on thanks.html or library.html directly still works: the URL is cleaned here.) The token is kept
 * in localStorage and sent to the server only as an Authorization header, never in a URL. A browser
 * that already holds a token sends it along when it claims or recovers another purchase, and the server
 * answers with one token for both.
 */
(function () {
  'use strict';

  var apiMeta = document.querySelector('meta[name="sdb-store-api"]');
  var API = apiMeta ? apiMeta.content.replace(/\/+$/, '') : '';
  var pricesNode = document.getElementById('sdb-store-prices');
  var STORE = {};
  try { STORE = pricesNode ? JSON.parse(pricesNode.textContent) : {}; } catch (e) { STORE = {}; }
  var TOKEN_KEY = 'sdb_store_token';
  var CART_KEY = 'sdb_store_cart';
  var SESSION_KEY = 'sdb_store_session';        // set by data/open.html
  var LINK_TOKEN_KEY = 'sdb_store_link_token';  // set by data/open.html
  var root = document.querySelector('[data-store-view]');
  var view = root ? root.getAttribute('data-store-view') : '';

  // ---------- small helpers ----------

  function el(tag, attrs, children) {
    var node = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      if (k === 'text') node.textContent = attrs[k];
      else node.setAttribute(k, attrs[k]);
    });
    (children || []).forEach(function (c) { if (c) node.appendChild(c); });
    return node;
  }

  function read(key, fallback) {
    try { return JSON.parse(window.localStorage.getItem(key)) || fallback; } catch (e) { return fallback; }
  }

  function write(key, value) {
    try { window.localStorage.setItem(key, JSON.stringify(value)); return true; } catch (e) { return false; /* private mode */ }
  }

  // One-time values data/open.html moved out of the URL. If the buyer did not come through it (or
  // storage is blocked), read them from the URL here and clean the URL now.
  function fromUrl(key, pick, strip) {
    var value = '';
    try { value = window.sessionStorage.getItem(key) || ''; } catch (e) { /* storage blocked */ }
    if (value) return value;
    try {
      var url = new URL(window.location.href);
      value = pick(url) || '';
      if (value) {
        strip(url);
        window.history.replaceState(null, '', url.pathname + url.search + url.hash);
      }
    } catch (e) { /* very old browser: nothing to clean */ }
    return value;
  }

  function forget(key) {
    try { window.sessionStorage.removeItem(key); } catch (e) { /* storage blocked */ }
  }

  function post(body, token) {
    var headers = { 'Content-Type': 'application/json' };
    if (token) headers.Authorization = 'Bearer ' + token;
    return { method: 'POST', headers: headers, body: JSON.stringify(body) };
  }

  // The link a buyer keeps. The token rides in the fragment, which browsers never send to a server.
  function libraryLink(token) {
    return pageUrl('open.html#t=' + token);
  }

  // Keep the token on this device. Returns where to send the buyer: the plain library page when the
  // token was stored, the full link when storage is blocked.
  function keep(token) {
    return write(TOKEN_KEY, token) ? pageUrl('library.html') : libraryLink(token);
  }

  function status(message, kind) {
    var box = root && root.querySelector('[data-store-status]');
    if (!box) return;
    box.textContent = message;
    box.className = 'store-status' + (kind ? ' store-status-' + kind : '');
    box.hidden = !message;
  }

  function call(path, options) {
    if (!API) {
      return Promise.reject(new Error('Checkout and downloads are not switched on yet. Email us and we will sort you out by hand.'));
    }
    return fetch(API + path, options).then(function (res) {
      return res.json().catch(function () { return {}; }).then(function (body) {
        if (!res.ok) throw new Error(body.error || 'Something went wrong. Try again in a minute.');
        return body;
      });
    });
  }

  function money(dollars) {
    return '$' + Number(dollars).toLocaleString('en-US');
  }

  function size(bytes) {
    if (bytes >= 1048576) return (bytes / 1048576).toFixed(1) + ' MB';
    if (bytes >= 1024) return Math.round(bytes / 1024) + ' KB';
    return bytes + ' B';
  }

  function pageUrl(name) {
    return new URL(name, window.location.href).toString();
  }

  // ---------- prices ----------

  function league(code) { return STORE[code] || null; }

  function datasetName(item) {
    var lg = league(item.league);
    if (item.season === 'archive') return 'Complete archive';
    if (item.dataset === 'all') return 'Complete set';
    return (lg && lg.names && lg.names[item.dataset]) || item.dataset.replace(/-/g, ' ');
  }

  function seasonLabel(item) {
    var lg = league(item.league);
    if (item.season === 'archive') return 'every completed season';
    return item.season + (lg && lg.current === item.season ? ' season pass' : '');
  }

  function priceOf(item) {
    var lg = league(item.league);
    if (!lg) return null;
    if (item.season === 'archive') return lg.archive == null ? null : lg.archive;
    var row = lg.prices[item.dataset];
    if (!row) return null;
    return lg.current === item.season ? row.pass : row.season;
  }

  // ---------- cart ----------

  function same(a, b) {
    return a.league === b.league && a.dataset === b.dataset && a.season === b.season;
  }

  function cart() {
    return read(CART_KEY, []).filter(function (i) {
      return i && i.league && i.dataset && i.season && priceOf(i) != null;
    });
  }

  function inCart(item) {
    return cart().some(function (i) { return same(i, item); });
  }

  function setCart(items) {
    write(CART_KEY, items);
    paintButtons();
    paintBar();
    if (view === 'cart') paintCart();
  }

  function toggle(item) {
    var items = cart();
    if (inCart(item)) {
      items = items.filter(function (i) { return !same(i, item); });
    } else {
      items.push(item);
      if (window.gtag) {
        window.gtag('event', 'data_add_to_cart', { item_id: [item.league, item.dataset, item.season].join('/') });
      }
    }
    setCart(items);
  }

  function total(items) {
    return items.reduce(function (sum, i) { return sum + priceOf(i); }, 0);
  }

  function itemOf(button) {
    return {
      league: button.getAttribute('data-league'),
      dataset: button.getAttribute('data-dataset'),
      season: button.getAttribute('data-season')
    };
  }

  function paintButtons() {
    Array.prototype.forEach.call(document.querySelectorAll('[data-store-add]'), function (button) {
      var on = inCart(itemOf(button));
      button.textContent = on ? 'In cart' : (button.getAttribute('data-label') || 'Add');
      button.classList.toggle('is-in-cart', on);
      button.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
  }

  function paintBar() {
    var bar = document.querySelector('.store-cartbar');
    var items = cart();
    if (!items.length || view === 'cart') {
      if (bar) bar.remove();
      return;
    }
    if (!bar) {
      bar = el('div', { class: 'store-cartbar', role: 'status' });
      document.body.appendChild(bar);
    }
    bar.textContent = '';
    bar.appendChild(el('span', { text: items.length + (items.length === 1 ? ' file set' : ' file sets') + ' · ' + money(total(items)) }));
    bar.appendChild(el('a', { class: 'btn btn-primary btn-sm', href: pageUrl(bar.getAttribute('data-cart') || cartHref()), text: 'View cart' }));
  }

  function cartHref() {
    var link = document.querySelector('[data-store-cart-link]');
    return link ? link.getAttribute('href') : 'cart.html';
  }

  // Cheaper ways to buy what is already in the cart: the league's complete set for a season.
  function suggestions(items) {
    var out = [];
    var groups = {};
    items.forEach(function (i) {
      if (i.dataset === 'all' || i.season === 'archive') return;
      var key = i.league + '|' + i.season;
      (groups[key] = groups[key] || []).push(i);
    });
    Object.keys(groups).forEach(function (key) {
      var parts = key.split('|');
      var bundle = { league: parts[0], dataset: 'all', season: parts[1] };
      var bundlePrice = priceOf(bundle);
      var sum = total(groups[key]);
      if (bundlePrice != null && groups[key].length > 1 && sum > bundlePrice) {
        out.push({ bundle: bundle, replaces: groups[key], saves: sum - bundlePrice });
      }
    });
    return out;
  }

  function paintCart() {
    var list = root.querySelector('[data-store-cart]');
    var foot = root.querySelector('[data-store-cart-foot]');
    var items = cart();
    list.textContent = '';
    foot.textContent = '';
    if (!items.length) {
      list.appendChild(el('p', { class: 'store-empty', text: 'Nothing in the cart yet.' }));
      return;
    }
    var rows = items.map(function (item) {
      var remove = el('button', { type: 'button', class: 'btn btn-link btn-sm store-remove', text: 'Remove' });
      remove.addEventListener('click', function () { toggle(item); });
      return el('tr', {}, [
        el('td', { text: (league(item.league).name || item.league.toUpperCase()) + ' ' + datasetName(item) }),
        el('td', { text: seasonLabel(item) }),
        el('td', { class: 'num', text: money(priceOf(item)) }),
        el('td', { class: 'num' }, [remove])
      ]);
    });
    list.appendChild(el('table', { class: 'table store-table' }, [
      el('thead', {}, [el('tr', {}, [
        el('th', { text: 'Files' }), el('th', { text: 'Season' }),
        el('th', { class: 'num', text: 'Price' }), el('th', {})
      ])]),
      el('tbody', {}, rows),
      el('tfoot', {}, [el('tr', {}, [
        el('th', { colspan: '2', text: 'Total, one-time' }),
        el('th', { class: 'num', text: money(total(items)) }), el('th', {})
      ])])
    ]));

    suggestions(items).forEach(function (s) {
      var lg = league(s.bundle.league);
      var swap = el('button', { type: 'button', class: 'btn btn-outline-primary btn-sm', text: 'Switch to the complete set' });
      swap.addEventListener('click', function () {
        var kept = cart().filter(function (i) {
          return !s.replaces.some(function (r) { return same(r, i); });
        });
        kept.push(s.bundle);
        setCart(kept);
      });
      list.appendChild(el('p', { class: 'store-hint' }, [
        el('span', {
          text: 'The ' + lg.name + ' ' + s.bundle.season + ' complete set is ' + money(priceOf(s.bundle)) +
            ' and includes all of these, plus the rest. That is ' + money(s.saves) + ' less. '
        }),
        swap
      ]));
    });

    var pay = el('button', { type: 'button', class: 'btn btn-primary btn-lg', text: 'Check out · ' + money(total(items)) });
    pay.addEventListener('click', function () {
      pay.disabled = true;
      status('Opening secure checkout…');
      call('/checkout', post({ items: items })).then(function (body) {
        if (window.gtag) window.gtag('event', 'data_begin_checkout', { value: total(items), currency: 'USD' });
        window.location.href = body.url;
      }).catch(function (err) {
        pay.disabled = false;
        status(err.message, 'warn');
      });
    });
    foot.appendChild(pay);
  }

  // ---------- thanks: checkout -> token ----------

  function showClaimed(token, href) {
    var done = root.querySelector('[data-store-claimed]');
    if (done) done.hidden = false;
    var link = root.querySelector('[data-store-library-link]');
    if (link) link.href = href;
    var field = root.querySelector('[data-store-keep]');
    if (field) field.value = libraryLink(token);
  }

  function thanks() {
    var session = fromUrl(SESSION_KEY,
      function (url) { return url.searchParams.get('session_id'); },
      function (url) { url.searchParams.delete('session_id'); });
    var had = read(TOKEN_KEY, '');
    if (!session) {
      if (had) {            // this page reloaded after the purchase was already confirmed here
        status('');
        showClaimed(had, pageUrl('library.html'));
        return;
      }
      status('No checkout reference on this page. If you just paid, use the link Stripe sent you back with, or recover your library below.', 'warn');
      return;
    }
    status('Confirming your purchase…');
    call('/claim', post({ session_id: session }, had)).then(function (body) {
      forget(SESSION_KEY);
      var href = keep(body.token);
      write(CART_KEY, []);
      status('');
      showClaimed(body.token, href);
      if (window.gtag) window.gtag('event', 'data_purchase_claimed');
    }).catch(function (err) { status(err.message, 'warn'); });
  }

  // ---------- library: token -> files ----------

  function download(token, file, button) {
    button.disabled = true;
    call('/download', post({ f: file.path }, token)).then(function (body) {
      button.disabled = false;
      status('');
      window.location.href = body.url;   // a signed URL that answers as an attachment: the page stays put
    }).catch(function (err) {
      button.disabled = false;
      status(err.message, 'warn');
    });
  }

  function paintFiles(token, body) {
    var list = root.querySelector('[data-store-files]');
    list.textContent = '';
    var link = root.querySelector('[data-store-link]');
    if (link) link.hidden = false;
    var field = root.querySelector('[data-store-keep]');
    if (field) field.value = libraryLink(token);
    if (!body.files.length) {
      status('Your purchase is confirmed and its files are not posted yet. In-season files appear after the next morning build. Nothing after a full day? Email us.', 'warn');
      return;
    }
    status('');
    var groups = {};
    body.files.forEach(function (f) {
      var key = f.league.toUpperCase() + ' ' + f.season;
      (groups[key] = groups[key] || []).push(f);
    });
    Object.keys(groups).sort().reverse().forEach(function (key) {
      var rows = groups[key].map(function (f) {
        var get = el('button', { type: 'button', class: 'btn btn-link p-0 store-file', text: f.name });
        get.addEventListener('click', function () { download(token, f, get); });
        return el('tr', {}, [
          el('td', {}, [get]),
          el('td', { text: f.dataset.replace(/-/g, ' ') }),
          el('td', { class: 'num', text: size(f.bytes) }),
          el('td', { text: f.updated ? f.updated.slice(0, 10) : '' })
        ]);
      });
      list.appendChild(el('h2', { text: key }));
      list.appendChild(el('table', { class: 'table store-table' }, [
        el('thead', {}, [el('tr', {}, [
          el('th', { text: 'File' }), el('th', { text: 'Dataset' }),
          el('th', { class: 'num', text: 'Size' }), el('th', { text: 'Updated' })
        ])]),
        el('tbody', {}, rows)
      ]));
    });
  }

  function openLibrary(token) {
    call('/library', { headers: { Authorization: 'Bearer ' + token } }).then(function (body) {
      write(TOKEN_KEY, token);
      paintFiles(token, body);
    }).catch(function (err) { status(err.message, 'warn'); });
  }

  function library() {
    var linked = fromUrl(LINK_TOKEN_KEY,
      function (url) { return (url.hash.match(/t=([A-Za-z0-9_.-]+)/) || [])[1]; },
      function (url) { url.hash = ''; });
    forget(LINK_TOKEN_KEY);
    var stored = read(TOKEN_KEY, '');
    if (!linked && !stored) {
      status('No library on this device yet. Open the link from your purchase, or recover it with your receipt below.', 'warn');
      return;
    }
    status('Loading your files…');
    if (linked && stored && linked !== stored) {
      // A link for one purchase opened on a device that already holds another: keep both.
      call('/merge', post({ tokens: [linked, stored] })).then(function (body) {
        openLibrary(body.token);
      }).catch(function () { openLibrary(linked); });
      return;
    }
    openLibrary(linked || stored);
  }

  // ---------- recover: email + receipt -> token ----------

  function wireRecover() {
    var form = document.querySelector('[data-store-recover]');
    if (!form) return;
    form.addEventListener('submit', function (event) {
      event.preventDefault();
      var out = form.querySelector('[data-store-recover-status]');
      out.textContent = 'Checking…';
      call('/recover', post(
        { email: form.elements.email.value, receipt: form.elements.receipt.value },
        read(TOKEN_KEY, '')
      )).then(function (body) {
        var href = keep(body.token);
        if (view !== 'library') {
          window.location.href = href;
          return;
        }
        // Already on the library page. A changed fragment alone does not reload it, so reload either way.
        if (href !== pageUrl('library.html')) window.location.href = href;
        window.location.reload();
      }).catch(function (err) { out.textContent = err.message; });
    });
  }

  // ---------- wire up ----------

  document.addEventListener('click', function (event) {
    var button = event.target.closest && event.target.closest('[data-store-add]');
    if (!button) return;
    event.preventDefault();
    toggle(itemOf(button));
  });

  paintButtons();
  paintBar();
  if (view === 'cart') paintCart();
  if (view === 'thanks') thanks();
  if (view === 'library') library();
  wireRecover();
  window.addEventListener('storage', function (event) {
    if (event.key === CART_KEY) { paintButtons(); paintBar(); if (view === 'cart') paintCart(); }
  });
})();
