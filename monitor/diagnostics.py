"""Structured, bounded service diagnostics; no body, credentials or webhook URLs."""
import hashlib
import json
import logging

logger = logging.getLogger('powerwatch.pipeline')
logger.setLevel(logging.INFO)
if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter('%(asctime)s %(message)s'))
    logger.addHandler(handler)
logger.propagate = False


def emit(stage, message_id='', **fields):
    logger.info(json.dumps({'event': stage, 'message_id': str(message_id), **fields}, ensure_ascii=False, default=str))


def fingerprint(value):
    return hashlib.sha256(str(value).encode()).hexdigest()[:16]


def facts_summary(facts):
    facts = facts if isinstance(facts, dict) else {}
    output = {key: facts.get(key) for key in ('start_time','start_time_text','end_time','end_time_text',
              'duration_minutes','resolution_known')}
    for key in ('zones','regions','cells','scope_text','impact_scope','impact_scope_sections','start_source_text','end_source_text','duration_source_text'):
        value = facts.get(key)
        output[key] = {'length':len(value) if isinstance(value,(str,list)) else 0,'hash':fingerprint(value)}
    output['model_scope_layout_present'] = bool(facts.get('impact_scope_sections'))
    return output


def validation_diff(raw, checked, body):
    if not isinstance(raw,dict):
        return []
    output=[]
    for key,value in raw.items():
        if key=='evidence' or value in (None,'',[],{},'unknown') or checked.get(key)==value:
            continue
        if key == 'impact_scope_sections':
            output.append({'field':key,'reason':'layout_normalized' if checked.get(key) else 'layout_source_mismatch',
                           'claim_hash':fingerprint(value),'retained':bool(checked.get(key))})
            continue
        quote=(raw.get('evidence') or {}).get(key,'')
        literal=bool(quote) and ' '.join(str(quote).lower().split()) in ' '.join(body.lower().split())
        output.append({'field':key,'reason':'missing_or_nonliteral_evidence' if not literal else 'source_validation_changed_claim',
                       'claim_hash':fingerprint(value),'evidence_hash':fingerprint(quote),'retained':checked.get(key) not in (None,'',[])})
    return output
