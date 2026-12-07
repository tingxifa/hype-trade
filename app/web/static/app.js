function hypeApp() {
  return {
    auth: {
      checked: false,
      authenticated: false,
      username: "",
      default_password_warning: false,
    },
    viewMode: "",
    envSwitching: false,
    loginModalOpen: false,
    loginForm: {
      username: "admin",
      password: "",
      loading: false,
      error: "",
    },
    pwdForm: {
      new_username: "",
      current_password: "",
      new_password: "",
    },

    tab: "dashboard",
    orderSubTab: "cycles",
    strategyFilter: "ALL",
    dashboardCardFilter: "ALL",
    logLevelFilter: "",
    wsConnected: false,
    ws: null,
    wsReconnectTimer: null,
    equityChart: null,

    summary: {
      trading_mode: "PAPER",
      active_engine_mode: "PAPER",
      is_viewing_active_mode: true,
      account_mode: "PAPER",
      spot_equity: 0,
      paper_initial_balance: null,
      account_equity: 0,
      available_balance: 0,
      total_margin_used: 0,
      margin_utilization_pct: 0,
      total_notional_value: 0,
      unrealized_pnl: 0,
      total_realized_pnl: 0,
      total_pnl: 0,
      total_return_pct: null,
      total_fees: 0,
      total_locked_profit: 0,
      total_rolls: 0,
      total_strategies: 0,
      active_strategies: 0,
      holding_strategies: 0,
      hype_price: null,
      btc_price: null,
      eth_price: null,
      price_overrides: {},
      feed_status: {},
    },

    coins: [],
    strategies: [],
    orders: [],
    cycles: [],
    logs: [],

    simTool: {
      symbol: "HYPE",
      search: "HYPE",
      customPrice: "",
    },
    simCoinDropdown: false,

    formCoinSearch: "HYPE",
    formCoinDropdown: false,
    nameManuallyEdited: false,

    settingsForm: {
      trading_mode: "PAPER",
      paper_initial_balance: 10000,
      testnet_account_address: "",
      testnet_api_configured: false,
      testnet_api_masked: "",
      mainnet_account_address: "",
      mainnet_api_configured: false,
      mainnet_api_masked: "",
      webhook_url: "",
      webhook_type: "GENERIC",
      telegram_chat_id: "",
      notify_on_roll: true,
      notify_on_stop_loss: true,
      notify_on_error: true,
      poll_interval_ms: 250,
    },
    walletInputs: {
      testnet_api_secret_key: "",
      mainnet_api_secret_key: "",
    },
    paperResetAmount: 10000,
    connTestResult: "",

    strategyModal: {
      open: false,
      editingId: null,
    },
    form: {},
    preview: null,
    previewTimer: null,

    detailModal: {
      open: false,
      strategy: null,
      cycles: [],
      logs: [],
    },

    toast: {
      show: false,
      message: "",
      type: "ok",
    },

    async init() {
      this.resetForm();
      await this.checkAuth();
      await this.bootstrapApp();
    },

    openLoginModal() {
      this.loginForm.error = "";
      this.loginForm.password = "";
      this.loginModalOpen = true;
    },

    async checkAuth() {
      try {
        const res = await fetch("/api/auth/me");
        const data = await res.json();
        this.auth.authenticated = Boolean(data.authenticated);
        this.auth.username = data.username || "";
        this.auth.default_password_warning = Boolean(data.default_password_warning);
        this.pwdForm.new_username = this.auth.username;
      } catch (e) {
        this.auth.authenticated = false;
        this.auth.default_password_warning = false;
      } finally {
        this.auth.checked = true;
      }
    },

    async login() {
      this.loginForm.loading = true;
      this.loginForm.error = "";
      try {
        const resp = await fetch("/api/auth/login", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            username: this.loginForm.username,
            password: this.loginForm.password,
          }),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) {
          this.loginForm.error = data.detail || "登录失败";
          return;
        }
        this.auth.authenticated = true;
        this.auth.username = data.username;
        this.auth.default_password_warning = Boolean(data.default_password_warning);
        this.pwdForm.new_username = data.username;
        this.loginForm.password = "";
        this.loginModalOpen = false;
        // Sync admin view to active running engine mode
        this.viewMode = "";
        if (this.equityChart) {
          this.equityChart.destroy();
          this.equityChart = null;
        }
        this.showToast(`欢迎回来，${data.username}`);
        await this.reloadAllEnvironmentData();
      } catch (e) {
        this.loginForm.error = "网络异常，无法连接服务器";
      } finally {
        this.loginForm.loading = false;
      }
    },

    async logout() {
      try {
        await fetch("/api/auth/logout", { method: "POST" });
      } catch (e) {}
      this.auth.authenticated = false;
      this.auth.username = "";
      this.auth.default_password_warning = false;
      this.strategyModal.open = false;
      if (this.tab === "settings") {
        this.tab = "dashboard";
      }
      this.showToast("已退出登录，当前为只读浏览模式");
    },

    async changePassword() {
      if (!this.pwdForm.current_password || !this.pwdForm.new_password) {
        this.showToast("请填写当前密码和新密码", "warn");
        return;
      }
      try {
        const res = await this.api("/api/auth/change-password", {
          method: "POST",
          body: JSON.stringify({
            current_password: this.pwdForm.current_password,
            new_username: this.pwdForm.new_username || this.auth.username,
            new_password: this.pwdForm.new_password,
          }),
        });
        this.auth.username = res.username;
        this.auth.default_password_warning = Boolean(res.default_password_warning);
        this.pwdForm.current_password = "";
        this.pwdForm.new_password = "";
        this.showToast(res.message || "登录账号密码已更新");
      } catch (e) {
        this.showToast(e.message, "error");
      }
    },

    async bootstrapApp() {
      await this.reloadAllEnvironmentData();
      this.connectWS();
    },

    async reloadAllEnvironmentData(includeCoins = true) {
      const tasks = [
        this.loadSummary(),
        this.loadStrategies(),
        this.loadCycles(),
        this.loadOrders(),
        this.loadLogs(),
      ];
      if (includeCoins || this.coins.length === 0) {
        tasks.unshift(this.loadCoins());
      }
      if (this.auth.authenticated) {
        tasks.push(this.loadSettings());
      }
      await Promise.allSettled(tasks);
      await this.loadEquityCurve();
    },

    showToast(message, type = "ok") {
      this.toast = { show: true, message, type };
      clearTimeout(this._toastTimer);
      this._toastTimer = setTimeout(() => {
        this.toast.show = false;
      }, 3600);
    },

    async api(url, options = {}) {
      const resp = await fetch(url, {
        headers: { "Content-Type": "application/json" },
        ...options,
      });
      const data = await resp.json().catch(() => ({}));
      if (resp.status === 401) {
        this.auth.authenticated = false;
        this.strategyModal.open = false;
        if (this.tab === "settings") this.tab = "dashboard";
        this.loginModalOpen = true;
        throw new Error("请先登录管理员账号后再执行此操作");
      }
      if (!resp.ok) {
        throw new Error(data.detail || data.message || `HTTP ${resp.status}`);
      }
      return data;
    },

    disconnectWS() {
      clearTimeout(this.wsReconnectTimer);
      if (this.ws) {
        this.ws.onclose = null;
        this.ws.close();
        this.ws = null;
      }
      this.wsConnected = false;
    },

    connectWS() {
      this.disconnectWS();
      const proto = location.protocol === "https:" ? "wss:" : "ws:";
      const wsUrl = `${proto}//${location.host}/ws/live`;
      this.ws = new WebSocket(wsUrl);
      this.ws.onopen = () => {
        this.wsConnected = true;
      };
      this.ws.onclose = () => {
        this.wsConnected = false;
        this.wsReconnectTimer = setTimeout(() => this.connectWS(), 2000);
      };
      this.ws.onerror = () => {
        this.wsConnected = false;
      };
      this.ws.onmessage = (evt) => {
        try {
          const msg = JSON.parse(evt.data);
          if (msg.type === "live_update") {
            const wsMode = msg.summary?.trading_mode;
            if (!this.viewMode && wsMode) {
              this.viewMode = wsMode;
            }
            // If guest is browsing a different mode than the active running engine,
            // only keep live ticker prices fresh without overwriting viewed mode data.
            if (this.viewMode && wsMode && this.viewMode !== wsMode) {
              this.summary.active_engine_mode = wsMode;
              this.summary.is_viewing_active_mode = false;
              this.summary.hype_price = msg.summary.hype_price;
              this.summary.btc_price = msg.summary.btc_price;
              this.summary.eth_price = msg.summary.eth_price;
              this.summary.feed_status = msg.summary.feed_status;
              return;
            }
            const prevMode = this.summary.trading_mode;
            this.summary = { ...this.summary, ...msg.summary };
            if (prevMode && wsMode && prevMode !== wsMode) {
              this.viewMode = wsMode;
              this.reloadAllEnvironmentData();
              return;
            }
            const liveMap = msg.strategies_live || {};
            const stateMap = msg.strategies_state || {};
            for (const st of this.strategies) {
              const key = String(st.id);
              if (liveMap[key]) st.live = liveMap[key];
              if (stateMap[key]) Object.assign(st, stateMap[key]);
            }
            if (Object.keys(stateMap).length !== this.strategies.length) {
              this.loadStrategies();
            }
          }
        } catch (e) {}
      };
    },

    modeQuery(prefix = "?") {
      return this.viewMode ? `${prefix}mode=${encodeURIComponent(this.viewMode)}` : "";
    },

    // ---------------- Top-Bar Environment View Switching (NEVER stops backend engine) ----------------
    async switchEnvironment(targetMode) {
      if (this.envSwitching) return;
      const cur = this.viewMode || this.summary.trading_mode;
      if (targetMode === cur) return;
      this.envSwitching = true;
      this.viewMode = targetMode;
      this.summary.trading_mode = targetMode;
      if (this.equityChart) {
        this.equityChart.destroy();
        this.equityChart = null;
      }
      try {
        await this.reloadAllEnvironmentData(false);
        const engineMode = this.summary.active_engine_mode || targetMode;
        if (engineMode !== targetMode) {
          this.showToast(`已切换视图至 ${this.modeLabel(targetMode)}（后台仍继续运行 ${this.modeLabel(engineMode)}，不受影响）`);
        } else {
          this.showToast(`已切换视图至 ${this.modeLabel(targetMode)}`);
        }
      } finally {
        this.envSwitching = false;
      }
    },

    async executeEnvironmentSwitch(targetMode) {
      if (this.envSwitching) return;
      const curEngine = this.summary.active_engine_mode;
      if (curEngine && curEngine !== targetMode && curEngine === "MAINNET") {
        if (!confirm(`⚠️ 注意：当前后台引擎正在运行【生产主网实盘】，切走引擎后实盘策略将暂停盯盘与止损！确定要将后台引擎切到 ${this.modeLabel(targetMode)} 吗？`)) {
          return;
        }
      }
      this.envSwitching = true;
      const prevView = this.viewMode;
      this.viewMode = targetMode;
      this.showToast(`正在将后台引擎切换至 ${this.modeLabel(targetMode)}...`);
      try {
        await this.api("/api/settings", {
          method: "PATCH",
          body: JSON.stringify({ trading_mode: targetMode }),
        });
        this.showToast(`后台交易引擎已切换至 ${this.modeLabel(targetMode)}`);
        if (this.equityChart) {
          this.equityChart.destroy();
          this.equityChart = null;
        }
        await this.reloadAllEnvironmentData(true);
      } catch (e) {
        this.viewMode = prevView;
        this.showToast(e.message, "error");
      } finally {
        this.envSwitching = false;
      }
    },

    switchTab(name) {
      if (name === "settings" && !this.auth.authenticated) {
        this.openLoginModal();
        return;
      }
      this.tab = name;
      if (name === "dashboard") {
        this.loadEquityCurve();
      } else if (name === "strategies") {
        this.loadStrategies();
      } else if (name === "orders") {
        this.loadCycles();
        this.loadOrders();
      } else if (name === "logs") {
        this.loadLogs();
      } else if (name === "settings") {
        this.loadSettings();
      }
    },

    // ---------------- Searchable Coin Combobox Helpers ----------------
    searchCoins(query) {
      const q = (query || "").trim().toUpperCase();
      if (!q) return this.coins.slice(0, 40);
      const exact = [];
      const starts = [];
      const contains = [];
      for (const c of this.coins) {
        if (c.symbol === q) exact.push(c);
        else if (c.symbol.startsWith(q)) starts.push(c);
        else if (c.symbol.includes(q)) contains.push(c);
      }
      return [...exact, ...starts, ...contains].slice(0, 40);
    },

    selectedCoinMeta() {
      return this.coins.find((c) => c.symbol === this.form.symbol) || null;
    },

    buildDefaultStrategyName() {
      const sym = (this.form.symbol || "HYPE").toUpperCase();
      const lev = Number(this.form.leverage) || 5;
      const m = Number(this.form.initial_margin) || 100;
      const mStr = Number.isInteger(m) ? String(m) : String(Number(m.toFixed(2)));
      return `${sym} ${lev}x ${mStr}U`;
    },

    syncAutoStrategyName() {
      if (!this.strategyModal.editingId && !this.nameManuallyEdited) {
        this.form.name = this.buildDefaultStrategyName();
      }
    },

    applyCoinReentryPreset(sym) {
      if (this.strategyModal.editingId) return;
      const upper = (sym || "").toUpperCase();
      const isMajor = upper === "BTC" || upper === "ETH";
      this.form.reentry_mode = "HYBRID";
      this.form.reentry_rebound_pct = isMajor ? 0.4 : 0.6;
      this.form.reentry_candle_interval = "5m";
      this.form.reentry_confirm_candles = 2;
      this.form.reentry_require_ema = true;
    },

    selectFormCoin(coin) {
      this.form.symbol = coin.symbol;
      this.formCoinSearch = coin.symbol;
      this.formCoinDropdown = false;
      if (this.form.leverage > coin.max_leverage) {
        this.form.leverage = coin.max_leverage;
      }
      this.applyCoinReentryPreset(coin.symbol);
      this.syncAutoStrategyName();
      this.onFormChange();
    },

    quickPickFormCoin(sym) {
      const found = this.coins.find((c) => c.symbol === sym);
      if (found) this.selectFormCoin(found);
      else {
        this.form.symbol = sym;
        this.formCoinSearch = sym;
        this.applyCoinReentryPreset(sym);
        this.syncAutoStrategyName();
        this.onFormChange();
      }
    },

    selectSimCoin(sym) {
      this.simTool.symbol = sym;
      this.simTool.search = sym;
      this.simCoinDropdown = false;
    },

    // ---------------- Data Loaders ----------------
    async loadCoins() {
      try {
        this.coins = await this.api("/api/coins");
        if (this.coins.length > 0 && !this.coins.find((c) => c.symbol === this.simTool.symbol)) {
          this.simTool.symbol = this.coins[0].symbol;
          this.simTool.search = this.coins[0].symbol;
        }
      } catch (e) {}
    },

    async loadSummary() {
      try {
        this.summary = await this.api(`/api/dashboard/summary${this.modeQuery("?")}`);
        if (!this.viewMode && this.summary.trading_mode) {
          this.viewMode = this.summary.trading_mode;
        }
      } catch (e) {}
    },

    async loadStrategies() {
      try {
        this.strategies = await this.api(`/api/strategies${this.modeQuery("?")}`);
      } catch (e) {}
    },

    async loadOrders() {
      try {
        this.orders = await this.api(`/api/orders?limit=150${this.modeQuery("&")}`);
      } catch (e) {}
    },

    async loadCycles() {
      try {
        this.cycles = await this.api(`/api/cycles?limit=150${this.modeQuery("&")}`);
      } catch (e) {}
    },

    async loadLogs() {
      try {
        const levelPart = this.logLevelFilter ? `level=${encodeURIComponent(this.logLevelFilter)}&` : "";
        this.logs = await this.api(`/api/logs?${levelPart}limit=150${this.modeQuery("&")}`);
      } catch (e) {}
    },

    async loadSettings() {
      try {
        const s = await this.api("/api/settings");
        this.settingsForm = { ...this.settingsForm, ...s };
        this.paperResetAmount = s.paper_initial_balance || 10000;
      } catch (e) {}
    },

    async loadEquityCurve() {
      try {
        const rows = await this.api(`/api/dashboard/equity-curve?limit=200${this.modeQuery("&")}`);
        const labels = rows.map((r) => this.fmtTime(r.timestamp));
        const values = rows.map((r) => r.account_equity);
        const ctx = document.getElementById("equityChart");
        if (!ctx) return;

        if (this.equityChart) {
          this.equityChart.data.labels = labels;
          this.equityChart.data.datasets[0].data = values;
          this.equityChart.update("none");
          return;
        }

        this.equityChart = new Chart(ctx, {
          type: "line",
          data: {
            labels,
            datasets: [
              {
                label: "账户总权益 (USDC)",
                data: values,
                borderColor: "#50e3c2",
                backgroundColor: "rgba(80, 227, 194, 0.12)",
                borderWidth: 1.8,
                fill: true,
                tension: 0.25,
                pointRadius: 0,
                pointHoverRadius: 3,
              },
            ],
          },
          options: {
            responsive: true,
            maintainAspectRatio: false,
            interaction: { mode: "index", intersect: false },
            plugins: {
              legend: { display: false },
              tooltip: {
                displayColors: false,
                callbacks: {
                  label: (c) => "$" + Number(c.parsed.y).toFixed(2),
                },
              },
            },
            scales: {
              x: {
                display: false,
              },
              y: {
                ticks: { color: "#6e8098", maxTicksLimit: 3, font: { size: 9 }, callback: (v) => "$" + v },
                grid: { color: "rgba(255,255,255,0.04)" },
              },
            },
          },
        });
      } catch (e) {}
    },

    activeStrategies() {
      const activeSet = new Set(["OPENING", "HOLDING", "ROLLING_CLOSE", "ROLLING_ADD", "CLOSING", "COOLDOWN", "TREND_WAIT"]);
      return this.strategies.filter((s) => activeSet.has(s.status));
    },

    filteredActiveStrategies() {
      const list = this.activeStrategies();
      if (this.dashboardCardFilter === "PROFIT") return list.filter((s) => (s.live?.total_pnl || 0) >= 0);
      if (this.dashboardCardFilter === "LOSS") return list.filter((s) => (s.live?.total_pnl || 0) < 0);
      return list;
    },

    filteredStrategies() {
      const activeSet = new Set(["OPENING", "HOLDING", "ROLLING_CLOSE", "ROLLING_ADD", "CLOSING", "COOLDOWN", "TREND_WAIT"]);
      if (this.strategyFilter === "ACTIVE") return this.strategies.filter((s) => activeSet.has(s.status));
      if (this.strategyFilter === "STOPPED") return this.strategies.filter((s) => !activeSet.has(s.status));
      return this.strategies;
    },

    // ---------------- Strategy Modal ----------------
    resetForm() {
      this.form = {
        name: "HYPE 5x 100U",
        symbol: "HYPE",
        side: "LONG",
        margin_mode: "ISOLATED",
        leverage: 5,
        initial_margin: 100,
        roll_mode: "CLOSE_REOPEN",
        trigger_type: "NET_ROE_PCT",
        trigger_pct: 15,
        profit_keep_ratio: 0,
        max_rolls: 0,
        take_profit_equity: "",
        take_profit_pct: 100,
        on_take_profit: "PAUSE",
        order_type: "MAKER_CHASE",
        market_slippage_pct: 0.5,
        entry_offset_pct: -0.5,
        exit_offset_pct: 0.0,
        limit_timeout_sec: 60,
        limit_timeout_action: "FALLBACK_MARKET",
        stop_loss_type: "ROE_PCT",
        stop_loss_pct: 8,
        stop_loss_ref: "ANCHOR",
        breakeven_trigger_roe_pct: 8,
        trailing_stop_pct: 0,
        max_drawdown_pct: 0,
        reversal_stop_pct: 20,
        on_reversal: "TREND_WAIT",
        trend_recovery_interval: "1h",
        trend_recovery_rebound_pct: 5,
        trend_recovery_reset_margin: false,
        on_stop_loss: "COOLDOWN_REOPEN",
        cooldown_sec: 60,
        reentry_mode: "HYBRID",
        reentry_rebound_pct: 0.6,
        reentry_candle_interval: "5m",
        reentry_confirm_candles: 2,
        reentry_require_ema: true,
        max_consecutive_losses: 0,
        auto_start: true,
      };
      this.formCoinSearch = "HYPE";
      this.formCoinDropdown = false;
      this.nameManuallyEdited = false;
    },

    openCreateModal() {
      this.resetForm();
      this.strategyModal = { open: true, editingId: null };
      this.fetchPreview();
    },

    openEditModal(st) {
      this.form = {
        name: st.name,
        symbol: st.symbol,
        side: st.side,
        margin_mode: st.margin_mode,
        leverage: st.leverage,
        initial_margin: st.initial_margin,
        roll_mode: st.roll_mode,
        trigger_type: st.trigger_type,
        trigger_pct: st.trigger_pct,
        profit_keep_ratio: st.profit_keep_ratio,
        max_rolls: st.max_rolls,
        take_profit_equity: st.take_profit_equity ?? "",
        take_profit_pct: st.take_profit_pct ?? 0,
        on_take_profit: st.on_take_profit || "PAUSE",
        order_type: st.order_type,
        market_slippage_pct: st.market_slippage_pct,
        entry_offset_pct: st.entry_offset_pct,
        exit_offset_pct: st.exit_offset_pct,
        limit_timeout_sec: st.limit_timeout_sec,
        limit_timeout_action: st.limit_timeout_action,
        stop_loss_type: st.stop_loss_type,
        stop_loss_pct: st.stop_loss_pct,
        stop_loss_ref: st.stop_loss_ref || "ANCHOR",
        breakeven_trigger_roe_pct: st.breakeven_trigger_roe_pct ?? 0,
        trailing_stop_pct: st.trailing_stop_pct,
        max_drawdown_pct: st.max_drawdown_pct,
        reversal_stop_pct: st.reversal_stop_pct ?? 0,
        on_reversal: st.on_reversal || "TREND_WAIT",
        trend_recovery_interval: st.trend_recovery_interval || "1h",
        trend_recovery_rebound_pct: st.trend_recovery_rebound_pct ?? 5,
        trend_recovery_reset_margin: st.trend_recovery_reset_margin ?? false,
        on_stop_loss: st.on_stop_loss,
        cooldown_sec: st.cooldown_sec ?? 30,
        reentry_mode: st.reentry_mode || "REBOUND",
        reentry_rebound_pct: st.reentry_rebound_pct ?? 0.8,
        reentry_candle_interval: st.reentry_candle_interval || "5m",
        reentry_confirm_candles: st.reentry_confirm_candles ?? 2,
        reentry_require_ema: st.reentry_require_ema ?? true,
        max_consecutive_losses: st.max_consecutive_losses ?? 3,
        auto_start: false,
      };
      this.formCoinSearch = st.symbol;
      this.formCoinDropdown = false;
      this.nameManuallyEdited = true;
      this.strategyModal = { open: true, editingId: st.id };
      this.fetchPreview();
    },

    onFormChange() {
      this.syncAutoStrategyName();
      clearTimeout(this.previewTimer);
      this.previewTimer = setTimeout(() => this.fetchPreview(), 150);
    },

    async fetchPreview() {
      try {
        const sym = (this.form.symbol || "HYPE").toUpperCase();
        const coin = this.coins.find((c) => c.symbol === sym);
        const refPrice = coin && coin.mark_price > 0 ? coin.mark_price : 20.0;
        this.preview = await this.api("/api/strategies/preview", {
          method: "POST",
          body: JSON.stringify({
            symbol: sym,
            side: this.form.side,
            initial_margin: Number(this.form.initial_margin) || 100,
            leverage: Number(this.form.leverage) || 5,
            roll_mode: this.form.roll_mode,
            trigger_type: this.form.trigger_type,
            trigger_pct: Number(this.form.trigger_pct) || 10,
            profit_keep_ratio: Number(this.form.profit_keep_ratio) || 0,
            order_type: this.form.order_type,
            stop_loss_type: this.form.stop_loss_type,
            stop_loss_pct: Number(this.form.stop_loss_pct) || 0,
            reference_price: refPrice,
          }),
        });
      } catch (e) {}
    },

    async submitStrategy() {
      try {
        // Ensure typed symbol matches a valid coin if user typed without clicking dropdown
        if (!this.strategyModal.editingId && this.formCoinSearch) {
          const typed = this.formCoinSearch.trim().toUpperCase();
          if (this.coins.find((c) => c.symbol === typed)) {
            this.form.symbol = typed;
          }
        }
        const payload = { ...this.form };
        payload.take_profit_equity =
          payload.take_profit_equity === "" || payload.take_profit_equity === null
            ? null
            : Number(payload.take_profit_equity);
        for (const k of [
          "profit_keep_ratio",
          "max_rolls",
          "take_profit_pct",
          "trailing_stop_pct",
          "max_drawdown_pct",
          "reversal_stop_pct",
          "trend_recovery_rebound_pct",
          "cooldown_sec",
          "max_consecutive_losses",
        ]) {
          payload[k] = Number(payload[k]) || 0;
        }

        if (this.strategyModal.editingId) {
          delete payload.symbol;
          delete payload.side;
          delete payload.auto_start;
          await this.api(`/api/strategies/${this.strategyModal.editingId}`, {
            method: "PATCH",
            body: JSON.stringify(payload),
          });
          this.showToast("策略参数已更新");
        } else {
          await this.api("/api/strategies", {
            method: "POST",
            body: JSON.stringify(payload),
          });
          this.showToast(payload.auto_start ? "策略已创建并启动" : "策略已创建");
        }
        this.strategyModal.open = false;
        await this.loadStrategies();
        await this.loadSummary();
      } catch (e) {
        this.showToast(e.message, "error");
      }
    },

    async startStrategy(id) {
      try {
        await this.api(`/api/strategies/${id}/start`, { method: "POST" });
        this.showToast("策略已启动");
        await this.loadStrategies();
      } catch (e) {
        this.showToast(e.message, "error");
      }
    },

    async pauseStrategy(id) {
      try {
        await this.api(`/api/strategies/${id}/pause`, { method: "POST" });
        this.showToast("策略已暂停", "warn");
        await this.loadStrategies();
      } catch (e) {
        this.showToast(e.message, "error");
      }
    },

    async closeStrategy(id) {
      if (!confirm("确认立即以市价平仓并停止该策略吗？")) return;
      try {
        await this.api(`/api/strategies/${id}/close`, { method: "POST" });
        this.showToast("平仓指令已执行");
        await this.loadStrategies();
        await this.loadSummary();
      } catch (e) {
        this.showToast(e.message, "error");
      }
    },

    async manualRoll(id) {
      if (!confirm("确认按当前市价手动触发一次滚仓吗？")) return;
      try {
        await this.api(`/api/strategies/${id}/roll`, { method: "POST" });
        this.showToast("手动滚仓已执行");
        await this.loadStrategies();
      } catch (e) {
        this.showToast(e.message, "error");
      }
    },

    async forceReopen(id) {
      if (!confirm("确认跳过当前企稳观察，立即按最新价重新开仓吗？")) return;
      try {
        await this.api(`/api/strategies/${id}/reopen`, { method: "POST" });
        this.showToast("已手动触发重新开仓");
        await this.loadStrategies();
      } catch (e) {
        this.showToast(e.message, "error");
      }
    },

    async deleteStrategy(id) {
      if (!confirm("确认永久删除该策略及其历史记录吗？")) return;
      try {
        await this.api(`/api/strategies/${id}`, { method: "DELETE" });
        this.showToast("策略已删除");
        await this.loadStrategies();
      } catch (e) {
        this.showToast(e.message, "error");
      }
    },

    async openDetailModal(st) {
      this.detailModal.strategy = st;
      this.detailModal.open = true;
      this.detailModal.cycles = [];
      this.detailModal.logs = [];
      try {
        const m = st.trading_mode || this.viewMode || "";
        const mParam = m ? `&mode=${encodeURIComponent(m)}` : "";
        const [cycles, logs] = await Promise.all([
          this.api(`/api/strategies/${st.id}/cycles`),
          this.api(`/api/logs?strategy_id=${st.id}&limit=30${mParam}`),
        ]);
        this.detailModal.cycles = cycles;
        this.detailModal.logs = logs;
      } catch (e) {}
    },

    async copyText(text) {
      if (!text) return;
      try {
        await navigator.clipboard.writeText(text);
        this.showToast("已复制到剪贴板");
      } catch (e) {
        this.showToast("复制失败，请手动选中复制", "warn");
      }
    },

    async cancelOrder(cloid) {
      try {
        await this.api(`/api/orders/${cloid}/cancel`, { method: "POST" });
        this.showToast("挂单已撤单");
        await this.loadOrders();
      } catch (e) {
        this.showToast(e.message, "error");
      }
    },

    // ---------------- Paper Simulator ----------------
    async bumpSimPrice(pct) {
      const sym = (this.simTool.symbol || this.simTool.search || "HYPE").toUpperCase();
      const coin = this.coins.find((c) => c.symbol === sym);
      const ov = (this.summary.price_overrides || {})[sym];
      const base = ov || (sym === "HYPE" && this.summary.hype_price) || (coin ? coin.mark_price : 20);
      const nextPx = Number((base * (1 + pct / 100)).toFixed(6));
      await this.setSimPrice(sym, nextPx);
    },

    async applyCustomSimPrice() {
      const px = Number(this.simTool.customPrice);
      if (!px || px <= 0) {
        this.showToast("请输入有效的正数价格", "warn");
        return;
      }
      const sym = (this.simTool.symbol || this.simTool.search || "HYPE").toUpperCase();
      await this.setSimPrice(sym, px);
    },

    async setSimPrice(symbol, price) {
      try {
        await this.api("/api/settings/paper/price-override", {
          method: "POST",
          body: JSON.stringify({ symbol, price }),
        });
        this.showToast(`已设定模拟价 ${symbol} = $${price}`);
        await Promise.all([this.loadSummary(), this.loadStrategies(), this.loadCoins()]);
      } catch (e) {
        this.showToast(e.message, "error");
      }
    },

    async clearSimPrice(symbol) {
      try {
        await this.api(`/api/settings/paper/price-override/${symbol}`, { method: "DELETE" });
        this.showToast(`已恢复 ${symbol} 实时行情`);
        await Promise.all([this.loadSummary(), this.loadCoins()]);
      } catch (e) {
        this.showToast(e.message, "error");
      }
    },

    // ---------------- Settings & Wallets ----------------
    async saveSettings() {
      try {
        const body = {
          testnet_account_address: this.settingsForm.testnet_account_address,
          mainnet_account_address: this.settingsForm.mainnet_account_address,
          webhook_url: this.settingsForm.webhook_url,
          webhook_type: this.settingsForm.webhook_type,
          telegram_chat_id: this.settingsForm.telegram_chat_id,
          notify_on_roll: this.settingsForm.notify_on_roll,
          notify_on_stop_loss: this.settingsForm.notify_on_stop_loss,
          notify_on_error: this.settingsForm.notify_on_error,
          poll_interval_ms: Number(this.settingsForm.poll_interval_ms) || 250,
        };
        if (this.walletInputs.testnet_api_secret_key.trim()) {
          body.testnet_api_secret_key = this.walletInputs.testnet_api_secret_key.trim();
        }
        if (this.walletInputs.mainnet_api_secret_key.trim()) {
          body.mainnet_api_secret_key = this.walletInputs.mainnet_api_secret_key.trim();
        }
        const updated = await this.api("/api/settings", {
          method: "PATCH",
          body: JSON.stringify(body),
        });
        this.settingsForm = { ...this.settingsForm, ...updated };
        this.walletInputs.testnet_api_secret_key = "";
        this.walletInputs.mainnet_api_secret_key = "";
        this.showToast("设置已加密保存并生效");
      } catch (e) {
        this.showToast(e.message, "error");
      }
    },

    async clearWalletSecret(envName) {
      if (!confirm(`确认清除 ${envName.toUpperCase()} 保存的 API 私钥吗？`)) return;
      try {
        const body = envName === "mainnet" ? { clear_mainnet_secret: true } : { clear_testnet_secret: true };
        const updated = await this.api("/api/settings", {
          method: "PATCH",
          body: JSON.stringify(body),
        });
        this.settingsForm = { ...this.settingsForm, ...updated };
        this.showToast("API 私钥已清除", "warn");
      } catch (e) {
        this.showToast(e.message, "error");
      }
    },

    async testConnection() {
      try {
        const res = await this.api("/api/settings/test-connection", { method: "POST" });
        this.connTestResult = JSON.stringify(res, null, 2);
        this.showToast(res.message || "测试完成", res.ok ? "ok" : "error");
      } catch (e) {
        this.showToast(e.message, "error");
      }
    },

    async testWebhook() {
      try {
        await this.saveSettings();
        const res = await this.api("/api/settings/test-webhook", { method: "POST" });
        this.showToast(res.message, res.ok ? "ok" : "error");
      } catch (e) {
        this.showToast(e.message, "error");
      }
    },

    async resetPaperAccount() {
      if (!confirm(`确认重置本地模拟盘余额为 $${this.paperResetAmount} 并停止当前运行中的模拟策略吗？`)) return;
      try {
        await this.api(`/api/settings/paper/reset?balance=${this.paperResetAmount}`, { method: "POST" });
        this.showToast("模拟盘资金已重置");
        await Promise.all([this.loadSummary(), this.loadStrategies()]);
      } catch (e) {
        this.showToast(e.message, "error");
      }
    },

    async triggerEmergencyStop() {
      if (!confirm(`⚠️ 一键急停将立即撤销 [${this.modeLabel(this.summary.trading_mode)}] 所有挂单并市价平掉所有持仓！确认执行吗？`)) return;
      try {
        const res = await this.api("/api/emergency-stop", { method: "POST" });
        this.showToast(`急停完成：平仓 ${res.closed_strategies} 个，撤单 ${res.canceled_orders} 笔`, "warn");
        await Promise.all([this.loadSummary(), this.loadStrategies()]);
      } catch (e) {
        this.showToast(e.message, "error");
      }
    },

    // ---------------- Formatters ----------------
    feedStatusText() {
      const f = this.summary.feed_status || {};
      if (f.ws_connected) {
        return `行情源: Hyperliquid WebSocket 实时推流（已接收 ${f.ws_msg_count || 0} 帧，零 REST 限频消耗） · 检测间隔 ${this.settingsForm.poll_interval_ms || 250}ms`;
      }
      return `行情源: REST 兜底轮询 · 检测间隔 ${this.settingsForm.poll_interval_ms || 250}ms`;
    },
    modeLabel(m) {
      if (m === "MAINNET") return "MAINNET 生产实盘";
      if (m === "TESTNET") return "TESTNET 测试网";
      return "PAPER 模拟盘";
    },
    statusLabel(s) {
      const map = {
        IDLE: "待启动",
        OPENING: "开仓/挂单中",
        HOLDING: "持仓监控中",
        ROLLING_CLOSE: "滚仓平仓中",
        ROLLING_ADD: "浮盈加仓中",
        CLOSING: "平仓中",
        COOLDOWN: "企稳观察中",
        TREND_WAIT: "系统休眠·自动扫描",
        PAUSED: "人工暂停",
        STOPPED: "已停止",
        ERROR: "异常暂停",
      };
      return map[s] || s;
    },
    reentryModeLabel(m) {
      const map = {
        REBOUND: "止跌反弹确认",
        HYBRID: "反弹 + K线双确认",
        CANDLE: "K线企稳形态",
        BREAKOUT: "收回止损价",
        TIMER: "定时冷却",
      };
      return map[m] || m || "止跌反弹确认";
    },
    statusBadgeClass(s) {
      if (["HOLDING"].includes(s)) return "badge-green";
      if (["OPENING", "ROLLING_CLOSE", "ROLLING_ADD", "CLOSING", "TREND_WAIT"].includes(s)) return "badge-blue";
      if (["PAUSED", "COOLDOWN"].includes(s)) return "badge-amber";
      if (s === "ERROR") return "badge-red";
      return "badge-gray";
    },
    fmtNum(v, d = 2) {
      if (v === null || v === undefined || isNaN(v)) return "0.00";
      return Number(v).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
    },
    fmtPrice(v, forceDec = null) {
      if (v === null || v === undefined || isNaN(v) || Number(v) <= 0) return "-";
      const n = Number(v);
      const dec = forceDec !== null ? forceDec : n >= 1000 ? 2 : n >= 10 ? 4 : 5;
      return "$" + n.toLocaleString("en-US", { minimumFractionDigits: dec, maximumFractionDigits: dec });
    },
    fmtSigned(v, d = 2) {
      if (v === null || v === undefined || isNaN(v)) return "$0.00";
      const n = Number(v);
      return (n >= 0 ? "+$" : "-$") + Math.abs(n).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
    },
    fmtSignedPct(v) {
      if (v === null || v === undefined || isNaN(v)) return "0.00%";
      const n = Number(v);
      return (n >= 0 ? "+" : "") + n.toFixed(2) + "%";
    },
    fmtTime(iso) {
      if (!iso) return "-";
      const d = new Date(iso);
      return d.toLocaleTimeString("zh-CN", { hour12: false, month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit" });
    },
  };
}
