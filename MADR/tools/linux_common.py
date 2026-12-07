"""Provider profiles, input identities and isolated network policies."""
from __future__ import annotations
import json, hashlib, sys
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import proxy_bypass_environment
sys.dont_write_bytecode=True
ROOT=Path(__file__).resolve().parents[1]
# API profiles call the provider endpoint with an API key. CLI profiles call a local,
# logged-in CLI through scripts/llm_cli.py under its strict isolation protocol.
API_PROFILES = {
    'ds_default': {'provider': 'deepseek', 'model': 'deepseek-flash', 'api_key_env': 'DEEPSEEK_API_KEY', 'base_url': 'https://api.deepseek.com', 'thinking': 'provider_default', 'extra_params': {'retry_max_tokens': 32768, 'temperature_policy': 'omit'}},
    'anthropic_default': {'provider': 'anthropic', 'model': 'claude-sonnet-5-5', 'api_key_env': 'ANTHROPIC_API_KEY', 'base_url': 'https://api.anthropic.com', 'thinking': 'provider_default', 'extra_params': {'retry_max_tokens': 32768, 'temperature_policy': 'omit'}},
    'anthropic_cached': {'provider': 'anthropic', 'model': 'claude-sonnet-5-5', 'api_key_env': 'ANTHROPIC_API_KEY', 'base_url': 'https://api.anthropic.com', 'thinking': 'provider_default', 'extra_params': {'prompt_cache_system': True, 'retry_max_tokens': 32768, 'temperature_policy': 'omit'}},
    'gemini_default': {'provider': 'gemini', 'model': 'gemini-3.8-flash', 'api_key_env': 'GEMINI_API_KEY', 'base_url': 'https://generativelanguage.googleapis.com', 'thinking': 'provider_default', 'extra_params': {'retry_max_tokens': 32768, 'temperature_policy': 'omit'}},
    # Effort is explicit because a CLI's own default can differ from the default of the provider's API.
    # cli_config neutral: empty configuration directory, token from CLAUDE_CODE_OAUTH_TOKEN
    # (`claude setup-token`). The _login profile uses the saved login instead; Claude Code then
    # adds the account e-mail to every request.
    'claude_cli': {'provider': 'claude_cli', 'model': 'claude-sonnet-5-5', 'api_key_env': '', 'base_url': '',
                          'thinking': 'provider_default',
                          'extra_params': {'retry_max_tokens': 32768, 'temperature_policy': 'omit',
                                           'cli_effort': 'high', 'cli_auth': 'subscription',
                                           'cli_config': 'neutral'}},
    'claude_cli_login': {'provider': 'claude_cli', 'model': 'claude-sonnet-5-5', 'api_key_env': '',
                                'base_url': '', 'thinking': 'provider_default',
                                'extra_params': {'retry_max_tokens': 32768, 'temperature_policy': 'omit',
                                                 'cli_effort': 'high', 'cli_auth': 'subscription',
                                                 'cli_config': 'user'}},
    'codex_cli': {'provider': 'codex_cli', 'model': 'gpt-5.5', 'api_key_env': '', 'base_url': '',
                      'thinking': 'provider_default',
                      'extra_params': {'retry_max_tokens': 32768, 'temperature_policy': 'omit',
                                       'cli_effort': 'medium', 'cli_verbosity': 'medium',
                                       'cli_auth': 'subscription'}},
}
CLI_PROVIDERS = ('claude_cli', 'codex_cli')
NETWORK_PROVIDERS = ('deepseek', 'anthropic', 'gemini', 'openai') + CLI_PROVIDERS


def transport_of(provider):
    return 'cli' if provider in CLI_PROVIDERS else 'api'
def required_credential(agent):
    """Name of the environment variable a run needs before it starts, or None.

    API transports need their key. The Claude CLI with the neutral configuration
    directory has no saved login and needs a token; the saved-login mode and the
    Codex CLI authenticate on their own.
    """
    if transport_of(agent['provider']) == 'api':
        return agent['api_key_env']
    options = agent.get('extra_params') or {}
    if agent['provider'] == 'claude_cli' and options.get('cli_config', 'user' if options.get('cli_home') else 'neutral') == 'neutral':
        return 'ANTHROPIC_API_KEY' if options.get('cli_auth') == 'api_key' else 'CLAUDE_CODE_OAUTH_TOKEN'
    return None
VARIANTS=("E_refined",)
PHYSICAL_KEYS=("soil_base","global_base","rout_template_dir","obs_file","vic_exe","rout_exe")
PYTHON_HASH_SEED="0"
RUN_ROUNDS=90
def expected_provider_profile(profile_id):
    import copy
    # A bare arm means its default template profile only; prepared rows always
    # carry an explicit profile ID so provider identity is never inferred.
    if profile_id in VARIANTS or profile_id == 'deepseek': profile_id='ds_default'
    if profile_id not in API_PROFILES: raise ValueError('Unknown API or CLI profile')
    profile=copy.deepcopy(API_PROFILES[profile_id])
    profile.update(timeout_sec=600.0,max_attempts=5,retry_delay_sec=2.0,max_tokens=16384,
                   temperature_policy='omit')
    return profile


