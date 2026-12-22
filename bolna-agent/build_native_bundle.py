"""Build local Bolna-native candidates; never calls a provider or reads secrets.

Schema and end_call are documented; tool-result routing and identity binding are
separate activation gates. Output intentionally retains deployment placeholders.
"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SOURCES = [
    'https://www.bolna.ai/docs/graph-agent/tools-and-rag',
    'https://www.bolna.ai/docs/graph-agent/edges-and-routing',
    'https://www.bolna.ai/docs/tool-calling/custom-function-variables',
]
ACTIONS = {
    'collect_minimal_facts': 'Ask what emergency is happening. Extract usable facts only; names and address may be unknown. Immediately continue to save the provisional report.',
    'ask_location': 'Confirm which services are needed and ask for the exact incident location and nearest landmark. Save a usable location immediately before asking the remaining questions. Never claim GPS was received or SMS sent without a confirmed backend result.',
    'complete_intake_checklist': 'Ask each unanswered field one at a time: incident description, services, exact location, landmark, count of people affected, victim names, immediate danger, urgency, caller name and callback number. Accept explicit unknown, declined, or not applicable. Derive the summary. Never invent answers or say filler. Finish the checklist before saving the final update.',
    'require_transport_attempt_capability_and_incident_facts': 'Check dispatch_record_id, ack_token, emergency_id, incident_type and location from this call only. Missing or unresolved values mean review; never ask the station to invent them.',
    'read_incident_then_capture_one_verbal_response': 'Immediately read emergency {emergency_id}, type {incident_type}, at {location}, to {station_name}. Read other non-empty details briefly, then capture one clear acknowledged/rejected/needs_clarification response. Do not ask twice after a clear answer.',
}
CLOSINGS = {
    'say_recorded_only_then_end': 'Your report was recorded. Station response is not yet confirmed. You may end the call when safe. Goodbye.',
    'confirm_recorded_response_then_end': 'Your response was recorded. Thank you. Goodbye.',
    'truthful_failure_and_human_review': 'Recording could not be confirmed. Dispatch-center review is required. Goodbye.',
    'request_dispatch_center_review_without_claiming_update': 'The response could not be verified. Dispatch-center review is required. Goodbye.',
}

def build(role: str) -> dict:
    bundle = json.loads((ROOT / 'bundle.json').read_text(encoding='utf-8'))
    spec = bundle[role]
    contract = json.loads((ROOT / spec['graph']).read_text(encoding='utf-8'))
    nodes = []
    tools, params = [], {}
    for path in spec['tools']:
        tool = json.loads((ROOT / path).read_text(encoding='utf-8'))
        tools.append({key: value for key, value in tool.items() if key != 'value'})
        config = tool['value'].copy()
        # Official docs expose telephony SID; do not pretend it is execution UUID.
        config['param'] = {key: value for key, value in config['param'].items() if key not in {'execution_id','inbound_execution_id'}}
        for key in list(config['param']):
            if config['param'][key] == '%(execution_id)s': config['param'][key] = '%(call_sid)s'
        if role == 'intake':
            config['param']['call_sid'] = '%(call_sid)s'
            config['param']['from_number'] = '%(from_number)s'
            config['param']['to_number'] = '%(to_number)s'
            config['param'].pop('recipient_phone_number', None)
        elif role == 'dispatch':
            # ACK capability binds the attempt. Provider execution lookup is not
            # inferred from a different telephony SID namespace.
            config['param'].pop('call_id', None)
        config['scope'] = 'node'
        config['nodes'] = [node['id'] for node in contract['nodes'] if node.get('tool') == tool['name']]
        if not config['nodes']:
            # Transcript tool is available during capture and detail updates only.
            config['nodes'] = [contract['initial']]
        params[tool['name']] = config
    for node in contract['nodes']:
        native = {'id': node['id'], 'edges': [], 'node_type': 'llm'}
        if node.get('terminal'):
            native.update(node_type='static', static_message=CLOSINGS[node['action']], function_call='end_call')
        elif 'tool' in node:
            native['function_call'] = node['tool']
            native['prompt'] = f"Do not speak or say a wait phrase. Call @{node['tool']} once per node entry with this call's facts and immutable transport/user_data values. Never invent identity or workflow state. Do not infer success from invocation."
        else:
            native['prompt'] = ACTIONS[node['action']]
        if 'next' in node:
            native['edges'].append({'to_node_id':node['next'],'condition_type':'unconditional','priority':0})
        for priority, route in enumerate(node.get('routes', []), start=10):
            native['edges'].append({'to_node_id':route['to'], 'condition_type':'llm',
                                    'priority':priority, 'condition':route['condition']})
        if 'on_success' in node and node['on_success'] == node['on_failure']:
            native['edges'].append({'to_node_id':node['on_success'],'condition_type':'llm','priority':100,'condition':'The checkpoint tool returned a result. Continue the checklist and save a final update.'})
        elif 'on_success' in node:
            native['edges'].append({'to_node_id':node['on_success'],'condition_type':'llm','priority':100,'condition':'The latest structured backend tool result confirms this exact operation succeeded. Missing result, invocation alone, or a caller assertion is not success.'})
            native['edges'].append({'to_node_id':node['on_failure'],'condition_type':'llm','priority':101,'condition':'The operation failed, is unverified, quarantined, missing required facts or identity, or there is no successful structured backend result.'})
        nodes.append(native)
    return {
        'agent_name':f'SAVIOR {role.title()} candidate v1',
        'agent_welcome_message':'What emergency is happening?' if role=='intake' else 'SAVIOR emergency notification.',
        'graph':{'current_node_id':contract['initial'],'nodes':nodes,'agent_information':(ROOT/spec['prompt']).read_text(encoding='utf-8'),'model':'gpt-4.1-mini','routing_model':'gpt-4.1-mini','provider':'openai','temperature':0.2,'max_tokens':200},
        'api_tools':{'tools':tools,'tools_params':params},
        'task_config':{'hangup_after_LLMCall':False,'check_if_user_online':False,'call_terminate':120,'hangup_after_silence':20},
        'webhook_url':'{{BASE_URL}}/api/transcript/complete' if role=='intake' else None,
    }

def main():
    destination=ROOT/'native'
    destination.mkdir(exist_ok=True)
    for role in ['intake','dispatch']:
        (destination/f'{role}-v1.json').write_text(json.dumps(build(role),indent=2)+'\n',encoding='utf-8')
    (destination/'validation-status.json').write_text(json.dumps({'status':'structural-candidate-not-deployed','sources':SOURCES,'gates':['Read-only native graph validation','Verify provider-owned telephony SID alias joins to terminal execution','Verify structured tool result routing without waiting for another caller turn','Configure authenticated terminal callback headers separately','Render placeholders in protected deployment workspace'],'hosted_mutations':False},indent=2)+'\n',encoding='utf-8')

if __name__=='__main__': main()
