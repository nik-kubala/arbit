// Test auto režimu rozšírenia: `node --test` v tomto adresári alebo `node test-auto.mjs`.
// Beží bez prehliadača – `chrome` API je atrapa, takže test overuje iba logiku pripájania,
// blokácie a odpojenia. Skutočný `chrome.debugger` vyžaduje live overenie (viď VERIFICATION.md).
import assert from "node:assert/strict";
import test from "node:test";
import vm from "node:vm";
import {readFile} from "node:fs/promises";
import {fileURLToPath} from "node:url";

const SOURCE = fileURLToPath(new URL("background.js", import.meta.url));
const POPUP = "chrome-extension://test/popup.html";
const PAGE = "https://www.bet365.com/#/HO/";
const UNKNOWN = "https://example.com/";

function harness(script) {
    const attached = [];                       // [{tabId, enabled:boolean}]
    const detached = [];
    const storage = {};
    const listeners = {updated: [], created: [], removed: [], detach: [], event: [], message: []};
    const control = {hold: new Set(), held: {attach: [], detach: [], enable: []}};   // test môže pozdržať API
    let uuid = 0;

    const chrome = {
        storage: {local: {
            async get(keys) {
                const out = {};
                for (const key of keys) if (key in storage) out[key] = storage[key];
                return out;
            },
            async set(values) { Object.assign(storage, values); },
        }},
        runtime: {
            id: "test",
            getURL: path => `chrome-extension://test/${path}`,
            onMessage: {addListener: fn => listeners.message.push(fn)},
        },
        action: {
            setBadgeText: async () => {},
            setBadgeBackgroundColor: async () => {},
            setTitle: async () => {},
        },
        tabs: {
            async query() { return [...tabs.values()].map(tab => ({...tab})); },
            async get(id) { return {...tabs.get(id)}; },
            onUpdated: {addListener: fn => listeners.updated.push(fn)},
            onCreated: {addListener: fn => listeners.created.push(fn)},
            onRemoved: {addListener: fn => listeners.removed.push(fn)},
        },
        debugger: {
            async attach({tabId}) {
                if (control.hold.has("attach")) await new Promise(resolve => control.held.attach.push(resolve));
                if (devtools.has(tabId)) throw new Error("Another debugger is already attached");
                attached.push(tabId);
                live.add(tabId);
            },
            async detach({tabId}) {
                // Skutočné odpojenie prebehne hneď; test môže pozdržať len návrat promise,
                // presne ako keď Chrome odpojí debugger a výsledok ešte len doručí.
                detached.push(tabId);
                live.delete(tabId);
                if (control.hold.has("detach")) await new Promise(resolve => control.held.detach.push(resolve));
            },
            async sendCommand({tabId}, method) {
                if (method === "Network.enable" && control.hold.has("enable")) {
                    await new Promise(resolve => control.held.enable.push(resolve));
                }
                if (method === "Network.enable") enabled.push(tabId);
                return {body: "", base64Encoded: false};
            },
            onDetach: {addListener: fn => listeners.detach.push(fn)},
            onEvent: {addListener: fn => listeners.event.push(fn)},
        },
        alarms: {create() {}, onAlarm: {addListener() {}}},
    };
    const tabs = new Map();                    // id -> {id, url, title}
    const enabled = [];
    const devtools = new Set();
    const live = new Set();                    // karty, ktoré má debugger práve pripojené

    const context = {
        chrome, console, URL, TextEncoder, TextDecoder, Uint8Array, atob,
        crypto: {randomUUID: () => `uuid-${++uuid}`},
        setInterval: () => 0, clearInterval: () => {}, setTimeout, clearTimeout,
        AbortSignal, fetch: async (url, options) => {
            const body = JSON.parse(options.body);
            return {ok: true, status: 200, async json() {
                return {ack: body.messages.at(-1).seq, instance: body.instance};
            }};
        },
    };
    vm.createContext(context);

    return {
        tabs, attached, detached, enabled, devtools, storage, listeners, context, control, live,
        // Test môže pozdržať attach/detach/Network.enable a uvoľniť ich až uprostred súbehu.
        hold(api) { control.hold.add(api); },
        // Počká, kým volanie API naozaj visí – až potom má zmysel simulovať súbeh.
        async pending(api) {
            for (let i = 0; i < 200 && !control.held[api].length; i++) await new Promise(resolve => setTimeout(resolve, 5));
            assert.ok(control.held[api].length, `volanie ${api} malo zostať visieť`);
        },
        release(api, count = control.held[api].length) {
            control.hold.delete(api);
            for (const resolve of control.held[api].splice(0, count)) resolve();
        },
        run: () => vm.runInContext(script, context, {filename: "background.js"}),
        open(id, url, title = `Karta ${id}`) { tabs.set(id, {id, url, title}); },
        close(id) { tabs.delete(id); },
        async settle(rounds = 8) {
            for (let i = 0; i < rounds; i++) await new Promise(resolve => setTimeout(resolve, 5));
        },
        async message(payload) {
            let answer;
            const fn = listeners.message[0];
            const handled = fn(payload, {id: "test", url: POPUP}, value => { answer = value; });
            if (handled === true) await this.settle();
            return answer;
        },
        async created(tab) {
            tabs.set(tab.id, tab);
            for (const fn of listeners.created) fn({...tab});
            await this.settle();
        },
        async navigate(id, url) {
            const tab = tabs.get(id);
            if (tab) tab.url = url;
            for (const fn of listeners.updated) fn(id, {url});
            await this.settle();
        },
        async removed(id) {
            tabs.delete(id);
            for (const fn of listeners.removed) fn(id);
            await this.settle();
        },
        async event(source, method, params) {
            for (const fn of listeners.event) await fn(source, method, params);
            await this.settle();
        },
    };
}

