# Twiggy Genie

Order food by chatting, from Twiggy's own web app or from any assistant that speaks MCP (Claude Desktop, Cursor, MCP Inspector). India AI Open, Round 2, AI Engineer (Build).

**Live app:** https://twiggy-genie-5m4b.onrender.com
**MCP endpoint:** https://twiggy-genie-5m4b.onrender.com/mcp

One FastAPI service holds the commerce API, the MCP server, the Genie agent and the web app. [ARCHITECTURE.md](ARCHITECTURE.md) explains the design.

## Get a test token

```bash
curl -X POST https://twiggy-genie-5m4b.onrender.com/api/eval/token \
  -H "Content-Type: application/json" \
  -d '{"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500}'
# {"token": "twg_..."}
```

This creates a fresh user. Send the token to `/mcp` as `Authorization: Bearer twg_...`.
`diet` is `veg`, `jain`, `eggetarian` or `nonveg`. Allergens are `peanut`, `tree_nut`, `dairy`, `gluten`, `soy`, `egg` and `shellfish`; an allergen the dataset can't check is refused with 422. Real users get a token in the web app under **Connect an assistant**.

## Connect a real MCP client

**Claude Desktop** (`claude_desktop_config.json`, needs Node.js):

```json
{"mcpServers": {"twiggy": {
  "command": "npx",
  "args": ["-y", "mcp-remote", "https://twiggy-genie-5m4b.onrender.com/mcp", "--header", "Authorization:${AUTH}"],
  "env": {"AUTH": "Bearer twg_..."}
}}}
```

**Cursor** (`~/.cursor/mcp.json`):

```json
{"mcpServers": {"twiggy": {"url": "https://twiggy-genie-5m4b.onrender.com/mcp", "headers": {"Authorization": "Bearer twg_..."}}}}
```

**MCP Inspector:**

```bash
npx @modelcontextprotocol/inspector --cli https://twiggy-genie-5m4b.onrender.com/mcp --transport http \
  --header "Authorization: Bearer twg_..." --method tools/list
```

## Tools

| Tool | What it does |
|---|---|
| `search_restaurants` | Finds dishes by name, cuisine, price, spice, rating and delivery time. Leaves out unsafe dishes and says why |
| `get_menu` | A restaurant's full menu; dishes the user can't have are marked `allowed: false` |
| `add_to_cart` | Adds, sets or removes a dish. Refuses allergens, diet breaks, closed and far restaurants |
| `view_cart` | Cart, total, delivery estimate, budget warnings |
| `preview_order` | Final summary and a `confirmation_id`. Orders nothing |
| `place_order` | Needs that `confirmation_id`: one use, 10 minutes, same cart. Above ₹2,000 it refuses once and issues a second id |
| `track_order` | Current status and history |
| `cancel_order` | Works until the kitchen starts cooking |

A refusal is an MCP tool error whose text starts with a code, such as `ALLERGEN_BLOCKED` or `CONFIRM_AGAIN`.

## Run it locally

Python 3.11 or newer.

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows. On macOS or Linux: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env          # Windows. On macOS or Linux: cp .env.example .env
python -m uvicorn app.main:app --port 8000
```

Open http://127.0.0.1:8000. Without `DATABASE_URL` it uses a SQLite file, and without an LLM key Genie uses its built-in planner.

```bash
python -m pytest -q             # starts its own server and database
python evals/run_evals.py       # needs the server running; writes the results below
```

## Eval results

`evals/run_evals.py` runs the 40 sample intents through the chat endpoint, says yes to previews, and judges the server's cart and orders against the dataset. It doesn't import the app, so a guardrail bug can't hide itself. Every turn is in `evals/results.json`. The 40 intents have 13 different texts; the rest repeat in other cities.

<!-- evals:start -->
Run on 2026-12-26 13:39 UTC against `https://twiggy-genie-5m4b.onrender.com`.

| Metric | Result |
|---|---|
| Intents run | 40 of 40 |
| Task success | 36/40 (90%) |
| Of those, dish not sold in that city | 5 (passes only by saying so and offering another dish) |
| Constraint violations | 0 |
| Average tool calls | 4.8 per intent, 3.2 per turn |
| Latency per turn | mean 4.56 s, p95 13.52 s |
| LLM tokens | 336,245 |
| LLM cost at list price | $0.1087 total, $0.00272 per intent |
| Who answered (turns) | gemini:gemini-3.5-flash-lite: 37, code: 22, planner: 1 |

**Failures**
- #9 “jain food, gluten free” (Delhi): found a dish; showed a preview and waited; ordered after yes
- #23 “jain food, gluten free” (Pune): found a dish; showed a preview and waited; ordered after yes
- #30 “jain food, gluten free” (Chennai): found a dish; showed a preview and waited; ordered after yes
- #34 “a dessert under 150” (Hyderabad): said it isn't available and offered something
<!-- evals:end -->

`code` turns are the ones no model should decide: a yes, a no, or a request too vague to act on. `planner` is the built-in planner, which costs nothing and also takes over when an LLM is rate limited.

**A failure the evals caught.** "Chicken biryani for two" in Delhi added a chicken roll from *Biryani Express 93*. No Delhi restaurant in the dataset sells biryani, but search counted the word in the restaurant's name as a match. The first version of the eval missed it too, because it only checked that some dish was ordered. The eval now looks up whether the named dish is sold in that city, and search ignores dish words in restaurant names (`_match` in `app/catalog.py`, with a test in `tests/test_api.py`).

**A failure with the real LLM, and what changed.** The first run with Gemini passed 36 of 40. Three failures were "jain food, gluten free": Gemini found good dishes, then asked which one instead of adding the best. A stronger instruction next to the search result was not enough, and 3 of 5 repeat runs still asked. So the rule moved into code. `is_clear_order` in `policy.py` recognises a clear request, and if the model didn't act on it, `planner.finish` adds the best match. The fourth failure was a dessert under ₹150 in Hyderabad, where nothing costs that little: Gemini searched until it ran out of steps, and now the planner takes over.

## Beyond the must-haves

- Streaming replies with a readable list of tool calls
- "Your usual", from past orders
- Live order tracking pushed into the chat, including orders placed from Claude Desktop or Cursor
- Voice ordering in and out (Chrome or Edge), Hinglish, and suggestions by time of day

## Good to know

- Delivery time = `prep_minutes` + straight-line distance × 1.3 at 25 km/h. Without a shared location, the address is the city centre.
- There are no delivery fees or taxes, so the total is exactly the dish prices.
- `is_open` decides if a restaurant takes orders; `open_hours` is only shown.
- The simulator runs fast: about two minutes from placed to delivered. Cancelling works for the first 60 seconds.
