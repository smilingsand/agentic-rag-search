"""Content-free, invocation-local timing. No IO; inactive outside DEBUG spans."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from time import perf_counter

TIMES=frozenset({'provider_ms','backend_search_ms','backend_http_ms','repository_validation_ms',
 'reference_validation_ms','response_build_ms','dispatcher_ms','asset_read_ms','asset_validation_ms',
 'asset_hash_ms','storage_path_validation_ms','session_auth_ms','session_lock_ms'})
COUNTS=frozenset({'backend_round_trips','asset_read_count','asset_read_bytes','scope_validation_calls','scope_resolutions','backend_search_calls','session_auth_checks'})
_current=ContextVar('query_stage_timings',default=None)

class Timings:
    def __init__(self,clock=perf_counter):
        self.clock=clock;self.seconds={};self.counts={};self.depth={}
    def metrics(self):
        return {**{k:0 for k in ('backend_search_ms','repository_validation_ms','reference_validation_ms','response_build_ms')},
                **{k:0 for k in COUNTS},**{k:max(0,int(v*1000)) for k,v in self.seconds.items()},**self.counts}

@contextmanager
def collect(enabled,*,clock=perf_counter):
    value=Timings(clock) if enabled else None
    token=_current.set(value)
    try:yield value
    finally:_current.reset(token)

@contextmanager
def stage(name):
    value=_current.get()
    if value is None or name not in TIMES:
        yield;return
    depth=value.depth.get(name,0);value.depth[name]=depth+1
    start=value.clock() if depth==0 else None
    try:yield
    finally:
        value.depth[name]-=1
        if depth==0:value.seconds[name]=value.seconds.get(name,0)+max(0,value.clock()-start)

def count(name,amount=1):
    value=_current.get()
    if value is not None and name in COUNTS and type(amount) is int and amount>=0:
        value.counts[name]=value.counts.get(name,0)+amount

def metrics():
    value=_current.get();return value.metrics() if value is not None else {}

def timed(name,counter=None):
    def decorate(operation):
        @wraps(operation)
        def wrapped(*args,**kwargs):
            if _current.get() is None:return operation(*args,**kwargs)
            if counter:count(counter)
            with stage(name):return operation(*args,**kwargs)
        return wrapped
    return decorate

def tool_span(operation):
    @wraps(operation)
    def wrapped(self,*args,**kwargs):
        with collect(bool(getattr(self.debug,'enabled',False))):
            return operation(self,*args,**kwargs)
    return wrapped
