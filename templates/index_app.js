const { useEffect, useMemo, useRef, useState } = React;
const { createRoot } = ReactDOM;
const { MemoryRouter, Routes, Route, useNavigate } = ReactRouterDOM;

function isoDate(date) {
    const year = date.getFullYear();
    const month = `${date.getMonth() + 1}`.padStart(2, "0");
    const day = `${date.getDate()}`.padStart(2, "0");
    return `${year}-${month}-${day}`;
}

function shiftDays(days) {
    const date = new Date();
    date.setDate(date.getDate() + days);
    return date;
}

function lastDaysRange(days) {
    return {
        date_from: isoDate(shiftDays(-(days - 1))),
        date_to: isoDate(new Date()),
    };
}

const DEFAULT_SETTINGS = {
    email: "",
    auth_code: "",
    api_key: "",
    save_path: "",
    company: "",
    remember_settings: true,
};

const DEFAULT_RUN_SETTINGS = {
    ...lastDaysRange(30),
    quick_range: "last_30_days",
};

const DEFAULT_PROGRESS = {
    progress: 0,
    status_text: "等待任务开始...",
    logs: [],
    stats: { emails: 0, invoices: 0, errors: 0 },
    is_running: false,
    run_state: "idle",
    last_error: "",
    stop_requested: false,
    can_stop: false,
    quota_exhausted: false,
    quota_message: "",
    build_identity: null,
};

const APP_BRAND = {
    name: "InvoiceFlowAI",
    subtitle: "AI发票管家",
};

const APP_VISIBLE_COPY = {
    topSubtitle: "AI发票管家",
    footerVersion: "InvoiceFlowAI",
    githubLabel: "项目主页",
    githubUrl: "https://github.com/EthanYoQ/Invoice-Downloader",
};

const ZHIPU_PLATFORM_URL = "https://bigmodel.cn/pricing";
const EMAIL_DOMAIN_OPTIONS = [
    { value: "qq.com", label: "qq.com" },
    { value: "163.com", label: "163.com" },
];

const DISCLAIMER_SOFTWARE_ITEMS = [
    "本软件用于票据整理、归档与复核辅助处理。",
    "本软件不附带任何真实邮箱凭据或 API Key。",
    "请仅填写并使用你自己的邮箱授权信息与 API Key。",
    "涉及报销、入账或合规判断的重要票据，请务必进行人工复核。",
];

const DISCLAIMER_ITEMS = [
    "本工具用于票据整理与归档辅助，识别结果应结合业务流程进行复核。",
    "对于识别、归档、遗漏、误判及由此产生的后果，工具方不承担责任。",
    "使用者应自行遵守所在公司关于大模型、API 使用和数据安全管理的规定。",
    "涉及报销、入账或合规判断的重要票据，请务必进行人工复核。",
];

const UI_COPY = {
    shell: {
        close: "关闭程序",
        closing: "正在关闭...",
        closeFailed: "关闭程序失败，请稍后重试。",
        minimize: "最小化窗口",
        minimizing: "正在最小化...",
        minimizeFailed: "最小化窗口失败，请稍后重试。",
        maximize: "最大化窗口",
        maximizing: "正在最大化...",
        maximizeFailed: "最大化窗口失败，请稍后重试。",
    },
    navigation: [
        { key: "settings", label: "启动配置", icon: "tune", path: "/" },
        { key: "processing", label: "处理中心", icon: "sync", path: "/processing" },
        { key: "analysis", label: "结果分析", icon: "fact_check", path: "/analysis" },
    ],
    pages: {
        settings: {
            title: "启动配置",
            description: "填好邮箱和保存位置，选择日期范围后开始提取发票。",
            bootstrapMessage: "正在读取本机保存的配置，请稍候。",
            bootstrapFailed: "读取配置失败，请重启程序后再试。",
            controlledNotice: "本次为指定复跑，保存位置和日期范围已固定，不能修改。",
            startBlocked: "填写完整后才能开始提取。",
        },
        processing: {
            title: "处理中心",
            closeHint: "处理过程中关闭程序会直接结束任务。需要中途停下时，请先点“停止运行”。",
            currentStep: "当前步骤",
            stopNotice: "已收到停止指令，当前邮件或当前文件处理完成后将结束任务。",
            emptyLog: "还没有处理记录。开始提取后，每一步都会显示在这里。",
        },
        analysis: {
            title: "结果分析",
        },
    },
};

function joinClasses(...values) {
    return values.filter(Boolean).join(" ");
}

function sleep(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
}

function openExternalUrl(url) {
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.target = "_blank";
    anchor.rel = "noopener noreferrer";
    document.body.appendChild(anchor);
    anchor.click();
    document.body.removeChild(anchor);
}

async function waitForApi() {
    for (let attempt = 0; attempt < 120; attempt += 1) {
        if (window.pywebview && window.pywebview.api) {
            return window.pywebview.api;
        }
        await sleep(100);
    }
    throw new Error("桌面接口尚未就绪，请稍后重试。");
}

async function waitForApiMethod(method) {
    const api = await waitForApi();
    for (let attempt = 0; attempt < 120; attempt += 1) {
        if (typeof api[method] === "function") {
            return api[method].bind(api);
        }
        await sleep(100);
    }
    throw new Error(`缺少后端接口: ${method}`);
}

async function callApi(method, ...args) {
    const callTarget = await waitForApiMethod(method);
    return callTarget(...args);
}

function validateEmail(email) {
    const value = String(email || "").trim();
    if (!value) {
        return "请输入邮箱地址。";
    }
    if (!/@(qq|163)\.com$/i.test(value)) {
        return "当前支持 QQ 邮箱和 163 邮箱。";
    }
    return "";
}

/* COMPANY_MAP removed — company is now free-text input */

function validateDateRange(dateFrom, dateTo) {
    const pattern = /^\d{4}-\d{2}-\d{2}$/;
    if (!pattern.test(String(dateFrom || ""))) {
        return "开始日期格式必须为 YYYY-MM-DD。";
    }
    if (!pattern.test(String(dateTo || ""))) {
        return "结束日期格式必须为 YYYY-MM-DD。";
    }
    if (dateFrom > dateTo) {
        return "开始日期不能晚于结束日期。";
    }
    return "";
}

function maskEmail(email) {
    const value = String(email || "");
    const [name, domain] = value.split("@");
    if (!name || !domain) {
        return value || "--";
    }
    if (name.length <= 2) {
        return `${name[0] || ""}***@${domain}`;
    }
    return `${name.slice(0, 2)}***@${domain}`;
}

function safeText(value, fallback = "--") {
    return value === undefined || value === null || value === "" ? fallback : String(value);
}

function preferNonEmpty(...values) {
    for (const value of values) {
        if (value !== undefined && value !== null && String(value).trim() !== "") {
            return value;
        }
    }
    return "";
}

function fileNameFromPath(path, fallback = "未命名文件") {
    const value = String(path || "");
    if (!value) {
        return fallback;
    }
    const parts = value.split(/[/\\]/);
    return parts[parts.length - 1] || fallback;
}

function parentFolder(path) {
    const value = String(path || "");
    if (!value) {
        return "";
    }
    return value.replace(/[/\\][^/\\]+$/, "");
}

const SESSION_SETTINGS_KEY = "invoiceflow.session.settings";
const SESSION_RUN_SETTINGS_KEY = "invoiceflow.session.runSettings";
const CONTROLLED_AUTOSTART_PREFIX = "invoiceflow.controlledAutostart";

function readSessionValue(key) {
    try {
        const raw = window.sessionStorage.getItem(key);
        return raw ? JSON.parse(raw) : {};
    } catch (error) {
        return {};
    }
}

function writeSessionValue(key, value) {
    try {
        window.sessionStorage.setItem(key, JSON.stringify(value || {}));
    } catch (error) {
        console.warn("Failed to write session state", error);
    }
}

