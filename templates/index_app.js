"use strict";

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

/* 桌面接口 */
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

/* 设置与会话 */
const DEFAULT_SETTINGS = {
    email: "",
    auth_code: "",
    api_key: "",
    save_path: "",
    company: "",
    remember_settings: true,
};

const $ = (s, r = document) => r.querySelector(s);
const ic = (n, c = "") => `<span class="ms ${c}" aria-hidden="true">${n}</span>`;
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const k = (s) => `<span class="k">${s.replace(/\//g, "/<wbr>")}</span>`;
const SPIN = ic("progress_activity", "spin");
const D = (y, m, d) => new Date(y, m, d);
const today = () => { const n = new Date(); return D(n.getFullYear(), n.getMonth(), n.getDate()); };
const addDays = (d, n) => D(d.getFullYear(), d.getMonth(), d.getDate() + n);
const p2 = (n) => String(n).padStart(2, "0");
const fmt = (d) => `${d.getFullYear()}-${p2(d.getMonth() + 1)}-${p2(d.getDate())}`;
const cn = (d) => `${d.getMonth() + 1} 月 ${d.getDate()} 日`;
const dayCount = (a, b) => Math.round((b - a) / 864e5) + 1;
function parseDate(s) {
    const mm = String(s || "").trim().match(/^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$/);
    if (!mm) return null;
    const d = D(+mm[1], +mm[2] - 1, +mm[3]);
    return d.getMonth() === +mm[2] - 1 ? d : null;
}

const PRESETS = [["last_30_days", "近 30 天"], ["month", "本月"], ["last_month", "上月"], ["quarter", "本季度"], ["last_quarter", "上季度"], ["year", "今年"], ["custom", "自定义"]];

function presetRange(p) {
    const t = today(), y = t.getFullYear(), m = t.getMonth();
    let s = t, e = t;
    if (p === "last_30_days") s = addDays(t, -29);
    else if (p === "month") s = D(y, m, 1);
    else if (p === "last_month") { s = D(y, m - 1, 1); e = D(y, m, 0); }
    else if (p === "quarter") s = D(y, m - m % 3, 1);
    else if (p === "last_quarter") { const q = m - m % 3; s = D(y, q - 3, 1); e = D(y, q, 0); }
    else if (p === "year") s = D(y, 0, 1);
    return { preset: p, start: s, end: e, pick: false, view: D(e.getFullYear(), e.getMonth() - 1, 1) };
}

function storedRange(runSettings, locked) {
    const preset = String(runSettings.quick_range || "");
    if (!locked && PRESETS.some(([id]) => id === preset && id !== "custom")) return presetRange(preset);
    const start = parseDate(runSettings.date_from), end = parseDate(runSettings.date_to);
    if (!start || !end) return presetRange("last_30_days");
    return { preset: "custom", start, end, pick: false, view: D(end.getFullYear(), end.getMonth() - 1, 1) };
}

const DEFAULT_RUN_SETTINGS = {
    date_from: fmt(presetRange("last_30_days").start),
    date_to: fmt(today()),
    quick_range: "last_30_days",
};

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

/* 界面状态 */
const STEPS = [
    { id: "mail", name: "邮箱", icon: "mail" },
    { id: "model", name: "识别模型", icon: "document_scanner" },
    { id: "company", name: "目标公司", icon: "apartment" },
    { id: "save", name: "保存位置", icon: "folder" },
];
const DOMAIN = { qq: "qq.com", 163: "163.com" };
const PNAME = { qq: "QQ 邮箱", 163: "163 邮箱" };
const PASSING = ["ok", "saved"];
const NON_TARGET = "非目标公司发票";
const pricing = (label) => `<a class="linkbtn" href="${ZHIPU_PLATFORM_URL}" target="_blank" rel="noopener noreferrer" title="购买 API / 获取额度">${label}${ic("open_in_new")}</a>`;
const toSteps = `<button class="linkbtn" data-act="gtab" data-v="steps">查看开通步骤</button>`;

/* 后端阶段名到界面五段的对照 */
const STAGES = ["正在连接邮箱", "正在筛选日期范围内的邮件", "正在下载并识别", "正在归档发票", "正在生成运行报告"];
const PHASE_STAGE = { CONNECT: 0, SCAN: 1, DOWNLOAD: 2, EXTRACT: 2, RECOVER_URLS: 2, ARCHIVE: 3, RETRY_WAIT: 3, RETRY_URLS: 3, FINALIZE: 3, REPORT: 4 };
const PIPELINE_COUNTS = [["download", "下载"], ["extract", "已识别"], ["urls", "网页发票"]];

/* 测试接口原因码到界面报错条目的对照 */
const MAIL_CODE = { empty: "empty", auth_failed: "auth", timeout: "timeout", certificate: "cert", error: "error" };
const MODEL_CODE = { format: "format", unauthorized: "auth", quota: "quota", rate_limited: "rate", timeout: "timeout", connection: "net", http_error: "http", unknown: "unknown" };

let S, lastSig = "", dlgOpener = null, saveTimer = null, savedSig = "", progTimer = null, resTimer = null, autostartTimer = null;
/* 保存逐个发出：后端每次调用各开线程，并发的写入会乱序落盘 */
let saveChain = Promise.resolve();
function enqueueSave(job) { const p = saveChain.then(job); saveChain = p.catch(() => {}); return p; }

function fresh() {
    return {
        boot: "loading", bootError: "",
        view: "wizard", step: "intro", editing: false, snap: null, firstLanding: false, guideTab: "steps", confirmClear: false, flash: false,
        mail: { provider: "qq", user: "", code: "", show: false, st: "idle", err: null, msg: "", seq: 0 },
        model: { key: "", show: false, st: "idle", err: null, msg: "", seq: 0 },
        company: { name: "", probe: "", st: "idle" },
        save: { dir: "", st: "idle", err: false },
        remember: true, range: presetRange("last_30_days"), run: { st: "idle" }, liveTab: "list",
        runContext: {}, starting: false, clearing: false, exporting: false, toast: null, lastRun: null, winBusy: false,
    };
}

function applyShellState(s, { settings, runSettings, runContext }) {
    const locked = hasExplicitQaRunContext(runContext);
    const [user = "", domain = ""] = String(settings.email || "").trim().split("@");
    s.runContext = runContext;
    s.mail.provider = domain.toLowerCase() === "163.com" ? "163" : "qq";
    s.mail.user = user;
    s.mail.code = String(settings.auth_code || "");
    s.mail.st = user && s.mail.code ? "saved" : "idle";
    s.model.key = String(settings.api_key || "");
    s.model.st = s.model.key ? "saved" : "idle";
    s.company.name = String(settings.company || "");
    s.save.dir = String(settings.save_path || "");
    s.remember = settings.remember_settings !== false;
    s.range = storedRange(runSettings, locked);
    const complete = s.mail.st === "saved" && s.model.st === "saved" && !!s.company.name.trim() && !!s.save.dir;
    if (complete || locked) {
        s.view = "home";
        if (s.company.name.trim()) s.company.st = "ok";
        if (s.save.dir) s.save.st = "ok";
        return s;
    }
    if (s.company.name.trim()) s.company.st = "ok";
    const started = s.mail.user || s.mail.code || s.model.key || s.company.name.trim();
    s.step = started ? STEPS.find((x) => !PASSING.includes(s[x.id].st)).id : "intro";
    return s;
}

const locked = () => hasExplicitQaRunContext(S.runContext);
const addr = () => S.mail.user.trim() ? `${S.mail.user.trim()}@${DOMAIN[S.mail.provider]}` : "";
const imap = () => `imap.${DOMAIN[S.mail.provider]}`;
const passed = (id) => PASSING.includes(S[id].st);
const frontier = () => { const i = STEPS.findIndex((s) => !passed(s.id) && S[s.id].st !== "skip"); return i < 0 ? STEPS.length : i; };
const blockers = () => STEPS.filter((s) => !["ok", "saved", "testing"].includes(S[s.id].st));
const checking = () => STEPS.some((s) => S[s.id].st === "testing");
const busy = () => ["running", "stopping", "ending"].includes(S.run.st);
const canPass = (id) => id === "company" ? S.company.name.trim().length >= 2 : id === "save" ? !!S.save.dir : passed(id);
const settingsOf = () => ({ email: addr(), auth_code: S.mail.code.trim(), api_key: S.model.key.trim(), save_path: S.save.dir, company: S.company.name.trim(), remember_settings: S.remember });
const runSettingsOf = () => ({ date_from: fmt(S.range.start), date_to: fmt(S.range.end), quick_range: S.range.preset });
const persistSig = () => JSON.stringify(buildPersistPayload(settingsOf(), runSettingsOf(), S.runContext));

