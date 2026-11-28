(() => {
    const DEFAULT_EXCLUDE_TICKERS = [
        "AAPL", "ALK", "BABA", "BAC", "BIDU", "BRZE", "CCL", "CENN",
        "DAL", "GRPN", "HOOD", "KGC", "KTTA", "META", "NAK", "NIO",
        "PLUG", "RCL", "SNDL", "VUZI", "XPEV", "WBA^",
        "MCD", "CVNA", "PSP", "CSAI", "VWAV", "MSFT"
    ];

    let csrfToken = "";
    let savedUsername = "";
    let savedPassword = "";
    let pollTimer = null;
    let pollInFlight = false;
    let systemReady = false;

    // DOM elements
    const statusPill = document.getElementById("status-pill");
    const statusText = document.getElementById("status-text");
    const configWarning = document.getElementById("config-warning");
    const globalAlert = document.getElementById("global-alert");

    const googleAuthBar = document.getElementById("google-auth-bar");
    const googleAuthTitle = document.getElementById("google-auth-title");
    const googleAuthDesc = document.getElementById("google-auth-desc");
    const googleConnectBtn = document.getElementById("google-connect-btn");
    const googleDisconnectBtn = document.getElementById("google-disconnect-btn");

    const loginSection = document.getElementById("login-section");
    const mfaSection = document.getElementById("mfa-section");
    const syncSection = document.getElementById("sync-section");

    const loginForm = document.getElementById("login-form");
    const usernameInput = document.getElementById("rh-username");
    const passwordInput = document.getElementById("rh-password");
    const loginBtn = document.getElementById("login-btn");

    const mfaSubtitle = document.getElementById("mfa-subtitle");
    const mfaPromptMode = document.getElementById("mfa-prompt-mode");
    const mfaCodeMode = document.getElementById("mfa-code-mode");
    const mfaForm = document.getElementById("mfa-form");
    const mfaCodeInput = document.getElementById("mfa-code");
    const mfaVerifyBtn = document.getElementById("mfa-verify-btn");
    const mfaFallbackBtn = document.getElementById("mfa-fallback-btn");
    const mfaBackBtn = document.getElementById("mfa-back-btn");

    const syncForm = document.getElementById("sync-form");
    const accountSelect = document.getElementById("rh-account-select");
    const sheetUrlInput = document.getElementById("google-sheet-url");
    const worksheetInput = document.getElementById("worksheet-name");
    const excludeTextarea = document.getElementById("exclude-tickers");
    const applyDefaultBtn = document.getElementById("apply-default-btn");
    const confirmCheckbox = document.getElementById("confirm-excludes");
    const syncBtn = document.getElementById("sync-btn");
    const syncResult = document.getElementById("sync-result");

    function showAlert(message, type = "error") {
        globalAlert.textContent = message;
        globalAlert.className = `banner banner-${type}`;
        globalAlert.classList.remove("hidden");
    }

    function clearAlert() {
        globalAlert.textContent = "";
        globalAlert.classList.add("hidden");
    }

    function setButtonLoading(btn, isLoading, loadingText) {
        const label = btn.querySelector(".btn-label");
        const spinner = btn.querySelector(".spinner");
        if (isLoading) {
            if (!btn.dataset.originalLabel) {
                btn.dataset.originalLabel = label.textContent;
            }
            if (loadingText) {
                label.textContent = loadingText;
            }
            spinner.classList.remove("hidden");
            btn.disabled = true;
        } else {
            if (btn.dataset.originalLabel) {
                label.textContent = btn.dataset.originalLabel;
            }
            spinner.classList.add("hidden");
            btn.disabled = false;
        }
    }

    function stopPushPolling() {
        if (pollTimer) {
            clearInterval(pollTimer);
            pollTimer = null;
        }
        pollInFlight = false;
    }

    function showSection(sectionName) {
        stopPushPolling();
        clearAlert();
        loginSection.classList.add("hidden");
        mfaSection.classList.add("hidden");
        syncSection.classList.add("hidden");

        if (sectionName === "login") {
            loginSection.classList.remove("hidden");
        } else if (sectionName === "mfa") {
            mfaSection.classList.remove("hidden");
        } else if (sectionName === "sync") {
            syncSection.classList.remove("hidden");
            updateSyncButtonState();
        }
    }

    function updateSyncButtonState() {
        syncBtn.disabled = !confirmCheckbox.checked;
    }

    async function fetchCsrfToken() {
        const res = await fetch("/api/csrf-token", { credentials: "same-origin" });
        const data = await res.json();
        csrfToken = data.csrf_token || "";
    }

    async function postJson(url, payload) {
        if (!csrfToken) {
            await fetchCsrfToken();
        }
        const res = await fetch(url, {
            method: "POST",
            credentials: "same-origin",
            headers: {
                "Content-Type": "application/json",
                "X-CSRFToken": csrfToken
            },
            body: JSON.stringify(payload)
        });
        const data = await res.json().catch(() => ({}));
        return { ok: res.ok, status: res.status, data };
    }

    function updateGoogleAuthUi(data) {
        const mode = data.google_auth_mode || "none";
        googleConnectBtn.classList.add("hidden");
        googleDisconnectBtn.classList.add("hidden");

        if (mode === "oauth") {
            googleAuthBar.classList.remove("hidden");
            googleAuthTitle.textContent = "Google Sheets Connected";
            googleAuthDesc.textContent = "Authenticated via Google OAuth";
            googleDisconnectBtn.classList.remove("hidden");
        } else if (mode === "oauth_unauthenticated" || (mode === "service_account" && data.has_oauth_client_secret)) {
            googleAuthBar.classList.remove("hidden");
            googleAuthTitle.textContent =
                mode === "service_account"
                    ? "Google Sheets (Service Account)"
                    : "Connect Google Sheets";
            googleAuthDesc.textContent =
                mode === "service_account"
                    ? "Or sign in with your Google account via OAuth"
                    : "Sign in with Google OAuth to authorize sheet updates";
            googleConnectBtn.classList.remove("hidden");
        } else {
            googleAuthBar.classList.add("hidden");
        }
    }

    async function checkStatus() {
        try {
            const res = await fetch("/api/status", { credentials: "same-origin" });
            const data = await res.json();

            if (Array.isArray(data.default_exclude_tickers) && !excludeTextarea.value.trim()) {
                excludeTextarea.value = data.default_exclude_tickers.join(", ");
            }

            updateGoogleAuthUi(data);

            systemReady = Boolean(data.ready);
            if (systemReady) {
                const modeLabel =
                    data.google_auth_mode === "oauth"
                        ? "Google OAuth"
                        : "Service Account";
                statusPill.className = "status-pill status-ready";
                statusText.textContent = "System Ready";
                statusPill.title = `Google Sheets URL and ${modeLabel} credentials ready.`;
                configWarning.classList.add("hidden");
            } else {
                statusPill.className = "status-pill status-missing";
                statusText.textContent = "Missing Configuration";
                const missingList = (data.missing || []).join(" & ");
                statusPill.title = `Missing: ${missingList}`;
                configWarning.textContent = `Missing required configuration: ${missingList}.`;
                configWarning.classList.remove("hidden");
            }

            if (data.authenticated) {
                showSection("sync");
                await loadAccounts();
            }
        } catch (err) {
            statusPill.className = "status-pill status-missing";
            statusText.textContent = "Server Unreachable";
            showAlert("Unable to reach the local Flask server.");
        }
    }

    function enterMfaMode(challengeType) {
        showSection("mfa");
        mfaPromptMode.classList.add("hidden");
        mfaCodeMode.classList.add("hidden");

        if (challengeType === "prompt") {
            mfaSubtitle.textContent = "Open your Robinhood app and approve the login prompt.";
            mfaPromptMode.classList.remove("hidden");
            startPushPolling();
        } else {
            const channel = challengeType === "email" ? "email" : "SMS";
            mfaSubtitle.textContent = `Enter the 6-digit verification code sent via ${channel}.`;
            mfaCodeMode.classList.remove("hidden");
            mfaCodeInput.value = "";
            mfaCodeInput.focus();
        }
    }

    function startPushPolling() {
        stopPushPolling();
        pollTimer = setInterval(async () => {
            if (pollInFlight) return;
            pollInFlight = true;
            try {
                const { ok, data } = await postJson("/api/mfa_poll", {
                    username: savedUsername,
                    password: savedPassword
                });
                if (ok && data.status === "success") {
                    stopPushPolling();
                    await onLoginSuccess();
                } else if (!ok || data.status === "error") {
                    stopPushPolling();
                    showAlert(data.message || "Push approval failed. Try SMS instead.");
                }
            } catch (err) {
                stopPushPolling();
                showAlert("Network error while checking approval status.");
            } finally {
                pollInFlight = false;
            }
        }, 3000);
    }

    async function onLoginSuccess() {
        savedPassword = "";
        passwordInput.value = "";
        showSection("sync");
        await loadAccounts();
    }

    async function loadAccounts() {
        accountSelect.innerHTML = '<option value="">Loading accounts...</option>';
        accountSelect.disabled = true;
        try {
            const res = await fetch("/api/accounts", { credentials: "same-origin" });
            const data = await res.json();
            if (res.status === 401) {
                showSection("login");
                showAlert(data.message || "Session expired. Please sign in again.");
                return;
            }
            if (!res.ok || data.status !== "success") {
                throw new Error(data.message || "Failed to load accounts.");
            }

            const accounts = data.accounts || [];
            accountSelect.innerHTML = "";
            if (accounts.length === 0) {
                const opt = document.createElement("option");
                opt.value = "";
                opt.textContent = "No active brokerage accounts found";
                accountSelect.appendChild(opt);
            } else {
                accounts.forEach((acc) => {
                    const opt = document.createElement("option");
                    opt.value = acc.account_number;
                    opt.textContent = acc.label;
                    accountSelect.appendChild(opt);
                });
            }
        } catch (err) {
            accountSelect.innerHTML = '<option value="">Failed to load accounts</option>';
            showAlert(err.message || "Error loading Robinhood accounts.");
        } finally {
            accountSelect.disabled = false;
        }
    }

    function renderSyncSummary(summary) {
        syncResult.className = "result-banner";
        syncResult.innerHTML = `
            <div class="result-title">Sync completed on worksheet "${escapeHtml(summary.worksheet || "testing-agent")}"</div>
            <div class="result-grid">
                <div class="result-stat"><span>Holdings Updated</span><strong>${summary.updated_holdings ?? 0}</strong></div>
                <div class="result-stat"><span>New Holdings Added</span><strong>${summary.added_holdings ?? 0}</strong></div>
                <div class="result-stat"><span>Tracked Stocks Sold</span><strong>${summary.marked_sold ?? 0}</strong></div>
                <div class="result-stat"><span>Untracked Sells Added</span><strong>${summary.added_untracked_sells ?? 0}</strong></div>
                <div class="result-stat"><span>Excluded Skipped</span><strong>${summary.skipped_excluded ?? 0}</strong></div>
                <div class="result-stat"><span>Batch Ranges Written</span><strong>${summary.total_range_updates ?? 0}</strong></div>
            </div>
        `;
        syncResult.classList.remove("hidden");
    }

    function escapeHtml(str) {
        return String(str)
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#39;");
    }

    // Event Listeners
    loginForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        clearAlert();

        savedUsername = usernameInput.value.trim();
        savedPassword = passwordInput.value;

        setButtonLoading(loginBtn, true, "Signing in...");
        try {
            const { ok, data } = await postJson("/api/login", {
                username: savedUsername,
                password: savedPassword
            });

            if (ok && data.status === "success") {
                await onLoginSuccess();
            } else if (ok && data.status === "mfa_required") {
                enterMfaMode(data.challenge_type || "sms");
            } else {
                showAlert(data.message || "Login failed. Check your credentials.");
            }
        } catch (err) {
            showAlert("Network error during login.");
        } finally {
            setButtonLoading(loginBtn, false);
        }
    });

    mfaForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        clearAlert();

        const code = mfaCodeInput.value.trim();
        if (!code) {
            showAlert("Please enter your verification code.");
            return;
        }

        setButtonLoading(mfaVerifyBtn, true, "Verifying...");
        try {
            const { ok, data } = await postJson("/api/mfa", {
                code,
                username: savedUsername,
                password: savedPassword
            });
            if (ok && data.status === "success") {
                await onLoginSuccess();
            } else {
                showAlert(data.message || "Verification failed. Please try again.");
            }
        } catch (err) {
            showAlert("Network error verifying code.");
        } finally {
            setButtonLoading(mfaVerifyBtn, false);
        }
    });

    mfaFallbackBtn.addEventListener("click", async () => {
        clearAlert();
        stopPushPolling();
        setButtonLoading(mfaFallbackBtn, true, "Switching to SMS...");
        try {
            const { ok, data } = await postJson("/api/mfa_fallback", {});
            if (ok && data.status === "success") {
                enterMfaMode(data.challenge_type || "sms");
            } else {
                showAlert(data.message || "Could not switch to SMS fallback.");
                startPushPolling();
            }
        } catch (err) {
            showAlert("Network error requesting SMS fallback.");
            startPushPolling();
        } finally {
            setButtonLoading(mfaFallbackBtn, false);
        }
    });

    mfaBackBtn.addEventListener("click", () => {
        savedPassword = "";
        showSection("login");
    });

    applyDefaultBtn.addEventListener("click", () => {
        excludeTextarea.value = DEFAULT_EXCLUDE_TICKERS.join(", ");
        confirmCheckbox.checked = false;
        updateSyncButtonState();
    });

    excludeTextarea.addEventListener("input", () => {
        confirmCheckbox.checked = false;
        updateSyncButtonState();
    });

    confirmCheckbox.addEventListener("change", updateSyncButtonState);

    sheetUrlInput.addEventListener("input", () => {
        try {
            localStorage.setItem("rh_google_sheet_url", sheetUrlInput.value.trim());
        } catch (_) {
            // Ignore storage errors in private browsing
        }
    });

    syncForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        clearAlert();
        syncResult.classList.add("hidden");

        const sheetUrl = sheetUrlInput.value.trim();
        if (!sheetUrl) {
            showAlert("Please enter your Google Sheet URL before syncing.");
            sheetUrlInput.focus();
            return;
        }

        if (!confirmCheckbox.checked) {
            showAlert("Please confirm the list of excluded stocks before syncing.");
            return;
        }

        try {
            localStorage.setItem("rh_google_sheet_url", sheetUrl);
        } catch (_) {
            // Ignore storage errors
        }

        const excludeList = excludeTextarea.value
            .split(",")
            .map((t) => t.trim().toUpperCase())
            .filter(Boolean);

        setButtonLoading(syncBtn, true, "Syncing Portfolio...");
        try {
            const { ok, status, data } = await postJson("/api/sync", {
                sheet_url: sheetUrl,
                account_number: accountSelect.value,
                worksheet_name: worksheetInput.value.trim(),
                exclude_tickers: excludeList
            });

            if (status === 401) {
                showSection("login");
                showAlert(data.message || "Robinhood session expired. Please sign in again.");
                return;
            }

            if (ok && data.status === "success") {
                renderSyncSummary(data.summary || {});
            } else {
                syncResult.className = "result-banner result-error";
                syncResult.textContent = data.message || "Sync failed.";
                syncResult.classList.remove("hidden");
            }
        } catch (err) {
            syncResult.className = "result-banner result-error";
            syncResult.textContent = "Network error during sync.";
            syncResult.classList.remove("hidden");
        } finally {
            setButtonLoading(syncBtn, false);
            updateSyncButtonState();
        }
    });

    googleDisconnectBtn.addEventListener("click", async () => {
        clearAlert();
        googleDisconnectBtn.disabled = true;
        try {
            const { ok, data } = await postJson("/api/google/disconnect", {});
            if (ok && data.status === "success") {
                showAlert("Disconnected Google OAuth account.", "success");
                await checkStatus();
            } else {
                showAlert(data.message || "Failed to disconnect Google account.");
            }
        } catch (err) {
            showAlert("Network error disconnecting Google account.");
        } finally {
            googleDisconnectBtn.disabled = false;
        }
    });

    function handleOAuthRedirectParams() {
        const params = new URLSearchParams(window.location.search);
        const authStatus = params.get("google_auth");
        const authMessage = params.get("message");
        if (!authStatus) {
            return;
        }
        if (authStatus === "success") {
            showAlert("Google Sheets connected successfully via OAuth!", "success");
        } else if (authStatus === "error") {
            showAlert(authMessage || "Google OAuth sign-in failed.", "error");
        }
        window.history.replaceState({}, document.title, window.location.pathname);
    }

    // Initialize
    (async () => {
        if (!excludeTextarea.value.trim()) {
            excludeTextarea.value = DEFAULT_EXCLUDE_TICKERS.join(", ");
        }
        if (!sheetUrlInput.value.trim()) {
            try {
                const savedUrl = localStorage.getItem("rh_google_sheet_url");
                if (savedUrl) {
                    sheetUrlInput.value = savedUrl;
                }
            } catch (_) {
                // Ignore storage errors
            }
        }
        await fetchCsrfToken();
        await checkStatus();
        handleOAuthRedirectParams();
    })();
})();
