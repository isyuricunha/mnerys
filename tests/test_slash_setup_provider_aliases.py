import re
import subprocess
from pathlib import Path


def test_opencode_setup_provider_aliases_resolve():
    source = Path("static/js/slashCommands.js").read_text()
    match = re.search(
        r"const SETUP_PROVIDER_URLS = \{[\s\S]*?\nfunction _normalizeSetupBaseUrl",
        source,
    )
    assert match, "setup provider helper block not found"
    helper_source = match.group(0).removesuffix("\nfunction _normalizeSetupBaseUrl")
    script = helper_source + r"""
function assert(condition, message) {
  if (!condition) throw new Error(message);
}
const zenFromCommand = _setupProviderFromInput('opencode zen');
assert(zenFromCommand && zenFromCommand.url === 'https://opencode.ai/zen/v1', 'opencode zen command alias failed');
const goFromCommand = _setupProviderFromInput('opencode-go');
assert(goFromCommand && goFromCommand.url === 'https://opencode.ai/zen/go/v1', 'opencode-go command alias failed');
const zenCredential = _extractSetupProviderCredential('opencode-zen sk-test');
assert(zenCredential && zenCredential.provider.name === 'OpenCode Zen', 'opencode-zen credential provider failed');
assert(zenCredential.credential === 'sk-test', 'opencode-zen credential extraction failed');
const goCredential = _extractSetupProviderCredential('opencode go sk-test');
assert(goCredential && goCredential.provider.name === 'OpenCode Go', 'opencode go credential provider failed');
assert(goCredential.credential === 'sk-test', 'opencode go credential extraction failed');
"""
    subprocess.run(["node", "-e", script], check=True)


def test_slash_setup_posts_an_explicit_private_endpoint():
    source = Path("static/js/slashCommands.js").read_text()
    match = re.search(
        r"async function connectDetectedSetupEndpoint\(detected\) \{[\s\S]*?\n\}\n",
        source,
    )
    assert match
    script = match.group(0) + r"""
const el = {appendChild() {}, remove() {}};
const document = {getElementById: () => el, createElement: () => ({...el})};
const spinnerModule = {create: () => ({createElement: () => el, start() {}, destroy() {}})};
const uiModule = {scrollHistory() {}};
const API_BASE = '';
let setupMode;
const replies = [];
const chats = [];
let outcome = {ok: false, json: async () => ({detail: 'fixture'})};
const typewriterReply = async text => replies.push(text);
const modelsModule = {refreshModels: async () => {}};
const sessionModule = {createDirectChat: async (...args) => chats.push(args)};
const _clearSetupGuideMessages = () => {};
const setupChatUrlForEndpoint = value => value.base_url + '/chat/completions';
const fetch = async (url, config) => {
  if (url !== '/api/model-endpoints' || config.method !== 'POST') process.exit(2);
  if (config.body.get('shared') !== 'false') process.exit(3);
  if (config.body.get('require_models') !== 'true') process.exit(4);
  return outcome;
};
(async () => {
  const endpoint = {base_url: 'https://fixture.invalid/v1'};
  await connectDetectedSetupEndpoint(endpoint);
  if (setupMode !== 'endpoint-provider-first') process.exit(5);
  outcome = {ok: true, json: async () => ({id: 'private', models: ['embedding'], setup_chat_model: null})};
  await connectDetectedSetupEndpoint(endpoint);
  if (chats.length !== 0 || !replies.some(text => text.includes('Select a chat-capable'))) process.exit(6);
  outcome = {ok: true, json: async () => ({
    id: 'private', base_url: 'http://normalized.invalid/v1', models: ['embedding', 'text'], setup_chat_model: 'text',
  })};
  await connectDetectedSetupEndpoint(endpoint);
  if (JSON.stringify(chats) !== JSON.stringify([['http://normalized.invalid/v1/chat/completions', 'text', 'private']])) process.exit(7);
})();
"""
    subprocess.run(["node", "-e", script], check=True)