function hasExplicitQaRunContext(runContext) {
    return !!(runContext && runContext.explicit_run_context && runContext.controlled_run);
}

function shouldAutostartControlledRun(runContext) {
    return !!(hasExplicitQaRunContext(runContext) && runContext.autostart_enabled);
}

function controlledAutostartStateKey(runContext) {
    const token = safeText((runContext && runContext.autostart_token) || "", "").trim();
    const runId = safeText((runContext && runContext.run_id) || "", "").trim();
    return [CONTROLLED_AUTOSTART_PREFIX, token || runId || "default"].join(".");
}

function markControlledAutostartConsumed(runContext) {
    writeSessionValue(controlledAutostartStateKey(runContext), {
        consumed: true,
        consumed_at: new Date().toISOString(),
    });
}

function isControlledAutostartConsumed(runContext) {
    const payload = readSessionValue(controlledAutostartStateKey(runContext));
    return !!payload.consumed;
}

function buildPersistPayload(settings, runSettings, runContext) {
    const payload = {
        ...DEFAULT_SETTINGS,
        ...DEFAULT_RUN_SETTINGS,
        ...(runSettings || {}),
        ...(settings || {}),
    };

    if (hasExplicitQaRunContext(runContext)) {
        if (runContext.locked_output_path) {
            payload.save_path = runContext.locked_output_path;
        }
        if (runContext.locked_date_from) {
            payload.date_from = runContext.locked_date_from;
        }
        if (runContext.locked_date_to) {
            payload.date_to = runContext.locked_date_to;
        }
    }

    return payload;
}

async function loadShellState() {
    const [settingsRes, runContextRes] = await Promise.all([
        callApi("load_user_settings"),
        callApi("get_run_context").catch(() => ({})),
    ]);

    const storedPayload = Object.assign({}, DEFAULT_SETTINGS, DEFAULT_RUN_SETTINGS, (settingsRes && settingsRes.settings) || {});
    const sessionSettings = readSessionValue(SESSION_SETTINGS_KEY);
    const sessionRunSettings = readSessionValue(SESSION_RUN_SETTINGS_KEY);
    const runContext = runContextRes || {};

    const settings = {
        email: preferNonEmpty(sessionSettings.email, storedPayload.email),
        // Sensitive values must not be revived from WebView session state.
        auth_code: preferNonEmpty(storedPayload.auth_code),
        api_key: preferNonEmpty(storedPayload.api_key),
        save_path: preferNonEmpty(sessionSettings.save_path, storedPayload.save_path),
        company: preferNonEmpty(sessionSettings.company, storedPayload.company),
        remember_settings: sessionSettings.remember_settings === undefined
            ? storedPayload.remember_settings !== false
            : sessionSettings.remember_settings !== false,
    };

    const runSettings = {
        date_from: preferNonEmpty(sessionRunSettings.date_from, storedPayload.date_from, DEFAULT_RUN_SETTINGS.date_from),
        date_to: preferNonEmpty(sessionRunSettings.date_to, storedPayload.date_to, DEFAULT_RUN_SETTINGS.date_to),
        quick_range: preferNonEmpty(sessionRunSettings.quick_range, storedPayload.quick_range, "last_30_days"),
    };

    if (hasExplicitQaRunContext(runContext)) {
        if (runContext.locked_email) {
            settings.email = runContext.locked_email;
        }
        if (runContext.locked_output_path) {
            settings.save_path = runContext.locked_output_path;
        }
        if (runContext.locked_date_from) {
            runSettings.date_from = runContext.locked_date_from;
        }
        if (runContext.locked_date_to) {
            runSettings.date_to = runContext.locked_date_to;
        }
    }

    return { settings, runSettings, runContext };
}

async function persistUserSettings(settings, runSettings, runContext) {
    const payload = buildPersistPayload(settings, runSettings, runContext);
    writeSessionValue(SESSION_SETTINGS_KEY, {
        email: payload.email || "",
        save_path: payload.save_path || "",
        company: payload.company || "",
        remember_settings: payload.remember_settings !== false,
    });
    writeSessionValue(SESSION_RUN_SETTINGS_KEY, {
        date_from: payload.date_from || "",
        date_to: payload.date_to || "",
        quick_range: payload.quick_range || DEFAULT_RUN_SETTINGS.quick_range,
    });

    if (payload.remember_settings === false) {
        return callApi("save_user_settings", { remember_settings: false });
    }
    return callApi("save_user_settings", payload);
}

function toneFromAsyncStatus(status) {
    if (status === "success") return "success";
    if (status === "error") return "error";
    if (status === "testing") return "info";
    return "info";
}

function splitEmailAddress(email) {
    const value = String(email || "").trim();
    const [username = "", rawDomain = ""] = value.split("@");
    const domain = rawDomain === "163.com" ? "163.com" : "qq.com";
    return { username, domain };
}

function resolveGroupTone(groupKey) {
    if (groupKey === "manual_review") return "tag--warning";
    if (groupKey === "retained_record") return "tag--info";
    if (groupKey === "processing_error") return "tag--error";
    return "";
}

function resolveLogToneClass(log) {
    const sample = `${String(log && log.color || "")} ${String(log && log.type || "")}`.toLowerCase();
    if (sample.includes("error") || sample.includes("red")) return "log-kind log-kind--error";
    if (sample.includes("warning") || sample.includes("warn") || sample.includes("amber") || sample.includes("orange")) return "log-kind log-kind--warning";
    if (sample.includes("success") || sample.includes("green") || sample.includes("emerald")) return "log-kind log-kind--success";
    if (sample.includes("info") || sample.includes("blue") || sample.includes("cyan")) return "log-kind log-kind--info";
    return "log-kind";
}

function formatLogTime(value) {
    return safeText(value, "").replace(/^\[|\]$/g, "") || "--";
}

function formatLogKind(value) {
    return safeText(value, "LOG").replace(/[:：]\s*$/, "");
}

function clampPercent(value) {
    const number = Number(value);
    if (!Number.isFinite(number)) return 0;
    return Math.min(100, Math.max(0, Math.round(number)));
}

// 切换页面会重新挂载处理中心，前端计时起点放在模块级才能跨页面保留。
const runClock = { startedAt: 0, frozenSeconds: null };

function resetRunClock() {
    runClock.startedAt = 0;
    runClock.frozenSeconds = null;
}

function resolveElapsedSeconds(progress) {
    const reported = progress ? progress.elapsed_seconds : undefined;
    if (reported !== undefined && reported !== null && reported !== "" && Number.isFinite(Number(reported))) {
        return Math.max(0, Number(reported));
    }
    if (progress && progress.is_running) {
        if (!runClock.startedAt) runClock.startedAt = Date.now();
        runClock.frozenSeconds = null;
        return (Date.now() - runClock.startedAt) / 1000;
    }
    if (runClock.startedAt && runClock.frozenSeconds === null) {
        runClock.frozenSeconds = (Date.now() - runClock.startedAt) / 1000;
    }
    return runClock.frozenSeconds;
}

function formatElapsed(seconds) {
    if (seconds === null || seconds === undefined || !Number.isFinite(Number(seconds))) return "--";
    const total = Math.floor(Number(seconds));
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    const secs = total % 60;
    if (hours > 0) return `${hours} 小时 ${minutes} 分`;
    if (minutes > 0) return `${minutes} 分 ${secs} 秒`;
    return `${secs} 秒`;
}

function Icon({ name, className = "" }) {
    return <span className={joinClasses("material-symbols-outlined", className)} aria-hidden="true">{name}</span>;
}

const NOTICE_ICONS = { info: "info", warning: "warning", error: "error", success: "check_circle" };

