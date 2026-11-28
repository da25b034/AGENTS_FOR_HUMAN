import { API } from "./config.js";

const el = id => document.getElementById(id);

function timeout(ms) {
    const controller = new AbortController;
    setTimeout(() => controller.abort(), ms);
    return controller.signal;
}

function requestId() {
    return Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, "0")).join("");
}

let role = "operator", pageLoaded = false, mode, token, selected, snapshot, detail, busy = false, loading = false, cursor = null, older = [], pinned = null;

let login;

let pending = JSON.parse(sessionStorage.getItem("pendingCommands") || "{}");

const labels = {
    ACCEPT: "Accept offer",
    PICKUP: "Confirm pickup",
    TRANSIT: "Start transit",
    DELIVER: "Confirm receipt",
    FAIL: "Report rider failure",
    CANCEL: "Cancel rescue",
    DISPOSE: "Record disposal",
    REEVALUATE: "Re-evaluate"
};

const cases = [ "HUMAN_REVIEW", "HUMAN_REQUIRED", "SAFETY_BLOCKED", "NEEDS_CLARIFICATION" ];

const transitions = {
    ASSIGNED: [ "ACCEPT", "FAIL", "CANCEL" ],
    ACCEPTED: [ "PICKUP", "FAIL", "CANCEL" ],
    PICKED_UP: [ "TRANSIT", "FAIL" ],
    IN_TRANSIT: [ "DELIVER", "FAIL" ],
    CUSTODY_REVIEW: [ "DISPOSE" ]
};

function replaceContent(target, ...children) {
    target.textContent = "";
    target.append(...children);
}

function node(tag, value) {
    const n = document.createElement(tag);
    n.textContent = value;
    return n;
}

function button(text, fn) {
    const b = node("button", text);
    b.type = "button";
    b.onclick = fn;
    return b;
}

function say(text) {
    el("notice").textContent = text;
}

function time(value) {
    return value ? new Date(value).toLocaleString() : "Awaiting verification";
}

function local(value) {
    if (!value) return "";
    const d = new Date(value);
    d.setMinutes(d.getMinutes() - d.getTimezoneOffset());
    return d.toISOString().slice(0, 19);
}

function options(id, rows) {
    const s = el(id), previous = s.value;
    if (JSON.stringify(rows.map(x => [ x.id, x.name ])) === s.dataset.rows) return;
    s.dataset.rows = JSON.stringify(rows.map(x => [ x.id, x.name ]));
    replaceContent(s, ...rows.map(x => new Option(x.name, x.id)));
    if (rows.some(x => x.id === previous)) s.value = previous;
}

async function request(path, method = "GET", body, key) {
    const headers = {};
    if (token) headers.Authorization = "Bearer " + token;
    if (body) headers["Content-Type"] = "application/json";
    if (key) headers["Idempotency-Key"] = key;
    const r = await fetch(API + path, {
        method: method,
        headers: headers,
        body: body ? JSON.stringify(body) : undefined,
        signal: timeout(15e3)
    });
    const data = await r.json();
    if (!r.ok) {
        const d = Array.isArray(data.detail) ? data.detail.map(x => x.msg).join(", ") : data.detail;
        throw new Error(d || "Request failed (" + r.status + ")");
    }
    return data;
}

async function mutation(path, body) {
    const material = new TextEncoder().encode(JSON.stringify([token, path, body]));
    const digest = await crypto.subtle.digest("SHA-256", material);
    const fingerprint = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("");
    const key = pending[fingerprint] || requestId();
    pending[fingerprint] = key;
    sessionStorage.setItem("pendingCommands", JSON.stringify(pending));
    const res = await request(path, "POST", body, key);
    delete pending[fingerprint];
    sessionStorage.setItem("pendingCommands", JSON.stringify(pending));
    return res;
}

async function act(fn) {
    if (busy) return;
    busy = true;
    document.querySelector("main").setAttribute("aria-busy", "true");
    try {
        await fn();
    } catch (e) {
        say(e.message);
    } finally {
        busy = false;
        document.querySelector("main").removeAttribute("aria-busy");
    }
}

async function session() {
    return (await request("/demo/session", "POST")).token;
}

