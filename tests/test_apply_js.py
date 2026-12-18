"""適用の JS を実際に動かし, 触らないタブの扱いを確かめる.

適用の JS は Node で, Vivaldi の API の代わりの作り物の上で動かす. 入力しかけを調べる JS は headless の
ブラウザでフォームのあるページに対して動かす. Node・Edge / Chrome が無い環境では飛ばす.
"""
import contextlib
import functools
import http.server
import itertools
import json
import os
import shutil
import subprocess
import threading
import time
import urllib.request

import pytest
from test_viewer_e2e import BROWSER, SANDBOX
from tab_lineage import vivaldi

NODE = shutil.which('node')

FAKE = r'''
const log = {moved: [], to: [], removed: [], discarded: [], created: []};
const tabs = new Map(TABS.map(t => [t.id, {...t}]));
globalThis.self = globalThis;
globalThis.vivaldi = {
  prefs: {get: async () => ({value: [{id: 1, name: 'A'}]})},
  tabsPrivate: {move: async () => ({group: 'g'}), setGroupProperties: async () => {}},
};
globalThis.chrome = {
  windows: {getLastFocused: async () => ({id: FOCUSED})},
  tabs: {
    query: async () => [...tabs.values()].map(t => ({...t})),
    get: async id => ({...tabs.get(id)}),
    update: async (id, p) => { Object.assign(tabs.get(id), p); },
    move: async (id, p) => { log.moved.push(id); log.to.push(p.windowId); tabs.get(id).windowId = p.windowId; },
    remove: async id => { log.removed.push(id); tabs.delete(id); },
    discard: async id => { log.discarded.push(id); },
    create: async p => { log.created.push(p.url); const t = {id: 100 + log.created.length, ...p}; tabs.set(t.id, t); return t; },
  },
};
'''

# Vivaldi 8.3 から: tabs.update / tabs.create の vivExtData の中の workspaceId は無視され, tabs.update は最上位の
# workspaceId を知らない. 所属は tabs.create の最上位の workspaceId か, tabsPrivate.move の workspaceId で付く
# move の所属は少し遅れて vivExtData に出る
FAKE_83 = FAKE.replace(
    "tabsPrivate: {move: async () => ({group: 'g'}),",
    "tabsPrivate: {move: async p => { if ((p.tweaks || []).includes('target-is-tab'))"
    " throw new Error(\"Error at parameter 'moveProperties': Error at property 'tweaks': Error at index 0: Value must be one of on.\");"
    " if (p.workspaceId !== undefined) setTimeout(() => p.tabIds.forEach(id => setWs(id, p.workspaceId)), 150);"
    " return {group: 'g', success: true}; },",
).replace(
    "update: async (id, p) => { Object.assign(tabs.get(id), p); },",
    "update: async (id, p) => { if ('workspaceId' in p) throw new Error(\"Unexpected property: 'workspaceId'.\");"
    " const {vivExtData, ...rest} = p; Object.assign(tabs.get(id), rest);"
    " if (vivExtData !== undefined) { const ws = wsOf(tabs.get(id)); tabs.get(id).vivExtData = JSON.stringify({...JSON.parse(vivExtData), workspaceId: ws}); } },",
).replace(
    "create: async p => { log.created.push(p.url); const t = {id: 100 + log.created.length, ...p}; tabs.set(t.id, t); return t; },",
    "create: async p => { log.created.push(p.url); const {workspaceId, vivExtData, ...rest} = p;"
    " const t = {id: 100 + log.created.length, ...rest, vivExtData: JSON.stringify(workspaceId === undefined ? {} : {workspaceId})};"
    " tabs.set(t.id, t); return {...t}; },",
) + r'''
function wsOf(t) { return JSON.parse(t.vivExtData || '{}').workspaceId; }
function setWs(id, ws) { const t = tabs.get(id); t.vivExtData = JSON.stringify({...JSON.parse(t.vivExtData || '{}'), workspaceId: ws}); }
log.final = () => Object.fromEntries([...tabs.values()].map(t => [t.id, wsOf(t) ?? null]));
'''