function NoticeBox({ tone = "info", onClose, children }) {
    return (
        <div className={joinClasses("notice", `notice--${tone}`)} role={tone === "error" ? "alert" : "status"}>
            <Icon name={NOTICE_ICONS[tone] || "info"} />
            <div className="notice__text">{children}</div>
            {onClose ? (
                <button type="button" className="notice__close" onClick={onClose} aria-label="关闭提示" title="关闭提示">
                    <Icon name="close" />
                </button>
            ) : null}
        </div>
    );
}

function InlineStatus({ tone = "info", children }) {
    const icon = tone === "success" ? "check_circle" : tone === "error" ? "error" : "info";
    return (
        <div className={joinClasses("inline-status", `inline-status--${tone}`)} role="status">
            <Icon name={icon} />
            <span>{children}</span>
        </div>
    );
}

function Card({ title, aside, className = "", children }) {
    return (
        <section className={joinClasses("card", className)}>
            <div className="card__head">
                <span>{title}</span>
                {aside ? <small>{aside}</small> : null}
            </div>
            <div className="card__body">{children}</div>
        </section>
    );
}

function LockedMark() {
    return (
        <>
            <Icon name="lock" />
            <span>已固定</span>
        </>
    );
}

function SecretInput({ label, value, placeholder, visible, onToggle, onChange }) {
    const toggleLabel = `${visible ? "隐藏" : "显示"}${label}`;
    return (
        <div className="input">
            <input type={visible ? "text" : "password"} className="mono" aria-label={label} placeholder={placeholder} value={value} onChange={(event) => onChange(event.target.value)} />
            <button type="button" className="input__button" onClick={onToggle} aria-label={toggleLabel} title={toggleLabel}>
                <Icon name={visible ? "visibility" : "visibility_off"} />
            </button>
        </div>
    );
}

function DateField({ label, value, onChange, disabled = false, invalid = false }) {
    const inputRef = useRef(null);

    function openPicker() {
        if (disabled || !inputRef.current) return;
        if (typeof inputRef.current.showPicker === "function") {
            try {
                inputRef.current.showPicker();
                return;
            } catch (error) {
                // Fall back to focus/click on runtimes without showPicker support.
            }
        }
        inputRef.current.focus();
        inputRef.current.click();
    }

    return (
        <div className={joinClasses("input", "input--date", disabled && "is-readonly", invalid && "is-invalid")}>
            <input
                ref={inputRef}
                type="date"
                aria-label={label}
                value={value}
                onChange={(event) => onChange(event.target.value)}
                onClick={openPicker}
                disabled={disabled}
            />
            <button type="button" className="input__button" onClick={openPicker} disabled={disabled} aria-label={`选择${label}`} title={`选择${label}`}>
                <Icon name="calendar_month" />
            </button>
        </div>
    );
}

function AppWindowChrome({ onError }) {
    const [closing, setClosing] = useState(false);
    const [minimizing, setMinimizing] = useState(false);
    const [maximizing, setMaximizing] = useState(false);
    const busy = minimizing || maximizing || closing;

    async function handleMinimize() {
        if (minimizing) return;
        setMinimizing(true);
        try {
            const result = await callApi("minimize_window");
            if (!result || !result.success) {
                throw new Error((result && result.message) || UI_COPY.shell.minimizeFailed);
            }
        } catch (error) {
            onError(error.message || UI_COPY.shell.minimizeFailed);
        } finally {
            setMinimizing(false);
        }
    }

    async function handleMaximize() {
        if (maximizing) return;
        setMaximizing(true);
        try {
            const result = await callApi("maximize_window");
            if (!result || !result.success) {
                throw new Error((result && result.message) || UI_COPY.shell.maximizeFailed);
            }
        } catch (error) {
            onError(error.message || UI_COPY.shell.maximizeFailed);
        } finally {
            setMaximizing(false);
        }
    }

    async function handleClose() {
        if (closing) return;
        setClosing(true);
        try {
            const result = await callApi("close_window");
            if (!result || !result.success) {
                throw new Error((result && result.message) || UI_COPY.shell.closeFailed);
            }
        } catch (error) {
            setClosing(false);
            onError(error.message || UI_COPY.shell.closeFailed);
        }
    }

    return (
        <header className="titlebar">
            <div className="window-drag-region">
                <Icon name="receipt_long" />
                <span>{APP_BRAND.name}</span>
                <span className="titlebar__sub">{APP_BRAND.subtitle}</span>
            </div>
            <div className="window-controls">
                <button
                    type="button"
                    className="window-traffic-button window-traffic-button--minimize"
                    onClick={handleMinimize}
                    disabled={busy}
                    aria-label={minimizing ? UI_COPY.shell.minimizing : UI_COPY.shell.minimize}
                    title={minimizing ? UI_COPY.shell.minimizing : UI_COPY.shell.minimize}
                >
                    <Icon name="remove" />
                </button>
                <button
                    type="button"
                    className="window-traffic-button window-traffic-button--maximize"
                    onClick={handleMaximize}
                    disabled={busy}
                    aria-label={maximizing ? UI_COPY.shell.maximizing : UI_COPY.shell.maximize}
                    title={maximizing ? UI_COPY.shell.maximizing : UI_COPY.shell.maximize}
                >
                    <Icon name="crop_square" />
                </button>
                <button
                    type="button"
                    className="window-traffic-button window-traffic-button--close"
                    onClick={handleClose}
                    disabled={busy}
                    aria-label={closing ? UI_COPY.shell.closing : UI_COPY.shell.close}
                    title={closing ? UI_COPY.shell.closing : UI_COPY.shell.close}
                >
                    <Icon name="close" />
                </button>
            </div>
        </header>
    );
}

function Sidebar({ active, onOpenDisclaimer }) {
    const navigate = useNavigate();

    return (
        <aside className="sidebar">
            <nav className="nav">
                {UI_COPY.navigation.map((item) => (
                    <button
                        key={item.key}
                        type="button"
                        className={joinClasses("nav__item", active === item.key && "is-active")}
                        aria-current={active === item.key ? "page" : undefined}
                        onClick={() => navigate(item.path)}
                    >
                        <Icon name={item.icon} />
                        <span>{item.label}</span>
                    </button>
                ))}
            </nav>
            <div className="sidebar__foot">
                <button type="button" className="sidebar__link" onClick={() => navigate("/")}>
                    <Icon name="home" />
                    <span>回到首页</span>
                </button>
                <button type="button" className="sidebar__link" onClick={onOpenDisclaimer}>
                    <Icon name="gavel" />
                    <span>免责声明</span>
                </button>
                <button type="button" className="sidebar__link" onClick={() => openExternalUrl(APP_VISIBLE_COPY.githubUrl)}>
                    <Icon name="open_in_new" />
                    <span>{APP_VISIBLE_COPY.githubLabel}</span>
                </button>
                <p className="sidebar__version">{APP_VISIBLE_COPY.footerVersion}</p>
            </div>
        </aside>
    );
}

function AppShell({ active, onOpenDisclaimer, title, description, commandLeft, commandRight, children }) {
    const [shellError, setShellError] = useState("");

    return (
        <div className="app-window">
            <AppWindowChrome onError={setShellError} />
            <div className="app-body">
                <Sidebar active={active} onOpenDisclaimer={onOpenDisclaimer} />
                <main className="app-main">
                    <div className="page-head">
                        <div>
                            <h1>{title}</h1>
                            {description ? <p>{description}</p> : null}
                        </div>
                    </div>
                    <div className="page-content">
                        {shellError ? <NoticeBox tone="error" onClose={() => setShellError("")}>{shellError}</NoticeBox> : null}
                        {children}
                    </div>
                    {commandLeft || commandRight ? (
                        <footer className="command-bar">
                            <div className="command-bar__group">{commandLeft}</div>
                            <div className="command-bar__group command-bar__group--end">{commandRight}</div>
                        </footer>
                    ) : null}
                </main>
            </div>
        </div>
    );
}

