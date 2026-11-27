/*
 * Secure Browser runtime shim.
 * Injected as the first script of every proxied page. It keeps requests that a
 * page builds at runtime (fetch, XHR, dynamically added images/scripts, links,
 * forms, WebSockets, workers, history changes) inside the proxy tunnel, and
 * blocks WebRTC so the visitor's real IP can't leak.
 */
(function () {
  'use strict';
  if (window.__omniVpnShim) return;
  window.__omniVpnShim = true;

  var HOST = location.protocol + '//' + location.host;
  var WS_HOST = (location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host;
  var PREFIX_RE = /^\/vpn\/s\/([^\/]+)\/(.*)$/;
  var first = location.pathname.match(PREFIX_RE);
  if (!first) return;
  var TOKEN = first[1];
  var PREFIX = '/vpn/s/' + TOKEN + '/';
  var SKIP = /^\s*(data:|blob:|javascript:|about:|mailto:|tel:|sms:|#)/i;

  function fixScheme(u) {
    return u.replace(/^(https?|wss?):\/+/i, function (_, s) { return s.toLowerCase() + '://'; });
  }

  function unproxify(u) {
    if (!u) return null;
    var i = u.indexOf(PREFIX);
    if (i === -1) {
      var m = u.match(/\/vpn\/s\/[^\/]+\/(.*)$/);
      return m ? fixScheme(m[1]) : null;
    }
    return fixScheme(u.slice(i + PREFIX.length));
  }

  function currentUrl() {
    var m = location.pathname.match(PREFIX_RE);
    return m ? fixScheme(m[2]) + location.search + location.hash : null;
  }

  function baseUrl() {
    return unproxify(document.baseURI) || currentUrl();
  }

  function absolute(u) {
    var s = String(u).trim();
    // A root-relative URL the browser already resolved against our origin
    if (s.indexOf(HOST + '/') === 0 && s.indexOf(HOST + '/vpn/') !== 0) s = s.slice(HOST.length);
    return new URL(s, baseUrl()).href;
  }

  function proxify(u) {
    if (u == null || u === '') return u;
    if (typeof u !== 'string') u = String(u);
    if (SKIP.test(u)) return u;
    if (u.indexOf(PREFIX) === 0 || u.indexOf(HOST + PREFIX) === 0 || u.indexOf('/vpn/') === 0 ||
        u.indexOf(HOST + '/vpn/') === 0) return u;
    var abs;
    try { abs = absolute(u); } catch (e) { return u; }
    if (!/^https?:/i.test(abs)) return u;
    return PREFIX + abs;
  }

  function proxifySrcset(v) {
    if (!v) return v;
    return String(v).split(',').map(function (c) {
      var p = c.trim().split(/\s+/);
      if (p[0]) p[0] = proxify(p[0]);
      return p.join(' ');
    }).join(', ');
  }

  window.__omniVpn = { proxify: proxify, unproxify: unproxify, currentUrl: currentUrl };

  // ---- Network APIs ------------------------------------------------------
  var nativeFetch = window.fetch;
  if (nativeFetch) {
    window.fetch = function (input, init) {
      try {
        if (typeof input === 'string' || input instanceof URL) {
          input = proxify(String(input));
        } else if (input && input.url) {
          var nu = proxify(input.url);
          if (nu !== input.url) input = new Request(nu, input);
        }
      } catch (e) {}
      return nativeFetch.call(this, input, init);
    };
  }

  var xhrOpen = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function (method, url) {
    var args = Array.prototype.slice.call(arguments);
    args[1] = proxify(url);
    return xhrOpen.apply(this, args);
  };

  if (navigator.sendBeacon) {
    var beacon = navigator.sendBeacon.bind(navigator);
    navigator.sendBeacon = function (url, data) { return beacon(proxify(url), data); };
  }

  if (window.EventSource) {
    var NativeES = window.EventSource;
    window.EventSource = function (url, cfg) { return new NativeES(proxify(url), cfg); };
    window.EventSource.prototype = NativeES.prototype;
  }

  if (window.WebSocket) {
    var NativeWS = window.WebSocket;
    var WrappedWS = function (url, protocols) {
      var target;
      try {
        target = new URL(String(url), baseUrl().replace(/^http/, 'ws')).href;
      } catch (e) { target = String(url); }
      if (target.indexOf(WS_HOST + '/vpn/') !== 0) {
        target = WS_HOST + '/vpn/ws/' + TOKEN + '/' + target;
      }
      return protocols !== undefined ? new NativeWS(target, protocols) : new NativeWS(target);
    };
    WrappedWS.prototype = NativeWS.prototype;
    ['CONNECTING', 'OPEN', 'CLOSING', 'CLOSED'].forEach(function (k) { WrappedWS[k] = NativeWS[k]; });
    window.WebSocket = WrappedWS;
  }

  ['Worker', 'SharedWorker'].forEach(function (name) {
    var Native = window[name];
    if (!Native) return;
    var Wrapped = function (url, opts) { return new Native(proxify(url), opts); };
    Wrapped.prototype = Native.prototype;
    window[name] = Wrapped;
  });

  // Service workers would bypass the proxy entirely
  try {
    if (navigator.serviceWorker) {
      navigator.serviceWorker.register = function () {
        return Promise.reject(new Error('Service workers are disabled in the Secure Browser'));
      };
    }
  } catch (e) {}

  // ---- WebRTC leak protection -------------------------------------------
  ['RTCPeerConnection', 'webkitRTCPeerConnection', 'mozRTCPeerConnection', 'RTCDataChannel'].forEach(function (k) {
    try { Object.defineProperty(window, k, { value: undefined, configurable: false, writable: false }); } catch (e) {}
  });

  // ---- Navigation --------------------------------------------------------
  window.open = function (url) {
    if (url) location.href = proxify(url);
    return window;
  };

  ['pushState', 'replaceState'].forEach(function (fn) {
    var native = history[fn];
    history[fn] = function (state, title, url) {
      var r = native.call(this, state, title, url != null ? proxify(url) : url);
      notifyParent();
      return r;
    };
  });

  // ---- DOM: attributes & properties -------------------------------------
  var URL_ATTRS = { src: 1, href: 1, action: 1, formaction: 1, poster: 1, data: 1, background: 1 };
  var SRCSET_ATTRS = { srcset: 1, imagesrcset: 1 };

  var nativeSetAttr = Element.prototype.setAttribute;
  Element.prototype.setAttribute = function (name, value) {
    var n = String(name).toLowerCase();
    if (URL_ATTRS[n] && !(this instanceof SVGElement && n === 'href' && String(value).charAt(0) === '#')) {
      value = proxify(value);
    } else if (SRCSET_ATTRS[n]) {
      value = proxifySrcset(value);
    }
    return nativeSetAttr.call(this, name, value);
  };

  function hookProp(Ctor, prop, fn) {
    if (!Ctor || !Ctor.prototype) return;
    var d = Object.getOwnPropertyDescriptor(Ctor.prototype, prop);
    if (!d || !d.set) return;
    Object.defineProperty(Ctor.prototype, prop, {
      configurable: true,
      enumerable: d.enumerable,
      get: d.get,
      set: function (v) { return d.set.call(this, (fn || proxify)(v)); }
    });
  }

  [
    [window.HTMLImageElement, 'src'], [window.HTMLScriptElement, 'src'], [window.HTMLLinkElement, 'href'],
    [window.HTMLIFrameElement, 'src'], [window.HTMLMediaElement, 'src'], [window.HTMLSourceElement, 'src'],
    [window.HTMLTrackElement, 'src'], [window.HTMLEmbedElement, 'src'], [window.HTMLObjectElement, 'data'],
    [window.HTMLFormElement, 'action'], [window.HTMLAnchorElement, 'href'], [window.HTMLAreaElement, 'href'],
    [window.HTMLVideoElement, 'poster'], [window.HTMLInputElement, 'src'], [window.HTMLButtonElement, 'formAction']
  ].forEach(function (p) { hookProp(p[0], p[1]); });
  hookProp(window.HTMLImageElement, 'srcset', proxifySrcset);
  hookProp(window.HTMLSourceElement, 'srcset', proxifySrcset);

  // Elements inserted via innerHTML etc. bypass the setters - fix them up as they arrive.
  function fixElement(el) {
    if (!el || el.nodeType !== 1) return;
    for (var a in URL_ATTRS) {
      if (el.hasAttribute && el.hasAttribute(a)) {
        var v = el.getAttribute(a);
        if (a === 'href' && el instanceof SVGElement && v.charAt(0) === '#') continue;
        var p = proxify(v);
        if (p !== v) nativeSetAttr.call(el, a, p);
      }
    }
    if (el.hasAttribute && el.hasAttribute('srcset')) {
      var s = el.getAttribute('srcset'), ps = proxifySrcset(s);
      if (ps !== s) nativeSetAttr.call(el, 'srcset', ps);
    }
    if (el.removeAttribute && el.hasAttribute('integrity')) el.removeAttribute('integrity');
  }

  var observer = new MutationObserver(function (records) {
    for (var i = 0; i < records.length; i++) {
      var r = records[i];
      if (r.type === 'attributes') { fixElement(r.target); continue; }
      for (var j = 0; j < r.addedNodes.length; j++) {
        var n = r.addedNodes[j];
        if (n.nodeType !== 1) continue;
        fixElement(n);
        if (n.querySelectorAll) {
          var kids = n.querySelectorAll('[src],[href],[action],[poster],[srcset],[formaction],[data]');
          for (var k = 0; k < kids.length; k++) fixElement(kids[k]);
        }
      }
    }
  });
  observer.observe(document.documentElement || document, {
    childList: true, subtree: true, attributes: true,
    attributeFilter: ['src', 'href', 'action', 'poster', 'srcset', 'formaction', 'data']
  });

  // Last line of defence for clicks and form submissions
  document.addEventListener('click', function (e) {
    var a = e.target && e.target.closest ? e.target.closest('a[href]') : null;
    if (!a) return;
    fixElement(a);
    var t = (a.getAttribute('target') || '').toLowerCase();
    if (t && t !== '_self') a.setAttribute('target', '_self');
  }, true);

  document.addEventListener('submit', function (e) {
    var f = e.target;
    if (!f || !f.getAttribute) return;
    fixElement(f);
    var t = (f.getAttribute('target') || '').toLowerCase();
    if (t && t !== '_self') f.setAttribute('target', '_self');
  }, true);

  // ---- Storage polyfills (the sandboxed page has an opaque origin) -------
  function memoryStorage() {
    var data = {};
    return {
      getItem: function (k) { return Object.prototype.hasOwnProperty.call(data, k) ? data[k] : null; },
      setItem: function (k, v) { data[k] = String(v); },
      removeItem: function (k) { delete data[k]; },
      clear: function () { data = {}; },
      key: function (i) { return Object.keys(data)[i] || null; },
      get length() { return Object.keys(data).length; }
    };
  }
  ['localStorage', 'sessionStorage'].forEach(function (k) {
    try { window[k].getItem('x'); }
    catch (e) {
      try { Object.defineProperty(window, k, { value: memoryStorage(), configurable: true }); } catch (e2) {}
    }
  });

  try { void document.cookie; }
  catch (e) {
    // Server-side cookies are kept in the session's jar; this only serves page scripts.
    var jar = {};
    try {
      Object.defineProperty(document, 'cookie', {
        configurable: true,
        get: function () {
          return Object.keys(jar).map(function (k) { return k + '=' + jar[k]; }).join('; ');
        },
        set: function (v) {
          var pair = String(v).split(';')[0];
          var i = pair.indexOf('=');
          if (i > 0) jar[pair.slice(0, i).trim()] = pair.slice(i + 1).trim();
        }
      });
    } catch (e2) {}
  }

  // ---- Talk to the browser chrome (address bar, title) -------------------
  function notifyParent() {
    // Only the top-level proxied frame reports to the Secure Browser chrome
    if (window.parent === window || window.parent !== window.top) return;
    try {
      window.parent.postMessage({
        __omniVpn: true, type: 'nav', url: currentUrl(), title: document.title || ''
      }, '*');
    } catch (e) {}
  }
  window.addEventListener('popstate', notifyParent);
  window.addEventListener('hashchange', notifyParent);
  document.addEventListener('DOMContentLoaded', notifyParent);
  window.addEventListener('load', notifyParent);
  notifyParent();
})();
