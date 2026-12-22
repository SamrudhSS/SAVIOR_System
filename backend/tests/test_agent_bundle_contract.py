"""Static candidate-bundle contracts; never contacts Bolna."""
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2] / 'bolna-agent'

def test_candidate_bundle_is_self_contained_and_requires_transport_verification():
    bundle = json.loads((ROOT / 'bundle.json').read_text(encoding="utf-8"))
    assert bundle['status'] == 'candidate-not-deployed'
    assert bundle['identity']['source'] == 'provider_transport'
    for role in ['intake', 'dispatch']:
        for path in [bundle[role]['prompt'], bundle[role]['graph'], *bundle[role]['tools']]:
            assert (ROOT / path).is_file()
    assert bundle['intake']['lifecycle']['model_tool'] is False
    assert bundle['limits']['check_if_user_online'] is False

def test_every_tool_authenticates_and_identity_is_transport_owned():
    for path in (ROOT / 'custom-functions').glob('*.json'):
        tool = json.loads(path.read_text(encoding="utf-8"))
        assert tool['value']['headers']['Authorization'] == 'Bearer YOUR_BOLNA_WEBHOOK_SECRET'
        assert tool['value']['url'].startswith('{{BASE_URL}}/api/')
        assert 'execution_id' not in tool['parameters']['properties']
        params = tool['value']['param']
        if path.name == 'station-ack.json':
            assert params['dispatch_record_id'] == '%(dispatch_record_id)s'
            assert params['ack_token'] == '%(ack_token)s'
        else:
            assert params.get('execution_id', params.get('call_id')) == '%(execution_id)s'
    incident = json.loads((ROOT / 'custom-functions/post-emergency.json').read_text(encoding="utf-8"))
    assert not {'status','pipeline_status','created_at','latitude','longitude'} & incident['parameters']['properties'].keys()
    ack = json.loads((ROOT / 'custom-functions/station-ack.json').read_text(encoding="utf-8"))
    assert {'dispatch_record_id','ack_token','ack_status'} <= set(ack['parameters']['required'])

def test_dispatch_prompt_has_no_unprovided_incident_placeholders():
    prompt = (ROOT / 'prompts/station-ack-prompt.md').read_text(encoding="utf-8")
    expected = {'dispatch_record_id','ack_token','emergency_id','incident_type','location','station_name','station_type','description','severity','victims','caller_name','summary'}
    assert set(re.findall(r'\{([a-z_]+)\}', prompt)) <= expected
    assert 'call_scope' not in prompt

def test_graphs_do_not_confirm_before_persistence_and_have_failure_paths():
    for role in ['intake','dispatch']:
        graph = json.loads((ROOT / 'graphs' / f'{role}-v1.json').read_text(encoding="utf-8"))
        nodes = {node['id']: node for node in graph['nodes']}
        assert nodes['persist']['on_failure'] == 'review'
        assert nodes['review']['terminal'] is True
        assert nodes['close']['terminal'] is True
    assert json.loads((ROOT / 'graphs/intake-v1.json').read_text(encoding="utf-8"))['completion_source'] == 'provider_terminal_webhook'


def test_native_graph_candidates_reproduce_and_end_without_a_caller_turn():
    import importlib.util
    spec = importlib.util.spec_from_file_location('native_bundle', ROOT / 'build_native_bundle.py')
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    for role in ['intake', 'dispatch']:
        candidate = json.loads((ROOT / 'native' / f'{role}-v1.json').read_text(encoding='utf-8'))
        assert adapter.build(role) == candidate
        assert candidate['task_config']['hangup_after_LLMCall'] is False
        nodes = {node['id']: node for node in candidate['graph']['nodes']}
        assert nodes['close']['function_call'] == 'end_call'
        assert nodes['review']['function_call'] == 'end_call'
        for config in candidate['api_tools']['tools_params'].values():
            assert config['scope'] == 'node'
            assert set(config['nodes']) <= nodes.keys()
            assert 'execution_id' not in config['param']
            assert 'inbound_execution_id' not in config['param']
