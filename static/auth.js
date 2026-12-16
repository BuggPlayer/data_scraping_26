// Same-origin fetches: attach the CSRF token for signed-in sessions, and send people to the
// login page when their session has ended. (Scripts can still use the X-API-Key header.)
(function () {
  const origFetch = window.fetch;
  const csrf = () => { const m = document.querySelector('meta[name=csrf]'); return m ? m.content : ''; };
  window.fetch = async function (url, opts) {
    opts = Object.assign({}, opts);
    const sameOrigin = typeof url === 'string' && url.startsWith('/');
    if (sameOrigin && csrf()) opts.headers = Object.assign({}, opts.headers, { 'X-CSRF-Token': csrf() });
    const res = await origFetch(url, opts);
    if (sameOrigin && res.status === 401 && !location.pathname.startsWith('/login')) {
      location = '/login?next=' + encodeURIComponent(location.pathname + location.search);
    }
    return res;
  };
})();
