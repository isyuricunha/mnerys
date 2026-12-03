import json
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).parents[1]


def test_same_local_model_keeps_distinct_endpoint_keys():
    source = (ROOT / 'static/js/modelPicker.js').read_text()
    helper = re.search(r'function _pickerModelKey\(m\) \{.*?\n\}', source, re.S).group()
    result = subprocess.run(['node', '-e', helper + '''
      const a = _pickerModelKey({mid:'same-model',endpointId:'normal'});
      const b = _pickerModelKey({mid:'same-model',endpointId:'preview'});
      if (a === b) throw Error('routes collapsed');
      if (a !== _pickerModelKey({mid:'same-model',endpointId:'normal'})) throw Error('unstable key');
      console.log(JSON.stringify([a,b]));
    '''], check=True, capture_output=True, text=True)
    assert json.loads(result.stdout) == ['normal::same-model', 'preview::same-model']
    assert 'const seenKey = _pickerModelKey(' in source
    assert ': mid;' not in source


def test_selected_route_is_visible_and_last_pick_is_session_scoped():
    picker = (ROOT / 'static/js/modelPicker.js').read_text()
    chat = (ROOT / 'static/js/chat.js').read_text()
    assert 's?.endpoint_name || selectedEndpoint?.endpoint_name' in picker
    assert 'label.appendChild(document.createTextNode(displayName))' in picker
    send = chat.split('const selectedRouteForSend =', 1)[1].split('})();', 1)[0]
    assert '(lastPicked.session_id || null) === (sessionModule.getCurrentSessionId?.() || null)' in send


def test_existing_session_picker_commits_only_a_confirmed_route():
    source = (ROOT / 'static/js/modelPicker.js').read_text()
    pick = source.split('async function _pick(m) {', 1)[1].split(
        "  document.addEventListener('odysseus:auto-select-model'", 1
    )[0]
    subprocess.run(['node', '-e', 'async function _pick(m) {' + pick + '''
      let _defaultPendingSeq = 0;
      const events = [], banners = [], recents = [];
      const window = {innerWidth: 320};
      const document = {dispatchEvent: x => events.push(x.type)};
      class CustomEvent { constructor(type) { this.type = type; } }
      const session = {id:'chat', revision:4, model:'initial', endpoint_url:'old-url', endpoint_id:'old'};
      const _deps = {getCurrentSessionId: () => 'chat', getPendingChat: () => null,
        getSessions: () => [session]};
      const _pickerModelKey = m => m.mid;
      const _pushRecent = key => recents.push(key);
      const _close = () => {};
      const updateModelPicker = () => {};
      const API_BASE = '';
      const uiModule = {showError: x => banners.push(x), showToast: x => banners.push(x)};
      let response;
      const fetch = (_url, options) => {
        check(options.body.get('expected_revision') === '4', 'missing revision fence');
        return response;
      };
      function check(ok, label) { if (!ok) throw Error(label); }
      (async () => {
        const candidate = {mid:'selected', url:'supplied-url', endpointId:'requested', epName:'Registered'};
        let reply;
        response = new Promise(resolve => { reply = resolve; });
        const failed = _pick(candidate);
        check(session.model === 'initial', 'updated before the server response');
        check(!window.__odysseusLastPickedRoute, 'published an unconfirmed route');
        reply({ok:false});
        await failed;
        check(session.model === 'initial' && session.endpoint_id === 'old', 'failed response changed session');
        check(events.length === 0 && recents.length === 0, 'failed response recorded successful pick');
        check(!window.__odysseusModelSwitchPromise, 'blocked future sends after failure');
        response = Promise.resolve({ok:true, json: async () => ({
          model:'selected', endpoint_url:'canonical-url', endpoint_id:'requested', revision:5
        })});
        await _pick(candidate);
        check(session.model === 'selected' && session.endpoint_url === 'canonical-url',
              'ignored confirmed response');
        check(session.endpoint_id === 'requested' && session.endpoint_name === 'Registered', 'lost endpoint identity');
        check(session.revision === 5, 'did not accept confirmed revision');
        check(events.length === 1 && recents.length === 1, 'missing successful pick');
      })().catch(err => { console.error(err); process.exitCode = 1; });
    '''], check=True, capture_output=True, text=True)


def test_send_does_not_echo_cached_route_for_existing_session():
    chat = (ROOT / 'static/js/chat.js').read_text()
    route_append = re.search(
        r'if \(!openedSessionForSend && selectedRouteForSend\.source\) \{.*?\n      \}',
        chat, re.S,
    ).group()
    subprocess.run(['node', '-e', '''
      function selectedFields(openedSessionForSend) {
        const selectedRouteForSend = {
          model: 'cached', endpoint_url: 'cached-url', endpoint_id: 'cached-id', source: 'manual'
        };
        const fd = new FormData();
    ''' + route_append + '''
        return [...fd.keys()];
      }
      if (selectedFields('existing').length) throw Error('a stale tab can overwrite a saved route');
      if (selectedFields(null).join() !== 'selected_model,selected_endpoint_url,selected_endpoint_id') {
        throw Error('deferred creation lost its explicit route');
      }
    '''], check=True, capture_output=True, text=True)
