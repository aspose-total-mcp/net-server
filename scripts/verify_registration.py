"""Verify pinned plugins, workspace isolation, extraction, and Total HTTP routing."""
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
catalog_path = ROOT / 'config/product-platform-plugins.json'
os.environ['ADCS_PRODUCT_PLUGIN_CATALOG'] = str(catalog_path)
os.environ['ADCS_RETRIEVAL_PLUGIN_CATALOG'] = str(catalog_path)
os.environ['ADCS_ENV'] = 'dev'
sys.path.insert(0, str(ROOT / 'engine/src'))
from adcs.plugins.catalog import PluginCatalog
from adcs.plugins.contracts import ExtractionResponse
from adcs.retrieval.profiles import load_profiles
from adcs.mcp.product_scope import TOTAL_NET_SCOPE

catalog = PluginCatalog(catalog_path)
products = ('words', 'tex', 'cells')
product_ids = [f'aspose.{product}' for product in products]
expected = [f'{product}.net' for product in product_ids]
assert set(catalog.plugins) == set(expected)
assert set(catalog.compositions) == {'aspose.total.net'}
composition = catalog.compositions['aspose.total.net']
assert composition.members == expected
assert composition.language == 'net' and not composition.owns_sources
assert [(m.product_id, m.language) for m in TOTAL_NET_SCOPE.members] == [
    ('aspose.words', 'net'), ('aspose.tex', 'net'), ('aspose.cells', 'net')]
profiles = load_profiles(str(catalog_path))
assert set(profiles) == {('aspose.words', 'net'), ('aspose.cells', 'net')}
cells_profile = profiles[('aspose.cells', 'net')]
assert cells_profile.allows('Aspose.Cells.Workbook.Save')
for namespace in ('LowCode', 'GridDesktop', 'GridWeb.Data', 'GridJs'):
    assert not cells_profile.allows(f'Aspose.Cells.{namespace}.Example')
assert catalog.extractor('aspose.tex.net').retrieval_profile is None
resolved_sources = []
for product in products:
    manifest = catalog.extractor(f'aspose.{product}.net')
    plugin = ROOT / f'plugins/{product}-net'
    workspace = ROOT / 'workspaces' / product
    for source in manifest.sources.values():
        resolved = (workspace / source.path).resolve()
        assert resolved.is_relative_to(workspace.resolve())
        resolved_sources.append(resolved)
    for kind in ('docs', 'apiref'):
        source = manifest.sources[kind]
        if product == 'words':
            fixture = plugin / 'tests/fixtures' / ('docs.md' if kind == 'docs' else 'document-real.md')
            relative = source.prefix + ('/guide/_index.md' if kind == 'docs' else '/aspose.words/document/_index.md')
        elif product == 'tex':
            relative = ('en/net/getting-started/supported-file-formats/_index.md' if kind == 'docs'
                        else 'english/net/aspose.tex/texjob/_index.md')
            fixture = plugin / 'tests/fixtures' / kind / relative
        else:
            relative = ('english/net/_index.md' if kind == 'docs'
                        else 'english/net/aspose.cells/workbook/_index.md')
            fixture = plugin / 'tests/fixtures' / (
                'cells-docs-real.md' if kind == 'docs' else 'workbook-real.md')
        request = dict(contract=manifest.contract, plugin_id=manifest.plugin_id,
                       product_id=manifest.product_id, language='net', operation='extract',
                       source_kind=kind, repo_id=source.repo_id, product_family='aspose',
                       source_path=source.path+'/'+relative, relative_repo_path=relative,
                       source_prefix=source.prefix, layout_detection=source.layout,
                       source_revision='deployment-fixture', canonical_base_url=source.canonical_base_url,
                       repo_root=str(fixture.parent), raw_markdown=fixture.read_text())
        interpreter = plugin / '.venv/bin/python'
        result = subprocess.run(catalog.command(manifest.plugin_id, python=str(interpreter)),
                                input=json.dumps(request), text=True, capture_output=True, check=True)
        response = ExtractionResponse.model_validate_json(result.stdout)
        assert response.plugin_id == manifest.plugin_id
        assert response.result.chunk_records
        if kind == 'apiref':
            expected_symbol = {'words': 'Aspose.Words.Document',
                               'tex': 'Aspose.TeX.TeXJob',
                               'cells': 'Aspose.Cells.Workbook'}[product]
            assert response.result.symbols[0].member_fqn == expected_symbol
assert len(set(resolved_sources)) == 6, 'Product source checkouts overlap'

from fastapi import FastAPI
from fastapi.testclient import TestClient
from adcs.api.mcp_gateway import router
from adcs.mcp.tool_gateway import MCPToolGateway
app = FastAPI()
app.include_router(router)
public = Mock()
public.query_docs.return_value.model_dump.return_value = {}
public.query_docs.return_value.results = []
public.query_docs.return_value.warnings = []
app.state.apiref_symbol_service = None
app.state.mcp_tool_gateway = MCPToolGateway(
    public_query_service=public, supported_revisions=('2025-11-25',), primary_revision='2025-11-25')