function resetView() {
    older = [];
    pageLoaded = false;
    cursor = null;
    pinned = null;
    selected = null;
    detail = null;
    snapshot = null;
    el("rescue").hidden = true;
    replaceContent(el("queue"));
    el("metrics").textContent = "Loading…";
}

async function refresh() {
    if (loading || !token) return;
    loading = true;
    const before = token;
    try {
        const data = await request(role === "operator" ? "/network/" : "/inbox");
        if (before !== token) return;
        snapshot = data;
        el("connection").textContent = "Last synced " + time(data.as_of);
        el("workspace").hidden = false;
        el("login").hidden = true;
        el("metrics").textContent = data.metrics ? data.metrics.meals_delivered + " confirmed meals · " + data.metrics.auto_recoveries + " completed recoveries" : "My assigned rescues";
        options("vendor", data.vendors);
        options("quoteRider", data.riders);
        options("quoteNgo", data.ngos);
        const rows = [...new Map([...older, ...data.workflows].map(w => [w.id, w])).values()].sort((a, b) => b.id.localeCompare(a.id));
        if (!pageLoaded) cursor = data.next_cursor;
        el("older").hidden = !cursor;
        const signature = JSON.stringify(rows.map(w => [ w.id, w.updated ]));
        if (signature !== el("queue").dataset.signature) {
            el("queue").dataset.signature = signature;
            replaceContent(el("queue"), ...rows.map(w => button((w.quantity ?? "?") + " meals · " + w.status + " · " + w.vendor_id + " · " + time(w.created), () => act(() => openRescue(w.id, true)))));
            if (!rows.length) el("queue").textContent = "No reports yet.";
        }
        if (selected && (!detail || data.workflows.find(w => w.id === selected)?.updated !== detail.workflow.updated)) await openRescue(selected, false);
    } catch (e) {
        el("connection").textContent = "Data may be stale · " + e.message;
        if (mode === "operations") el("login").hidden = false;
    } finally {
        loading = false;
    }
}

async function openRescue(id, focus) {
    const before = token;
    selected = id;
    const d = await request("/workflows/" + encodeURIComponent(id));
    if (selected !== id || before !== token) return;
    detail = d;
    const w = d.workflow, p = d.plan;
    el("rescue").hidden = false;
    const awaitingReceipt = mode === "demo" && w.autonomous_demo && w.status === "IN_TRANSIT";
    el("title").textContent = (w.quantity ?? "?") + " meals · " + (awaitingReceipt ? "Awaiting recipient confirmation" : w.status);
    const parts = [ w.reason, "Workflow " + w.id, "Donor " + (snapshot?.vendors.find(x => x.id === w.vendor_id)?.name || w.vendor_id), "Pickup by " + time(w.pickup_deadline), "Deliver by " + time(w.deadline) ];
    if (w.autonomous_demo) parts.push(w.watch_capacity ? "Supervisor is waiting for rider or recipient capacity to change." : "Autonomous simulation · rider actions advance automatically.");
    if (awaitingReceipt) parts.push("Use Confirm receipt to acknowledge the handoff as the assigned recipient.");
    if (p) parts.push("Attempt " + w.attempts + " · " + p.status, "Rider " + (snapshot?.riders.find(x => x.id === p.rider_id)?.name || p.rider_id) + " → donor (" + p.pickup_mins + " min) → " + (snapshot?.ngos.find(x => x.id === p.ngo_id)?.name || p.ngo_id) + " (" + p.delivery_mins + " min). Margin at assignment " + p.margin + " min · " + p.route_source);
    if (w.decision) parts.push(w.decision.eligible + " of " + w.decision.evaluated + " pairs eligible. " + Object.entries(w.decision.rejected).map(([why, count]) => why + " (" + count + ")").join(" · "));
    replaceContent(el("facts"), ...parts.map(t => node("p", t)));
    if (w.children) {
        for (const [i, child] of w.children.entries()) {
            el("facts").append(button("Open load " + (i + 1), () => act(() => openRescue(child, true))));
        }
    }
    if (w.parent_id) el("facts").append(button("Open original batch", () => act(() => openRescue(w.parent_id, true))));
    const actions = cases.includes(w.status) ? [ "REEVALUATE", "CANCEL" ] : transitions[w.status] || [];
    replaceContent(el("actions"), ...actions.filter(a => (a !== "DELIVER" || mode === "demo" || role === "ngo") && (role === "operator" || role === "rider" && [ "ACCEPT", "PICKUP", "TRANSIT", "FAIL" ].includes(a) || role === "ngo" && a === "DELIVER" || role === "vendor" && a === "CANCEL")).map(a => button(labels[a], () => act(async () => {
        let note = "";
        if (a === "DISPOSE") {
            note = prompt("Record the custody resolution and evidence reference") || "";
            if (!note) return;
        }
        const result = await mutation("/workflows/" + id + "/actions", {
            action: a,
            plan_id: w.plan_id,
            note: note
        });
        say(result.reason);
        await openRescue(id, false);
        await refresh();
    }))));
    el("split").hidden = role !== "operator" || !cases.includes(w.status) || !w.evidence || !!w.parent_id;
    el("evidence").hidden = !cases.includes(w.status) || role !== "operator";
    el("clarify").hidden = w.status !== "NEEDS_CLARIFICATION" || ![ "operator", "vendor" ].includes(role);
    el("missingQtyField").hidden = !!w.quantity;
    el("missingQty").disabled = !!w.quantity;
    el("missingTimeField").hidden = !!w.pickup_deadline;
    el("missingTime").disabled = !!w.pickup_deadline;
    el("quoteFields").hidden = mode === "demo";
    if (pinned !== id) {
        pinned = id;
        el("evidence").reset();
        el("clarify").reset();
        el("qty").value = w.quantity || "";
        el("category").value = w.category;
        el("pickup").value = local(w.pickup_deadline);
        el("delivery").value = local(w.deadline);
    }
    replaceContent(el("history"), ...d.events.map(e => {
        const li = node("li", e.message + " ");
        li.append(node("small", time(e.timestamp) + " · " + e.actor + " · " + e.type));
        return li;
    }));
    if (focus) {
        el("title").tabIndex = -1;
        el("title").focus();
    }
}

