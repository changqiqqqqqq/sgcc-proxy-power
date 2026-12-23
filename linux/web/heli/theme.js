(function (global) {
  const THEME_KEY = 'heali-theme';
  const LEGACY_THEME_KEY = 'compute-power-visual-theme';
  const TOKEN_KEY = 'sgccAdminToken';

  function loadInitialTheme() {
    const saved = localStorage.getItem(THEME_KEY) || localStorage.getItem(LEGACY_THEME_KEY);
    if (saved === 'light' || saved === 'dark') return saved;
    return 'light';
  }

  function persistTheme(mode) {
    document.documentElement.dataset.theme = mode;
    localStorage.setItem(THEME_KEY, mode);
    localStorage.setItem(LEGACY_THEME_KEY, mode);
  }

  function getAdminToken() {
    return (sessionStorage.getItem(TOKEN_KEY) || '').trim();
  }

  function setAdminToken(token) {
    sessionStorage.setItem(TOKEN_KEY, (token || '').trim());
  }

  async function apiFetch(path, options) {
    const opt = Object.assign({}, options || {});
    const headers = Object.assign({}, opt.headers || {});
    const token = getAdminToken();
    if (token) headers['X-Admin-Token'] = token;
    const response = await fetch(path, Object.assign({}, opt, { headers }));
    const payload = await response.json().catch(function () {
      return { ok: false, message: '服务器返回无效数据' };
    });
    if (!response.ok || (payload && payload.ok === false && payload.message)) {
      throw new Error(payload.detail || payload.message || ('HTTP ' + response.status));
    }
    return payload;
  }

  function getAppTheme(mode) {
    const dark = mode === 'dark';
    return {
      algorithm: dark ? antd.theme.darkAlgorithm : antd.theme.defaultAlgorithm,
      token: {
        colorPrimary: dark ? '#FF6A1A' : '#E85212',
        colorInfo: dark ? '#2DD4BF' : '#0F8B7B',
        colorSuccess: dark ? '#2DD4BF' : '#0F8B7B',
        colorWarning: '#f59e0b',
        colorError: '#f05252',
        colorText: dark ? '#F6F2EF' : '#243238',
        colorTextSecondary: dark ? '#A8B1B5' : '#66767C',
        colorBgBase: dark ? '#070B18' : '#F5F7F8',
        colorBgLayout: dark ? '#070B18' : '#F5F7F8',
        colorBgContainer: dark ? '#111629' : '#FFFFFF',
        colorBgElevated: dark ? '#171D33' : '#FFFFFF',
        colorBorder: dark ? '#2A324D' : '#CBD7D9',
        colorBorderSecondary: dark ? '#222A42' : '#E2E9EA',
        borderRadius: 7,
        borderRadiusLG: 10,
        fontSize: 14,
        controlHeight: 36,
        wireframe: false,
      },
      components: {
        Button: { controlHeight: 36, fontWeight: 600, primaryShadow: 'none' },
        Card: { headerFontSize: 15, paddingLG: 20 },
        Table: {
          headerBg: dark ? '#171D33' : '#EEF3F3',
          headerColor: dark ? '#DCE4E6' : '#34474E',
          headerSplitColor: dark ? '#2A324D' : '#D8E2E3',
          cellPaddingBlockSM: 10,
        },
        Form: { itemMarginBottom: 18, labelColor: dark ? '#B6C0C4' : '#51656C' },
        Menu: { itemBorderRadius: 8 },
      },
    };
  }

  global.HeliShared = {
    loadInitialTheme,
    persistTheme,
    getAdminToken,
    setAdminToken,
    apiFetch,
    getAppTheme,
  };
})(window);
