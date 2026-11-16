// Claude Sound panel. Three jobs:
// 1. a localhost bridge: server.py POSTs {fn, args, note} with the shared token, we run $.claudeSound.call(fn, args)
// 2. a log of what Claude is doing in this project, plus Undo for its last pass
// 3. an Ask box that runs `claude -p` with the claude-sound MCP tools, so Claude can be driven from inside Premiere
(function () {
    'use strict';
    var http = require('http'), fs = require('fs'), path = require('path'), os = require('os');
    var crypto = require('crypto'), cp = require('child_process');

    var cs = new CSInterface();
    var PORT = 47823;
    var HOME = path.join(os.homedir(), '.claude-sound');
    var PASSES = path.join(HOME, 'passes.jsonl');
    var EXT = cs.getSystemPath(SystemPath.EXTENSION);
    var BIN_DIRS = [path.join(os.homedir(), '.local/bin'), path.join(os.homedir(), '.claude/local'), '/opt/homebrew/bin', '/usr/local/bin',
        path.join(os.homedir(), '.npm-global/bin'), '/usr/bin', '/bin', '/usr/sbin', '/sbin'];
    var ENV_PATH = BIN_DIRS.concat((process.env.PATH || '').split(':')).join(':');
    var CLAUDE = BIN_DIRS.map(function (d) { return path.join(d, 'claude'); }).filter(function (f) { return fs.existsSync(f); })[0] || 'claude';
    var PANEL_PROMPT = 'You are running inside the Claude Sound panel in Premiere Pro. The editor reads your replies in a narrow panel: ' +
        'keep them short, no markdown tables, no /clear advice. Use the claude-sound tools for everything.';

    function el(id) { return document.getElementById(id); }
    function log(text, kind) {
        var box = el('log'), d = document.createElement('div');
        d.className = 'line ' + (kind || '');
        d.textContent = text;
        box.appendChild(d);
        while (box.children.length > 500) box.removeChild(box.firstChild);
        box.scrollTop = box.scrollHeight;
    }
    function setStatus(text, ok) { el('status').textContent = text; el('dot').className = ok ? 'dot on' : 'dot'; }

    function readToken() {
        fs.mkdirSync(HOME, { recursive: true });
        var f = path.join(HOME, 'token');
        if (!fs.existsSync(f)) fs.writeFileSync(f, crypto.randomBytes(24).toString('hex'), { mode: 384 }); // 0600
        return fs.readFileSync(f, 'utf8').trim();
    }
    var TOKEN = readToken();

    // JSON is valid ExtendScript source once non-ASCII is escaped (U+2028 and friends break ES3 string literals).
    function lit(v) {
        return JSON.stringify(v).replace(/[\u007f-￿]/g, function (c) { return '\\u' + ('000' + c.charCodeAt(0).toString(16)).slice(-4); });
    }
    function host(fn, args, cb) {
        cs.evalScript('$.claudeSound.call(' + lit(fn) + ',' + lit(args || {}) + ')', function (r) {
            var out;
            try { out = JSON.parse(r); } catch (e) { out = { ok: false, error: 'ExtendScript: ' + (r || 'no result') + ' (is a Premiere dialog open?)' }; }
            cb(out);
        });
    }
    function loadHost(cb) {
        cs.evalScript('$.evalFile(' + lit(path.join(EXT, 'jsx', 'host.jsx')) + '); typeof $.claudeSound', function (r) { cb(r === 'object'); });
    }

    // ── bridge ───────────────────────────────────────────────────────────────
    function reply(res, obj) { res.writeHead(200, { 'Content-Type': 'application/json' }); res.end(JSON.stringify(obj)); }
    var server = http.createServer(function (req, res) {
        var localHost = /^(127\.0\.0\.1|localhost):\d+$/.test(req.headers.host || ''); // blocks DNS-rebinding pages
        if (req.method !== 'POST' || req.url !== '/call' || !localHost || req.headers['x-claude-sound-token'] !== TOKEN) {
            res.writeHead(403); res.end(); return;
        }
        var body = '';
        req.on('data', function (d) { body += d; });
        req.on('end', function () {
            var msg;
            try { msg = JSON.parse(body); } catch (e) { return reply(res, { ok: false, error: 'bad request' }); }
            if (msg.note) log(msg.note, 'note');
            if (msg.fn === 'reload') {
                return loadHost(function (ok) { reply(res, ok ? { ok: true, result: 'host.jsx reloaded' } : { ok: false, error: 'host.jsx failed to load' }); });
            }
            host(msg.fn, msg.args, function (out) {
                if (!out.ok) log(msg.fn + ': ' + out.error, 'err');
                reply(res, out);
            });
        });
    });
    server.on('error', function (e) {
        setStatus(e.code === 'EADDRINUSE' ? 'Port ' + PORT + ' busy: is Claude Sound open twice?' : 'Bridge error: ' + e.message, false);
    });
    loadHost(function (ok) {
        if (!ok) { setStatus('host.jsx failed to load', false); return; }
        server.listen(PORT, '127.0.0.1', function () { setStatus('Ready · bridge on :' + PORT, true); });
    });

    // ── undo ─────────────────────────────────────────────────────────────────
    function readPasses() {
        if (!fs.existsSync(PASSES)) return [];
        return fs.readFileSync(PASSES, 'utf8').split('\n').map(function (l) { try { return JSON.parse(l); } catch (e) { return null; } }).filter(Boolean);
    }
    // Undo the last pass made in the sequence that is open now (same rules as remove_clips(pass_id="last") in server.py).
    el('undo').onclick = function () {
        host('status', {}, function (st) {
            var sid = st.ok && st.result.sequence && st.result.sequence.id;
            if (!sid) return log('Undo: click into the sequence in the Timeline first.', 'err');
            var all = readPasses(), undone = {}, p = null, i;
            all.forEach(function (e) { if (e.type === 'undo') undone[e.pass] = true; });
            for (i = all.length - 1; i >= 0; i--)
                if (all[i].type === 'pass' && !undone[all[i].pass] && all[i].sequence_id === sid) { p = all[i]; break; }
            if (!p) return log('Nothing to undo in this sequence.', 'dim');
            var clips = p.clips || [], removed = [];
            var finish = function (nm) {
                fs.appendFileSync(PASSES, JSON.stringify({ type: 'undo', pass: p.pass, ts: new Date().toISOString(), by: 'panel' }) + '\n');
                if (!removed.length && !nm && (clips.length || (p.markers || []).length))
                    return log('Pass ' + p.pass + ': nothing of it is left in this sequence (deleted or moved by hand).', 'note');
                log('Undid pass ' + p.pass + ': removed ' + removed.length + ' clips' + (nm ? ', ' + nm + ' markers' : ''), 'note');
            };
            var markers = function () {
                if (!(p.markers || []).length) return finish(0);
                host('deleteMarkers', { guids: p.markers }, function (m) { finish(m.ok ? m.result.deleted : 0); });
            };
            if (!clips.length) return markers();
            host('removeClips', { ids: clips.map(function (c) { return c.id; }) }, function (out) {
                if (!out.ok) return log('Undo failed: ' + out.error, 'err');
                removed = out.result.removed.slice();
                var left = clips.filter(function (c) { return removed.indexOf(c.id) < 0; });
                if (!left.length) return markers();
                // clip ids change when the project is reopened: find the rest by track + start + file
                var tracks = left.map(function (c) { return c.track; }).filter(function (t, k, a) { return a.indexOf(t) === k; });
                host('timeline', { tracks: tracks, markers: false }, function (tl) {
                    var more = [];
                    (tl.ok ? tl.result.clips : []).forEach(function (t) {
                        left.forEach(function (c) {
                            if (t.track === c.track && Math.abs(t.start - c.start) < 0.02 && t.path === c.path && more.indexOf(t.id) < 0) more.push(t.id);
                        });
                    });
                    if (!more.length) return markers();
                    host('removeClips', { ids: more }, function (o2) {
                        if (o2.ok) removed = removed.concat(o2.result.removed);
                        markers();
                    });
                });
            });
        });
    };

    // ── ask Claude ───────────────────────────────────────────────────────────
    var child = null, session = null;
    function brief(input) {
        var s = JSON.stringify(input || {});
        return s.length > 140 ? s.slice(0, 140) + '…' : s;
    }
    function onEvent(line) {
        var e;
        try { e = JSON.parse(line); } catch (x) { return; }
        if (e.session_id) session = e.session_id;
        if (e.type === 'assistant' && e.message) {
            (e.message.content || []).forEach(function (b) {
                if (b.type === 'text' && b.text.trim()) log(b.text.trim(), 'claude');
                if (b.type === 'tool_use') log('→ ' + b.name.replace('mcp__claude-sound__', '') + ' ' + brief(b.input), 'tool');
            });
        }
        if (e.type === 'result' && e.is_error) log(String(e.result || e.subtype || 'error'), 'err');
    }
    function setBusy(busy) { el('send').textContent = busy ? 'Stop' : 'Send'; }
    function ask() {
        if (child) { child.kill('SIGTERM'); return; }
        var text = el('prompt').value.trim();
        if (!text) return;
        el('prompt').value = '';
        log(text, 'you');
        var args = ['-p', text, '--output-format', 'stream-json', '--verbose',
            '--allowedTools', 'mcp__claude-sound', '--append-system-prompt', PANEL_PROMPT];
        if (session) args.push('--resume', session);
        var env = Object.assign({}, process.env, { PATH: ENV_PATH });
        try { child = cp.spawn(CLAUDE, args, { cwd: os.homedir(), env: env, stdio: ['ignore', 'pipe', 'pipe'] }); }
        catch (e) { child = null; return log('Could not start claude: ' + e.message, 'err'); }
        setBusy(true);
        var buf = '';
        child.stdout.on('data', function (d) {
            buf += d;
            var parts = buf.split('\n');
            buf = parts.pop();
            parts.forEach(onEvent);
        });
        child.stderr.on('data', function (d) { var s = String(d).trim(); if (s) log(s, 'err'); });
        child.on('error', function (e) { log('claude: ' + e.message, 'err'); });
        child.on('close', function (code, signal) {
            if (buf) onEvent(buf);
            child = null;
            setBusy(false);
            if (signal) log('Stopped.', 'dim');
            else if (code) log('claude exited with code ' + code, 'err');
        });
    }
    el('send').onclick = ask;
    el('prompt').addEventListener('keydown', function (e) {
        if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); ask(); }
    });
    el('newchat').onclick = function () {
        if (child) child.kill('SIGTERM');
        session = null;
        el('log').innerHTML = '';
        log('New chat.', 'dim');
    };
    window.addEventListener('unload', function () { if (child) child.kill('SIGTERM'); server.close(); });
})();