async function resultView(r) {
    say(r.status.replace(/_/g, " ") + ". " + r.reason);
    await refresh();
    await openRescue(r.id, true);
}

el("report").onsubmit = e => {
    e.preventDefault();
    act(async () => {
        const text = el("message").value.trim();
        if (text.length < 3) throw Error("Enter a donation report.");
        const r = await mutation("/events/webhook/whatsapp", {
            sender_id: el("vendor").value,
            ...(mode === "demo" && { autonomous_demo: el("autonomous").checked }),
            text: text
        });
        el("message").value = "";
        await resultView(r);
    });
};

el("evidence").onsubmit = e => {
    e.preventDefault();
    act(async () => {
        const routes = mode === "demo" || !el("leg1").value && !el("leg2").value && !el("valid").value ? [] : [ {
            rider_id: el("quoteRider").value,
            ngo_id: el("quoteNgo").value,
            pickup_minutes: +el("leg1").value,
            delivery_minutes: +el("leg2").value,
            valid_until: new Date(el("valid").value).toISOString()
        } ];
        await resultView(await mutation("/workflows/" + selected + "/evidence", {
            quantity: +el("qty").value,
            category: el("category").value,
            pickup_deadline: new Date(el("pickup").value).toISOString(),
            delivery_deadline: new Date(el("delivery").value).toISOString(),
            evidence_reference: el("reference").value,
            routes: routes
        }));
    });
};

el("auth").onsubmit = e => {
    e.preventDefault();
    act(async () => {
        token = el("token").value.trim();
        el("token").value = "";
        role = (await request("/me")).role;
        el("report").parentElement.hidden = ![ "operator", "vendor" ].includes(role);
        resetView();
        await refresh();
    });
};

el("older").onclick = () => act(async () => {
    if (!cursor) return;
    const page = await request((role === "operator" ? "/network/" : "/inbox") + "?cursor=" + encodeURIComponent(cursor));
    pageLoaded = true;
    older.push(...page.workflows);
    cursor = page.next_cursor || "";
    await refresh();
    if (!page.next_cursor) {
        cursor = null;
        el("older").hidden = true;
    }
});

