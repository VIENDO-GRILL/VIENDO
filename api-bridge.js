(function () {
  const apiBase = String(window.VIENDO_API_BASE_URL || '').replace(/\/+$/, '');
  const originalFetch = window.fetch.bind(window);

  window.apiUrl = function (path) {
    const normalizedPath = String(path || '').startsWith('/')
      ? String(path)
      : `/${path}`;
    return apiBase ? `${apiBase}${normalizedPath}` : normalizedPath;
  };

  window.fetch = async function (input, init) {
    const options = init || {};
    const inputUrl = typeof input === 'string' ? input : input.url;
    const requestUrl = new URL(inputUrl, window.location.href);
    const isApiRequest =
      requestUrl.origin === window.location.origin &&
      (requestUrl.pathname.startsWith('/api/') || requestUrl.pathname === '/send-telegram');

    if (!isApiRequest || !apiBase) {
      const response = await originalFetch(input, init);
      if (isApiRequest) await captureAdminToken(requestUrl.pathname, response);
      return response;
    }

    const headers = new Headers(input instanceof Request ? input.headers : undefined);
    new Headers(options.headers || {}).forEach((value, key) => headers.set(key, value));
    const token = sessionStorage.getItem('viendo-admin-token');
    if (token) headers.set('Authorization', `Bearer ${token}`);

    const target = `${apiBase}${requestUrl.pathname}${requestUrl.search}`;
    const response = await originalFetch(target, {
      ...options,
      headers,
      credentials: 'omit',
    });
    await captureAdminToken(requestUrl.pathname, response);
    return response;
  };

  async function captureAdminToken(path, response) {
    if (path === '/api/admin/logout') {
      sessionStorage.removeItem('viendo-admin-token');
      return;
    }
    if (path !== '/api/admin/login' || !response.ok) return;
    try {
      const result = await response.clone().json();
      if (typeof result.token === 'string' && result.token) {
        sessionStorage.setItem('viendo-admin-token', result.token);
      }
    } catch (_) {
      // Keep login errors visible to the existing admin form.
    }
  }
})();