/* 原位更新：节点留在原处，过渡、焦点和展开状态才不会被重渲染打断 */
const sameNode = (a, b) => a.nodeType === b.nodeType && a.nodeName === b.nodeName && (a.nodeType !== 1 || (a.id === b.id && (a.dataset.key || "") === (b.dataset.key || "")));
function patchNode(x, y) {
    if (x.nodeType === 3) { if (x.nodeValue !== y.nodeValue) x.nodeValue = y.nodeValue; return; }
    if (x.nodeType !== 1) return;
    for (const at of [...x.attributes]) if (!y.hasAttribute(at.name) && !(at.name === "open" && x.nodeName === "DETAILS")) x.removeAttribute(at.name);
    for (const at of [...y.attributes]) if (x.getAttribute(at.name) !== at.value) x.setAttribute(at.name, at.value);
    if (x.nodeName === "INPUT" && document.activeElement !== x) { const v = y.getAttribute("value") || ""; if (x.value !== v) x.value = v; }
    patchKids(x, y);
}
function patchKids(a, b) {
    let x = a.firstChild, y = b.firstChild;
    while (y) {
        const ny = y.nextSibling;
        if (x && sameNode(x, y)) { patchNode(x, y); x = x.nextSibling; }
        else {
            let f = null;
            if (y.nodeType === 1 && (y.id || y.dataset.key)) for (let s = x; s; s = s.nextSibling) if (sameNode(s, y)) { f = s; break; }
            if (f) { a.insertBefore(f, x); patchNode(f, y); } else a.insertBefore(y, x);
        }
        y = ny;
    }
    while (x) { const nx = x.nextSibling; a.removeChild(x); x = nx; }
}
function morph(el, html) { const t = document.createElement("template"); t.innerHTML = html; patchKids(el, t.content); }
const fold = (label, body) => `<details class="more"><summary>${ic("chevron_right")}${label}</summary>${body}</details>`;

/* 标题栏 */
function titlebarHTML() {
    return `<div class="window-drag-region"><div class="tb-brand" title="${APP_BRAND.name} ${APP_BRAND.subtitle}">${ic("receipt_long")}<b>${APP_VISIBLE_COPY.footerVersion}</b><span class="tb-sub">${APP_VISIBLE_COPY.topSubtitle}</span></div></div>
    <button class="tb-link" data-act="disclaimer">免责声明</button>
    <button class="tb-link" data-act="homepage" title="在浏览器打开 GitHub 项目主页">${APP_VISIBLE_COPY.githubLabel}${ic("open_in_new")}</button>
    <div class="tb-win">
      <button class="window-traffic-button window-traffic-button--minimize" data-act="winMin" aria-label="最小化" title="最小化">${ic("remove")}</button>
      <button class="window-traffic-button window-traffic-button--maximize" data-act="winMax" aria-label="最大化" title="最大化">${ic("crop_square")}</button>
      <button class="window-traffic-button window-traffic-button--close x" data-act="winClose" aria-label="关闭" title="关闭">${ic("close")}</button>
    </div>`;
}

/* 左栏 */
function railLine(id) {
    const o = S[id], st = o.st;
    if (st === "ok") return ["check_circle", { mail: addr(), model: "智谱 GLM", company: o.name, save: o.dir }[id]];
    if (st === "saved") return ["check_circle", "已保存"];
    if (st === "testing") return ["progress_activity", "正在测试"];
    if (st === "fail") return ["error", id === "save" ? "未选文件夹" : "未通过"];
    if (st === "skip" || S.view === "home") return ["schedule", st === "skip" ? "待补" : "未配置"];
    return ["radio_button_unchecked", S.step === id ? "进行中" : "未开始"];
}
function railHTML() {
    if (S.boot !== "ready") return "";
    const home = S.view === "home", fi = frontier();
    let h = home
        ? `<button class="rail-nav ${S.editing ? "" : "is-on"}" data-act="goHome">${ic("date_range")}<span>本次拉取</span></button><div class="rail-label">已配置</div>`
        : `<div class="rail-label">首次开通</div>`;
    STEPS.forEach((s, i) => {
        const st = S[s.id].st, on = home ? S.editing === s.id : S.step === s.id, lockedRow = !home && i > fi;
        const [ico, txt] = railLine(s.id);
        const fixed = locked() && s.id === "save";
        const cls = ["rr", on ? "is-on" : "", PASSING.includes(st) ? "is-ok" : "", (st === "skip" || (home && st === "idle")) ? "is-skip" : "", st === "fail" ? "is-fail" : ""].join(" ");
        const tip = st === "saved" ? (s.id === "mail" ? addr() : txt) : txt;
        const inner = `${ic(s.icon)}<span class="rr-t"><b>${s.name}</b><small data-key="${st}-${esc(txt)}">${ic(ico, st === "testing" ? "spin" : "")}<span class="v" title="${esc(tip)}">${esc(txt)}</span></small></span>`;
        h += `<div class="${cls}" data-key="rr-${s.id}">` + (home
            ? `<div class="rr-main">${inner}</div>${on ? "" : `<button class="rr-edit" data-act="edit" data-step="${s.id}" ${busy() || S.starting || fixed || st === "testing" ? "disabled" : ""} ${fixed ? 'title="本次已固定"' : ""}>${["ok", "saved", "testing"].includes(st) ? "修改" : "补上"}</button>`}`
            : `<button class="rr-main" data-act="openStep" data-step="${s.id}" ${lockedRow ? "disabled" : ""}>${inner}</button>`) + `</div>`;
    });
    if (home) {
        const canRecheck = !busy() && !checking() && (S.mail.code.trim() || S.model.key.trim());
        h += `<div class="rail-tools"><button data-act="recheck" ${canRecheck ? "" : "disabled"}>${ic("sync")}重新检查</button></div>`;
        h += `<div class="rail-foot"><div class="sw-row"><span>记住配置</span><button class="sw" role="switch" aria-checked="${S.remember}" aria-label="记住配置" title="关闭后不保存授权码和 Key" data-act="remember"></button></div>`
            + (S.confirmClear
                ? `<div class="confirm" data-key="confirm"><span>四项都要重填</span><button class="linkbtn is-danger" data-act="clearYes" ${S.starting ? "disabled" : ""}>确定清除</button><button class="linkbtn" data-act="clearNo">取消</button></div>`
                : `<div class="confirm" data-key="ask"><button class="linkbtn" data-act="clearAsk" ${busy() || S.starting ? "disabled" : ""}>清除配置</button></div>`) + `</div>`;
    }
    return h;
}

/* 报错登记表：短标题、最多三条排查、其余收起、后端原文放详细信息 */
function mailErr() {
    const m = S.mail, len = m.code.replace(/\s/g, "").length, wrong = m.provider === "qq" && len !== 16;
    const pw = ["别填邮箱登录密码"], on = ["确认 IMAP 已开启"], wait = ["刚开通，等几分钟再测"];
    const net = [["确认电脑能上网"], ["换手机热点再测"], ["过几分钟再测"]];
    return {
        empty: { title: "先填邮箱和授权码" },
        auth: {
            title: wrong ? "授权码不对" : "邮箱验证没通过", act: toSteps,
            fix: wrong ? [[`授权码是 ${len} 位，应为 16 位`, true], pw, on] : [pw, on, wait],
            more: (wrong ? [wait[0]] : []).concat(["核对邮箱地址", "换手机热点再测"]),
        },
        timeout: { title: "连不上邮箱", fix: net },
        cert: { title: "连接被网络拦截", fix: [["多为公司网络代理", true], ["换手机热点再测"], [`请 IT 放行 ${imap()}`]] },
        error: { title: "邮箱测试出错", fix: net },
    }[m.err];
}
function modelErr() {
    const key = S.model.key.trim(), spaced = /\s/.test(key);
    const net = [["确认电脑能上网"], ["换手机热点再测"], ["过几分钟再测"]];
    return {
        empty: { title: "先填 API Key" },
        format: { title: "Key 格式不对", fix: [[spaced ? "Key 里有空格或换行" : `Key 只有 ${key.length} 位，不完整`, true], ["整段复制，别漏首尾"], ["清空后重新粘贴"]] },
        auth: { title: "Key 无效", fix: [["Key 可能已删除或停用"], ["重新复制完整的 Key"], ["换一个新 Key"]] },
        quota: { title: "额度用完了", act: pricing("去充值"), fix: [["充值后重新测试"], ["或换一个有额度的 Key"]] },
        rate: { title: "请求太频繁", fix: [["等一分钟再测"], ["关掉同用此 Key 的程序"]] },
        timeout: { title: "连接超时", fix: net },
        net: { title: "连不上智谱", fix: [["浏览器打开 bigmodel.cn 试试"], ["换手机热点再测"], ["关掉代理软件再测"]] },
        http: { title: "智谱服务异常", fix: [["过几分钟再测"], ["换手机热点再测"]] },
        unknown: { title: "Key 测试没通过", fix: [["重新复制完整的 Key"], ["确认电脑能上网"], ["过几分钟再测"]] },
    }[S.model.err];
}
const errOf = (id) => id === "mail" ? mailErr() : modelErr();
const GUIDE = {
    qq: {
        h: "开通 IMAP，拿授权码",
        steps: ["登录 QQ 邮箱网页版", `打开 ${k("设置")}，进 ${k("账号与安全")}`, `找到 ${k("POP3/IMAP/SMTP/Exchange/CardDAV 服务")}`, `开启 ${k("IMAP/SMTP 服务")}，短信验证`, "复制 16 位授权码，粘贴回来"],
        note: `旧版里 ${k("账号与安全")} 叫 ${k("账户")}`,
    },
    163: {
        h: "开通 IMAP，拿授权码",
        steps: ["登录 163 邮箱网页版", `点 ${k("设置")}，选 ${k("POP3/SMTP/IMAP")}`, `开启 ${k("IMAP/SMTP 服务")}，手机验证`, "当场复制授权码，粘贴回来"],
        note: "授权码只显示一次",
    },
    model: {
        h: "申请 API Key",
        steps: [`打开 ${k("bigmodel.cn")} 并登录`, `进入 ${k("API Key")} 管理页`, `点 ${k("添加新的 API Key")}`, "复制 Key，粘贴回来"],
        note: `<span>新账号有免费额度</span>${pricing("购买额度")}`,
        use: "识别发票上的金额、日期、开票方和购买方。本地读不出的票据才会调用。",
    },
};