async function boot(options = {}) {
    const env = harness(await readFile(SOURCE, "utf8"));
    Object.assign(env.storage, options.storage || {});
    for (const id of options.devtools || []) env.devtools.add(id);
    for (const tab of options.tabs || []) env.open(tab.id, tab.url, tab.title);
    env.run();
    await env.settle();
    return env;
}

test("bez auto režimu sa nová karta nepripája", async () => {
    const env = await boot();
    await env.created({id: 1, url: PAGE});
    assert.deepEqual(env.attached, []);
    assert.equal((await env.message({type: "list"})).auto, false);
});

test("auto režim pripojí novú kartu a Network.enable", async () => {
    const env = await boot();
    assert.equal((await env.message({type: "auto", value: true})).auto, true);
    await env.created({id: 2, url: PAGE});
    assert.deepEqual(env.attached, [2]);
    assert.deepEqual(env.enabled, [2]);
    assert.equal(env.storage.auto, true, "voľba musí prežiť reštart profilu");
    const list = await env.message({type: "list"});
    assert.equal(list.tabs.find(tab => tab.id === 2).auto, true, "karta je označená ako auto");
});

test("auto režim pripojí karty otvorené pred zapnutím (sweep)", async () => {
    const env = await boot({tabs: [{id: 3, url: PAGE}]});
    await env.message({type: "auto", value: true});
    await env.settle();
    assert.deepEqual(env.attached, [3]);
});

test("auto režim rešpektuje allowedPage()", async () => {
    const env = await boot();
    await env.message({type: "auto", value: true});
    await env.created({id: 4, url: UNKNOWN});
    await env.navigate(5, UNKNOWN);
    assert.deepEqual(env.attached, []);
});

