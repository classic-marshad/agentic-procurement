"""Optional live local-model evaluation using synthetic questions only."""
import os

from app.ledgermind.assistant import local_intent

SAMPLES = (
    ("How much could our demo company recover?", "recovery_total"),
    ("Which synthetic supplier is most overcharged?", "highest_supplier"),
    ("What is the biggest synthetic case?", "largest_case"),
    ("Why are demo rows excluded?", "blocked"),
    ("How many demo debit notes were posted?", "submitted"),
    ("Tell me about the last demo processing run", "run_summary"),
)

if __name__ == "__main__":
    if not os.getenv("LEDGERMIND_LOCAL_LLM_URL") or not os.getenv("LEDGERMIND_LOCAL_LLM_MODEL"):
        raise SystemExit("Configure a loopback local model before running this synthetic evaluation")
    results = [(question, expected, local_intent(question)) for question, expected in SAMPLES]
    for question, expected, actual in results:
        print(f"{'PASS' if expected == actual else 'FAIL'} expected={expected} actual={actual}")
    print(f"Accuracy: {sum(expected == actual for _, expected, actual in results)}/{len(results)}")