function BootstrapStatePage({ onOpenDisclaimer, tone, message }) {
    return (
        <AppShell active="settings" onOpenDisclaimer={onOpenDisclaimer} title={UI_COPY.pages.settings.title}>
            <div className="state-page">
                <NoticeBox tone={tone}>{message}</NoticeBox>
            </div>
        </AppShell>
    );
}

function DisclaimerDialog({ open, onClose }) {
    useEffect(() => {
        if (!open) return undefined;
        function handleKeydown(event) {
            if (event.key === "Escape") onClose();
        }
        window.addEventListener("keydown", handleKeydown);
        return () => window.removeEventListener("keydown", handleKeydown);
    }, [open, onClose]);

    if (!open) return null;

    return (
        <div className="modal-overlay" onClick={onClose}>
            <div className="modal" role="dialog" aria-modal="true" aria-labelledby="disclaimer-title" onClick={(event) => event.stopPropagation()}>
                <div className="modal__head">
                    <h2 id="disclaimer-title">免责声明</h2>
                    <button type="button" className="input__button" onClick={onClose} aria-label="关闭" title="关闭">
                        <Icon name="close" />
                    </button>
                </div>
                <div className="modal__body">
                    <section>
                        <p className="modal__label">软件说明</p>
                        <ul className="modal__list">
                            {DISCLAIMER_SOFTWARE_ITEMS.map((item) => <li key={item}>{item}</li>)}
                        </ul>
                    </section>
                    <section>
                        <p className="modal__label">风险提示</p>
                        <ul className="modal__list">
                            {DISCLAIMER_ITEMS.map((item) => <li key={item}>{item}</li>)}
                        </ul>
                    </section>
                </div>
                <div className="modal__foot">
                    <button type="button" className="btn btn--primary" onClick={onClose}>我已知晓</button>
                </div>
            </div>
        </div>
    );
}

