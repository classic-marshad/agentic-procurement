import argparse
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from requests import RequestException

from app.erpnext.client import ERPNext
from app.erpnext.debit_note import create_draft, investigate
from app.erpnext.sample import Sample


class State(TypedDict, total=False):
    invoice: str
    case: dict
    approved: bool
    result: str


def workflow(api, ask=input):
    def review(state):
        case = investigate(api, state["invoice"])
        print(f"{case['supplier']} | {case['invoice']} | {case['item']} | {case['currency']}")
        print(f"PO {case['po']}, receipt {case['receipt']} and invoice match "
              f"on {case['qty']} {case['uom']}.")
        print(f"Invoice price {case['billed']} exceeds PO price {case['price']}. "
              f"Potential recovery before tax: {case['currency']} {case['amount']:,.2f}")
        return {"case": case}

    def approval(state):
        if isinstance(api, Sample):
            return {"result": "Offline sample only. No draft created.", "approved": False}
        answer = ask("Confirm valid PO price, supplier agreement and no prior adjustment. "
                     "Type APPROVE to create one unposted, no-stock draft: ")
        return {"approved": answer.strip() == "APPROVE", "result": "No draft created."}

    def write(state):
        return {"result": create_draft(api, state["case"], approved=state["approved"])}

    graph = StateGraph(State)
    graph.add_sequence([review, approval])
    graph.add_node("write", write)
    graph.add_edge(START, "review")
    graph.add_conditional_edges("approval", lambda s: "write" if s["approved"] else END)
    graph.add_edge("write", END)
    return graph.compile()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--invoice", help="Submitted ERPNext demo Purchase Invoice ID")
    args = parser.parse_args()
    try:
        if not args.invoice:
            print("Offline example assumes a posted invoice, valid PO price, supplier "
                  "agreement and no prior adjustment.")
        flow = workflow(ERPNext() if args.invoice else Sample())
        print(flow.invoke({"invoice": args.invoice or "INV-1"})["result"])
    except (ValueError, RuntimeError, KeyError, RequestException, EOFError) as exc:
        raise SystemExit(f"Stopped: {exc}") from None