assert FAKE_83.count('setWs(') >= 2 and 'Unexpected property' in FAKE_83 and 'const {workspaceId, vivExtData, ...rest}' in FAKE_83

OLD = 1_000   # ずっと前に見たタブの lastAccessed (ミリ秒). 'now' は今見たタブ, None は見た時刻が無いタブ


def tab(i, url, **kw):
    return {'id': i, 'windowId': 1, 'index': i, 'pinned': False, 'active': False, 'audible': False, 'title': url,
            'url': url, 'vivExtData': json.dumps({'workspaceId': 9}), 'lastAccessed': OLD, **kw}


TABS = [tab(1, 'https://shown.example/', active=True),
        tab(2, 'https://form.example/'),
        tab(3, 'https://frozen.example/'),
        tab(4, 'https://recent.example/', lastAccessed='now'),
        tab(5, 'https://noaccess.example/', lastAccessed=None),
        tab(6, 'https://frozen-search.example/'),
        tab(7, 'https://plain.example/'),
        tab(8, 'https://search.example/'),
        tab(9, 'https://frozen-search.example/', discarded=True)]   # 休止中: 調べられないが入力は残っていない
ARR = {'workspaces': [{'name': 'A', 'items': [{'stack': None, 'tabs': [
           ['form', 'https://form.example/'], ['frozen', 'https://frozen.example/'], ['plain', 'https://plain.example/']]}]}],
       'close': [{'url': u} for u in ['https://form.example/', 'https://frozen-search.example/', 'https://search.example/']]}