test("po 403 sa auto režim znova nepripojí a blokácia sa uloží", async () => {
    const env = await boot({storage: {auto: true}});
    await env.created({id: 6, url: PAGE});
    assert.deepEqual(env.attached, [6]);
    await env.event({tabId: 6}, "Network.requestWillBeSent", {
        requestId: "r1", type: "XHR", wallTime: Date.now() / 1000,
        request: {url: "https://www.bet365.com/contentapi/F|CD=1"},
    });
    await env.event({tabId: 6}, "Network.responseReceived", {requestId: "r1", response: {status: 403}});
    assert.deepEqual(env.detached, [6]);
    assert.equal(env.storage.autoBlock.at !== undefined, true, "blokácia patrí do storage");
    await env.created({id: 7, url: PAGE});
    await env.navigate(6, PAGE);
    assert.deepEqual(env.attached, [6], "blokovaná karta ani nová karta sa nepripájajú");
});

test("vypnutie a zapnutie auto režimu blokáciu zruší", async () => {
    const env = await boot({storage: {auto: true, autoBlock: {at: 1, tab: 6}}});
    assert.equal((await env.message({type: "list"})).blocked, true);
    await env.created({id: 8, url: PAGE});
    assert.equal(env.attached.length, 0, "uložená blokácia platí aj po reštarte workera");
    await env.message({type: "auto", value: false});
    await env.message({type: "auto", value: true});
    await env.settle();
    assert.deepEqual(env.attached, [8]);
    assert.deepEqual(Object.keys(env.storage.autoBlock), [], "blokácia sa vymaže");
});

test("vypnutie auto režimu odpojí len auto karty", async () => {
    const env = await boot({storage: {auto: true}});
    await env.created({id: 9, url: PAGE});
    await env.created({id: 10, url: PAGE});
    assert.deepEqual(env.attached, [9, 10]);
    await env.message({type: "auto", value: false});
    assert.equal(env.storage.auto, false);
    assert.deepEqual(env.detached, [9, 10], "obe auto karty sa odpoja");
});

test("ručné vypnutie auto karty sa samo nevráti", async () => {
    const env = await boot({storage: {auto: true}});
    await env.created({id: 12, url: PAGE});
    assert.deepEqual(env.attached, [12]);
    await env.message({type: "toggle", tabId: 12});
    await env.navigate(12, "https://www.bet365.com/#/AC/B1/");
    assert.deepEqual(env.attached, [12], "rovnakú kartu auto režim znova nepripojí");
    await env.removed(12);
    await env.created({id: 13, url: PAGE});
    assert.deepEqual(env.attached, [12, 13], "nová karta (recyklácia) sa pripojí");
    await env.message({type: "toggle", tabId: 13});
    await env.message({type: "toggle", tabId: 13});
    assert.deepEqual(env.attached, [12, 13, 13], "ručné zapnutie je vždy možné");
});

test("ručné vypnutie prežije reštart service workera", async () => {
    const env = await boot({storage: {auto: true}});
    await env.created({id: 14, url: PAGE});
    await env.message({type: "toggle", tabId: 14});
    assert.deepEqual(JSON.parse(JSON.stringify(env.storage.off)), [14], "vypnutá karta patrí do storage");

    const again = await boot({storage: JSON.parse(JSON.stringify(env.storage)), tabs: [{id: 14, url: PAGE}]});
    await again.settle();
    assert.deepEqual(again.attached, [], "po reštarte sa karta sama nezapne");
    await again.removed(14);
    await again.created({id: 15, url: PAGE});
    assert.deepEqual(again.attached, [15], "nová karta sa zapne");
    assert.deepEqual(JSON.parse(JSON.stringify(again.storage.off)), [], "zatvorenie karty záznam vymaže");
});

test("zlyhaný Network.enable nie je blokácia od Bet365", async () => {
    const env = await boot({storage: {auto: true}});
    env.context.chrome.debugger.sendCommand = async ({tabId}, method) => {
        if (method === "Network.enable") throw new Error("Cannot attach");
        return {body: "", base64Encoded: false};
    };
    await env.created({id: 16, url: PAGE});
    assert.deepEqual(Object.keys(env.storage.autoBlock || {}), [], "blokácia sa nesmie uložiť");
    await env.created({id: 17, url: PAGE});
    assert.equal(env.attached.includes(17), true, "auto režim skúša ďalšie karty ďalej");
});

