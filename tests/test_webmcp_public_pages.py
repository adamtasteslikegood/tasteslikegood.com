"""Public recipe pages expose only the WebMCP read tools."""

import json
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parent.parent))

from app import create_app  # noqa: E402
from extensions import db  # noqa: E402
from models.recipe import Recipe  # noqa: E402

SLUG = "smoky-chili"
RECIPE_NAME = "<b>Smoky Chili</b>"
CATALOG = "/api/agent/tools"


@pytest.fixture
def client():
    app = create_app(
        TESTING=True,
        SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
        AGENT_TOOLS_READ=True,
        AGENT_TOOLS_GENERATE_TEXT=True,
        AGENT_TOOLS_GENERATE_IMAGE=True,
    )
    with app.app_context():
        db.create_all()
        db.session.add(
            Recipe(
                id=str(uuid.uuid4()),
                name=RECIPE_NAME,
                slug=SLUG,
                is_public=True,
                data={"name": RECIPE_NAME, "description": "A pot of chili."},
            )
        )
        db.session.commit()
        yield app.test_client()
        db.session.remove()
        db.drop_all()


@pytest.mark.parametrize("path", ["/browse", f"/r/{SLUG}"])
def test_public_page_loads_same_origin_webmcp_script(client, path):
    page = client.get(path)
    assert page.status_code == 200
    scripts = re.findall(
        r'<script defer src="(/static/js/webmcp\.js\?v=[0-9a-f]{12})"></script>',
        page.get_data(as_text=True),
    )
    assert len(scripts) == 1
    asset = client.get(scripts[0])
    assert asset.status_code == 200
    assert "javascript" in asset.mimetype


@pytest.mark.parametrize("context_host", ["navigator", "document"])
def test_public_webmcp_script_registers_only_bounded_read_callbacks(client, context_host):
    if not shutil.which("node"):
        pytest.skip("Node is required to execute the public browser bundle")
    catalog = client.get(CATALOG).get_json()
    names = ["search_recipes", "get_recipe"]
    reads = [tool for tool in catalog["tools"] if tool["name"] in names]
    assert len(catalog["tools"]) > len(reads) == 2
    calls = [{"query": "Chili", "limit": 20}, {"slug": SLUG}]
    live_results = [
        client.post(f"{CATALOG}/{name}", json=args) for name, args in zip(names, calls, strict=True)
    ]
    assert [result.status_code for result in live_results] == [200, 200]
    assert live_results[0].get_json()["recipes"][0]["name"] == RECIPE_NAME

    asset = client.get("/static/js/webmcp.js")
    assert asset.status_code == 200
    harness = """
const assert = require('node:assert/strict');
const vm = require('node:vm');
const { source, catalog, responses, contextHost } =
  JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const fetches = [];
const tools = [];
const fetch = async (url, options) => {
  fetches.push([url, options]);
  const payload = url === '/api/agent/tools'
    ? catalog
    : responses[tools.findIndex(tool => url.endsWith('/' + tool.name))];
  return { ok: true, json: async () => payload };
};
const settle = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  vm.runInNewContext(source, { navigator: {}, document: {}, fetch });
  await settle();
  assert.equal(fetches.length, 0);
  const globals = { navigator: {}, document: {}, fetch };
  globals[contextHost].modelContext = { registerTool(tool) { tools.push(tool); } };
  const browser = vm.createContext(globals);
  vm.runInContext(source, browser);
  vm.runInContext(source, browser);
  await settle();
  assert.equal(fetches.length, 1);
  assert.equal(fetches[0][0], '/api/agent/tools');
  const definition = ({name, description, inputSchema}) => ({name, description, inputSchema});
  assert.deepEqual(tools.map(definition),
    catalog.tools.filter(({name}) => ['search_recipes', 'get_recipe'].includes(name))
      .map(definition));
  assert.ok(tools.every(({annotations}) =>
    annotations.readOnlyHint === true && annotations.untrustedContentHint === true));
  const [search, get] = tools;
  const results = [
    await search.execute({query: ' Chili ', limit: 20, ignored: 'x'.repeat(11000)}),
    await get.execute({slug: 'smoky-chili'})
  ];
  for (const [index, [url, options]] of fetches.slice(1).entries()) {
    assert.equal(url, '/api/agent/tools/' + tools[index].name);
    assert.equal(options.method, 'POST');
    assert.equal(options.credentials, 'omit');
    assert.equal(options.headers['Content-Type'], 'application/json');
    assert.equal(results[index].content[0].type, 'text');
    assert.deepEqual(JSON.parse(results[index].content[0].text), responses[index]);
  }
  assert.deepEqual(fetches.slice(1).map(([, { body }]) => JSON.parse(body)),
    [{query: 'Chili', limit: 20}, {slug: 'smoky-chili'}]);
  for (const input of [null, {query: 'x'.repeat(101)}, {limit: 21}, {limit: 1.5}]) {
    await assert.rejects(() => search.execute(input));
  }
  await assert.rejects(() => get.execute({slug: 'x'.repeat(11000)}));
  await assert.rejects(() => get.execute({}));
  assert.equal(fetches.length, 3);

  const attempted = [];
  const freshGlobals = { navigator: {}, document: {}, fetch };
  freshGlobals[contextHost].modelContext = {
    registerTool({name}) {
      attempted.push(name);
      if (name === 'search_recipes') {
        if (contextHost === 'navigator') throw new Error('Search tool unavailable');
        return Promise.reject(new Error('Search tool unavailable'));
      }
    }
  };
  vm.runInNewContext(source, freshGlobals);
  await settle();
  assert.deepEqual(attempted, ['search_recipes', 'get_recipe']);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    run = subprocess.run(
        ["node", "-e", harness],
        input=json.dumps(
            {
                "source": asset.get_data(as_text=True),
                "catalog": catalog,
                "responses": [result.get_json() for result in live_results],
                "contextHost": context_host,
            }
        ),
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert run.returncode == 0, run.stderr
