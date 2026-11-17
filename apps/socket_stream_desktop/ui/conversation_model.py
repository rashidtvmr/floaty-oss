"""Strict, inert conversation envelopes shared by replay and GTK state tests."""
import json
import re

KINDS = {'question', 'clarification', 'explanation', 'interviewee_response', 'incomplete', 'chatter'}


def parse_batch(raw):
    if not isinstance(raw, str) or len(raw.encode('utf-8')) > 64000:
        raise ValueError('Conversation envelope too large')
    value = json.loads(raw)
    if (not isinstance(value, dict) or set(value) != {'version', 'kind', 'keep_listening', 'memory', 'questions'}
            or type(value['version']) is not int or value['version'] != 1
            or not isinstance(value['kind'], str) or value['kind'] not in KINDS or type(value['keep_listening']) is not bool
            or not isinstance(value['memory'], str) or len(value['memory']) > 4000
            or not isinstance(value['questions'], list) or len(value['questions']) > 6):
        raise ValueError('Invalid conversation envelope')
    if value['questions'] and value['kind'] not in ('question', 'clarification'):
        raise ValueError('Non-question classification cannot replace an answer')
    ids = set()
    for q in value['questions']:
        if (not isinstance(q, dict) or set(q) != {'id', 'question', 'answer'}
                or not isinstance(q['id'], str) or not re.fullmatch(r'conversation-[0-9]{1,18}', q['id'])
                or q['id'] in ids or not isinstance(q['question'], str) or not 0 < len(q['question'].strip()) <= 2000
                or not isinstance(q['answer'], str) or not 0 < len(q['answer'].strip()) <= 12000
                or q['answer'].strip().lower() == 'no question detected.'):
            raise ValueError('Invalid conversation question')
        ids.add(q['id'])
    return value