test("blokácia počas odpojenia nedovolí súbežnému pripájaniu ostať visieť", async () => {
    const env = await boot({storage: {auto: true}});
    await env.created({id: 30, url: PAGE});
    assert.deepEqual(env.attached, [30]);
    await env.event({tabId: 30}, "Network.requestWillBeSent", {
        requestId: "r1", type: "XHR", wallTime: Date.now() / 1000,
        request: {url: "https://www.bet365.com/contentapi/F|CD=1"},
    });
    env.hold("detach");                       // odpojenie visí; práve vtedy prichádzajú udalosti karty
    const denied = env.event({tabId: 30}, "Network.responseReceived", {requestId: "r1", response: {status: 403}});
    await env.pending("detach");
    await env.navigate(30, PAGE);
    await env.created({id: 31, url: PAGE});
    env.release("detach");
    await denied;
    await env.settle();
    assert.equal(env.storage.autoBlock?.at !== undefined, true, "blokácia platí skôr, než sa čokoľvek čaká");
    assert.deepEqual([...env.live], [], "žiadny debugger nesmie ostať pripojený po blokácii");
});

test("blokácia počas chrome.debugger.attach odpojí rozbehnuté pripájanie", async () => {
    const env = await boot({storage: {auto: true}});
    await env.created({id: 33, url: PAGE});
    assert.deepEqual(env.attached, [33]);
    env.hold("attach");                       // `attach` visí, kým sa blokácia nestihne zapísať
    const creating = env.created({id: 32, url: PAGE});
    await env.settle();
    await env.event({tabId: 33}, "Network.requestWillBeSent", {
        requestId: "r2", type: "XHR", wallTime: Date.now() / 1000,
        request: {url: "https://www.bet365.com/contentapi/F|CD=1"},
    });
    await env.event({tabId: 33}, "Network.responseReceived", {requestId: "r2", response: {status: 429}});
    env.release("attach");
    await creating;
    await env.settle();
    assert.equal(env.storage.autoBlock?.at !== undefined, true, "blokácia je zapísaná");
    assert.deepEqual([...env.live], [], "dobiehajúce pripájanie sa samo odpojí");
    assert.deepEqual(env.detached, [33, 32], "visiace pripájanie sa hneď odpojí");
    assert.equal(env.enabled.includes(32), false, "zablokovaná karta už nespustí zber (Network.enable)");
});

test("ručné vypnutie počas odpojenia nedovolí auto režimu kartu znova pripojiť", async () => {
    const env = await boot({storage: {auto: true}});
    await env.created({id: 34, url: PAGE});
    assert.deepEqual(env.attached, [34]);
    env.hold("detach");
    const toggled = env.message({type: "toggle", tabId: 34});
    await env.pending("detach");               // vypínanie práve čaká na odpojenie debuggera
    await env.navigate(34, PAGE);
    env.release("detach");
    await toggled;
    await env.settle();
    assert.deepEqual(JSON.parse(JSON.stringify(env.storage.off)), [34], "vypnutie platí skôr, než sa čaká");
    assert.deepEqual([...env.live], [], "auto režim kartu počas odpojenia znova nepripojí");
    assert.deepEqual(env.attached, [34], "počas odpojenia sa nepripája druhýkrát");
});

test("externé odpojenie debuggera nespôsobí slučku pripájania", async () => {
    const env = await boot({storage: {auto: true}});
    await env.created({id: 11, url: PAGE});
    assert.deepEqual(env.attached, [11]);
    for (const fn of env.listeners.detach) fn({tabId: 11});
    await env.settle();
    await env.navigate(11, PAGE);
    assert.deepEqual(env.attached, [11], "rovnaká adresa sa znova neskúša");
    await env.navigate(11, "https://www.bet365.com/#/AC/B18/");
    assert.deepEqual(env.attached, [11, 11], "po zmene adresy sa pripojí znova");
});