/* 表单 */
const resHTML = (kind, icon, title, extra = "") => `<span class="res ${kind}" data-key="${kind}-${esc(title)}">${ic(icon)}<b>${title}</b>${extra}</span>`;
function testRes(id) {
    const o = S[id];
    if (o.st === "ok") return resHTML("is-ok", "check_circle", id === "mail" ? "已连接" : "Key 可用");
    if (o.st === "saved") return resHTML("is-ok", "check_circle", "已保存");
    if (o.st === "skip") return resHTML("is-warn", "schedule", "已跳过", "<small>补上后才能开始拉取</small>");
    if (o.st !== "fail") return "";
    const e = errOf(id);
    return resHTML("is-fail", "error", e.title, e.act || "");
}
function secretInput(id, bind, obj, ph, label, err) {
    return `<div class="inp ${err ? "is-err" : ""}"><input id="${id}" data-bind="${bind}" type="${obj.show ? "text" : "password"}" value="${esc(bind.endsWith("code") ? obj.code : obj.key)}" placeholder="${ph}" autocomplete="off" spellcheck="false" ${obj.st === "testing" ? "disabled" : ""}><button class="eye" data-act="toggleShow" data-k="${bind.split(".")[0]}" aria-label="${obj.show ? "隐藏" : "显示"}${label}" title="${obj.show ? "隐藏" : "显示"}${label}">${ic(obj.show ? "visibility_off" : "visibility")}</button></div>`;
}
function testRow(id, act, label) {
    const o = S[id], t = o.st === "testing";
    const again = o.st === "ok" || (o.st === "fail" && o.err !== "empty");
    return `<div class="test-row"><button class="btn btn--test ${o.st === "ok" ? "" : "btn--pri"}" data-act="${act}" ${t ? 'disabled aria-busy="true"' : ""}>${t ? SPIN + "正在测试" : again ? "重新测试" : label}</button><span id="res" role="status" aria-live="polite">${testRes(id)}</span></div>`;
}
const head = (title, sub) => `<div class="form-head"><h1>${title}</h1>${sub ? `<p class="sub">${sub}</p>` : ""}</div>`;
const FORMS = {
    mail() {
        const m = S.mail, t = m.st === "testing", fixed = locked(), empty = m.st === "fail" && m.err === "empty", bad = m.st === "fail" && m.err === "auth";
        return `${head(S.editing ? "修改邮箱" : "连接收发票的邮箱", "先在邮箱网页版开通 IMAP 服务")}
    <div class="fld"><span class="lab">邮箱服务商</span><div class="seg" role="group" aria-label="邮箱服务商">${["qq", "163"].map((p) => `<button data-act="provider" data-v="${p}" aria-pressed="${m.provider === p}" ${t || fixed ? "disabled" : ""}>${PNAME[p]}</button>`).join("")}</div></div>
    <div class="fld"><label for="mUser">邮箱地址</label><div class="inp ${empty && !m.user.trim() ? "is-err" : ""}"><input id="mUser" data-bind="mail.user" value="${esc(m.user)}" placeholder="${m.provider === "qq" ? "QQ 号或邮箱用户名" : "邮箱用户名"}" autocomplete="off" spellcheck="false" ${t || fixed ? "disabled" : ""}><span class="suffix">@${DOMAIN[m.provider]}</span></div></div>
    <div class="fld"><label for="mCode">授权码</label>${secretInput("mCode", "mail.code", m, "粘贴授权码", "授权码", (empty && !m.code.trim()) || bad)}<p class="hint">不是登录密码，照右侧步骤获取</p></div>
    ${testRow("mail", "testMail", "测试邮箱")}`;
    },
    model() {
        const m = S.model;
        return `${head(S.editing ? "修改识别模型" : "填写智谱 API Key", "只在本地读不出票据时调用")}
    <div class="fld"><label for="kKey">API Key</label>${secretInput("kKey", "model.key", m, "粘贴 API Key", " API Key", m.st === "fail" && ["format", "auth", "empty"].includes(m.err))}<p class="hint">没有 Key？照右侧步骤申请</p></div>
    ${testRow("model", "testModel", "测试 API Key")}`;
    },
    company() {
        const c = S.company, warn = coHint();
        return `${head(S.editing ? "修改目标公司" : "填写公司名称", "购买方含这段文字，才算本公司")}
    <div class="fld"><label for="cName">公司名称</label><div class="inp"><input id="cName" data-bind="company.name" value="${esc(c.name)}" placeholder="例如 星河科技" autocomplete="off" spellcheck="false"></div>${warn ? `<p class="hint is-warn" id="coHint">${ic("warning")}${warn}</p>` : ""}</div>
    <div class="fld"><span class="lab">分类预览</span><div class="demo"><div class="demo-h"><span>购买方</span><span>去向</span></div><div id="coDemo">${coDemo()}</div>
    <div class="demo-try"><div class="inp"><input id="cProbe" data-bind="company.probe" value="${esc(c.probe)}" placeholder="试一个购买方名称" autocomplete="off" spellcheck="false"></div><span id="coProbe">${coProbe()}</span></div></div></div>`;
    },
    save() {
        const s = S.save, fixed = locked();
        return `${head(S.editing ? "修改保存位置" : "选择保存位置", "发票按类别归档到这里")}
    <div class="fld"><label for="sDir">保存文件夹</label><div class="row"><div class="inp ${s.err ? "is-err" : ""}"><input id="sDir" readonly value="${esc(s.dir)}" placeholder="未选择" title="${esc(s.dir)}"></div><button class="btn ${s.dir ? "" : "btn--pri"}" data-act="chooseDir" ${fixed ? "disabled" : ""}>${ic("folder_open")}选择文件夹</button></div>
    ${s.err ? `<p class="res is-fail" data-key="save-err">${ic("error")}<b>还没选文件夹</b></p>` : ""}</div>
    <div class="other"><div class="sw-row"><label id="remL">记住配置</label><button class="sw" role="switch" aria-checked="${S.remember}" aria-labelledby="remL" data-act="remember"></button></div>
    ${S.remember ? "" : `<p class="hint" data-key="rem-off">关闭后不保存授权码和 Key</p>`}</div>`;
    },
};
function coHint() {
    const n = S.company.name.trim();
    if (!n) return "";
    if (n.length < 2) return "太短，会混进别家的票";
    if (/[（(]/.test(n)) return "去掉括号里的内容";
    if (["科技", "公司", "有限公司", "集团", "贸易"].includes(n)) return "太常见，会混进别家的票";
    return "";
}
/* 与后端 company_rules.classify_purchaser_relation 保持一致 */
const UNKNOWN_BUYERS = ["", "未知", "未知抬头", "未知购买方", "暂无抬头", "暂无购买方", "unknown", "unknownbuyer", "unknownpurchaser"];
function classify(buyer, name) {
    const b = buyer.trim().toLowerCase();
    if (UNKNOWN_BUYERS.includes(b)) return "u";
    return b.includes(name.toLowerCase()) ? "y" : "n";
}
const DEST = {
    y: `${ic("check_circle")}本公司`,
    n: `${ic("do_not_disturb_on")}非目标公司`,
    u: `${ic("help")}待人工复核`,
};
function coDemo() {
    const n = S.company.name.trim(), base = n || "星河科技";
    const hasCo = base.includes("公司");
    const other = "杭州银河数据有限公司".includes(base) ? "上海远洲贸易有限公司" : "杭州银河数据有限公司";
    const rows = [hasCo ? base : `杭州${base}有限公司`, hasCo ? `${base}上海分公司` : `${base}（上海）有限公司`, other, "个人", ""];
    return rows.map((b) => {
        const r = classify(b, n);
        const nm = b ? (n && b.includes(n) ? esc(b).replace(esc(n), `<mark>${esc(n)}</mark>`) : esc(b)) : "（空白或读不出）";
        return n ? `<div class="demo-r is-${r}"><span class="nm">${nm}</span><span class="to">${DEST[r]}</span></div>`
            : `<div class="demo-r is-idle"><span class="nm">${nm}</span><span class="to">待填写</span></div>`;
    }).join("");
}
function coProbe() {
    const n = S.company.name.trim(), p = S.company.probe.trim();
    if (!p || !n) return "";
    const r = classify(p, n);
    return `<span class="to is-${r}">${DEST[r]}</span>`;
}
function footHTML(id) {
    const i = STEPS.findIndex((s) => s.id === id), ok = canPass(id), testing = S[id].st === "testing";
    if (S.editing) return `<button class="btn btn--ghost" data-act="cancelEdit">取消</button><div class="r"><button class="btn ${ok ? "btn--pri" : ""}" data-act="saveEdit" ${ok && !testing ? "" : "disabled"}>保存</button></div>`;
    return `${passed(id) ? "<span></span>" : `<button class="btn btn--ghost" data-act="skip" ${testing ? "disabled" : ""}>先跳过</button>`}
    <div class="r">${i > 0 ? `<button class="btn" data-act="prev" ${testing ? "disabled" : ""}>上一步</button>` : ""}<button class="btn ${ok ? "btn--pri" : ""}" data-act="next" ${ok ? "" : "disabled"}>${i < 3 ? "下一步" : "完成"}${ic("arrow_forward")}</button></div>`;
}

/* 右侧说明栏 */
const stepsHTML = (g) => `<ol class="steps">${g.steps.map((t) => `<li><p>${t}</p></li>`).join("")}</ol><p class="g-note">${g.note}</p>${g.use ? fold("Key 的用途", `<p class="fold">${g.use}</p>`) : ""}`;
const fixHTML = (e, raw) => `<ol class="fix is-num">${e.fix.map(([t, hit]) => `<li class="${hit ? "is-hit" : ""}">${hit ? ic("error") : ""}<b>${t}</b></li>`).join("")}</ol>`
    + (e.more ? fold("其他可能", `<ul class="fold-list">${e.more.map((t) => `<li class="fold">${t}</li>`).join("")}</ul>`) : "")
    + (raw ? fold("详细信息", `<p class="fold">${esc(raw)}</p>`) : "");
function testGuide(id) {
    const o = S[id], e = o.st === "fail" && o.err !== "empty" ? errOf(id) : null, tab = e ? S.guideTab : "steps";
    const g = id === "mail" ? GUIDE[S.mail.provider] : GUIDE.model;
    const tabs = e ? `<div class="g-tabs" role="tablist"><button role="tab" class="is-alert" aria-selected="${tab === "fix"}" data-act="gtab" data-v="fix">排查</button><button role="tab" aria-selected="${tab === "steps"}" data-act="gtab" data-v="steps">${id === "mail" ? "开通步骤" : "申请步骤"}</button></div>` : "";
    return `${tabs}<div class="g-body ${S.flash ? "is-new" : ""}" data-key="${tab}-${e ? o.err + e.title : ""}-${id === "mail" ? S.mail.provider : ""}">${tab === "fix" ? fixHTML(e, o.msg) : (e ? "" : `<h2>${g.h}</h2>`) + stepsHTML(g)}</div>`;
}
const GUIDES = {
    intro() {
        return `<h2>先准备好</h2>
    <ul class="fix">
      <li>${ic("computer")}<b>电脑浏览器</b></li>
      <li>${ic("smartphone")}<b>邮箱绑定的手机</b></li>
      <li>${ic("badge")}<b>公司的准确名称</b></li>
    </ul>
    <div class="g-sec"><p>只需开通一次，之后只选时间</p></div>`;
    },
    mail: () => testGuide("mail"),
    model: () => testGuide("model"),
    company() {
        return `<h2>怎么填更准</h2>
    <ul class="fix">
      <li>${ic("check")}<b>填全称里不变的那段</b></li>
      <li>${ic("check")}<b>不带括号和地区名</b></li>
      <li>${ic("check")}<b>不填“科技”这类常见词</b></li>
    </ul>
    ${fold("了解规则", `<ul class="fold-list"><li class="fold">购买方含公司名：按类别归档</li><li class="fold">不含：进“非目标公司发票”</li><li class="fold">读不出：进“待人工复核”</li><li class="fold">有多个抬头：填它们共有的那段</li></ul>`)}`;
    },
    save() {
        const dir = S.save.dir, root = dir ? dir.split(/[\\/]/).filter(Boolean).pop() : "你选的文件夹";
        const f = (n, cls = "") => `<li class="sub1 ${cls}">${ic("folder")}<span>${n}</span></li>`;
        return `<h2>归档后的文件夹</h2>
    <ul class="tree"><li>${ic("folder_open")}<b>${esc(root)}</b></li>
    ${["打车", "住宿发票", "火车票", "机票", "餐饮", "差旅服务费", "其他"].map((n) => f(n)).join("")}
    ${f("待人工复核", "is-amber")}${f(NON_TARGET, "is-grey")}
    <li class="sub1 is-grey">${ic("description")}<span>运行报告</span><small>每次一份</small></li></ul>`;
    },
};

/* 日常首页 */
function calHTML() {
    const R = S.range, wd = ["一", "二", "三", "四", "五", "六", "日"], fixed = locked(), now = today();
    const right = D(R.view.getFullYear(), R.view.getMonth() + 1, 1);
    const inView = (d) => (d.getFullYear() === R.view.getFullYear() && d.getMonth() === R.view.getMonth()) || (d.getFullYear() === right.getFullYear() && d.getMonth() === right.getMonth());
    const anchor = inView(R.end) ? R.end : inView(R.start) ? R.start : R.view;
    const month = (v) => {
        const y = v.getFullYear(), m = v.getMonth(), n = D(y, m + 1, 0).getDate(), lead = (D(y, m, 1).getDay() + 6) % 7;
        let g = wd.map((w) => `<span class="wd">${w}</span>`).join("") + "<i></i>".repeat(lead);
        for (let d = 1; d <= n; d++) {
            const dt = D(y, m, d), t = +dt, c = [];
            if (t === +R.start) c.push("is-s"); if (t === +R.end) c.push("is-e");
            if (t > +R.start && t < +R.end) c.push("is-in"); if (t === +now) c.push("is-today");
            g += `<button class="${c.join(" ")}" data-act="day" data-d="${fmt(dt)}" tabindex="${t === +anchor ? 0 : -1}" ${dt > now || fixed ? "disabled" : ""} aria-label="${cn(dt)}">${d}</button>`;
        }
        return `<div class="cal-m"><div class="cal-t">${y} 年 ${m + 1} 月</div><div class="cal-g">${g}${"<i></i>".repeat(42 - lead - n)}</div></div>`;
    };
    const atEnd = right.getFullYear() === now.getFullYear() && right.getMonth() === now.getMonth();
    return `<div class="cal"><button class="cal-nav p" data-act="calNav" data-v="-1" aria-label="上个月">${ic("chevron_left")}</button><button class="cal-nav n" data-act="calNav" data-v="1" aria-label="下个月" ${atEnd ? "disabled" : ""}>${ic("chevron_right")}</button>${month(R.view)}${month(right)}</div>`;
}
function rangeHTML() {
    const R = S.range, bad = R.start > R.end, n = dayCount(R.start, R.end), fixed = locked();
    const canExt = !fixed && ["last_month", "last_quarter"].includes(R.preset) && addDays(R.end, 5) <= today();
    return `<div class="chips" role="group" aria-label="快捷范围">${PRESETS.map(([id, t]) => `<button class="chip" data-act="preset" data-v="${id}" aria-pressed="${R.preset === id}" ${fixed ? "disabled" : ""}>${t}</button>`).join("")}</div>
  <div class="range">${calHTML()}
    <div class="range-side">
      <div class="dates ${bad ? "is-err" : ""}"><div><label for="dStart">开始日期</label><input type="text" inputmode="numeric" id="dStart" data-date="start" value="${fmt(R.start)}" placeholder="年-月-日" autocomplete="off" ${fixed ? "readonly" : ""}></div><div><label for="dEnd">结束日期</label><input type="text" inputmode="numeric" id="dEnd" data-date="end" value="${fmt(R.end)}" placeholder="年-月-日" autocomplete="off" ${fixed ? "readonly" : ""}></div></div>
      <div class="days" data-key="${bad ? "bad" : R.pick ? "pick" : "ok"}" ${bad || R.pick ? "" : 'title="含首尾两天"'}>${bad ? `<span class="err">${ic("error")}开始晚于结束</span>` : R.pick ? `<span>再点结束日期</span>` : `<span>共</span><b>${n}</b><span>天</span>`}</div>
      <div class="arrive"><span>按到达日期筛选，不是开票日期</span>
      ${canExt ? `<button class="linkbtn" data-act="extend">${ic("event_upcoming")}结束日期延后 5 天</button>` : ""}
      ${fold("了解规则", `<p class="fold">月底开的票常在下月初才到邮箱。报销上个月的票，结束日期往后留几天。</p>`)}</div>
    </div></div>`;
}
function startHTML() {
    const R = S.range, bad = R.start > R.end, bl = blockers(), off = bad || bl.length > 0 || checking() || S.starting || S.clearing;
    const why = bl.length ? `先补上${bl.map((s) => s.name).join("、")}` : bad ? "先改对时间范围" : "";
    return `<div class="startbar"><div class="t"><b>${fmt(R.start)} 至 ${fmt(R.end)}</b>
    ${why ? `<small class="why">${why}</small>` : `<small title="${esc(S.save.dir)}">${esc(addr())} · ${esc(S.save.dir)}</small>`}</div>
    <button class="btn btn--pri btn--lg" data-act="start" ${off ? "disabled" : ""} ${S.starting ? 'aria-busy="true"' : ""}>${S.starting ? SPIN + "正在启动" : ic("play_arrow") + "开始拉取"}</button></div>`;
}
function homeHTML() {
    if (S.run.st !== "idle") return busy() ? runHTML() : endHTML();
    const bl = blockers(), L = S.lastRun;
    const notice = locked()
        ? `<div class="notice is-info" data-key="locked">${ic("lock")}<span class="t"><b>本次复跑，邮箱、目录和时间已固定</b></span></div>`
        : S.firstLanding && !bl.length && S.remember ? `<div class="notice" data-key="first">${ic("check_circle")}<span class="t"><b>配置已保存</b></span><button class="btn btn--ghost" data-act="dismiss">知道了</button></div>` : "";
    return `<div class="home" data-key="home"><div class="home-in">
    <div class="home-head"><div><h1>本次拉取</h1><p class="sub">选好时间范围就能开始</p></div></div>
    ${notice}
    <div id="range">${rangeHTML()}</div><div class="home-end"><div id="start">${startHTML()}</div>
    ${L && !bl.length ? `<div class="last">${ic("history")}<span>上次 ${cn(L.at)} · 归档 ${L.count} 张</span><button class="linkbtn" data-act="openDir" data-path="${esc(L.output)}">打开输出文件夹</button></div>` : ""}</div>
  </div></div>`;
}

/* 运行中 */
const num = (v) => Number.isFinite(Number(v)) ? Number(v) : 0;
function elapsed(sec) {
    const t = Math.max(0, Math.floor(num(sec)));
    const h = Math.floor(t / 3600), m = Math.floor((t % 3600) / 60), s = t % 60;
    return h ? `${h}:${p2(m)}:${p2(s)}` : `${p2(m)}:${p2(s)}`;
}
function lockline(extra = "") {
    const R = S.run.sub;
    return `<div class="lockline"><span>${ic("date_range")}${fmt(R.start)} 至 ${fmt(R.end)}</span><span>共 ${dayCount(R.start, R.end)} 天</span><span>${ic("mail")}${esc(R.email)}</span>${extra}</div>`;
}
function runHTML() {
    return `<div class="home" data-key="run"><div class="home-in">
    <div class="home-head"><div><h1>正在拉取</h1>${lockline()}</div><div id="rStop"></div></div>
    <div class="prog"><div class="prog-top"><b id="rStage"></b><span id="rPct"></span></div><div class="bar" role="progressbar" aria-valuemin="0" aria-valuemax="100" id="rBarW"><i id="rBar" style="width:0%"></i></div><small id="rDetail"></small></div>
    <div class="runcols"><div><ul class="stages" id="rStages"></ul>
      <div class="meta"><div><small>已用时间</small><b id="mEl"></b></div><div><small>已扫描邮件</small><b id="mMail"></b></div><div><small>已识别发票</small><b id="mRec"></b></div><div id="mBadW"><small>异常</small><b id="mBad"></b></div></div></div>
      <div class="live"><div class="live-h"><div class="g-tabs" role="tablist"><button role="tab" data-act="liveTab" data-v="list" aria-selected="${S.liveTab === "list"}">已归档</button><button role="tab" data-act="liveTab" data-v="log" aria-selected="${S.liveTab === "log"}">日志</button></div></div><div class="live-b" id="rList"></div></div></div>
  </div></div>`;
}
const money = (a) => String(a || "").replace(/^¥\s*/, "¥");
const shortDate = (d) => /^\d{4}-\d{2}-\d{2}$/.test(String(d || "")) ? String(d).slice(5) : safeText(d, "");
function invRow(item, isNew) {
    return `<div class="lrow ${isNew ? "is-new" : ""}" data-key="r-${esc(item.path || item.id)}"><span class="cat">${esc(item.category)}</span><span title="${esc(item.merchant)}">${esc(item.merchant)}</span><span class="amt">${esc(money(item.amount))}</span><span class="dt">${esc(shortDate(item.date))}</span></div>`;
}
function stageOf(p) {
    const stage = PHASE_STAGE[String(p.phase || "")] ?? 0;
    const stages = p.stages || {};
    let detail = String(p.status_text || "");
    if (stage === 2 && Object.keys(stages).length) {
        detail = PIPELINE_COUNTS.filter(([key]) => num((stages[key] || {}).total) > 0).map(([key, label]) => `${label} ${num(stages[key].done)}/${num(stages[key].total)}`).join(" · ");
    }
    if (detail === STAGES[stage]) detail = "";
    return { stage, detail };
}
const isBadLog = (log) => /error|red|rose/i.test(`${(log && log.color) || ""} ${(log && log.type) || ""}`);
function patchRun() {
    const r = S.run, p = r.prog || {}, stats = p.stats || {};
    if (!$("#rStage")) return;
    const { stage, detail } = stageOf(p), stopping = r.st === "stopping", pct = Math.max(0, Math.min(100, Math.floor(num(p.progress))));
    $("#rStage").textContent = stopping ? "正在停止" : STAGES[stage];
    $("#rPct").textContent = `${pct}%`;
    $("#rBar").style.width = `${pct}%`;
    $("#rBarW").setAttribute("aria-valuenow", String(pct));
    $("#rDetail").textContent = stopping ? safeText(p.status_text, "") : detail;
    morph($("#rStages"), STAGES.map((s, i) => `<li class="${i < stage ? "is-done" : i === stage ? "is-now" : ""}">${i < stage ? ic("check_circle") : i === stage ? SPIN : ic("radio_button_unchecked")}${s.replace("正在", "")}</li>`).join(""));
    $("#mEl").textContent = elapsed(p.elapsed_seconds);
    $("#mMail").textContent = num(stats.emails);
    $("#mRec").textContent = num(stats.invoices);
    $("#mBad").textContent = num(stats.errors);
    $("#mBadW").className = num(stats.errors) ? "is-bad" : "";
    const canStop = !!p.can_stop && !p.stop_requested;
    morph($("#rStop"), stopping ? `<button class="btn" disabled aria-busy="true">${SPIN}正在停止</button>`
        : `<button class="btn btn--danger" data-act="stop" ${canStop ? "" : "disabled"} title="${canStop ? "已归档的发票会保留" : "即将完成，不能停止"}">${ic("stop_circle")}停止</button>`);
    let h = "";
    if (S.liveTab === "log") {
        const logs = p.logs || [];
        h = logs.slice().reverse().map((log, i, a) => `<div class="logrow ${isBadLog(log) ? "is-bad" : ""}" data-key="l${a.length - i}-${esc(log.time)}"><time>${esc(String(log.time || "").replace(/^\[|\]$/g, ""))}</time><span>${esc(log.msg)}</span></div>`).join("") || `<div class="empty">还没有记录</div>`;
    } else {
        const items = ((r.results && r.results.successInvoices) || []).slice(-200).reverse();
        h = items.map((it) => invRow(it, !r.seen.has(it.path || it.id))).join("") || `<div class="empty">发票会陆续出现</div>`;
        items.forEach((it) => r.seen.add(it.path || it.id));
    }
    morph($("#rList"), h);
}

/* 结束 */
function tally(results) {
    const inv = (results && results.successInvoices) || [], summary = (results && results.summary) || {};
    const groups = (results && results.groupedErrorInvoices) || [];
    const group = (key) => groups.find((g) => g.key === key) || { count: 0, items: [] };
    const cats = {};
    let nonTarget = 0;
    inv.forEach((it) => { if (it.category === NON_TARGET) nonTarget += 1; else cats[it.category || "其他"] = (cats[it.category || "其他"] || 0) + 1; });
    return {
        emails: num(summary.emails), archived: inv.length - nonTarget, nonTarget,
        manual: num(summary.manual_check_count) || num(group("manual_review").count),
        manualItems: group("manual_review").items || [],
        errors: group("processing_error"), retained: num(summary.retention_count) || num(group("retained_record").count),
        cats: Object.entries(cats).sort((a, b) => b[1] - a[1]),
        output: (results && results.output_path) || S.save.dir,
    };
}
const readableReason = (item) => /^[A-Z0-9_]+$/.test(String(item.reason || "")) ? safeText(item.status, "") : safeText(item.reason, safeText(item.status, ""));
const hasAmount = (a) => !!a && a !== "---" && Number(String(a).replace(/[^\d.]/g, "")) > 0;
const itemLabel = (item) => { const a = money(item.amount); return hasAmount(a) ? `${safeText(item.merchant, "")} ${a}` : safeText(item.merchant, safeText(item.name, "")); };
function failLine(text) {
    if (/邮箱/.test(text)) return "检查邮箱和网络后重新拉取";
    if (/GLM|API/.test(text)) return "检查 API Key 后重新拉取";
    return "稍后重新拉取";
}
function endHTML() {
    const r = S.run, st = r.st, p = r.prog || {}, stats = p.stats || {}, t = tally(r.results);
    const openBtn = (pri) => `<button class="btn ${pri ? "btn--pri" : ""}" data-act="openDir" data-path="${esc(t.output)}" ${t.output ? "" : "disabled"}>${ic("folder_open")}打开输出文件夹</button>`;
    const again = (pri) => `<button class="btn ${pri ? "btn--pri" : ""}" data-act="newBatch">${ic("restart_alt")}重新拉取</button>`;
    const took = `<span>${ic("timer")}用时 ${elapsed(p.elapsed_seconds)}</span>`;
    const resNote = `<div class="notice is-err" data-key="res-err">${ic("error")}<span class="t"><b>结果没读出来</b></span>${fold("详细信息", `<p class="fold">${esc(r.resErr)}</p>`)}</div>`;
    const retry = (pri) => `<button class="btn ${pri ? "btn--pri" : ""}" data-act="retryResults" ${r.resPromise ? 'disabled aria-busy="true"' : ""}>${r.resPromise ? SPIN : ic("refresh")}重新读取</button>`;
    if (st !== "done") {
        const E = {
            stopped: { h1: "已停止", kind: "is-warn", icon: "info", line: "没处理完的需重新拉取" },
            quota: { h1: "额度用完了", kind: "is-err", icon: "error", line: "充值或换 Key 后重新拉取", raw: p.quota_message },
            failed: { h1: String(p.status_text || "").length <= 14 ? safeText(p.status_text, "拉取失败") : "拉取失败", kind: "is-err", icon: "error", line: failLine(`${p.status_text || ""} ${p.last_error || ""}`), raw: [String(p.status_text || "").length > 14 ? p.status_text : "", p.last_error].filter(Boolean).join(" · ") },
        }[st];
        const dl = num(((r.stages || {}).download || {}).done);
        return `<div class="home" data-key="end-${st}"><div class="home-in"><div class="home-head"><div><h1>${esc(E.h1)}</h1>${lockline(took)}</div></div>
      <div class="notice ${E.kind}">${ic(E.icon)}<span class="t"><b>${E.line}</b></span>${E.raw ? fold("详细信息", `<p class="fold">${esc(E.raw)}</p>`) : ""}</div>
      ${r.resErr ? resNote : `<div class="totals"><div><b>${num(stats.emails)}</b><small>封已扫描</small></div><div><b>${dl}</b><small>封已下载</small></div><div><b>${t.archived + t.nonTarget}</b><small>张已归档</small></div><div><b>${num(stats.errors)}</b><small>条异常</small></div></div>`}
      <div class="acts">${r.resErr ? retry(false) : ""}${st === "quota" ? `<button class="btn btn--pri" data-act="edit" data-step="model" ${S.model.st === "testing" ? "disabled" : ""}>${ic("key")}更换 API Key</button>${pricing("去充值")}${again(false)}` : again(true)}${openBtn(false)}</div></div></div>`;
    }
    if (r.resErr) {
        return `<div class="home" data-key="end-done-err"><div class="home-in"><div class="home-head"><div><h1>拉取完成</h1>${lockline(took)}</div></div>
      ${resNote}<div class="acts">${retry(true)}${openBtn(false)}${again(false)}</div></div></div>`;
    }
    const max = Math.max(1, ...t.cats.map((c) => c[1]), t.nonTarget);
    const items = t.manualItems, extra = (n) => Math.max(0, t.manual - n);
    const todoRows = items.slice(0, 8).map((it, i) => `${i === 3 && extra(3) ? `<li class="more"><span>另有 ${extra(3)} 份</span><span></span></li>` : ""}<li class="${i > 2 ? "tall" : ""}"><span title="${esc(itemLabel(it))}">${esc(itemLabel(it))}</span><span title="${esc(readableReason(it))}">${esc(readableReason(it))}</span></li>`).join("")
        + (extra(8) ? `<li class="more2"><span>另有 ${extra(8)} 份</span><span></span></li>` : "");
    const errItems = t.errors.items || [];
    const pending = (t.manual ? `<div class="todo"><div class="todo-h">${ic("warning")}${t.manual} 份待人工复核</div>
          <ul>${todoRows}</ul>
          <button class="btn" data-act="openManual">${ic("folder_open")}打开待人工复核文件夹</button></div>` : "")
        + (num(t.errors.count) ? `<div class="bad">${ic("error")}<div><b>${num(t.errors.count)} 条处理异常</b><small>${esc(errItems.length ? readableReason(errItems[0]) : "")}${errItems.length > 1 ? " 等" : ""}</small></div></div>` : "")
        + (t.retained ? `<div class="kept">${ic("info")}<div><b>${t.retained} 条暂存记录</b><small>导出明细可查看</small></div></div>` : "");
    return `<div class="home" data-key="end-done"><div class="home-in">
    <div class="home-head"><div><h1>拉取完成</h1>${lockline(took)}</div><button class="btn" data-act="newBatch">${ic("restart_alt")}开始新批次</button></div>
    <div class="totals"><div><b>${t.emails}</b><small>封邮件</small></div><div><b>${t.archived}</b><small>张已归档</small></div><div class="${t.manual ? "is-amber" : ""}"><b>${t.manual}</b><small>份待人工复核</small></div><div><b>${t.nonTarget}</b><small>张非目标公司</small></div></div>
    <div class="donecols">
      <div class="blk"><h2>分类</h2>${t.cats.length || t.nonTarget ? `<ul class="cats">
        ${t.cats.map(([n, c]) => `<li><span title="${esc(n)}">${esc(n)}</span><i style="width:${c / max * 100}%"></i><b>${c}</b></li>`).join("")}
        ${t.nonTarget ? `<li class="sep"><span>非目标公司</span><i class="is-grey" style="width:${t.nonTarget / max * 100}%"></i><b>${t.nonTarget}</b></li>` : ""}</ul>` : `<p class="empty">本次没有归档发票</p>`}</div>
      <div class="blk"><h2>待处理</h2>${pending || `<p class="clear">${ic("check_circle")}没有要处理的票据</p>`}</div></div>
    <div class="acts">${openBtn(true)}<button class="btn" data-act="export" ${S.exporting ? 'disabled aria-busy="true"' : ""}>${S.exporting ? SPIN : ic("download")}导出结果明细</button></div>
  </div></div>`;
}

/* 整页状态与报错提示 */
function bootHTML() {
    if (S.boot === "loading") return `<div class="state" data-key="boot-loading"><div class="state-box">${SPIN}<h2>正在读取配置</h2></div></div>`;
    return `<div class="state" data-key="boot-failed"><div class="state-box is-err">${ic("error")}<h2>读取配置失败</h2>
    ${S.bootError ? fold("详细信息", `<p class="fold">${esc(S.bootError)}</p>`) : ""}<button class="btn btn--pri" data-act="reload">${ic("refresh")}重试</button></div></div>`;
}
function toastHTML() {
    const t = S.toast;
    if (!t) return "";
    return `<div class="notice is-err" data-key="toast-${esc(t.title)}">${ic("error")}<span class="t"><b>${esc(t.title)}</b></span>${t.detail ? fold("详细信息", `<p class="fold">${esc(t.detail)}</p>`) : ""}<button class="eye" data-act="closeToast" aria-label="关闭提示" title="关闭提示">${ic("close")}</button></div>`;
}
function report(title, error) {
    const detail = error instanceof Error ? error.message : typeof error === "string" ? error : (error && error.message) || "";
    S.toast = { title, detail };
}

/* 渲染 */
function mainHTML() {
    if (S.boot !== "ready") return bootHTML();
    if (S.view === "home" && !S.editing) return homeHTML();
    const id = S.view === "home" ? S.editing : S.step;
    if (id === "intro") {
        return `<div class="form" data-key="form-intro"><div class="form-in">${head("第一次使用，先开通四项", "每项都有步骤，可以先跳过")}
      <ul class="need">
        <li>${ic("mail")}<b>邮箱</b><span class="d">QQ 或 163，要用授权码</span></li>
        <li>${ic("document_scanner")}<b>识别模型</b><span class="d">智谱 API Key</span></li>
        <li>${ic("apartment")}<b>目标公司</b><span class="d">发票抬头上的公司名</span></li>
        <li>${ic("folder")}<b>保存位置</b><span class="d">存放发票的文件夹</span></li>
      </ul><div class="form-foot"><span></span><button class="btn btn--pri" data-act="begin">从邮箱开始${ic("arrow_forward")}</button></div></div></div>
      <aside class="guide" id="guide" data-key="guide-intro">${GUIDES.intro()}</aside>`;
    }
    return `<div class="form" data-key="form-${id}"><div class="form-in"><div id="formBody">${FORMS[id]()}</div><div class="form-foot" id="foot">${footHTML(id)}</div></div></div><aside class="guide" id="guide" data-key="guide-${id}" aria-label="照着做">${GUIDES[id]()}</aside>`;
}
const curStep = () => S.view === "home" ? S.editing : S.step;
function render() {
    morph($("#rail"), railHTML());
    morph($("#main"), mainHTML());
    morph($("#toast"), toastHTML());
    if (busy() && !S.editing) patchRun();
    S.flash = false;
    const sig = `${S.boot}/${S.view}/${S.step}/${S.editing}`;
    if (sig !== lastSig) { lastSig = sig; const to = $("#formBody input:not([readonly]):not(:disabled)") || $("#formBody [data-act=chooseDir]") || $(".rail-nav"); if (to) to.focus(); }
    queueSave();
}

/* 自动保存：编辑未提交时不落盘，内容没变也不重复写 */
function queueSave() {
    if (S.boot !== "ready" || S.editing || S.clearing) return;
    const sig = persistSig();
    if (sig === savedSig) return;
    clearTimeout(saveTimer);
    saveTimer = setTimeout(() => enqueueSave(async () => {
        const target = persistSig();
        if (S.boot !== "ready" || S.editing || S.clearing || target === savedSig) return;
        try {
            const result = await persistUserSettings(settingsOf(), runSettingsOf(), S.runContext);
            if (result && result.success === false) throw new Error(result.message || "");
            savedSig = target;
        } catch (error) {
            report("配置没保存上", error);
            render();
        }
    }), 400);
}

/* 测试 */
function settleTest(id, kind, msg) {
    const o = S[id];
    if (kind) { o.st = "fail"; o.err = kind; o.msg = msg; S.guideTab = "fix"; } else { o.st = "ok"; o.err = null; o.msg = ""; S.guideTab = "steps"; }
    S.flash = true; render();
    if (curStep() !== id || !(document.activeElement === document.body || ($("#formBody") && $("#formBody").contains(document.activeElement)))) return;
    const target = kind ? $(id === "mail" ? "#mCode" : "#kKey") : $("[data-act=next], [data-act=saveEdit]");
    if (target) { target.focus(); if (kind) target.select(); }
}
async function runTest(id, call, codes) {
    const o = S[id];
    if (o.st === "testing") return;
    const seq = ++o.seq;
    o.st = "testing"; o.err = null; render();
    let kind = null, msg = "";
    try {
        const r = await call();
        if (!r || !r.success) { kind = codes[r && r.code] || (id === "mail" ? "error" : "unknown"); msg = safeText(r && r.message, ""); }
    } catch (error) {
        kind = id === "mail" ? "error" : "unknown";
        msg = error && error.message ? error.message : String(error);
    }
    if (seq !== o.seq || S[id] !== o) return;
    settleTest(id, kind, msg);
}
function testMail() {
    const m = S.mail;
    if (!m.user.trim() || !m.code.trim()) { m.st = "fail"; m.err = "empty"; m.msg = ""; render(); $(m.user.trim() ? "#mCode" : "#mUser").focus(); return; }
    runTest("mail", () => callApi("test_email_auth", addr(), m.code.trim()), MAIL_CODE);
}
function testModel() {
    const m = S.model;
    if (!m.key.trim()) { m.st = "fail"; m.err = "empty"; m.msg = ""; render(); $("#kKey").focus(); return; }
    runTest("model", () => callApi("test_connection", addr(), "", m.key.trim()), MODEL_CODE);
}

/* 运行 */
function stopPolling() { clearInterval(progTimer); clearInterval(resTimer); progTimer = resTimer = null; }
function endStateOf(p) {
    if (p.quota_exhausted) return "quota";
    if (p.run_state === "failed") return "failed";
    if (p.stop_requested || p.status_text === "已安全停止") return "stopped";
    return "done";
}
function pollResults() {
    const run = S.run;
    if (!run.resPromise) {
        run.resPromise = (async () => {
            try {
                run.results = await callApi("get_results");
                run.resErr = null;
            } catch (error) {
                run.resErr = error && error.message ? error.message : String(error);
                if (run.st === "running" || run.st === "stopping") report("读取结果失败", error);
                render();
            } finally {
                run.resPromise = null;
            }
        })();
    }
    return run.resPromise;
}
async function pollProgress() {
    const run = S.run;
    if (run.progBusy) return;
    run.progBusy = true;
    let p;
    try {
        p = await callApi("get_progress");
    } catch (error) {
        if (!S.toast || S.toast.title !== "读取进度失败") { report("读取进度失败", error); render(); }
        return;
    } finally {
        run.progBusy = false;
    }
    if (!p || S.run !== run || !busy()) return;
    run.prog = p;
    if (Object.keys(p.stages || {}).length) run.stages = p.stages;
    if (!p.is_running && ["completed", "failed"].includes(p.run_state)) {
        stopPolling();
        run.st = "ending";
        await run.resPromise;
        await pollResults();
        run.st = endStateOf(p);
        finishRun(run);
        return;
    }
    if (p.stop_requested && S.run.st === "running") { S.run.st = "stopping"; render(); return; }
    patchRun();
}
function finishRun(run) {
    if (run.st === "done" && !run.resErr) { const t = tally(run.results); S.lastRun = { at: today(), count: t.archived, output: t.output }; }
    render();
}
function enterRun(prog, sub) {
    S.run = { st: prog && prog.stop_requested ? "stopping" : "running", prog: prog || {}, results: null, seen: new Set(), sub: sub || { start: S.range.start, end: S.range.end, email: addr() } };
    S.editing = false; S.firstLanding = false; S.liveTab = "list";
    render();
    stopPolling();
    progTimer = setInterval(pollProgress, 1000);
    resTimer = setInterval(pollResults, 3000);
    pollProgress();
    pollResults();
}
async function startRun() {
    if (S.starting || S.clearing || busy()) return;
    const bl = blockers();
    if (bl.length || S.range.start > S.range.end) { report(bl.length ? `先补上${bl.map((s) => s.name).join("、")}` : "先改对时间范围"); render(); return; }
    const settings = settingsOf(), runSettings = runSettingsOf(), sig = persistSig(), sub = { start: S.range.start, end: S.range.end, email: settings.email };
    S.starting = true; render();
    try {
        /* 后端受理时会再存一次本次配置，启动也排进保存队列，启动期间改的配置才会在它之后落盘 */
        const result = await enqueueSave(async () => {
            const saved = await persistUserSettings(settings, runSettings, S.runContext);
            if (!saved || saved.success !== false) savedSig = sig;
            return callApi("start_processing", "", settings.save_path, runSettings.date_from, runSettings.date_to, settings.email, settings.auth_code, settings.api_key, settings.company);
        });
        if (!result || !result.success) throw new Error((result && result.message) || "");
        S.starting = false;
        enterRun(null, sub);
    } catch (error) {
        S.starting = false;
        report("没能开始拉取", error);
        render();
    }
}

/* 窗口按钮 */
async function windowAction(run, failTitle) {
    if (S.winBusy) return;
    S.winBusy = true;
    try {
        const result = await run();
        if (!result || !result.success) throw new Error((result && result.message) || "");
    } catch (error) {
        report(failTitle, error);
        render();
    } finally {
        S.winBusy = false;
    }
}

async function folderAction(run, failTitle) {
    try {
        const result = await run();
        if (result && result.success === false) throw new Error(result.message || "");
    } catch (error) {
        report(failTitle, error);
        render();
    }
}

const ACTS = {
    begin() { S.step = "mail"; },
    openStep(el) { S.step = el.dataset.step; S.guideTab = S[S.step].st === "fail" ? "fix" : "steps"; },
    provider(el) { const m = S.mail; if (m.provider !== el.dataset.v) { m.provider = el.dataset.v; m.st = "idle"; m.err = null; m.seq += 1; S.guideTab = "steps"; } },
    toggleShow(el) { const o = S[el.dataset.k]; o.show = !o.show; },
    testMail() { testMail(); return false; },
    testModel() { testModel(); return false; },
    gtab(el) { S.guideTab = el.dataset.v; },
    skip() { const id = S.step; S[id].st = "skip"; ACTS.advance(); },
    prev() { const i = STEPS.findIndex((s) => s.id === S.step); S.step = STEPS[i - 1].id; S.guideTab = "steps"; },
    next() {
        const id = S.step;
        if (id === "company") S.company.st = "ok";
        if (id === "save") { if (!S.save.dir) { S.save.err = true; S.save.st = "fail"; return; } S.save.st = "ok"; }
        ACTS.advance();
    },
    advance() {
        const i = STEPS.findIndex((s) => s.id === S.step); S.guideTab = "steps";
        if (i < 3) S.step = STEPS[i + 1].id; else { S.view = "home"; S.firstLanding = true; S.range = presetRange("last_month"); }
    },
    async chooseDir() {
        try {
            const result = await callApi("choose_directory");
            if (result && result.success && result.path) { S.save.dir = result.path; S.save.err = false; if (S.save.st === "fail") S.save.st = "idle"; }
        } catch (error) {
            report("没能打开文件夹选择", error);
        }
        render();
        return false;
    },
    remember() { S.remember = !S.remember; },
    clearAsk() { S.confirmClear = true; }, clearNo() { S.confirmClear = false; },
    async clearYes() {
        if (S.clearing) return false;
        S.clearing = true;
        clearTimeout(saveTimer);
        render();
        await saveChain;
        try {
            const result = await callApi("clear_user_settings");
            if (result && result.success === false) throw new Error(result.message || "");
        } catch (error) {
            S.clearing = false;
            S.confirmClear = false;
            report("没能清除配置", error);
            render();
            return false;
        }
        stopPolling();
        try { window.sessionStorage.removeItem(SESSION_SETTINGS_KEY); window.sessionStorage.removeItem(SESSION_RUN_SETTINGS_KEY); } catch (error) { console.warn("Failed to clear session state", error); }
        boot();
        return false;
    },
    goHome() { if (S.editing) ACTS.cancelEdit(); },
    edit(el) { if (S.editing) ACTS.cancelEdit(); const id = el.dataset.step; S.snap = JSON.stringify(S[id]); S.editing = id; S.step = id; S.guideTab = S[id].st === "fail" ? "fix" : "steps"; },
    cancelEdit() { const id = S.editing, seq = S[id].seq; S[id] = JSON.parse(S.snap); if ("seq" in S[id]) S[id].seq = seq + 1; S.editing = false; },
    saveEdit() { const id = S.editing; if (id === "company" || id === "save") { if (id === "save" && !S.save.dir) { S.save.err = true; return; } S[id].st = "ok"; } S.editing = false; },
    recheck() {
        if (checking()) return false;
        if (S.mail.user.trim() && S.mail.code.trim()) testMail();
        if (S.model.key.trim()) testModel();
        return false;
    },
    dismiss() { S.firstLanding = false; },
    preset(el) { const v = el.dataset.v; if (v === "custom") { S.range.preset = "custom"; S.range.pick = false; } else S.range = presetRange(v); },
    calNav(el) { const v = S.range.view; S.range.view = D(v.getFullYear(), v.getMonth() + Number(el.dataset.v), 1); },
    day(el) {
        const R = S.range, d = parseDate(el.dataset.d); R.preset = "custom";
        if (!R.pick) { R.start = d; R.end = d; R.pick = true; } else { if (d < R.start) { R.end = R.start; R.start = d; } else R.end = d; R.pick = false; }
    },
    extend() { const R = S.range; R.end = addDays(R.end, 5); R.preset = "custom"; R.view = D(R.end.getFullYear(), R.end.getMonth() - 1, 1); },
    start() { startRun(); return false; },
    async stop() {
        if (S.run.st !== "running") return false;
        S.run.st = "stopping"; patchRun(); render();
        try {
            const result = await callApi("stop_processing");
            if (!result || !result.success) throw new Error((result && result.message) || "");
        } catch (error) {
            if (S.run.st === "stopping" && !(S.run.prog || {}).stop_requested) S.run.st = "running";
            report("没能停止", error);
            render();
        }
        return false;
    },
    liveTab(el) { S.liveTab = el.dataset.v; },
    async retryResults() {
        const run = S.run, pending = pollResults();
        render();
        await pending;
        if (S.run === run) finishRun(run);
    },
    newBatch() { stopPolling(); S.run = { st: "idle" }; },
    openDir(el) { const path = el.dataset.path; if (path) folderAction(() => callApi("open_folder", path), "没能打开文件夹"); return false; },
    openManual() { folderAction(() => callApi("open_manual_check_folder"), "没能打开文件夹"); return false; },
    async export() {
        if (S.exporting) return false;
        S.exporting = true; render();
        try {
            const result = await callApi("export_run_summary", tally(S.run.results).output || "");
            if (!result || !result.success) throw new Error((result && result.message) || "");
            if (!result.path) throw new Error("结果明细已导出，但未返回文件路径。");
            const opened = await callApi("view_invoice", result.path);
            if (!opened || !opened.success) throw new Error((opened && opened.message) || "结果明细已导出，但打开文件失败。");
        } catch (error) {
            report("导出没成功", error);
        }
        S.exporting = false; render();
        return false;
    },
    closeToast() { S.toast = null; },
    reload() { location.reload(); return false; },
    disclaimer(el) { dlgOpener = el; $("#dlg").hidden = false; $("#dlg button").focus(); return false; },
    closeDlg() { $("#dlg").hidden = true; if (dlgOpener) dlgOpener.focus(); dlgOpener = null; return false; },
    homepage() { openExternalUrl(APP_VISIBLE_COPY.githubUrl); return false; },
    winMin() { windowAction(() => callApi("minimize_window"), "没能最小化窗口"); return false; },
    winMax() { windowAction(() => callApi("maximize_window"), "没能最大化窗口"); return false; },
    winClose() { windowAction(() => callApi("close_window"), "没能关闭程序"); return false; },
};
const go = (act, el) => { const r = ACTS[act](el); if (r !== false && !(r instanceof Promise)) render(); };
document.addEventListener("click", (e) => {
    if (e.target.id === "dlg") { ACTS.closeDlg(); return; }
    const el = e.target.closest("[data-act]");
    if (!el || el.disabled) return;
    go(el.dataset.act, el);
});
document.addEventListener("input", (e) => {
    const b = e.target.dataset.bind;
    if (!b) return;
    const [o, f] = b.split(".");
    S[o][f] = e.target.value;
    if (o === "company") { if (f === "name" && !S.editing) S.company.st = "idle"; }
    else if (S[o].st !== "idle") { S[o].st = "idle"; S[o].err = null; S[o].msg = ""; S.guideTab = "steps"; }
    render();
});
document.addEventListener("change", (e) => {
    const which = e.target.dataset.date;
    if (!which || locked()) return;
    let d = parseDate(e.target.value);
    if (!d) { e.target.value = fmt(S.range[which]); return; }
    if (d > today()) d = today();
    S.range[which] = d; S.range.preset = "custom"; S.range.pick = false;
    S.range.view = D(S.range.end.getFullYear(), S.range.end.getMonth() - 1, 1); e.target.value = fmt(d); render();
});
document.addEventListener("keydown", (e) => {
    const t = e.target;
    if (!$("#dlg").hidden) { if (e.key === "Escape") ACTS.closeDlg(); else if (e.key === "Tab") { e.preventDefault(); $("#dlg button").focus(); } return; }
    if (e.key === "Escape") {
        const open = [...document.querySelectorAll("details[open]")];
        if (!open.length) return;
        const own = t.closest && t.closest("details[open]");
        open.forEach((d) => { d.open = false; });
        if (own) $("summary", own).focus();
        return;
    }
    if (e.key === "Enter" && !e.isComposing && t.matches("input[data-bind]")) {
        const id = curStep(), o = S[id];
        e.preventDefault();
        if (!o || o.st === "testing") return;
        if (id === "mail" || id === "model") go(o.st === "ok" ? (S.editing ? "saveEdit" : "next") : id === "mail" ? "testMail" : "testModel");
        else if (t.id === "cName" && canPass(id)) go(S.editing ? "saveEdit" : "next");
        return;
    }
    const step = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7 }[e.key];
    if (step && t.matches(".cal-g button")) {
        const to = $(`.cal-g button[data-d="${fmt(addDays(parseDate(t.dataset.d), step))}"]:not(:disabled)`);
        e.preventDefault();
        if (to) to.focus();
    }
});

/* 启动 */
async function boot() {
    clearTimeout(autostartTimer);
    S = fresh();
    lastSig = "";
    render();
    let shell, prog = null;
    try {
        [shell, prog] = await Promise.all([loadShellState(), callApi("get_progress").catch(() => null)]);
    } catch (error) {
        S.boot = "failed";
        S.bootError = error && error.message ? error.message : String(error);
        render();
        return;
    }
    applyShellState(S, shell);
    S.boot = "ready";
    savedSig = persistSig();
    lastSig = `${S.boot}/${S.view}/${S.step}/${S.editing}`;
    document.body.classList.add("boot");
    if (prog && prog.is_running) { S.view = "home"; enterRun(prog); } else render();
    requestAnimationFrame(() => requestAnimationFrame(() => document.body.classList.remove("boot")));
    const rc = S.runContext;
    if (!busy() && shouldAutostartControlledRun(rc) && !isControlledAutostartConsumed(rc)) {
        autostartTimer = setTimeout(() => {
            markControlledAutostartConsumed(rc);
            startRun();
        }, Math.max(0, Number(rc.autostart_delay_ms || 0)));
    }
}

$("#titlebar").innerHTML = titlebarHTML();
boot();
