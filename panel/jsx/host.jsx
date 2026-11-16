// Claude Sound: the ExtendScript half of the bridge.
// panel/js/main.js turns every request from server.py into $.claudeSound.call(fn, args) and returns the JSON string.
// Times in and out are seconds from the sequence start. Keep this file thin: server.py does the thinking.
$.claudeSound = (function () {
    var TPS = 254016000000; // Premiere ticks per second
    var api = {};

    // ── helpers ──────────────────────────────────────────────────────────────
    function q(s) {
        return '"' + String(s).replace(/[\\"\x00-\x1f]/g, function (c) {
            var m = { '"': '\\"', '\\': '\\\\', '\n': '\\n', '\r': '\\r', '\t': '\\t' };
            return m[c] || '\\u' + ('000' + c.charCodeAt(0).toString(16)).slice(-4);
        }) + '"';
    }
    function enc(v, d) {
        d = d || 0;
        if (v === null || v === undefined) return 'null';
        var t = typeof v, a = [], k;
        if (t === 'number') return isFinite(v) ? String(v) : 'null';
        if (t === 'boolean') return String(v);
        if (t === 'string' || d > 8) return q(v);
        if (v instanceof Array) { for (k = 0; k < v.length; k++) a.push(enc(v[k], d + 1)); return '[' + a.join(',') + ']'; }
        if (v.constructor !== Object) return q(String(v)); // Premiere DOM objects
        for (k in v) if (v.hasOwnProperty(k) && typeof v[k] !== 'function') a.push(q(k) + ':' + enc(v[k], d + 1));
        return '{' + a.join(',') + '}';
    }
    function seq() {
        var s = app.project.activeSequence;
        if (!s) throw new Error('No active sequence - open the sequence in the Timeline first.');
        return s;
    }
    function fps(s) { return TPS / Number(s.timebase); }
    function r3(x) { return Math.round(x * 1000) / 1000; }
    function sec(t) { return t ? r3(t.seconds) : null; }
    function ticksToSec(x) { return typeof x === 'object' ? x.seconds : Number(x) / TPS; }
    function safe(f, dflt) { try { return f(); } catch (e) { return dflt; } }
    function frameTime(s, x) { // Time snapped to the sequence frame grid
        var tb = Number(s.timebase), t = new Time();
        t.ticks = String(Math.round(x * TPS / tb) * tb);
        return t;
    }
    function srcTime(x) { var t = new Time(); t.seconds = x; return t; }
    // Premiere's setters take ticks, seconds or a Time depending on the call and version: try each, keep what sticks.
    function setTime(set, get, t) {
        var forms = [t.ticks, t.seconds, t];
        for (var i = 0; i < forms.length; i++) {
            try { set(forms[i]); if (Math.abs(get().seconds - t.seconds) < 0.002) return true; } catch (e) {}
        }
        return false;
    }
    function tracksOf(s) {
        var out = [], i;
        for (i = 0; i < s.videoTracks.numTracks; i++) out.push({ name: 'V' + (i + 1), t: s.videoTracks[i] });
        for (i = 0; i < s.audioTracks.numTracks; i++) out.push({ name: 'A' + (i + 1), t: s.audioTracks[i] });
        return out;
    }
    function eachAudioClip(s, ids, f) {
        var want = {}, i, j;
        for (i = 0; i < ids.length; i++) want[ids[i]] = true;
        for (i = 0; i < s.audioTracks.numTracks; i++) {
            var cl = s.audioTracks[i].clips;
            for (j = cl.numItems - 1; j >= 0; j--) if (want[cl[j].nodeId]) f(cl[j]);
        }
    }

    // ── volume ───────────────────────────────────────────────────────────────
    function levelProp(c) {
        var cs = c.components;
        for (var i = 0; i < cs.numItems; i++) {
            if (cs[i].displayName !== 'Volume') continue;
            var ps = cs[i].properties;
            for (var k = 0; k < ps.numItems; k++) if (ps[k].displayName === 'Level') return ps[k];
        }
        throw new Error('clip "' + c.name + '" has no Volume > Level');
    }
    // Volume > Level stores linear gain where 1.0 = +15 dB (0 dB = 0.1778).
    function db2v(db) { return db <= -96 ? 0 : Math.pow(10, (Math.min(db, 15) - 15) / 20); }
    function v2db(v) { return v > 0 ? Math.round((20 * Math.log(v) / Math.LN10 + 15) * 10) / 10 : -96; }
    function currentDb(p) {
        if (!p.isTimeVarying()) return v2db(p.getValue());
        var ks = p.getKeys(), m = -96;
        for (var i = 0; i < ks.length; i++) m = Math.max(m, v2db(p.getValueAtKey(ks[i])));
        return m;
    }
    // a: {level_db | delta_db, fade_in, fade_out}. A delta on a keyframed clip shifts every key (keeps its fades).
    function applyVolume(c, a) {
        var p = levelProp(c), i;
        if (a.level_db == null && a.delta_db == null && !a.fade_in && !a.fade_out) return currentDb(p);
        if (a.delta_db != null && p.isTimeVarying() && !a.fade_in && !a.fade_out) {
            var ks = p.getKeys();
            for (i = 0; i < ks.length; i++) p.setValueAtKey(ks[i], db2v(v2db(p.getValueAtKey(ks[i])) + a.delta_db), true);
            return currentDb(p);
        }
        var L = a.level_db != null ? a.level_db : currentDb(p) + (a.delta_db || 0);
        if (p.isTimeVarying()) p.setTimeVarying(false);
        var fi = a.fade_in || 0, fo = a.fade_out || 0;
        if (!fi && !fo) { p.setValue(db2v(L), true); return v2db(p.getValue()); }
        p.setTimeVarying(true);
        var t0 = c.inPoint.seconds, t1 = c.outPoint.seconds, keys = []; // keyframe times run in source time
        if (fi) keys.push([t0, -96], [t0 + fi, L]); else keys.push([t0, L]);
        if (fo) keys.push([t1 - fo, L], [t1, -96]); else keys.push([t1, L]);
        for (i = 0; i < keys.length; i++) { p.addKey(keys[i][0]); p.setValueAtKey(keys[i][0], db2v(keys[i][1]), true); }
        return L;
    }

    // ── project items ────────────────────────────────────────────────────────
    function claudeBin(name) {
        var root = app.project.rootItem;
        function find() {
            for (var i = 0; i < root.children.numItems; i++) {
                var c = root.children[i];
                if (c.type === ProjectItemType.BIN && c.name === name) return c;
            }
            return null;
        }
        var b = find();
        if (!b) { root.createBin(name); b = find(); }
        if (!b) throw new Error('could not create the bin "' + name + '"');
        return b;
    }
    function samePath(a, b) { return a === b || safe(function () { return File(a).fsName === File(b).fsName; }, false); }
    // Only the exact file: two packs often ship the same file name ("Whoosh 01.wav") with different sounds.
    function findItem(bin, path) {
        for (var i = 0; i < bin.children.numItems; i++) {
            var it = bin.children[i];
            if (it.type === ProjectItemType.BIN) continue;
            if (samePath(safe(function () { return it.getMediaPath(); }, ''), path)) return it;
        }
        return null;
    }
    function importItem(bin, path, fileName) {
        var it = findItem(bin, path), before = {}, i, fresh = [];
        if (it) return it;
        if (!File(path).exists) throw new Error('file not found: ' + path);
        for (i = 0; i < bin.children.numItems; i++) before[bin.children[i].nodeId] = true;
        app.project.importFiles([path], true, bin, false);
        it = findItem(bin, path);
        if (it) return it;
        // Premiere can report the path in another form (Unicode, symlinks): take what this import added to the bin
        for (i = 0; i < bin.children.numItems; i++) {
            var c = bin.children[i];
            if (!before[c.nodeId] && c.type !== ProjectItemType.BIN) fresh.push(c);
        }
        if (fresh.length === 1) return fresh[0];
        for (i = 0; i < fresh.length; i++) if (fresh[i].name === fileName) return fresh[i];
        throw new Error('Premiere did not import ' + path);
    }

    function placeOne(s, bin, it) {
        var trk = s.audioTracks[it.track - 1], i, c;
        if (!trk) throw new Error('no track A' + it.track);
        if (safe(function () { return trk.isLocked(); }, false)) throw new Error('A' + it.track + ' is locked');
        var st = frameTime(s, it.start), en = st.seconds + it.dur;
        for (i = 0; i < trk.clips.numItems; i++) { // never overwrite anything: Claude only fills empty space
            c = trk.clips[i];
            if (c.start.seconds < en - 0.01 && c.end.seconds > st.seconds + 0.01)
                throw new Error('A' + it.track + ' already has "' + c.name + '" at ' + r3(c.start.seconds) + 's');
        }
        var item = importItem(bin, it.path, it.file_name);
        if (it.label != null) safe(function () { item.setColorLabel(it.label); });
        var trimmed = it.src_in != null;
        if (trimmed) {
            setTime(function (v) { item.setInPoint(v, 4); }, function () { return item.getInPoint(); }, srcTime(it.src_in));
            setTime(function (v) { item.setOutPoint(v, 4); }, function () { return item.getOutPoint(); }, srcTime(it.src_out));
        }
        try { trk.overwriteClip(item, st.seconds); }
        finally { if (trimmed) { safe(function () { item.clearInPoint(); }); safe(function () { item.clearOutPoint(); }); } }
        var placed = null, half = 0.5 / fps(s);
        for (i = 0; i < trk.clips.numItems; i++) {
            c = trk.clips[i];
            if (Math.abs(c.start.seconds - st.seconds) < half && c.projectItem && c.projectItem.nodeId === item.nodeId) { placed = c; break; }
        }
        if (!placed) throw new Error('placed clip not found on A' + it.track + ' at ' + r3(st.seconds) + 's');
        if (it.name) safe(function () { placed.name = it.name; });
        var lvl = applyVolume(placed, it);
        return { ok: true, id: placed.nodeId, track: 'A' + it.track, start: sec(placed.start), end: sec(placed.end), level_db: lvl, name: placed.name };
    }

    function markersIn(s, from, to) {
        var out = [], ms = s.markers, m = ms.getFirstMarker();
        while (m) {
            var st = m.start.seconds;
            if (st >= from && st <= to)
                out.push({ guid: m.guid, name: m.name, comment: m.comments, start: r3(st), end: sec(m.end), color: safe(function () { return m.getColorByIndex(); }, null) });
            m = ms.getNextMarker(m);
        }
        return out;
    }

    // Does the Timeline show drop-frame timecode (HH:MM:SS;FF)? Asked of the QE timecode string, then the display format
    // (102 = 29.97 drop, 106 = 59.94 drop). null = unknown: server.py then reads ';' in typed timecode as drop-frame.
    function dropFrame(s) {
        var qeTc = safe(function () { app.enableQE(); return String(qe.project.getActiveSequence().CTI.timecode); }, '');
        if (/[:;]\d+$/.test(qeTc)) return qeTc.indexOf(';') >= 0;
        var f = safe(function () { return Number(s.getSettings().videoDisplayFormat); }, NaN);
        return isNaN(f) ? null : (f === 102 || f === 106);
    }

    // ── api ──────────────────────────────────────────────────────────────────
    api.status = function () {
        var p = app.project, o = { premiere: app.version, project: p.name, projectPath: p.path };
        var s = p.activeSequence;
        if (!s) return o;
        o.sequence = {
            name: s.name, id: s.sequenceID, fps: fps(s), duration: r3(ticksToSec(s.end)), zero: r3(ticksToSec(s.zeroPoint)),
            playhead: sec(s.getPlayerPosition()), width: s.frameSizeHorizontal, height: s.frameSizeVertical,
            audioTracks: s.audioTracks.numTracks, videoTracks: s.videoTracks.numTracks, drop: dropFrame(s)
        };
        o.tracks = [];
        var tr = tracksOf(s);
        for (var i = 0; i < tr.length; i++) {
            var t = tr[i].t;
            o.tracks.push({ track: tr[i].name, name: t.name, clips: t.clips.numItems,
                muted: safe(function () { return t.isMuted(); }, null), locked: safe(function () { return t.isLocked(); }, null) });
        }
        return o;
    };

    // a: {start, end, tracks: ['A1','V2'], levels: bool, markers: bool}
    api.timeline = function (a) {
        var s = seq(), from = a.start != null ? a.start : -1, to = a.end != null ? a.end : 1e9, want = null, i, j;
        var out = { clips: [], markers: [] }, tr = tracksOf(s);
        if (a.tracks && a.tracks.length) { want = {}; for (i = 0; i < a.tracks.length; i++) want[a.tracks[i]] = true; }
        for (i = 0; i < tr.length; i++) {
            if (want && !want[tr[i].name]) continue;
            var cl = tr[i].t.clips, audio = tr[i].name.charAt(0) === 'A';
            for (j = 0; j < cl.numItems; j++) {
                var c = cl[j];
                if (c.end.seconds <= from || c.start.seconds >= to) continue;
                var o = { id: c.nodeId, track: tr[i].name, name: c.name, start: sec(c.start), end: sec(c.end), 'in': sec(c.inPoint) };
                var pi = c.projectItem;
                if (pi) {
                    if (safe(function () { return pi.isSequence(); }, false)) o.nested = true;
                    else o.path = safe(function () { return pi.getMediaPath(); }, '');
                }
                if (safe(function () { return c.disabled; }, false)) o.disabled = true;
                if (a.levels && audio) o.level_db = safe(function () { return currentDb(levelProp(c)); }, null);
                out.clips.push(o);
            }
        }
        if (a.markers !== false) out.markers = markersIn(s, from, to);
        return out;
    };

    // a: {items: [{path, file_name, track, start, dur, src_in, src_out, level_db, fade_in, fade_out, label, name}], bin}
    api.place = function (a) {
        var s = seq(), bin = claudeBin(a.bin || 'Claude Sound'), out = [];
        for (var i = 0; i < a.items.length; i++) {
            try { out.push(placeOne(s, bin, a.items[i])); }
            catch (e) { out.push({ ok: false, error: String(e.message || e) }); }
        }
        return out;
    };

    // a: {ids, level_db | delta_db, fade_in, fade_out}
    api.setVolume = function (a) {
        var out = [];
        eachAudioClip(seq(), a.ids, function (c) { out.push({ id: c.nodeId, name: c.name, level_db: applyVolume(c, a) }); });
        return out;
    };

    // Audio tracks only: Claude never touches picture.
    api.removeClips = function (a) {
        var removed = [];
        eachAudioClip(seq(), a.ids, function (c) { var id = c.nodeId; c.remove(false, false); removed.push(id); });
        return { removed: removed };
    };

    // a: {items: [{time, end, name, comment, color}]}
    api.addMarkers = function (a) {
        var s = seq(), out = [];
        for (var i = 0; i < a.items.length; i++) {
            var it = a.items[i], m = s.markers.createMarker(it.time);
            m.name = it.name || '';
            m.comments = it.comment || '';
            if (it.end > it.time) m.end = it.end;
            if (it.color != null) safe(function () { m.setColorByIndex(it.color); });
            out.push(m.guid);
        }
        return out;
    };

    // a: {guids} or {prefix}
    api.deleteMarkers = function (a) {
        var s = seq(), ms = s.markers, want = {}, hit = [], i, m;
        for (i = 0; a.guids && i < a.guids.length; i++) want[a.guids[i]] = true;
        for (m = ms.getFirstMarker(); m; m = ms.getNextMarker(m))
            if (want[m.guid] || (a.prefix && m.name.indexOf(a.prefix) === 0)) hit.push(m);
        for (i = 0; i < hit.length; i++) ms.deleteMarker(hit[i]);
        return { deleted: hit.length };
    };

    // a: {time, path} — path without extension; Premiere writes path + '.png'. Moves the playhead there.
    api.frame = function (a) {
        var s = seq();
        s.setPlayerPosition(frameTime(s, a.time).ticks);
        app.enableQE();
        var qs = qe.project.getActiveSequence();
        qs.exportFramePNG(qs.CTI.timecode, a.path);
        return { timecode: qs.CTI.timecode };
    };

    // a: {start, end, path, preset} — synchronous export of start..end; the sequence in/out are restored after.
    api.render = function (a) {
        var s = seq(), oldIn = s.getInPointAsTime(), oldOut = s.getOutPointAsTime(), zero = srcTime(0), r;
        var setIn = function (v) { s.setInPoint(v); }, getIn = function () { return s.getInPointAsTime(); };
        var setOut = function (v) { s.setOutPoint(v); }, getOut = function () { return s.getOutPointAsTime(); };
        try { // the editor's own In/Out come back whatever fails in between
            setTime(setIn, getIn, zero);
            if (!setTime(setOut, getOut, frameTime(s, a.end)) || !setTime(setIn, getIn, frameTime(s, a.start)))
                throw new Error('could not set the sequence in/out points');
            r = s.exportAsMediaDirect(a.path, a.preset, app.encoder.ENCODE_IN_TO_OUT);
        } finally { setTime(setIn, getIn, zero); setTime(setOut, getOut, oldOut); setTime(setIn, getIn, oldIn); }
        return { result: String(r) };
    };

    // a: {ext: ['.wav', ...]} — every media item in the project with one of these extensions, with its bin path
    api.projectItems = function (a) {
        var out = [], ext = {}, i;
        for (i = 0; i < a.ext.length; i++) ext[a.ext[i]] = true;
        function walk(item, bin) {
            for (var j = 0; j < item.children.numItems && out.length < 5000; j++) {
                var c = item.children[j];
                if (c.type === ProjectItemType.BIN) { walk(c, bin ? bin + '/' + c.name : c.name); continue; }
                var mp = safe(function () { return c.getMediaPath(); }, ''), dot = mp.lastIndexOf('.');
                if (dot > 0 && ext[mp.slice(dot).toLowerCase()]) out.push({ name: c.name, path: mp, bin: bin });
            }
        }
        walk(app.project.rootItem, '');
        return out;
    };

    api.addAudioTracks = function (a) {
        var before = seq().audioTracks.numTracks;
        app.enableQE();
        qe.project.getActiveSequence().addTracks(0, 0, a.count, 1, before, 0, 0);
        return { before: before, after: seq().audioTracks.numTracks };
    };

    // Escape hatch: the helpers above are in scope.
    api.eval = function (a) { var r = eval(a.code); return r === undefined ? null : r; };

    return {
        call: function (fn, args) {
            try {
                if (!api.hasOwnProperty(fn)) throw new Error('unknown call ' + fn);
                return enc({ ok: true, result: api[fn](args || {}) });
            } catch (e) {
                return enc({ ok: false, error: String(e.message || e) + (e.line ? ' (line ' + e.line + ')' : '') });
            }
        }
    };
})();