def run(recent_ms: int = 0, tabs: list[dict] = TABS, arr: dict = ARR, focused: int = 1, stale_ms: int = 0,
        fake: str = FAKE, hold: list[int] = ()) -> dict:
    expr = vivaldi.expression(arr, settle_ms=0, close=True, quiet=True, keep=['https://form.example/'],
                              unsure=['https://frozen.example/', 'https://frozen-search.example/'], recent_ms=recent_ms,
                              stale_ms=stale_ms, hold=hold)
    src = (f'const TABS = {json.dumps(tabs)};\nconst FOCUSED = {focused};\n'
           'TABS.forEach(t => { if (t.lastAccessed === "now") t.lastAccessed = Date.now() - 1000;'
           ' else if (t.lastAccessed === null) delete t.lastAccessed; });\n'
           f'{fake}\n{expr}.then(r => {{ if (log.final) log.final = log.final(); console.log(JSON.stringify({{r, log}})); }});')
    out = subprocess.run([NODE, '-'], input=src, capture_output=True, text=True, encoding='utf-8', timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.skipif(NODE is None, reason='node が見つからない')
def test_apply_never_touches_a_tab_with_unsaved_input_and_only_moves_unprobed_ones():
    got = run(recent_ms=0)
    log, r = got['log'], got['r']
    assert 2 not in log['moved'] + log['removed'] + log['discarded']   # 入力しかけ: 案にも閉じる案にもあるが触らない
    assert 3 in log['moved'] and 3 not in log['discarded']   # 調べられなかった: 移すが休止させない
    assert 6 not in log['removed'] and 8 in log['removed']   # 調べられなかったものは閉じる案でも閉じない
    assert 9 in log['removed']   # 同じ URL でも休止中のタブは閉じる
    assert 7 in log['moved'] and 7 in log['discarded']   # ふつうのタブは移して休止させる
    assert 'https://form.example/' not in log['created']   # 残したタブを開き直さない
    assert r['guarded'] == 1 and r['kept'] == 1
    assert r['doubted'] == 2   # 休止中のタブは数えない


@pytest.mark.skipif(NODE is None, reason='node が見つからない')
def test_apply_while_active_spares_recent_tabs_and_tabs_without_an_access_time():
    plain = run(recent_ms=0)['r']
    busy = run(recent_ms=30 * 60_000)['r']
    assert busy['guarded'] == 3 and plain['guarded'] == 1   # 入力しかけ + 今見た + 見た時刻が無い
    left = {u for _, u in busy['left']}
    assert {'https://recent.example/', 'https://noaccess.example/'} <= left
    assert busy['adopted'] == plain['adopted'] == 2   # ずっと前に見たタブは操作中でも移す


@pytest.mark.skipif(NODE is None, reason='node が見つからない')
def test_apply_leaves_held_tabs_alone_but_places_other_tabs_with_the_same_url():
    tabs = TABS + [tab(10, 'https://plain.example/', vivExtData=json.dumps({'workspaceId': 7}))]
    arr = dict(ARR, close=ARR['close'] + [{'url': 'https://plain.example/'}])
    got = run(tabs=tabs, arr=arr, hold=[10])
    log, r = got['log'], got['r']
    assert 10 not in log['moved'] + log['removed'] + log['discarded']   # 手で置き直したタブは移さず閉じない
    assert 7 in log['moved']   # 同じ URL のほかのタブは案のとおり
    assert 'https://plain.example/' not in log['created']
    assert r['guarded'] == 1   # 触らなかった数 (入力しかけ) には数えない
    held = run(tabs=[t for t in tabs if t['id'] != 7], arr=ARR, hold=[10])
    assert held['r']['kept'] == 2 and 'https://plain.example/' not in held['log']['created']   # 開き直さない


MOVES = [tab(1, 'https://shown.example/', active=True), tab(2, 'https://elsewhere.example/'),
         tab(3, 'https://unrelated.example/')]
MOVE_ARR = {'workspaces': [{'name': 'A', 'items': [
    {'stack': None, 'tabs': [['moved', 'https://elsewhere.example/'], ['new', 'https://new.example/']]}]}]}


@pytest.mark.skipif(NODE is None, reason='node が見つからない')
def test_apply_puts_moved_and_new_tabs_into_the_workspace_on_vivaldi_8_3():
    got = run(tabs=MOVES, arr=MOVE_ARR, fake=FAKE_83)
    log, r = got['log'], got['r']
    assert r['failed'] == []
    assert r['adopted'] == 1 and r['made'] == 1
    final = log['final']
    assert final['2'] == 1   # 別のワークスペース (9) から引き取ったタブはワークスペース A (1) に入る
    assert final['101'] == 1   # 新しく作ったタブも A に入る
    assert final['3'] == 9   # 案に無いタブの所属は変えない


STACK_ARR = {'workspaces': [{'name': 'A', 'items': [
    {'stack': 'S', 'tabs': [['moved', 'https://elsewhere.example/'], ['new', 'https://new.example/']]}]}]}


@pytest.mark.skipif(NODE is None, reason='node が見つからない')
def test_apply_stacks_without_the_tweak_vivaldi_8_3_dropped():
    got = run(tabs=MOVES, arr=STACK_ARR, fake=FAKE_83)
    r, final = got['r'], got['log']['final']
    assert r['failed'] == [] and r['stacks'] == 1
    assert final['2'] == 1 and final['101'] == 1


# 別のウィンドウが表示しているワークスペースへ, ほかのウィンドウを指定して入れると Vivaldi 8.3 は断る
FAKE_83_SHOWN = FAKE_83.replace(
    "tabsPrivate: {move: async p => {",
    "tabsPrivate: {move: async p => { if (p.workspaceId !== undefined && [...tabs.values()].some(t => t.active"
    " && wsOf(t) === p.workspaceId && t.windowId !== p.windowId)) return {success: false, message: 'ambiguous windowId'};"
    " if (p.windowId !== undefined) p.tabIds.forEach(id => { tabs.get(id).windowId = p.windowId; });",
)
FAKE_83_SHOWN += "log.wins = () => Object.fromEntries([...tabs.values()].map(t => [t.id, t.windowId]));\n"
assert FAKE_83_SHOWN.count('ambiguous windowId') == 1

# ウィンドウ 1 (一番多い) は 9 を表示中. ウィンドウ 2 はワークスペース A (1) を表示中
SHOWN = [tab(1, 'https://shown.example/', active=True), tab(2, 'https://elsewhere.example/'),
         tab(3, 'https://unrelated.example/'),
         tab(4, 'https://in-a.example/', windowId=2, active=True, vivExtData=json.dumps({'workspaceId': 1})),
         tab(5, 'https://also-in-a.example/', windowId=2, vivExtData=json.dumps({'workspaceId': 1}))]


@pytest.mark.skipif(NODE is None, reason='node が見つからない')
@pytest.mark.parametrize('stack', [None, 'S'])
def test_apply_puts_tabs_into_the_window_showing_their_workspace(stack):
    arr = {'workspaces': [{'name': 'A', 'items': [{'stack': stack, 'tabs': [
        ['moved', 'https://elsewhere.example/'], ['new', 'https://new.example/'], ['there', 'https://also-in-a.example/']]}]}]}
    src = FAKE_83_SHOWN.replace('log.final = () =>', 'log.final = () => ({ws: _final(), win: log.wins()}); const _final = () =>')
    got = run(tabs=SHOWN, arr=arr, fake=src)
    r, final = got['r'], got['log']['final']
    assert r['failed'] == []
    assert r['already'] == 1   # A を表示しているウィンドウで A にあるタブは動かさない
    assert final['ws']['2'] == 1 and final['ws']['101'] == 1   # A の所属が付く
    assert final['win']['2'] == 2 and final['win']['101'] == 2   # A を表示しているウィンドウへ置く
    assert final['ws']['3'] == 9 and final['win']['3'] == 1


# ウィンドウ 1: 最後に使ったが 1 枚だけ. ウィンドウ 2: 一番多い. ウィンドウ 3〜5, 7: 選ばれているタブ 1 枚ずつ. ウィンドウ 6: 2 枚
STRAYS = [tab(1, 'https://here.example/', active=True),
          tab(2, 'https://main-a.example/', windowId=2, active=True), tab(3, 'https://main-b.example/', windowId=2),
          tab(4, 'https://main-c.example/', windowId=2),
          tab(5, 'https://old.example/', windowId=3, active=True),
          tab(6, 'https://playing.example/', windowId=4, active=True, audible=True),
          tab(7, 'https://lately.example/', windowId=5, active=True, lastAccessed='now'),
          tab(8, 'https://pair-a.example/', windowId=6, active=True), tab(9, 'https://pair-b.example/', windowId=6),
          tab(10, 'https://form.example/', windowId=7, active=True)]   # 入力しかけ
STRAY_ARR = {'workspaces': [{'name': 'A', 'items': [{'stack': None, 'tabs': [[t['url'], t['url']] for t in STRAYS]}]}]}


@pytest.mark.skipif(NODE is None, reason='node が見つからない')
def test_quiet_gathers_into_the_largest_window_and_takes_tabs_left_in_other_windows():
    got = run(tabs=STRAYS, arr=STRAY_ARR, stale_ms=60_000)
    log, r = got['log'], got['r']
    assert r['window'] == 2 and set(log['to']) == {2}   # 最後に使ったウィンドウ 1 ではなく, 一番多い 2 へ集める
    assert 5 in log['moved']   # ほかのウィンドウで前に見たきりのタブは, 選ばれていても移す
    assert 1 not in log['moved']   # 最後に使ったウィンドウで選ばれているタブは, 前に見たきりでも動かさない
    assert 6 not in log['moved'] and 7 not in log['moved']   # 音を出しているタブと最近見たタブも動かさない
    assert 2 not in log['moved']   # 集める先で選ばれているタブもそのまま
    assert 9 in log['moved'] and 8 not in log['moved']   # 2 枚のウィンドウは選ばれていないタブだけ移す
    assert 10 not in log['moved']   # 入力しかけのタブは前に見たきりでも動かさない
    assert r['kept'] == 6   # 1, 2, 6, 7, 8, 10 は案にあっても開き直さない


@pytest.mark.skipif(NODE is None, reason='node が見つからない')
def test_quiet_keeps_every_selected_tab_without_stale_ms():
    log = run(tabs=STRAYS, arr=STRAY_ARR)['log']
    assert not {1, 2, 5, 6, 7, 8, 10} & set(log['moved'])


FORMS = r'''<!doctype html><meta charset="utf-8"><body><pre id="out"></pre><script>
const DIRTY = %s;
const cases = {
  empty: '<input value="a"><textarea>b</textarea><select><option>x</option><option selected>y</option></select>',
  typed: '<input id="e" value="a">',
  textarea: '<textarea id="e">b</textarea>',
  checked: '<input id="e" type="checkbox">',
  selected: '<select id="e"><option>x</option><option>y</option></select>',
  untouched: '<select><option>x</option><option>y</option></select><select><option disabled>-</option><option>z</option></select>'
             + '<select multiple><option>x</option></select><select size="3"><option>x</option></select>'
             + '<select><optgroup disabled><option>-</option></optgroup><option>z</option></select>',
  unselected: '<select id="e"><option>x</option><option>y</option></select>',
  hidden: '<input id="e" type="hidden" value="a">',
  readonly: '<input id="e" value="a" readonly>',
  editable: '<div id="e" contenteditable>draft</div>',
  blurred: '<div contenteditable>draft</div>',
  blank: '<div contenteditable> </div><div contenteditable="false">text</div>',
  shadow: '<div id="h"></div>',
  frame: '<iframe id="f" srcdoc="<input id=e value=a>"></iframe>',
  unload: '',
  scripted: '<input id="e" value="a"><select id="s"><option>x</option><option>y</option></select><input id="c" type="checkbox">',
  settings: '<select id="s"><option>x</option><option>y</option></select><input id="c" type="checkbox"><input id="r" type="radio">',
  slider: '<input id="g" type="range" value="10">',
};
const change = {
  typed: d => { d.getElementById('e').value = 'a!'; d.getElementById('e').focus(); },
  textarea: d => { d.getElementById('e').value = 'b!'; d.getElementById('e').focus(); },
  checked: d => { d.getElementById('e').checked = true; d.getElementById('e').focus(); },
  selected: d => { d.getElementById('e').selectedIndex = 1; d.getElementById('e').focus(); },
  unselected: d => { d.getElementById('e').selectedIndex = -1; },
  hidden: d => { d.getElementById('e').value = 'z'; },
  readonly: d => { d.getElementById('e').value = 'z'; },
  editable: d => { d.getElementById('e').focus(); },
  shadow: d => { const r = d.getElementById('h').attachShadow({mode: 'open'}); r.innerHTML = '<input value="a">';
                 r.querySelector('input').value = 'z'; r.querySelector('input').focus(); },
  frame: d => { const e = d.getElementById('f').contentDocument.getElementById('e'); e.value = 'z'; e.focus(); },
  scripted: d => { d.getElementById('e').value = 'z'; d.getElementById('s').selectedIndex = 1; d.getElementById('c').checked = true; },
  settings: d => { d.getElementById('s').selectedIndex = 1; d.getElementById('c').checked = true; d.getElementById('r').checked = true; },
  slider: d => { d.getElementById('g').value = '80'; },
  unload: (d, w) => { w.onbeforeunload = () => 'x'; },
};
(async () => {
  const res = {};
  for (const [name, body] of Object.entries(cases)) {
    const f = document.createElement('iframe');
    f.srcdoc = body;
    const loaded = new Promise(r => f.onload = r);
    document.body.appendChild(f);
    await loaded;
    const inner = f.contentDocument.querySelector('iframe');
    if (inner && !inner.contentDocument.getElementById('e')) await new Promise(r => inner.onload = r);
    (change[name] || (() => {}))(f.contentDocument, f.contentWindow);
    res[name] = f.contentWindow.eval(DIRTY);
  }
  document.getElementById('out').textContent = JSON.stringify(res);
})();
</script>'''


@pytest.mark.skipif(BROWSER is None, reason='Edge / Chrome が見つからない')
def test_dirty_finds_unsaved_input_and_ignores_untouched_forms(tmp_path):
    page = tmp_path / 'forms.html'
    page.write_text(FORMS % json.dumps(vivaldi.DIRTY), encoding='utf-8')
    r = subprocess.run([BROWSER, *SANDBOX, '--headless=new', '--disable-gpu', '--no-first-run',
                        f'--user-data-dir={tmp_path / "profile"}', '--virtual-time-budget=5000',
                        '--dump-dom', page.as_uri()], capture_output=True, text=True, encoding='utf-8', timeout=60)
    dom = r.stdout
    got = json.loads(dom[dom.index('<pre id="out">') + len('<pre id="out">'):dom.index('</pre>')])
    assert got == {'empty': False, 'typed': True, 'textarea': True, 'checked': True, 'selected': True,
                   'hidden': False, 'readonly': False, 'editable': True, 'blurred': None, 'blank': False,
                   'shadow': True, 'frame': True, 'unload': False, 'untouched': False, 'unselected': False,
                   'scripted': None, 'settings': False, 'slider': None}


TOUCH = '''<!doctype html><meta charset="utf-8"><body><input id=e value=a><textarea id=t>b</textarea>
<select id=s><option>x</option><option>y</option></select>
<input id=c type=checkbox style="position:absolute;left:300px;top:300px;width:30px;height:30px"><input id=other>'''


@pytest.mark.skipif(BROWSER is None, reason='Edge / Chrome が見つからない')
def test_dirty_tells_what_a_person_typed_from_what_the_page_set(tmp_path):
    websocket = pytest.importorskip('websocket')
    page, profile = tmp_path / 'touch.html', tmp_path / 'profile'
    page.write_text(TOUCH, encoding='utf-8')
    proc = subprocess.Popen([BROWSER, *SANDBOX, '--headless=new', '--disable-gpu', '--no-first-run',
                             f'--user-data-dir={profile}', '--remote-debugging-port=0', page.as_uri()],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ws = None
    try:
        active = profile / 'DevToolsActivePort'
        port = wait_for(lambda: devtools_port(active))
        target = wait_for(lambda: next((p for p in vivaldi._pages(port) if p.get('url') == page.as_uri()), None))
        ws = websocket.create_connection(target['webSocketDebuggerUrl'], timeout=10, suppress_origin=True)
        n = iter(range(1, 1000))
        send = lambda method, **params: vivaldi._call(ws, next(n), method, params)
        js = lambda x: send('Runtime.evaluate', expression=x, returnByValue=True)['result'].get('value')
        wait_for(lambda: js('document.readyState') == 'complete' or None)
        reset = ("for (const e of document.querySelectorAll('input,textarea')) { e.value = e.defaultValue; e.checked = false; }"
                 " document.getElementById('s').selectedIndex = 0;")
        got = {}
        js("document.getElementById('s').selectedIndex = 1; document.getElementById('c').checked = true;")
        got['page set choice'] = js(vivaldi.DIRTY)   # ページが入れた設定は入力でない
        js("document.getElementById('e').value = 'z';")
        got['page set'] = js(vivaldi.DIRTY)
        js(reset)
        for el in ('e', 't'):   # 打ってから欄を離れる
            js(f"document.getElementById('{el}').focus()")
            send('Input.insertText', text='typed')
            js("document.getElementById('other').focus()")
            got[f'typed {el}'] = js(vivaldi.DIRTY)
            js(reset)
        js("document.getElementById('s').focus()")
        for kind in ('keyDown', 'keyUp'):
            send('Input.dispatchKeyEvent', type=kind, key='ArrowDown', code='ArrowDown', windowsVirtualKeyCode=40)
        js("document.getElementById('other').focus()")
        got['chose'] = js(vivaldi.DIRTY)
        js(reset)
        for kind in ('mousePressed', 'mouseReleased'):
            send('Input.dispatchMouseEvent', type=kind, x=315, y=315, button='left', clickCount=1)
        js("document.getElementById('other').focus()")
        got['clicked'] = js(vivaldi.DIRTY)
        js(reset + " window.onbeforeunload = () => 'x';")
        got['unload, used'] = js(vivaldi.DIRTY)   # 触ったページの離脱の確認は, 入力を見つけられなくても分からない扱い
        js(reset + " window.onbeforeunload = null; document.body.insertAdjacentHTML('beforeend',"
           " '<select id=s2><option>x</option><option>y</option></select>'); document.getElementById('s2').selectedIndex = 1;")
        got['used, page set choice'] = js(vivaldi.DIRTY)   # 操作したページでは, 裏で値を合わせた欄か見分けられない
        js('window.__old = true')    # 開き直した後の文書には無い印
        send('Page.reload')
        wait_for(lambda: js("window.__old === undefined && document.readyState === 'complete'") or None)
        js("document.getElementById('s').selectedIndex = 1; document.getElementById('c').checked = true;")
        got['reloaded choice'] = js(vivaldi.DIRTY)   # 開き直したページでは前に選んだ答えが印なしで戻る
    finally:
        if ws:
            ws.close()
        proc.kill()
        proc.wait(timeout=30)
    assert got == {'page set choice': False, 'page set': None, 'typed e': True, 'typed t': True, 'chose': True, 'clicked': True,
                   'unload, used': None,
                   'used, page set choice': None, 'reloaded choice': None}


# 同じホストの別のポートは別のオリジンだが同じサイトなので, iframe は同じプロセスで動き, ページの中から読めない
TOP = '<!doctype html><meta charset="utf-8"><body><iframe src="http://127.0.0.1:%d/%s"></iframe>'
INNER = {'typed.html': '<input id=e value=a><script>const e = document.getElementById("e"); e.value = "z"; e.focus();</script>',
         'clean.html': '<input id=e value=a>'}


def devtools_port(active):
    """Chrome が書き終えた DevToolsActivePort のポート. 書きかけ・書き込み中 (Windows では読めない) は None."""
    try:
        return int(active.read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def wait_for(check, tries=60):
    for _ in range(tries):
        if (got := check()) is not None:
            return got
        time.sleep(0.5)
    raise AssertionError('時間内に済まなかった')


@contextlib.contextmanager
def serve(root):
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(root))
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.skipif(BROWSER is None, reason='Edge / Chrome が見つからない')
def test_form_state_finds_input_in_a_frame_the_page_cannot_read(tmp_path):
    pytest.importorskip('websocket')
    top, inner, profile = tmp_path / 'top', tmp_path / 'inner', tmp_path / 'profile'
    top.mkdir()
    inner.mkdir()
    for name, body in INNER.items():
        (inner / name).write_text(body, encoding='utf-8')
    with serve(inner) as inner_port, serve(top) as top_port:
        for name in INNER:
            (top / name).write_text(TOP % (inner_port, name), encoding='utf-8')
        typed, clean = (f'http://127.0.0.1:{top_port}/{name}' for name in INNER)
        # headless は URL を 2 つ渡すと起動しないので, 2 枚目は DevTools から開く
        proc = subprocess.Popen([BROWSER, *SANDBOX, '--headless=new', '--disable-gpu', '--no-first-run',
                                 f'--user-data-dir={profile}', '--remote-debugging-port=0', typed],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            active = profile / 'DevToolsActivePort'
            port = wait_for(lambda: devtools_port(active))
            urllib.request.urlopen(urllib.request.Request(f'http://127.0.0.1:{port}/json/new?{clean}', method='PUT'),
                                   timeout=10).close()

            def settled():
                got = vivaldi.form_state(port)
                return got if got['dirty'] and not got['unknown'] else None
            assert wait_for(settled) == {'dirty': [typed], 'unknown': []}
            # iframe は別の接続先になっていない (ページの接続から調べるしかない)
            assert not [t for t in vivaldi._pages(port) if t.get('type') == 'iframe']
        finally:
            proc.kill()
            proc.wait(timeout=30)


def tiny_pdf() -> bytes:
    objs = ['<< /Type /Catalog /Pages 2 0 R >>', '<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
            '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] >>']
    out, offsets = b'%PDF-1.4\n', []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += f'{i} 0 obj\n{o}\nendobj\n'.encode()
    xref = len(out)
    out += f'xref\n0 {len(objs) + 1}\n0000000000 65535 f \n'.encode()
    out += b''.join(f'{o:010d} 00000 n \n'.encode() for o in offsets)
    return out + f'trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n'.encode()


@pytest.mark.skipif(BROWSER is None, reason='Edge / Chrome が見つからない')
def test_dirty_reads_the_pdf_viewer_state_instead_of_its_toolbar(tmp_path):
    websocket = pytest.importorskip('websocket')
    pdf, profile = tmp_path / 'a.pdf', tmp_path / 'profile'
    pdf.write_bytes(tiny_pdf())
    proc = subprocess.Popen([BROWSER, *SANDBOX, '--headless=new', '--disable-gpu', '--no-first-run',
                             f'--user-data-dir={profile}', '--remote-debugging-port=0', 'about:blank'],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        active = profile / 'DevToolsActivePort'
        port = wait_for(lambda: devtools_port(active))
        urllib.request.urlopen(urllib.request.Request(f'http://127.0.0.1:{port}/json/new?{pdf.as_uri()}',
                                                      method='PUT'), timeout=10).close()
        origin = 'chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai'   # vivaldi.DIRTY の PDF ビューアと同じ
        try:
            viewer = wait_for(lambda: next((t for t in vivaldi._pages(port) if t.get('url', '').startswith(origin)),
                                           None), tries=20)
        except AssertionError:
            pytest.skip('このブラウザの PDF ビューアは別の作り')
        ws = websocket.create_connection(viewer['webSocketDebuggerUrl'], timeout=10, suppress_origin=True)
        try:
            ids = itertools.count(1)

            def js(expr):
                return vivaldi._call(ws, next(ids), 'Runtime.evaluate',
                                     {'expression': expr, 'returnByValue': True})['result'].get('value')
            if 'edge' in os.path.basename(BROWSER).lower():   # Edge のビューアは書き込みの状態を別に持つので, 調べられない
                assert js(vivaldi.DIRTY) is None
                return
            # Chrome / Vivaldi では状態が読めること (名前が変わったら, ここで落ちる)
            wait_for(lambda: True if js("typeof document.querySelector('pdf-viewer')?.showBeforeUnloadDialog_")
                     == 'boolean' else None)
            assert js(vivaldi.DIRTY) is False   # ページ番号・倍率の欄があっても書き込みは無い
            assert vivaldi._probe(viewer['webSocketDebuggerUrl']) is False   # 子のフレームを含めて調べても同じ
            js("document.querySelector('pdf-viewer').formFieldFocus_ = 'text'")
            assert js(vivaldi.DIRTY) is None   # PDF の欄を選んでいる
            js("document.querySelector('pdf-viewer').showBeforeUnloadDialog_ = true")
            assert js(vivaldi.DIRTY) is True
        finally:
            ws.close()
    finally:
        proc.kill()
        proc.wait(timeout=30)