with TestClient(app) as client:
    def rpc(product, method, params=None):
        response = client.post(f'/{product}/net/mcp/v1/streamable-http', json={
            'jsonrpc':'2.0', 'id':1, 'method':method, 'params':params or {}})
        assert response.status_code == 200, response.text
        return response.json()

    for product in (*products, 'total'):
        init = rpc(product, 'initialize')
        assert init['result']['serverInfo']['name'] == f'aspose-{product}-net-mcp'
        tools = rpc(product, 'tools/list')['result']['tools']
        assert tools
        for tool in tools:
            schema = tool['inputSchema']
            assert schema['properties']['language']['enum'] == ['net']
            assert schema['properties']['product_id']['enum'] == (
                product_ids if product == 'total' else [f'aspose.{product}'])
            if product == 'total':
                assert 'product_id' not in schema.get('required', [])
    def query(arguments):
        return rpc('total','tools/call',{'name':'query_docs','arguments':{'query':'conversion',**arguments}})
    result = query({})
    groups = result['result']['structuredContent']['results_by_product']
    assert [g['product_id'] for g in groups] == product_ids
    assert [c.kwargs['request'].product_id for c in public.query_docs.call_args_list] == product_ids
    assert all(c.kwargs['request'].language == 'net' and c.kwargs['allow_language_fallback'] is False
               for c in public.query_docs.call_args_list)
    for product in products:
        public.query_docs.reset_mock()
        assert 'result' in query({'product_id':f'aspose.{product}'})
        public.query_docs.assert_called_once()
        assert public.query_docs.call_args.kwargs['request'].product_id == f'aspose.{product}'
    # Individual routes must stay scoped even when the same runtime serves all products.
    for product in products:
        public.query_docs.reset_mock()
        response = rpc(product, 'tools/call', {'name': 'query_docs', 'arguments': {'query': 'save'}})
        assert 'result' in response
        public.query_docs.assert_called_once()
        call = public.query_docs.call_args.kwargs
        assert (call['request'].product_id, call['request'].language) == (f'aspose.{product}', 'net')
        assert call['allow_language_fallback'] is False
        for other in products:
            if other == product:
                continue
            public.query_docs.reset_mock()
            response = rpc(product, 'tools/call', {'name': 'query_docs',
                           'arguments': {'query': 'save', 'product_id': f'aspose.{other}'}})
            assert response['error']['code'] == -32602
            public.query_docs.assert_not_called()
        for language in ('cpp', 'java'):
            public.query_docs.reset_mock()
            response = rpc(product, 'tools/call', {'name': 'query_docs',
                           'arguments': {'query': 'save', 'language': language}})
            assert response['error']['code'] == -32602
            public.query_docs.assert_not_called()
    for invalid in ({'product_id':'aspose.pdf'}, {'product_id':'aspose.total'}, {'language':'cpp'}, {'language':'java'}):
        public.query_docs.reset_mock()
        assert query(invalid)['error']['code'] == -32602
        public.query_docs.assert_not_called()
print('All three plugin contracts, isolated workspaces, retrieval policies, MCP identities, Total fan-out and scope isolation verified')

# Exercise structured retrieval with colliding symbols in .NET and Java partitions.
from adcs.api.apiref_symbol_query import ApiRefSymbolService
from adcs.indexing.apiref_symbol_store import ApiRefScope, ApiRefSymbol, InMemoryApiRefSymbolStore

store = InMemoryApiRefSymbolStore()
for product in products:
    for language in ('net', 'java'):
        snapshot = f'{product}-{language}'
        store.upsert_symbols([ApiRefSymbol(
            snapshot_id=snapshot, product=f'aspose.{product}', language=language,
            version='25.1', locale='en', kind='class', member_fqn='Shared.Workbook',
            name='Workbook', parent_fqn='Shared', signature=f'{product}-{language}',
            summary='Deployment fixture',
            canonical_url=f'https://reference.aspose.com/{product}/{language}/fixture/',
            is_deprecated=False, payload={})])
        store.flip_active_snapshot(
            scope=ApiRefScope(product=f'aspose.{product}', language=language, version='25.1'),
            snapshot_id=snapshot)
service = ApiRefSymbolService(store=store)
app.state.apiref_symbol_service = service
app.state.mcp_tool_gateway = MCPToolGateway(
    public_query_service=public, apiref_symbol_service=service,
    supported_revisions=('2025-11-25',), primary_revision='2025-11-25')
with TestClient(app) as client:
    def symbol(route, arguments):
        response = client.post(f'/{route}/net/mcp/v1/streamable-http', json={
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': 'get_symbol', 'arguments': {
                'symbol_fqn': 'Shared.Workbook', **arguments}}})
        assert response.status_code == 200
        return response.json()['result']['structuredContent']

    groups = symbol('total', {})['results_by_product']
    assert [group['product_id'] for group in groups] == product_ids
    for product, group in zip(products, groups):
        assert group['result']['found']
        assert {item['signature'] for item in group['result']['overloads']} == {f'{product}-net'}
        direct = symbol(product, {})
        selected = symbol('total', {'product_id': f'aspose.{product}'})
        for content in (direct, selected):
            assert content['found']
            assert {item['signature'] for item in content['overloads']} == {f'{product}-net'}
print('Structured Total and individual retrieval remain product- and .NET-scoped')