el("home").onclick = () => act(async () => {
    token = sessionStorage.getItem("home");
    resetView();
    await refresh();
    say("Intake workspace restored.");
});

for (const [name, label] of Object.entries({
    normal: "Normal rescue",
    rider_failure: "Rider failure",
    capacity_split: "Batch exceeds rider capacity",
    safety_block: "Safety block",
    clarification: "Missing details"
})) {
    el("scenarios").append(button(label, () => act(async () => {
        token = await session();
        resetView();
        await resultView(await mutation("/simulation/trigger/" + name + "?autonomous_demo=" + el("autonomous").checked, {}));
    })));
}

async function start() {
    try {
        const health = await fetch(API.replace(/\/api$/, "") + "/health", {
            signal: timeout(12e3)
        });
        if (!health.ok) throw Error("Health check failed");
        const config = await health.json();
        mode = config.mode;
        login = config.login;
        el("mode").textContent = mode === "demo" ? "Simulation · private sandbox" : "Operations";
        el("demo").hidden = mode !== "demo";
        el("autoOption").hidden = mode !== "demo";
        if (mode === "demo") {
            token = sessionStorage.getItem("home") || await session();
            sessionStorage.setItem("home", token);
            await refresh();
            if (!snapshot) {
                sessionStorage.removeItem("home");
                say("If the sandbox expired, reload to start a new one.");
            }
        } else {
            el("login").hidden = false;
            el("connection").textContent = "Sign in to load the queue";
            el("signin").hidden = !(login?.domain && login.origin === location.origin);
            const params = new URLSearchParams(location.search);
            if (params.has("code")) {
                const saved = JSON.parse(sessionStorage.getItem("oauth") || "null");
                history.replaceState({}, "", location.pathname);
                sessionStorage.removeItem("oauth");
                if (!saved || saved.state !== params.get("state") || Date.now() - saved.at > 6e5) throw Error("Sign-in session expired");
                const result = await fetch(login.domain + "/oauth2/token", {
                    method: "POST",
                    body: new URLSearchParams({
                        grant_type: "authorization_code",
                        client_id: login.client_id,
                        code: params.get("code"),
                        redirect_uri: location.origin + "/",
                        code_verifier: saved.verifier
                    })
                });
                if (!result.ok) throw Error("Code exchange failed");
                token = (await result.json()).access_token;
                role = (await request("/me")).role;
                el("report").parentElement.hidden = ![ "operator", "vendor" ].includes(role);
                await refresh();
            }
        }
    } catch (e) {
        say("Unable to reach the service. " + e.message);
        el("connection").textContent = "Disconnected";
    }
}

start();

async function poll() {
    if (!document.hidden && !busy) await refresh();
    setTimeout(poll, 5e3);
}

setTimeout(poll, 5e3);

el("clarify").onsubmit = e => {
    e.preventDefault();
    act(async () => {
        const r = await mutation("/workflows/" + selected + "/clarify", {
            quantity: el("missingQty").disabled ? undefined : +el("missingQty").value,
            pickup_deadline: el("missingTime").disabled ? undefined : new Date(el("missingTime").value).toISOString()
        });
        await resultView(r);
    });
};

el("split").onsubmit = e => {
    e.preventDefault();
    act(async () => {
        const quantities = el("loads").value.split(",").map(s => Number(s.trim()));
        await resultView(await mutation("/workflows/" + selected + "/split", {
            quantities: quantities
        }));
    });
};

el("signin").onclick = () => act(async () => {
    const verifier = requestId() + requestId(), state = requestId();
    const digest = await crypto.subtle.digest("SHA-256", (new TextEncoder).encode(verifier));
    const challenge = btoa(String.fromCharCode(...new Uint8Array(digest))).replace(/=/g, "").replace(/\+/g, "-").replace(/\//g, "_");
    sessionStorage.setItem("oauth", JSON.stringify({
        verifier: verifier,
        state: state,
        at: Date.now()
    }));
    const params = new URLSearchParams({
        response_type: "code",
        client_id: login.client_id,
        redirect_uri: location.origin + "/",
        scope: "openid",
        state: state,
        code_challenge: challenge,
        code_challenge_method: "S256"
    });
    location.assign(login.domain + "/oauth2/authorize?" + params);
});