def checked_model(model):
    """A model identifier given by hand in a launch file or on the command line."""
    import re
    if not isinstance(model, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/\\-]{0,127}', model):
        raise ValueError('model must be a model identifier such as claude-sonnet-5-5')
    return model


def apply_effort(profile, effort):
    """Set the reasoning effort of one run in a copy of a profile.

    A CLI profile carries it as cli_effort. A DeepSeek profile switches thinking on
    (or off, for "none") and sends reasoning_effort. The Anthropic and Gemini API
    profiles leave thinking to the provider default and accept no effort here.
    """
    provider = profile['provider']
    options = profile['extra_params']
    levels = {'claude_cli': ('low', 'medium', 'high', 'xhigh', 'max'),
              'codex_cli': ('minimal', 'low', 'medium', 'high', 'xhigh'),
              'deepseek': ('none', 'low', 'high', 'max')}.get(provider)
    if levels is None:
        raise ValueError('effort can be set for the CLI profiles and for DeepSeek, not for ' + provider)
    if effort not in levels:
        raise ValueError('effort for ' + provider + ' must be one of: ' + ', '.join(levels))
    if provider == 'deepseek':
        options['thinking'] = {'type': 'disabled' if effort == 'none' else 'enabled'}
        options['reasoning_effort'] = effort
    else:
        options['cli_effort'] = effort
    return profile


def configure_provider(config, profile_id, model=None, effort=None):
    """Apply a profile to the Leader and every Worker; `model` and `effort` replace the profile's.

    A profile fixes the transport and its request settings. The model id changes
    whenever a provider releases a model, and the reasoning effort is chosen per
    experiment, so both can be given per run without editing the profile table.
    """
    import copy
    if profile_id in VARIANTS or profile_id == 'deepseek': profile_id='ds_default'
    profile=expected_provider_profile(profile_id)
    if model is not None:
        profile['model']=checked_model(model)
    if effort is not None:
        apply_effort(profile, effort)
    config['api_profile_id']=profile_id
    for agent in [config['leader'],*config['workers']]:
        for field in ('provider','model','api_key_env','base_url','timeout_sec','retry_delay_sec','max_tokens','extra_params'):
            agent[field]=copy.deepcopy(profile[field])
        agent['max_retries']=profile['max_attempts']
        agent.pop('api_key',None)
    config['transport_protocol']=transport_of(profile['provider'])
    return config


def provider_network_policy(provider):
    if provider not in NETWORK_PROVIDERS:
        raise ValueError('Unknown provider for frozen network policy')
    direct = provider == 'deepseek'
    return {'mode':'direct' if direct else 'inherit', 'child_proxy_bypass':direct}


def proxy_environment_status(policy, environment):
    """Inspect proxy routing without exposing URLs, credentials, or host values."""
    if policy not in [provider_network_policy(provider) for provider in NETWORK_PROVIDERS]:
        raise ValueError('Missing or inconsistent frozen provider network policy')
    present = any(bool(value.strip()) for key, value in environment.items()
                  if key.lower() in ('http_proxy','https_proxy','all_proxy'))
    # Match urllib/httpx environment precedence, including lowercase empty
    # variables removing uppercase values. Do not mutate the process environment.
    proxies = {}
    for key, value in environment.items():
        if value and key.lower().endswith('_proxy'):
            proxies[key.lower()[:-6]] = value
    for key, value in environment.items():
        if key.endswith('_proxy'):
            if value: proxies[key[:-6]] = value
            else: proxies.pop(key[:-6], None)
    proxy = proxies.get('https') or proxies.get('all') or ''
    try:
        parsed = urlsplit(proxy)
        valid_proxy = (parsed.scheme in ('http','https') and bool(parsed.hostname)
                       and not any(char.isspace() for char in proxy))
        if parsed.port is not None: valid_proxy = valid_proxy and 1 <= parsed.port <= 65535
    except (ValueError, TypeError):
        valid_proxy = False
    no_proxy = proxies.get('no', '')
    bypass_all = '*' in [part.strip() for part in no_proxy.split(',')]
    endpoint_bypass = any(proxy_bypass_environment(host, {'no':no_proxy})
                          for host in ('api.anthropic.com','generativelanguage.googleapis.com','chatgpt.com','api.openai.com'))
    configured = valid_proxy and not endpoint_bypass and not bypass_all
    return {**policy, 'proxy_environment_present_at_launch':present,
            'https_proxy_configured':configured, 'global_proxy_bypass_present':bypass_all,
            'provider_endpoint_bypass_present':endpoint_bypass,
            'proxy_values_recorded':False, 'parent_environment_modified':False}


def sha256(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def read_json(path):
    def no_duplicates(pairs):
        out = {}
        for key, value in pairs:
            if key in out:
                raise ValueError('Duplicate JSON key: ' + key)
            out[key] = value
        return out
    return json.loads(Path(path).read_text(), object_pairs_hook=no_duplicates)


def write_new(path, value):
    path = Path(path)
    with path.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write('\n')


def overlaps(a, b):
    a, b = Path(a).resolve(), Path(b).resolve()
    return a == b or a.is_relative_to(b) or b.is_relative_to(a)

