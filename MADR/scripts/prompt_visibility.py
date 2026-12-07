"""Prompt-visibility protocol identity.

Only the control presentation exists: stored execution objects are passed to the
agent projections unchanged."""

PROTOCOL = 'minimal_prompt_visibility_v1'
ARMS = ('control',)


def validate_prompt_visibility_protocol(value=None, *, method=None):
    if value is None:
        value = {'protocol': PROTOCOL, 'arm': 'control'}
    if (not isinstance(value, dict) or set(value) != {'protocol', 'arm'}
            or value.get('protocol') != PROTOCOL or value.get('arm') not in ARMS):
        raise ValueError('Invalid prompt_visibility_protocol: require exact protocol and supported arm')
    return dict(value)


def validate_visibility_config(config, *, method):
    return validate_prompt_visibility_protocol(config.get('prompt_visibility_protocol'), method=method)


def visibility_metadata(protocol=None):
    return {'prompt_visibility_protocol': validate_prompt_visibility_protocol(protocol),
            'visibility_scope': 'model-facing presentation only; stored objects and model reasoning unchanged'}
