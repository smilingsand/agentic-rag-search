"""Prompt admission estimates; actual provider usage remains authoritative.

Exact-prefix bounds are distinct from opt-in empirical rewrite/close estimates.
The latter include uncertainty but are not provider tokenizer or billing bounds.
"""
import json
import math
from collections import Counter


def _encode(value):
    return json.dumps(value,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode('utf-8')


def _controls(request):
    # The adapter omits the tools key entirely when no schemas are sent.
    value={'tools':[t.wire() for t in request.tools]} if request.tools else {}
    if request.tool_choice is not None:value['tool_choice']=request.tool_choice
    if request.response_format is not None:value['response_format']={'type':request.response_format}
    if request.temperature is not None:value['temperature']=request.temperature
    return value


def _wire(request):
    return tuple(_encode(m.wire()) for m in request.messages),_encode(_controls(request))


def _validate_links(messages):
    pending=set();seen=set()
    for message in messages:
        if pending:
            if message.role!='tool' or message.tool_call_id not in pending:
                raise ValueError('INCOMPLETE_TOOL_HISTORY')
            pending.remove(message.tool_call_id)
        elif message.role=='tool':
            raise ValueError('UNEXPECTED_TOOL_RESULT')
        elif message.tool_calls:
            ids=[c.id for c in message.tool_calls]
            if len(set(ids))!=len(ids) or seen.intersection(ids):
                raise ValueError('DUPLICATE_TOOL_HISTORY')
            seen.update(ids);pending.update(ids)
    if pending:raise ValueError('INCOMPLETE_TOOL_HISTORY')


def prompt_anchor_for(request,prompt_tokens):
    if type(prompt_tokens) is not int or prompt_tokens<0:return None
    _validate_links(request.messages)
    messages,controls=_wire(request)
    return messages,controls,prompt_tokens


def prompt_components(request,anchor=None,*,allow_rewrite=False,allow_close=False):
    _validate_links(request.messages)
    messages,controls=_wire(request)
    current_wire=_encode(dict(messages=[m.wire() for m in request.messages],**_controls(request)))
    overhead=64*len(messages)+32*len(request.tools)+256
    result=dict(prompt_wire_bytes=len(current_wire),prompt_message_bytes=sum(map(len,messages)),
        prompt_tool_bytes=len(_encode([t.wire() for t in request.tools])) if request.tools else 0,
        prompt_overhead_tokens=overhead,usage_anchor_used=0,
        prompt_token_reserve=len(current_wire)+overhead, estimator_mode="wire_bound",
        prompt_token_estimate=len(current_wire), upper_uncertainty=overhead, anchor_status="unavailable")
    if (isinstance(anchor,tuple) and len(anchor)==3
            and isinstance(anchor[0],tuple) and all(isinstance(m,bytes) for m in anchor[0])
            and isinstance(anchor[1],bytes) and type(anchor[2]) is int and anchor[2]>=0):
        previous,old_controls,observed=anchor
        result["anchor_status"]="controls_changed" if controls!=old_controls else "history_rewritten"
        if controls==old_controls and messages[:len(previous)]==previous:
            added=messages[len(previous):]
            result.update(usage_anchor_used=1,anchor_status='exact_prefix',estimator_mode='prefix_bound',
                prompt_token_estimate=observed+sum(map(len,added)),upper_uncertainty=64*len(added)+256,
                prompt_token_reserve=observed+sum(map(len,added))+64*len(added)+256)
        elif allow_rewrite and controls==old_controls:
            # Empirical estimate, not a tokenizer upper bound. Only carry calibration
            # across substantial exact overlap; novel bytes still cost one token each.
            counts=Counter(previous)
            shared=0
            for message in messages:
                if counts[message]:
                    counts[message]-=1
                    shared+=len(message)
            old_size=sum(map(len,previous))+len(old_controls)
            shared+=len(controls)
            if old_size>=1024 and observed>0 and shared*2>=old_size:
                novel=max(0,len(current_wire)-shared)
                estimate=math.ceil(observed*shared/old_size)+novel
                uncertainty=math.ceil(estimate*.25)+256+64*len(messages)
                reserve=estimate+uncertainty
                if reserve<result['prompt_token_reserve']:
                    result.update(estimator_mode='observed_overlap',anchor_status='rewritten_overlap',
                        prompt_token_estimate=estimate,upper_uncertainty=uncertainty,
                        prompt_token_reserve=reserve)
        elif allow_close and not request.tools and request.tool_choice=='none':
            # Explicitly restricted no-tool projection. This is calibration, not
            # prefix credit: no prior token count is treated as a proven bound.
            old=json.loads(old_controls)
            current=json.loads(controls)
            compatible=(old.get('response_format')==current.get('response_format')
                and old.get('temperature')==current.get('temperature')
                and old.get('tool_choice') in (None,'auto','none'))
            old_size=sum(map(len,previous))+len(old_controls)
            common=sum(len(m) for m in messages if m in previous)
            if previous and messages and messages[0].startswith(previous[0][:-2]):
                common+=len(previous[0])
            if compatible and old_size>=4096 and observed>0 and common>=1024:
                # Non-ASCII bytes are charged at full byte rate, irrespective of
                # the measured average, to avoid assuming Chinese token density.
                non_ascii=sum(1 for b in current_wire if b>=128)
                scaled=math.ceil((len(current_wire)-non_ascii)*observed/old_size)+non_ascii
                uncertainty=math.ceil(scaled*.25)+256
                reserve=scaled+uncertainty
                if reserve<result['prompt_token_reserve']:
                    result.update(estimator_mode='observed_close',anchor_status='close_calibration',
                        prompt_token_estimate=scaled,upper_uncertainty=uncertainty,
                        prompt_token_reserve=reserve)
    return result


def prompt_envelope(request,anchor=None,*,allow_rewrite=False,allow_close=False):
    return prompt_components(request,anchor,allow_rewrite=allow_rewrite,allow_close=allow_close)['prompt_token_reserve']
