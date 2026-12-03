"""Local-only FastAPI interface. Import/health never probe LLM or OpenSearch."""
import ipaddress
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from .service import WebQueryService, QueryWebError, BusyError

STATIC=Path(__file__).parent/'static'
COOKIE='arp_browser'


class Input(BaseModel):
    model_config=ConfigDict(extra='forbid',hide_input_in_errors=True)


class SelectInput(Input):
    kb_id:str=Field(strict=True,min_length=1,max_length=256)


class AskInput(SelectInput):
    question:str=Field(strict=True,min_length=1,max_length=100000)
    answer_mode:Literal['user','structured']='user'


class ViewInput(Input):
    view_id:str=Field(strict=True,min_length=1,max_length=100)


class SearchInput(ViewInput):
    query:str=Field(strict=True,min_length=1,max_length=1000)
    top_k:int=Field(strict=True,default=5,ge=1,le=20)


class ReadInput(ViewInput):
    candidate:str=Field(strict=True,min_length=1,max_length=100)
    more:bool=Field(strict=True,default=False)
    start_line:int=Field(strict=True,default=1,ge=1)
    max_lines:int=Field(strict=True,default=20,ge=1,le=100)


class FindInput(ViewInput):
    candidate:str=Field(strict=True,min_length=1,max_length=100)
    query:str=Field(strict=True,min_length=1,max_length=500)
    more:bool=Field(strict=True,default=False)
    case_sensitive:bool=Field(strict=True,default=False)
    max_matches:int=Field(strict=True,default=5,ge=1,le=20)
    context_lines:int=Field(strict=True,default=2,ge=0,le=10)


def create_app(service=None):
    service=service or WebQueryService.from_config()
    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            await run_in_threadpool(service.close_all)
    app=FastAPI(title='Local Agentic RAG',docs_url=None,redoc_url=None,openapi_url=None,lifespan=lifespan)

    def secured(response):
        response.headers.update({'Cache-Control':'no-store','X-Content-Type-Options':'nosniff',
            'Content-Security-Policy':"default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
            'Referrer-Policy':'no-referrer'})
        return response

    @app.middleware('http')
    async def local_only(request:Request,call_next):
        try:peer_local=bool(request.client) and ipaddress.ip_address(request.client.host).is_loopback
        except ValueError:peer_local=False
        host=request.headers.get('host','')
        try:local=urlsplit('http://'+host).hostname in {'127.0.0.1','localhost','::1'}
        except ValueError:local=False
        origin=request.headers.get('origin')
        if (not peer_local or request.headers.get('forwarded') or request.headers.get('x-forwarded-for')
                or not local or request.headers.get('sec-fetch-site')=='cross-site'
                or origin is not None and origin!=str(request.base_url).rstrip('/')):
            return secured(JSONResponse(dict(status='failed',failure_code='SAME_ORIGIN_REQUIRED'),status_code=403))
        if request.method=='POST' and request.headers.get('content-type','').split(';')[0]!='application/json':
            return secured(JSONResponse(dict(status='failed',failure_code='JSON_REQUIRED'),status_code=415))
        if request.method=='POST':
            body=bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body)>16384:
                    return secured(JSONResponse(dict(status='failed',failure_code='REQUEST_TOO_LARGE'),status_code=413))
            request._body=bytes(body)
        response=await call_next(request)
        return secured(response)

    @app.exception_handler(RequestValidationError)
    async def invalid_input(request,exc):
        return JSONResponse(dict(status='failed',failure_code='INVALID_QUERY_REQUEST'),status_code=422)

    @app.get('/')
    def page():return FileResponse(STATIC/'index.html')

    @app.get('/assets/app.css')
    def css():return FileResponse(STATIC/'app.css',media_type='text/css')

    @app.get('/assets/app.js')
    def javascript():return FileResponse(STATIC/'app.js',media_type='text/javascript')

    @app.get('/api/health')
    async def health():
        return dict(status='ok',mode='published_query',configured=bool(service.catalog),
                    busy=service.gate.locked(),dependencies_checked=False)

    @app.get('/api/knowledge-bases')
    async def knowledge_bases():
        return dict(status='ok',knowledge_bases=service.knowledge_bases())

    async def query(request,action,data):
        owner=request.cookies.get(COOKIE)
        try:
            owner,result=await run_in_threadpool(service.request,owner,action,data.model_dump())
            response=JSONResponse(dict(status='ok',data=result))
        except BusyError:
            return JSONResponse(dict(status='failed',failure_code='RUN_BUSY'),status_code=409)
        except QueryWebError as exc:
            owner=getattr(exc,'owner',owner)
            response=JSONResponse(dict(status='failed',failure_code=exc.code),status_code=exc.status)
        if owner:
            response.set_cookie(COOKIE,owner,httponly=True,samesite='strict',secure=request.url.scheme=='https',
                                max_age=service.ttl_seconds,path='/')
        return response

    @app.post('/api/query/ask')
    async def ask(request:Request,data:AskInput):return await query(request,'ask',data)

    @app.post('/api/query/select')
    async def select(request:Request,data:SelectInput):return await query(request,'select',data)

    @app.post('/api/query/search')
    async def search(request:Request,data:SearchInput):return await query(request,'search',data)

    @app.post('/api/query/read')
    async def read(request:Request,data:ReadInput):return await query(request,'read',data)

    @app.post('/api/query/find')
    async def find(request:Request,data:FindInput):return await query(request,'find',data)

    @app.post('/api/query/status')
    async def status(request:Request,data:ViewInput):return await query(request,'status',data)

    @app.post('/api/query/close')
    async def close(request:Request,data:ViewInput):return await query(request,'close',data)

    @app.post('/api/chat')
    async def chat():
        return JSONResponse(dict(status='failed',failure_code='LEGACY_CHAT_DISABLED'),status_code=410)

    return app


app=create_app()
