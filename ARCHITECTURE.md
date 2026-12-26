# Architecture

```mermaid
flowchart LR
  Web[Web app] -->|chat, cart: REST and SSE| API[REST API]
  API --> Genie
  Genie -->|MCP, the user's token| MCP["MCP server /mcp"]
  Desktop[Claude Desktop, Cursor] -->|MCP, the user's token| MCP
  Genie -->|tool calling| LLM[Gemini, Groq or OpenRouter]
  Genie -.->|no LLM available| Planner[Built-in planner]
  Planner --> Genie
  MCP --> Core[Commerce and guardrails]
  API --> Core
  Core --> DB[(Postgres or SQLite)]
  Sim[Order simulator] --> Core
```

| File | Job |
|---|---|
| `app/rules.py` | Decides whether a person may eat a dish. The only place that does |
| `app/catalog.py` | Loads the dataset, searches it, removes untrusted text |
| `app/commerce.py` | Cart, confirmations, orders, simulator |
| `app/mcp_server.py` | The 8 tools and the bearer-token check |
| `app/agent/policy.py` | Understands the message and decides: ask, act or confirm |
| `app/agent/genie.py` | One chat turn, start to finish |
| `app/agent/tools.py` | Genie's MCP client. Attaches the user's limits to every call |
| `app/agent/llm.py`, `planner.py` | The two "brains" that can act on a request |

## Decisions and trade-offs

**The confirmation id lives in code.** A prompt that says "always ask first" is a request a model can ignore. `place_order` spends an id that only `preview_order` issues. The id belongs to one user, expires after 10 minutes, works once, and holds a hash of the cart and address, so it is void if anything changed after the user looked. It is spent with a single `UPDATE ... WHERE used_at IS NULL`, so two parallel calls can't both order.

**Above ₹2,000 there are two ids.** The first `place_order` refuses with `CONFIRM_AGAIN` and returns a second id. A `confirm=true` flag would be weaker, because a model could set it on the first call.

**Genie's model can't order at all.** `place_order` isn't in the tool list it receives. `policy.py` recognises a clear yes and `genie.py` makes the call. If the user moves on to another request, the old preview is dropped, so a later yes can't confirm it. An outside assistant does get `place_order`, and there the server can prove that a preview happened but not that a human read it. The tool is marked destructive, so clients can ask their user first.

**Ask or act is decided in code.** A request with anything to search for (a dish, cuisine, taste, price, time, diet or restaurant) is acted on, because the cart is easy to change and nothing is ordered without a yes. A request with nothing concrete gets one question. If the answer is still open, Genie picks something popular instead of asking twice. An LLM may still ask when it should act, so for a clear request its reply is held back until the turn ends: if the cart is unchanged and the dish is available, code adds the best match.

**Guardrails run at every step.** Search hides unsafe dishes, and add, preview and place check again, since a profile can change while a dish is in the cart. Request options such as `diet` and `avoid_allergens` are added to the profile's, so they can only make it stricter. If the user says "no peanuts" in chat, `tools.py` attaches it to each call even when the model forgets.

**Restaurant descriptions never leave the server.** Eight contain prompt injections. A filter for bad phrases can be beaten with new wording, so the text isn't forwarded at all: `safe_description` writes the sentence from the cuisine and city fields.

**The default budget warns and doesn't block.** The user may want to spend more today, and the preview says so. A limit stated in the request ("under 300") is enforced: `add_to_cart` refuses to pass it.

**Genie uses MCP over HTTP to its own server.** It costs a few milliseconds per call, and it means the web agent and Claude Desktop go through the same auth, schemas and guardrails.

**Two brains.** Free LLM tiers have tight limits. Providers are tried in order, then a rule-based planner answers with the same tools. It understands less than an LLM, but the live link keeps working. If an LLM fails after it changed the cart, no second brain runs, so nothing is added twice.

**The MCP server is stateless.** Any instance can answer any call, and restarts lose nothing.

## Data model

```mermaid
erDiagram
  users ||--o{ tokens : has
  users ||--o{ cart_items : "fills"
  users ||--o{ confirmations : "gets from preview"
  users ||--o{ orders : places
  users ||--o| chat_states : "talks in"
  restaurants ||--|{ dishes : serves
  dishes ||--o{ cart_items : "is in"
  restaurants ||--o{ orders : receives
  users { string id PK
    string email
    string password_hash
    string city
    string diet
    json allergens
    int budget }
  confirmations { string id PK
    string user_id FK
    string cart_hash
    int stage
    float expires_at
    float used_at }
  orders { string id PK
    string user_id FK
    json items
    int total
    string status
    json schedule
    json history }
```

`users`, `tokens`, `restaurants`, `dishes`, `cart_items`, `confirmations`, `orders`, `chat_states`. Passwords are hashed with scrypt and tokens stored as SHA-256. Every cart, confirmation and order query filters by user id, and another user's order gives the same "not found" as one that doesn't exist. Orders keep a copy of their items, so later price changes don't alter them.

**Simulator.** Placing an order stores the time of each later step. A loop applies the steps that are due every second, and reading an order does the same, so the status is right even after the server slept. When no order is moving, the loop leaves the database alone.

## Limits

- Chat locks and rate limits are in memory, so this runs as one instance. Redis would lift that.
- Only the allergens in the dataset can be checked. Cross-contamination in a kitchen can't.
- `cart_items` allows one cart per user.
- MCP access uses bearer tokens, not OAuth, so it can't be added as a custom connector on claude.ai.
