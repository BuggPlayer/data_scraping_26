// Adds the X-API-Key header to every same-origin fetch; prompts once on 401.
(function () {
  const origFetch = window.fetch;
  const getKey = () => { try { return localStorage.getItem('leadgen_api_key') || ''; } catch (e) { return ''; } };
  window.fetch = async function (url, opts) {
    opts = opts || {};
    const sameOrigin = typeof url === 'string' && url.startsWith('/');
    if (sameOrigin && getKey()) {
      opts.headers = Object.assign({}, opts.headers, { 'X-API-Key': getKey() });
    }
    let res = await origFetch(url, opts);
    if (sameOrigin && res.status === 401) {
      const k = prompt('API key required (API_KEY from the server .env):');
      if (k) {
        try { localStorage.setItem('leadgen_api_key', k); } catch (e) {}
        opts.headers = Object.assign({}, opts.headers, { 'X-API-Key': k });
        res = await origFetch(url, opts);
      }
    }
    return res;
  };
})();
