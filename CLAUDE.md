# MyFintech — notes for Claude

## Deployment

- The live app runs in Docker on the owner's home Linux server at **http://192.168.1.174/** (LAN only).
- A cloud Claude session cannot reach that address. To read or change live data (properties,
  expenses, tax inputs), work from a session on that machine or one attached to it via Remote Control,
  or use the MyFintech MCP server (`mcp/server.py`), whose write tools create proposals a person
  approves on the AI Agents page.

## Recording rental property purchases

- Appliances and small items costing ≤ $2,500 per invoice: record as a property expense with
  category `appliance` and `is_capex = false` (de minimis safe harbor, expensed in the year bought).
  Include sales tax, installation parts and haul-away in the amount.
- To depreciate an appliance instead, mark it `is_capex = true` with category `appliance`:
  `api/app/services/schedule_e.py` then uses 5-year MACRS (200% DB, half-year convention, spread over
  six tax years). Other capex items use the building's 27.5/39-year straight-line life.