function SettingsPage({ onOpenDisclaimer }) {
    const navigate = useNavigate();
    const [settings, setSettings] = useState(DEFAULT_SETTINGS);
    const [runSettings, setRunSettings] = useState(DEFAULT_RUN_SETTINGS);
    const [runContext, setRunContext] = useState({ controlled_run: false, explicit_run_context: false });
    const [showAuthCode, setShowAuthCode] = useState(false);
    const [showApiKey, setShowApiKey] = useState(false);
    const [pageError, setPageError] = useState("");
    const [emailStatus, setEmailStatus] = useState({ status: "idle", message: "" });
    const [apiStatus, setApiStatus] = useState({ status: "idle", message: "" });
    const [bootstrapState, setBootstrapState] = useState("bootstrapping");
    const [bootstrapError, setBootstrapError] = useState("");
    const [starting, setStarting] = useState(false);
    const saveTimerRef = useRef(null);
    const autostartTimerRef = useRef(null);
    const autostartTriggeredRef = useRef(false);

    useEffect(() => {
        let active = true;
        (async () => {
            try {
                const state = await loadShellState();
                if (!active) return;
                setSettings(state.settings);
                setRunSettings(state.runSettings);
                setRunContext(state.runContext);
                setBootstrapError("");
                setBootstrapState("bootstrapped");
            } catch (error) {
                if (active) {
                    setBootstrapError(error.message || "初始化设置失败，请重启应用。");
                    setBootstrapState("bootstrap_failed");
                }
            }
        })();
        return () => {
            active = false;
            if (saveTimerRef.current) clearTimeout(saveTimerRef.current);
            if (autostartTimerRef.current) clearTimeout(autostartTimerRef.current);
        };
    }, []);

    useEffect(() => {
        if (bootstrapState !== "bootstrapped") return undefined;
        if (saveTimerRef.current) clearTimeout(saveTimerRef.current);
        saveTimerRef.current = setTimeout(() => {
            persistUserSettings(settings, runSettings, runContext).catch((error) => {
                console.error("Failed to save settings", error);
            });
        }, 400);
        return () => {
            if (saveTimerRef.current) clearTimeout(saveTimerRef.current);
        };
    }, [bootstrapState, settings, runSettings, runContext]);

    const controlledRun = hasExplicitQaRunContext(runContext);
    const emailParts = splitEmailAddress(settings.email);
    const dateError = validateDateRange(runSettings.date_from, runSettings.date_to);
    const canStart = !validateEmail(settings.email)
        && !!settings.auth_code
        && !!settings.api_key
        && !!String(settings.company || "").trim()
        && !!String(settings.save_path || "").trim()
        && !dateError;

    useEffect(() => {
        if (bootstrapState !== "bootstrapped" || starting || autostartTriggeredRef.current || !shouldAutostartControlledRun(runContext)) return undefined;
        if (isControlledAutostartConsumed(runContext)) {
            autostartTriggeredRef.current = true;
            return undefined;
        }
        const delayMs = Math.max(0, Number(runContext.autostart_delay_ms || 0));
        autostartTimerRef.current = setTimeout(() => {
            autostartTriggeredRef.current = true;
            markControlledAutostartConsumed(runContext);
            handleStart();
        }, delayMs);
        return () => {
            if (autostartTimerRef.current) clearTimeout(autostartTimerRef.current);
        };
    }, [bootstrapState, runContext, starting, settings, runSettings]);

    function updateSetting(key, value) {
        setSettings((current) => ({ ...current, [key]: value }));
        setPageError("");
        if (key === "email" || key === "auth_code") setEmailStatus({ status: "idle", message: "" });
        if (key === "email" || key === "api_key") setApiStatus({ status: "idle", message: "" });
    }

    function setDateValue(field, value) {
        setRunSettings((current) => ({ ...current, [field]: value, quick_range: "custom" }));
        setPageError("");
    }

    async function handleChooseDirectory() {
        if (controlledRun) return;
        try {
            const result = await callApi("choose_directory");
            if (result && result.success && result.path) updateSetting("save_path", result.path);
        } catch (error) {
            setPageError(error.message || "选择目录失败。");
        }
    }

    async function handleTestEmailAuth() {
        const emailError = validateEmail(settings.email);
        if (emailError) {
            setEmailStatus({ status: "error", message: emailError });
            return;
        }
        if (!settings.auth_code) {
            setEmailStatus({ status: "error", message: "请输入邮箱授权码。" });
            return;
        }
        setEmailStatus({ status: "testing", message: "正在测试邮箱授权码..." });
        try {
            const result = await callApi("test_email_auth", String(settings.email).trim(), settings.auth_code);
            setEmailStatus({ status: result && result.success ? "success" : "error", message: result && result.message ? result.message : "邮箱授权验证失败。" });
        } catch (error) {
            setEmailStatus({ status: "error", message: error.message || "邮箱授权验证失败。" });
        }
    }

    async function handleTestConnection() {
        if (!settings.api_key) {
            setApiStatus({ status: "error", message: "请输入 GLM API Key。" });
            return;
        }
        setApiStatus({ status: "testing", message: "正在测试 API Key..." });
        try {
            const result = await callApi(
                "test_connection",
                String(settings.email || "").trim(),
                String(settings.auth_code || "").trim(),
                settings.api_key
            );
            setApiStatus({ status: result && result.success ? "success" : "error", message: result && result.message ? result.message : "API Key 测试失败。" });
        } catch (error) {
            setApiStatus({ status: "error", message: error.message || "API Key 测试失败。" });
        }
    }

    async function handleStart() {
        const emailError = validateEmail(settings.email);
        if (emailError) return setPageError(emailError);
        if (!settings.auth_code) return setPageError("请输入邮箱授权码。");
        if (!settings.api_key) return setPageError("请输入 GLM API Key。");
        if (!settings.company || !settings.company.trim()) return setPageError("请填写公司名称。");
        if (!settings.save_path) return setPageError("请选择输出目录。");
        if (dateError) return setPageError(dateError);
        setStarting(true);
        try {
            await persistUserSettings(settings, runSettings, runContext);
            const result = await callApi("start_processing", "", settings.save_path, runSettings.date_from, runSettings.date_to, String(settings.email).trim(), settings.auth_code, settings.api_key);
            if (!result || !result.success) {
                setPageError(result && result.message ? result.message : "任务启动失败。");
                return;
            }
            resetRunClock();
            navigate("/processing");
        } catch (error) {
            setPageError(error.message || "任务启动失败。");
        } finally {
            setStarting(false);
        }
    }

    if (bootstrapState === "bootstrapping") {
        return <BootstrapStatePage onOpenDisclaimer={onOpenDisclaimer} tone="info" message={UI_COPY.pages.settings.bootstrapMessage} />;
    }
    if (bootstrapState === "bootstrap_failed") {
        return <BootstrapStatePage onOpenDisclaimer={onOpenDisclaimer} tone="error" message={bootstrapError || UI_COPY.pages.settings.bootstrapFailed} />;
    }

    const company = String(settings.company || "").trim();
    const emailTesting = emailStatus.status === "testing";
    const apiTesting = apiStatus.status === "testing";
    const savePathHelp = controlledRun
        ? "本次复跑的保存位置已固定。"
        : settings.save_path
            ? "发票原件按类型分文件夹保存在这里，需要你确认的票据放在“待人工复核”文件夹。"
            : "请选择保存发票的文件夹。";

    return (
        <AppShell
            active="settings"
            onOpenDisclaimer={onOpenDisclaimer}
            title={UI_COPY.pages.settings.title}
            description={UI_COPY.pages.settings.description}
            commandLeft={
                <label className="check-row">
                    <input type="checkbox" checked={settings.remember_settings !== false} onChange={(event) => updateSetting("remember_settings", event.target.checked)} />
                    <span>自动记住当前配置</span>
                </label>
            }
            commandRight={
                <>
                    {!canStart && !starting ? <span className="command-bar__hint">{UI_COPY.pages.settings.startBlocked}</span> : null}
                    <button type="button" className="btn btn--primary" data-action="start" onClick={handleStart} disabled={!canStart || starting}>
                        <Icon name={starting ? "hourglass_top" : "play_arrow"} />
                        <span>{starting ? "启动中..." : "开始提取"}</span>
                    </button>
                </>
            }
        >
            {pageError ? <NoticeBox tone="error" onClose={() => setPageError("")}>{pageError}</NoticeBox> : null}
            {controlledRun ? <NoticeBox tone="info">{UI_COPY.pages.settings.controlledNotice}</NoticeBox> : null}

            <div className="settings-cols">
                <div className="settings-col">
                    <Card title="邮箱">
                        <div className="field">
                            <label className="field__label" htmlFor="email-username">邮箱地址</label>
                            <div className="row">
                                <div className="input">
                                    <input id="email-username" type="text" placeholder="邮箱用户名" value={emailParts.username} onChange={(event) => {
                                        const username = event.target.value.replace(/@/g, "");
                                        updateSetting("email", username ? `${username}@${emailParts.domain}` : "");
                                    }} />
                                </div>
                                <span>@</span>
                                <select
                                    className="select"
                                    aria-label="邮箱域名"
                                    value={emailParts.domain}
                                    onChange={(event) => updateSetting("email", emailParts.username ? `${emailParts.username}@${event.target.value}` : "")}
                                >
                                    {EMAIL_DOMAIN_OPTIONS.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
                                </select>
                            </div>
                            <p className="help">支持 QQ 邮箱和 163 邮箱。</p>
                        </div>

                        <div className="field">
                            <span className="field__label">授权码</span>
                            <div className="row">
                                <SecretInput
                                    label="授权码"
                                    placeholder="请输入邮箱授权码"
                                    value={settings.auth_code}
                                    visible={showAuthCode}
                                    onToggle={() => setShowAuthCode((current) => !current)}
                                    onChange={(value) => updateSetting("auth_code", value)}
                                />
                                <button type="button" className="btn" data-action="test-email" onClick={handleTestEmailAuth} disabled={emailTesting}>
                                    {emailTesting ? "测试中..." : "测试邮箱授权码"}
                                </button>
                            </div>
                            {emailStatus.status !== "idle" ? <InlineStatus tone={toneFromAsyncStatus(emailStatus.status)}>{emailStatus.message}</InlineStatus> : null}
                        </div>
                    </Card>

                    <Card title="保存位置" aside={controlledRun ? <LockedMark /> : null}>
                        <div className="row">
                            <div className={joinClasses("input", "is-readonly", !settings.save_path && "is-invalid")}>
                                <input type="text" readOnly className="mono" aria-label="保存位置" value={settings.save_path} placeholder="请选择保存发票的文件夹" title={settings.save_path} />
                            </div>
                            <button type="button" className="btn" data-action="choose-directory" onClick={handleChooseDirectory} disabled={controlledRun}>
                                <Icon name="folder_open" />
                                <span>浏览</span>
                            </button>
                        </div>
                        <p className={joinClasses("help", !settings.save_path && !controlledRun && "help--error")}>{savePathHelp}</p>
                    </Card>
                </div>

                <div className="settings-col">
                    <Card title="发票识别">
                        <div className="field">
                            <div className="field__label-row">
                                <span className="field__label">GLM API Key</span>
                                <a className="link" href={ZHIPU_PLATFORM_URL} target="_blank" rel="noreferrer">
                                    <span>购买 API / 获取额度</span>
                                    <Icon name="open_in_new" />
                                </a>
                            </div>
                            <div className="row">
                                <SecretInput
                                    label="API Key"
                                    placeholder="sk-..."
                                    value={settings.api_key}
                                    visible={showApiKey}
                                    onToggle={() => setShowApiKey((current) => !current)}
                                    onChange={(value) => updateSetting("api_key", value)}
                                />
                                <button type="button" className="btn" data-action="test-api" onClick={handleTestConnection} disabled={apiTesting}>
                                    {apiTesting ? "测试中..." : "测试 API Key"}
                                </button>
                            </div>
                            {apiStatus.status === "idle"
                                ? <p className="help">额度不足时，这里和处理中心都会给出提示。</p>
                                : <InlineStatus tone={toneFromAsyncStatus(apiStatus.status)}>{apiStatus.message}</InlineStatus>}
                        </div>
                    </Card>

                    <Card title="时间范围" aside={controlledRun ? <LockedMark /> : null}>
                        <div className="row">
                            <DateField label="开始日期" value={runSettings.date_from} onChange={(value) => setDateValue("date_from", value)} disabled={controlledRun} invalid={!!dateError} />
                            <span>至</span>
                            <DateField label="结束日期" value={runSettings.date_to} onChange={(value) => setDateValue("date_to", value)} disabled={controlledRun} invalid={!!dateError} />
                        </div>
                        {dateError
                            ? <p className="help help--error">{dateError}</p>
                            : <p className="help">{controlledRun ? "本次复跑的日期范围已固定。" : "默认提取最近 30 天，可按需调整起止日期。"}</p>}
                    </Card>

                    <Card title="公司">
                        <div className="field">
                            <label className="field__label" htmlFor="company-name">公司名称 <span className="req">必填</span></label>
                            <div className={joinClasses("input", !company && "is-invalid")}>
                                <input id="company-name" type="text" placeholder="填写用于匹配购买方的公司名称" value={settings.company || ""} onChange={(event) => updateSetting("company", event.target.value)} />
                            </div>
                            <p className="help">
                                {company
                                    ? `按购买方包含“${company}”进行匹配；明确不匹配的票据会单独进入“非目标公司发票”。`
                                    : "填写公司名称后按购买方字段匹配。"}
                            </p>
                        </div>
                    </Card>
                </div>
            </div>
        </AppShell>
    );
}

function ProcessingPage({ onOpenDisclaimer }) {
    const navigate = useNavigate();
    const [progressState, setProgressState] = useState(DEFAULT_PROGRESS);
    const [elapsedSeconds, setElapsedSeconds] = useState(null);
    const [pollError, setPollError] = useState("");
    const [actionError, setActionError] = useState("");
    const redirectRef = useRef(false);
    const logBodyRef = useRef(null);

    useEffect(() => {
        let active = true;
        let timer = null;
        const poll = async () => {
            try {
                const data = await callApi("get_progress");
                if (!active || !data) return;
                setElapsedSeconds(resolveElapsedSeconds(data));
                setPollError("");
                setProgressState({ ...DEFAULT_PROGRESS, ...data, stats: Object.assign({}, DEFAULT_PROGRESS.stats, data.stats || {}) });
                if (!redirectRef.current && ["completed", "failed"].includes(data.run_state) && !data.is_running) {
                    redirectRef.current = true;
                    setTimeout(() => navigate("/analysis"), 1200);
                }
            } catch (error) {
                if (!active) return;
                const message = error.message || "获取进度失败。";
                setProgressState((current) => ({ ...current, last_error: message }));
                setPollError(message);
            }
        };
        poll();
        timer = setInterval(poll, 1000);
        return () => {
            active = false;
            if (timer) clearInterval(timer);
        };
    }, [navigate]);

    async function handleStop() {
        if (!progressState.can_stop) return;
        setActionError("");
        try {
            const result = await callApi("stop_processing");
            if (!result || !result.success) setActionError(result && result.message ? result.message : "停止指令发送失败。");
        } catch (error) {
            setActionError(error.message || "停止指令发送失败。");
        }
    }

    const stats = progressState.stats || DEFAULT_PROGRESS.stats;
    const logs = progressState.logs || [];
    const percent = clampPercent(progressState.progress);
    const runState = progressState.run_state;
    const failed = runState === "failed";
    const completed = runState === "completed";
    const runLabel = failed
        ? "处理失败，正在打开结果分析"
        : completed
            ? "处理完成，正在打开结果分析"
            : progressState.is_running
                ? (progressState.stop_requested ? "正在停止" : "正在处理")
                : "当前没有运行中的任务";

    useEffect(() => {
        if (!logBodyRef.current) return;
        logBodyRef.current.scrollTop = logBodyRef.current.scrollHeight;
    }, [logs, progressState.is_running, progressState.stop_requested]);

    return (
        <AppShell
            active="processing"
            onOpenDisclaimer={onOpenDisclaimer}
            title={UI_COPY.pages.processing.title}
            commandLeft={<span className="command-bar__hint">{UI_COPY.pages.processing.closeHint}</span>}
            commandRight={<span className="command-bar__hint">{runLabel}</span>}
        >
            {pollError ? <NoticeBox tone="error">无法获取最新进度：{pollError}</NoticeBox> : null}
            {actionError ? <NoticeBox tone="error" onClose={() => setActionError("")}>{actionError}</NoticeBox> : null}

            <section className="card progress-card">
                <div className="progress-card__top">
                    <div>
                        <p className="progress-card__caption">{UI_COPY.pages.processing.currentStep}</p>
                        <h2 className="progress-card__title">{safeText(progressState.status_text, DEFAULT_PROGRESS.status_text)}</h2>
                    </div>
                    <div className="progress-card__right">
                        <span className="progress-card__percent num">{percent}%</span>
                        <button type="button" className="btn btn--danger" data-action="stop" onClick={handleStop} disabled={!progressState.can_stop}>
                            <Icon name={progressState.stop_requested ? "hourglass_top" : "stop_circle"} />
                            <span>{progressState.stop_requested ? "正在停止..." : "停止运行"}</span>
                        </button>
                    </div>
                </div>
                <div className="progress-bar" role="progressbar" aria-valuemin={0} aria-valuemax={100} aria-valuenow={percent}>
                    <div className={joinClasses("progress-bar__fill", completed && "progress-bar__fill--done", failed && "progress-bar__fill--failed")} style={{ width: `${percent}%` }}></div>
                </div>
                <div className="facts">
                    <div className="fact"><span className="fact__label">已用时</span><span className="fact__value num">{formatElapsed(elapsedSeconds)}</span></div>
                    <div className="fact"><span className="fact__label">已扫描邮件</span><span className="fact__value num">{stats.emails || 0}</span></div>
                    <div className="fact"><span className="fact__label">已识别发票</span><span className="fact__value num">{stats.invoices || 0}</span></div>
                    <div className="fact"><span className="fact__label">异常</span><span className={joinClasses("fact__value", "num", Number(stats.errors || 0) > 0 && "fact__value--bad")}>{stats.errors || 0}</span></div>
                </div>
                {progressState.last_error && failed ? <NoticeBox tone="error">{progressState.last_error}</NoticeBox> : null}
                {progressState.quota_exhausted && progressState.quota_message ? <NoticeBox tone="warning">{progressState.quota_message}</NoticeBox> : null}
                {progressState.stop_requested && !failed ? <NoticeBox tone="warning">{UI_COPY.pages.processing.stopNotice}</NoticeBox> : null}
            </section>

            <section className="card log-card">
                <div className="card__head">
                    <span>处理日志</span>
                    {logs.length > 0 ? <small>共 {logs.length} 条，最新的在最下面</small> : null}
                </div>
                <div ref={logBodyRef} className="log-scroll">
                    {logs.length === 0 ? (
                        <p className="empty-state">{UI_COPY.pages.processing.emptyLog}</p>
                    ) : (
                        <table className="log-table">
                            <tbody>
                                {logs.map((log, index) => (
                                    <tr key={`${log.time || "log"}-${index}`}>
                                        <td className="log-table__time mono num">{formatLogTime(log.time)}</td>
                                        <td className={joinClasses("log-table__kind", resolveLogToneClass(log))}>{formatLogKind(log.type)}</td>
                                        <td className="log-table__msg">{safeText(log.msg, "-")}</td>
                                    </tr>
                                ))}
                            </tbody>
                        </table>
                    )}
                </div>
            </section>
        </AppShell>
    );
}

function fileExtension(path) {
    const value = String(path || "").toLowerCase();
    if (!value) return "";
    if (value.endsWith(".url.txt")) return ".url.txt";
    const match = value.match(/(\.[^./\\]+)$/);
    return match ? match[1] : "";
}

function describeResultFile(path) {
    const extension = fileExtension(path);
    if ([".pdf", ".jpg", ".jpeg", ".png", ".ofd", ".xml"].includes(extension)) {
        return { extension, fileKindLabel: extension === ".xml" ? "XML 原件" : extension === ".ofd" ? "OFD 原件" : [".jpg", ".jpeg", ".png"].includes(extension) ? "图片原件" : "PDF 原件" };
    }
    if ([".txt", ".url.txt", ".log", ".json"].includes(extension)) {
        return { extension, fileKindLabel: extension === ".url.txt" ? "链接记录" : "记录文件" };
    }
    return { extension, fileKindLabel: "文件" };
}

function normalizeSuccessInvoices(items) {
    return (items || []).map((item, index) => {
        const path = item.path || "";
        const fileMeta = describeResultFile(path);
        return {
            key: path || `${item.date || "row"}-${index}`,
            date: safeText(item.date),
            amount: safeText(item.amount),
            merchant: safeText(item.merchant || item.vendor),
            archiveType: String(item.category || "").trim() || safeText(fileMeta.fileKindLabel),
            path,
            fileName: fileNameFromPath(path),
        };
    });
}

function normalizeGroupedErrors(groups) {
    return (groups || []).map((group, groupIndex) => ({
        key: group.key || `group-${groupIndex}`,
        label: group.key === "retained_record"
            ? "暂存记录"
            : group.key === "manual_review"
                ? "待人工复核"
                : group.key === "processing_error"
                    ? "真实异常"
                    : group.label || "待处理记录",
        count: Number(group.count || 0),
        items: (group.items || []).map((item, itemIndex) => {
            const path = item.path || "";
            return { rowKey: path || `${group.key || "group"}-${itemIndex}`, date: safeText(item.date), reason: safeText(item.reason, group.label || "待处理"), status: safeText(item.status, "待处理"), merchant: safeText(item.merchant), path, fileName: fileNameFromPath(path) };
        }),
    }));
}

function buildResultStatusText(successCount, manualCheckCount, retentionCount, processingErrorCount) {
    const pendingCount = manualCheckCount + retentionCount + processingErrorCount;
    if (successCount > 0 && pendingCount === 0) return "主要结果已经整理完成，本轮没有需要额外关注的记录。";
    if (successCount > 0 && pendingCount > 0) {
        if (manualCheckCount > 0 && retentionCount > 0 && processingErrorCount > 0) {
            return `已整理 ${successCount} 条成功记录；请先处理 ${manualCheckCount} 条待人工复核记录，另有 ${retentionCount} 条暂存记录与 ${processingErrorCount} 条真实异常需要查看。`;
        }
        if (manualCheckCount > 0 && retentionCount > 0) {
            return `已整理 ${successCount} 条成功记录；请优先查看 ${manualCheckCount} 条待人工复核记录，另有 ${retentionCount} 条暂存记录可按需导出查看。`;
        }
        if (manualCheckCount > 0 && processingErrorCount > 0) {
            return `已整理 ${successCount} 条成功记录；当前需要关注 ${manualCheckCount} 条待人工复核记录和 ${processingErrorCount} 条真实异常。`;
        }
        if (manualCheckCount > 0) {
            return `已整理 ${successCount} 条成功记录；当前需要你关注的是 ${manualCheckCount} 条待人工复核记录。`;
        }
        if (retentionCount > 0 && processingErrorCount > 0) {
            return `已整理 ${successCount} 条成功记录，另有 ${retentionCount} 条暂存记录和 ${processingErrorCount} 条真实异常需要查看。`;
        }
        if (retentionCount > 0) return `已整理 ${successCount} 条成功记录，另有 ${retentionCount} 条暂存记录可按需导出查看。`;
        if (processingErrorCount > 0) return `已整理 ${successCount} 条成功记录，但仍有 ${processingErrorCount} 条真实异常需要排查。`;
    }
    if (successCount === 0 && pendingCount > 0) {
        if (manualCheckCount > 0) return `本轮暂无可直接归档的记录；请先查看 ${manualCheckCount} 条待人工复核记录，其余结果可按需导出查看。`;
        if (retentionCount > 0 && processingErrorCount > 0) return `本轮暂无可直接归档的记录，当前有 ${retentionCount} 条暂存记录和 ${processingErrorCount} 条真实异常。`;
        if (retentionCount > 0) return "本轮暂无可直接归档的记录，当前结果可通过导出明细进一步查看。";
        if (processingErrorCount > 0) return `本轮暂无可直接归档的记录，当前有 ${processingErrorCount} 条真实异常需要排查。`;
    }
    return "本轮尚未生成可展示的结果记录。";
}

function SummaryRow({ label, count, text, path, tone = "", action }) {
    return (
        <tr className={joinClasses(tone === "warning" && "is-warning", tone === "error" && "is-error")}>
            <td className="summary-table__label">{label}</td>
            <td className="summary-table__count num">{count}</td>
            <td className="summary-table__text">
                {text}
                {path ? <span className="summary-table__path mono trunc" title={path}>{path}</span> : null}
            </td>
            <td className="summary-table__action">
                {action ? (
                    <button type="button" className="btn" data-action={action.key} onClick={action.onClick} disabled={action.disabled}>
                        <Icon name="folder_open" />
                        <span>{action.label}</span>
                    </button>
                ) : null}
            </td>
        </tr>
    );
}

function TableCard({ title, count, unit, extra, columns, rows, emptyText, renderRow }) {
    return (
        <section className="card card--table">
            <div className="card__head">
                <span className="card__head-title">
                    <span>{title}</span>
                    <small>共 {count} {unit}</small>
                </span>
                {extra}
            </div>
            {rows.length === 0 ? (
                <p className="empty-state">{emptyText}</p>
            ) : (
                <table className="data-table">
                    <colgroup>{columns.map((column) => <col key={column.label} style={column.width ? { width: column.width } : undefined} />)}</colgroup>
                    <thead>
                        <tr>{columns.map((column) => <th key={column.label} className={column.className}>{column.label}</th>)}</tr>
                    </thead>
                    <tbody>{rows.map(renderRow)}</tbody>
                </table>
            )}
        </section>
    );
}

// 后端部分记录的 reason 是内部原因代码，界面改显示可读的处理状态，代码留在悬停提示里。
function readableReason(item) {
    return /^[A-Z0-9_]+$/.test(item.reason) ? item.status : item.reason;
}

const PENDING_COLUMNS = [
    { label: "分类", width: "112px" },
    { label: "日期", width: "108px" },
    { label: "销售方" },
    { label: "原因" },
    { label: "文件" },
];

const SUCCESS_COLUMNS = [
    { label: "开票日期", width: "108px" },
    { label: "销售方" },
    { label: "金额", width: "120px", className: "is-amount" },
    { label: "分类", width: "120px" },
    { label: "文件" },
];

function AnalysisPage({ onOpenDisclaimer }) {
    const navigate = useNavigate();
    const [summary, setSummary] = useState({});
    const [successInvoices, setSuccessInvoices] = useState([]);
    const [groupedErrors, setGroupedErrors] = useState([]);
    const [manualCheckPath, setManualCheckPath] = useState("");
    const [outputPath, setOutputPath] = useState("");
    const [resultBreakdown, setResultBreakdown] = useState({});
    const [quotaMessage, setQuotaMessage] = useState("");
    const [quotaExhausted, setQuotaExhausted] = useState(false);
    const [lastExportPath, setLastExportPath] = useState("");
    const [loadingError, setLoadingError] = useState("");
    const [actionError, setActionError] = useState("");
    const [exporting, setExporting] = useState(false);

    useEffect(() => {
        let active = true;
        let timer = null;
        const loadResults = async () => {
            try {
                const [results, settingsRes] = await Promise.all([callApi("get_results"), callApi("load_user_settings").catch(() => null)]);
                if (!active || !results) return;
                setSummary(results.summary || {});
                setSuccessInvoices(normalizeSuccessInvoices(results.successInvoices || []));
                setGroupedErrors(normalizeGroupedErrors(results.groupedErrorInvoices || []));
                setManualCheckPath(results.manual_check_path || "");
                setResultBreakdown(results.resultBreakdown || (results.summary && results.summary.result_breakdown) || {});
                setQuotaExhausted(!!results.quota_exhausted);
                setQuotaMessage(results.quota_message || "");
                setLastExportPath(results.last_export_path || "");
                const baseOutput = results.output_path || parentFolder(results.manual_check_path || "") || (settingsRes && settingsRes.settings ? settingsRes.settings.save_path || "" : "");
                setOutputPath(baseOutput);
                setLoadingError("");
            } catch (error) {
                if (active) setLoadingError(error.message || "结果加载失败。");
            }
        };
        loadResults();
        timer = setInterval(loadResults, 3000);
        return () => {
            active = false;
            if (timer) clearInterval(timer);
        };
    }, []);

    const totalErrors = useMemo(() => groupedErrors.reduce((acc, group) => acc + (group.count || group.items.length || 0), 0), [groupedErrors]);
    const successCount = Number(summary.success_count || successInvoices.length);
    const manualReviewGroup = groupedErrors.find((group) => group.key === "manual_review");
    const manualCheckCount = Number(summary.manual_check_count || resultBreakdown.manual_review || (manualReviewGroup && manualReviewGroup.count) || 0);
    const retentionCount = Number(summary.retention_count || resultBreakdown.retained_record || 0);
    const processingErrorCount = Number(summary.processing_error_count || resultBreakdown.processing_error || 0);
    const pendingCount = manualCheckCount + retentionCount + processingErrorCount || Number(summary.error_count || totalErrors || 0);
    const totalResultCount = successCount + pendingCount;
    const statusText = buildResultStatusText(successCount, manualCheckCount, retentionCount, processingErrorCount);
    const groupedVisible = groupedErrors.filter((group) => Number(group.count || group.items.length || 0) > 0);
    const pendingRows = useMemo(
        () => groupedErrors.flatMap((group) => group.items.map((item) => ({ ...item, groupKey: group.key, groupLabel: group.label }))),
        [groupedErrors]
    );

    async function runFolderAction(action, fallbackMessage) {
        setActionError("");
        try {
            const result = await action();
            if (result && result.success === false) throw new Error(result.message || fallbackMessage);
        } catch (error) {
            setActionError(error.message || fallbackMessage);
        }
    }

    async function handleOpenOutput() {
        const target = outputPath || parentFolder(manualCheckPath);
        if (!target) return;
        await runFolderAction(() => callApi("open_folder", target), "打开输出目录失败。");
    }

    async function handleOpenManualCheck() {
        await runFolderAction(() => callApi("open_manual_check_folder"), "打开待人工复核文件夹失败。");
    }

    async function openExportedSummary(path) {
        if (!path) throw new Error("结果明细已导出，但未返回文件路径。");
        const openResult = await callApi("view_invoice", path);
        if (!openResult || !openResult.success) throw new Error((openResult && openResult.message) || "结果明细已导出，但打开文件失败。");
    }

    async function handleExport() {
        setExporting(true);
        setActionError("");
        try {
            const result = await callApi("export_run_summary", outputPath || "");
            if (result && result.success) {
                const exportedPath = result.path || "";
                setLastExportPath(exportedPath);
                await openExportedSummary(exportedPath);
            } else {
                setActionError((result && result.message) || "导出失败。");
            }
        } catch (error) {
            setActionError(error.message || "导出失败。");
        } finally {
            setExporting(false);
        }
    }

    return (
        <AppShell
            active="analysis"
            onOpenDisclaimer={onOpenDisclaimer}
            title={UI_COPY.pages.analysis.title}
            description={`共整理 ${totalResultCount} 条结果记录。${statusText}`}
            commandLeft={
                <button type="button" className="btn" data-action="new-batch" onClick={() => navigate("/")}>
                    <Icon name="add" />
                    <span>开始新批次</span>
                </button>
            }
            commandRight={
                <>
                    {lastExportPath ? <span className="command-bar__hint trunc" title={lastExportPath}>最近导出：{fileNameFromPath(lastExportPath)}</span> : null}
                    <button type="button" className="btn btn--primary" data-action="export" onClick={handleExport} disabled={exporting}>
                        <Icon name={exporting ? "hourglass_top" : "download"} />
                        <span>{exporting ? "导出中..." : "导出结果明细"}</span>
                    </button>
                </>
            }
        >
            {loadingError ? <NoticeBox tone="error">{loadingError}</NoticeBox> : null}
            {actionError ? <NoticeBox tone="error" onClose={() => setActionError("")}>{actionError}</NoticeBox> : null}
            {quotaExhausted && quotaMessage ? <NoticeBox tone="warning">{quotaMessage}</NoticeBox> : null}

            <section className="card card--table">
                <div className="card__head"><span>结果汇总</span></div>
                <table className="summary-table">
                    <tbody>
                        <SummaryRow
                            label="处理成功"
                            count={successCount}
                            text={successCount > 0 ? "归档文件已写入输出目录。" : "当前还没有成功记录。"}
                            path={outputPath}
                            action={{ key: "open-output", label: "打开输出目录", onClick: handleOpenOutput, disabled: !outputPath }}
                        />
                        <SummaryRow
                            label="待人工复核"
                            count={manualCheckCount}
                            tone={manualCheckCount > 0 ? "warning" : ""}
                            text={manualCheckCount > 0 ? "需要优先处理，请到“待人工复核”文件夹查看这些记录。" : "当前没有待人工复核记录。"}
                            action={{ key: "open-manual", label: "打开待人工复核", onClick: handleOpenManualCheck, disabled: !manualCheckCount }}
                        />
                        <SummaryRow
                            label="暂存记录"
                            count={retentionCount}
                            text={retentionCount > 0 ? "已保全但未纳入成功归档，可通过导出明细查看。" : "当前没有暂存记录。"}
                        />
                        <SummaryRow
                            label="真实异常"
                            count={processingErrorCount}
                            tone={processingErrorCount > 0 ? "error" : ""}
                            text={processingErrorCount > 0 ? `检测到 ${processingErrorCount} 条真实异常，请通过“导出结果明细”继续排查。` : "当前没有真实异常。"}
                        />
                    </tbody>
                </table>
            </section>

            <TableCard
                title="需要处理的记录"
                count={pendingRows.length}
                unit="条"
                extra={groupedVisible.length > 0 ? (
                    <span className="tag-strip">
                        {groupedVisible.map((group) => (
                            <span key={group.key} className={joinClasses("tag", resolveGroupTone(group.key))}>{group.label} {Number(group.count || group.items.length || 0)}</span>
                        ))}
                    </span>
                ) : null}
                columns={PENDING_COLUMNS}
                rows={pendingRows}
                emptyText="没有需要处理的记录。"
                renderRow={(item) => (
                    <tr key={`${item.groupKey}-${item.rowKey}`}>
                        <td><span className={joinClasses("tag", resolveGroupTone(item.groupKey))}>{item.groupLabel}</span></td>
                        <td className="num">{item.date}</td>
                        <td title={item.merchant}>{item.merchant}</td>
                        <td title={item.reason}>{readableReason(item)}</td>
                        <td className="is-file mono" title={item.path}>{item.path ? item.fileName : "--"}</td>
                    </tr>
                )}
            />

            <TableCard
                title="处理成功的发票"
                count={successInvoices.length}
                unit="张"
                columns={SUCCESS_COLUMNS}
                rows={successInvoices}
                emptyText="本轮还没有处理成功的发票。"
                renderRow={(item) => (
                    <tr key={item.key}>
                        <td className="num">{item.date}</td>
                        <td title={item.merchant}>{item.merchant}</td>
                        <td className="is-amount num">{item.amount}</td>
                        <td title={item.archiveType}>{item.archiveType}</td>
                        <td className="is-file mono" title={item.path}>{item.path ? item.fileName : "--"}</td>
                    </tr>
                )}
            />
        </AppShell>
    );
}

function App() {
    const [showDisclaimer, setShowDisclaimer] = useState(false);
    return (
        <>
            <MemoryRouter>
                <Routes>
                    <Route path="/" element={<SettingsPage onOpenDisclaimer={() => setShowDisclaimer(true)} />} />
                    <Route path="/processing" element={<ProcessingPage onOpenDisclaimer={() => setShowDisclaimer(true)} />} />
                    <Route path="/analysis" element={<AnalysisPage onOpenDisclaimer={() => setShowDisclaimer(true)} />} />
                </Routes>
            </MemoryRouter>
            <DisclaimerDialog open={showDisclaimer} onClose={() => setShowDisclaimer(false)} />
        </>
    );
}

const root = createRoot(document.getElementById("root"));
root.render(<App />);
